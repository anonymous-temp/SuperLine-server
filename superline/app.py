"""Starlette application assembly (P0). Each package contributes `routes()`; background coroutines
register through `register_startup`. Packages are imported lazily so a missing package does not
block the others during development."""
from __future__ import annotations

import asyncio
import importlib
import logging
import shutil
import time
from datetime import UTC, datetime
from contextlib import asynccontextmanager
from urllib.parse import urlencode, urlsplit

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import account_deletion, auth, bus, clock, db, sms
from .appapi.auth import PRIVATE, operator_required
from .config import CONFIG, ROOT

log = logging.getLogger("superline")
PACKAGES = ["ledger", "tools", "hospital", "appapi", "proxy", "pages", "population", "wm", "integrations", "recognition",
            "voice_realtime", "public_site"]
_startup: list = []
_shutdown: list = []


def register_startup(fn) -> None:
    """fn: async callable started as a background task when the app starts."""
    if fn not in _startup:
        _startup.append(fn)


def register_shutdown(fn) -> None:
    if fn not in _shutdown:
        _shutdown.append(fn)


def storage_health():
    home = CONFIG.home if CONFIG.home.is_dir() else ROOT
    try:
        db_bytes = CONFIG.db_path.stat().st_size
    except FileNotFoundError:
        db_bytes = 0
    timestamps = []
    for backup in [*CONFIG.backups_dir.glob("superline-????????T??????Z.db"), *CONFIG.backups_dir.glob("superline-????????T??????Z.db.gz")]:
        try:
            timestamps.append(backup.stat().st_mtime)
        except FileNotFoundError:
            pass  # A concurrent backup may have expired this snapshot.
    latest = datetime.fromtimestamp(max(timestamps), UTC).isoformat() if timestamps else None
    return {"disk_free_bytes": shutil.disk_usage(home).free, "db_size_bytes": db_bytes,
            "last_backup_at": latest}


async def healthz(request):
    now = clock.real.now()
    return JSONResponse({"ok": True, "server_time": clock.real.iso(now), "today": now.date().isoformat()})


@operator_required
async def operator_health(request):
    now = clock.real.now()
    return JSONResponse({"ok": True, "server_time": clock.real.iso(now), "today": now.date().isoformat(),
                         "rate": clock.rate(), **storage_health(), "integrations": {
                             kind: getattr(CONFIG, kind) for kind in ("memory", "frontier", "matching")},
                         "sms": sms.status()},
                        headers=PRIVATE)


RING_ASSETS = {
    "line": {
        "memory/main.js", "memory/style.css", "memory/memory-ring.js",
        "memory/ring-scene.js", "memory/ring-model.js", "memory/panels.js",
    },
    "vendor": {
        "three/three.module.min.js", "three/three.core.min.js",
        *(f"three/addons/postprocessing/{name}.js" for name in (
            "EffectComposer", "MaskPass", "OutputPass", "Pass", "RenderPass", "ShaderPass", "UnrealBloomPass",
        )),
        *(f"three/addons/shaders/{name}.js" for name in ("CopyShader", "LuminosityHighPassShader", "OutputShader")),
        "three/addons/renderers/CSS2DRenderer.js",
    },
}


class ProtectedAssets(StaticFiles):
    def __init__(self, *, directory, ring_assets):
        super().__init__(directory=directory)
        self.ring_assets = ring_assets

    async def get_response(self, path, scope):
        request = Request(scope)
        page_access = path in self.ring_assets and auth.check_page_token(request.cookies.get("sl_ring_assets"))
        if not page_access and not auth.operator_ok(request):
            return JSONResponse({"error": "需要访问权限"}, 401, headers=PRIVATE)
        response = await super().get_response(path, scope)
        response.headers.update(PRIVATE)
        return response


@operator_required
async def line_entry(request):
    """Line 星图 entry with operator authentication and a clean redirect."""
    from starlette.responses import RedirectResponse
    params = [(key, value) for key, value in request.query_params.multi_items() if key != "k"]
    if request.url.path.rstrip("/").endswith("/2d"):
        params = [("mode", "2d"), *((k, v) for k, v in params if k != "mode")]
    target = "/static/line/index.html"
    return RedirectResponse(target + ("?" + urlencode(params) if params else ""), status_code=302, headers=PRIVATE)


def collect_routes() -> list:
    routes = [Route("/healthz", healthz), Route("/api/v1/health", operator_health),
              Route("/line/", line_entry), Route("/line", line_entry), Route("/line/2d", line_entry)]
    for name in PACKAGES:
        mod = importlib.import_module(f"superline.{name}")
        fn = getattr(mod, "routes", None)
        if fn:
            routes.extend(fn())
    web = ROOT / "web"
    for sub in ("hospital", "m", "line", "vendor", "site"):
        if (web / sub).is_dir():
            # Patient pages and operator tools share the hospital stylesheet.
            assets = (ProtectedAssets(directory=web / sub, ring_assets=RING_ASSETS[sub])
                      if sub in RING_ASSETS else StaticFiles(directory=web / sub))
            routes.append(Mount(f"/static/{sub}", app=assets, name=f"static-{sub}"))
    return routes


@asynccontextmanager
async def lifespan(app):
    conn = db.connect()
    clock.restore(conn, CONFIG.start)
    bus.restore(conn)
    from .appapi.audit import record

    started = time.monotonic()
    for name in PACKAGES:
        began = time.monotonic()
        mod = importlib.import_module(f"superline.{name}")
        init = getattr(mod, "init", None)
        if init:
            r = init()
            if asyncio.iscoroutine(r):
                await r
        # One line per package: a slow restart (2026-12-02: 160 s on a busy host) says where its time went.
        record("startup_init", package=name, seconds=round(time.monotonic() - began, 3))
    record("startup_ready", seconds=round(time.monotonic() - started, 3), at=datetime.now(UTC).isoformat(timespec="seconds"))
    tasks = [asyncio.create_task(fn()) for fn in _startup]

    async def persist():
        while True:
            await asyncio.sleep(5)
            clock.save(conn)
            bus.save(conn)
    tasks.append(asyncio.create_task(persist()))
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for fn in _shutdown:
            r = fn()
            if asyncio.iscoroutine(r):
                await r
        clock.save(conn)
        bus.save(conn)


class PublicOriginMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            request = Request(scope)
            base = CONFIG.public_base_for(request)
            request_base = str(request.base_url).rstrip("/")
            origin = urlsplit(base)
            headers = [(name, value) for name, value in scope["headers"] if name != b"host"]
            headers.append((b"host", origin.netloc.encode("ascii")))
            # Starlette also uses the origin for absolute routing redirects and HTTPS cookies.
            scope = {**scope, "superline.public_base": base, "superline.request_base": request_base,
                     "scheme": origin.scheme, "headers": headers}
        await self.app(scope, receive, send)


def create_app() -> Starlette:
    return Starlette(routes=collect_routes(), lifespan=lifespan, middleware=[Middleware(PublicOriginMiddleware), Middleware(account_deletion.DrainMiddleware)])
