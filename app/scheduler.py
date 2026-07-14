"""Heartbeat-driven refresh/rescore/discovery.

APScheduler just ticks every HEARTBEAT_MINUTES; the heartbeat itself reads the
app_settings DB row and decides what (if anything) is due. That's what lets
/settings change the refresh interval, pause the scheduler, or turn on
discovery without a redeploy — the process-level wiring here never changes,
only what the DB says to do each tick.

SCHEDULER_ENABLED (env) + YOUTUBE_API_KEY (env) still gate whether the
heartbeat is scheduled at all — that's the infra-level kill switch. The
app_settings.scheduler_enabled DB flag is the day-to-day on/off switch.
"""

import logging
from datetime import UTC, datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select

from app.alerts import check_and_send_alerts
from app.analyze import compute_baselines_and_score
from app.config import settings
from app.db import SessionLocal
from app.discovery import discover_all_active_niches, discover_breakout_videos_all_active_niches
from app.explain import backfill_explanations
from app.ingest import refresh_all
from app.models import AppSettings
from app.shorts import NoOutliersToPost, ShortsAssemblyError, post_short_now
from app.transcribe import backfill_transcripts
from app.youtube import YouTubeClient
from app.youtube_upload import YouTubeNotConfigured, YouTubeUploadError

logger = logging.getLogger("uvicorn.error")

JOB_ID = "heartbeat"
HEARTBEAT_MINUTES = 15


async def _get_settings(db) -> AppSettings:
    row = (await db.execute(select(AppSettings).where(AppSettings.id == 1))).scalar_one_or_none()
    if row is None:
        row = AppSettings(id=1)
        db.add(row)
        await db.commit()
        await db.refresh(row)
    return row


async def heartbeat() -> None:
    """One tick. Own DB session; runs refresh+score and/or discovery only if
    the DB says they're due, then stamps the timestamp so the next tick knows."""
    async with SessionLocal() as db:
        cfg = await _get_settings(db)
        if not cfg.scheduler_enabled:
            return
        now = datetime.now(UTC)

        due_refresh = cfg.last_refresh_at is None or (
            now - cfg.last_refresh_at >= timedelta(hours=cfg.refresh_interval_hours)
        )
        if due_refresh:
            logger.info("Heartbeat: refresh + score due")
            yt = YouTubeClient()
            try:
                await refresh_all(db, yt)
            finally:
                await yt.close()
            await compute_baselines_and_score(db)
            cfg.last_refresh_at = now
            await db.commit()

        due_discovery = cfg.discovery_enabled and (
            cfg.last_discovery_at is None
            or (now - cfg.last_discovery_at >= timedelta(days=cfg.discovery_interval_days))
        )
        if due_discovery:
            logger.info("Heartbeat: discovery due")
            yt = YouTubeClient()
            try:
                await discover_all_active_niches(db, yt, cfg)
            finally:
                await yt.close()
            cfg.last_discovery_at = now
            await db.commit()

        video_interval = timedelta(days=cfg.video_discovery_interval_days)
        video_discovery_due = cfg.last_video_discovery_at is None or (
            now - cfg.last_video_discovery_at >= video_interval
        )
        due_video_discovery = cfg.video_discovery_enabled and video_discovery_due
        if due_video_discovery:
            logger.info("Heartbeat: video discovery due")
            yt = YouTubeClient()
            try:
                await discover_breakout_videos_all_active_niches(db, yt, cfg)
            finally:
                await yt.close()
            cfg.last_video_discovery_at = now
            await db.commit()

        if cfg.transcription_enabled:
            logger.info("Heartbeat: transcription due")
            await backfill_transcripts(db, cfg)
            cfg.last_transcription_at = now
            await db.commit()

        if cfg.explanation_enabled:
            logger.info("Heartbeat: explanation backfill due")
            await backfill_explanations(db, cfg)
            cfg.last_explanation_at = now
            await db.commit()

        if cfg.alerts_enabled:
            logger.info("Heartbeat: alert check due")
            await check_and_send_alerts(db)
            cfg.last_alerts_checked_at = now
            await db.commit()

        shorts_interval = timedelta(days=cfg.shorts_upload_interval_days)
        shorts_due = cfg.last_shorts_upload_at is None or (
            now - cfg.last_shorts_upload_at >= shorts_interval
        )
        if cfg.shorts_upload_enabled and shorts_due:
            logger.info("Heartbeat: Shorts upload due")
            # Always advances last_shorts_upload_at, success or failure —
            # same reasoning as check_and_send_alerts: a persistent
            # failure (bad credentials, a transient YouTube API error)
            # should wait for the next interval, not retry every 15
            # minutes until it happens to succeed.
            try:
                await post_short_now(db)
            except NoOutliersToPost:
                logger.info("Heartbeat: Shorts upload skipped — no current outliers")
            except (ShortsAssemblyError, YouTubeNotConfigured, YouTubeUploadError):
                logger.exception("Heartbeat: Shorts upload failed")
            cfg.last_shorts_upload_at = now
            await db.commit()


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
        heartbeat,
        trigger="interval",
        minutes=HEARTBEAT_MINUTES,
        id=JOB_ID,
        max_instances=1,  # never overlap ticks
        coalesce=True,     # if we fell behind, run once, not N times
    )
    return scheduler
