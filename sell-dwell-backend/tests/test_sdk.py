"""Integration tests for Default Integration (Website JS SDK & WebForms)."""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import delete

from app.core.database import AsyncSessionLocal
from app.models import Lead, WebForm


@pytest.mark.asyncio
async def test_sdk_script_and_cors_headers(client: AsyncClient) -> None:
    """`GET /sdk/sell-dwell.js` serves JS, `/default-integration` serves UI, and CORS allows origins."""
    ui_res = await client.get("/default-integration")
    assert ui_res.status_code == 200
    assert "Sell.dwell Lead Capture — Web Forms" in ui_res.text

    res = await client.get(
        "/sdk/sell-dwell.js",
        headers={"Origin": "https://example-builder.com"},
    )
    assert res.status_code == 200
    assert "javascript" in res.headers["content-type"]
    assert "data-form-id" in res.text
    assert "/api/v1/sdk/capture" in res.text
    assert res.headers.get("access-control-allow-origin") == "*"


@pytest.mark.asyncio
async def test_webform_admin_and_public_submit_lifecycle(client: AsyncClient) -> None:
    """Creating a WebForm and submitting via public SDK stores a `website` lead."""
    form_key = f"hero_form_{uuid.uuid4().hex[:8]}"
    test_phone = "9876501234"
    e164_phone = "+919876501234"
    created_form_id: uuid.UUID | None = None

    try:
        create_res = await client.post(
            "/api/v1/sdk/admin/forms",
            json={
                "form_key": form_key,
                "name": "Hero Enquiry",
                "project_name": "Skyline Heights",
                "campaign_id": "camp_web_01",
                "allow_re_engage": True,
                "thank_you_message": "Thanks for enquiring!",
            },
        )
        assert create_res.status_code == 201
        created_form_id = uuid.UUID(create_res.json()["id"])

        pub_res = await client.get(f"/api/v1/sdk/forms/{form_key}")
        assert pub_res.status_code == 200
        assert pub_res.json()["form_key"] == form_key
        assert len(pub_res.json()["fields"]) == 3

        # Missing required `name` field -> 400
        bad_res = await client.post(
            f"/api/v1/sdk/forms/{form_key}/submit",
            json={"phone": test_phone},
        )
        assert bad_res.status_code == 400

        # Valid submission -> creates lead
        submit_res = await client.post(
            f"/api/v1/sdk/forms/{form_key}/submit",
            json={
                "name": "Aarav Mehta",
                "phone": test_phone,
                "email": "aarav@example.com",
            },
        )
        assert submit_res.status_code == 200
        body = submit_res.json()
        assert body["status"] == "success"
        assert body["thank_you_message"] == "Thanks for enquiring!"

        # Repeat submission -> re-engaged
        re_res = await client.post(
            f"/api/v1/sdk/forms/{form_key}/submit",
            json={"name": "Aarav Mehta", "phone": test_phone},
        )
        assert re_res.status_code == 200
        assert re_res.json()["status"] == "re_engaged"
        assert re_res.json()["lead_id"] == body["lead_id"]
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(Lead).where(Lead.phone == e164_phone))
            if created_form_id is not None:
                await db.execute(delete(WebForm).where(WebForm.id == created_form_id))
            await db.commit()


@pytest.mark.asyncio
async def test_auto_capture_endpoint_creates_and_re_engages_lead(client: AsyncClient) -> None:
    """`POST /api/v1/sdk/capture` captures leads from existing forms without WebForm setup."""
    test_phone = "9822233445"
    e164_phone = "+919822233445"

    try:
        bad_res = await client.post("/api/v1/sdk/capture", json={"name": "No Contact"})
        assert bad_res.status_code == 400

        res = await client.post(
            "/api/v1/sdk/capture",
            json={
                "name": "Priya Nair",
                "mobile": test_phone,
                "email": "priya@example.com",
                "project_name": "New ERA House",
                "srd": "auto_srd_1",
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "success"

        re_res = await client.post(
            "/api/v1/sdk/capture",
            json={"name": "Priya Nair", "phone": test_phone},
        )
        assert re_res.status_code == 200
        assert re_res.json()["status"] == "re_engaged"
        assert re_res.json()["lead_id"] == body["lead_id"]
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(Lead).where(Lead.phone == e164_phone))
            await db.commit()
