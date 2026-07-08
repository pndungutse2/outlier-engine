"""Periodic refresh + rescore, driven by APScheduler inside the app lifespan.

One cycle = pull fresh stats from YouTube for every tracked channel, then
recompute baselines and outlier scores. Runs every REFRESH_INTERVAL_HOURS.

Disabled by default so local dev, tests, and CI don't hit the YouTube API or
burn quota. Enable in production with SCHEDULER_ENABLED=true (and a real
YOUTUBE_API_KEY set).
"""

import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.analyze import compute_baselines_and_score
from app.config import settings
from app.db import SessionLocal
from app.ingest import refresh_all
from app.youtube import YouTubeClient

logger = logging.getLogger("uvicorn.error")

JOB_ID = "refresh_and_score"


async def refresh_and_score() -> None:
    """One scheduled cycle. Own DB session + YouTube client, cleaned up after."""
    async with SessionLocal() as db:
        yt = YouTubeClient()
        try:
            await refresh_all(db, yt)
        finally:
            await yt.close()
        await compute_baselines_and_score(db)


def create_scheduler() -> AsyncIOScheduler | None:
    """Build a started-elsewhere scheduler if enabled and configured, else None.

    Returns None (rather than raising) when disabled or missing an API key so the
    app still boots — the manual /jobs/* triggers remain available either way.
    """
    if not settings.scheduler_enabled:
        logger.info("Scheduler disabled (SCHEDULER_ENABLED=false)")
        return None
    if not settings.youtube_api_key:
        logger.warning("Scheduler enabled but YOUTUBE_API_KEY is unset — not scheduling")
        return None

    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.add_job(
        refresh_and_score,
        trigger="interval",
        hours=settings.refresh_interval_hours,
        id=JOB_ID,
        max_instances=1,  # never overlap cycles
        coalesce=True,     # if we fell behind, run once, not N times
    )
    return scheduler
