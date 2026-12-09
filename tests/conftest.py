"""Configuración compartida de los tests de Peluchi.

Proporciona:

* **Base de datos SQLite nueva por sesión** en un directorio temporal:
  los tests son repetibles (no acumulan usuarios/pedidos entre
  ejecuciones) y no tocan PostgreSQL.
* :func:`servidor_vivo` — arranca un servidor Uvicorn real en un puerto
  libre (para los tests de navegador y los de estrés).
* Fixtures de **Playwright** (Chromium headless) con captura de errores
  de JavaScript por página.
"""

from __future__ import annotations

import atexit
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]

# ---------------------------------------------------------------------------
# Entorno de tests: DEBE fijarse antes de importar cualquier módulo de `app`
# (los módulos de test lo complementan con os.environ.setdefault).
# ---------------------------------------------------------------------------
_SESION = Path(tempfile.mkdtemp(prefix="peluchi-pytest-"))
atexit.register(shutil.rmtree, _SESION, ignore_errors=True)
os.environ["DATABASE_URL"] = f"sqlite:///{_SESION / 'tests.db'}"


# ---------------------------------------------------------------------------
# Servidores Uvicorn reales
# ---------------------------------------------------------------------------
def _puerto_libre() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def servidor_vivo(env_extra: dict[str, str] | None = None, timeout: float = 90.0):
    """Context manager que levanta ``uvicorn app.main:app`` y espera su health.

    Cada servidor usa su propia base SQLite temporal. Al salir se termina
    el proceso. Si no arranca, lanza RuntimeError con el log adjunto.
    """
    puerto = _puerto_libre()
    db = _SESION / f"server-{puerto}.db"
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{db}", **(env_extra or {})}
    log_path = _SESION / f"server-{puerto}.log"

    with open(log_path, "w+", encoding="utf-8", errors="replace") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app",
             "--host", "127.0.0.1", "--port", str(puerto),
             "--log-level", "warning"],
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        base_url = f"http://127.0.0.1:{puerto}"
        ultimo_error = ""
        try:
            limite = time.monotonic() + timeout
            while time.monotonic() < limite:
                if proc.poll() is not None:
                    break
                try:
                    r = httpx.get(f"{base_url}/api/health", timeout=2.0)
                    if r.status_code == 200:
                        yield base_url
                        return
                except Exception as exc:  # aún arrancando
                    ultimo_error = str(exc)
                time.sleep(0.25)

            log.seek(0)
            raise RuntimeError(
                f"El servidor no respondió en {timeout:.0f}s "
                f"(último error: {ultimo_error})\n--- log ---\n{log.read()}"
            )
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


@pytest.fixture(scope="session")
def servidor():
    """Servidor de pruebas para tests de navegador.

    Límites de peticiones holgados: los tests de UI hacen cientos de
    peticiones legítimas y no deben tropezar con el limitador (la
    protección en sí misma se testea en ``test_ratelimit.py``).
    """
    with servidor_vivo({
        "RATE_LIMIT_MAX_REQUESTS": "100000",
        "RATE_LIMIT_AUTH_MAX_REQUESTS": "100000",
        "RATE_LIMIT_STATIC_MAX_REQUESTS": "100000",
    }) as base_url:
        yield base_url


# ---------------------------------------------------------------------------
# Playwright
# ---------------------------------------------------------------------------
@pytest.fixture(scope="session")
def playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        pytest.skip("Playwright no instalado → pip install playwright")
    with sync_playwright() as pw:
        yield pw


@pytest.fixture(scope="session")
def navegador(playwright):
    try:
        nav = playwright.chromium.launch()
    except Exception as exc:
        pytest.skip(
            "Chromium no disponible → "
            f"python -m playwright install chromium ({exc})"
        )
    yield nav
    nav.close()


@pytest.fixture(scope="session")
def log_errores_js() -> list[str]:
    """Acumula errores de JavaScript de todas las páginas visitadas."""
    return []


@pytest.fixture()
def page(navegador, servidor, log_errores_js):
    """Página nueva por test (contexto aislado, sin sesión arrastrada)."""
    ctx = navegador.new_context(
        viewport={"width": 1366, "height": 900},
        base_url=servidor,
        # Locale fijo: el frontend formatea precios y fechas según el idioma
        # del navegador; sin esto los tests dependen del SO (es-ES en local,
        # en-US en los runners de GitHub Actions).
        locale="es-ES",
    )
    p = ctx.new_page()
    p.set_default_timeout(15_000)

    def _pageerror(exc):
        log_errores_js.append(f"[pageerror] {exc}")

    def _console(msg):
        if msg.type != "error":
            return
        texto = msg.text
        # El favicon inexistente no es un fallo de la aplicación
        if "favicon" in texto:
            return
        # Chromium vuelca a consola cualquier respuesta HTTP no-2xx
        # ("Failed to load resource: ..."). Esos estados se validan
        # explícitamente en cada test (y aquí abajo con _respuesta);
        # contarlos aquí ensuciaría pruebas como login inválido (401).
        if texto.startswith("Failed to load resource"):
            return
        log_errores_js.append(f"[console] {texto}")

    def _respuesta(resp):
        # Un CSS/JS/imagen devuelto con error = página rota
        if resp.status >= 400 and resp.request.resource_type in (
            "script", "stylesheet", "image", "font"
        ):
            log_errores_js.append(f"[recurso {resp.status}] {resp.url}")

    p.on("pageerror", _pageerror)
    p.on("console", _console)
    p.on("response", _respuesta)
    yield p
    ctx.close()
