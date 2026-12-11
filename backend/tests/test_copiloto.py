"""Tests del endpoint del copiloto IA (modelos gratuitos conmutable)."""

import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.ai import assistant
from app.core.config import settings
from app.main import app

client = TestClient(app)


class _Ctx:
    def __init__(self) -> None:
        self.llamadas: list[dict[str, Any]] = []


def _fake_stream(texto: str = "Respuesta de prueba.", finish: str = "stop") -> Any:
    async def fake(
        prov: assistant.Proveedor,
        modelo: str,
        messages: list[dict[str, str]],
        *,
        max_tokens: int,
        timeout: float,
        estado: dict[str, Any] | None = None,
    ) -> AsyncIterator[str]:
        yield texto
        if estado is not None:
            estado["finish_reason"] = finish

    return fake


def _fake_falla(status_code: int = 429) -> Any:
    async def fake(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        request = httpx.Request("POST", "https://ejemplo/v1/chat/completions")
        response = httpx.Response(status_code, request=request)
        raise httpx.HTTPStatusError("fallo", request=request, response=response)
        yield ""  # pragma: no cover - convierte la corrutina en async generator

    return fake


@pytest.fixture(autouse=True)
def _limpiar(  # noqa: ANN202
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    assistant._limiter.limpiar()
    assistant._cache.clear()
    monkeypatch.setattr(
        assistant.settings, "openrouter_api_key", "sk-or-test", raising=True
    )
    monkeypatch.setattr(assistant.settings, "nvidia_api_key", "nvapi-test", raising=True)
    yield


def _cuerpo(pregunta: str = "¿Cuántos empleados hay?", contexto: dict | None = None) -> dict:
    return {"pregunta": pregunta, "contexto": contexto or {"hoja": "Empleados"}}


def test_sin_claves_devuelve_503(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(assistant.settings, "openrouter_api_key", "")
    monkeypatch.setattr(assistant.settings, "nvidia_api_key", "")
    response = client.post("/api/v1/copiloto", json=_cuerpo())
    assert response.status_code == 503
    assert "clave" in response.json()["detail"].lower()


def test_stream_ok_devuelve_sse_con_delta_y_fin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(assistant, "_stream_chat", _fake_stream("Hola encargado"))
    response = client.post("/api/v1/copiloto", json=_cuerpo())
    assert response.status_code == 200
    assert "text/event-stream" in response.headers["content-type"]
    eventos = [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]
    textos = [e["c"] for e in eventos if e["t"] == "delta"]
    fin = [e for e in eventos if e["t"] == "fin"]
    assert "".join(textos) == "Hola encargado"
    assert fin and fin[0]["proveedor"] in {"openrouter", "nvidia"}
    assert fin[0]["cache"] is False


def test_openrouter_agotado_cae_en_nvidia(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _Ctx()
    original = _fake_stream("Rescatado")
    # Dos modelos fijos: el test no debe depender de la lista por defecto.
    monkeypatch.setattr(assistant.settings, "openrouter_models", "a:free,b:free")

    async def sel(
        prov: assistant.Proveedor,
        modelo: str,
        messages: list[dict[str, str]],
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        ctx.llamadas.append({"prov": prov.nombre, "modelo": modelo})
        if prov.nombre == "openrouter":
            request = httpx.Request("POST", "https://x/v1")
            response = httpx.Response(429, request=request)
            raise httpx.HTTPStatusError("429", request=request, response=response)
        async for trozo in original(prov, modelo, messages, **kwargs):
            yield trozo

    monkeypatch.setattr(assistant, "_stream_chat", sel)
    response = client.post("/api/v1/copiloto", json=_cuerpo())
    assert response.status_code == 200
    eventos = [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]
    fin = [e for e in eventos if e["t"] == "fin"]
    assert fin, "debe llegar el evento fin"
    assert fin[0]["proveedor"] == "nvidia"
    assert len(ctx.llamadas) == 3


def test_todos_los_proveedores_fallan_emite_evento_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(assistant, "_stream_chat", _fake_falla())
    response = client.post("/api/v1/copiloto", json=_cuerpo())
    eventos = [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]
    errores = [e for e in eventos if e["t"] == "error"]
    assert errores and "detalle" in errores[0]


def test_rate_limit_devuelve_429(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(assistant.settings, "copiloto_rate_limit", 2)
    monkeypatch.setattr(assistant, "_stream_chat", _fake_stream())
    for _ in range(2):
        assert client.post("/api/v1/copiloto", json=_cuerpo()).status_code == 200
    assert client.post("/api/v1/copiloto", json=_cuerpo()).status_code == 429


def test_rate_limit_default_veinte_al_dia() -> None:
    assert settings.copiloto_rate_limit == 20
    assert settings.copiloto_rate_window_s == 86400


def test_rate_limit_mensaje_en_horas(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(assistant.settings, "copiloto_rate_limit", 1)
    monkeypatch.setattr(assistant, "_stream_chat", _fake_stream())
    client.post("/api/v1/copiloto", json=_cuerpo())
    response = client.post("/api/v1/copiloto", json=_cuerpo())
    assert response.status_code == 429
    assert "24 horas" in response.json()["detail"]


def test_rate_limit_separado_por_ip_x_forwarded_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(assistant.settings, "copiloto_rate_limit", 1)
    monkeypatch.setattr(assistant, "_stream_chat", _fake_stream())
    primera = client.post(
        "/api/v1/copiloto",
        json=_cuerpo(),
        headers={"X-Forwarded-For": "203.0.113.9"},
    )
    repetida = client.post(
        "/api/v1/copiloto",
        json=_cuerpo(),
        headers={"X-Forwarded-For": "203.0.113.9"},
    )
    otra_ip = client.post(
        "/api/v1/copiloto",
        json=_cuerpo(),
        headers={"X-Forwarded-For": "203.0.113.10"},
    )
    assert primera.status_code == 200
    assert repetida.status_code == 429
    assert otra_ip.status_code == 200


def test_rate_limit_usa_la_ultima_ip_del_x_forwarded_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """La IP real la añade el proxy al final: la primera posición la controla el cliente."""
    monkeypatch.setattr(assistant.settings, "copiloto_rate_limit", 1)
    monkeypatch.setattr(assistant, "_stream_chat", _fake_stream())
    spoof1 = client.post(
        "/api/v1/copiloto",
        json=_cuerpo(),
        headers={"X-Forwarded-For": "198.51.100.1, 203.0.113.9"},
    )
    spoof2 = client.post(
        "/api/v1/copiloto",
        json=_cuerpo(),
        headers={"X-Forwarded-For": "198.51.100.2, 203.0.113.9"},
    )
    otra_real = client.post(
        "/api/v1/copiloto",
        json=_cuerpo(),
        headers={"X-Forwarded-For": "198.51.100.3, 203.0.113.10"},
    )
    assert spoof1.status_code == 200
    assert spoof2.status_code == 429
    assert otra_real.status_code == 200


def test_rate_limit_purga_ventanas_caducadas() -> None:
    # Cota de memoria: al superar max_ips se purgan las ventanas caducadas.
    assistant._limiter.limpiar()
    vieja = time.monotonic() - 999_999
    for i in range(assistant._limiter.max_ips + 1):
        assistant._limiter._ventanas[f"ip-{i}"] = [vieja]
    assistant.comprobar_rate("nueva.ip")
    assert len(assistant._limiter._ventanas) == 1


def test_cache_evita_segunda_llamada_al_proveedor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _Ctx()
    base = _fake_stream("Valor cacheado")

    async def contar(
        prov: assistant.Proveedor,
        modelo: str,
        messages: list[dict[str, str]],
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        ctx.llamadas.append({"modelo": modelo})
        async for trozo in base(prov, modelo, messages, **kwargs):
            yield trozo

    monkeypatch.setattr(assistant, "_stream_chat", contar)
    primero = client.post("/api/v1/copiloto", json=_cuerpo())
    segundo = client.post("/api/v1/copiloto", json=_cuerpo())
    assert primero.status_code == 200 and segundo.status_code == 200
    assert len(ctx.llamadas) == 1
    eventos_cache = [
        json.loads(line[6:])
        for line in segundo.text.splitlines()
        if line.startswith("data: ")
    ]
    fin_cache = [e for e in eventos_cache if e["t"] == "fin"]
    assert fin_cache and fin_cache[0]["cache"] is True


def test_pregunta_y_contexto_llegan_al_modelo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _Ctx()
    base = _fake_stream("ok")

    async def capturar(
        prov: assistant.Proveedor,
        modelo: str,
        messages: list[dict[str, str]],
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        ctx.llamadas.append({"messages": messages})
        async for trozo in base(prov, modelo, messages, **kwargs):
            yield trozo

    monkeypatch.setattr(assistant, "_stream_chat", capturar)
    client.post(
        "/api/v1/copiloto",
        json=_cuerpo(
            pregunta="¿Cuántos están de vacaciones?",
            contexto={"hoja": "Empleados", "kpis": [{"label": "Total", "value": 215}]},
        ),
    )
    messages = ctx.llamadas[0]["messages"]
    system = messages[0]["content"]
    assert messages[-1]["content"] == "¿Cuántos están de vacaciones?"
    assert "215" in system and "Empleados" in system
    assert messages[0]["role"] == "system"


def test_max_tokens_cubre_el_razonamiento_del_resumen() -> None:
    # north-mini entra en modo razonamiento con la pregunta del resumen:
    # con 600 tokens se agota el presupuesto antes de emitir contenido
    # (finish_reason=length, medido 2026-10-07 con el contexto real del demo)
    assert settings.copiloto_max_tokens >= 1500


def test_prompt_estructura_el_resumen_del_dia() -> None:
    prompt = assistant.SYSTEM_PROMPT.lower()
    # la pregunta generica "¿Cómo va el día?" debe recibir un resumen jerarquizado
    assert "estado general" in prompt
    assert "urgente" in prompt
    assert "no crítico" in prompt or "no critico" in prompt
    assert "atención" in prompt or "atencion" in prompt
    # el formato es explicito con etiquetas para que el modelo lo siga
    assert "estado general:" in prompt
    assert "urgentes:" in prompt
    assert "pendientes:" in prompt
    assert "ninguno" in prompt


def test_pregunta_vacia_devuelve_422() -> None:
    response = client.post("/api/v1/copiloto", json={"pregunta": "", "contexto": {}})
    assert response.status_code == 422


def test_contexto_gigante_devuelve_422() -> None:
    response = client.post(
        "/api/v1/copiloto",
        json={"pregunta": "hola", "contexto": {"bloat": "x" * 70_000}},
    )
    assert response.status_code == 422


def test_el_prompt_explica_que_las_vencidas_no_son_maquinas_paradas() -> None:
    # T-180: el asistente decía «15 revisiones vencidas de 30: solo 23 operativas».
    from app.ai.assistant import SYSTEM_PROMPT

    assert "vencidas = maquinas con la revision vencida" in SYSTEM_PROMPT
    assert "cobertura" in SYSTEM_PROMPT


def _eventos(response: Any) -> list[dict[str, Any]]:
    lineas = response.text.splitlines()
    return [json.loads(line[6:]) for line in lineas if line.startswith("data: ")]


def test_respuesta_cortada_avisa_y_no_se_guarda_en_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # T-180: con max_tokens agotado razonando, «¿Cómo va el día?» acababa en «- 1»
    # y esa respuesta a medias se servía desde la caché a todos los visitantes.
    monkeypatch.setattr(assistant, "_stream_chat", _fake_stream("URGENTES:\n- 1", "length"))
    primera = _eventos(client.post("/api/v1/copiloto", json=_cuerpo("¿Cómo va el día?")))
    texto = "".join(e["c"] for e in primera if e["t"] == "delta")
    assert texto.endswith(assistant.AVISO_CORTADA)
    segunda = _eventos(client.post("/api/v1/copiloto", json=_cuerpo("¿Cómo va el día?")))
    assert [e for e in segunda if e["t"] == "fin"][0]["cache"] is False
