"""FastAPI endpoints for managing Meta / Facebook Lead Ads syncing."""

import html
import json
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import verify_admin_auth
from app.models import (
    FacebookConnection,
    FacebookLeadForm,
    FacebookPage,
    FailedLeadSyncLog,
    LeadSyncSource,
)
from app.schemas import (
    FacebookConnectionOut,
    FacebookLeadFormOut,
    FacebookPageOut,
    FacebookQuestionMappingUpdate,
    FailedLeadSyncLogOut,
    FetchPagesRequest,
    LeadSyncSourceCreate,
    LeadSyncSourceOut,
    LeadSyncSourceUpdate,
    SyncRunResult,
)
from app.services import (
    DuplicateLeadError,
    FacebookGraphAPIError,
    FacebookSyncRunner,
    SyncConfigurationError,
    build_facebook_oauth_url,
    complete_facebook_oauth_connection,
    create_oauth_state,
    fetch_and_store_pages_from_facebook,
    verify_oauth_state,
)
from app.workers import enqueue_lead_job, enqueue_sync_source_job

router = APIRouter(prefix="/lead-sync", tags=["Sell.dwell Lead Capture — Meta Lead Sync"], dependencies=[Depends(verify_admin_auth)])
oauth_callback_router = APIRouter(prefix="/lead-sync", tags=["Sell.dwell Lead Capture — Meta Lead Sync"])


async def _validate_unique_active_form(
    db: AsyncSession,
    enabled: bool,
    facebook_lead_form_id: str | None,
    exclude_source_id: uuid.UUID | None = None,
) -> None:
    """Ensure at most one LeadSyncSource is enabled for a given Facebook Lead Form."""
    if not enabled or not facebook_lead_form_id:
        return
    stmt = select(LeadSyncSource).where(
        LeadSyncSource.enabled.is_(True),
        LeadSyncSource.facebook_lead_form_id == facebook_lead_form_id,
    )
    if exclude_source_id is not None:
        stmt = stmt.where(LeadSyncSource.id != exclude_source_id)
    existing = await db.scalar(stmt)
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A lead sync source is already enabled for this Facebook Lead Form!",
        )


def _resolve_oauth_redirect_uri(request: Request) -> str:
    settings = get_settings()
    if settings.meta_oauth_redirect_uri:
        return settings.meta_oauth_redirect_uri
    return str(request.url_for("facebook_oauth_callback"))


def _oauth_popup_html(payload: dict[str, Any]) -> HTMLResponse:
    safe_json = json.dumps(payload).replace("<", "\\u003c")
    title = "Facebook Connected" if payload.get("success") else "Facebook Connection Failed"
    message = (
        f"Connected as {html.escape(str(payload.get('account_name') or 'Facebook User'))}. You can close this window."
        if payload.get("success")
        else f"Connection failed: {html.escape(str(payload.get('error') or 'Unknown error'))}"
    )
    body = f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>{title}</title></head>
<body style="font-family:system-ui,sans-serif;padding:24px;text-align:center;">
  <p>{message}</p>
  <script>
    (function () {{
      var data = {safe_json};
      if (window.opener && !window.opener.closed) {{
        window.opener.postMessage(data, window.location.origin);
      }}
      window.close();
    }})();
  </script>
</body>
</html>"""
    return HTMLResponse(content=body, status_code=status.HTTP_200_OK)


def _connection_to_out(conn: FacebookConnection) -> FacebookConnectionOut:
    return FacebookConnectionOut(
        id=conn.id,
        fb_user_id=conn.fb_user_id,
        fb_user_name=conn.fb_user_name,
        token_expires_at=conn.token_expires_at,
        status=conn.status,
        created_at=conn.created_at,
        updated_at=conn.updated_at,
        pages_count=len(conn.pages),
    )


@router.get(
    "/facebook/oauth/start",
    summary="Redirect to Meta OAuth 2.0 login dialog",
)
async def facebook_oauth_start(request: Request) -> RedirectResponse:
    """Generate a CSRF state token and redirect the popup to Meta OAuth."""
    settings = get_settings()
    if not settings.meta_app_id or not settings.meta_app_secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Meta OAuth is not configured (META_APP_ID and META_APP_SECRET are required)",
        )
    redis_client = getattr(request.app.state, "arq_pool", None)
    state = await create_oauth_state(redis_client=redis_client)
    redirect_uri = _resolve_oauth_redirect_uri(request)
    oauth_url = build_facebook_oauth_url(state=state, redirect_uri=redirect_uri)
    return RedirectResponse(url=oauth_url, status_code=status.HTTP_302_FOUND)


@oauth_callback_router.get(
    "/facebook/oauth/callback",
    name="facebook_oauth_callback",
    response_class=HTMLResponse,
    summary="Handle Meta OAuth 2.0 callback in popup window",
)
async def facebook_oauth_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    error_description: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Validate CSRF state, exchange code for long-lived token, sync pages & forms."""
    if error or error_description:
        return _oauth_popup_html(
            {
                "type": "fb_oauth_complete",
                "success": False,
                "error": error_description or error,
            }
        )

    redis_client = getattr(request.app.state, "arq_pool", None)
    if not state or not code or not await verify_oauth_state(state=state, redis_client=redis_client):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired OAuth state",
        )

    redirect_uri = _resolve_oauth_redirect_uri(request)
    try:
        connection, pages_count = await complete_facebook_oauth_connection(
            db=db,
            code=code,
            redirect_uri=redirect_uri,
        )
    except SyncConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except FacebookGraphAPIError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    return _oauth_popup_html(
        {
            "type": "fb_oauth_complete",
            "success": True,
            "connection_id": str(connection.id),
            "account_name": connection.fb_user_name,
            "pages_count": pages_count,
        }
    )


@router.get(
    "/facebook/connections",
    response_model=list[FacebookConnectionOut],
    summary="List connected Facebook OAuth accounts",
)
async def list_facebook_connections(
    db: AsyncSession = Depends(get_db),
) -> list[FacebookConnectionOut]:
    """Return all connected Facebook accounts with their synced page counts."""
    stmt = (
        select(FacebookConnection)
        .options(selectinload(FacebookConnection.pages))
        .order_by(FacebookConnection.created_at.desc())
    )
    connections = list(await db.scalars(stmt))
    return [_connection_to_out(conn) for conn in connections]


@router.post(
    "/facebook/connections/{connection_id}/refresh",
    response_model=FacebookConnectionOut,
    summary="Re-sync Pages, Lead Forms, and webhook subscriptions for a connection",
)
async def refresh_facebook_connection(
    connection_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> FacebookConnectionOut:
    """Re-fetch Pages, Forms, and Questions from Meta Graph API for a connected account."""
    conn = await db.get(FacebookConnection, connection_id)
    if conn is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Facebook connection not found",
        )
    try:
        await fetch_and_store_pages_from_facebook(
            db=db,
            access_token=conn.user_access_token,
            connection_id=conn.id,
            subscribe_webhooks=True,
        )
    except SyncConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except FacebookGraphAPIError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    stmt = (
        select(FacebookConnection)
        .where(FacebookConnection.id == connection_id)
        .options(selectinload(FacebookConnection.pages))
    )
    refreshed = await db.scalar(stmt)
    return _connection_to_out(refreshed or conn)


@router.delete(
    "/facebook/connections/{connection_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Disconnect a Facebook OAuth account",
)
async def delete_facebook_connection(
    connection_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a FacebookConnection record (linked Pages remain with connection_id=NULL)."""
    conn = await db.get(FacebookConnection, connection_id)
    if conn is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Facebook connection not found",
        )
    await db.delete(conn)
    await db.commit()


@router.post(
    "/facebook/pages/fetch",
    response_model=list[FacebookPageOut],
    summary="Fetch and store Facebook Pages and Lead Forms using a Meta access token",
)
async def fetch_facebook_pages(
    body: FetchPagesRequest,
    db: AsyncSession = Depends(get_db),
) -> list[FacebookPage]:
    """Fetch pages from `/me/accounts` and their leadgen forms from Meta Graph API."""
    try:
        pages = await fetch_and_store_pages_from_facebook(
            db=db, access_token=body.access_token
        )
    except SyncConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except FacebookGraphAPIError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    page_ids = [str(p["id"]) for p in pages if p.get("id")]
    if not page_ids:
        return []

    stmt = (
        select(FacebookPage)
        .where(FacebookPage.id.in_(page_ids))
        .options(selectinload(FacebookPage.forms).selectinload(FacebookLeadForm.questions))
        .order_by(FacebookPage.created_at.desc())
    )
    return list(await db.scalars(stmt))


@router.get(
    "/facebook/pages",
    response_model=list[FacebookPageOut],
    summary="List stored Facebook Pages, Lead Forms, and Questions",
)
async def list_facebook_pages(
    db: AsyncSession = Depends(get_db),
) -> list[FacebookPage]:
    """Return all synced Facebook Pages along with their forms and questions."""
    stmt = (
        select(FacebookPage)
        .options(selectinload(FacebookPage.forms).selectinload(FacebookLeadForm.questions))
        .order_by(FacebookPage.created_at.desc())
    )
    return list(await db.scalars(stmt))


@router.put(
    "/facebook/forms/{form_id}/questions",
    response_model=FacebookLeadFormOut,
    summary="Update question-to-Sell.dwell field mappings for a Facebook Lead Form",
)
async def update_form_question_mappings(
    form_id: str,
    body: FacebookQuestionMappingUpdate,
    db: AsyncSession = Depends(get_db),
) -> FacebookLeadForm:
    """Update `mapped_to_sell_dwell_field` for questions on a stored Facebook Lead Form."""
    stmt = (
        select(FacebookLeadForm)
        .where(FacebookLeadForm.id == form_id)
        .options(selectinload(FacebookLeadForm.questions))
    )
    form = await db.scalar(stmt)
    if form is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Facebook Lead Form not found")

    mapping_by_key = {item.key: item.mapped_to_sell_dwell_field for item in body.mappings}
    for question in form.questions:
        if question.key in mapping_by_key:
            question.mapped_to_sell_dwell_field = mapping_by_key[question.key]

    await db.commit()
    await db.refresh(form)
    return form


@router.post(
    "/sources",
    response_model=LeadSyncSourceOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create a Lead Sync Source",
)
async def create_lead_sync_source(
    body: LeadSyncSourceCreate,
    db: AsyncSession = Depends(get_db),
) -> LeadSyncSource:
    """Create a new Lead Sync Source and optionally fetch Facebook Pages."""
    await _validate_unique_active_form(
        db=db,
        enabled=body.enabled,
        facebook_lead_form_id=body.facebook_lead_form_id,
    )

    resolved_token = body.access_token
    if not resolved_token and body.facebook_page_id:
        page = await db.get(FacebookPage, body.facebook_page_id)
        if page is not None and page.access_token:
            resolved_token = page.access_token

    if not resolved_token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Access token is required when no connected Facebook Page token is available",
        )

    if body.fetch_pages and body.type == "Facebook":
        try:
            await fetch_and_store_pages_from_facebook(db=db, access_token=resolved_token)
        except FacebookGraphAPIError as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    source = LeadSyncSource(
        name=body.name,
        type=body.type,
        access_token=resolved_token,
        enabled=body.enabled,
        background_sync_frequency=body.background_sync_frequency,
        facebook_page_id=body.facebook_page_id,
        facebook_lead_form_id=body.facebook_lead_form_id,
    )
    db.add(source)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Lead sync source with this name or form already exists",
        ) from exc
    await db.refresh(source)
    return source


@router.get(
    "/sources",
    response_model=list[LeadSyncSourceOut],
    summary="List all Lead Sync Sources",
)
async def list_lead_sync_sources(
    db: AsyncSession = Depends(get_db),
) -> list[LeadSyncSource]:
    """Return all configured Lead Sync Sources."""
    stmt = select(LeadSyncSource).order_by(LeadSyncSource.created_at.desc())
    return list(await db.scalars(stmt))


@router.get(
    "/sources/{source_id}",
    response_model=LeadSyncSourceOut,
    summary="Get a Lead Sync Source by ID",
)
async def get_lead_sync_source(
    source_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> LeadSyncSource:
    """Return a single Lead Sync Source."""
    source = await db.get(LeadSyncSource, source_id)
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead Sync Source not found")
    return source


@router.patch(
    "/sources/{source_id}",
    response_model=LeadSyncSourceOut,
    summary="Update a Lead Sync Source",
)
async def update_lead_sync_source(
    source_id: uuid.UUID,
    body: LeadSyncSourceUpdate,
    db: AsyncSession = Depends(get_db),
) -> LeadSyncSource:
    """Update fields on an existing Lead Sync Source."""
    source = await db.get(LeadSyncSource, source_id)
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead Sync Source not found")

    updates = body.model_dump(exclude_unset=True)
    new_enabled = updates.get("enabled", source.enabled)
    new_form_id = updates.get("facebook_lead_form_id", source.facebook_lead_form_id)
    await _validate_unique_active_form(
        db=db,
        enabled=new_enabled,
        facebook_lead_form_id=new_form_id,
        exclude_source_id=source.id,
    )

    for field, value in updates.items():
        setattr(source, field, value)

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Conflicting Lead Sync Source name or Facebook Lead Form",
        ) from exc
    await db.refresh(source)
    return source


@router.delete(
    "/sources/{source_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a Lead Sync Source",
)
async def delete_lead_sync_source(
    source_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a Lead Sync Source."""
    source = await db.get(LeadSyncSource, source_id)
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead Sync Source not found")
    await db.delete(source)
    await db.commit()


@router.post(
    "/sources/{source_id}/sync",
    response_model=SyncRunResult,
    summary="Trigger lead sync for a Lead Sync Source",
)
async def trigger_lead_sync(
    source_id: uuid.UUID,
    request: Request,
    async_mode: bool = Query(default=False, description="Enqueue sync in ARQ worker"),
    db: AsyncSession = Depends(get_db),
) -> SyncRunResult:
    """Sync leads from Meta Graph API for a Lead Sync Source (inline or via ARQ)."""
    source = await db.get(LeadSyncSource, source_id)
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead Sync Source not found")

    arq_pool = getattr(request.app.state, "arq_pool", None)
    if async_mode and arq_pool is not None:
        job_id = await enqueue_sync_source_job(arq_pool, str(source.id))
        if job_id is not None:
            return SyncRunResult(
                source_id=source.id,
                source_name=source.name,
                status="queued",
                job_id=job_id,
                last_synced_at=source.last_synced_at,
            )

    async def _enqueue(lead_id: str, event_type: str, source_type: str) -> str | None:
        return await enqueue_lead_job(arq_pool, lead_id, event_type, source_type)

    try:
        summary = await FacebookSyncRunner(source).sync(db=db, enqueue_fn=_enqueue)
    except SyncConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except FacebookGraphAPIError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    return SyncRunResult(
        source_id=source.id,
        source_name=source.name,
        status="completed",
        **summary,
    )


@router.get(
    "/failures",
    response_model=list[FailedLeadSyncLogOut],
    summary="List Failed Lead Sync Logs",
)
async def list_failed_sync_logs(
    source_id: uuid.UUID | None = Query(default=None),
    log_type: str | None = Query(default=None, alias="type"),
    limit: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> list[FailedLeadSyncLog]:
    """Return failed or duplicate lead sync log entries."""
    stmt = select(FailedLeadSyncLog).order_by(FailedLeadSyncLog.created_at.desc()).limit(limit)
    if source_id is not None:
        stmt = stmt.where(FailedLeadSyncLog.source_id == source_id)
    if log_type is not None:
        stmt = stmt.where(FailedLeadSyncLog.type == log_type)
    return list(await db.scalars(stmt))


@router.post(
    "/failures/{log_id}/retry",
    response_model=FailedLeadSyncLogOut,
    summary="Retry syncing a Failed Lead Sync Log entry",
)
async def retry_failed_sync_log(
    log_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> FailedLeadSyncLog:
    """Retry importing a previously failed lead sync log entry."""
    log_entry = await db.get(FailedLeadSyncLog, log_id)
    if log_entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Failed sync log not found")
    if log_entry.source_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot retry sync log without an associated source",
        )

    source = await db.get(LeadSyncSource, log_entry.source_id)
    if source is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Associated Lead Sync Source not found",
        )
    if source.type != "Facebook":
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=f"Retry not implemented for source type '{source.type}'",
        )

    arq_pool = getattr(request.app.state, "arq_pool", None)

    async def _enqueue(lead_id: str, event_type: str, source_type: str) -> str | None:
        return await enqueue_lead_job(arq_pool, lead_id, event_type, source_type)

    runner = FacebookSyncRunner(source)
    try:
        await runner.sync_single_lead(
            db=db,
            lead_payload=log_entry.lead_data,
            raise_exception=True,
            enqueue_fn=_enqueue,
        )
    except DuplicateLeadError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    log_entry.type = "Synced"
    await db.commit()
    await db.refresh(log_entry)
    return log_entry
