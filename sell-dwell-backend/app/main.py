"""FastAPI application entrypoint for Sell.dwell (Lead Capture, Management & Routing)."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from arq import create_pool
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import api_v1_router
from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import verify_admin_auth
from app.workers.lead_tasks import get_redis_settings

logger = logging.getLogger("sell_dwell.app")
settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize and cleanly close shared Redis/ARQ resources."""
    app.state.arq_pool = None
    try:
        app.state.arq_pool = await create_pool(get_redis_settings())
        logger.info("arq_pool_connected redis_url=%s", settings.redis_url)
    except Exception as exc:
        logger.warning("arq_pool_init_failed error=%s", exc)

    yield

    if app.state.arq_pool is not None:
        await app.state.arq_pool.aclose()
        logger.info("arq_pool_closed")


_expose_docs = not settings.is_production or settings.debug
app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    description="Sell.dwell API for omnichannel Lead Capture, Lead Management, and Lead Routing.",
    lifespan=lifespan,
    docs_url="/docs" if _expose_docs else None,
    redoc_url="/redoc" if _expose_docs else None,
    openapi_url="/openapi.json" if _expose_docs else None,
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    """Attach baseline security headers to all HTTP responses."""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return response

_allowed_origins = [
    origin.strip()
    for origin in settings.sdk_allowed_origins.split(",")
    if origin.strip()
] or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

app.include_router(api_v1_router)

DASHBOARD_HTML = Path(__file__).resolve().parent / "static" / "dashboard.html"
LEAD_SYNC_HTML = Path(__file__).resolve().parent / "static" / "lead_sync.html"
DEFAULT_INTEGRATION_HTML = Path(__file__).resolve().parent / "static" / "default_integration.html"
PROPERTY_PORTALS_HTML = Path(__file__).resolve().parent / "static" / "property_portals.html"
API_INTEGRATIONS_HTML = Path(__file__).resolve().parent / "static" / "api_integrations.html"
LEAD_CREATE_API_HTML = Path(__file__).resolve().parent / "static" / "lead_create_api.html"
LEAD_ROUTING_HTML = Path(__file__).resolve().parent / "static" / "lead_routing.html"
SDK_JS = Path(__file__).resolve().parent / "static" / "sell_dwell_sdk.js"


@app.get("/", include_in_schema=False)
async def root_redirect() -> RedirectResponse:
    """Redirect root URL to the Sell.dwell Lead Management Dashboard."""
    return RedirectResponse(url="/dashboard")


@app.get("/dashboard", include_in_schema=False, dependencies=[Depends(verify_admin_auth)])
async def serve_dashboard() -> FileResponse:
    """Serve the Sell.dwell Lead Management Dashboard."""
    return FileResponse(DASHBOARD_HTML)


@app.get("/lead-sync", include_in_schema=False, dependencies=[Depends(verify_admin_auth)])
async def serve_lead_sync_ui() -> FileResponse:
    """Serve the Sell.dwell Lead Capture — Meta / Facebook Lead Ads Syncing UI."""
    return FileResponse(LEAD_SYNC_HTML)


@app.get("/default-integration", include_in_schema=False, dependencies=[Depends(verify_admin_auth)])
async def serve_default_integration_ui() -> FileResponse:
    """Serve the Sell.dwell Lead Capture — Default Integration settings UI."""
    return FileResponse(DEFAULT_INTEGRATION_HTML)


@app.get("/property-portals", include_in_schema=False, dependencies=[Depends(verify_admin_auth)])
async def serve_property_portals_ui() -> FileResponse:
    """Serve the Sell.dwell Lead Capture — Property Portal Integrations UI."""
    return FileResponse(PROPERTY_PORTALS_HTML)


@app.get("/api-integrations", include_in_schema=False, dependencies=[Depends(verify_admin_auth)])
async def serve_api_integrations_ui() -> FileResponse:
    """Serve the Sell.dwell Lead Capture — API Based Integrations UI."""
    return FileResponse(API_INTEGRATIONS_HTML)


@app.get("/lead-create-api", include_in_schema=False, dependencies=[Depends(verify_admin_auth)])
async def serve_lead_create_api_ui() -> FileResponse:
    """Serve the Sell.dwell Lead Capture — Lead Create API Tester UI."""
    return FileResponse(LEAD_CREATE_API_HTML)


@app.get("/lead-routing", include_in_schema=False, dependencies=[Depends(verify_admin_auth)])
async def serve_lead_routing_ui() -> FileResponse:
    """Serve the Sell.dwell Lead Routing — Auto-Assignment Testing UI."""
    return FileResponse(LEAD_ROUTING_HTML)


@app.get("/sdk/sell-dwell.js", include_in_schema=False)
async def serve_website_sdk() -> FileResponse:
    """Serve the Sell.dwell Lead Capture — embeddable Website JS SDK script."""
    return FileResponse(SDK_JS, media_type="application/javascript")


@app.get("/health", tags=["Sell.dwell Core — Health"])
async def health_check(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Verify API, PostgreSQL, and Redis connectivity."""
    await db.execute(text("SELECT 1"))

    redis_status = "unavailable"
    arq_pool = getattr(request.app.state, "arq_pool", None)
    if arq_pool is not None:
        try:
            if await arq_pool.ping():
                redis_status = "connected"
        except Exception:
            redis_status = "unavailable"

    return {"status": "ok", "database": "connected", "redis": redis_status}
