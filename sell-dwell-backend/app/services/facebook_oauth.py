"""Meta / Facebook OAuth 2.0 popup flow and connection management."""

import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import FacebookConnection
from app.services.facebook_sync import (
    FacebookGraphAPIError,
    SyncConfigurationError,
    _graph_get,
    _managed_http_client,
    fetch_and_store_pages_from_facebook,
    get_fb_account_details,
    get_fb_graph_api_url,
    subscribe_page_to_leadgen_webhook,
)

logger = logging.getLogger("sell_dwell.lead_capture.facebook_oauth")

OAUTH_SCOPES = "pages_show_list,leads_retrieval,pages_read_engagement,pages_manage_ads"
OAUTH_STATE_PREFIX = "fb_oauth_state:"
OAUTH_STATE_TTL_SECONDS = 600

# In-memory fallback used when Redis is unavailable (e.g. unit tests).
_memory_oauth_states: dict[str, float] = {}


def _prune_expired_memory_states() -> None:
    now = time.monotonic()
    expired = [key for key, expires_at in _memory_oauth_states.items() if expires_at <= now]
    for key in expired:
        _memory_oauth_states.pop(key, None)


async def create_oauth_state(redis_client: Any = None) -> str:
    """Generate and store a single-use CSRF state token with a 10-minute TTL."""
    state = secrets.token_urlsafe(32)
    if redis_client is not None:
        try:
            await redis_client.set(
                f"{OAUTH_STATE_PREFIX}{state}",
                "1",
                ex=OAUTH_STATE_TTL_SECONDS,
            )
            return state
        except Exception as exc:
            logger.warning("redis_oauth_state_store_failed error=%s", exc)

    _prune_expired_memory_states()
    _memory_oauth_states[state] = time.monotonic() + OAUTH_STATE_TTL_SECONDS
    return state


async def verify_oauth_state(state: str, redis_client: Any = None) -> bool:
    """Validate and consume a single-use CSRF state token."""
    if not state:
        return False

    if redis_client is not None:
        try:
            deleted = await redis_client.delete(f"{OAUTH_STATE_PREFIX}{state}")
            if deleted:
                return True
        except Exception as exc:
            logger.warning("redis_oauth_state_verify_failed error=%s", exc)

    _prune_expired_memory_states()
    expires_at = _memory_oauth_states.pop(state, None)
    return expires_at is not None and expires_at > time.monotonic()


def build_facebook_oauth_url(state: str, redirect_uri: str) -> str:
    """Build the Meta OAuth dialog URL using `config_id` or standard `scope`."""
    settings = get_settings()
    if not settings.meta_app_id:
        raise SyncConfigurationError("META_APP_ID is not configured")

    params: dict[str, str] = {
        "client_id": settings.meta_app_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "response_type": "code",
    }
    if settings.meta_login_config_id:
        params["config_id"] = settings.meta_login_config_id
    else:
        params["scope"] = OAUTH_SCOPES

    return f"https://www.facebook.com/{settings.meta_graph_api_version}/dialog/oauth?{urlencode(params)}"


async def exchange_code_for_token(
    code: str,
    redirect_uri: str,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Exchange an OAuth `code` for a Long-Lived User Access Token (~60 days)."""
    settings = get_settings()
    if not settings.meta_app_id or not settings.meta_app_secret:
        raise SyncConfigurationError("META_APP_ID and META_APP_SECRET must be configured")

    token_url = get_fb_graph_api_url("/oauth/access_token")
    async with _managed_http_client(http_client) as client:
        short_payload = await _graph_get(
            client,
            token_url,
            params={
                "client_id": settings.meta_app_id,
                "client_secret": settings.meta_app_secret,
                "redirect_uri": redirect_uri,
                "code": code,
            },
        )
        short_token = short_payload.get("access_token")
        if not short_token:
            raise FacebookGraphAPIError("Meta OAuth did not return a short-lived access token")

        long_payload = await _graph_get(
            client,
            token_url,
            params={
                "grant_type": "fb_exchange_token",
                "client_id": settings.meta_app_id,
                "client_secret": settings.meta_app_secret,
                "fb_exchange_token": short_token,
            },
        )
        long_token = long_payload.get("access_token")
        if not long_token:
            raise FacebookGraphAPIError("Meta OAuth did not return a long-lived access token")

        return {
            "access_token": long_token,
            "expires_in": long_payload.get("expires_in"),
        }


async def complete_facebook_oauth_connection(
    db: AsyncSession,
    code: str,
    redirect_uri: str,
    http_client: httpx.AsyncClient | None = None,
) -> tuple[FacebookConnection, int]:
    """Exchange OAuth code, upsert FacebookConnection, and sync Pages/Forms/Webhooks."""
    settings = get_settings()
    async with _managed_http_client(http_client) as client:
        token_data = await exchange_code_for_token(
            code=code,
            redirect_uri=redirect_uri,
            http_client=client,
        )
        long_token = token_data["access_token"]
        expires_in = token_data.get("expires_in")
        token_expires_at = (
            datetime.now(timezone.utc) + timedelta(seconds=int(expires_in))
            if expires_in is not None
            else None
        )

        account = await get_fb_account_details(client, long_token)
        fb_user_id = str(account.get("id") or "")
        if not fb_user_id:
            raise FacebookGraphAPIError("Failed to fetch Facebook user profile for OAuth token")
        fb_user_name = str(account.get("name") or fb_user_id)

        connection = await db.scalar(
            select(FacebookConnection).where(FacebookConnection.fb_user_id == fb_user_id)
        )
        scopes_str = settings.meta_login_config_id or OAUTH_SCOPES
        if connection is None:
            connection = FacebookConnection(
                fb_user_id=fb_user_id,
                fb_user_name=fb_user_name,
                user_access_token=long_token,
                token_expires_at=token_expires_at,
                scopes=scopes_str,
                status="connected",
            )
            db.add(connection)
        else:
            connection.fb_user_name = fb_user_name
            connection.user_access_token = long_token
            connection.token_expires_at = token_expires_at
            connection.scopes = scopes_str
            connection.status = "connected"

        await db.commit()
        await db.refresh(connection)

        pages = await fetch_and_store_pages_from_facebook(
            db=db,
            access_token=long_token,
            http_client=client,
            connection_id=connection.id,
            subscribe_webhooks=True,
        )

    return connection, len(pages)


__all__ = [
    "OAUTH_SCOPES",
    "build_facebook_oauth_url",
    "complete_facebook_oauth_connection",
    "create_oauth_state",
    "exchange_code_for_token",
    "subscribe_page_to_leadgen_webhook",
    "verify_oauth_state",
]
