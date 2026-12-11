"""Asistente del copiloto: cadena de modelos gratuitos conmutable.

Orden por defecto (config.py; configurable con EASYEXCEL_OPENROUTER_MODELS y
EASYEXCEL_NVIDIA_MODELS):
    OpenRouter nemotron-3.5-super-vl -> nemotron-3-ultra -> gemma-4-31b-it
               -> north-mini-code (todos :free)
    NVIDIA     google/gemma-4-31b-it (respaldo por cuota agotada)

Benchmark medido el 2026-10-06: north-mini-code:free ttfb 1.4s,
inclusionai/ling-3.1-flash ttfb 1.5s, NVIDIA ~45s.
"""

import asyncio
import hashlib
import json
import logging
import time
from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx

from ..core.config import settings
from ..core.ratelimit import LimiteExcedido, RateLimiter

SYSTEM_PROMPT = (
    "Eres el copiloto de EasyExcel Panel, un panel de datos Excel para un "
    "encargado de operaciones y personal.\n"
    "Responde en espanol, de forma breve y directa (maximo 80 palabras salvo que te pidan mas).\n"
    "REGLAS ESTRICTAS:\n"
    "- Usa SOLO los datos del CONTEXTO entregado; no inventes numeros, nombres ni fechas.\n"
    "- Si un dato no esta en el contexto, digalo claramente en vez de suponerlo.\n"
    "- Los numeros del contexto los calculo el sistema: reproducelos tal cual.\n"
    "- No edites datos ni ejecutes codigo; solo explica, resume y redacta.\n"
    "CUANDO PIDAN UN RESUMEN (\"¿Cómo va el día?\", \"qué hay que gestionar\", "
    "\"estado general\") responde SIEMPRE con este formato, tres secciones:\n"
    "ESTADO GENERAL: una frase con los datos mas relevantes del contexto.\n"
    "URGENTES: las acciones mas importantes o urgentes, hasta 3, cada una con "
    "su dato concreto y por que es urgente. Si no hay ninguna, escribe \"ninguno\".\n"
    "PENDIENTES: puntos no críticos que tambien aparecen en el contexto y que "
    "requieren atencion eventual, lista breve. Si no hay ninguno, escribe \"ninguno\".\n"
    "Ordena por urgencia y basatelo solo en el CONTEXTO.\n"
    "QUE SIGNIFICA CADA CIFRA DE kpis (no mezcles una con otra):\n"
    "- plantilla: total = empleados del Excel; activos = trabajando; bajas = de baja; "
    "completas/parciales = tipo de jornada de los activos.\n"
    "- maquinaria: total = maquinas; operativas = en servicio; vencidas = maquinas con "
    "la revision vencida (siguen contando en operativas, no estan paradas); "
    "proximas30 = revisiones que vencen en 30 dias.\n"
    "- cobertura: por centro, activos = empleados activos del centro; plantilla = "
    "empleados asignados al centro.\n"
    "- calidad: media = puntuacion media de las auditorias; total = auditorias; "
    "conformes = auditorias conformes (las demas no son todas no conformes: no "
    "digas cuantas son no conformes).\n"
    "- vacaciones: hoy = personas de vacaciones hoy; pendientes = solicitudes sin aprobar.\n"
)

AVISO_CORTADA = "\n\n(La respuesta se ha cortado. Vuelve a preguntar.)"

_FALLAS_TRANSPORTE = (httpx.HTTPError, OSError, asyncio.TimeoutError)

logger = logging.getLogger("easyexcel.copiloto")


@dataclass(frozen=True)
class Proveedor:
    nombre: str
    base_url: str
    api_key: str
    modelos: list[str]


class SinClavesError(Exception):
    """No hay ninguna API key configurada en el servidor."""


# Mismo tipo que el resto de límites por IP (subidas incluidas); el nombre
# histórico se conserva porque es el que usan la ruta del copiloto y sus tests.
RateLimitError = LimiteExcedido

_limiter = RateLimiter()
_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()


def proveedores_configurados() -> list[Proveedor]:
    proveedores: list[Proveedor] = []
    if settings.openrouter_api_key:
        proveedores.append(
            Proveedor(
                nombre="openrouter",
                base_url="https://openrouter.ai/api/v1",
                api_key=settings.openrouter_api_key,
                modelos=_modelos(settings.openrouter_models),
            )
        )
    if settings.nvidia_api_key:
        proveedores.append(
            Proveedor(
                nombre="nvidia",
                base_url="https://integrate.api.nvidia.com/v1",
                api_key=settings.nvidia_api_key,
                modelos=_modelos(settings.nvidia_models),
            )
        )
    return proveedores


def _modelos(cadena: str) -> list[str]:
    return [m.strip() for m in cadena.split(",") if m.strip()]


def comprobar_rate(ip: str) -> None:
    _limiter.comprobar(
        ip,
        settings.copiloto_rate_limit,
        settings.copiloto_rate_window_s,
        "consultas al copiloto",
    )


def _mensajes(pregunta: str, contexto: dict[str, Any]) -> list[dict[str, str]]:
    blob = json.dumps(contexto, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    system_content = f"{SYSTEM_PROMPT}\nCONTEXTO (datos reales del sistema):\n{blob}"
    return [
        {"role": "system", "content": system_content},
        {"role": "user", "content": pregunta},
    ]


def _clave_cache(pregunta: str, contexto: dict[str, Any]) -> str:
    blob = json.dumps(
        {"p": pregunta, "c": contexto}, ensure_ascii=False, sort_keys=True
    )
    return hashlib.sha256(blob.encode()).hexdigest()


async def _stream_chat(
    proveedor: Proveedor,
    modelo: str,
    messages: list[dict[str, str]],
    *,
    max_tokens: int,
    timeout: float,
    estado: dict[str, Any] | None = None,
) -> AsyncIterator[str]:
    payload = {
        "model": modelo,
        "messages": messages,
        "max_tokens": max_tokens,
        # T-180: los modelos que razonan gastaban casi todo max_tokens pensando y
        # la respuesta salia cortada. Se pide razonamiento corto.
        "reasoning": {"effort": "low"},
        "stream": True,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + proveedor.api_key,
    }
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, connect=10.0)
    ) as cliente:
        async with cliente.stream(
            "POST",
            f"{proveedor.base_url}/chat/completions",
            json=payload,
            headers=headers,
        ) as respuesta:
            if respuesta.status_code >= 400:
                await respuesta.aread()
                raise httpx.HTTPStatusError(
                    f"HTTP {respuesta.status_code}",
                    request=respuesta.request,
                    response=respuesta,
                )
            async for linea in respuesta.aiter_lines():
                texto = linea.strip()
                if not texto.startswith("data:"):
                    continue
                datos = texto[5:].strip()
                if datos == "[DONE]":
                    break
                try:
                    evento = json.loads(datos)
                except ValueError:
                    continue
                choices = evento.get("choices") or []
                fin = (choices[0] or {}).get("finish_reason") if choices else None
                if fin and estado is not None:
                    estado["finish_reason"] = fin
                delta = (choices[0] or {}).get("delta") or {}
                trozo = delta.get("content")
                if trozo:
                    yield trozo


async def stream_respuesta(
    pregunta: str, contexto: dict[str, Any]
) -> AsyncIterator[dict[str, Any]]:
    proveedores = proveedores_configurados()
    if not proveedores:
        raise SinClavesError(
            "Sin claves de IA: configura OPENROUTER_API_KEY o NVIDIA_API_KEY en backend/.env"
        )

    clave = _clave_cache(pregunta, contexto)
    if clave in _cache:
        entrada = _cache[clave]
        _cache.move_to_end(clave)
        yield {"t": "delta", "c": entrada["texto"]}
        yield {
            "t": "fin",
            "proveedor": entrada["proveedor"],
            "modelo": entrada["modelo"],
            "cache": True,
        }
        return

    messages = _mensajes(pregunta, contexto)
    texto = ""
    usado: tuple[str, str] | None = None
    incompleta = False
    for proveedor in proveedores:
        if usado:
            break
        for modelo in proveedor.modelos:
            trozos: list[str] = []
            estado: dict[str, Any] = {}
            cortada = False
            inicio = time.monotonic()
            try:
                async for trozo in _stream_chat(
                    proveedor,
                    modelo,
                    messages,
                    max_tokens=settings.copiloto_max_tokens,
                    timeout=settings.copiloto_timeout_s,
                    estado=estado,
                ):
                    trozos.append(trozo)
                    yield {"t": "delta", "c": trozo}
            except _FALLAS_TRANSPORTE as exc:
                logger.warning(
                    "copiloto: fallo %s/%s (%s): %s",
                    proveedor.nombre,
                    modelo,
                    type(exc).__name__,
                    str(exc)[:120],
                )
                if not trozos:
                    continue
                cortada = True
            if trozos and estado.get("finish_reason") == "length":
                cortada = True
            if trozos:
                texto = "".join(trozos)
                usado = (proveedor.nombre, modelo)
                incompleta = cortada
                logger.info(
                    "copiloto: respuesta via %s/%s en %.2fs",
                    proveedor.nombre,
                    modelo,
                    time.monotonic() - inicio,
                )
                break
            logger.warning(
                "copiloto: %s/%s devolvio contenido vacio", proveedor.nombre, modelo
            )

    if not usado:
        yield {
            "t": "error",
            "detalle": (
                "Los modelos gratuitos no respondieron (cuota agotada o timeout). "
                "Intentalo de nuevo en unos minutos."
            ),
        }
        return

    if incompleta:
        # T-180: una respuesta cortada no se guarda (la siguiente pregunta igual
        # lo vuelve a intentar) y se avisa en vez de dejar una lista a medias.
        logger.warning("copiloto: respuesta cortada via %s/%s", usado[0], usado[1])
        yield {"t": "delta", "c": AVISO_CORTADA}
        yield {"t": "fin", "proveedor": usado[0], "modelo": usado[1], "cache": False}
        return

    _cache[clave] = {"texto": texto, "proveedor": usado[0], "modelo": usado[1]}
    _cache.move_to_end(clave)
    while len(_cache) > settings.copiloto_cache_size:
        _cache.popitem(last=False)

    yield {"t": "fin", "proveedor": usado[0], "modelo": usado[1], "cache": False}
