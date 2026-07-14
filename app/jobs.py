"""Job endpoints — operator-only triggers for ingestion (HTTP Basic Auth,
see app/admin_auth.py). Simplest v1 is APScheduler in main.py's lifespan
calling ingest.refresh_all directly; these endpoints are the manual
triggers / ops levers on top of that.
"""

from pathlib import Path

import yaml
from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin_auth import require_admin
from app.alerts import check_and_send_alerts
from app.analyze import compute_baselines_and_score
from app.db import get_db
from app.discovery import discover_all_active_niches, discover_breakout_videos_all_active_niches
from app.explain import backfill_explanations
from app.ingest import refresh_all, seed_channels
from app.models import AppSettings
from app.shorts import post_short_now
from app.transcribe import backfill_transcripts
from app.youtube import YouTubeClient

router = APIRouter(prefix="/jobs", tags=["jobs"], dependencies=[Depends(require_admin)])


@router.post("/seed")
async def run_seed(db: AsyncSession = Depends(get_db)):
    cfg = yaml.safe_load(Path("seeds.yaml").read_text())
    yt = YouTubeClient()
    try:
        by_niche = {}
        for entry in cfg["niches"]:
            count = await seed_channels(db, yt, entry["channels"], entry["niche"])
            by_niche[entry["niche"]] = count
        return {"seeded": by_niche, "total": sum(by_niche.values()), "quota_used": yt.quota_used}
    finally:
        await yt.close()


@router.post("/refresh")
async def run_refresh(db: AsyncSession = Depends(get_db)):
    yt = YouTubeClient()
    try:
        return await refresh_all(db, yt)
    finally:
        await yt.close()


@router.post("/score")
async def run_score(db: AsyncSession = Depends(get_db)):
    """Recompute baselines and rescore recent videos. No YouTube quota — DB only."""
    return await compute_baselines_and_score(db)


@router.post("/discover")
async def run_discover(db: AsyncSession = Depends(get_db)):
    """Run keyword-search channel discovery for every active niche. Manual
    equivalent of what the scheduler does automatically when
    app_settings.discovery_enabled is on — see /settings."""
    cfg = (await db.execute(select(AppSettings).where(AppSettings.id == 1))).scalar_one_or_none()
    if cfg is None:
        cfg = AppSettings(id=1)
        db.add(cfg)
        await db.commit()
        await db.refresh(cfg)
    yt = YouTubeClient()
    try:
        return await discover_all_active_niches(db, yt, cfg)
    finally:
        await yt.close()


@router.post("/discover-videos")
async def run_discover_videos(db: AsyncSession = Depends(get_db)):
    """Run keyword-search video-level discovery for every active niche —
    roadmap M8, surfacing breakout videos on channels not yet tracked.
    Manual equivalent of what the scheduler does automatically when
    app_settings.video_discovery_enabled is on — see /settings."""
    cfg = (await db.execute(select(AppSettings).where(AppSettings.id == 1))).scalar_one_or_none()
    if cfg is None:
        cfg = AppSettings(id=1)
        db.add(cfg)
        await db.commit()
        await db.refresh(cfg)
    yt = YouTubeClient()
    try:
        return await discover_breakout_videos_all_active_niches(db, yt, cfg)
    finally:
        await yt.close()


@router.post("/transcribe")
async def run_transcribe(db: AsyncSession = Depends(get_db)):
    """Run the transcript-collection cascade for outlier/interest-flagged
    videos without a transcript yet. Manual equivalent of what the scheduler
    does automatically when app_settings.transcription_enabled is on — see
    /settings. No YouTube quota; may call OpenAI if OPENAI_API_KEY is set."""
    cfg = (await db.execute(select(AppSettings).where(AppSettings.id == 1))).scalar_one_or_none()
    if cfg is None:
        cfg = AppSettings(id=1)
        db.add(cfg)
        await db.commit()
        await db.refresh(cfg)
    return await backfill_transcripts(db, cfg)


@router.post("/explain")
async def run_explain(db: AsyncSession = Depends(get_db)):
    """Run the explanation-generation backfill for outlier/interest-flagged
    videos that already have a ready transcript but no answer yet. Manual
    equivalent of what the scheduler does automatically when
    app_settings.explanation_enabled is on — see /settings. Calls OpenAI."""
    cfg = (await db.execute(select(AppSettings).where(AppSettings.id == 1))).scalar_one_or_none()
    if cfg is None:
        cfg = AppSettings(id=1)
        db.add(cfg)
        await db.commit()
        await db.refresh(cfg)
    return await backfill_explanations(db, cfg)


@router.post("/check-alerts")
async def run_check_alerts(db: AsyncSession = Depends(get_db)):
    """Run the outlier-alert check for every active AlertSubscription
    (roadmap Reporting). Manual equivalent of what the scheduler does
    automatically when app_settings.alerts_enabled is on — see /settings.
    No YouTube quota; sends email via SMTP if configured."""
    return await check_and_send_alerts(db)


@router.post("/post-short")
async def run_post_short(db: AsyncSession = Depends(get_db)):
    """Assemble today's top-outlier-per-niche Short and upload it to
    YouTube. Manual equivalent of what the scheduler does automatically
    when app_settings.shorts_upload_enabled is on — see /settings. Same
    underlying app/shorts.py.post_short_now the admin UI's "Post Short to
    YouTube" button already calls."""
    return await post_short_now(db)
