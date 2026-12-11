"""Seed initial test data for local development."""

import asyncio

from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.core.security import hash_api_key
from app.models import ApiClient


async def seed_test_client() -> None:
    """Insert the default test api_client if it does not already exist."""
    raw_token = "test_key_123"
    key_hash = hash_api_key(raw_token)

    async with AsyncSessionLocal() as session:
        existing = await session.scalar(
            select(ApiClient).where(ApiClient.api_key_hash == key_hash)
        )
        if existing is not None:
            print(f"Test ApiClient already exists: id={existing.id}, source_type={existing.source_type}")
            return

        client = ApiClient(
            name="Sell.do Test Pusher",
            source_type="selldo",
            api_key_hash=key_hash,
            allow_re_engage=True,
            is_active=True,
        )
        session.add(client)
        await session.commit()
        await session.refresh(client)
        print(f"Seeded Test ApiClient: id={client.id}, source_type={client.source_type}")


if __name__ == "__main__":
    asyncio.run(seed_test_client())
