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
from app.analyze import compute_baselines_and_score
from app.db import get_db
from app.discovery import discover_channels
from app.explain import backfill_explanations
from app.ingest import refresh_all, seed_channels
from app.models import AppSettings, Niche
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
            by_niche[entry["niche"]] = await seed_channels(db, yt, entry["channels"], entry["niche"])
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
    niches = (await db.execute(select(Niche).where(Niche.active.is_(True)))).scalars().all()
    yt = YouTubeClient()
    try:
        reports = [await discover_channels(db, yt, n, cfg) for n in niches]
        return {"niches": reports, "quota_used": yt.quota_used}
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
