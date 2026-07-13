"""System 4, Creator Intelligence: per-channel posting cadence/format mix
(roadmap M6) and subscriber growth trajectory (roadmap M9). Both
buildable entirely from data already collected by every refresh —
Video.published_at/is_short for cadence, ChannelSnapshot for growth
(roadmap M2) — no new ingestion, just a new read."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Channel, ChannelSnapshot, Video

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


# Shorter windows than cadence's 30/30: ChannelSnapshot (roadmap M2) only
# started collecting this session, so a 30-day window would mostly read
# "not enough data" for a while yet. 7/7 gives a real recent-vs-prior
# comparison as soon as a few days of 6-hourly refresh snapshots exist,
# without waiting a month for the feature to say anything at all.
GROWTH_RECENT_DAYS = 7
GROWTH_PRIOR_DAYS = 7
MIN_SNAPSHOTS_PER_WINDOW = 2

# Rate comparisons, not absolute subscriber-count deltas — a 50-subscriber
# gain means something completely different for a 2,000-subscriber channel
# than a 2,000,000-subscriber one, so trend classification has to be
# relative to each channel's own scale.
GROWTH_DECLINE_THRESHOLD = -0.001  # -0.1% over the window counts as declining
GROWTH_ACCELERATION_RATIO = 1.2  # recent rate >= 20% faster than prior
GROWTH_SLOWDOWN_RATIO = 0.8  # recent rate <= 20% slower than prior


def _growth_window(points: list[tuple[datetime, int]]) -> dict | None:
    if len(points) < MIN_SNAPSHOTS_PER_WINDOW:
        return None
    start_subs, end_subs = points[0][1], points[-1][1]
    delta = end_subs - start_subs
    rate = delta / max(start_subs, 1)
    return {"start": start_subs, "end": end_subs, "delta": delta, "rate": rate}


async def channel_growth_trajectory(db: AsyncSession, channel_id: str) -> dict:
    """Roadmap M9: subscriber growth over the trailing week, compared to
    the week before, to say whether a channel's growth is accelerating,
    steady, plateauing, or declining — the same before/after comparison
    shape as channel_cadence, applied to ChannelSnapshot's subscriber
    history (roadmap M2) instead of upload timing. current_subscribers
    always comes from the live Channel row, not a snapshot, so the
    headline number is never missing even when there isn't enough
    history yet to classify a trend."""
    channel = (
        await db.execute(select(Channel).where(Channel.id == channel_id))
    ).scalar_one_or_none()
    current_subscribers = channel.subscriber_count if channel else None

    now = datetime.now(UTC)
    recent_start = now - timedelta(days=GROWTH_RECENT_DAYS)
    prior_start = recent_start - timedelta(days=GROWTH_PRIOR_DAYS)

    stmt = (
        select(ChannelSnapshot.captured_at, ChannelSnapshot.subscriber_count)
        .where(
            ChannelSnapshot.channel_id == channel_id,
            ChannelSnapshot.captured_at >= prior_start,
            ChannelSnapshot.subscriber_count.is_not(None),
        )
        .order_by(ChannelSnapshot.captured_at)
    )
    rows = (await db.execute(stmt)).all()
    recent_points = [(t, s) for t, s in rows if t >= recent_start]
    prior_points = [(t, s) for t, s in rows if t < recent_start]

    recent = _growth_window(recent_points)
    prior = _growth_window(prior_points)

    trend = "not_enough_data"
    if recent is not None:
        if recent["rate"] < GROWTH_DECLINE_THRESHOLD:
            trend = "declining"
        elif prior is not None:
            if recent["rate"] > prior["rate"] * GROWTH_ACCELERATION_RATIO and recent["rate"] > 0:
                trend = "accelerating"
            elif recent["rate"] < prior["rate"] * GROWTH_SLOWDOWN_RATIO:
                trend = "plateauing"
            else:
                trend = "steady"
        else:
            trend = "steady"

    return {
        "channel_id": channel_id,
        "current_subscribers": current_subscribers,
        "recent": recent,
        "prior": prior,
        "trend": trend,
    }
