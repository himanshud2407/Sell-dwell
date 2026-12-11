"""Tests for Meta / Facebook OAuth 2.0 popup flow, connections, and token-free sources."""

import uuid
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.models import (
    FacebookConnection,
    FacebookLeadForm,
    FacebookPage,
    LeadSyncSource,
)
from app.services import facebook_oauth, facebook_sync


@pytest_asyncio.fixture
async def fb_oauth_cleanup():
    """Clean up FacebookConnection, FacebookPage, and LeadSyncSource rows after each test."""
    connection_ids: list[uuid.UUID] = []
    fb_user_ids: list[str] = []
    page_ids: list[str] = []
    source_ids: list[uuid.UUID] = []

    yield {
        "connection_ids": connection_ids,
        "fb_user_ids": fb_user_ids,
        "page_ids": page_ids,
        "source_ids": source_ids,
    }

    async with AsyncSessionLocal() as db:
        if source_ids:
            await db.execute(delete(LeadSyncSource).where(LeadSyncSource.id.in_(source_ids)))
        if page_ids:
            await db.execute(delete(FacebookPage).where(FacebookPage.id.in_(page_ids)))
        if connection_ids:
            await db.execute(
                delete(FacebookConnection).where(FacebookConnection.id.in_(connection_ids))
            )
        if fb_user_ids:
            await db.execute(
                delete(FacebookConnection).where(FacebookConnection.fb_user_id.in_(fb_user_ids))
            )
        await db.commit()


def _mock_oauth_http_client(
    fb_user_id: str,
    fb_user_name: str,
    page_id: str,
    form_id: str,
) -> httpx.AsyncClient:
    """Build an httpx.AsyncClient backed by MockTransport for OAuth + Graph API calls."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/oauth/access_token"):
            if request.url.params.get("grant_type") == "fb_exchange_token":
                return httpx.Response(
                    200,
                    json={"access_token": "long_lived_user_tok", "expires_in": 5184000},
                )
            return httpx.Response(200, json={"access_token": "short_lived_user_tok"})
        if path.endswith("/v23.0/me"):
            return httpx.Response(200, json={"id": fb_user_id, "name": fb_user_name})
        if path.endswith("/v23.0/me/accounts"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": page_id,
                            "name": "OAuth Realty Page",
                            "category": "Real Estate",
                            "access_token": f"page_tok_{page_id}",
                        }
                    ]
                },
            )
        if path.endswith(f"/v23.0/{page_id}/subscribed_apps"):
            return httpx.Response(200, json={"success": True})
        if path.endswith(f"/v23.0/{page_id}/leadgen_forms"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": form_id,
                            "name": "OAuth Skyline Form",
                            "questions": [
                                {"id": "q1", "key": "full_name", "label": "Full Name", "type": "FULL_NAME"},
                                {"id": "q2", "key": "phone_number", "label": "Phone", "type": "PHONE"},
                            ],
                        }
                    ]
                },
            )
        return httpx.Response(404, json={"error": {"message": f"Unmocked path: {path}"}})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _patch_http_clients(monkeypatch, mock_client: httpx.AsyncClient) -> None:
    @staticmethod
    def _ctx(_=None):
        class _CM:
            async def __aenter__(self):
                return mock_client

            async def __aexit__(self, *args):
                return False

        return _CM()

    monkeypatch.setattr(facebook_sync, "_managed_http_client", _ctx.__func__)
    monkeypatch.setattr(facebook_oauth, "_managed_http_client", _ctx.__func__)


@pytest.mark.asyncio
async def test_oauth_start_redirect_scope_and_config_id(client, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "meta_app_id", "test_app_123")
    monkeypatch.setattr(settings, "meta_app_secret", "test_secret_456")
    monkeypatch.setattr(
        settings,
        "meta_oauth_redirect_uri",
        "http://test/api/v1/lead-sync/facebook/oauth/callback",
    )
    monkeypatch.setattr(settings, "meta_login_config_id", None)

    resp = await client.get("/api/v1/lead-sync/facebook/oauth/start", follow_redirects=False)
    assert resp.status_code == 302
    parsed = urlparse(resp.headers["location"])
    assert parsed.netloc == "www.facebook.com"
    assert parsed.path == "/v23.0/dialog/oauth"
    qs = parse_qs(parsed.query)
    assert qs["client_id"] == ["test_app_123"]
    assert qs["redirect_uri"] == ["http://test/api/v1/lead-sync/facebook/oauth/callback"]
    assert "state" in qs and len(qs["state"][0]) > 10
    assert "scope" in qs and "leads_retrieval" in qs["scope"][0]
    assert "config_id" not in qs

    # Now test config_id mode
    monkeypatch.setattr(settings, "meta_login_config_id", "biz_cfg_999")
    resp_cfg = await client.get("/api/v1/lead-sync/facebook/oauth/start", follow_redirects=False)
    assert resp_cfg.status_code == 302
    qs_cfg = parse_qs(urlparse(resp_cfg.headers["location"]).query)
    assert qs_cfg["config_id"] == ["biz_cfg_999"]
    assert "scope" not in qs_cfg


@pytest.mark.asyncio
async def test_oauth_callback_rejects_invalid_state_and_handles_error(client):
    # Missing / invalid state -> 400
    bad_resp = await client.get(
        "/api/v1/lead-sync/facebook/oauth/callback",
        params={"code": "abc", "state": "bogus_state"},
    )
    assert bad_resp.status_code == 400
    assert "Invalid or expired OAuth state" in bad_resp.text

    missing_resp = await client.get("/api/v1/lead-sync/facebook/oauth/callback")
    assert missing_resp.status_code == 400

    # Meta error param -> graceful HTML postMessage
    err_resp = await client.get(
        "/api/v1/lead-sync/facebook/oauth/callback",
        params={"error": "access_denied", "error_description": "User cancelled login"},
    )
    assert err_resp.status_code == 200
    assert "fb_oauth_complete" in err_resp.text
    assert "User cancelled login" in err_resp.text
    assert "window.opener.postMessage" in err_resp.text


@pytest.mark.asyncio
async def test_oauth_callback_persists_connection_pages_forms_and_postmessage(
    client, monkeypatch, fb_oauth_cleanup
):
    suffix = uuid.uuid4().hex[:8]
    fb_user_id = f"fb_user_{suffix}"
    page_id = f"oauth_page_{suffix}"
    form_id = f"oauth_form_{suffix}"
    fb_oauth_cleanup["fb_user_ids"].append(fb_user_id)
    fb_oauth_cleanup["page_ids"].append(page_id)

    settings = get_settings()
    monkeypatch.setattr(settings, "meta_app_id", "test_app_123")
    monkeypatch.setattr(settings, "meta_app_secret", "test_secret_456")
    monkeypatch.setattr(
        settings,
        "meta_oauth_redirect_uri",
        "http://test/api/v1/lead-sync/facebook/oauth/callback",
    )
    monkeypatch.setattr(settings, "meta_login_config_id", None)

    mock_client = _mock_oauth_http_client(
        fb_user_id=fb_user_id,
        fb_user_name="Priya Sharma",
        page_id=page_id,
        form_id=form_id,
    )
    _patch_http_clients(monkeypatch, mock_client)

    start_resp = await client.get("/api/v1/lead-sync/facebook/oauth/start", follow_redirects=False)
    assert start_resp.status_code == 302
    state = parse_qs(urlparse(start_resp.headers["location"]).query)["state"][0]

    cb_resp = await client.get(
        "/api/v1/lead-sync/facebook/oauth/callback",
        params={"code": "auth_code_123", "state": state},
    )
    assert cb_resp.status_code == 200
    assert "fb_oauth_complete" in cb_resp.text
    assert "Priya Sharma" in cb_resp.text
    assert "window.opener.postMessage" in cb_resp.text

    # Reusing the same state must fail (single-use CSRF protection)
    replay_resp = await client.get(
        "/api/v1/lead-sync/facebook/oauth/callback",
        params={"code": "auth_code_123", "state": state},
    )
    assert replay_resp.status_code == 400

    # Verify DB persistence
    async with AsyncSessionLocal() as db:
        conn = await db.scalar(
            select(FacebookConnection)
            .where(FacebookConnection.fb_user_id == fb_user_id)
            .options(selectinload(FacebookConnection.pages))
        )
        assert conn is not None
        assert conn.fb_user_name == "Priya Sharma"
        assert conn.user_access_token == "long_lived_user_tok"
        assert conn.token_expires_at is not None

        page = await db.scalar(
            select(FacebookPage)
            .where(FacebookPage.id == page_id)
            .options(selectinload(FacebookPage.forms).selectinload(FacebookLeadForm.questions))
        )
        assert page is not None
        assert page.connection_id == conn.id
        assert page.webhook_subscribed is True
        assert page.access_token == f"page_tok_{page_id}"
        assert len(page.forms) == 1
        assert page.forms[0].id == form_id
        assert len(page.forms[0].questions) == 2

    # Verify GET /facebook/connections redacts user_access_token
    list_resp = await client.get("/api/v1/lead-sync/facebook/connections")
    assert list_resp.status_code == 200
    conns = list_resp.json()
    matched = [c for c in conns if c["fb_user_id"] == fb_user_id]
    assert len(matched) == 1
    assert "user_access_token" not in matched[0]
    assert matched[0]["pages_count"] == 1


@pytest.mark.asyncio
async def test_connection_refresh_delete_and_tokenless_source_create(
    client, monkeypatch, fb_oauth_cleanup
):
    suffix = uuid.uuid4().hex[:8]
    fb_user_id = f"fb_ref_{suffix}"
    page_id = f"ref_page_{suffix}"
    form_id = f"ref_form_{suffix}"
    fb_oauth_cleanup["fb_user_ids"].append(fb_user_id)
    fb_oauth_cleanup["page_ids"].append(page_id)

    async with AsyncSessionLocal() as db:
        conn = FacebookConnection(
            fb_user_id=fb_user_id,
            fb_user_name="Arjun Mehta",
            user_access_token="stored_long_tok",
        )
        db.add(conn)
        await db.commit()
        await db.refresh(conn)
        conn_id = conn.id
    fb_oauth_cleanup["connection_ids"].append(conn_id)

    mock_client = _mock_oauth_http_client(
        fb_user_id=fb_user_id,
        fb_user_name="Arjun Mehta",
        page_id=page_id,
        form_id=form_id,
    )
    _patch_http_clients(monkeypatch, mock_client)

    # Refresh connection fetches pages & forms
    ref_resp = await client.post(f"/api/v1/lead-sync/facebook/connections/{conn_id}/refresh")
    assert ref_resp.status_code == 200
    assert ref_resp.json()["pages_count"] == 1

    # Creating a LeadSyncSource without access_token succeeds using stored FacebookPage.access_token
    src_resp = await client.post(
        "/api/v1/lead-sync/sources",
        json={
            "name": f"Tokenless Source {suffix}",
            "type": "Facebook",
            "enabled": True,
            "background_sync_frequency": "Hourly",
            "facebook_page_id": page_id,
            "facebook_lead_form_id": form_id,
        },
    )
    assert src_resp.status_code == 201
    src_data = src_resp.json()
    fb_oauth_cleanup["source_ids"].append(uuid.UUID(src_data["id"]))
    assert src_data["facebook_page_id"] == page_id
    assert "access_token" not in src_data

    # Missing both access_token and facebook_page_id -> 400
    bad_src = await client.post(
        "/api/v1/lead-sync/sources",
        json={"name": f"Missing Token {suffix}", "type": "Facebook"},
    )
    assert bad_src.status_code == 400

    # Delete connection -> 204
    del_resp = await client.delete(f"/api/v1/lead-sync/facebook/connections/{conn_id}")
    assert del_resp.status_code == 204

    # Subsequent refresh -> 404
    missing_ref = await client.post(f"/api/v1/lead-sync/facebook/connections/{conn_id}/refresh")
    assert missing_ref.status_code == 404


@pytest.mark.asyncio
async def test_lead_sync_ui_has_facebook_oauth_controls(client):
    resp = await client.get("/lead-sync")
    assert resp.status_code == 200
    assert "Continue with Facebook" in resp.text
    assert "Connected Pages &amp; Lead Forms" in resp.text
    assert "Advanced: Connect with Manual Access Token" in resp.text
