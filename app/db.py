"""Database engine + session factory (async SQLAlchemy).

Milestone 0: connectivity only — no tables yet. Schema and Alembic migrations
arrive in Milestone 1 with the channels/videos/snapshots design.
"""

import asyncio
import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import settings

logger = logging.getLogger("uvicorn.error")

# work_mem: Postgres's per-connection default (4MB) is too small for the
# window-function ranking queries in app/api.py (latest score per video) —
# confirmed via EXPLAIN ANALYZE that a ~350K-row sort was spilling to disk
# ("Sort Method: external merge") and running ~30% slower than the same
# sort in memory. Set per-session via asyncpg's server_settings rather than
# a Railway/postgresql.conf change, so it's portable and applies locally too.
engine = create_async_engine(
    settings.database_url,
    pool_pre_ping=True,
    connect_args={"server_settings": {"work_mem": "64MB"}},
)

SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    """All Milestone 1 models will inherit from this."""


async def get_db():
    """FastAPI dependency: yields a session per request."""
    async with SessionLocal() as session:
        yield session


async def wait_for_db(retries: int = 8, base_delay: float = 0.5, max_delay: float = 8.0) -> None:
    """Block until the DB accepts a connection, with exponential backoff.

    On Railway the private network (and its internal DNS) comes up a few seconds
    after the container starts, so the first connection at boot can fail with a
    DNS/connection error even though the config is correct. Retrying smooths that
    over instead of crashing the deploy.
    """
    delay = base_delay
    for attempt in range(1, retries + 1):
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            logger.info("Database reachable (attempt %d/%d)", attempt, retries)
            return
        except Exception as exc:
            if attempt == retries:
                logger.error("Database unreachable after %d attempts: %s", retries, exc)
                raise
            logger.warning(
                "Database not ready (attempt %d/%d): %s — retrying in %.1fs",
                attempt, retries, exc, delay,
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, max_delay)
