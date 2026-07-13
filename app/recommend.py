"""System 5 — Recommendation Engine: turns Trend Engine (System 2) +
Knowledge Graph (System 3) + Creator Intelligence (System 4) signals into
"make this next" suggestions for a specific channel. Deliberately the
last system built (see the roadmap) — the most dependent one in the
platform, reading from Topic/TopicTrend (M3), cross-niche correlation
(M4), Video->Topic edges + channel similarity (M5), and title-pattern
mining (M7) that all had to exist first for a suggestion here to be
grounded in something real rather than generic.
"""

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models import Channel, OutlierScore, Topic, TopicTrend, Video, VideoTopic
from app.patterns import cross_niche_topics, similar_channels, title_pattern_stats

CONTENT_GAP_LIMIT = 5
COMPETITOR_MOVE_LIMIT = 5
COMPETITOR_MOVE_WINDOW_DAYS = 14

# Same floor as dashboard.html's own PATTERN_MIN_GAP — a pattern gap
# smaller than this is normal noise, not a real signal worth suggesting.
PATTERN_MIN_GAP = 0.05


def _week_start(today: date | None = None) -> date:
    """Duplicated from app/patterns.py rather than imported — same
    reasoning as patterns.py's own copy of this (originally duplicated
    from app/digest.py): two lines, not worth adding a cross-module
    dependency for."""
    today = today or datetime.now(UTC).date()
    return today - timedelta(days=today.weekday())


async def content_gap_suggestions(
    db: AsyncSession, channel_id: str, method: str = "velocity_v1", limit: int = CONTENT_GAP_LIMIT
) -> dict:
    """Roadmap M11 — Recommendation Engine v1: topics trending in this
    channel's own niche this week (TopicTrend, roadmap M3) that this
    channel hasn't covered yet (no Video->Topic edge, roadmap M5) —
    "trending in your niche, not yet covered by you." Each suggestion is
    enriched with whether the topic is also trending across other niches
    (roadmap M4, a stronger signal) and, when this channel has one, its
    own strongest title pattern (roadmap M7) as a concrete hint for how
    to cover it — the same reapplication-not-new-logic spirit as M7
    itself. "Covered" only looks at videos with a recorded Video->Topic
    edge — those only exist since M5 shipped, so an older video about the
    same topic won't be recognized as coverage yet; same
    no-retroactive-backfill limitation as every other Knowledge Graph
    feature this session."""
    channel = (
        await db.execute(select(Channel).where(Channel.id == channel_id))
    ).scalar_one_or_none()
    if channel is None:
        return {"channel_id": channel_id, "niche": None, "content_gaps": []}

    period_start = _week_start()
    trending_stmt = (
        select(Topic.term, TopicTrend.video_count)
        .join(TopicTrend, TopicTrend.topic_id == Topic.id)
        .where(
            TopicTrend.niche == channel.niche,
            TopicTrend.method == method,
            TopicTrend.period_start == period_start,
        )
        .order_by(TopicTrend.video_count.desc())
    )
    trending = (await db.execute(trending_stmt)).all()
    if not trending:
        return {"channel_id": channel_id, "niche": channel.niche, "content_gaps": []}

    covered_stmt = (
        select(Topic.term)
        .join(VideoTopic, VideoTopic.topic_id == Topic.id)
        .join(Video, Video.id == VideoTopic.video_id)
        .where(Video.channel_id == channel_id)
        .distinct()
    )
    covered_terms = set((await db.execute(covered_stmt)).scalars().all())

    gaps = [(term, count) for term, count in trending if term not in covered_terms][:limit]
    if not gaps:
        return {"channel_id": channel_id, "niche": channel.niche, "content_gaps": []}

    cross = await cross_niche_topics(db, method=method, min_niches=2, limit=50)
    cross_by_term = {c["term"]: c for c in cross}

    pattern_hint = None
    title_data = await title_pattern_stats(db, method, channel_id=channel_id)
    if title_data["sample_size"] and title_data["outlier_count"]:
        significant = [
            {**p, "gap": p["breakout_rate"] - p["baseline_rate"]} for p in title_data["patterns"]
        ]
        significant = [p for p in significant if abs(p["gap"]) >= PATTERN_MIN_GAP and p["gap"] > 0]
        if significant:
            significant.sort(key=lambda p: p["gap"], reverse=True)
            pattern_hint = significant[0]["label"]

    content_gaps = [
        {
            "term": term,
            "niche_video_count": count,
            "trending_across_niches": cross_by_term.get(term),
            "pattern_hint": pattern_hint,
        }
        for term, count in gaps
    ]
    return {"channel_id": channel_id, "niche": channel.niche, "content_gaps": content_gaps}


async def competitor_move_alerts(
    db: AsyncSession,
    channel_id: str,
    method: str = "velocity_v1",
    limit: int = COMPETITOR_MOVE_LIMIT,
) -> list[dict]:
    """Roadmap M12 — Recommendation Engine v2: recent real breakouts
    (is_outlier=True) on channels similar to this one (roadmap M5's
    similar_channels) — "a channel like yours just broke out." Pulls a
    few more similar-channel candidates than the final limit, since not
    every similar channel will have a recent breakout to report."""
    similar = await similar_channels(db, channel_id, limit=10)
    similar_ids = [s["id"] for s in similar]
    if not similar_ids:
        return []
    title_by_id = {s["id"]: s["title"] for s in similar}

    cutoff = datetime.now(UTC) - timedelta(days=COMPETITOR_MOVE_WINDOW_DAYS)
    latest = (
        select(OutlierScore)
        .distinct(OutlierScore.video_id)
        .where(OutlierScore.method == method, OutlierScore.is_outlier.is_(True))
        .order_by(OutlierScore.video_id, OutlierScore.scored_at.desc())
        .subquery()
    )
    score = aliased(OutlierScore, latest)
    stmt = (
        select(Video, score.score, score.scored_at)
        .join(score, score.video_id == Video.id)
        .where(Video.channel_id.in_(similar_ids), score.scored_at >= cutoff)
        .order_by(score.score.desc())
        .limit(limit)
    )
    rows = (await db.execute(stmt)).all()
    return [
        {
            "video_id": v.id,
            "title": v.title,
            "url": f"https://youtube.com/watch?v={v.id}",
            "channel_id": v.channel_id,
            "channel_title": title_by_id.get(v.channel_id, ""),
            "score": round(s, 2),
            "scored_at": scored_at.isoformat(),
        }
        for v, s, scored_at in rows
    ]


async def recommendations_for_channel(
    db: AsyncSession, channel_id: str, method: str = "velocity_v1"
) -> dict:
    """Combines M11 + M12 into the single payload the Channel insights
    modal's "Recommended next moves" section fetches — both read-only,
    computed on demand, no new persistence (same as M5/M6/M7/M9)."""
    gaps = await content_gap_suggestions(db, channel_id, method=method)
    moves = await competitor_move_alerts(db, channel_id, method=method)
    return {
        "channel_id": channel_id,
        "niche": gaps["niche"],
        "content_gaps": gaps["content_gaps"],
        "competitor_moves": moves,
    }
