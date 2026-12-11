"""El libro demo cerámico (ADR-0008) debe traer lo que el panel lee de él."""

from io import BytesIO

from openpyxl import load_workbook

from app.core.demo import _generate_ceramica_demo


def _hoja(nombre: str) -> list[tuple]:
    wb = load_workbook(BytesIO(_generate_ceramica_demo()), read_only=True)
    return list(wb[nombre].iter_rows(values_only=True))


def test_auditorias_trae_puntuacion_numerica_para_el_kpi_de_calidad():
    filas = _hoja("Auditorias")
    cabecera = filas[0]
    assert "Puntuacion" in cabecera
    i = cabecera.index("Puntuacion")
    puntuaciones = [f[i] for f in filas[1:]]
    assert len(puntuaciones) == 30
    assert all(isinstance(p, int) and 0 <= p <= 100 for p in puntuaciones)


def test_la_puntuacion_es_coherente_con_el_resultado():
    filas = _hoja("Auditorias")
    cabecera = filas[0]
    ir, ip = cabecera.index("Resultado"), cabecera.index("Puntuacion")
    for f in filas[1:]:
        if f[ir] == "Conforme":
            assert f[ip] >= 90
        elif f[ir] == "No conforme":
            assert f[ip] < 80


def test_generar_el_demo_es_determinista():
    assert _hoja("Empleados") == _hoja("Empleados")


def _por_cabecera(nombre: str) -> list[dict]:
    filas = _hoja(nombre)
    return [dict(zip(filas[0], f, strict=True)) for f in filas[1:]]


def test_plantilla_asignada_de_cada_centro_son_sus_empleados():
    # T-180: era un número al azar (151 personas para 50 empleados) y el asistente
    # contaba «Laboratorio de Calidad con 0 activos de 30 asignados».
    empleados = _por_cabecera("Empleados")
    for c in _por_cabecera("Centros"):
        suyos = [e for e in empleados if e["Centro Coste"] == c["ID Centro"]]
        assert c["Plantilla Asignada"] == len(suyos), c["Nombre"]
        assert suyos, f"{c['Nombre']} no tiene a nadie"


def test_las_cifras_del_resumen_no_cambian():
    # El vídeo y la web enseñan estas cifras de la demo: el arreglo no debe moverlas.
    empleados = _por_cabecera("Empleados")
    assert len(empleados) == 50
    assert sum(e["Estado"] == "Activo" for e in empleados) == 32
    assert sum(e["Estado"] == "Baja" for e in empleados) == 10
    maquinas = _por_cabecera("Maquinaria")
    assert len(maquinas) == 30
    assert sum(m["Estado"] == "Operativa" for m in maquinas) == 23
