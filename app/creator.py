"""Roadmap M6 — System 4, Creator Intelligence: per-channel posting
cadence and format mix. Buildable entirely from Video.published_at and
Video.is_short, already collected by every refresh — no new ingestion,
just a new read over data already there."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Video

CADENCE_RECENT_DAYS = 30
CADENCE_PRIOR_DAYS = 30  # the 30 days before the recent window, for a before/after comparison

# A day or less of drift either way is normal week-to-week jitter in
# upload timing, not a real cadence change.
CADENCE_TREND_THRESHOLD_DAYS = 1.0


def _window_stats(published: list[datetime], is_short_flags: list[bool]) -> dict:
    n = len(published)
    if n == 0:
        return {"video_count": 0, "avg_days_between": None, "shorts_pct": None}
    span_days = (published[-1] - published[0]).total_seconds() / 86400
    avg_days_between = (span_days / (n - 1)) if n > 1 else None
    shorts_pct = round(100 * sum(is_short_flags) / n)
    return {"video_count": n, "avg_days_between": avg_days_between, "shorts_pct": shorts_pct}


async def channel_cadence(db: AsyncSession, channel_id: str) -> dict:
    """Posting frequency (avg days between uploads) over the trailing 30
    days, compared to the 30 days before that, to say whether the channel
    is speeding up, slowing down, or steady — plus a Shorts-vs-long-form
    format-mix split for the same two windows, since a cadence change and
    a format shift often move together (a channel leaning into Shorts
    usually posts more often, not because it suddenly got more
    prolific)."""
    now = datetime.now(UTC)
    recent_start = now - timedelta(days=CADENCE_RECENT_DAYS)
    prior_start = recent_start - timedelta(days=CADENCE_PRIOR_DAYS)

    rows = (
        await db.execute(
            select(Video.published_at, Video.is_short)
            .where(Video.channel_id == channel_id, Video.published_at >= prior_start)
            .order_by(Video.published_at)
        )
    ).all()

    recent = [(p, s) for p, s in rows if p >= recent_start]
    prior = [(p, s) for p, s in rows if p < recent_start]
    recent_stats = _window_stats([p for p, _ in recent], [s for _, s in recent])
    prior_stats = _window_stats([p for p, _ in prior], [s for _, s in prior])

    trend = "not_enough_data"
    if recent_stats["avg_days_between"] is not None and prior_stats["avg_days_between"] is not None:
        delta = prior_stats["avg_days_between"] - recent_stats["avg_days_between"]
        if delta > CADENCE_TREND_THRESHOLD_DAYS:
            trend = "accelerating"
        elif delta < -CADENCE_TREND_THRESHOLD_DAYS:
            trend = "slowing"
        else:
            trend = "steady"

    return {
        "channel_id": channel_id,
        "recent": recent_stats,
        "prior": prior_stats,
        "trend": trend,
    }
