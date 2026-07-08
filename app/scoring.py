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

Suggested v1.1 extension (after tests pass): modified z-score
    0.6745 * (x - median) / mad   — store under method="modified_z_v1"
    and compare which flags better against your eyeball judgment of the niche.
"""

import statistics
from dataclasses import dataclass

MIN_SAMPLE_SIZE = 8
OUTLIER_THRESHOLD = 5.0


@dataclass(frozen=True)
class BaselineStats:
    median: float
    mad: float
    sample_size: int


@dataclass(frozen=True)
class ScoreResult:
    score: float
    is_outlier: bool


def compute_baseline(views: list[int]) -> BaselineStats | None:
    """Robust central tendency + spread for a channel's baseline pool.

    Returns None when the pool is too small to trust — no baseline, no verdict.
    Uses median + MAD (not mean/std) so a single prior mega-hit doesn't inflate
    the baseline and mask the next breakout.
    """
    if len(views) < MIN_SAMPLE_SIZE:
        return None
    median = statistics.median(views)
    mad = statistics.median([abs(x - median) for x in views])
    return BaselineStats(median=median, mad=mad, sample_size=len(views))


def score_video(view_count: int, baseline: BaselineStats) -> ScoreResult:
    """How far above the channel's own baseline this video sits.

    score = views / median, flooring the denominator at 1.0 so a zero-view
    baseline (brand-new channel) can't divide by zero.
    """
    denominator = max(baseline.median, 1.0)
    score = view_count / denominator
    return ScoreResult(score=score, is_outlier=score >= OUTLIER_THRESHOLD)
