"""Tests de estrés y de protección anti-DDoS de Peluchi.

Dos modos:

* **Carga** (por defecto): N clientes artificiales durante T segundos
  contra un escenario mixto de solo lectura (API + frontend). Mide RPS,
  latencias (p50/p95/p99) y desglose de códigos, y sale con código 1 si
  se superan los umbrales de errores o de latencia.

* **Ráfaga anti-DDoS** (``--ddos``): descarga masiva e inmediata
  (intentos de login fallidos + catálogo) para comprobar que el
  limitador por IP responde ``429`` y que el servidor sigue vivo.

Destinos:

* ``--target local``      -> http://127.0.0.1:8000; si no hay servidor,
  levanta uno temporal con SQLite. Para medir capacidad *cruda* se
  arranca con el limitador desactivado; si ya había un servidor
  corriendo se usa tal cual (con su limitador: los 429 se informan
  aparte, nunca como error).
* ``--target production`` -> https://peluchi-api.onrender.com (despierta
  el servicio si está dormido). Solo lectura y con cifras contenidas,
  para no castigar la base de datos compartida.

Ejemplos::

    python scripts/stress_test.py --target local
    python scripts/stress_test.py --target local --users 60 --duration 30
    python scripts/stress_test.py --target production
    python scripts/stress_test.py --target local --ddos
    python scripts/stress_test.py --target production --ddos --burst 120
    python scripts/stress_test.py --target local --json informe.json

Códigos de salida: 0 = correcto · 1 = umbral superado · 2 = error de setup
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]

PRODUCTION = "https://peluchi-api.onrender.com"
LOCAL = "http://127.0.0.1:8000"

# Escenario de carga: (peso, método, plantilla)
ESCENARIO = [
    (10, "GET", "/api/health"),
    (30, "GET", "/api/products?page={pagina}&per_page=12"),
    (20, "GET", "/api/products?q={q}"),
    (10, "GET", "/api/categories"),
    (15, "GET", "/"),
    (10, "GET", "/tienda.html"),
    (5,  "GET", "/api/products/{slug}"),
]
PAGINAS = [1, 2, 3, 4, 5]
QUERYS = ["oso", "peluche", "gato", "kawaii"]
SLUG = "oso-vintage-serie-1950-30cm"

UA = "PeluchiStressTest/1.0"


# --------------------------------------------------------------------------
# Resultados
# --------------------------------------------------------------------------
@dataclass
class Resultado:
    total: int = 0
    ok: int = 0
    limitadas: int = 0          # 429 -> el limitador hizo su trabajo
    error_cliente: int = 0      # 4xx distintos de 429
    error_servidor: int = 0     # 5xx
    error_red: int = 0          # timeout / conexión rechazada
    latencias: list[float] = field(default_factory=list)
    inicio: float = 0.0
    fin: float = 0.0

    def registrar(self, status: int, latencia_ms: float) -> None:
        self.total += 1
        self.latencias.append(latencia_ms)
        if status == 0:
            self.error_red += 1
        elif 200 <= status < 400:
            self.ok += 1
        elif status == 429:
            self.limitadas += 1
        elif 400 <= status < 500:
            self.error_cliente += 1
        else:
            self.error_servidor += 1

    # ------------------------------------------------------------------
    @property
    def duracion(self) -> float:
        return max(0.001, self.fin - self.inicio)

    @property
    def rps(self) -> float:
        return self.total / self.duracion

    @property
    def tasa_error(self) -> float:
        """Errores que NO son bloqueo del limitador (5xx + red)."""
        if not self.total:
            return 1.0
        return (self.error_servidor + self.error_red) / self.total

    @property
    def tasa_bloqueo(self) -> float:
        return self.limitadas / self.total if self.total else 0.0

    def percentil(self, p: float) -> float:
        if not self.latencias:
            return 0.0
        orden = sorted(self.latencias)
        idx = min(len(orden) - 1, int(round((p / 100) * (len(orden) - 1))))
        return orden[idx]

    def como_dict(self) -> dict:
        return {
            "total": self.total,
            "rps": round(self.rps, 1),
            "ok": self.ok,
            "bloqueadas_429": self.limitadas,
            "error_cliente_4xx": self.error_cliente,
            "error_servidor_5xx": self.error_servidor,
            "error_red": self.error_red,
            "tasa_error": round(self.tasa_error, 4),
            "tasa_bloqueo": round(self.tasa_bloqueo, 4),
            "latencia_ms": {
                "min": round(min(self.latencias), 1) if self.latencias else 0,
                "media": round(sum(self.latencias) / len(self.latencias), 1)
                if self.latencias else 0,
                "p50": round(self.percentil(50), 1),
                "p95": round(self.percentil(95), 1),
                "p99": round(self.percentil(99), 1),
                "max": round(max(self.latencias), 1) if self.latencias else 0,
            },
            "duracion_s": round(self.duracion, 1),
        }


# --------------------------------------------------------------------------
# Helpers de red / servidor
# --------------------------------------------------------------------------
def _salud(base: str, timeout: float = 5.0) -> bool:
    try:
        return httpx.get(f"{base}/api/health", timeout=timeout).status_code == 200
    except Exception:
        return False


def _despertar_produccion(base: str, max_espera: float = 180.0) -> bool:
    """Render duerme el servicio gratis: espera a que responda."""
    limite = time.monotonic() + max_espera
    intento = 0
    while time.monotonic() < limite:
        intento += 1
        try:
            r = httpx.get(f"{base}/api/health", timeout=60.0)
            if r.status_code == 200:
                if intento > 1:
                    print("  servicio despierto OK")
                return True
        except Exception as exc:
            if intento == 1:
                print(f"  despertando el servicio (puede tardar ~60 s)… ({exc})")
            elif intento % 5 == 0:
                print("  aún dormido, esperando…")
        time.sleep(4)
    return False


def _puerto_libre() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _arrancar_local(rate_limit: bool) -> tuple[subprocess.Popen, str, Path]:
    """Levanta un servidor temporal (SQLite) y espera a su health."""
    puerto = _puerto_libre()
    db = Path(tempfile.gettempdir()) / f"peluchi-stress-{puerto}.db"
    if db.exists():
        db.unlink()
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite:///{db}",
        "RATE_LIMIT_ENABLED": "true" if rate_limit else "false",
    }
    log_path = Path(tempfile.gettempdir()) / f"peluchi-stress-{puerto}.log"
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(puerto), "--log-level", "warning"],
        cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{puerto}"
    for _ in range(120):
        if proc.poll() is not None:
            break
        if _salud(base, timeout=2):
            return proc, base, db
        time.sleep(0.25)
    proc.terminate()
    raise RuntimeError(f"El servidor temporal no arrancó (log: {log_path})")


def _limitador_activo(base: str) -> str:
    try:
        r = httpx.get(f"{base}/api/products?per_page=1", timeout=10)
        limite = r.headers.get("x-ratelimit-limit")
        if limite:
            return f"ACTIVO (límite {limite} peticiones/min por IP y categoría)"
        return "desactivado"
    except Exception:
        return "desconocido"


def _limite_categoria(base: str, ruta: str, metodo: str = "GET",
                      **kwargs) -> int | None:
    """Límite (peticiones/min) que anuncia el limitador en la categoría de `ruta`."""
    try:
        r = httpx.request(metodo, f"{base}{ruta}", timeout=10, **kwargs)
        v = r.headers.get("x-ratelimit-limit")
        return int(v) if v and str(v).isdigit() else None
    except Exception:
        return None


def _ruta_aleatoria(rng: random.Random) -> tuple[str, str]:
    peso_total = sum(w for w, _, _ in ESCENARIO)
    sorteo = rng.uniform(0, peso_total)
    acumulado = 0.0
    for peso, metodo, plantilla in ESCENARIO:
        acumulado += peso
        if sorteo <= acumulado:
            ruta = plantilla.format(
                pagina=rng.choice(PAGINAS), q=rng.choice(QUERYS), slug=SLUG
            )
            return metodo, ruta
    return "GET", "/api/health"


# --------------------------------------------------------------------------
# Modo carga
# --------------------------------------------------------------------------
async def ejecutar_carga(base: str, usuarios: int, duracion: float,
                         timeout: float) -> Resultado:
    res = Resultado()
    stop = asyncio.Event()
    respuestas: list[tuple[float, int]] = []

    limites = httpx.Limits(max_connections=max(50, usuarios + 20))
    async with httpx.AsyncClient(
        base_url=base, timeout=timeout, limits=limites,
        headers={"User-Agent": UA},
    ) as cliente:

        async def trabajador(semilla: int) -> None:
            rng = random.Random(semilla)
            while not stop.is_set():
                metodo, ruta = _ruta_aleatoria(rng)
                t0 = time.perf_counter()
                try:
                    r = await cliente.request(metodo, ruta)
                    respuestas.append(((time.perf_counter() - t0) * 1000, r.status_code))
                except Exception:
                    respuestas.append(((time.perf_counter() - t0) * 1000, 0))

        res.inicio = time.perf_counter()
        tareas = [asyncio.create_task(trabajador(i)) for i in range(usuarios)]
        await asyncio.sleep(duracion)
        stop.set()
        await asyncio.gather(*tareas, return_exceptions=True)
        res.fin = time.perf_counter()

    for latencia, status in respuestas:
        res.registrar(status, latencia)
    return res


def informar_carga(res: Resultado, args, base: str) -> None:
    total = res.total or 1
    print(f"\n  Peticiones        : {res.total} en {res.duracion:.1f} s "
          f"-> {res.rps:.1f} req/s")
    print(f"  2xx correctas     : {res.ok} ({100 * res.ok / total:.1f} %)")
    print(f"  429 bloqueadas    : {res.limitadas} ({100 * res.tasa_bloqueo:.1f} %)"
          f"{'  <- limitador anti-DDoS activo' if res.limitadas else ''}")
    print(f"  4xx otras         : {res.error_cliente} "
          f"({100 * res.error_cliente / total:.1f} %)")
    print(f"  5xx servidor      : {res.error_servidor} "
          f"({100 * res.error_servidor / total:.1f} %)")
    print(f"  fallos de red     : {res.error_red} "
          f"({100 * res.error_red / total:.1f} %)")
    lat = res.como_dict()["latencia_ms"]
    print(f"  Latencia (ms)     : min {lat['min']} · media {lat['media']} · "
          f"p50 {lat['p50']} · p95 {lat['p95']} · p99 {lat['p99']} · max {lat['max']}")

    motivos = []
    if res.tasa_error > args.max_error_rate:
        motivos.append(
            f"tasa de error {res.tasa_error:.1%} > umbral {args.max_error_rate:.1%}")
    if res.percentil(95) > args.max_p95:
        motivos.append(
            f"p95 {res.percentil(95):.0f} ms > umbral {args.max_p95:.0f} ms")
    if res.total < 50:
        motivos.append(f"solo {res.total} peticiones completadas")

    if motivos:
        print("\n  FALLO UMBRAL SUPERADO: " + "; ".join(motivos))
    else:
        print(f"\n  OK CORRECTO (errores <= {args.max_error_rate:.0%}, "
              f"p95 <= {args.max_p95} ms)")


# --------------------------------------------------------------------------
# Modo ráfaga anti-DDoS
# --------------------------------------------------------------------------
async def ejecutar_rafaga(base: str, burbuja: int, timeout: float) -> Resultado:
    """Descarga masiva: 1/3 logins fallidos (fuerza bruta) + 2/3 lecturas."""
    res = Resultado()
    tareas: list = []

    limites = httpx.Limits(max_connections=max(100, burbuja + 20))
    async with httpx.AsyncClient(
        base_url=base, timeout=timeout, limits=limites,
        headers={"User-Agent": UA}, follow_redirects=False,
    ) as cliente:

        async def enviar(metodo: str, ruta: str, **kwargs) -> None:
            t0 = time.perf_counter()
            try:
                r = await cliente.request(metodo, ruta, **kwargs)
                res.registrar(r.status_code, (time.perf_counter() - t0) * 1000)
            except Exception:
                res.registrar(0, (time.perf_counter() - t0) * 1000)

        rng = random.Random(7)
        res.inicio = time.perf_counter()
        for i in range(burbuja):
            if i % 3 == 0:
                # Fuerza bruta contra el endpoint de login (sin escrituras)
                tareas.append(asyncio.create_task(enviar(
                    "POST", "/api/auth/login",
                    data={"username": f"atacante{i}@evil.es", "password": "123456"},
                )))
            else:
                metodo, ruta = _ruta_aleatoria(rng)
                tareas.append(asyncio.create_task(enviar(metodo, ruta)))
        await asyncio.gather(*tareas, return_exceptions=True)
        res.fin = time.perf_counter()

    return res


async def comprobar_salud(base: str, intentos: int = 5) -> bool:
    async with httpx.AsyncClient(headers={"User-Agent": UA}) as cliente:
        for _ in range(intentos):
            try:
                r = await cliente.get(f"{base}/api/health", timeout=10)
                if r.status_code == 200:
                    return True
            except Exception:
                pass
            await asyncio.sleep(1)
    return False


def informar_rafaga(res: Resultado, burbuja: int, salud_ok: bool) -> int:
    total = res.total or 1
    print(f"\n  Ráfaga            : {burbuja} peticiones en {res.duracion:.2f} s "
          f"({burbuja / max(res.duracion, 0.001):.0f} req/s)")
    print(f"  2xx/401 procesadas: {res.ok + res.error_cliente} "
          f"({100 * (res.ok + res.error_cliente) / total:.1f} %)")
    print(f"  429 bloqueadas    : {res.limitadas} "
          f"({100 * res.limitadas / total:.1f} %)  <- el limitador respondió")
    print(f"  5xx servidor      : {res.error_servidor}")
    print(f"  fallos de red     : {res.error_red}")
    print(f"  Salud tras la ráfaga: {'200 OK' if salud_ok else 'NO RESPONDE FALLO'}")

    motivos = []
    if res.limitadas == 0:
        motivos.append("ninguna petición fue bloqueada con 429: "
                       "el servidor NO está limitando peticiones (expuesto a DDoS)")
    if res.error_servidor:
        motivos.append(f"{res.error_servidor} respuestas 5xx durante la ráfaga")
    if res.error_red / total > 0.10:
        motivos.append(f"{res.error_red} fallos de red "
                       f"({100 * res.error_red / total:.0f} %) durante la ráfaga")
    if not salud_ok:
        motivos.append("el servidor no responde después del ataque")

    if motivos:
        print("\n  FALLO PROTECCIÓN INSUFICIENTE: " + "; ".join(motivos))
        return 1
    print("\n  OK CORRECTO: la ráfaga se bloqueó con 429 y el servidor siguió vivo")
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Tests de estrés y anti-DDoS de Peluchi",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--target", choices=["local", "production"], default="local",
                   help="destino del test")
    p.add_argument("--base-url", default=None,
                   help="URL propia (sobrescribe --target)")
    p.add_argument("--users", type=int, default=None,
                   help="clientes concurrentes (local: 40 · producción: 6)")
    p.add_argument("--duration", type=float, default=None,
                   help="segundos de carga (local: 20 · producción: 15)")
    p.add_argument("--timeout", type=float, default=None,
                   help="timeout por petición (local: 10 · producción: 30)")
    p.add_argument("--ddos", action="store_true",
                   help="modo ráfaga anti-DDoS en lugar de carga sostenida")
    p.add_argument("--burst", type=int, default=None,
                   help="peticiones de la ráfaga; por defecto se ajusta al "
                        "límite del servidor para garantizar los 429")
    p.add_argument("--keep-rate-limit", action="store_true",
                   help="al levantar el servidor local, mantener el limitador "
                        "(por defecto se desactiva para medir capacidad cruda)")
    p.add_argument("--max-error-rate", type=float, default=None,
                   help="umbral de errores 5xx+red (local: 0.02 · prod: 0.05)")
    p.add_argument("--max-p95", type=float, default=None,
                   help="umbral de latencia p95 en ms (local: 1500 · prod: 5000)")
    p.add_argument("--json", default=None, help="ruta para guardar el informe JSON")
    args = p.parse_args(argv)
    args.burst_manual = args.burst is not None
    return args


def _aplicar_defaults(args: argparse.Namespace) -> None:
    prod = args.target == "production" and not args.base_url
    args.users = args.users if args.users is not None else (6 if prod else 40)
    args.duration = args.duration if args.duration is not None else (15 if prod else 20)
    args.timeout = args.timeout if args.timeout is not None else (30 if prod else 10)
    args.burst = args.burst if args.burst is not None else (120 if prod else 300)
    args.max_error_rate = (args.max_error_rate if args.max_error_rate is not None
                           else (0.05 if prod else 0.02))
    args.max_p95 = args.max_p95 if args.max_p95 is not None else (5000 if prod else 1500)
    args.es_produccion = prod
    args.base = args.base_url or (PRODUCTION if prod else LOCAL)


def main(argv=None) -> int:
    args = parse_args(argv)
    _aplicar_defaults(args)

    proc = None
    db_temp = None

    print(f"== Peluchi · test de {'ráfaga anti-DDoS' if args.ddos else 'estrés'} · "
          f"{args.target} ==")
    print(f"  Destino: {args.base}")

    try:
        # --- Preparación del destino -----------------------------------
        if args.es_produccion:
            print("  Comprobando que el servicio esté despierto…")
            if not _despertar_produccion(args.base):
                print("  FALLO No se pudo contactar con producción "
                      "(¿URL incorrecta o servicio caído?)")
                return 2
        elif not _salud(args.base, timeout=2):
            rate_limit = args.ddos or args.keep_rate_limit
            print(f"  No hay servidor en {args.base}; levantando uno temporal "
                  f"(limitador {'ACTIVO' if rate_limit else 'desactivado'})…")
            try:
                proc, args.base, db_temp = _arrancar_local(rate_limit)
            except Exception as exc:
                print(f"  FALLO {exc}")
                return 2
            print(f"  Servidor temporal listo: {args.base}")

        print(f"  Limitador de peticiones: {_limitador_activo(args.base)}")

        # La ráfaga envía 1/3 de fuerza bruta contra /api/auth/login: si no
        # supera el límite de la categoría auth no se dispara ningún 429.
        # Se dimensiona en función del límite real que anuncia el servidor
        # (la sonda consumirá 1 de esas peticiones, sin importancia).
        if args.ddos and not args.burst_manual:
            limite_auth = _limite_categoria(
                args.base, "/api/auth/login", metodo="POST",
                data={"username": "sondeo@limite.es", "password": "x"},
            )
            if limite_auth:
                args.burst = min(3 * (limite_auth + 60), 600)
                print(f"  Ráfaga ajustada al límite de auth ({limite_auth}/min): "
                      f"{args.burst} peticiones")

        # --- Ejecución --------------------------------------------------
        if args.ddos:
            res = asyncio.run(ejecutar_rafaga(args.base, args.burst, args.timeout))
            salud_ok = asyncio.run(comprobar_salud(args.base))
            codigo = informar_rafaga(res, args.burst, salud_ok)
            informe = {"modo": "ddos", "base": args.base,
                       "limitador": _limitador_activo(args.base),
                       "resultado": res.como_dict(), "salud_tras_ataque": salud_ok}
        else:
            modo = "carga sostenida"
            print(f"  Escenario: solo lectura · {modo} · {args.users} clientes "
                  f"× {args.duration:.0f} s")
            res = asyncio.run(ejecutar_carga(
                args.base, args.users, args.duration, args.timeout))
            informar_carga(res, args, args.base)
            ok = (res.tasa_error <= args.max_error_rate
                  and res.percentil(95) <= args.max_p95
                  and res.total >= 50)
            codigo = 0 if ok else 1
            informe = {"modo": "carga", "base": args.base,
                       "limitador": _limitador_activo(args.base),
                       "usuarios": args.users, "duration": args.duration,
                       "resultado": res.como_dict(), "ok": bool(ok)}

        if args.json:
            Path(args.json).write_text(
                json.dumps(informe, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"  Informe guardado en {args.json}")

        return codigo

    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        if db_temp is not None:
            try:
                Path(db_temp).unlink()
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
