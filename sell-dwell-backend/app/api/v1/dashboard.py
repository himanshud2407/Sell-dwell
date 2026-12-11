"""Dashboard read/manage endpoints for leads, webhook logs, and API clients."""

import secrets
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.security import hash_api_key, verify_admin_auth
from app.models import ApiClient, Lead, WebhookLog
from app.schemas import (
    ApiClientCreate,
    ApiClientCreatedOut,
    ApiClientOut,
    ApiClientUpdate,
    DashboardStats,
    LeadOut,
    LeadsListResponse,
    LeadStatusUpdate,
    WebhookLogOut,
)

router = APIRouter(tags=["Sell.dwell Lead Management — Dashboard"], dependencies=[Depends(verify_admin_auth)])


@router.get("/leads", response_model=LeadsListResponse, summary="List captured leads and KPI stats")
async def list_leads(
    source_type: str | None = Query(default=None),
    lead_status: str | None = Query(default=None, alias="status"),
    search: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> LeadsListResponse:
    """Return filtered leads ordered by most recently updated, plus summary KPIs."""
    stmt = select(Lead)
    if source_type:
        stmt = stmt.where(Lead.source_type == source_type.lower().strip())
    if lead_status:
        stmt = stmt.where(Lead.status == lead_status.lower().strip())
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        stmt = stmt.where(
            or_(
                Lead.name.ilike(pattern),
                Lead.phone.ilike(pattern),
                Lead.email.ilike(pattern),
                Lead.project_name.ilike(pattern),
            )
        )

    leads = list(
        await db.scalars(
            stmt.options(selectinload(Lead.notes))
            .order_by(Lead.updated_at.desc())
            .limit(limit)
        )
    )

    total_leads = await db.scalar(select(func.count()).select_from(Lead)) or 0
    new_leads = (
        await db.scalar(select(func.count()).select_from(Lead).where(Lead.status == "new")) or 0
    )
    re_engaged_leads = (
        await db.scalar(
            select(func.count()).select_from(Lead).where(Lead.re_engaged_count > 0)
        )
        or 0
    )
    webhook_success = (
        await db.scalar(
            select(func.count()).select_from(WebhookLog).where(WebhookLog.http_status == 200)
        )
        or 0
    )
    webhook_errors = (
        await db.scalar(
            select(func.count()).select_from(WebhookLog).where(WebhookLog.http_status >= 400)
        )
        or 0
    )

    return LeadsListResponse(
        items=[LeadOut.model_validate(lead) for lead in leads],
        total=len(leads),
        stats=DashboardStats(
            total_leads=total_leads,
            new_leads=new_leads,
            re_engaged_leads=re_engaged_leads,
            webhook_success=webhook_success,
            webhook_errors=webhook_errors,
        ),
    )


@router.patch(
    "/leads/{lead_id}/status",
    response_model=LeadOut,
    summary="Update a lead's pipeline status",
)
async def update_lead_status(
    lead_id: UUID,
    body: LeadStatusUpdate,
    db: AsyncSession = Depends(get_db),
) -> LeadOut:
    """Update a lead's status from the dashboard."""
    lead = await db.scalar(
        select(Lead).where(Lead.id == lead_id).options(selectinload(Lead.notes))
    )
    if lead is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead not found")

    lead.status = body.status
    lead.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(lead)
    return LeadOut.model_validate(lead)


@router.get("/webhook-logs", response_model=list[WebhookLogOut], summary="List recent webhook logs")
async def list_webhook_logs(
    http_status: int | None = Query(default=None),
    limit: int = Query(default=30, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> list[WebhookLogOut]:
    """Return recent webhook audit logs ordered newest first."""
    stmt = select(WebhookLog)
    if http_status is not None:
        stmt = stmt.where(WebhookLog.http_status == http_status)
    logs = list(await db.scalars(stmt.order_by(WebhookLog.created_at.desc()).limit(limit)))
    return [WebhookLogOut.model_validate(log) for log in logs]


@router.get("/api-clients", response_model=list[ApiClientOut], summary="List configured API clients")
async def list_api_clients(
    integration_type: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> list[ApiClientOut]:
    """Return active and inactive API client configurations without secret hashes."""
    stmt = select(ApiClient)
    if integration_type:
        stmt = stmt.where(ApiClient.integration_type == integration_type.strip().lower())
    clients = list(await db.scalars(stmt.order_by(ApiClient.created_at.asc())))
    return [ApiClientOut.model_validate(c) for c in clients]


@router.post(
    "/api-clients",
    response_model=ApiClientCreatedOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new API client and generate its webhook API key",
)
async def create_api_client(
    body: ApiClientCreate,
    db: AsyncSession = Depends(get_db),
) -> ApiClientCreatedOut:
    """Create a new ApiClient, hash its key, and return the plaintext key once."""
    raw_key = body.raw_api_key or f"sdw_{secrets.token_urlsafe(24)}"
    cleaned_creds = (
        {str(k).strip(): str(v).strip() for k, v in body.credentials.items() if str(k).strip()}
        if body.credentials
        else None
    )
    client = ApiClient(
        name=body.name.strip(),
        source_type=body.source_type,
        integration_type=body.integration_type,
        api_key=raw_key,
        api_key_hash=hash_api_key(raw_key),
        credentials=cleaned_creds or None,
        allow_re_engage=body.allow_re_engage,
        is_active=body.is_active,
    )
    db.add(client)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An API client with this API key already exists",
        ) from exc
    await db.refresh(client)
    return ApiClientCreatedOut(
        id=client.id,
        name=client.name,
        source_type=client.source_type,
        integration_type=client.integration_type,
        allow_re_engage=client.allow_re_engage,
        is_active=client.is_active,
        created_at=client.created_at,
        api_key=raw_key,
        credentials=client.credentials,
    )


@router.patch(
    "/api-clients/{client_id}",
    response_model=ApiClientOut,
    summary="Update an API client's active or re-engage policy",
)
async def update_api_client(
    client_id: UUID,
    body: ApiClientUpdate,
    db: AsyncSession = Depends(get_db),
) -> ApiClientOut:
    """Toggle `is_active` or `allow_re_engage` on an ApiClient."""
    client = await db.get(ApiClient, client_id)
    if client is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API client not found")

    updates = body.model_dump(exclude_unset=True)
    for field, value in updates.items():
        setattr(client, field, value)

    await db.commit()
    await db.refresh(client)
    return ApiClientOut.model_validate(client)


@router.delete(
    "/api-clients/{client_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete an API client",
)
async def delete_api_client(
    client_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete an ApiClient record."""
    client = await db.get(ApiClient, client_id)
    if client is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API client not found")
    await db.delete(client)
    await db.commit()
