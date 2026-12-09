"""Tests de estrés locales y de protección anti-DDoS (pytest).

Levanta dos servidores Uvicorn temporales con SQLite (fixtures de
``tests/conftest.py``):

* ``servidor_carga``   → limitador **desactivado**: mide la capacidad
  cruda de la aplicación bajo carga sostenida.
* ``servidor_protegido`` → limitador **activado** con cuotas cortas:
  una ráfaga masiva debe ser bloqueada con ``429`` sin tumbar el
  servidor (el test de mitigación de DDoS).

Para el mismo análisis contra el despliegue real (producción) está
``scripts/stress_test.py --target production``.

Ejecutar:

    python -m pytest tests/test_stress_local.py -v
    python -m pytest -m "not stress"          # omitir estrés
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import stress_test  # noqa: E402

try:  # pytest carga tests/conftest.py como "conftest" (modo prepend)
    from conftest import servidor_vivo  # noqa: E402
except ImportError:  # pragma: no cover — modo importlib
    from tests.conftest import servidor_vivo  # noqa: E402

pytestmark = pytest.mark.stress

USUARIOS = 25
DURACION = 6.0       # segundos de carga sostenida
BURBUJA = 200        # peticiones de la ráfaga anti-DDoS


def _ejecutar(coro):
    """Ejecuta una corrutina y devuelve su resultado.

    Si en este hilo ya hay un event loop activo (lo deja la API síncrona de
    Playwright al terminar los tests de UI), ``asyncio.run`` fallaría; en ese
    caso se ejecuta la corrutina en un hilo propio con su propio loop.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


@pytest.fixture(scope="module")
def servidor_carga():
    """Servidor sin limitador → se mide la capacidad real."""
    with servidor_vivo({"RATE_LIMIT_ENABLED": "false"}) as base:
        yield base


@pytest.fixture(scope="module")
def servidor_protegido():
    """Servidor con cuotas cortas para verificar la mitigación de DDoS."""
    with servidor_vivo({
        "RATE_LIMIT_MAX_REQUESTS": "60",
        "RATE_LIMIT_AUTH_MAX_REQUESTS": "15",
        "RATE_LIMIT_STATIC_MAX_REQUESTS": "300",
    }) as base:
        yield base


# --------------------------------------------------------------------------
def test_estrés_local_sostenido(servidor_carga):
    """Carga de lectura durante varios segundos: sin 5xx ni caídas."""
    res = _ejecutar(stress_test.ejecutar_carga(
        servidor_carga, USUARIOS, DURACION, timeout=10))

    assert res.total >= 100, f"solo {res.total} peticiones completadas"
    assert res.error_servidor == 0, (
        f"{res.error_servidor} respuestas 5xx bajo carga")
    assert res.error_red == 0, f"{res.error_red} fallos de red bajo carga"
    assert res.tasa_error <= 0.02, (
        f"tasa de error {res.tasa_error:.1%} > 2 %")
    assert res.percentil(95) <= 1500, (
        f"p95 = {res.percentil(95):.0f} ms > 1500 ms")
    # El servidor sigue vivo tras la carga
    assert _ejecutar(stress_test.comprobar_salud(servidor_carga))


def test_ráfaga_ddos_es_bloqueada_con_429(servidor_protegido):
    """Una descarga masiva debe ser limitada por IP sin tumbar el servicio."""
    res = _ejecutar(stress_test.ejecutar_rafaga(
        servidor_protegido, BURBUJA, timeout=10))

    assert res.total == BURBUJA, f"solo {res.total}/{BURBUJA} peticiones atendidas"
    assert res.limitadas >= 1, (
        "ninguna petición devolvió 429: el servidor NO limita peticiones "
        "(expuesto a ataques de denegación de servicio y fuerza bruta)")
    assert res.error_servidor == 0, (
        f"{res.error_servidor} respuestas 5xx durante la ráfaga")

    # Y después del ataque el servicio responde con normalidad
    assert _ejecutar(stress_test.comprobar_salud(servidor_protegido)), \
        "el servidor no responde tras la ráfaga"
