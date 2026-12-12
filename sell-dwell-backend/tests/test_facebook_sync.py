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


async def test_chatbotx_forwarding_skips_when_url_unset(monkeypatch, caplog):
    from app.services.facebook_sync import forward_lead_to_chatbotx

    settings = get_settings()
    monkeypatch.setattr(settings, "chatbotx_webhook_url", None)

    called = False

    class _FailIfCalledClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            nonlocal called
            called = True
            raise AssertionError("httpx.AsyncClient.post should not be called")

    monkeypatch.setattr(httpx, "AsyncClient", _FailIfCalledClient)

    lead = Lead(
        name="Skip Lead",
        email="skip@example.com",
        phone="+919800000001",
        source_type="facebook",
        facebook_lead_id="lg_skip_1",
    )
    with caplog.at_level("WARNING"):
        await forward_lead_to_chatbotx(lead)

    assert not called
    assert "CHATBOTX_WEBHOOK_URL is not set; skipping ChatbotX sync" in caplog.text


async def test_chatbotx_forwarding_posts_and_never_breaks_lms_save(
    monkeypatch, fb_sync_cleanup, caplog
):
    from app.services.facebook_sync import FacebookSyncRunner

    settings = get_settings()
    webhook_url = "https://app.chatbotx.io/api/hooks/iwh_test_123"
    monkeypatch.setattr(settings, "chatbotx_webhook_url", webhook_url)

    captured_requests: list[dict] = []
    next_behavior = {"status": 202, "body": {"accepted": True, "requestId": "req_1"}, "exc": None}

    class _MockChatbotXClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            captured_requests.append({"url": url, "json": json, "headers": headers})
            if next_behavior["exc"] is not None:
                raise next_behavior["exc"]
            return httpx.Response(
                next_behavior["status"],
                json=next_behavior["body"],
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(httpx, "AsyncClient", _MockChatbotXClient)

    suffix = uuid.uuid4().hex[:8]
    page_id = f"page_cbx_{suffix}"
    form_id = f"form_cbx_{suffix}"
    fb_sync_cleanup["page_ids"].append(page_id)

    async with AsyncSessionLocal() as db:
        db.add(FacebookPage(id=page_id, page_name="CBX Page", access_token="ptok"))
        await db.flush()
        db.add(FacebookLeadForm(id=form_id, page_id=page_id, form_name="CBX Form"))
        await db.flush()
        src = LeadSyncSource(
            name=f"CBX Source {suffix}",
            type="Facebook",
            access_token="tok_cbx",
            enabled=True,
            facebook_page_id=page_id,
            facebook_lead_form_id=form_id,
        )
        db.add(src)
        await db.commit()
        fb_sync_cleanup["source_ids"].append(src.id)

        runner = FacebookSyncRunner(src)

        # 1. 202 Accepted -> saved in LMS + forwarded with expected headers & body
        lg_ok = f"lg_cbx_ok_{suffix}"
        phone_ok = "+919822220001"
        fb_sync_cleanup["fb_lead_ids"].append(lg_ok)
        fb_sync_cleanup["phones"].append(phone_ok)
        outcome_ok = await runner.sync_single_lead(
            db,
            {
                "id": lg_ok,
                "field_data": [
                    {"name": "full_name", "values": ["ChatbotX Lead"]},
                    {"name": "email", "values": ["cbx@example.com"]},
                    {"name": "phone_number", "values": ["9822220001"]},
                ],
            },
        )
        assert outcome_ok == "created"
        assert len(captured_requests) == 1
        req = captured_requests[0]
        assert req["url"] == webhook_url
        assert req["headers"] == {
            "Content-Type": "application/json",
            "Idempotency-Key": lg_ok,
        }
        assert req["json"] == {
            "lead_id": lg_ok,
            "full_name": "ChatbotX Lead",
            "email": "cbx@example.com",
            "phone": phone_ok,
        }

        # 2. 500 Internal Server Error from ChatbotX -> logged, LMS lead still saved
        next_behavior.update({"status": 500, "body": {"error": "boom"}, "exc": None})
        lg_err = f"lg_cbx_err_{suffix}"
        phone_err = "+919822220002"
        fb_sync_cleanup["fb_lead_ids"].append(lg_err)
        fb_sync_cleanup["phones"].append(phone_err)
        with caplog.at_level("ERROR"):
            outcome_err = await runner.sync_single_lead(
                db,
                {
                    "id": lg_err,
                    "field_data": [
                        {"name": "full_name", "values": ["Error Lead"]},
                        {"name": "phone_number", "values": ["9822220002"]},
                    ],
                },
            )
        assert outcome_err == "created"
        assert "ChatbotX webhook failed: status=500" in caplog.text
        saved_err = await db.scalar(select(Lead).where(Lead.facebook_lead_id == lg_err))
        assert saved_err is not None

        # 3. Network timeout/error -> caught & logged, LMS lead still saved
        next_behavior.update(
            {"exc": httpx.ConnectError("connection refused", request=httpx.Request("POST", webhook_url))}
        )
        lg_exc = f"lg_cbx_exc_{suffix}"
        phone_exc = "+919822220003"
        fb_sync_cleanup["fb_lead_ids"].append(lg_exc)
        fb_sync_cleanup["phones"].append(phone_exc)
        with caplog.at_level("ERROR"):
            outcome_exc = await runner.sync_single_lead(
                db,
                {
                    "id": lg_exc,
                    "field_data": [
                        {"name": "full_name", "values": ["Timeout Lead"]},
                        {"name": "phone_number", "values": ["9822220003"]},
                    ],
                },
            )
        assert outcome_exc == "created"
        assert "Error forwarding lead to ChatbotX" in caplog.text
        saved_exc = await db.scalar(select(Lead).where(Lead.facebook_lead_id == lg_exc))
        assert saved_exc is not None


@pytest.mark.asyncio
async def test_custom_and_unmapped_fields_and_new_form_questions(
    client, monkeypatch, fb_sync_cleanup
):
    from app.core.database import engine
    from app.models import LeadNote
    from app.services import facebook_sync

    await engine.dispose()

    suffix = uuid.uuid4().hex[:8]
    page_id = f"page_cf_{suffix}"
    form_id = f"form_cf_{suffix}"
    fb_lead_id = f"lg_cf_{suffix}"
    phone = "+919833330001"
    fb_sync_cleanup["page_ids"].append(page_id)
    fb_sync_cleanup["fb_lead_ids"].append(fb_lead_id)
    fb_sync_cleanup["phones"].append(phone)

    fetch_round = {"n": 1}

    def _build_client():
        questions_r1 = [
            {"id": "q1", "key": "full_name", "label": "Full Name", "type": "FULL_NAME"},
            {"id": "q2", "key": "phone_number", "label": "Phone", "type": "PHONE"},
            {"id": "q3", "key": "org_name", "label": "Company", "type": "CUSTOM"},
        ]
        questions_r2 = [
            *questions_r1,
            {"id": "q4", "key": "preferred_bhk", "label": "BHK", "type": "CUSTOM"},
            {"id": "q5", "key": "extra_comments", "label": "Comments", "type": "CUSTOM"},
        ]
        return _mock_graph_client(
            {
                "/v23.0/me": {"id": "user_cf", "name": "CF User"},
                "/v23.0/me/accounts": {
                    "data": [
                        {
                            "id": page_id,
                            "name": "CF Page",
                            "category": "Real Estate",
                            "access_token": "page_tok_cf",
                        }
                    ]
                },
                f"/v23.0/{page_id}/leadgen_forms": {
                    "data": [
                        {
                            "id": form_id,
                            "name": "Custom Form",
                            "questions": questions_r1 if fetch_round["n"] == 1 else questions_r2,
                        }
                    ]
                },
                f"/v23.0/{form_id}/leads": {
                    "data": [
                        {
                            "id": fb_lead_id,
                            "created_time": "2026-12-12T10:00:00+0000",
                            "field_data": [
                                {"name": "full_name", "values": ["Custom Field Lead"]},
                                {"name": "phone_number", "values": ["9833330001"]},
                                {"name": "org_name", "values": ["Acme Realty"]},
                                {"name": "preferred_bhk", "values": ["2 BHK", "3 BHK"]},
                                {"name": "extra_comments", "values": ["Call after 6 PM"]},
                                {"name": "city_preference", "values": ["Pune"]},
                            ],
                        }
                    ]
                },
            }
        )

    @staticmethod
    def _ctx(_=None):
        mock_client = _build_client()

        class _CM:
            async def __aenter__(self):
                return mock_client

            async def __aexit__(self, *args):
                return False

        return _CM()

    monkeypatch.setattr(facebook_sync, "_managed_http_client", _ctx.__func__)

    # 1. First fetch stores initial form + 3 questions
    r1 = await client.post(
        "/api/v1/lead-sync/facebook/pages/fetch",
        json={"access_token": "user_tok_cf"},
    )
    assert r1.status_code == 200
    assert {q["key"] for q in r1.json()[0]["forms"][0]["questions"]} == {
        "full_name",
        "phone_number",
        "org_name",
    }

    # 2. Second fetch on existing form adds newly created questions
    fetch_round["n"] = 2
    r2 = await client.post(
        "/api/v1/lead-sync/facebook/pages/fetch",
        json={"access_token": "user_tok_cf"},
    )
    assert r2.status_code == 200
    assert {q["key"] for q in r2.json()[0]["forms"][0]["questions"]} == {
        "full_name",
        "phone_number",
        "org_name",
        "preferred_bhk",
        "extra_comments",
    }

    # 3. Map org_name -> company, extra_comments -> note, preferred_bhk -> custom_fields
    map_resp = await client.put(
        f"/api/v1/lead-sync/facebook/forms/{form_id}/questions",
        json={
            "mappings": [
                {"key": "org_name", "mapped_to_sell_dwell_field": "company"},
                {"key": "extra_comments", "mapped_to_sell_dwell_field": "note"},
                {"key": "preferred_bhk", "mapped_to_sell_dwell_field": "custom_fields"},
            ]
        },
    )
    assert map_resp.status_code == 200

    # 4. Create source and sync lead
    src_resp = await client.post(
        "/api/v1/lead-sync/sources",
        json={
            "name": f"CF Source {suffix}",
            "type": "Facebook",
            "facebook_page_id": page_id,
            "facebook_lead_form_id": form_id,
        },
    )
    assert src_resp.status_code == 201
    source_id = src_resp.json()["id"]
    fb_sync_cleanup["source_ids"].append(source_id)

    sync_resp = await client.post(f"/api/v1/lead-sync/sources/{source_id}/sync?async_mode=false")
    assert sync_resp.status_code == 200
    assert sync_resp.json()["created"] == 1

    async with AsyncSessionLocal() as db:
        saved = await db.scalar(select(Lead).where(Lead.facebook_lead_id == fb_lead_id))
        assert saved is not None
        assert saved.project_name == "Custom Form"
        assert saved.company == "Acme Realty"
        assert saved.custom_fields == {
            "preferred_bhk": "2 BHK, 3 BHK",
            "city_preference": "Pune",
        }
        note = await db.scalar(select(LeadNote).where(LeadNote.lead_id == saved.id))
        assert note is not None
        assert note.note == "Call after 6 PM"
