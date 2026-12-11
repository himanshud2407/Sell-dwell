"""Lead deduplication, re-engagement, and upsert service."""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Lead, LeadNote
from app.schemas.lead_webhook import CanonicalLead

UpsertStatus = Literal["success", "re_engaged", "duplicate_ignored"]


@dataclass(slots=True)
class LeadUpsertResult:
    """Outcome of a lead deduplication / upsert operation."""

    status: UpsertStatus
    lead: Lead
    is_new: bool


async def _find_existing_lead(db: AsyncSession, canonical: CanonicalLead) -> Lead | None:
    """Look up an existing lead by normalized phone, falling back to email."""
    if canonical.phone:
        stmt = (
            select(Lead)
            .where(Lead.phone == canonical.phone)
            .order_by(Lead.created_at.asc())
            .limit(1)
            .with_for_update()
        )
        lead = await db.scalar(stmt)
        if lead is not None:
            return lead

    if canonical.email:
        stmt = (
            select(Lead)
            .where(Lead.email == canonical.email)
            .order_by(Lead.created_at.asc())
            .limit(1)
            .with_for_update()
        )
        return await db.scalar(stmt)

    return None


async def upsert_lead(
    db: AsyncSession,
    canonical: CanonicalLead,
    allow_re_engage: bool,
) -> LeadUpsertResult:
    """Insert a new lead or handle a duplicate according to client re-engage policy.

    Note: Flushes changes to obtain `lead.id` without committing so the caller
    can persist `webhook_logs.lead_id` in the same atomic transaction.
    """
    existing = await _find_existing_lead(db, canonical)

    req_dict = (
        canonical.requirement.model_dump(exclude_none=True)
        if canonical.requirement is not None
        else None
    )

    if existing is None:
        new_lead = Lead(
            name=canonical.name,
            phone=canonical.phone,
            email=canonical.email,
            source_type=canonical.source_type,
            form_id=canonical.form_id,
            srd=canonical.srd,
            project_id=canonical.project_id,
            project_name=canonical.project_name,
            campaign_id=canonical.campaign_id,
            assigned_to=canonical.assigned_to,
            company=canonical.company,
            requirement=req_dict or None,
            custom_fields=canonical.custom_fields,
        )
        db.add(new_lead)
        await db.flush()
        if canonical.note:
            db.add(
                LeadNote(
                    lead_id=new_lead.id,
                    note=canonical.note,
                    source_type=canonical.source_type,
                )
            )
            await db.flush()
        return LeadUpsertResult(status="success", lead=new_lead, is_new=True)

    if not allow_re_engage:
        return LeadUpsertResult(status="duplicate_ignored", lead=existing, is_new=False)

    existing.re_engaged_count += 1
    existing.updated_at = datetime.now(timezone.utc)

    # Enrich missing optional fields without overwriting original attribution
    if not existing.email and canonical.email:
        existing.email = canonical.email
    if not existing.form_id and canonical.form_id:
        existing.form_id = canonical.form_id
    if not existing.srd and canonical.srd:
        existing.srd = canonical.srd
    if not existing.project_id and canonical.project_id:
        existing.project_id = canonical.project_id
    if not existing.project_name and canonical.project_name:
        existing.project_name = canonical.project_name
    if not existing.campaign_id and canonical.campaign_id:
        existing.campaign_id = canonical.campaign_id
    if not existing.assigned_to and canonical.assigned_to:
        existing.assigned_to = canonical.assigned_to
    if not existing.company and canonical.company:
        existing.company = canonical.company

    if req_dict:
        merged_req = dict(existing.requirement or {})
        merged_req.update(req_dict)
        existing.requirement = merged_req

    if canonical.custom_fields:
        merged_cf = dict(existing.custom_fields or {})
        merged_cf.update(canonical.custom_fields)
        existing.custom_fields = merged_cf

    if canonical.note:
        db.add(
            LeadNote(
                lead_id=existing.id,
                note=canonical.note,
                source_type=canonical.source_type,
            )
        )

    await db.flush()
    return LeadUpsertResult(status="re_engaged", lead=existing, is_new=False)
