"""Product read endpoints. Milestone 1 ships GET /outliers (demo #1)."""

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.db import get_db
from app.models import Channel, OutlierScore, Video

router = APIRouter(tags=["outliers"])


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
