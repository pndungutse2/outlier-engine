"""Job endpoints — token-protected triggers for ingestion.

Day 3 (yours): call POST /jobs/refresh from a scheduler. Simplest v1 is
APScheduler in main.py's lifespan calling ingest.refresh_all directly;
these endpoints then remain as manual triggers / ops levers.
"""

from pathlib import Path

import yaml
from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analyze import compute_baselines_and_score
from app.config import settings
from app.db import get_db
from app.discovery import discover_channels
from app.ingest import refresh_all, seed_channels
from app.models import AppSettings, Niche
from app.youtube import YouTubeClient

router = APIRouter(prefix="/jobs", tags=["jobs"])


def require_job_token(x_job_token: str = Header(default="")):
    if not settings.job_token or x_job_token != settings.job_token:
        raise HTTPException(status_code=401, detail="invalid job token")


@router.post("/seed", dependencies=[Depends(require_job_token)])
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


@router.post("/refresh", dependencies=[Depends(require_job_token)])
async def run_refresh(db: AsyncSession = Depends(get_db)):
    yt = YouTubeClient()
    try:
        return await refresh_all(db, yt)
    finally:
        await yt.close()


@router.post("/score", dependencies=[Depends(require_job_token)])
async def run_score(db: AsyncSession = Depends(get_db)):
    """Recompute baselines and rescore recent videos. No YouTube quota — DB only."""
    return await compute_baselines_and_score(db)


@router.post("/discover", dependencies=[Depends(require_job_token)])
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
