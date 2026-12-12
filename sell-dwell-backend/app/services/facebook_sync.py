"""Meta / Facebook Lead Ads Graph API v23.0 integration service."""

import json
import logging
import traceback
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import httpx
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import (
    FacebookLeadForm,
    FacebookLeadFormQuestion,
    FacebookPage,
    FailedLeadSyncLog,
    Lead,
    LeadSyncSource,
)
from app.schemas.lead_webhook import CanonicalLead
from app.services.lead_service import upsert_lead
from app.services.normalizer import (
    PayloadNormalizationError,
    normalize_lead_payload,
    normalize_phone,
)

logger = logging.getLogger("sell_dwell.lead_capture.facebook_sync")

# Meta compares whole seconds and its clock is not ours, so each run re-reads a few
# minutes before the last one. Leads already imported are skipped, so this is safe.
SYNC_OVERLAP_SECONDS = 5 * 60

AUTO_QUESTION_FIELD_MAP: dict[str, str] = {
    "full_name": "name",
    "first_name": "name",
    "name": "name",
    "email": "email",
    "phone_number": "phone",
    "phone": "phone",
    "mobile": "phone",
}

EnqueueLeadFn = Callable[[str, str, str], Awaitable[str | None]]


class FacebookGraphAPIError(RuntimeError):
    """Raised when a Meta Graph API request returns an error response."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class DuplicateLeadError(ValueError):
    """Raised when a synced Facebook lead matches an existing lead."""


class SyncConfigurationError(ValueError):
    """Raised when a LeadSyncSource is missing required configuration."""


def get_fb_graph_api_url(endpoint: str) -> str:
    """Build a versioned Meta Graph API URL (v23.0 by default)."""
    settings = get_settings()
    clean_endpoint = endpoint.lstrip("/")
    base = settings.meta_graph_api_base.rstrip("/")
    return f"{base}/{settings.meta_graph_api_version}/{clean_endpoint}"


@asynccontextmanager
async def _managed_http_client(http_client: httpx.AsyncClient | None):
    """Yield the caller's httpx.AsyncClient or manage a short-lived one."""
    if http_client is not None:
        yield http_client
        return
    async with httpx.AsyncClient(timeout=30.0) as client:
        yield client


async def forward_lead_to_chatbotx(lead: Lead) -> None:
    """Forward a newly saved Facebook lead to the ChatbotX inbound webhook."""
    webhook_url = (get_settings().chatbotx_webhook_url or "").strip()
    if not webhook_url:
        logger.warning("CHATBOTX_WEBHOOK_URL is not set; skipping ChatbotX sync")
        return

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if lead.facebook_lead_id:
        headers["Idempotency-Key"] = str(lead.facebook_lead_id)

    payload: dict[str, Any] = {
        "lead_id": lead.facebook_lead_id,
        "full_name": lead.name,
        "email": lead.email,
        "phone": lead.phone,
    }
    if lead.custom_fields:
        payload["custom_fields"] = lead.custom_fields

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(webhook_url, json=payload, headers=headers)

        if not response.is_success:
            logger.error(
                "ChatbotX webhook failed: status=%s body=%s",
                response.status_code,
                response.text,
            )
    except Exception as exc:
        # Log without breaking or rolling back the LMS lead save
        logger.exception(
            "Error forwarding lead to ChatbotX: lead_id=%s error=%s",
            lead.facebook_lead_id,
            exc,
        )


async def _graph_get(
    client: httpx.AsyncClient,
    url: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Perform a GET request against Meta Graph API and raise on error."""
    response = await client.get(url, params=params)
    try:
        payload = response.json()
    except ValueError as exc:
        raise FacebookGraphAPIError(
            f"Invalid JSON from Meta Graph API (HTTP {response.status_code})",
            status_code=response.status_code,
        ) from exc

    if response.status_code >= 400 or "error" in payload:
        err = payload.get("error") if isinstance(payload, dict) else None
        msg = (
            err.get("message")
            if isinstance(err, dict) and err.get("message")
            else f"Meta Graph API error (HTTP {response.status_code})"
        )
        raise FacebookGraphAPIError(msg, status_code=response.status_code)

    if not isinstance(payload, dict):
        raise FacebookGraphAPIError("Unexpected non-object response from Meta Graph API")

    return payload


async def _graph_get_paginated(
    client: httpx.AsyncClient,
    url: str,
    params: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Fetch all pages of a Graph API list endpoint following `paging.next`."""
    results: list[dict[str, Any]] = []
    next_url: str | None = url
    next_params: dict[str, Any] | None = params

    while next_url:
        payload = await _graph_get(client, next_url, params=next_params)
        data = payload.get("data", [])
        if isinstance(data, list):
            results.extend(data)
        paging = payload.get("paging")
        next_url = paging.get("next") if isinstance(paging, dict) else None
        # `paging.next` already contains query parameters
        next_params = None

    return results


async def get_fb_account_details(
    client: httpx.AsyncClient,
    access_token: str,
) -> dict[str, Any]:
    """Validate an access token by fetching `/me` from Meta Graph API."""
    url = get_fb_graph_api_url("me")
    return await _graph_get(client, url, params={"access_token": access_token})


async def fetch_and_store_leadgen_forms_from_facebook(
    db: AsyncSession,
    page_id: str,
    page_access_token: str,
    http_client: httpx.AsyncClient | None = None,
) -> list[dict[str, Any]]:
    """Fetch leadgen forms for a Facebook Page and persist new forms/questions."""
    url = get_fb_graph_api_url(f"/{page_id}/leadgen_forms")
    params = {
        "access_token": page_access_token,
        "fields": "id,name,questions",
        "limit": 15000,
    }

    async with _managed_http_client(http_client) as client:
        forms = await _graph_get_paginated(client, url, params=params)

    for form in forms:
        form_id = str(form["id"])
        existing_form = await db.get(FacebookLeadForm, form_id)
        if existing_form is None:
            form_doc = FacebookLeadForm(
                id=form_id,
                page_id=page_id,
                form_name=form.get("name") or form_id,
            )
            db.add(form_doc)
            existing_keys: set[str] = set()
        else:
            if form.get("name"):
                existing_form.form_name = form["name"]
            existing_keys = set(
                await db.scalars(
                    select(FacebookLeadFormQuestion.key).where(
                        FacebookLeadFormQuestion.form_id == form_id
                    )
                )
            )

        for q in form.get("questions") or []:
            key = q.get("key")
            if not key or key in existing_keys:
                continue
            existing_keys.add(key)
            question_doc = FacebookLeadFormQuestion(
                form_id=form_id,
                meta_question_id=str(q["id"]) if q.get("id") else None,
                label=q.get("label"),
                key=key,
                type=q.get("type"),
                mapped_to_sell_dwell_field=AUTO_QUESTION_FIELD_MAP.get(key.lower()),
            )
            db.add(question_doc)

    await db.commit()
    return forms


async def subscribe_page_to_leadgen_webhook(
    page_id: str,
    page_access_token: str,
    http_client: httpx.AsyncClient | None = None,
) -> bool:
    """Subscribe a Facebook Page to `leadgen` webhook events."""
    if not page_access_token:
        return False
    url = get_fb_graph_api_url(f"/{page_id}/subscribed_apps")
    try:
        async with _managed_http_client(http_client) as client:
            response = await client.post(
                url,
                params={
                    "access_token": page_access_token,
                    "subscribed_fields": "leadgen",
                },
            )
        payload = response.json() if response.content else {}
    except Exception as exc:
        logger.warning("webhook_subscribe_failed page_id=%s error=%s", page_id, exc)
        return False

    if response.status_code >= 400 or (isinstance(payload, dict) and "error" in payload):
        logger.warning(
            "webhook_subscribe_rejected page_id=%s status=%s payload=%s",
            page_id,
            response.status_code,
            payload,
        )
        return False

    return bool(isinstance(payload, dict) and payload.get("success", True))


async def fetch_and_store_pages_from_facebook(
    db: AsyncSession,
    access_token: str,
    http_client: httpx.AsyncClient | None = None,
    connection_id: uuid.UUID | None = None,
    subscribe_webhooks: bool = False,
) -> list[dict[str, Any]]:
    """Validate token, fetch `/me/accounts`, store Pages and their Lead Forms."""
    if not access_token:
        raise SyncConfigurationError("Access token is required")

    async with _managed_http_client(http_client) as client:
        account_details = await get_fb_account_details(client, access_token)
        if not account_details.get("id"):
            raise FacebookGraphAPIError("Invalid access token provided for Facebook.")

        url = get_fb_graph_api_url("/me/accounts")
        pages = await _graph_get_paginated(
            client, url, params={"access_token": access_token}
        )

        for page in pages:
            page_id = str(page["id"])
            page_token = page.get("access_token") or access_token
            subscribed = False
            if subscribe_webhooks and page.get("access_token"):
                subscribed = await subscribe_page_to_leadgen_webhook(
                    page_id=page_id,
                    page_access_token=page["access_token"],
                    http_client=client,
                )

            existing_page = await db.get(FacebookPage, page_id)
            if existing_page is None:
                db.add(
                    FacebookPage(
                        id=page_id,
                        page_name=page.get("name") or page_id,
                        category=page.get("category"),
                        access_token=page.get("access_token"),
                        account_id=str(account_details["id"]),
                        connection_id=connection_id,
                        webhook_subscribed=subscribed,
                    )
                )
            else:
                existing_page.page_name = page.get("name") or existing_page.page_name
                existing_page.category = page.get("category") or existing_page.category
                if page.get("access_token"):
                    existing_page.access_token = page["access_token"]
                existing_page.account_id = str(account_details["id"])
                if connection_id is not None:
                    existing_page.connection_id = connection_id
                if subscribed:
                    existing_page.webhook_subscribed = True

            await db.commit()

            forms = await fetch_and_store_leadgen_forms_from_facebook(
                db=db,
                page_id=page_id,
                page_access_token=page_token,
                http_client=client,
            )
            page["forms"] = forms

    return pages


class FacebookSyncRunner:
    """Fetches and imports Meta Lead Ads into the Sell.dwell `leads` table."""

    def __init__(self, source: LeadSyncSource) -> None:
        self.source = source
        self.source_id = source.id
        self.source_type = source.type
        self.access_token = source.access_token
        self.form_id = source.facebook_lead_form_id
        self.last_synced_at = source.last_synced_at
        self._question_map: dict[str, str] | None = None
        self._default_project_name: str | None = None
        self._default_project_loaded: bool = False

    async def get_default_project_name(self, db: AsyncSession) -> str | None:
        """Return the synced Facebook Lead Form name as a fallback project_name."""
        if self._default_project_loaded:
            return self._default_project_name

        self._default_project_loaded = True
        if not self.form_id:
            return None

        form = await db.get(FacebookLeadForm, self.form_id)
        if form is not None and form.form_name:
            self._default_project_name = form.form_name
        return self._default_project_name

    async def get_form_questions_mapping(self, db: AsyncSession) -> dict[str, str]:
        """Return `{meta_question_key: sell_dwell_field_name}` for the source's form."""
        if self._question_map is not None:
            return self._question_map

        if not self.form_id:
            self._question_map = {}
            return self._question_map

        rows = await db.scalars(
            select(FacebookLeadFormQuestion).where(
                FacebookLeadFormQuestion.form_id == self.form_id,
                FacebookLeadFormQuestion.mapped_to_sell_dwell_field.is_not(None),
            )
        )
        self._question_map = {
            q.key: q.mapped_to_sell_dwell_field
            for q in rows
            if q.mapped_to_sell_dwell_field
        }
        return self._question_map

    async def fetch_leads(
        self,
        http_client: httpx.AsyncClient | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch leads from Meta Graph API `/{form_id}/leads` with overlap filtering."""
        if not self.form_id:
            raise SyncConfigurationError("Please select a lead gen form before syncing!")

        url = get_fb_graph_api_url(f"/{self.form_id}/leads")
        params: dict[str, Any] = {
            "access_token": self.access_token,
            "fields": "id,created_time,field_data",
            "limit": 100,
        }

        if self.last_synced_at is not None:
            synced_dt = self.last_synced_at
            if synced_dt.tzinfo is None:
                synced_dt = synced_dt.replace(tzinfo=timezone.utc)
            timestamp = int(synced_dt.timestamp()) - SYNC_OVERLAP_SECONDS
            params["filtering"] = json.dumps(
                [{"field": "time_created", "operator": "GREATER_THAN", "value": timestamp}]
            )

        async with _managed_http_client(http_client) as client:
            return await _graph_get_paginated(client, url, params=params)

    async def fetch_single_lead(
        self,
        leadgen_id: str,
        http_client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        """Fetch a single lead payload by Meta `leadgen_id` (used for webhooks)."""
        url = get_fb_graph_api_url(f"/{leadgen_id}")
        params = {
            "access_token": self.access_token,
            "fields": "id,created_time,field_data",
        }
        async with _managed_http_client(http_client) as client:
            return await _graph_get(client, url, params=params)

    def _build_canonical_lead(
        self,
        lead_payload: dict[str, Any],
        question_map: dict[str, str],
        default_project_name: str | None = None,
    ) -> CanonicalLead:
        """Transform Meta `field_data` into a validated `CanonicalLead`."""
        settings = get_settings()
        # Meta sends some fields, like inbox_url, without any values
        lead_data: dict[str, Any] = {}
        for item in lead_payload.get("field_data") or []:
            values = item.get("values")
            if not values:
                continue
            lead_data[item["name"]] = (
                values[0]
                if len(values) == 1
                else ", ".join(str(v) for v in values if v is not None)
            )

        if question_map:
            mapped: dict[str, Any] = {}
            custom_fields: dict[str, Any] = {}
            for k, v in lead_data.items():
                target = question_map.get(k)
                if target == "custom_fields" or target is None:
                    custom_fields[k] = v
                else:
                    mapped[target] = v

            if custom_fields:
                mapped["custom_fields"] = custom_fields

            mapped["source_type"] = "facebook"
            if not mapped.get("project_name") and default_project_name:
                mapped["project_name"] = default_project_name
            if not mapped.get("campaign_id") and self.form_id:
                mapped["campaign_id"] = self.form_id
            mapped["phone"] = normalize_phone(
                mapped.get("phone"), default_region=settings.default_phone_region
            )
            try:
                return CanonicalLead(**mapped)
            except ValidationError as exc:
                messages = "; ".join(err["msg"] for err in exc.errors())
                raise PayloadNormalizationError(messages) from exc

        # Fallback when no explicit form question mappings are configured
        if not lead_data.get("project_name") and default_project_name:
            lead_data["project_name"] = default_project_name
        if "campaign_id" not in lead_data and self.form_id:
            lead_data["campaign_id"] = self.form_id
        from app.services.normalizer import DEFAULT_FIELD_MAP

        known_keys = {alias for aliases in DEFAULT_FIELD_MAP.values() for alias in aliases}
        extra_fields = {k: v for k, v in lead_data.items() if k not in known_keys}
        if extra_fields and "custom_fields" not in lead_data:
            lead_data["custom_fields"] = extra_fields
        return normalize_lead_payload(
            raw_payload=lead_data,
            source_type="facebook",
            default_region=settings.default_phone_region,
        )

    async def _record_failure_log(
        self,
        db: AsyncSession,
        log_type: str,
        lead_payload: dict[str, Any],
        tb: str | None = None,
    ) -> FailedLeadSyncLog:
        """Persist a FailedLeadSyncLog row."""
        fb_lead_id = str(lead_payload["id"]) if lead_payload.get("id") else None
        log_entry = FailedLeadSyncLog(
            type=log_type,
            source_id=self.source_id,
            facebook_lead_id=fb_lead_id,
            lead_data=lead_payload,
            traceback=tb,
        )
        db.add(log_entry)
        await db.commit()
        return log_entry

    async def sync_single_lead(
        self,
        db: AsyncSession,
        lead_payload: dict[str, Any],
        raise_exception: bool = False,
        enqueue_fn: EnqueueLeadFn | None = None,
    ) -> str:
        """Import one Meta lead into `leads` and log duplicates or failures.

        Returns one of: ``"created"``, ``"skipped"``, ``"duplicate"``, ``"failed"``.
        """
        fb_lead_id = str(lead_payload["id"])
        existing_by_fb_id = await db.scalar(
            select(Lead.id).where(Lead.facebook_lead_id == fb_lead_id)
        )
        if existing_by_fb_id is not None:
            return "skipped"

        question_map = await self.get_form_questions_mapping(db)
        default_project_name = await self.get_default_project_name(db)

        try:
            canonical = self._build_canonical_lead(
                lead_payload,
                question_map,
                default_project_name=default_project_name,
            )
            result = await upsert_lead(db=db, canonical=canonical, allow_re_engage=False)

            if result.status == "duplicate_ignored":
                await db.rollback()
                await self._record_failure_log(db, "Duplicate", lead_payload)
                if raise_exception:
                    raise DuplicateLeadError(
                        f"Duplicate lead detected for Facebook lead {fb_lead_id}"
                    )
                return "duplicate"

            result.lead.facebook_lead_id = fb_lead_id
            result.lead.facebook_form_id = self.form_id
            await db.commit()

            await forward_lead_to_chatbotx(result.lead)

            if enqueue_fn is not None:
                await enqueue_fn(str(result.lead.id), "new_lead", "facebook")

            return "created"
        except DuplicateLeadError:
            raise
        except Exception:
            await db.rollback()
            await self._record_failure_log(
                db, "Failure", lead_payload, tb=traceback.format_exc()
            )
            if raise_exception:
                raise
            return "failed"

    async def sync(
        self,
        db: AsyncSession,
        http_client: httpx.AsyncClient | None = None,
        enqueue_fn: EnqueueLeadFn | None = None,
    ) -> dict[str, Any]:
        """Run a full incremental sync for this LeadSyncSource."""
        if self.source_type != "Facebook":
            raise SyncConfigurationError(f"Unsupported sync source type: {self.source_type}")
        if not self.form_id:
            raise SyncConfigurationError("Please select a lead gen form before syncing!")

        started_at = datetime.now(timezone.utc)
        leads = await self.fetch_leads(http_client=http_client)

        counts = {"fetched": len(leads), "created": 0, "skipped": 0, "duplicates": 0, "failed": 0}
        for lead_payload in leads:
            outcome = await self.sync_single_lead(
                db=db, lead_payload=lead_payload, enqueue_fn=enqueue_fn
            )
            if outcome == "created":
                counts["created"] += 1
            elif outcome == "skipped":
                counts["skipped"] += 1
            elif outcome == "duplicate":
                counts["duplicates"] += 1
            elif outcome == "failed":
                counts["failed"] += 1

        source_row = await db.get(LeadSyncSource, self.source_id)
        if source_row is not None:
            source_row.last_synced_at = started_at
            await db.commit()
        self.last_synced_at = started_at

        return {**counts, "last_synced_at": started_at}
