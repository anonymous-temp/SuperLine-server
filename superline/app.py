"""Starlette application assembly (P0). Each package contributes `routes()`; background coroutines
register through `register_startup`. Packages are imported lazily so a missing package does not
block the others during development."""
from __future__ import annotations

import asyncio
import importlib
import logging
from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import auth, bus, clock, db
from .config import CONFIG, ROOT

log = logging.getLogger("superline")
PACKAGES = ["ledger", "tools", "hospital", "appapi", "proxy", "pages", "population", "wm", "integrations"]
_startup: list = []
_shutdown: list = []


def register_startup(fn) -> None:
    """fn: async callable started as a background task when the app starts."""
    if fn not in _startup:
        _startup.append(fn)


def register_shutdown(fn) -> None:
    if fn not in _shutdown:
        _shutdown.append(fn)


async def healthz(request):
    return JSONResponse({"ok": True, "server_time": clock.iso(), "today": clock.today().isoformat(), "rate": clock.rate()})


class ProtectedAssets(StaticFiles):
    def __init__(self, directory, patient_pages=False):
        super().__init__(directory=directory)
        self.patient_pages = patient_pages

    async def get_response(self, path, scope):
        request = Request(scope)
        allowed = auth.page_patient(request) if self.patient_pages else auth.operator_ok(request)
        if not allowed:
            return JSONResponse({"error": "需要访问权限"}, 401)
        return await super().get_response(path, scope)


async def line_entry(request):
    """Line 星图 entry: /line/ (3D with flat fallback) and /line/2d; keeps the query (?k=) so the page can set its cookie."""
    from starlette.responses import RedirectResponse
    q = request.url.query
    target = "/static/line/index.html" + (("?" + q) if q else "")
    if request.url.path.rstrip("/").endswith("/2d"):
        target = "/static/line/index.html?mode=2d" + (("&" + q) if q else "")
    return RedirectResponse(target, status_code=302)


def collect_routes() -> list:
    routes = [Route("/healthz", healthz), Route("/line/", line_entry), Route("/line", line_entry), Route("/line/2d", line_entry)]
    for name in PACKAGES:
        mod = importlib.import_module(f"superline.{name}")
        fn = getattr(mod, "routes", None)
        if fn:
            routes.extend(fn())
    web = ROOT / "web"
    for sub in ("hospital", "m", "line", "vendor"):
        if (web / sub).is_dir():
            # Static assets (HTML shells, CSS, JS, vendored libraries) carry no patient data and are public;
            # every data API stays behind its token. Page cookies are path-scoped to /m, so protecting
            # /static/m would break the pages.
            assets = StaticFiles(directory=web / sub)
            routes.append(Mount(f"/static/{sub}", app=assets, name=f"static-{sub}"))
    return routes


@asynccontextmanager
async def lifespan(app):
    conn = db.connect()
    clock.restore(conn, CONFIG.start)
    bus.restore(conn)
    for name in PACKAGES:
        mod = importlib.import_module(f"superline.{name}")
        init = getattr(mod, "init", None)
        if init:
            r = init()
            if asyncio.iscoroutine(r):
                await r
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


def create_app() -> Starlette:
    return Starlette(routes=collect_routes(), lifespan=lifespan)
