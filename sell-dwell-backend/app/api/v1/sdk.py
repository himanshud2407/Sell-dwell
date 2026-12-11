"""Public Website JS SDK WebForm & Auto-Capture endpoints plus Admin CRUD routes."""

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import sanitize_headers, verify_admin_auth
from app.models import WebForm, WebhookLog
from app.models.sdk import DEFAULT_WEBFORM_FIELDS
from app.schemas import (
    AutoCaptureSubmitRequest,
    PublicWebFormOut,
    WebFormCreate,
    WebFormOut,
    WebFormSubmitRequest,
    WebFormSubmitResponse,
    WebFormUpdate,
)
from app.services import (
    PayloadNormalizationError,
    normalize_lead_payload,
    upsert_lead,
)
from app.workers import enqueue_lead_job

router = APIRouter(prefix="/sdk", tags=["Sell.dwell Lead Capture — Website SDK & WebForms"])


async def _ingest_website_lead(
    raw_payload: dict[str, Any],
    norm_input: dict[str, Any],
    request: Request,
    db: AsyncSession,
    allow_re_engage: bool,
    thank_you_message: str,
    redirect_url: str | None = None,
) -> WebFormSubmitResponse:
    """Normalize, deduplicate, audit-log, and enqueue a website lead."""
    settings = get_settings()
    headers = sanitize_headers(request.headers)

    try:
        canonical = normalize_lead_payload(
            raw_payload=norm_input,
            source_type="website",
            default_region=settings.default_phone_region,
        )
    except PayloadNormalizationError as exc:
        db.add(
            WebhookLog(
                source_type="website",
                headers=headers,
                raw_payload=raw_payload,
                http_status=status.HTTP_400_BAD_REQUEST,
                error_message=str(exc),
            )
        )
        await db.commit()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    result = await upsert_lead(
        db=db,
        canonical=canonical,
        allow_re_engage=allow_re_engage,
    )

    db.add(
        WebhookLog(
            source_type="website",
            headers=headers,
            raw_payload=raw_payload,
            http_status=status.HTTP_200_OK,
            lead_id=result.lead.id,
        )
    )
    await db.commit()

    job_id: str | None = None
    if result.status in ("success", "re_engaged"):
        event_type = "new_lead" if result.is_new else "re_engaged"
        job_id = await enqueue_lead_job(
            arq_pool=getattr(request.app.state, "arq_pool", None),
            lead_id=str(result.lead.id),
            event_type=event_type,
            source_type="website",
        )

    return WebFormSubmitResponse(
        status=result.status,
        lead_id=str(result.lead.id),
        job_id=job_id,
        thank_you_message=thank_you_message,
        redirect_url=redirect_url,
    )


# ---------------------------------------------------------------------------
# Public WebForm & Auto-Capture Endpoints (used by `sell_dwell_sdk.js`)
# ---------------------------------------------------------------------------


@router.get(
    "/forms/{form_key}",
    response_model=PublicWebFormOut,
    summary="Fetch public WebForm schema by form_key (data-form-id)",
)
async def get_public_webform(
    form_key: str,
    db: AsyncSession = Depends(get_db),
) -> WebForm:
    """Return active embeddable form configuration for the JS SDK."""
    form = await db.scalar(
        select(WebForm).where(WebForm.form_key == form_key, WebForm.is_active.is_(True))
    )
    if form is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="WebForm not found or inactive",
        )
    return form


@router.post(
    "/forms/{form_key}/submit",
    response_model=WebFormSubmitResponse,
    status_code=status.HTTP_200_OK,
    summary="Submit a lead from an embeddable website form",
)
async def submit_public_webform(
    form_key: str,
    body: WebFormSubmitRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> WebFormSubmitResponse:
    """Validate, normalize, deduplicate, and store a website form submission."""
    headers = sanitize_headers(request.headers)
    raw_payload: dict[str, Any] = body.model_dump(exclude_none=True)

    form = await db.scalar(
        select(WebForm).where(WebForm.form_key == form_key, WebForm.is_active.is_(True))
    )
    if form is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="WebForm not found or inactive",
        )

    for field_cfg in form.fields or []:
        if field_cfg.get("required"):
            fname = field_cfg.get("name")
            if fname and not str(raw_payload.get(fname) or "").strip():
                err_msg = f"Field '{fname}' is required"
                db.add(
                    WebhookLog(
                        source_type="website",
                        headers=headers,
                        raw_payload={**raw_payload, "form_key": form_key},
                        http_status=status.HTTP_400_BAD_REQUEST,
                        error_message=err_msg,
                    )
                )
                await db.commit()
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err_msg)

    norm_input = dict(raw_payload)
    if not norm_input.get("project_name") and form.project_name:
        norm_input["project_name"] = form.project_name
    if not norm_input.get("campaign_id"):
        norm_input["campaign_id"] = form.campaign_id or form.srd

    return await _ingest_website_lead(
        raw_payload={**raw_payload, "form_key": form_key},
        norm_input=norm_input,
        request=request,
        db=db,
        allow_re_engage=form.allow_re_engage,
        thank_you_message=form.thank_you_message,
        redirect_url=form.redirect_url,
    )


@router.post(
    "/capture",
    response_model=WebFormSubmitResponse,
    status_code=status.HTTP_200_OK,
    summary="Auto-capture a lead from any existing website form via sell-dwell.js",
)
async def auto_capture_website_lead(
    body: AutoCaptureSubmitRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> WebFormSubmitResponse:
    """Capture a lead submitted on an external website form without prior WebForm setup."""
    raw_payload: dict[str, Any] = body.model_dump(exclude_none=True)
    return await _ingest_website_lead(
        raw_payload={**raw_payload, "capture_mode": "auto"},
        norm_input=raw_payload,
        request=request,
        db=db,
        allow_re_engage=True,
        thank_you_message="Thank you! Our team will contact you shortly.",
        redirect_url=None,
    )


# ---------------------------------------------------------------------------
# Admin WebForm CRUD Endpoints
# ---------------------------------------------------------------------------


@router.get(
    "/admin/forms",
    response_model=list[WebFormOut],
    summary="List all WebForms",
    dependencies=[Depends(verify_admin_auth)],
)
async def list_webforms(db: AsyncSession = Depends(get_db)) -> list[WebForm]:
    return list(await db.scalars(select(WebForm).order_by(WebForm.created_at.desc())))


@router.post(
    "/admin/forms",
    response_model=WebFormOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create an embeddable WebForm",
    dependencies=[Depends(verify_admin_auth)],
)
async def create_webform(
    body: WebFormCreate,
    db: AsyncSession = Depends(get_db),
) -> WebForm:
    fields_payload = (
        [f.model_dump() for f in body.fields]
        if body.fields is not None
        else list(DEFAULT_WEBFORM_FIELDS)
    )
    form = WebForm(
        form_key=body.form_key,
        name=body.name.strip(),
        project_name=body.project_name,
        campaign_id=body.campaign_id,
        srd=body.srd,
        fields=fields_payload,
        allow_re_engage=body.allow_re_engage,
        is_active=body.is_active,
        thank_you_message=body.thank_you_message,
        redirect_url=body.redirect_url,
    )
    db.add(form)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"WebForm with form_key '{body.form_key}' already exists",
        ) from exc
    await db.refresh(form)
    return form


@router.patch(
    "/admin/forms/{form_id}",
    response_model=WebFormOut,
    summary="Update a WebForm",
    dependencies=[Depends(verify_admin_auth)],
)
async def update_webform(
    form_id: uuid.UUID,
    body: WebFormUpdate,
    db: AsyncSession = Depends(get_db),
) -> WebForm:
    form = await db.get(WebForm, form_id)
    if form is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="WebForm not found")
    updates = body.model_dump(exclude_unset=True)
    if "fields" in updates and body.fields is not None:
        updates["fields"] = [f.model_dump() for f in body.fields]
    for field, value in updates.items():
        setattr(form, field, value)
    await db.commit()
    await db.refresh(form)
    return form


@router.delete(
    "/admin/forms/{form_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a WebForm",
    dependencies=[Depends(verify_admin_auth)],
)
async def delete_webform(form_id: uuid.UUID, db: AsyncSession = Depends(get_db)) -> None:
    form = await db.get(WebForm, form_id)
    if form is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="WebForm not found")
    await db.delete(form)
    await db.commit()
