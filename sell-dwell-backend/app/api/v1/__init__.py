"""API v1 router aggregation."""

from fastapi import APIRouter

from .dashboard import router as dashboard_router
from .lead_sync import oauth_callback_router as lead_sync_oauth_callback_router, router as lead_sync_router
from .routing import router as routing_router
from .sdk import router as sdk_router
from .webhooks import leads_router, router as webhooks_router

api_v1_router = APIRouter(prefix="/api/v1")
api_v1_router.include_router(webhooks_router)
api_v1_router.include_router(leads_router)
api_v1_router.include_router(dashboard_router)
api_v1_router.include_router(lead_sync_router)
api_v1_router.include_router(lead_sync_oauth_callback_router)
api_v1_router.include_router(sdk_router)
api_v1_router.include_router(routing_router)

__all__ = ["api_v1_router"]
