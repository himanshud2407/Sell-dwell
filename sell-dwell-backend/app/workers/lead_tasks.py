"""ARQ background worker tasks for lead routing and Facebook Lead Ads syncing."""

import logging
import uuid
from typing import Any

import httpx
from arq import cron
from arq.connections import ArqRedis, RedisSettings
from sqlalchemy import select, update

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.models import ClickToCallRequest, LeadSyncSource, SalesAgent
from app.services.facebook_sync import FacebookSyncRunner
from app.services.routing_service import LeadNotFoundError, route_lead

logger = logging.getLogger("sell_dwell.worker")


async def process_new_lead(
    ctx: dict[str, Any],
    lead_id: str,
    event_type: str,
    source_type: str,
) -> dict[str, Any]:
    """Process lead routing and notifications asynchronously in ARQ worker.

    Args:
        ctx: ARQ worker context.
        lead_id: UUID string of the persisted Lead record.
        event_type: 'new_lead' or 're_engaged'.
        source_type: Portal or website source identifier.
    """
    logger.info(
        "lead_job_started lead_id=%s event_type=%s source_type=%s",
        lead_id,
        event_type,
        source_type,
    )

    try:
        parsed_lead_id = uuid.UUID(lead_id)
    except ValueError:
        logger.warning("lead_job_invalid_uuid lead_id=%s", lead_id)
        return {"status": "invalid_lead_id", "lead_id": lead_id, "event_type": event_type}

    async with AsyncSessionLocal() as db:
        try:
            result = await route_lead(db, parsed_lead_id, event_type=event_type)
            await db.commit()
        except LeadNotFoundError:
            await db.rollback()
            logger.warning("lead_job_not_found lead_id=%s", lead_id)
            return {"status": "not_found", "lead_id": lead_id, "event_type": event_type}
        except Exception:
            await db.rollback()
            logger.exception("lead_job_routing_failed lead_id=%s", lead_id)
            raise

    logger.info(
        "lead_routed lead_id=%s agent_id=%s agent_name=%s assignment_type=%s rule_id=%s source_type=%s",
        lead_id,
        str(result.agent_id) if result.agent_id else None,
        result.agent_name,
        result.assignment_type,
        str(result.rule_id) if result.rule_id else None,
        source_type,
    )
    logger.info(
        "lead_notification_sent lead_id=%s channels=email,whatsapp event_type=%s",
        lead_id,
        event_type,
    )

    return {
        "status": "processed",
        "lead_id": lead_id,
        "event_type": event_type,
        "agent_id": str(result.agent_id) if result.agent_id else None,
        "agent_name": result.agent_name,
        "assignment_type": result.assignment_type,
    }


async def reset_daily_agent_counts(ctx: dict[str, Any]) -> dict[str, Any]:
    """Reset sales_agents.assigned_today_count to 0 at midnight UTC."""
    async with AsyncSessionLocal() as db:
        res = await db.execute(update(SalesAgent).values(assigned_today_count=0))
        await db.commit()
        reset_count = res.rowcount or 0
    logger.info("daily_agent_counts_reset updated_rows=%s", reset_count)
    return {"status": "reset", "updated_rows": reset_count}


async def initiate_ctc_call(
    ctx: dict[str, Any],
    ctc_request_id: str,
) -> dict[str, Any]:
    """Dispatch a Click-to-Call request to the configured telephony provider."""
    settings = get_settings()
    async with AsyncSessionLocal() as db:
        ctc_req = await db.get(ClickToCallRequest, uuid.UUID(ctc_request_id))
        if ctc_req is None:
            logger.warning("ctc_request_not_found request_id=%s", ctc_request_id)
            return {"status": "not_found", "request_id": ctc_request_id}

        if not settings.ctc_provider_webhook_url:
            ctc_req.provider = "simulated"
            ctc_req.status = "initiated"
            await db.commit()
            logger.info(
                "ctc_call_simulated request_id=%s phone=%s",
                ctc_request_id,
                ctc_req.caller_phone,
            )
            return {"status": "initiated", "provider": "simulated", "request_id": ctc_request_id}

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if settings.ctc_provider_api_key:
            headers["Authorization"] = f"Bearer {settings.ctc_provider_api_key}"

        payload = {
            "request_id": str(ctc_req.id),
            "lead_id": str(ctc_req.lead_id) if ctc_req.lead_id else None,
            "caller_phone": ctc_req.caller_phone,
            "srd": ctc_req.srd,
            "campaign_id": ctc_req.campaign_id,
            "page_url": ctc_req.page_url,
        }

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.post(
                    settings.ctc_provider_webhook_url,
                    json=payload,
                    headers=headers,
                )
                response.raise_for_status()
                body = response.json() if response.content else {}
                if isinstance(body, dict) and body.get("call_id"):
                    ctc_req.provider_call_id = str(body["call_id"])
            ctc_req.status = "initiated"
            await db.commit()
            return {"status": "initiated", "provider": ctc_req.provider, "request_id": ctc_request_id}
        except Exception as exc:
            ctc_req.status = "failed"
            await db.commit()
            logger.exception("ctc_call_failed request_id=%s error=%s", ctc_request_id, exc)
            return {"status": "failed", "request_id": ctc_request_id, "error": str(exc)}


async def sync_lead_source_task(
    ctx: dict[str, Any],
    source_id: str,
) -> dict[str, Any]:
    """Run an incremental Facebook Lead Ads sync for a single LeadSyncSource."""
    arq_pool: ArqRedis | None = ctx.get("redis")

    async def _enqueue(lead_id: str, event_type: str, source_type: str) -> str | None:
        return await enqueue_lead_job(arq_pool, lead_id, event_type, source_type)

    async with AsyncSessionLocal() as db:
        source = await db.get(LeadSyncSource, uuid.UUID(source_id))
        if source is None:
            logger.warning("lead_sync_source_not_found source_id=%s", source_id)
            return {"status": "not_found", "source_id": source_id}

        runner = FacebookSyncRunner(source)
        summary = await runner.sync(db=db, enqueue_fn=_enqueue)
        logger.info("lead_sync_completed source_id=%s summary=%s", source_id, summary)
        return {"status": "completed", "source_id": source_id, **summary}


async def process_meta_leadgen_event(
    ctx: dict[str, Any],
    page_id: str,
    form_id: str,
    leadgen_id: str,
) -> dict[str, Any]:
    """Fetch and import a single Meta leadgen webhook event."""
    arq_pool: ArqRedis | None = ctx.get("redis")

    async def _enqueue(lead_id: str, event_type: str, source_type: str) -> str | None:
        return await enqueue_lead_job(arq_pool, lead_id, event_type, source_type)

    async with AsyncSessionLocal() as db:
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
        if source is None:
            logger.warning(
                "meta_leadgen_no_matching_source page_id=%s form_id=%s leadgen_id=%s",
                page_id,
                form_id,
                leadgen_id,
            )
            return {"status": "no_matching_source", "leadgen_id": leadgen_id}

        runner = FacebookSyncRunner(source)
        lead_payload = await runner.fetch_single_lead(leadgen_id)
        outcome = await runner.sync_single_lead(
            db=db, lead_payload=lead_payload, enqueue_fn=_enqueue
        )
        logger.info(
            "meta_leadgen_processed leadgen_id=%s form_id=%s outcome=%s",
            leadgen_id,
            form_id,
            outcome,
        )
        return {"status": outcome, "leadgen_id": leadgen_id, "form_id": form_id}


async def sync_leads_from_all_enabled_sources(
    ctx: dict[str, Any],
    frequency: str,
) -> dict[str, Any]:
    """Sync all enabled LeadSyncSource records matching the given frequency."""
    arq_pool: ArqRedis | None = ctx.get("redis")

    async def _enqueue(lead_id: str, event_type: str, source_type: str) -> str | None:
        return await enqueue_lead_job(arq_pool, lead_id, event_type, source_type)

    async with AsyncSessionLocal() as db:
        sources = list(
            await db.scalars(
                select(LeadSyncSource).where(
                    LeadSyncSource.enabled.is_(True),
                    LeadSyncSource.background_sync_frequency == frequency,
                )
            )
        )

        synced = 0
        errors = 0
        for source in sources:
            try:
                await FacebookSyncRunner(source).sync(db=db, enqueue_fn=_enqueue)
                synced += 1
            except Exception as exc:
                errors += 1
                logger.exception(
                    "background_lead_sync_failed source_id=%s source_name=%s error=%s",
                    source.id,
                    source.name,
                    exc,
                )

    return {"frequency": frequency, "synced": synced, "errors": errors}


async def sync_leads_from_sources_5_minutes(ctx: dict[str, Any]) -> dict[str, Any]:
    """ARQ cron task for 'Every 5 Minutes' Lead Sync Sources."""
    return await sync_leads_from_all_enabled_sources(ctx, "Every 5 Minutes")


async def sync_leads_from_sources_10_minutes(ctx: dict[str, Any]) -> dict[str, Any]:
    """ARQ cron task for 'Every 10 Minutes' Lead Sync Sources."""
    return await sync_leads_from_all_enabled_sources(ctx, "Every 10 Minutes")


async def sync_leads_from_sources_15_minutes(ctx: dict[str, Any]) -> dict[str, Any]:
    """ARQ cron task for 'Every 15 Minutes' Lead Sync Sources."""
    return await sync_leads_from_all_enabled_sources(ctx, "Every 15 Minutes")


async def sync_leads_from_sources_hourly(ctx: dict[str, Any]) -> dict[str, Any]:
    """ARQ cron task for 'Hourly' Lead Sync Sources."""
    return await sync_leads_from_all_enabled_sources(ctx, "Hourly")


async def sync_leads_from_sources_daily(ctx: dict[str, Any]) -> dict[str, Any]:
    """ARQ cron task for 'Daily' Lead Sync Sources."""
    return await sync_leads_from_all_enabled_sources(ctx, "Daily")


async def sync_leads_from_sources_monthly(ctx: dict[str, Any]) -> dict[str, Any]:
    """ARQ cron task for 'Monthly' Lead Sync Sources."""
    return await sync_leads_from_all_enabled_sources(ctx, "Monthly")


async def enqueue_lead_job(
    arq_pool: ArqRedis | None,
    lead_id: str,
    event_type: str,
    source_type: str,
) -> str | None:
    """Safely enqueue a lead processing job onto Redis without failing the webhook."""
    if arq_pool is None:
        logger.warning("arq_pool_unavailable lead_id=%s event_type=%s", lead_id, event_type)
        return None

    try:
        job = await arq_pool.enqueue_job(
            "process_new_lead",
            lead_id=lead_id,
            event_type=event_type,
            source_type=source_type,
        )
        job_id = job.job_id if job is not None else None
        logger.info("lead_job_enqueued lead_id=%s job_id=%s", lead_id, job_id)
        return job_id
    except Exception as exc:
        logger.warning("lead_job_enqueue_failed lead_id=%s error=%s", lead_id, exc)
        return None


async def enqueue_sync_source_job(
    arq_pool: ArqRedis | None,
    source_id: str,
) -> str | None:
    """Enqueue a background sync job for a LeadSyncSource."""
    if arq_pool is None:
        return None
    try:
        job = await arq_pool.enqueue_job("sync_lead_source_task", source_id=source_id)
        return job.job_id if job is not None else None
    except Exception as exc:
        logger.warning("sync_source_enqueue_failed source_id=%s error=%s", source_id, exc)
        return None


async def enqueue_meta_leadgen_job(
    arq_pool: ArqRedis | None,
    page_id: str,
    form_id: str,
    leadgen_id: str,
) -> str | None:
    """Enqueue a Meta leadgen webhook event for asynchronous fetch & import."""
    if arq_pool is None:
        return None
    try:
        job = await arq_pool.enqueue_job(
            "process_meta_leadgen_event",
            page_id=page_id,
            form_id=form_id,
            leadgen_id=leadgen_id,
        )
        return job.job_id if job is not None else None
    except Exception as exc:
        logger.warning(
            "meta_leadgen_enqueue_failed leadgen_id=%s error=%s", leadgen_id, exc
        )
        return None


async def enqueue_ctc_call_job(
    arq_pool: ArqRedis | None,
    ctc_request_id: str,
) -> str | None:
    """Enqueue a Click-to-Call dispatch job onto Redis."""
    if arq_pool is None:
        return None
    try:
        job = await arq_pool.enqueue_job("initiate_ctc_call", ctc_request_id=ctc_request_id)
        return job.job_id if job is not None else None
    except Exception as exc:
        logger.warning("ctc_call_enqueue_failed request_id=%s error=%s", ctc_request_id, exc)
        return None


def get_redis_settings() -> RedisSettings:
    """Build ARQ RedisSettings from application configuration."""
    return RedisSettings.from_dsn(get_settings().redis_url)


class WorkerSettings:
    """ARQ worker configuration (`arq app.workers.lead_tasks.WorkerSettings`)."""

    functions = [
        process_new_lead,
        initiate_ctc_call,
        sync_lead_source_task,
        process_meta_leadgen_event,
    ]
    cron_jobs = [
        cron(sync_leads_from_sources_5_minutes, minute={0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55}),
        cron(sync_leads_from_sources_10_minutes, minute={0, 10, 20, 30, 40, 50}),
        cron(sync_leads_from_sources_15_minutes, minute={0, 15, 30, 45}),
        cron(sync_leads_from_sources_hourly, minute=0),
        cron(sync_leads_from_sources_daily, hour=0, minute=0),
        cron(sync_leads_from_sources_monthly, day=1, hour=0, minute=0),
        cron(reset_daily_agent_counts, hour=0, minute=0),
    ]
    redis_settings = get_redis_settings()
    max_tries = 3
    job_timeout = 60
