"""Product read endpoints. Milestone 1 ships GET /outliers (demo #1) and a
self-contained dashboard at GET /dashboard backed by GET /api/dashboard."""

from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.db import get_db
from app.models import Channel, ChannelBaseline, OutlierScore, StatSnapshot, Video
from app.scoring import OUTLIER_THRESHOLD

router = APIRouter(tags=["outliers"])

STATIC_DIR = Path(__file__).parent / "static"


@router.get("/outliers")
async def list_outliers(
    db: AsyncSession = Depends(get_db),
    limit: int = Query(50, ge=1, le=200),
    niche: str | None = None,
):
    """Currently flagged outliers — the latest score per video, highest first.

    Only each video's most recent score counts (scores are append-only), so a
    video that has since regressed to baseline drops off the list.
    """
    # Latest score row per video (Postgres DISTINCT ON).
    latest = (
        select(OutlierScore)
        .distinct(OutlierScore.video_id)
        .order_by(OutlierScore.video_id, OutlierScore.scored_at.desc())
        .subquery()
    )
    score = aliased(OutlierScore, latest)

    stmt = (
        select(score, Video, Channel)
        .join(Video, Video.id == score.video_id)
        .join(Channel, Channel.id == Video.channel_id)
        .where(score.is_outlier.is_(True))
        .order_by(score.score.desc())
        .limit(limit)
    )
    if niche is not None:
        stmt = stmt.where(Channel.niche == niche)

    rows = (await db.execute(stmt)).all()
    return {
        "count": len(rows),
        "outliers": [
            {
                "video_id": v.id,
                "title": v.title,
                "url": f"https://youtube.com/watch?v={v.id}",
                "channel": c.title,
                "niche": c.niche,
                "is_short": v.is_short,
                "published_at": v.published_at,
                "score": round(s.score, 2),
                "method": s.method,
                "scored_at": s.scored_at,
            }
            for s, v, c in rows
        ],
    }


@router.get("/dashboard", include_in_schema=False)
async def dashboard_page():
    """Self-contained HTML dashboard (fetches /api/dashboard client-side)."""
    return FileResponse(STATIC_DIR / "dashboard.html")


@router.get("/api/dashboard")
async def dashboard_data(db: AsyncSession = Depends(get_db)):
    """Everything the dashboard needs in one payload: headline counts, the latest
    score per video (with age + views for the scatter/leaderboard), and the latest
    baseline per channel/format."""
    now = datetime.now(UTC)

    async def _count(model) -> int:
        return (await db.execute(select(func.count()).select_from(model))).scalar_one()

    channels_n = await _count(Channel)
    videos_n = await _count(Video)
    snapshots_n = await _count(StatSnapshot)
    baselines_n = await _count(ChannelBaseline)

    # Latest score per video, joined to video, channel, and latest view count.
    latest_score = (
        select(OutlierScore)
        .distinct(OutlierScore.video_id)
        .order_by(OutlierScore.video_id, OutlierScore.scored_at.desc())
        .subquery()
    )
    score = aliased(OutlierScore, latest_score)
    latest_snap = (
        select(StatSnapshot.video_id, StatSnapshot.view_count)
        .distinct(StatSnapshot.video_id)
        .order_by(StatSnapshot.video_id, StatSnapshot.captured_at.desc())
        .subquery()
    )
    score_rows = (
        await db.execute(
            select(score, Video, Channel, latest_snap.c.view_count)
            .join(Video, Video.id == score.video_id)
            .join(Channel, Channel.id == Video.channel_id)
            .join(latest_snap, latest_snap.c.video_id == Video.id, isouter=True)
            .order_by(score.score.desc())
        )
    ).all()

    scores = [
        {
            "video_id": v.id,
            "channel_id": c.id,
            "title": v.title,
            "channel": c.title,
            "url": f"https://youtube.com/watch?v={v.id}",
            "is_short": v.is_short,
            "score": round(s.score, 3),
            "is_outlier": s.is_outlier,
            "view_count": vc,
            "age_days": max((now - v.published_at).days, 0),
            "published_at": v.published_at.isoformat(),
        }
        for s, v, c, vc in score_rows
    ]
    outliers_n = sum(1 for x in scores if x["is_outlier"])

    # Latest baseline per (channel, format).
    latest_base = (
        select(ChannelBaseline)
        .distinct(ChannelBaseline.channel_id, ChannelBaseline.is_short)
        .order_by(
            ChannelBaseline.channel_id,
            ChannelBaseline.is_short,
            ChannelBaseline.computed_at.desc(),
        )
        .subquery()
    )
    baseline = aliased(ChannelBaseline, latest_base)
    base_by_channel: dict[str, dict] = defaultdict(dict)
    for b in (await db.execute(select(baseline))).scalars().all():
        base_by_channel[b.channel_id]["short" if b.is_short else "long"] = {
            "median": b.median_views,
            "mad": b.mad_views,
            "sample_size": b.sample_size,
        }

    scored_count: dict[str, int] = defaultdict(int)
    top_score: dict[str, float] = defaultdict(float)
    for x in scores:
        scored_count[x["channel_id"]] += 1
        top_score[x["channel_id"]] = max(top_score[x["channel_id"]], x["score"])

    channel_rows = (await db.execute(select(Channel))).scalars().all()
    channels = [
        {
            "id": c.id,
            "title": c.title,
            "handle": c.handle,
            "subscriber_count": c.subscriber_count,
            "video_count": c.video_count,
            "last_refreshed_at": c.last_refreshed_at.isoformat() if c.last_refreshed_at else None,
            "baseline_long": base_by_channel[c.id].get("long"),
            "baseline_short": base_by_channel[c.id].get("short"),
            "scored": scored_count.get(c.id, 0),
            "top_score": round(top_score.get(c.id, 0.0), 2),
        }
        for c in sorted(channel_rows, key=lambda c: (c.subscriber_count or 0), reverse=True)
    ]
    last_refreshed = max(
        (c.last_refreshed_at for c in channel_rows if c.last_refreshed_at), default=None
    )

    return {
        "generated_at": now.isoformat(),
        "stats": {
            "niche": channel_rows[0].niche if channel_rows else None,
            "channels": channels_n,
            "videos": videos_n,
            "snapshots": snapshots_n,
            "baselines": baselines_n,
            "scored": len(scores),
            "outliers": outliers_n,
            "threshold": OUTLIER_THRESHOLD,
            "last_refreshed_at": last_refreshed.isoformat() if last_refreshed else None,
        },
        "channels": channels,
        "scores": scores,
    }
