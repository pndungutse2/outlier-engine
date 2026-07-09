"""Admin API backing /settings — manage tracked niches and runtime knobs
(scheduler timing, discovery thresholds) from the browser instead of editing
seeds.yaml/config.py and redeploying. Token-protected like /jobs/*.
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.discovery import discover_channels
from app.ingest import channel_values
from app.jobs import require_job_token
from app.models import AppSettings, Channel, Niche
from app.youtube import YouTubeClient

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_job_token)])


async def get_app_settings(db: AsyncSession) -> AppSettings:
    row = (await db.execute(select(AppSettings).where(AppSettings.id == 1))).scalar_one_or_none()
    if row is None:
        row = AppSettings(id=1)
        db.add(row)
        await db.commit()
        await db.refresh(row)
    return row


def _settings_dict(s: AppSettings) -> dict:
    return {c.name: getattr(s, c.name) for c in AppSettings.__table__.columns if c.name != "id"}


def _niche_dict(n: Niche, channel_count: int = 0) -> dict:
    return {
        "slug": n.slug,
        "discovery_keywords": n.discovery_keywords,
        "min_subscribers": n.min_subscribers,
        "min_videos": n.min_videos,
        "active": n.active,
        "channel_count": channel_count,
        "last_discovered_at": n.last_discovered_at.isoformat() if n.last_discovered_at else None,
    }


class SettingsIn(BaseModel):
    scheduler_enabled: bool | None = None
    refresh_interval_hours: int | None = Field(default=None, ge=1, le=168)
    discovery_enabled: bool | None = None
    discovery_interval_days: int | None = Field(default=None, ge=1, le=90)
    discovery_min_subscribers: int | None = Field(default=None, ge=0)
    discovery_min_videos: int | None = Field(default=None, ge=0)
    discovery_max_new_per_niche: int | None = Field(default=None, ge=0, le=50)
    discovery_queries_per_niche: int | None = Field(default=None, ge=0, le=10)


@router.get("/settings")
async def read_settings(db: AsyncSession = Depends(get_db)):
    return _settings_dict(await get_app_settings(db))


@router.put("/settings")
async def write_settings(body: SettingsIn, db: AsyncSession = Depends(get_db)):
    s = await get_app_settings(db)
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(s, k, v)
    s.updated_at = datetime.now(UTC)
    await db.commit()
    return _settings_dict(s)


class NicheIn(BaseModel):
    discovery_keywords: list[str] = []
    min_subscribers: int | None = Field(default=None, ge=0)
    min_videos: int | None = Field(default=None, ge=0)
    active: bool = True


@router.get("/niches")
async def list_niches(db: AsyncSession = Depends(get_db)):
    niches = (await db.execute(select(Niche))).scalars().all()
    counts = dict((await db.execute(select(Channel.niche, func.count()).group_by(Channel.niche))).all())
    return [_niche_dict(n, counts.get(n.slug, 0)) for n in niches]


@router.post("/niches/{slug}")
async def upsert_niche(slug: str, body: NicheIn, db: AsyncSession = Depends(get_db)):
    """Create or fully replace a niche's discovery config."""
    n = await db.get(Niche, slug)
    if n is None:
        n = Niche(slug=slug)
        db.add(n)
    n.discovery_keywords = body.discovery_keywords
    n.min_subscribers = body.min_subscribers
    n.min_videos = body.min_videos
    n.active = body.active
    await db.commit()
    count = (
        await db.execute(select(func.count()).select_from(Channel).where(Channel.niche == slug))
    ).scalar_one()
    return _niche_dict(n, count)


@router.delete("/niches/{slug}")
async def delete_niche(slug: str, db: AsyncSession = Depends(get_db)):
    """Removes the niche's discovery config only — already-tracked channels
    (and their videos/scores) are left alone, just no longer auto-grown."""
    n = await db.get(Niche, slug)
    if n is None:
        raise HTTPException(404, "niche not found")
    await db.delete(n)
    await db.commit()
    return {"deleted": slug}


@router.post("/niches/{slug}/discover")
async def run_niche_discovery(slug: str, db: AsyncSession = Depends(get_db)):
    n = await db.get(Niche, slug)
    if n is None:
        raise HTTPException(404, "niche not found")
    cfg = await get_app_settings(db)
    yt = YouTubeClient()
    try:
        return await discover_channels(db, yt, n, cfg)
    finally:
        await yt.close()


class AddChannelIn(BaseModel):
    handle: str
    niche: str


@router.post("/channels")
async def add_channel(body: AddChannelIn, db: AsyncSession = Depends(get_db)):
    """Manually add one channel by @handle — for known channels that discovery
    keyword search doesn't surface well."""
    yt = YouTubeClient()
    try:
        items = await yt.channels_by_handles([body.handle])
    finally:
        await yt.close()
    if not items:
        raise HTTPException(404, f"'{body.handle}' did not resolve on YouTube")
    values = channel_values(items[0], body.niche)
    stmt = pg_insert(Channel).values(**values)
    stmt = stmt.on_conflict_do_update(index_elements=[Channel.id], set_=values)
    await db.execute(stmt)
    await db.commit()
    return {"added": values["id"], "title": values["title"], "niche": body.niche}
