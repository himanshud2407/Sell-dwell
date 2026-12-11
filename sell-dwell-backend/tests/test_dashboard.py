"""Tests for the dummy Lead Management Dashboard API and HTML UI."""

import pytest


@pytest.mark.asyncio
async def test_dashboard_html_and_read_endpoints(client, api_client_factory):
    """Dashboard HTML, leads list, status update, webhook logs, and api-clients work end-to-end."""
    create_client, track_phone = api_client_factory
    _, token = await create_client(source_type="magicbricks")
    track_phone("+919876500444")

    # Push a lead via webhook
    hook_resp = await client.post(
        f"/api/v1/webhooks/leads/magicbricks?token={token}",
        json={"buyer_name": "Dashboard Lead", "mobile": "9876500444", "project": "Horizon"},
    )
    assert hook_resp.status_code == 200
    lead_id = hook_resp.json()["lead_id"]

    # Serve dashboard HTML
    ui_resp = await client.get("/dashboard")
    assert ui_resp.status_code == 200
    assert "Sell.dwell Lead Management Dashboard" in ui_resp.text

    # List leads with search filter
    leads_resp = await client.get("/api/v1/leads", params={"search": "9876500444"})
    assert leads_resp.status_code == 200
    leads_data = leads_resp.json()
    assert leads_data["total"] == 1
    assert leads_data["items"][0]["id"] == lead_id

    # Update lead status
    patch_resp = await client.patch(
        f"/api/v1/leads/{lead_id}/status",
        json={"status": "qualified"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["status"] == "qualified"

    # List webhook logs and api clients (hash must never be exposed)
    logs_resp = await client.get("/api/v1/webhook-logs", params={"limit": 5})
    assert logs_resp.status_code == 200
    assert len(logs_resp.json()) >= 1

    clients_resp = await client.get("/api/v1/api-clients")
    assert clients_resp.status_code == 200
    assert all("api_key_hash" not in c for c in clients_resp.json())


@pytest.mark.asyncio
async def test_create_toggle_and_delete_api_client(client, api_client_factory):
    """POST /api/v1/api-clients generates a working webhook API key, and PATCH/DELETE manage it."""
    _, track_phone = api_client_factory
    track_phone("+919876500555")

    create_resp = await client.post(
        "/api/v1/api-clients",
        json={"name": "99acres Prod", "source_type": "99acres", "allow_re_engage": True},
    )
    assert create_resp.status_code == 201
    created = create_resp.json()
    client_id = created["id"]
    api_key = created["api_key"]
    assert api_key.startswith("sdw_")
    assert created["source_type"] == "99acres"

    # Use generated key to push a lead via webhook
    hook_resp = await client.post(
        "/api/v1/webhooks/leads/99acres",
        headers={"X-API-Key": api_key},
        json={"lead_name": "Portal Key Lead", "contact_no": "9876500555"},
    )
    assert hook_resp.status_code == 200
    assert hook_resp.json()["status"] == "success"

    # Deactivate client -> webhook should return 401
    patch_resp = await client.patch(
        f"/api/v1/api-clients/{client_id}",
        json={"is_active": False},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["is_active"] is False

    denied_resp = await client.post(
        "/api/v1/webhooks/leads/99acres",
        headers={"X-API-Key": api_key},
        json={"lead_name": "Denied Lead", "contact_no": "9876500555"},
    )
    assert denied_resp.status_code == 401

    # Delete client
    del_resp = await client.delete(f"/api/v1/api-clients/{client_id}")
    assert del_resp.status_code == 204
