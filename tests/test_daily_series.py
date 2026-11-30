"""Tests for the variance-time annualiser in source/derived.py.

Pure logic: no database, no network. Only `annualised_vol` and
`interval_log_returns` are exercised here, against hand-built frames.

The estimator works in LOG-return space: each interval contributes
log1p(ret)^2 / basis_days, and the annualised vol is
sqrt(mean(contributions) * days_per_year). Log returns are additive in
time, so this is exact under compounding -- a collapsed N-day row built
as the compounded product of N daily returns prices identically to the
N daily rows it replaced. These tests pin that invariance, the new
ret <= -1 guard, and the ways a naive per-row stdev breaks it.
"""
import math
import os
import sys

import pandas as pd
import pytest

# Ensure the project root is importable so `source` resolves.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from source.derived import annualised_vol, interval_log_returns

DAYS = 365


def _frame(rows):
    """A daily_return-shaped frame: columns [ret, basis_days]."""
    return pd.DataFrame(rows, columns=["ret", "basis_days"])


def test_constant_daily_log_return_annualises_to_c_sqrt_days_per_year():
    """With basis_days=1 every row contributes c^2/1, so the per-day variance
    is c^2 and the annualised vol is exactly |c|*sqrt(days_per_year). The
    simple return is expm1(c) so log1p(ret) == c with no drift from the
    log round-trip."""
    c = 0.01
    df = _frame([(math.expm1(c), 1)] * 3)
    assert annualised_vol(df, days_per_year=DAYS) == pytest.approx(
        abs(c) * math.sqrt(DAYS), abs=1e-12
    )


def test_all_daily_rows_match_log_population_stdev_estimator():
    """On an all-basis-1 frame the estimator is sqrt(mean(log1p(ret)^2)).
    When the log returns sum to zero, that mean of squares IS the population
    variance, so it equals std(ddof=0) * sqrt(days): ddof=0 is the matching
    convention because the estimator divides by n, not n-1, and assumes a
    zero mean."""
    log_rets = [0.01, -0.01, 0.02, -0.02, 0.005, -0.005, 0.015, -0.015, 0.0, 0.0]
    assert sum(log_rets) == 0.0  # zero-mean logs, so mean-of-squares == variance
    df = _frame([(math.expm1(c), 1) for c in log_rets])
    expected = df["ret"].apply(math.log1p).std(ddof=0) * math.sqrt(DAYS)
    assert annualised_vol(df, days_per_year=DAYS) == pytest.approx(
        expected, abs=1e-12
    )


def test_collapsed_mean_square_log_row_prices_exactly_like_daily_rows():
    """The key invariance, exact: N one-day rows and one N-day row whose
    log1p(ret) equals the root-sum-square of the daily log returns give the
    same vol to 1e-12 -- sum(r_i^2)/N == mean of the daily squared logs when
    the collapsed row covers exactly those N days."""
    daily_rets = [0.01] * 28 + [0.03]
    logs = [math.log1p(r) for r in daily_rets]
    daily = _frame([(r, 1) for r in daily_rets])
    collapsed = _frame([(math.expm1(math.sqrt(sum(l * l for l in logs))), 29)])

    assert annualised_vol(daily, days_per_year=DAYS) == pytest.approx(
        annualised_vol(collapsed, days_per_year=DAYS), rel=1e-12
    )


def test_naive_log_stdev_is_materially_wrong_on_collapsed_frame():
    """On the collapsed blocks the naive estimator -- log1p(ret).std(ddof=0)
    * sqrt(days) -- ignores basis_days entirely, so it reports a materially
    different (here far smaller) figure than the variance-time vol. That gap
    is why the estimator exists; the ratio below is the observed gap."""
    daily_rets = [0.01, -0.015, 0.02, -0.005] * 5  # 20 days
    logs = [math.log1p(r) for r in daily_rets]
    collapsed = _frame(
        [
            (math.expm1(math.sqrt(sum(l * l for l in logs[:10]))), 10),
            (math.expm1(math.sqrt(sum(l * l for l in logs[10:]))), 10),
        ]
    )
    vol = annualised_vol(collapsed, days_per_year=DAYS)
    naive = collapsed["ret"].apply(math.log1p).std(ddof=0) * math.sqrt(DAYS)
    # observed ratio naive / vartime for these inputs is ~0.038; the naive
    # figure treats 10 elapsed days as one and loses the within-block variance.
    assert vol > 0
    assert naive < 0.8 * vol


def test_naive_stdev_moves_with_row_count_while_vartime_does_not():
    """Folding pairs into 2-day rows changes the number of rows the naive
    estimator sees, so its answer moves (here to zero dispersion on two
    identical blocks), while the variance-time estimator -- which divides by
    the elapsed days -- is unmoved."""
    daily_rets = [0.01, -0.02, 0.01, -0.02]
    logs = [math.log1p(r) for r in daily_rets]
    daily = _frame([(r, 1) for r in daily_rets])
    collapsed = _frame([
        (math.expm1(math.sqrt(logs[0] ** 2 + logs[1] ** 2)), 2),
        (math.expm1(math.sqrt(logs[2] ** 2 + logs[3] ** 2)), 2),
    ])
    assert annualised_vol(daily, days_per_year=DAYS) == pytest.approx(
        annualised_vol(collapsed, days_per_year=DAYS), rel=1e-12
    )
    naive_daily = daily["ret"].apply(math.log1p).std(ddof=0) * math.sqrt(252)
    naive_collapsed = collapsed["ret"].apply(math.log1p).std(ddof=0) * math.sqrt(252)
    assert naive_collapsed != pytest.approx(naive_daily)


def test_single_row_returns_finite_vol():
    """One observation is enough: with basis_days=1 the per-day variance is
    just log1p(ret)^2, so the result is finite rather than nan or an error."""
    c = 0.03
    vol = annualised_vol(_frame([(math.expm1(c), 1)]), days_per_year=DAYS)
    assert math.isfinite(vol)
    assert vol == pytest.approx(c * math.sqrt(DAYS), abs=1e-12)


def test_empty_frame_returns_nan():
    df = _frame([])
    assert math.isnan(annualised_vol(df, days_per_year=DAYS))


def test_non_positive_or_nan_basis_days_rows_dropped_without_dividing_by_zero():
    """Rows with basis_days of 0, negative, or NaN carry no elapsed time, so
    they are dropped rather than dividing by zero; the survivor rows must
    price exactly as if the dirty rows were never present."""
    clean = _frame([(0.01, 1), (-0.02, 3)])
    dirty = _frame([
        (0.01, 1),
        (-0.02, 3),
        (0.50, 0),           # zero basis would be a division by zero
        (0.50, -7),          # negative basis is nonsense, not back-dated variance
        (0.50, float("nan")),
    ])
    assert annualised_vol(dirty, days_per_year=DAYS) == pytest.approx(
        annualised_vol(clean, days_per_year=DAYS), rel=1e-12
    )


def test_nan_return_rows_dropped():
    """A NaN return marks an unusable interval; it must be excluded from the
    mean of squared log returns, not treated as a zero-variance day."""
    df = _frame([(float("nan"), 1), (0.02, 1)])
    assert annualised_vol(df, days_per_year=DAYS) == pytest.approx(
        annualised_vol(_frame([(0.02, 1)]), days_per_year=DAYS), rel=1e-12
    )


def test_total_loss_rows_at_or_below_minus_one_dropped_without_raising():
    """log1p is undefined at ret = -1 and below, so a total-loss interval is
    excluded by the guard rather than crashing the estimator or leaking a
    nan into the mean; the surviving row still prices on its own."""
    df = _frame([(-1.0, 1), (-1.5, 2), (0.02, 1)])
    vol = annualised_vol(df, days_per_year=DAYS)  # must not raise
    assert math.isfinite(vol)
    assert vol == pytest.approx(
        annualised_vol(_frame([(0.02, 1)]), days_per_year=DAYS), rel=1e-12
    )


def test_changing_days_per_year_scales_by_sqrt_ratio():
    """The annualiser is a pure rescale of the per-day variance: 252 trading
    days and 365 calendar days must differ by exactly sqrt(252/365)."""
    df = _frame([(0.01, 1), (-0.02, 4), (0.005, 12)])
    vol_252 = annualised_vol(df, days_per_year=252)
    vol_365 = annualised_vol(df, days_per_year=365)
    assert vol_252 / vol_365 == pytest.approx(math.sqrt(252 / 365), rel=1e-12)


def test_frame_with_all_rows_dropped_returns_nan():
    """When every row is filtered out (non-positive basis or ret <= -1), the
    estimator returns nan rather than raising on an empty mean."""
    df = _frame([(0.01, 0), (-0.02, -3), (0.03, float("nan")), (-1.0, 1)])
    assert math.isnan(annualised_vol(df, days_per_year=DAYS))


def test_interval_log_returns_returns_squared_log_return_per_day():
    """Direct unit test of the pure function: it keeps one entry per surviving
    row (original index), each equal to log1p(ret)^2 / basis_days."""
    df = _frame([
        (0.01, 1),
        (-0.02, 4),
        (0.50, 0),           # dropped: non-positive basis
        (float("nan"), 2),   # dropped: NaN ret
        (-1.0, 3),           # dropped: log undefined at total loss
    ])
    out = interval_log_returns(df)
    assert isinstance(out, pd.Series)
    assert len(out) == 2
    assert list(out.index) == [0, 1]
    assert out.loc[0] == pytest.approx(math.log1p(0.01) ** 2 / 1, rel=1e-12)
    assert out.loc[1] == pytest.approx(math.log1p(-0.02) ** 2 / 4, rel=1e-12)


def test_interval_log_returns_on_empty_frame_returns_empty_series():
    """No survivors means an empty Series, not an exception -- the annualiser
    turns that into nan, so the guard has to hold here too."""
    out = interval_log_returns(_frame([(0.01, 0), (0.02, float("nan"))]))
    assert isinstance(out, pd.Series)
    assert out.empty
