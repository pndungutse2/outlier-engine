"""Baseline computation + outlier scoring — the write path.

Ties the pure statistics in app.scoring to the database. For each channel and
each format class (long-form vs Short), we:

  1. Build a baseline pool = the latest view count of every video published in a
     trailing window AND old enough that views have settled (excludes brand-new
     uploads that would drag the median down).
  2. compute_baseline() over that pool; skip the group if it's too small.
  3. Persist the ChannelBaseline (stored, not recomputed on read — every score
     stays auditable: score X was computed against baseline Y at time Z).
  4. Score every recent video in the group against that baseline and persist an
     OutlierScore row per video.

Baselines and scores are append-only: each run adds rows. The /outliers read
returns only the latest score per video (see app.api).
"""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ChannelBaseline, OutlierScore, StatSnapshot, Video
from app.scoring import compute_baseline, score_video

logger = logging.getLogger("uvicorn.error")

METHOD = "median_ratio_v1"

# Windowing defaults (days). Persisted on each baseline row for auditability.
BASELINE_WINDOW_DAYS = 90   # only videos published within this trailing window join the pool
BASELINE_MIN_AGE_DAYS = 7   # ...and old enough for views to have settled
SCORE_WINDOW_DAYS = 30      # score videos published within this trailing window


async def _latest_view_per_video(db: AsyncSession) -> list:
    """(video_id, channel_id, is_short, published_at, view_count) for each video,
    using only that video's most recent snapshot. Postgres DISTINCT ON."""
    latest = (
        select(StatSnapshot.video_id, StatSnapshot.view_count)
        .distinct(StatSnapshot.video_id)
        .order_by(StatSnapshot.video_id, StatSnapshot.captured_at.desc())
        .subquery()
    )
    stmt = select(
        Video.id,
        Video.channel_id,
        Video.is_short,
        Video.published_at,
        latest.c.view_count,
    ).join(latest, latest.c.video_id == Video.id)
    return (await db.execute(stmt)).all()


async def compute_baselines_and_score(db: AsyncSession, now: datetime | None = None) -> dict:
    """Recompute baselines for every (channel, format) group and rescore recent videos.

    Returns a small report: baselines computed, videos scored, outliers flagged.
    """
    now = now or datetime.now(UTC)
    baseline_floor = now - timedelta(days=BASELINE_WINDOW_DAYS)
    maturity_cutoff = now - timedelta(days=BASELINE_MIN_AGE_DAYS)
    score_floor = now - timedelta(days=SCORE_WINDOW_DAYS)
    window_params = {
        "baseline_window_days": BASELINE_WINDOW_DAYS,
        "baseline_min_age_days": BASELINE_MIN_AGE_DAYS,
        "score_window_days": SCORE_WINDOW_DAYS,
    }

    # Group every video (with its latest view count) by (channel, is_short).
    groups: dict[tuple[str, bool], list] = {}
    for row in await _latest_view_per_video(db):
        groups.setdefault((row.channel_id, row.is_short), []).append(row)

    baselines_computed = videos_scored = outliers_flagged = 0

    for (channel_id, is_short), rows in groups.items():
        pool = [r.view_count for r in rows if baseline_floor <= r.published_at <= maturity_cutoff]
        baseline = compute_baseline(pool)
        if baseline is None:
            continue  # too few mature videos to trust a baseline for this group

        baseline_row = ChannelBaseline(
            channel_id=channel_id,
            is_short=is_short,
            median_views=baseline.median,
            mad_views=baseline.mad,
            sample_size=baseline.sample_size,
            window_params=window_params,
        )
        db.add(baseline_row)
        await db.flush()  # populate baseline_row.id for the FK below
        baselines_computed += 1

        for r in rows:
            if r.published_at < score_floor:
                continue  # only score recent videos
            result = score_video(r.view_count, baseline)
            db.add(
                OutlierScore(
                    video_id=r.id,
                    baseline_id=baseline_row.id,
                    score=result.score,
                    is_outlier=result.is_outlier,
                    method=METHOD,
                )
            )
            videos_scored += 1
            outliers_flagged += int(result.is_outlier)

    await db.commit()
    report = {
        "baselines_computed": baselines_computed,
        "videos_scored": videos_scored,
        "outliers_flagged": outliers_flagged,
    }
    logger.info("Scoring complete: %s", report)
    return report
