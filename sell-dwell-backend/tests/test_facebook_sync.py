"""Tests for Meta / Facebook Lead Ads syncing, endpoints, webhooks, and ARQ tasks."""

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timezone

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.models import (
    FacebookLeadForm,
    FacebookPage,
    FailedLeadSyncLog,
    Lead,
    LeadSyncSource,
    WebhookLog,
)
from app.services.facebook_sync import get_fb_graph_api_url
from app.workers.lead_tasks import sync_leads_from_all_enabled_sources


@pytest_asyncio.fixture
async def fb_sync_cleanup():
    """Clean up any Facebook sync test records after each test."""
    page_ids: list[str] = []
    source_ids: list[uuid.UUID] = []
    fb_lead_ids: list[str] = []
    phones: list[str] = []

    yield {
        "page_ids": page_ids,
        "source_ids": source_ids,
        "fb_lead_ids": fb_lead_ids,
        "phones": phones,
    }

    async with AsyncSessionLocal() as db:
        if fb_lead_ids:
            await db.execute(delete(FailedLeadSyncLog).where(FailedLeadSyncLog.facebook_lead_id.in_(fb_lead_ids)))
            await db.execute(delete(Lead).where(Lead.facebook_lead_id.in_(fb_lead_ids)))
        if phones:
            await db.execute(delete(Lead).where(Lead.phone.in_(phones)))
        if source_ids:
            await db.execute(delete(FailedLeadSyncLog).where(FailedLeadSyncLog.source_id.in_(source_ids)))
            await db.execute(delete(LeadSyncSource).where(LeadSyncSource.id.in_(source_ids)))
        if page_ids:
            await db.execute(delete(FacebookPage).where(FacebookPage.id.in_(page_ids)))
        await db.execute(delete(WebhookLog).where(WebhookLog.source_type == "facebook_webhook"))
        await db.commit()


def _mock_graph_client(routes: dict[str, dict]) -> httpx.AsyncClient:
    """Build an httpx.AsyncClient backed by MockTransport for Meta Graph API."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        for suffix, payload in routes.items():
            if path.endswith(suffix):
                return httpx.Response(200, json=payload)
        return httpx.Response(404, json={"error": {"message": f"Unmocked path: {path}"}})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_graph_api_url_uses_v23():
    assert get_fb_graph_api_url("/me/accounts") == "https://graph.facebook.com/v23.0/me/accounts"
    assert get_fb_graph_api_url("me") == "https://graph.facebook.com/v23.0/me"


@pytest.mark.asyncio
async def test_lead_sync_ui_route(client):
    resp = await client.get("/lead-sync")
    assert resp.status_code == 200
    assert "Lead Sources" in resp.text
    assert "Incoming Meta / Facebook Leads" in resp.text


@pytest.mark.asyncio
async def test_fetch_pages_forms_and_update_mappings(client, monkeypatch, fb_sync_cleanup):
    suffix = uuid.uuid4().hex[:8]
    page_id = f"page_{suffix}"
    form_id = f"form_{suffix}"
    fb_sync_cleanup["page_ids"].append(page_id)

    mock_client = _mock_graph_client(
        {
            "/v23.0/me": {"id": "user_123", "name": "Test User"},
            "/v23.0/me/accounts": {
                "data": [
                    {
                        "id": page_id,
                        "name": "SellDwell Realty",
                        "category": "Real Estate",
                        "access_token": "page_tok_123",
                    }
                ]
            },
            f"/v23.0/{page_id}/leadgen_forms": {
                "data": [
                    {
                        "id": form_id,
                        "name": "Skyline Towers Campaign",
                        "questions": [
                            {"id": "q1", "key": "full_name", "label": "Full Name", "type": "FULL_NAME"},
                            {"id": "q2", "key": "phone_number", "label": "Phone", "type": "PHONE"},
                            {"id": "q3", "key": "preferred_project", "label": "Project", "type": "CUSTOM"},
                        ],
                    }
                ]
            },
        }
    )

    from app.services import facebook_sync

    @staticmethod
    def _ctx(_=None):
        class _CM:
            async def __aenter__(self):
                return mock_client

            async def __aexit__(self, *args):
                return False

        return _CM()

    monkeypatch.setattr(facebook_sync, "_managed_http_client", _ctx.__func__)

    resp = await client.post(
        "/api/v1/lead-sync/facebook/pages/fetch",
        json={"access_token": "user_tok_123"},
    )
    assert resp.status_code == 200
    pages = resp.json()
    assert len(pages) == 1
    assert pages[0]["id"] == page_id
    assert pages[0]["forms"][0]["id"] == form_id
    questions = {q["key"]: q["mapped_to_sell_dwell_field"] for q in pages[0]["forms"][0]["questions"]}
    assert questions["full_name"] == "name"
    assert questions["phone_number"] == "phone"
    assert questions["preferred_project"] is None

    # Update custom question mapping
    map_resp = await client.put(
        f"/api/v1/lead-sync/facebook/forms/{form_id}/questions",
        json={"mappings": [{"key": "preferred_project", "mapped_to_sell_dwell_field": "project_name"}]},
    )
    assert map_resp.status_code == 200
    updated_q = {q["key"]: q["mapped_to_sell_dwell_field"] for q in map_resp.json()["questions"]}
    assert updated_q["preferred_project"] == "project_name"


@pytest.mark.asyncio
async def test_source_crud_and_sync_lifecycle(client, monkeypatch, fb_sync_cleanup):
    suffix = uuid.uuid4().hex[:8]
    page_id = f"page_{suffix}"
    form_id = f"form_{suffix}"
    lead1_id = f"fb_lead_1_{suffix}"
    lead2_id = f"fb_lead_2_{suffix}"
    lead_bad_id = f"fb_lead_bad_{suffix}"
    phone1 = "+919876543210"
    fb_sync_cleanup["page_ids"].append(page_id)
    fb_sync_cleanup["fb_lead_ids"].extend([lead1_id, lead2_id, lead_bad_id])
    fb_sync_cleanup["phones"].append(phone1)

    async with AsyncSessionLocal() as db:
        db.add(FacebookPage(id=page_id, page_name="Test Page", access_token="ptok"))
        await db.flush()
        form = FacebookLeadForm(id=form_id, page_id=page_id, form_name="Test Form")
        db.add(form)
        await db.commit()

    # Create source
    create_resp = await client.post(
        "/api/v1/lead-sync/sources",
        json={
            "name": f"FB Source {suffix}",
            "type": "Facebook",
            "access_token": "tok_abc",
            "enabled": True,
            "background_sync_frequency": "Hourly",
            "facebook_page_id": page_id,
            "facebook_lead_form_id": form_id,
        },
    )
    assert create_resp.status_code == 201
    source_id = create_resp.json()["id"]
    fb_sync_cleanup["source_ids"].append(uuid.UUID(source_id))
    assert "access_token" not in create_resp.json()

    # Duplicate active source for same form should be rejected (409)
    dup_source_resp = await client.post(
        "/api/v1/lead-sync/sources",
        json={
            "name": f"FB Source Dup {suffix}",
            "type": "Facebook",
            "access_token": "tok_abc",
            "enabled": True,
            "facebook_lead_form_id": form_id,
        },
    )
    assert dup_source_resp.status_code == 409

    # Mock Graph API leads response
    captured_params: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_params.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": lead1_id,
                        "created_time": "2026-12-04T10:00:00+0000",
                        "field_data": [
                            {"name": "full_name", "values": ["Aarav Sharma"]},
                            {"name": "phone_number", "values": ["9876543210"]},
                            {"name": "email", "values": ["aarav@example.com"]},
                        ],
                    },
                    {
                        # Same phone as lead1 -> should be logged as Duplicate
                        "id": lead2_id,
                        "created_time": "2026-12-04T10:05:00+0000",
                        "field_data": [
                            {"name": "full_name", "values": ["Aarav Dup"]},
                            {"name": "phone_number", "values": ["+919876543210"]},
                        ],
                    },
                    {
                        # Missing contact info -> should be logged as Failure
                        "id": lead_bad_id,
                        "created_time": "2026-12-04T10:06:00+0000",
                        "field_data": [
                            {"name": "full_name", "values": ["No Contact"]},
                        ],
                    },
                ]
            },
        )

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    from app.main import app as fastapi_app
    from app.services import facebook_sync

    # Force inline processing in this test so Lead persistence is asserted synchronously
    fastapi_app.state.arq_pool = None

    def _ctx(_=None):
        class _CM:
            async def __aenter__(self):
                return mock_client

            async def __aexit__(self, *args):
                return False

        return _CM()

    monkeypatch.setattr(facebook_sync, "_managed_http_client", _ctx)

    sync_resp = await client.post(f"/api/v1/lead-sync/sources/{source_id}/sync")
    assert sync_resp.status_code == 200
    summary = sync_resp.json()
    assert summary["status"] == "completed"
    assert summary["fetched"] == 3
    assert summary["created"] == 1
    assert summary["duplicates"] == 1
    assert summary["failed"] == 1
    assert summary["last_synced_at"] is not None

    # Second sync should pass `filtering` with `time_created` and skip lead1
    sync_resp_2 = await client.post(f"/api/v1/lead-sync/sources/{source_id}/sync")
    assert sync_resp_2.status_code == 200
    assert "filtering" in captured_params[1]
    assert sync_resp_2.json()["skipped"] == 1

    # Verify Failure logs exist
    failures_resp = await client.get(f"/api/v1/lead-sync/failures?source_id={source_id}")
    assert failures_resp.status_code == 200
    logs = failures_resp.json()
    assert len(logs) >= 2

    # Fix a failed log's lead_data and retry
    bad_log = next(l for l in logs if l["facebook_lead_id"] == lead_bad_id)
    async with AsyncSessionLocal() as db:
        row = await db.get(FailedLeadSyncLog, uuid.UUID(bad_log["id"]))
        row.lead_data = {
            "id": lead_bad_id,
            "field_data": [
                {"name": "full_name", "values": ["Fixed Contact"]},
                {"name": "email", "values": [f"fixed_{suffix}@example.com"]},
            ],
        }
        await db.commit()

    retry_resp = await client.post(f"/api/v1/lead-sync/failures/{bad_log['id']}/retry")
    assert retry_resp.status_code == 200
    assert retry_resp.json()["type"] == "Synced"

    # Run ARQ background sync helper for Hourly
    arq_result = await sync_leads_from_all_enabled_sources({}, "Hourly")
    assert arq_result["frequency"] == "Hourly"
    assert arq_result["synced"] >= 1


@pytest.mark.asyncio
async def test_meta_webhook_verification_and_leadgen_event(client, monkeypatch, fb_sync_cleanup):
    suffix = uuid.uuid4().hex[:8]
    page_id = f"page_wh_{suffix}"
    form_id = f"form_wh_{suffix}"
    leadgen_id = f"lg_{suffix}"
    phone = "+919811112222"
    fb_sync_cleanup["page_ids"].append(page_id)
    fb_sync_cleanup["fb_lead_ids"].append(leadgen_id)
    fb_sync_cleanup["phones"].append(phone)

    settings = get_settings()
    monkeypatch.setattr(settings, "meta_webhook_verify_token", "verify_secret_123")
    monkeypatch.setattr(settings, "meta_app_secret", "app_secret_456")

    # Verification challenge
    bad_verify = await client.get(
        "/api/v1/webhooks/meta?hub.mode=subscribe&hub.verify_token=wrong&hub.challenge=999"
    )
    assert bad_verify.status_code == 403

    ok_verify = await client.get(
        "/api/v1/webhooks/meta?hub.mode=subscribe&hub.verify_token=verify_secret_123&hub.challenge=12345"
    )
    assert ok_verify.status_code == 200
    assert ok_verify.text == "12345"

    # Seed page, form, and enabled source
    async with AsyncSessionLocal() as db:
        db.add(FacebookPage(id=page_id, page_name="WH Page", access_token="ptok"))
        await db.flush()
        db.add(FacebookLeadForm(id=form_id, page_id=page_id, form_name="WH Form"))
        await db.flush()
        src = LeadSyncSource(
            name=f"WH Source {suffix}",
            type="Facebook",
            access_token="tok_wh",
            enabled=True,
            facebook_page_id=page_id,
            facebook_lead_form_id=form_id,
        )
        db.add(src)
        await db.commit()
        fb_sync_cleanup["source_ids"].append(src.id)

    mock_client = _mock_graph_client(
        {
            f"/v23.0/{leadgen_id}": {
                "id": leadgen_id,
                "created_time": "2026-12-04T11:00:00+0000",
                "field_data": [
                    {"name": "full_name", "values": ["Webhook Lead"]},
                    {"name": "phone_number", "values": ["9811112222"]},
                ],
            }
        }
    )
    from app.main import app as fastapi_app
    from app.services import facebook_sync

    # Force inline processing in this test so Lead persistence is asserted synchronously
    fastapi_app.state.arq_pool = None

    def _ctx(_=None):
        class _CM:
            async def __aenter__(self):
                return mock_client

            async def __aexit__(self, *args):
                return False

        return _CM()

    monkeypatch.setattr(facebook_sync, "_managed_http_client", _ctx)

    payload_bytes = json.dumps(
        {
            "object": "page",
            "entry": [
                {
                    "id": page_id,
                    "changes": [
                        {
                            "field": "leadgen",
                            "value": {
                                "page_id": page_id,
                                "form_id": form_id,
                                "leadgen_id": leadgen_id,
                            },
                        }
                    ],
                }
            ],
        }
    ).encode("utf-8")

    # Invalid signature -> 401
    bad_sig_resp = await client.post(
        "/api/v1/webhooks/meta",
        content=payload_bytes,
        headers={"content-type": "application/json", "x-hub-signature-256": "sha256=bad"},
    )
    assert bad_sig_resp.status_code == 401

    # Valid signature -> 200
    valid_sig = "sha256=" + hmac.new(b"app_secret_456", payload_bytes, hashlib.sha256).hexdigest()
    ok_resp = await client.post(
        "/api/v1/webhooks/meta",
        content=payload_bytes,
        headers={"content-type": "application/json", "x-hub-signature-256": valid_sig},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["status"] == "accepted"

    async with AsyncSessionLocal() as db:
        lead = await db.scalar(select(Lead).where(Lead.facebook_lead_id == leadgen_id))
        assert lead is not None
        assert lead.name == "Webhook Lead"
        assert lead.phone == phone
        assert lead.source_type == "facebook"
