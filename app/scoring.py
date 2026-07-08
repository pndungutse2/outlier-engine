"""Outlier scoring — YOURS TO IMPLEMENT (Days 4-5).

This is the core of the product and the interview story: baseline-relative
anomaly detection using robust statistics. The functions below are specified
by the tests in tests/test_scoring.py — implement until they pass.
(They're marked xfail-on-NotImplementedError, so CI stays green while you work,
but a *wrong* implementation will fail loudly.)

Spec:

compute_baseline(views)
    - Input: latest view counts for a channel's baseline pool
      (same is_short class, published in trailing window, mature enough).
    - Returns None if len(views) < MIN_SAMPLE_SIZE — no baseline, no verdict.
    - median: statistics.median of the pool.
    - mad: median absolute deviation = median(|x - median| for x in pool).
      Robust to the channel's one prior mega-hit, unlike mean/std.

score_video(view_count, baseline)
    - score = view_count / baseline.median  (guard: if median == 0, score
      against max(median, 1.0) so brand-new channels don't divide by zero).
    - is_outlier = score >= OUTLIER_THRESHOLD.

Velocity extension (v1.1, method="velocity_v1"): score views-per-day instead of
raw views. Because it age-normalizes, a young breakout that hasn't accumulated
absolute views yet can still flag — which the raw-views method (median_ratio_v1)
structurally cannot do for recent uploads. Both methods reuse the same
compute_baseline/score_video ratio math; only the metric fed in differs (raw
views vs views_per_day).
"""

import statistics
from dataclasses import dataclass

MIN_SAMPLE_SIZE = 8
OUTLIER_THRESHOLD = 5.0

# Floor for velocity age: a video hours old shouldn't report an explosive
# views/day. Treat anything younger than this as this many days old.
MIN_VELOCITY_AGE_DAYS = 1.0


@dataclass(frozen=True)
class BaselineStats:
    median: float
    mad: float
    sample_size: int


@dataclass(frozen=True)
class ScoreResult:
    score: float
    is_outlier: bool


def compute_baseline(values: list[float]) -> BaselineStats | None:
    """Robust central tendency + spread for a channel's baseline pool.

    Metric-agnostic: pass raw views for median_ratio_v1, or views-per-day for
    velocity_v1. Returns None when the pool is too small to trust — no baseline,
    no verdict. Uses median + MAD (not mean/std) so a single prior mega-hit
    doesn't inflate the baseline and mask the next breakout.
    """
    if len(values) < MIN_SAMPLE_SIZE:
        return None
    median = statistics.median(values)
    mad = statistics.median([abs(x - median) for x in values])
    return BaselineStats(median=median, mad=mad, sample_size=len(values))


def score_video(value: float, baseline: BaselineStats) -> ScoreResult:
    """How far above the channel's own baseline this video sits.

    score = value / median, flooring the denominator at 1.0 so a zero baseline
    (brand-new channel) can't divide by zero. `value` is raw views for
    median_ratio_v1 or views-per-day for velocity_v1.
    """
    denominator = max(baseline.median, 1.0)
    score = value / denominator
    return ScoreResult(score=score, is_outlier=score >= OUTLIER_THRESHOLD)


def views_per_day(view_count: int, age_days: float) -> float:
    """Average velocity since publish. Floors age at MIN_VELOCITY_AGE_DAYS so a
    video only hours old doesn't report a wildly inflated rate."""
    return view_count / max(age_days, MIN_VELOCITY_AGE_DAYS)
