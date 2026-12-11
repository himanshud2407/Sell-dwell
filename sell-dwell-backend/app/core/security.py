"""API key hashing, header redaction, and FastAPI authentication dependencies."""

import hashlib
import json
import secrets
from collections.abc import Mapping
from typing import Any

from fastapi import Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.models import ApiClient, WebhookLog

SENSITIVE_HEADERS = frozenset({"authorization", "x-api-key", "cookie", "set-cookie"})


def hash_api_key(raw_key: str) -> str:
    """Return the SHA-256 hex digest of an API key."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def sanitize_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of request headers with credential values redacted."""
    return {
        k: ("[REDACTED]" if k.lower() in SENSITIVE_HEADERS else v)
        for k, v in headers.items()
    }


def sanitize_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of a payload dict with `api_key` redacted for audit logs."""
    cleaned = dict(payload)
    if "api_key" in cleaned and cleaned["api_key"]:
        cleaned["api_key"] = "[REDACTED]"
    return cleaned


async def parse_raw_payload(request: Request) -> tuple[dict[str, Any], str | None]:
    """Safely parse JSON or form-encoded request bodies without raising.

    Returns:
        A tuple of (payload_dict, error_message).
        error_message is None when parsing succeeds.
    """
    content_type = (request.headers.get("content-type") or "").lower()
    raw_bytes = await request.body()

    if not raw_bytes:
        return {}, "Empty request body"

    if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
        try:
            form_data = await request.form()
            return {k: str(v) for k, v in form_data.items()}, None
        except Exception as exc:
            return {"_raw": raw_bytes.decode("utf-8", errors="replace")}, f"Invalid form payload: {exc}"

    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {"_raw": raw_bytes.decode("utf-8", errors="replace")}, f"Invalid JSON payload: {exc}"

    if not isinstance(parsed, dict):
        return {"_raw": parsed}, "JSON payload must be an object"

    return parsed, None


def _extract_api_key(
    request: Request,
    token: str | None,
    api_key: str | None = None,
    body_payload: Mapping[str, Any] | None = None,
) -> str | None:
    """Extract API key from X-API-Key, Authorization Bearer, query params, or body."""
    x_api_key = request.headers.get("x-api-key")
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()

    auth_header = request.headers.get("authorization")
    if auth_header:
        parts = auth_header.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            return parts[1].strip()

    if token and token.strip():
        return token.strip()

    if api_key and api_key.strip():
        return api_key.strip()

    if body_payload:
        body_key = body_payload.get("api_key")
        if isinstance(body_key, str) and body_key.strip():
            return body_key.strip()

    return None


async def verify_api_key(
    request: Request,
    token: str | None = Query(default=None, description="API key passed as query parameter"),
    api_key: str | None = Query(default=None, description="Sell.do-style api_key query parameter"),
    db: AsyncSession = Depends(get_db),
) -> ApiClient:
    """Authenticate an incoming webhook request and return the active ApiClient."""
    raw_key = _extract_api_key(request, token, api_key=api_key)
    raw_payload: dict[str, Any] | None = None
    if not raw_key:
        raw_payload, _ = await parse_raw_payload(request)
        raw_key = _extract_api_key(request, token, api_key=api_key, body_payload=raw_payload)

    source_type = request.path_params.get("source_type") or "unknown"

    client: ApiClient | None = None
    if raw_key:
        key_hash = hash_api_key(raw_key)
        client = await db.scalar(
            select(ApiClient).where(
                ApiClient.api_key_hash == key_hash,
                ApiClient.is_active.is_(True),
            )
        )

    if client is None:
        if raw_payload is None:
            raw_payload, _ = await parse_raw_payload(request)
        failed_log = WebhookLog(
            source_type=source_type,
            headers=sanitize_headers(request.headers),
            raw_payload=sanitize_payload(raw_payload),
            http_status=status.HTTP_401_UNAUTHORIZED,
            error_message="Missing or invalid API key",
        )
        db.add(failed_log)
        await db.commit()

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key",
        )

    return client


_http_basic = HTTPBasic(auto_error=False)


async def verify_admin_auth(
    credentials: HTTPBasicCredentials | None = Depends(_http_basic),
) -> str:
    """Enforce HTTP Basic Auth for dashboard UIs and management APIs.

    When ADMIN_PASSWORD is unset:
    - In production, fails closed with 503 Service Unavailable.
    - In development/test, allows access so local workflows remain frictionless.
    """
    settings = get_settings()
    if not settings.admin_password:
        if settings.is_production:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="ADMIN_PASSWORD must be configured in production",
            )
        return "dev-anonymous"

    username_ok = (
        credentials is not None
        and secrets.compare_digest(credentials.username.encode("utf-8"), settings.admin_username.encode("utf-8"))
    )
    password_ok = (
        credentials is not None
        and secrets.compare_digest(credentials.password.encode("utf-8"), settings.admin_password.encode("utf-8"))
    )
    if not (username_ok and password_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin credentials",
            headers={"WWW-Authenticate": 'Basic realm="Sell-dwell Admin"'},
        )

    return credentials.username
