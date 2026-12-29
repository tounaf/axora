"""Control-plane database: accounts, subscriptions, credits, usage.

Single shared database for the SaaS control plane — NEVER contains
business data (that lives in per-tenant databases). Auth and billing
modules both use this engine; domain logic stays in their own modules.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from axora.config import settings


def control_db_url() -> str:
    url = settings.CONTROL_PLANE_DATABASE_URL
    if url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


engine = create_async_engine(control_db_url(), echo=False, future=True)

ControlSessionLocal = async_sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False
)


async def get_control_session() -> AsyncGenerator[AsyncSession, None]:
    async with ControlSessionLocal() as session:
        yield session
