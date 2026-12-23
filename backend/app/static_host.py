"""Serve the built frontend from the FastAPI process (same-origin hosting).

Why: when the personal workbench is bound to a domain, the reverse proxy only
needs to forward a single port. The backend serves the static build output
next to the API on the same origin, which keeps the page, `/api/v1/*` and the
WebSocket stream free of cross-site concerns: no mixed HTTP/HTTPS or WS/WSS
content, no cookie treated as third-party, and no second port to split traffic
between.

Only active when the build output exists. During development the Vite dev
server (12599) still serves the frontend and this module does nothing.
"""

import logging
from pathlib import Path

from fastapi import FastAPI, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

log = logging.getLogger("augentia.static")

_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"

# Path prefixes owned by the API surface. A request for one of these must
# never fall through to index.html: the SPA would render its own 404 page
# while the browser reports 200, which breaks every API client that checks
# the status code.
_RESERVED_PREFIXES = ("api", "health", "docs", "openapi.json", "redoc")


def _is_reserved(path: str) -> bool:
    """True for `api`, `api/v1/x`, `health`, `openapi.json`, ... (exact or
    followed by a `/`), so `/healthy` or `/docs-generator` still reach the SPA."""
    for prefix in _RESERVED_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


def _not_found() -> Response:
    return Response("Not Found", status_code=404, media_type="text/plain")


def mount_frontend(app: FastAPI, dist: Path = _DIST) -> bool:
    """Mount `dist` at `/`. Returns False (and does nothing) when it is absent."""
    index = dist / "index.html"
    if not index.is_file():
        log.info("frontend/dist not found; API-only mode (Vite dev server serves the UI)")
        return False
    root = dist.resolve()
    assets = dist / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    # Registered after every API router and /health, so those keep handling
    # their own paths. Everything else resolves to a real file when one exists
    # and to index.html otherwise, so client-side routes survive a hard refresh.
    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa(full_path: str):
        if _is_reserved(full_path):
            return _not_found()
        candidate = (root / full_path).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return _not_found()
        if full_path and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(index, headers={"Cache-Control": "no-cache"})

    log.info("serving frontend from %s (same-origin)", dist)
    return True
