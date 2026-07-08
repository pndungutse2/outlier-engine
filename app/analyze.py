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

Two metrics run side by side, each its own baseline + score rows:
  - "views"    -> raw view count        -> method="median_ratio_v1"
  - "velocity" -> views-per-day (age-normalized) -> method="velocity_v1"
The velocity metric can flag a young breakout that raw views structurally can't.

Baselines and scores are append-only: each run adds rows. Reads take the latest
score per (video, method) — see app.api.
"""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ChannelBaseline, OutlierScore, StatSnapshot, Video
from app.scoring import compute_baseline, score_video, views_per_day

logger = logging.getLogger("uvicorn.error")

# metric -> method label stored on OutlierScore
METHODS = {"views": "median_ratio_v1", "velocity": "velocity_v1"}

# Windowing defaults (days). Persisted on each baseline row for auditability.
BASELINE_WINDOW_DAYS = 90   # only videos published within this trailing window join the pool
BASELINE_MIN_AGE_DAYS = 7   # ...and old enough for views to have settled
SCORE_WINDOW_DAYS = 30      # score videos published within this trailing window


def _age_days(published_at: datetime, now: datetime) -> float:
    return (now - published_at).total_seconds() / 86400.0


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

    # Per-video metric value for each metric (raw views vs age-normalized velocity).
    def metric_value(metric: str, r) -> float:
        if metric == "velocity":
            return views_per_day(r.view_count, _age_days(r.published_at, now))
        return r.view_count

    baselines_computed = videos_scored = 0
    outliers_by_method = {m: 0 for m in METHODS.values()}

    for (channel_id, is_short), rows in groups.items():
        mature = [r for r in rows if baseline_floor <= r.published_at <= maturity_cutoff]
        recent = [r for r in rows if r.published_at >= score_floor]
        if not recent:
            continue

        for metric, method in METHODS.items():
            pool = [metric_value(metric, r) for r in mature]
            baseline = compute_baseline(pool)
            if baseline is None:
                continue  # too few mature videos to trust this metric's baseline

            baseline_row = ChannelBaseline(
                channel_id=channel_id,
                is_short=is_short,
                metric=metric,
                median_views=baseline.median,
                mad_views=baseline.mad,
                sample_size=baseline.sample_size,
                window_params=window_params,
            )
            db.add(baseline_row)
            await db.flush()  # populate baseline_row.id for the FK below
            baselines_computed += 1

            for r in recent:
                result = score_video(metric_value(metric, r), baseline)
                db.add(
                    OutlierScore(
                        video_id=r.id,
                        baseline_id=baseline_row.id,
                        score=result.score,
                        is_outlier=result.is_outlier,
                        method=method,
                    )
                )
                videos_scored += 1
                outliers_by_method[method] += int(result.is_outlier)

    await db.commit()
    report = {
        "baselines_computed": baselines_computed,
        "videos_scored": videos_scored,
        "outliers_flagged": sum(outliers_by_method.values()),
        "outliers_by_method": outliers_by_method,
    }
    logger.info("Scoring complete: %s", report)
    return report
