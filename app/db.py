"""Database engine + session factory (async SQLAlchemy).

Milestone 0: connectivity only — no tables yet. Schema and Alembic migrations
arrive in Milestone 1 with the channels/videos/snapshots design.
"""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import settings

engine = create_async_engine(settings.database_url, pool_pre_ping=True)

SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    """All Milestone 1 models will inherit from this."""


async def get_db():
    """FastAPI dependency: yields a session per request."""
    async with SessionLocal() as session:
        yield session
