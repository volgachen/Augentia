import logging
from contextlib import asynccontextmanager

from dotenv import load_dotenv
load_dotenv()

from app.logging_config import setup_logging
setup_logging()

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from app.auth import is_request_authenticated, validate_auth_config
from app.config import get_settings
from app.db.deps import get_db, init_db, close_db
from app.adapters.registry import get_registry as get_session_registry
from app.adapters.openai_client import close_shared_clients
from app.plugins.host import get_plugin_host
from app.routers import agents, attachments, auth, sessions, share, fs, plugins, tools, tasks, world
from app.static_host import mount_frontend
from app.core.agent_files import AgentFileError


@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_auth_config(get_settings())
    await init_db()
    db = get_db()
    plugin_host = get_plugin_host()
    plugin_host.bind(db, get_session_registry())
    await plugin_host.load_all()
    # fork-dispatch branches whose turn ended while the backend was down (or
    # whose join was cut short) get their result appended now.
    from app.adapters.registry import get_registry as get_adapter_registry
    from app.core.session_runtime import join_pending_branches
    try:
        await join_pending_branches(db, get_adapter_registry())
    except Exception:
        logging.getLogger("augentia").exception("joining pending branches failed")
    try:
        yield
    finally:
        await plugin_host.shutdown()
        await close_db()
        # Sessions share one AsyncOpenAI per endpoint and never close it
        # themselves (app.adapters.openai_client); this is the single owner.
        await close_shared_clients()


settings = get_settings()
app = FastAPI(
    title="Agent Gateway",
    version="0.1.0",
    lifespan=lifespan,
    docs_url=None if settings.auth_enabled else "/docs",
    redoc_url=None if settings.auth_enabled else "/redoc",
    openapi_url=None if settings.auth_enabled else "/openapi.json",
)


@app.exception_handler(AgentFileError)
async def _agent_file_error_handler(request: Request, exc: AgentFileError):
    """A template managed by a file that cannot be used as it is: refuse the
    request everywhere (session creation, branches, config saves, the
    steward tools' own HTTP calls) with the file to fix, instead of a 500
    or a silent fallback to the table. The list endpoint is the one place
    that shows the error instead of raising (see AgentFileOverlay)."""
    return JSONResponse(status_code=422, content={
        "detail": {
            "message": f"agent template {exc.path} is invalid",
            "agent_file": exc.path,
            "error": exc.reason,
        }
    })

@app.middleware("http")
async def require_authentication(request: Request, call_next):
    public_paths = {"/health", "/api/v1/auth/login", "/api/v1/auth/me"}
    path = request.url.path
    # /share serves only sessions their owner explicitly shared (read-only).
    is_public = path in public_paths or path.startswith("/api/v1/share/")
    if path.startswith("/api/v1") and not is_public:
        if not is_request_authenticated(request, settings):
            return JSONResponse(status_code=401, content={"detail": "authentication required"})
    return await call_next(request)


# Registered AFTER the auth middleware on purpose: Starlette wraps the most
# recently added middleware outermost, so CORS runs first. That lets
# credential-less preflight (OPTIONS) requests be answered by CORS instead of
# being rejected with 401, and also puts CORS headers on 401 responses so the
# frontend can read them.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins if settings.auth_enabled else ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


app.include_router(auth.router, prefix="/api/v1")
app.include_router(agents.router, prefix="/api/v1")
app.include_router(sessions.router, prefix="/api/v1")
app.include_router(share.router, prefix="/api/v1")
app.include_router(fs.router, prefix="/api/v1")
app.include_router(plugins.router, prefix="/api/v1")
app.include_router(tools.router, prefix="/api/v1")
app.include_router(tasks.router, prefix="/api/v1")
app.include_router(attachments.router, prefix="/api/v1")
app.include_router(world.router, prefix="/api/v1")


@app.get("/health")
async def health():
    return {"status": "ok"}


# Last, after every router: its catch-all GET must not shadow any API route.
# Serves frontend/dist when present; a no-op during Vite development.
mount_frontend(app)
