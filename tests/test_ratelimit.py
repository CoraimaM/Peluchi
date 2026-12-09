"""Tests de la protección anti-DDoS / anti-fuerza bruta (limitador por IP).

Comprueba el comportamiento del middleware ``RateLimitMiddleware``:

* límite por categoría de ruta (API, autenticación, estáticos),
* respuesta ``429`` con ``Retry-After``,
* recuperación al cerrarse la ventana deslizante,
* rutas exentas (health check),
* uso de ``X-Forwarded-For`` solo detrás de un proxy de confianza,
* desactivación explícita y techo de memoria del limitador.

Ejecutar:  python -m pytest tests/test_ratelimit.py -v
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.ratelimit import SlidingWindowLimiter, rate_limiter

client = TestClient(app)

# Ajustes que cada test puede tocar (se restauran tras cada test)
_AJUSTES = (
    "rate_limit_enabled",
    "rate_limit_window_seconds",
    "rate_limit_max_requests",
    "rate_limit_auth_max_requests",
    "rate_limit_static_max_requests",
    "rate_limit_trust_xff",
    "rate_limit_exempt_paths",
)


@pytest.fixture(scope="module", autouse=True)
def _arrancar_app():
    """Ejecuta el lifespan (create_all + seed) del servidor de test."""
    with client:
        yield


@pytest.fixture(autouse=True)
def _estado_limpio():
    """Cuotas limpias antes de cada test y ajustes restaurados después."""
    originales = {k: getattr(settings, k) for k in _AJUSTES}
    rate_limiter.clear()
    yield
    for k, v in originales.items():
        setattr(settings, k, v)
    rate_limiter.clear()


# --------------------------------------------------------------------------
# Cabeceras y 429
# --------------------------------------------------------------------------
def test_respuestas_llevan_cabeceras_rate_limit():
    settings.rate_limit_max_requests = 10
    r = client.get("/api/products")
    assert r.status_code == 200
    assert r.headers["x-ratelimit-limit"] == "10"
    assert int(r.headers["x-ratelimit-remaining"]) == 9


def test_429_con_retry_after_al_superar_el_limite():
    settings.rate_limit_max_requests = 5
    for _ in range(5):
        assert client.get("/api/products").status_code == 200

    r = client.get("/api/products")
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) >= 1
    assert r.headers["x-ratelimit-remaining"] == "0"
    assert "Demasiadas peticiones" in r.json()["detail"]
    # El bloqueo sigue a la IP: la salud del sistema sigue respondiendo
    assert client.get("/api/health").status_code == 200


def test_ventana_deslizante_se_recupera():
    settings.rate_limit_window_seconds = 1
    settings.rate_limit_max_requests = 3
    for _ in range(3):
        assert client.get("/api/products").status_code == 200
    assert client.get("/api/products").status_code == 429

    time.sleep(1.3)  # la ventana pasa → la IP vuelve a tener cuota
    assert client.get("/api/products").status_code == 200


# --------------------------------------------------------------------------
# Fuerza bruta
# --------------------------------------------------------------------------
def test_fuerza_bruta_de_login_limitada():
    """Tras N intentos fallidos, el endpoint de login devuelve 429."""
    settings.rate_limit_auth_max_requests = 3
    credenciales = {"username": "nadie@peluchi.es", "password": "clave-mala"}

    estados = [
        client.post("/api/auth/login", data=credenciales).status_code
        for _ in range(3)
    ]
    assert estados == [401, 401, 401]

    r = client.post("/api/auth/login", data=credenciales)
    assert r.status_code == 429
    assert "retry-after" in r.headers

    # El registro (misma categoría) también queda bloqueado…
    assert client.post(
        "/api/auth/register",
        json={"email": "x@y.es", "password": "clave1234", "full_name": "X"},
    ).status_code == 429
    # …pero la API general sigue funcionando (cuota aparte)
    assert client.get("/api/products").status_code == 200


# --------------------------------------------------------------------------
# Categorías, exenciones y configuración
# --------------------------------------------------------------------------
def test_health_exento_del_limitador():
    """El health check (usado por Render) nunca consume cuota."""
    settings.rate_limit_max_requests = 2
    for _ in range(30):
        assert client.get("/api/health").status_code == 200


def test_las_categorias_no_comparten_cuota():
    settings.rate_limit_static_max_requests = 3
    settings.rate_limit_max_requests = 2

    # Estáticos (frontend)
    for _ in range(3):
        assert client.get("/").status_code == 200
    assert client.get("/").status_code == 429

    # La API tiene su propia cuota: sigue viva
    for _ in range(2):
        assert client.get("/api/products").status_code == 200
    assert client.get("/api/products").status_code == 429


def test_se_puede_desactivar():
    settings.rate_limit_enabled = False
    settings.rate_limit_max_requests = 1
    for _ in range(50):
        assert client.get("/api/products").status_code == 200


def test_x_forwarded_for_solo_detras_de_un_proxy():
    """Sin proxy, la XFF se ignora; con proxy se usa la última IP (la real)."""
    settings.rate_limit_max_requests = 2

    # Proxy desactivado → la cabecera no separa cuotas
    settings.rate_limit_trust_xff = False
    client.get("/api/products")
    client.get("/api/products")
    r = client.get("/api/products", headers={"X-Forwarded-For": "203.0.113.9"})
    assert r.status_code == 429

    # Proxy activado → cada IP (última de la cadena) tiene su cuota
    rate_limiter.clear()
    settings.rate_limit_trust_xff = True
    a = client.get("/api/products", headers={"X-Forwarded-For": "203.0.113.9"})
    # La primera IP falseada por el atacante no cuenta: manda la última
    b = client.get("/api/products",
                   headers={"X-Forwarded-For": "1.1.1.1, 198.51.100.4"})
    c = client.get("/api/products", headers={"X-Forwarded-For": "203.0.113.9"})
    d = client.get("/api/products", headers={"X-Forwarded-For": "203.0.113.9"})
    assert (a.status_code, b.status_code, c.status_code, d.status_code) == (
        200, 200, 200, 429)


# --------------------------------------------------------------------------
# El propio limitador no puede ser un vector de agotamiento de memoria
# --------------------------------------------------------------------------
def test_memoria_del_limitador_acotada():
    limiter = SlidingWindowLimiter(max_keys=5)
    for i in range(1000):
        permitida, _, _ = limiter.hit(f"ip-{i}", limit=10, window=60)
        assert permitida
        assert len(limiter._hits) <= 5  # nunca supera el techo
