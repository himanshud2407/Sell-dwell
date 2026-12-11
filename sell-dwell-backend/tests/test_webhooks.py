"""Automated tests for Sell.dwell Lead Capture webhook ingestion, auth, normalization, and deduplication."""

import pytest
from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.models import WebhookLog


@pytest.mark.asyncio
async def test_webhook_returns_401_on_missing_or_invalid_api_key(client):
    """Missing or invalid API keys must return 401 and log an audit entry."""
    resp_missing = await client.post("/api/v1/webhooks/leads", json={"name": "No Auth"})
    assert resp_missing.status_code == 401

    resp_invalid = await client.post(
        "/api/v1/webhooks/leads/magicbricks",
        headers={"X-API-Key": "definitely_wrong_key"},
        json={"name": "Bad Auth", "phone": "9876543210"},
    )
    assert resp_invalid.status_code == 401

    async with AsyncSessionLocal() as db:
        log = await db.scalar(
            select(WebhookLog)
            .where(WebhookLog.source_type == "magicbricks", WebhookLog.http_status == 401)
            .order_by(WebhookLog.created_at.desc())
            .limit(1)
        )
        assert log is not None
        assert log.headers.get("x-api-key") == "[REDACTED]"


@pytest.mark.asyncio
async def test_webhook_accepts_json_and_normalizes_phone(client, api_client_factory):
    """JSON payload with X-API-Key normalizes Indian phone numbers to E.164."""
    create_client, track_phone = api_client_factory
    _, token = await create_client(source_type="99acres")
    track_phone("+919876500111")

    resp = await client.post(
        "/api/v1/webhooks/leads/99acres",
        headers={"X-API-Key": token},
        json={
            "lead_name": "Aarav Sharma",
            "contact_no": "9876500111",
            "email": "AARAV@Example.COM",
            "project": "Emerald Heights",
            "srd": "SRD-99",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "success"
    assert data["lead"]["phone"] == "+919876500111"
    assert data["lead"]["email"] == "aarav@example.com"
    assert data["lead"]["project_name"] == "Emerald Heights"
    assert data["lead"]["campaign_id"] == "SRD-99"
    assert data["lead_id"] is not None


@pytest.mark.asyncio
async def test_webhook_accepts_form_urlencoded_payload(client, api_client_factory):
    """Legacy portals sending application/x-www-form-urlencoded must be parsed cleanly."""
    create_client, track_phone = api_client_factory
    _, token = await create_client(source_type="magicbricks")
    track_phone("+919876500222")

    resp = await client.post(
        f"/api/v1/webhooks/leads/magicbricks?token={token}",
        data={
            "buyer_name": "Meera Nair",
            "mobile": "+91 98765 00222",
            "project_name": "Palm Meadows",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "success"
    assert data["source_type"] == "magicbricks"
    assert data["lead"]["name"] == "Meera Nair"
    assert data["lead"]["phone"] == "+919876500222"


@pytest.mark.asyncio
async def test_webhook_returns_400_when_phone_and_email_missing(client, api_client_factory):
    """Payloads missing both phone and email must return 400 and log the error."""
    create_client, _ = api_client_factory
    _, token = await create_client(source_type="housing")

    resp = await client.post(
        "/api/v1/webhooks/leads/housing",
        headers={"Authorization": f"Bearer {token}"},
        json={"name": "Incomplete Lead"},
    )
    assert resp.status_code == 400
    assert "phone" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_deduplication_allow_re_engage_true_and_false(client, api_client_factory):
    """Duplicate phone increments re_engaged_count if allowed, or is ignored if disabled."""
    create_client, track_phone = api_client_factory
    _, token_reengage = await create_client(source_type="magicbricks", allow_re_engage=True)
    _, token_ignore = await create_client(source_type="housing", allow_re_engage=False)
    track_phone("+919876500333")

    first = await client.post(
        f"/api/v1/webhooks/leads/magicbricks?token={token_reengage}",
        json={"buyer_name": "Karan", "mobile": "9876500333"},
    )
    assert first.status_code == 200
    assert first.json()["status"] == "success"
    assert first.json()["re_engaged_count"] == 0
    lead_id = first.json()["lead_id"]

    second = await client.post(
        f"/api/v1/webhooks/leads/magicbricks?token={token_reengage}",
        json={"buyer_name": "Karan", "mobile": "+91 98765 00333"},
    )
    assert second.status_code == 200
    assert second.json()["status"] == "re_engaged"
    assert second.json()["lead_id"] == lead_id
    assert second.json()["re_engaged_count"] == 1

    third = await client.post(
        f"/api/v1/webhooks/leads/housing?token={token_ignore}",
        json={"lead_name": "Karan", "phone": "9876500333"},
    )
    assert third.status_code == 200
    assert third.json()["status"] == "duplicate_ignored"
    assert third.json()["lead_id"] == lead_id
    assert third.json()["re_engaged_count"] == 1


@pytest.mark.asyncio
async def test_lead_create_api_with_body_api_key_and_nested_payload(client, api_client_factory):
    """Sell.do Lead Create API accepts body `api_key`, nested objects, and appends notes."""
    create_client, track_phone = api_client_factory
    _, token = await create_client(source_type="selldo", allow_re_engage=True)
    track_phone("+919876500444")

    payload = {
        "api_key": token,
        "form_id": "selldo_form_99",
        "campaign": {"srd": "srd_meta_01", "campaign_id": "camp_diwali_2026"},
        "lead": {
            "name": "Vikram Desai",
            "email": "vikram@acme.in",
            "phone": "9876500444",
            "project_id": "proj_sky_01",
            "sales": "agent_rohit",
            "profile": {"company": "Acme Corp"},
        },
        "requirement": {
            "bhk": 3,
            "property_type": "Apartment",
            "purpose": "Self Use",
            "locations": ["Baner", "Wakad"],
            "min_budget": 8000000,
            "max_budget": 12000000,
            "min_possession": "2026-12",
            "max_possession": "2027-06",
        },
        "custom_fields": {"preferred_floor": "high", "parking": "2"},
        "note": "Interested in 3 BHK east-facing unit.",
    }

    resp = await client.post("/api/v1/leads/create", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "success"
    assert data["lead"]["form_id"] == "selldo_form_99"
    assert data["lead"]["srd"] == "srd_meta_01"
    assert data["lead"]["project_id"] == "proj_sky_01"
    assert data["lead"]["assigned_to"] == "agent_rohit"
    assert data["lead"]["company"] == "Acme Corp"
    assert data["lead"]["requirement"]["bhk"] == 3
    assert data["lead"]["custom_fields"]["preferred_floor"] == "high"

    # Re-engage with a second note
    resp2 = await client.post(
        "/api/v1/webhooks/leads",
        json={
            "api_key": token,
            "lead": {"name": "Vikram Desai", "phone": "9876500444"},
            "note": "Requested site visit for Sunday.",
        },
    )
    assert resp2.status_code == 200
    assert resp2.json()["status"] == "re_engaged"
    assert resp2.json()["re_engaged_count"] == 1

    # Dashboard API returns full lead + both notes
    list_res = await client.get("/api/v1/leads?search=Vikram")
    assert list_res.status_code == 200
    items = list_res.json()["items"]
    assert len(items) == 1
    lead_item = items[0]
    assert lead_item["company"] == "Acme Corp"
    assert lead_item["assigned_to"] == "agent_rohit"
    assert len(lead_item["notes"]) == 2

    # Verify api_key is redacted in webhook logs
    logs_res = await client.get("/api/v1/webhook-logs?limit=5")
    assert logs_res.status_code == 200
    assert any(
        log["raw_payload"].get("api_key") == "[REDACTED]"
        for log in logs_res.json()
    )


@pytest.mark.asyncio
async def test_lead_create_api_invalid_body_api_key_returns_401(client):
    """Invalid `api_key` in POST JSON body returns 401 Unauthorized."""
    resp = await client.post(
        "/api/v1/leads/create",
        json={
            "api_key": "invalid_body_key",
            "lead": {"name": "Bad Key", "phone": "9876500555"},
        },
    )
    assert resp.status_code == 401
