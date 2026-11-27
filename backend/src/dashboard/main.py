"""App factory. Serves the API plus the built frontend (frontend/dist) when present."""

from __future__ import annotations

import asyncio
import contextlib
import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import __version__
from .a2a import router as a2a_router
from .api import reap_children, router
from .config import get_settings
from .events import router as events_router
from .gate import RequestGate
from .observability import router as obs_router
from .pipe import router as pipe_router
from .pizza import router as pizza_router
from .streams import router as streams_router

FRONTEND_DIST = Path(__file__).resolve().parents[3] / "frontend" / "dist"

# Cache policy for a hashed-asset SPA, and the reason it matters here: without
# it the browser heuristically caches index.html, keeps pointing at the PREVIOUS
# bundle hash, and the user stays on the old app after an update - which would
# quietly defeat the update-check button ("update available" -> pull -> still
# the old UI). So the shell always revalidates (cheap: ETag answers 304), while
# the fingerprinted assets are immutable by construction.
_HTML_CACHE = "no-cache"                          # revalidate every load
_ASSET_CACHE = "public, max-age=31536000, immutable"  # the hash IS the version

# Headers for every SPA document and asset, standalone and proxied. The policy
# is the measured minimum for the React bundle (every tab loaded in Chrome with
# zero violations): scripts, images, fonts and connections only to this origin
# (WebSocket included, which CSP Level 3 'self' covers), and 'unsafe-inline' for
# styles only because sonner and xterm.js inject <style> elements at runtime -
# without it Chrome reports style-src violations on every page. frame-ancestors
# 'self' lets the KiroCrew page frame it (same origin as the proxy), nobody else.
# No Access-Control-* header is ever set: the API is not for other origins.
SPA_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self'; font-src 'self'; connect-src 'self'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'self'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": SPA_CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}
# Where the SPA is mounted under the API, so the KiroCrew HTTP proxy (which only
# forwards /apps/<name>/api/<path> to /api/<path>) can serve it.
UI_MOUNT = "/api/ui"


class _HashedAssets(StaticFiles):
    """StaticFiles that marks fingerprinted files as immutable."""

    def file_response(self, *args, **kwargs):  # type: ignore[override]
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = _ASSET_CACHE
        resp.headers.update(SECURITY_HEADERS)
        return resp


_REAP_INTERVAL_SEC = 30.0


@contextlib.asynccontextmanager
async def _lifespan(app: FastAPI):
    """Reap finished trigger children while the app is up.

    api._spawn_detached already reaps on every new spawn, which alone would
    leave the LAST run's child parked as a zombie until the user clicks Run
    again - on a long-lived server (this one had 3d of uptime) that is exactly
    the <defunct> that shows up in Activity Monitor. This task closes the
    window: a runner that exits now is collected within the interval.
    """
    async def loop() -> None:
        while True:
            await asyncio.sleep(_REAP_INTERVAL_SEC)
            reap_children()

    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def create_app() -> FastAPI:
    app = FastAPI(title="Agent Dashboard", version=__version__, lifespan=_lifespan)
    app.include_router(router)
    app.include_router(streams_router)
    app.include_router(obs_router)
    app.include_router(events_router)
    app.include_router(pipe_router)
    app.include_router(a2a_router)
    app.include_router(pizza_router)

    # A page this dashboard no longer serves forwards to its new home. This is
    # middleware, not a route, for a concrete reason: the SPA fallback is already
    # a catch-all (`/{full_path:path}`), so a second catch-all would either
    # shadow it (404-ing the whole UI) or have to duplicate it. Middleware runs
    # before routing and only acts on a configured path, leaving everything else
    # untouched. Temporary (307) on purpose: a permanent redirect is cached hard
    # by browsers and painful to undo if the destination moves again.
    @app.middleware("http")
    async def forward_moved_pages(request, call_next):
        redirects = get_settings().redirects
        if redirects:
            path = "/" + request.url.path.strip("/")
            dest = redirects.get(path)
            # never let a map entry shadow the API or the built assets
            if dest and not path.startswith(("/api/", "/assets/")):
                return RedirectResponse(dest, status_code=307)
        return await call_next(request)

    @app.get(UI_MOUNT, include_in_schema=False)
    async def ui_root_redirect() -> RedirectResponse:
        # Relative on purpose: behind the gateway this page is
        # /apps/<name>/api/ui, and an absolute Location would leave the proxy.
        return RedirectResponse("ui/", status_code=307)

    if FRONTEND_DIST.exists():
        app.mount("/assets", _HashedAssets(directory=FRONTEND_DIST / "assets"),
                  name="assets")

        root = FRONTEND_DIST.resolve()

        @app.get(UI_MOUNT + "/{full_path:path}", include_in_schema=False)
        async def ui_proxied(full_path: str) -> Response:
            """The same SPA under /api/ui/, reachable through the HTTP-only proxy."""
            return _spa_response(root, full_path, _relative_prefix(full_path))

        @app.get("/{full_path:path}", include_in_schema=False)
        async def spa_fallback(full_path: str) -> Response:
            """Serve the SPA for any non-API route (client-side routing)."""
            return _spa_response(root, full_path, "/")
    else:
        @app.get(UI_MOUNT + "/{full_path:path}", include_in_schema=False)
        async def ui_not_built(full_path: str) -> Response:
            return Response("Agent Dashboard frontend is not built (frontend/dist missing).\n",
                            status_code=503, media_type="text/plain",
                            headers=SECURITY_HEADERS)

    # Outermost layer, added last: nothing else runs for a refused request.
    app.add_middleware(RequestGate,
                       settings=lambda: app.dependency_overrides.get(get_settings,
                                                                     get_settings)())
    return app


# Vite builds with base "./", so the shell names its assets "./assets/...". That
# resolves against the document URL, which is wrong on a deep link
# (/agent/x -> /agent/assets/...). The shell is rewritten per request to the
# prefix that points back at the mount, instead of a <base> tag, so the CSP can
# keep base-uri 'none'. Hashed chunks import each other relative to
# import.meta.url and need no rewrite.
_RELATIVE_REF = re.compile(r'(\s(?:src|href))="\./')


def _relative_prefix(full_path: str) -> str:
    """The relative URL from ``/api/ui/<full_path>`` back to ``/api/ui/``."""
    return "../" * full_path.count("/") or "./"


def _spa_response(root: Path, full_path: str, prefix: str) -> Response:
    """A file the bundle ships, or the shell with its asset prefix rewritten."""
    candidate = _dist_file(root, full_path)
    if candidate is not None:
        cache = _ASSET_CACHE if full_path.startswith("assets/") else _HTML_CACHE
        if candidate.name != "index.html":
            # non-hashed extras (favicon, help screenshots): revalidate too,
            # they are replaced in place by a rebuild
            return FileResponse(candidate, headers={"Cache-Control": cache, **SECURITY_HEADERS})
    if full_path.startswith("assets/"):
        # a missing chunk must not come back as HTML under a script URL
        return Response(status_code=404, headers=SECURITY_HEADERS)
    shell = (root / "index.html").read_text(encoding="utf-8")
    return Response(_RELATIVE_REF.sub(rf'\1="{prefix}', shell), media_type="text/html",
                    headers={"Cache-Control": _HTML_CACHE, **SECURITY_HEADERS})


def _dist_file(root: Path, full_path: str) -> Path | None:
    """The file under ``root`` that ``full_path`` names, or ``None``.

    ``full_path`` arrives decoded once. Anything still carrying an escape, a
    backslash or a NUL is not a file this bundle ships, and the resolved path,
    symlinks followed, must stay inside ``root``.
    """
    if not full_path or any(c in full_path for c in ("%", "\\", "\x00")):
        return None
    try:
        candidate = (root / full_path).resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return None
    return candidate


app = create_app()


def main() -> None:
    import uvicorn

    s = get_settings()
    uvicorn.run("dashboard.main:app", host=s.host, port=s.port)


if __name__ == "__main__":
    main()
