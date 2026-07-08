"""Spec tests for app.scoring — the Days 4-5 build.

These are the executable specification for compute_baseline/score_video. While
scoring.py raises NotImplementedError they report as XFAIL, so CI stays green
while you work. Implement the two functions correctly and all seven flip to
XPASS — that's your "done" signal:

    uv run pytest tests/test_scoring.py -v   # expect 7 XPASS when finished

A *wrong* implementation raises AssertionError (not NotImplementedError), which
the xfail marker does NOT swallow — so a broken scorer fails loudly instead of
hiding as an expected failure.
"""

import pytest

from app.scoring import (
    MIN_SAMPLE_SIZE,
    MIN_VELOCITY_AGE_DAYS,
    OUTLIER_THRESHOLD,
    BaselineStats,
    compute_baseline,
    score_video,
    views_per_day,
)

# xfail while the function is a stub; unexpected failures (AssertionError) still surface.
spec = pytest.mark.xfail(
    raises=NotImplementedError, reason="scoring.py stub — implement in Days 4-5"
)


# --- compute_baseline -------------------------------------------------------


@spec
def test_baseline_returns_none_below_min_sample():
    """Too few videos in the pool => no baseline, no verdict."""
    views = [100] * (MIN_SAMPLE_SIZE - 1)
    assert compute_baseline(views) is None


@spec
def test_baseline_median_and_mad_are_correct():
    """median = statistics.median; mad = median of absolute deviations."""
    # pool of 8 (== MIN_SAMPLE_SIZE): 1..8
    #   median = (4+5)/2 = 4.5
    #   abs deviations sorted = [0.5,0.5,1.5,1.5,2.5,2.5,3.5,3.5] -> median = 2.0
    result = compute_baseline([1, 2, 3, 4, 5, 6, 7, 8])
    assert result is not None
    assert result.median == pytest.approx(4.5)
    assert result.mad == pytest.approx(2.0)


@spec
def test_baseline_sample_size_matches_pool():
    result = compute_baseline(list(range(1, MIN_SAMPLE_SIZE + 1)))
    assert result is not None
    assert result.sample_size == MIN_SAMPLE_SIZE


@spec
def test_baseline_is_robust_to_a_single_mega_hit():
    """One viral outlier must not drag the median/MAD the way a mean/std would."""
    steady = [100] * (MIN_SAMPLE_SIZE - 1)
    with_hit = steady + [10_000_000]
    result = compute_baseline(with_hit)
    assert result is not None
    # median of eight values, seven of which are 100, is still 100.
    assert result.median == pytest.approx(100.0)


# --- score_video ------------------------------------------------------------


@spec
def test_score_is_ratio_of_views_to_median():
    baseline = BaselineStats(median=100.0, mad=20.0, sample_size=12)
    assert score_video(250, baseline).score == pytest.approx(2.5)


@spec
def test_outlier_flag_respects_threshold():
    baseline = BaselineStats(median=100.0, mad=20.0, sample_size=12)
    at_threshold = int(OUTLIER_THRESHOLD * baseline.median)  # score == threshold
    assert score_video(at_threshold, baseline).is_outlier is True
    assert score_video(at_threshold - int(baseline.median), baseline).is_outlier is False


@spec
def test_zero_median_does_not_divide_by_zero():
    """Brand-new channel with a zero-view baseline: guard against ZeroDivisionError."""
    baseline = BaselineStats(median=0.0, mad=0.0, sample_size=10)
    result = score_video(3, baseline)  # scored against max(median, 1.0) == 1.0
    assert result.score == pytest.approx(3.0)


# --- views_per_day (velocity_v1) --------------------------------------------


@spec
def test_views_per_day_is_views_over_age():
    assert views_per_day(1000, 10.0) == pytest.approx(100.0)


@spec
def test_views_per_day_floors_young_age():
    """A video only hours old must not report an explosive views/day: age is
    floored at MIN_VELOCITY_AGE_DAYS so the denominator can't go tiny."""
    fresh = views_per_day(1000, 0.1)
    assert fresh == pytest.approx(1000 / MIN_VELOCITY_AGE_DAYS)
    # never larger than dividing by the floor
    assert fresh <= 1000 / MIN_VELOCITY_AGE_DAYS + 1e-9
