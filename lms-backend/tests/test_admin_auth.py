"""Tests for HTTP Basic authentication on dashboard UIs and management APIs."""

import base64

import pytest
from httpx import AsyncClient

from app.core.config import get_settings


@pytest.fixture
def configure_admin_auth(monkeypatch: pytest.MonkeyPatch):
    """Helper fixture to temporarily override admin auth and environment settings."""

    def _apply(*, app_env: str = "development", username: str = "admin", password: str | None = None) -> None:
        monkeypatch.setenv("APP_ENV", app_env)
        monkeypatch.setenv("ADMIN_USERNAME", username)
        if password is None:
            monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
        else:
            monkeypatch.setenv("ADMIN_PASSWORD", password)
        get_settings.cache_clear()

    yield _apply
    get_settings.cache_clear()


def _basic_auth_header(username: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/dashboard",
        "/lead-sync",
        "/lead-routing",
        "/api-integrations",
        "/api/v1/leads",
        "/api/v1/api-clients",
        "/api/v1/routing/agents",
        "/api/v1/lead-sync/sources",
        "/api/v1/sdk/admin/forms",
    ],
)
async def test_protected_routes_require_basic_auth_when_password_configured(
    client: AsyncClient,
    configure_admin_auth,
    path: str,
) -> None:
    configure_admin_auth(password="super-secret-pass")

    unauth = await client.get(path)
    assert unauth.status_code == 401
    assert "Basic" in unauth.headers.get("www-authenticate", "")

    wrong = await client.get(path, headers=_basic_auth_header("admin", "wrong-pass"))
    assert wrong.status_code == 401

    ok = await client.get(path, headers=_basic_auth_header("admin", "super-secret-pass"))
    assert ok.status_code == 200


@pytest.mark.asyncio
async def test_public_endpoints_remain_accessible_without_admin_auth(
    client: AsyncClient,
    configure_admin_auth,
) -> None:
    configure_admin_auth(app_env="production", password="super-secret-pass")

    health = await client.get("/health")
    assert health.status_code == 200

    sdk_js = await client.get("/sdk/sell-dwell.js")
    assert sdk_js.status_code == 200

    oauth_cb = await client.get("/api/v1/lead-sync/facebook/oauth/callback?error=access_denied")
    assert oauth_cb.status_code == 200


@pytest.mark.asyncio
async def test_production_fails_closed_when_admin_password_missing(
    client: AsyncClient,
    configure_admin_auth,
) -> None:
    configure_admin_auth(app_env="production", password=None)

    resp = await client.get("/api/v1/leads")
    assert resp.status_code == 503
