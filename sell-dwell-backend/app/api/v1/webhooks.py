"""Webhook ingestion routes for receiving leads from portals and websites."""

import hashlib
import hmac
import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import (
    parse_raw_payload,
    sanitize_headers,
    sanitize_payload,
    verify_api_key,
)
from app.models import ApiClient, LeadSyncSource, WebhookLog
from app.schemas import WebhookAckResponse
from app.services import (
    FacebookSyncRunner,
    PayloadNormalizationError,
    normalize_lead_payload,
    upsert_lead,
)
from app.workers import enqueue_lead_job, enqueue_meta_leadgen_job

router = APIRouter(prefix="/webhooks", tags=["Sell.dwell Lead Capture — Webhooks"])
leads_router = APIRouter(tags=["Sell.dwell Lead Capture — Lead Create API"])


async def _log_and_raise_bad_request(
    db: AsyncSession,
    source_type: str,
    headers: dict[str, str],
    raw_payload: dict,
    error_message: str,
) -> None:
    """Persist a 400 audit log entry and raise HTTP 400."""
    error_log = WebhookLog(
        source_type=source_type,
        headers=headers,
        raw_payload=sanitize_payload(raw_payload),
        http_status=status.HTTP_400_BAD_REQUEST,
        error_message=error_message,
    )
    db.add(error_log)
    await db.commit()
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=error_message,
    )


async def _ingest_webhook(
    request: Request,
    source_type: str,
    client: ApiClient,
    db: AsyncSession,
) -> WebhookAckResponse:
    """Parse raw payload, normalize to CanonicalLead, log outcome, and respond."""
    settings = get_settings()
    raw_payload, parse_error = await parse_raw_payload(request)
    headers = sanitize_headers(request.headers)

    if parse_error is not None:
        await _log_and_raise_bad_request(db, source_type, headers, raw_payload, parse_error)

    try:
        canonical_lead = normalize_lead_payload(
            raw_payload=raw_payload,
            source_type=source_type,
            default_region=settings.default_phone_region,
        )
    except PayloadNormalizationError as exc:
        await _log_and_raise_bad_request(db, source_type, headers, raw_payload, str(exc))

    result = await upsert_lead(
        db=db,
        canonical=canonical_lead,
        allow_re_engage=client.allow_re_engage,
    )

    webhook_log = WebhookLog(
        source_type=source_type,
        headers=headers,
        raw_payload=sanitize_payload(raw_payload),
        http_status=status.HTTP_200_OK,
        lead_id=result.lead.id,
    )
    db.add(webhook_log)
    await db.commit()
    await db.refresh(webhook_log)

    job_id: str | None = None
    if result.status in ("success", "re_engaged"):
        event_type = "new_lead" if result.is_new else "re_engaged"
        job_id = await enqueue_lead_job(
            arq_pool=getattr(request.app.state, "arq_pool", None),
            lead_id=str(result.lead.id),
            event_type=event_type,
            source_type=source_type,
        )

    return WebhookAckResponse(
        status=result.status,
        log_id=str(webhook_log.id),
        lead_id=str(result.lead.id),
        job_id=job_id,
        source_type=source_type,
        re_engaged_count=result.lead.re_engaged_count,
        lead=canonical_lead,
    )


@router.post(
    "/leads",
    response_model=WebhookAckResponse,
    status_code=status.HTTP_200_OK,
    summary="Ingest lead webhook using the client's default source_type",
)
async def receive_lead_webhook(
    request: Request,
    client: ApiClient = Depends(verify_api_key),
    db: AsyncSession = Depends(get_db),
) -> WebhookAckResponse:
    """Receive a lead webhook payload (JSON or form-urlencoded)."""
    return await _ingest_webhook(
        request=request,
        source_type=client.source_type,
        client=client,
        db=db,
    )


@router.post(
    "/leads/{source_type}",
    response_model=WebhookAckResponse,
    status_code=status.HTTP_200_OK,
    summary="Ingest lead webhook for an explicit source_type",
)
async def receive_lead_webhook_by_source(
    source_type: str,
    request: Request,
    client: ApiClient = Depends(verify_api_key),
    db: AsyncSession = Depends(get_db),
) -> WebhookAckResponse:
    """Receive a lead webhook payload tagged with a specific portal source_type."""
    return await _ingest_webhook(
        request=request,
        source_type=source_type.lower().strip(),
        client=client,
        db=db,
    )


@leads_router.post(
    "/leads/create",
    response_model=WebhookAckResponse,
    status_code=status.HTTP_200_OK,
    summary="Sell.do-compatible Lead Create API endpoint",
)
async def create_lead_unified(
    request: Request,
    client: ApiClient = Depends(verify_api_key),
    db: AsyncSession = Depends(get_db),
) -> WebhookAckResponse:
    """Unified Lead Create endpoint supporting Sell.do JSON payloads and body `api_key`."""
    return await _ingest_webhook(
        request=request,
        source_type=client.source_type,
        client=client,
        db=db,
    )


@router.get(
    "/meta",
    response_class=PlainTextResponse,
    summary="Meta / Facebook Leadgen webhook verification challenge",
)
async def verify_meta_webhook(
    hub_mode: str | None = Query(default=None, alias="hub.mode"),
    hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
) -> PlainTextResponse:
    """Respond to Meta's webhook subscription verification challenge."""
    settings = get_settings()
    if (
        hub_mode == "subscribe"
        and settings.meta_webhook_verify_token
        and hub_verify_token == settings.meta_webhook_verify_token
        and hub_challenge is not None
    ):
        return PlainTextResponse(content=hub_challenge, status_code=status.HTTP_200_OK)

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Meta webhook verification failed",
    )


def _verify_meta_signature(raw_body: bytes, signature_header: str | None, app_secret: str) -> bool:
    """Validate Meta `X-Hub-Signature-256` HMAC-SHA256 header."""
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(
        app_secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature_header)


@router.post(
    "/meta",
    status_code=status.HTTP_200_OK,
    summary="Receive Meta / Facebook Leadgen webhook events",
)
async def receive_meta_leadgen_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """Verify Meta webhook signature (when configured) and process leadgen events."""
    settings = get_settings()
    raw_bytes = await request.body()
    headers = sanitize_headers(request.headers)

    if settings.meta_app_secret:
        sig = request.headers.get("x-hub-signature-256")
        if not _verify_meta_signature(raw_bytes, sig, settings.meta_app_secret):
            db.add(
                WebhookLog(
                    source_type="facebook_webhook",
                    headers=headers,
                    raw_payload={"_raw": raw_bytes.decode("utf-8", errors="replace")},
                    http_status=status.HTTP_401_UNAUTHORIZED,
                    error_message="Invalid X-Hub-Signature-256",
                )
            )
            await db.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid Meta webhook signature",
            )
    elif settings.is_production:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="META_APP_SECRET must be configured in production",
        )

    try:
        payload = json.loads(raw_bytes.decode("utf-8")) if raw_bytes else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        await _log_and_raise_bad_request(
            db,
            "facebook_webhook",
            headers,
            {"_raw": raw_bytes.decode("utf-8", errors="replace")},
            f"Invalid JSON payload: {exc}",
        )

    if not isinstance(payload, dict):
        await _log_and_raise_bad_request(
            db, "facebook_webhook", headers, {"_raw": payload}, "JSON payload must be an object"
        )

    db.add(
        WebhookLog(
            source_type="facebook_webhook",
            headers=headers,
            raw_payload=payload,
            http_status=status.HTTP_200_OK,
        )
    )
    await db.commit()

    arq_pool = getattr(request.app.state, "arq_pool", None)
    queued = 0
    processed = 0

    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes") or []:
            if not isinstance(change, dict) or change.get("field") != "leadgen":
                continue
            value = change.get("value") or {}
            leadgen_id = str(value.get("leadgen_id") or "")
            form_id = str(value.get("form_id") or "")
            page_id = str(value.get("page_id") or "")
            if not leadgen_id:
                continue

            job_id = await enqueue_meta_leadgen_job(arq_pool, page_id, form_id, leadgen_id)
            if job_id is not None:
                queued += 1
                continue

            # Inline fallback when ARQ/Redis is unavailable
            source = await db.scalar(
                select(LeadSyncSource).where(
                    LeadSyncSource.enabled.is_(True),
                    LeadSyncSource.facebook_lead_form_id == form_id,
                )
            )
            if source is None and page_id:
                source = await db.scalar(
                    select(LeadSyncSource).where(
                        LeadSyncSource.enabled.is_(True),
                        LeadSyncSource.facebook_page_id == page_id,
                    )
                )
            if source is not None:
                runner = FacebookSyncRunner(source)
                lead_payload = await runner.fetch_single_lead(leadgen_id)
                await runner.sync_single_lead(db=db, lead_payload=lead_payload)
                processed += 1

    return {"status": "accepted", "queued_events": queued, "processed_events": processed}
