"""Shared pytest fixtures for async FastAPI and PostgreSQL webhook tests."""

import uuid
from collections.abc import AsyncGenerator
from datetime import datetime, timezone

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete

from app.core.database import AsyncSessionLocal, engine
from app.core.security import hash_api_key
from app.main import app, lifespan
from app.models import ApiClient, FailedLeadSyncLog, Lead, WebhookLog


@pytest_asyncio.fixture
async def client() -> AsyncGenerator[AsyncClient, None]:
    """Yield an AsyncClient connected to the FastAPI app with lifespan active."""
    started_at = datetime.now(timezone.utc)
    async with lifespan(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    async with AsyncSessionLocal() as db:
        await db.execute(delete(WebhookLog).where(WebhookLog.created_at >= started_at))
        await db.execute(
            delete(FailedLeadSyncLog).where(FailedLeadSyncLog.created_at >= started_at)
        )
        await db.commit()
    await engine.dispose()


@pytest_asyncio.fixture
async def api_client_factory():
    """Create temporary ApiClient rows and clean up created records after each test."""
    created_client_ids: list[uuid.UUID] = []
    created_phones: list[str] = []

    async def _create(
        source_type: str = "magicbricks",
        raw_key: str | None = None,
        allow_re_engage: bool = True,
        is_active: bool = True,
    ) -> tuple[ApiClient, str]:
        token = raw_key or f"test_token_{uuid.uuid4().hex[:12]}"
        api_client = ApiClient(
            name=f"Test {source_type}",
            source_type=source_type,
            api_key_hash=hash_api_key(token),
            allow_re_engage=allow_re_engage,
            is_active=is_active,
        )
        async with AsyncSessionLocal() as db:
            db.add(api_client)
            await db.commit()
            await db.refresh(api_client)
        created_client_ids.append(api_client.id)
        return api_client, token

    def _track_phone(e164_phone: str) -> None:
        created_phones.append(e164_phone)

    yield _create, _track_phone

    async with AsyncSessionLocal() as db:
        if created_phones:
            await db.execute(delete(Lead).where(Lead.phone.in_(created_phones)))
        if created_client_ids:
            await db.execute(delete(ApiClient).where(ApiClient.id.in_(created_client_ids)))
        await db.commit()
    await engine.dispose()
