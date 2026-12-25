from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from src.api.router import api_router
from src.db.pool import close_pool, get_pool
from src.utils.logger import setup_logging

# Base directory for templates and static files
BASE_DIR = Path(__file__).resolve().parent


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    setup_logging()
    import structlog

    log = structlog.get_logger()

    # New code on an old database fails later and in odd places, so this ends the start.
    from src.db.migrate import MigrationError, run_migrations

    try:
        await run_migrations()
    except MigrationError as e:
        log.error("migrations_failed", error=str(e))
        raise
    log.info("migrations_complete")

    try:
        await get_pool()
        log.info("database_connected")
    except Exception as e:
        # Don't crash on startup — Railway may still be provisioning the DB
        log.warning("database_connection_deferred", error=str(e))
    yield
    await close_pool()


app = FastAPI(
    title="LakeStream",
    version="0.1.0",
    description="B2B web scraping and data extraction platform",
    lifespan=lifespan,
)


@app.get("/ping")
async def root_ping() -> dict:
    """Liveness probe — instant 200, no dependencies. Use for Railway healthcheck."""
    return {"status": "ok"}


# Middleware: order matters — Starlette processes add_middleware in LIFO,
# so the LAST added runs FIRST (outermost). We want:
#   Request → SessionMiddleware (decode cookie) → set_tenant_context (read session) → Route
# So register set_tenant_context first, then SessionMiddleware on top.
from src.api.middleware.auth import TenantContextMiddleware  # noqa: E402
from src.api.middleware.rate_limit import (  # noqa: E402
    RateLimitMiddleware,
    UsageMeteringMiddleware,
)
from src.config.settings import get_settings as _get_settings  # noqa: E402

# Innermost: run after auth and see request.state.user_id (credit check + metering,
# and a request limit for each key, user or address)
app.add_middleware(UsageMeteringMiddleware)
app.add_middleware(RateLimitMiddleware)
app.add_middleware(TenantContextMiddleware)
_settings = _get_settings()
app.add_middleware(
    SessionMiddleware,
    # Distinct session secret when set; falls back to jwt_secret for compatibility.
    secret_key=_settings.session_secret or _settings.jwt_secret,
    session_cookie="ls_session",
    https_only=_settings.secure_cookies,
    same_site="lax",
    max_age=86400,  # 24 hours
)
# Gzip: sits just inside CORS so every route response is compressed. Batch
# poll payloads are highly repetitive JSON and shrink roughly 8-12x.
app.add_middleware(GZipMiddleware, minimum_size=1000)
# CORS: outermost middleware (added last in Starlette LIFO), handles preflight
# before auth. No credentials: another site can never use a visitor's cookies here.
# The Chrome extension sends its own API key, so any extension may ask.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in _settings.cors_origins.split(",") if o.strip()],
    allow_origin_regex=r"chrome-extension://[a-p]{32}",
    allow_methods=["*"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
)

# Mount static files
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

# Configure Jinja2 templates
templates = Jinja2Templates(directory=BASE_DIR / "templates" / "web")


# Custom Jinja2 filters
def timeago_filter(dt: datetime | None) -> str:
    """Convert datetime to human-readable relative time."""
    if not dt:
        return "never"
    now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
    diff = now - dt
    seconds = diff.total_seconds()

    if seconds < 60:
        return "just now"
    if seconds < 3600:
        minutes = int(seconds / 60)
        return f"{minutes}m ago"
    if seconds < 86400:
        hours = int(seconds / 3600)
        return f"{hours}h ago"
    if seconds < 604800:
        days = int(seconds / 86400)
        return f"{days}d ago"

    return dt.strftime("%b %d")


templates.env.filters["timeago"] = timeago_filter

# Include API routes (under /api prefix)
app.include_router(api_router, prefix="/api")

# Import and include web routes (after templates are configured)
from src.api.routes.web import router as web_router  # noqa: E402

app.include_router(web_router)
