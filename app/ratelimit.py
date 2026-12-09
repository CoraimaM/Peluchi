"""Limitación de peticiones por IP: protección contra DDoS y fuerza bruta.

Implementa una **ventana deslizante** por IP y por categoría de ruta:

==========  ==========================================================
Categoría   Rutas
==========  ==========================================================
``auth``    ``/api/auth/login|register|refresh|github`` — muy sensible
            a ataques de fuerza bruta e intentos de abuso del OAuth.
``api``     El resto de ``/api/*`` — consultas con coste de base de datos.
``static``  Frontend y estáticos (HTML/CSS/JS/imágenes) — baratos de servir.
==========  ==========================================================

Cuando una IP supera el límite de su categoría responde
``429 Too Many Requests`` con la cabecera ``Retry-After`` (segundos).
Todas las respuestas llevan ``X-RateLimit-Limit`` y
``X-RateLimit-Remaining`` para que los clientes puedan autolimitarse.

Características defensivas del propio limitador:

* Estado **en memoria** y **acotado**: si se llenan las claves se purgan
  las ventanas caducadas y, en el peor caso, el 10 % más antiguo, de modo
  que un ataque con IPs rotatorias no puede agotar la RAM del servidor.
* Operación bloqueada con ``threading.Lock`` (seguro con los threads del
  threadpool de Uvicorn).
* Las rutas exentas (por defecto ``/api/health``, que usa el health check
  de Render) no consumen cuota.
* El prefijo ``X-Forwarded-For`` solo se acepta si
  ``RATE_LIMIT_TRUST_XFF=true`` (detrás de un proxy de confianza como el
  de Render); sin ello se usa la IP TCP real, que es la única fiable.

Activación: ver ``RATE_LIMIT_*`` en :mod:`app/config.py`.
"""

from __future__ import annotations

import json
import math
import threading
import time
from collections import deque

from starlette.datastructures import Headers

from app.config import settings

__all__ = ["RateLimitMiddleware", "SlidingWindowLimiter", "rate_limiter"]

# Rutas con límite propio (fuerza bruta / abuso del OAuth)
AUTH_PREFIXES = (
    "/api/auth/login",
    "/api/auth/register",
    "/api/auth/refresh",
    "/api/auth/github",
)

_TIER_LIMIT_ATTR = {
    "auth": "rate_limit_auth_max_requests",
    "api": "rate_limit_max_requests",
    "static": "rate_limit_static_max_requests",
}


class SlidingWindowLimiter:
    """Ventana deslizante por clave con techo de claves en memoria."""

    def __init__(self, max_keys: int = 50_000) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}
        self._max_keys = max_keys

    def hit(self, key: str, limit: int, window: float) -> tuple[bool, int, int]:
        """Registra una petición.

        Devuelve ``(permitida, peticiones_restantes, retry_after)``.
        """
        now = time.monotonic()
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                if len(self._hits) >= self._max_keys:
                    self._evict(now, window)
                hits = deque()
                self._hits[key] = hits

            cutoff = now - window
            while hits and hits[0] <= cutoff:
                hits.popleft()

            if len(hits) >= limit:
                retry_after = max(1, math.ceil(hits[0] + window - now))
                return False, 0, retry_after

            hits.append(now)
            return True, limit - len(hits), 0

    def clear(self) -> None:
        """Vacía todo el estado (usado por los tests)."""
        with self._lock:
            self._hits.clear()

    # ------------------------------------------------------------------
    def _evict(self, now: float, window: float) -> None:
        """Purga defensiva; se llama con el lock ya adquirido."""
        cutoff = now - window
        caducadas = [k for k, v in self._hits.items() if not v or v[0] <= cutoff]
        for k in caducadas:
            del self._hits[k]
        if len(self._hits) >= self._max_keys:
            # Ni siquiera caducando hay sitio: fuera el 10 % más antiguo.
            orden = sorted(self._hits, key=lambda k: self._hits[k][0] if self._hits[k] else 0)
            for k in orden[: max(1, len(orden) // 10)]:
                del self._hits[k]


rate_limiter = SlidingWindowLimiter()


# --------------------------------------------------------------------------
def _clasificar(path: str) -> str | None:
    """Devuelve la categoría de la ruta o ``None`` si está exenta."""
    if path in settings.rate_limit_exempt_list:
        return None
    if path.startswith(AUTH_PREFIXES):
        return "auth"
    if path.startswith("/api/"):
        return "api"
    return "static"


def _limite_de(categoria: str) -> int:
    return int(getattr(settings, _TIER_LIMIT_ATTR[categoria]))


def _ip_del_cliente(scope: dict, headers: Headers) -> str:
    """IP del cliente; usa X-Forwarded-For solo si el proxy es de confianza."""
    if settings.rate_limit_trust_xff:
        xff = headers.get("x-forwarded-for")
        if xff:
            partes = [p.strip() for p in xff.split(",") if p.strip()]
            if partes:
                # La última es la que añade el proxy de confianza (Render),
                # por lo que no puede ser falseada por el atacante.
                return partes[-1]
    cliente = scope.get("client")
    return cliente[0] if cliente else "desconocido"


class RateLimitMiddleware:
    """Middleware ASGI que aplica el limitador y añade las cabeceras."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        # Solo HTTP (no websockets) y solo si la protección está activada
        if scope["type"] != "http" or not settings.rate_limit_enabled:
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET")
        # Los preflight CORS no llegan a la aplicación: no consumen cuota
        if method == "OPTIONS":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        categoria = _clasificar(scope.get("path", "/"))
        if categoria is None:
            await self.app(scope, receive, send)
            return

        limite = _limite_de(categoria)
        ip = _ip_del_cliente(scope, headers)
        permitida, restantes, retry_after = rate_limiter.hit(
            f"{categoria}:{ip}", limite, settings.rate_limit_window_seconds
        )

        if not permitida:
            await self._rechazar(send, ip, limite, retry_after)
            return

        async def send_con_limites(message) -> None:
            if message["type"] == "http.response.start":
                cabeceras = list(message.get("headers") or [])
                cabeceras.append((b"x-ratelimit-limit", str(limite).encode()))
                cabeceras.append((b"x-ratelimit-remaining", str(restantes).encode()))
                message = {**message, "headers": cabeceras}
            await send(message)

        await self.app(scope, receive, send_con_limites)

    # ------------------------------------------------------------------
    @staticmethod
    async def _rechazar(send, ip: str, limite: int, retry_after: int) -> None:
        cuerpo = json.dumps(
            {
                "detail": (
                    f"Demasiadas peticiones desde tu IP ({ip}). "
                    f"Vuelve a intentarlo en {retry_after} s."
                ),
                "retry_after": retry_after,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 429,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(cuerpo)).encode()),
                    (b"retry-after", str(retry_after).encode()),
                    (b"x-ratelimit-limit", str(limite).encode()),
                    (b"x-ratelimit-remaining", b"0"),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": cuerpo})
