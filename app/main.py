"""Peluchi API — Tienda de peluches de coleccionista.

FastAPI + PostgreSQL + JWT/OAuth2 (GitHub).

Arranque:
    uvicorn app.main:app --reload
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.database import SessionLocal, init_db
from app.ratelimit import RateLimitMiddleware
from app.routers import admin, auth, cart, orders, products, users
from app.seed import seed

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"

# ---------------------------------------------------------------------------
# FastAPI serializa las respuestas de los endpoints SÍNCRONOS en el threadpool
# (`serialize_response` -> `run_in_threadpool(field.validate)`). Bajo ráfagas de
# peticiones eso provoca un deadlock: los hilos del threadpool quedan todos
# ocupados por endpoints esperando una conexión del pool de BD, y la
# serialización de las peticiones que ya terminaron (que siguen reteniendo su
# conexión) espera un hilo libre que nunca llega. Se fuerza la validación en
# línea, igual que FastAPI ya hace con los endpoints asíncronos: pydantic
# valida en microsegundos y así ninguna petición espera un hilo del pool
# mientras retiene una conexión de BD.
import fastapi.routing as _fastapi_routing  # noqa: E402

_orig_serialize_response = _fastapi_routing.serialize_response


async def _serialize_response_inline(**kwargs):
    kwargs["is_coroutine"] = True
    return await _orig_serialize_response(**kwargs)


_fastapi_routing.serialize_response = _serialize_response_inline
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Crea las tablas y carga el catálogo de ejemplo la primera vez."""
    init_db()
    db = SessionLocal()
    try:
        seed(db)
    finally:
        db.close()
    yield


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description=(
        "API REST de una tienda de peluches de coleccionista con autenticación "
        "JWT + OAuth2 (GitHub), carrito, pedidos y panel de administración."
    ),
    lifespan=lifespan,
    docs_url="/docs",
    openapi_url="/openapi.json",
)

# Protección anti-DDoS: limitación de peticiones por IP (429 + Retry-After).
# Se añade ANTES que CORS para que las respuestas 429 también lleven sus
# cabeceras (CORS queda como middleware exterior).
app.add_middleware(RateLimitMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Caché: sin cabecera Cache-Control el navegador aplica caché heurística
# (10 % de la edad del archivo) y tras un despliegue puede seguir mostrando
# el frontend ANTIGUO. Con `no-cache` siempre revalida con ETag (respuesta
# 304 barata) y los cambios se ven en cuanto se despliegan.
@app.middleware("http")
async def cache_revalida_siempre(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("Cache-Control", "no-cache")
    return response

# --------------------------------------------------------------------------
# Rutas de la API
# --------------------------------------------------------------------------
app.include_router(auth.router)
app.include_router(products.router)
app.include_router(cart.router)
app.include_router(orders.router)
app.include_router(users.router)
app.include_router(admin.router)


@app.get("/api/health", tags=["Sistema"])
def health() -> dict:
    """Comprobación de vida de la API."""
    return {"status": "ok", "app": settings.app_name, "version": settings.app_version}


# --------------------------------------------------------------------------
# Frontend estático (HTML/CSS/JS puro) servido por la misma app
# --------------------------------------------------------------------------
app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/{page_name}.html", include_in_schema=False)
def page(page_name: str) -> FileResponse:
    """Sirve cualquier página del frontend (login.html, tienda.html, ...)."""
    target = FRONTEND_DIR / f"{page_name}.html"
    if not target.is_file():
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Página no encontrada")
    return FileResponse(target)
