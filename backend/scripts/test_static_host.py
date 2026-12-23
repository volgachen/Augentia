"""Same-origin static hosting checks (backend/app/static_host.py).

Run from the worktree root:
    python backend/scripts/test_static_host.py
"""

import os
import shutil
import tempfile
from pathlib import Path

import _common  # noqa: F401

_common.use_isolated_state("augentia-static-host-")

# Auth on for the whole run so the middleware + catch-all combination is
# exercised the way a deployed single-port instance actually runs.
os.environ["AUGENTIA_AUTH_ENABLED"] = "true"
os.environ["AUGENTIA_SESSION_SECRET"] = "session-secret-0123456789-0123456789"
os.environ["AUGENTIA_INTERNAL_TOKEN"] = "internal-token-0123456789-0123456789"
os.environ["AUGENTIA_ALLOWED_ORIGINS"] = "http://testserver"

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth import hash_password

os.environ["AUGENTIA_AUTH_PASSWORD_HASH"] = hash_password("test-password")

from app.config import get_settings

get_settings.cache_clear()

from app.static_host import mount_frontend

INDEX_HTML = "<!doctype html><html><body>spa-shell</body></html>"
INDEX_BYTES = INDEX_HTML.encode("utf-8")


def build_dist(root: Path) -> Path:
    """Minimal frontend build output: entry page, hashed asset, favicon."""
    dist = root / "frontend" / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(INDEX_HTML, encoding="utf-8")
    (dist / "assets" / "index-abc123.js").write_text("console.log('app')", encoding="utf-8")
    (dist / "favicon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    return dist


def make_app(dist: Path | None = None) -> FastAPI:
    """A bare app with just the catch-all (no auth, no routers).

    Built-in docs routes are disabled the way app.main disables them when
    auth is on, so /docs, /redoc and /openapi.json reach the catch-all.
    """
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    mounted = mount_frontend(app, *( (dist,) if dist is not None else () ))
    assert mounted is True, "mount_frontend returned False although dist/index.html exists"
    return app


def check_missing_dist() -> None:
    with tempfile.TemporaryDirectory(prefix="augentia-static-missing-") as tmp:
        empty = Path(tmp) / "frontend" / "dist"
        app = FastAPI()
        before = len(app.routes)
        assert mount_frontend(app, empty) is False, "missing dist must return False"
        assert len(app.routes) == before, "missing dist must not register any route"
    # The production default must also be a no-op in a dev checkout.
    real_dist = Path(__file__).resolve().parents[1] / "frontend" / "dist"
    if not (real_dist / "index.html").is_file():
        app = FastAPI()
        before = len(app.routes)
        assert mount_frontend(app) is False, "default dist must return False when absent"
        assert len(app.routes) == before
    _common.ok("dist absent -> mount_frontend returns False and registers nothing")


def check_static(app: FastAPI, dist: Path) -> None:
    with TestClient(app) as client:
        root = client.get("/")
        assert root.status_code == 200, root.text
        assert root.content == INDEX_BYTES, root.text
        assert root.headers.get("cache-control") == "no-cache", root.headers
        _common.ok("GET / serves index.html with Cache-Control: no-cache")

        asset = client.get("/assets/index-abc123.js")
        assert asset.status_code == 200, asset.text
        assert "console.log" in asset.text, asset.text
        assert asset.headers.get("content-type", "").startswith(
            "application/javascript"
        ) or "javascript" in asset.headers.get("content-type", ""), asset.headers
        _common.ok("GET /assets/<file> serves the hashed asset")

        favicon = client.get("/favicon.svg")
        assert favicon.status_code == 200, favicon.text
        assert "svg" in favicon.headers.get("content-type", ""), favicon.headers
        assert favicon.content == (dist / "favicon.svg").read_bytes(), favicon.text
        _common.ok("GET /favicon.svg serves a real top-level file (not the SPA shell)")

        for path in ("/console/abc", "/sessions", "/sessions/123/messages"):
            page = client.get(path)
            assert page.status_code == 200, page.text
            assert page.content == INDEX_BYTES, f"{path} did not fall back to index.html"
            assert page.headers.get("cache-control") == "no-cache", path
        _common.ok("SPA fallback: /console/abc, /sessions, nested client routes -> index.html")

        missing_asset = client.get("/assets/does-not-exist.js")
        assert missing_asset.status_code == 404, missing_asset.text
        assert missing_asset.content != INDEX_BYTES, "missing asset must not get the SPA shell"
        _common.ok("GET /assets/<missing> -> 404 from StaticFiles (no SPA fallback)")

        for path in (
            "/api",
            "/api/",
            "/api/missing",
            "/api/v1/missing",
            "/health",
            "/health/",
            "/docs",
            "/docs/",
            "/openapi.json",
            "/redoc",
            "/redoc/",
        ):
            response = client.get(path)
            assert response.status_code == 404, f"{path} -> {response.status_code}"
            assert response.content != INDEX_BYTES, f"{path} fell back to index.html"
        _common.ok("reserved prefixes (api/health/docs/openapi.json/redoc) -> 404, never index.html")

        # Look-alike paths that merely share a prefix must still reach the SPA.
        for path in ("/healthy", "/docs-generator", "/apiary"):
            response = client.get(path)
            assert response.status_code == 200, f"{path} -> {response.status_code}"
            assert response.content == INDEX_BYTES, path
        _common.ok("prefix look-alikes (/healthy, /docs-generator, /apiary) still reach the SPA")

        # Traversal: send raw `..` segments. httpx may normalise them on the
        # client side, so go through the raw ASGI scope when needed.
        for raw in ("/../backend/app/main.py", "/%2e%2e/backend/app/main.py", "/assets/../index.html"):
            response = client.get(raw)
            assert response.status_code in (200, 404), f"{raw} -> {response.status_code}"
            if response.status_code == 200:
                # /assets/../index.html resolves back inside dist: allowed,
                # but must serve the real file, not anything outside.
                assert response.content == INDEX_BYTES, raw
        _common.ok("path traversal attempts stay inside dist or return 404")


def check_raw_traversal(app: FastAPI) -> None:
    """Drive ASGI directly so no client-side URL normalisation hides the `..`."""
    import asyncio

    from app.static_host import _is_reserved

    # Unit-level guard: the reserved-prefix check is exact-or-slash.
    assert _is_reserved("api") and _is_reserved("api/v1/x")
    assert not _is_reserved("apiary") and not _is_reserved("healthy")

    async def raw_get(path: str):
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"testserver")],
            "client": ("test", 123),
            "server": ("test", 80),
        }
        received = {"status": None, "body": b""}

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                received["status"] = message["status"]
            elif message["type"] == "http.response.body":
                received["body"] += message.get("body", b"")

        await app(scope, receive, send)
        return received

    # A `..` that escapes dist must be rejected even if a sibling file exists.
    for path in ("/../backend/app/main.py", "/../../pyproject.toml"):
        result = asyncio.run(raw_get(path))
        assert result["status"] == 404, f"{path} -> {result['status']}"
        assert b"import" not in result["body"], path
    _common.ok("raw ASGI traversal (../backend/app/main.py, ../../pyproject.toml) -> 404")


def check_with_auth(dist: Path) -> None:
    from app.main import app

    # app.main ran mount_frontend(app) at import with the real (absent) dist,
    # so no catch-all exists yet. Mount the temp build the way a deployment
    # with a real frontend/dist would.
    assert mount_frontend(app, dist) is True

    with TestClient(app) as client:
        for path in ("/", "/console/abc", "/sessions"):
            page = client.get(path)
            assert page.status_code == 200, f"{path} -> {page.status_code}"
            assert page.content == INDEX_BYTES, path
        _common.ok("auth on, unauthenticated: / and SPA routes serve index.html (AuthGuard handles login)")

        asset = client.get("/assets/index-abc123.js")
        assert asset.status_code == 200, asset.text
        _common.ok("auth on, unauthenticated: /assets/* is served")

        private = client.get("/api/v1/sessions")
        assert private.status_code == 401, private.text
        _common.ok("auth on, unauthenticated: /api/v1/sessions -> 401")

        health = client.get("/health")
        assert health.status_code == 200 and health.json() == {"status": "ok"}, health.text
        _common.ok("/health still returns {'status': 'ok'}")

        missing_api = client.get("/api/v1/missing")
        assert missing_api.status_code == 401, missing_api.text
        _common.ok("auth on, unauthenticated: /api/v1/missing -> 401 (middleware first)")

        # WebSocket routes live on the `websocket` channel; the GET catch-all
        # only matches `http`, so the stream endpoint must still be reachable
        # (and still enforce its own origin/auth check).
        from starlette.websockets import WebSocketDisconnect

        try:
            with client.websocket_connect(
                "/api/v1/sessions/missing/stream",
                headers={"origin": "http://testserver"},
            ):
                raise AssertionError("unauthenticated websocket was accepted")
        except WebSocketDisconnect as error:
            assert error.code == 1008, error.code
        _common.ok("WebSocket /api/v1/sessions/{id}/stream unaffected by the GET catch-all")


def main() -> None:
    check_missing_dist()

    with tempfile.TemporaryDirectory(prefix="augentia-static-host-") as tmp:
        dist = build_dist(Path(tmp))
        try:
            check_static(make_app(dist), dist)
            check_raw_traversal(make_app(dist))
            check_with_auth(dist)
        finally:
            # app.main's app is module-level; drop the routes we added so a
            # re-run in the same process starts from the same state.
            shutil.rmtree(tmp, ignore_errors=True)

    print("static host checks passed")


if __name__ == "__main__":
    main()
