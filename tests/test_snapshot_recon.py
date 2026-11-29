"""Tests for the snapshot rebase and the NAV/unit replay in source/recon.py.

Pure logic: no database, no network. `replay_chain` takes the cash-flow lookup
as a callable, so the recurrence can be exercised directly.
"""
import pytest

from source import recon


def test_first_date_seeds_units_at_the_opening_nav():
    navs, units = recon.replay_chain(["2026-01-01"], [50_000.0], lambda a, b: 0.0)
    assert navs == [50.0]
    assert units == [1000.0]


def test_no_cash_flow_leaves_units_flat_and_nav_tracks_total():
    navs, units = recon.replay_chain(
        ["2026-01-01", "2026-01-02", "2026-01-03"],
        [50_000.0, 55_000.0, 45_000.0],
        lambda a, b: 0.0,
    )
    assert units == [1000.0, 1000.0, 1000.0]
    assert navs == [pytest.approx(50.0), pytest.approx(55.0), pytest.approx(45.0)]


def test_a_deposit_adds_units_without_moving_nav():
    """The whole point of unitisation: the deposit must not flatter the return."""
    flows = {("2026-01-01", "2026-01-02"): 10_000.0}
    navs, units = recon.replay_chain(
        ["2026-01-01", "2026-01-02"],
        [50_000.0, 60_000.0],
        lambda a, b: flows.get((a, b), 0.0),
    )
    assert navs[1] == pytest.approx(50.0)          # NAV unchanged
    assert units[1] == pytest.approx(1200.0)       # 200 new units at NAV 50


def test_a_withdrawal_removes_units_without_moving_nav():
    flows = {("2026-01-01", "2026-01-02"): -5_000.0}
    navs, units = recon.replay_chain(
        ["2026-01-01", "2026-01-02"],
        [50_000.0] + [45_000.0],
        lambda a, b: flows.get((a, b), 0.0),
    )
    assert navs[1] == pytest.approx(50.0)
    assert units[1] == pytest.approx(900.0)


def test_cash_flow_is_looked_up_between_consecutive_dates_only():
    seen = []

    def net_cf(a, b):
        seen.append((a, b))
        return 0.0

    recon.replay_chain(["d1", "d2", "d3"], [1.0, 1.0, 1.0], net_cf)
    assert seen == [("d1", "d2"), ("d2", "d3")]


def test_length_mismatch_is_rejected():
    with pytest.raises(ValueError, match="length mismatch"):
        recon.replay_chain(["d1", "d2"], [1.0], lambda a, b: 0.0)


def test_replay_is_deterministic_and_order_preserving():
    dates = ["d1", "d2", "d3", "d4"]
    totals = [100.0, 110.0, 99.0, 120.0]
    flows = {("d2", "d3"): 7.0, ("d3", "d4"): -3.0}
    a = recon.replay_chain(dates, totals, lambda x, y: flows.get((x, y), 0.0))
    b = recon.replay_chain(dates, totals, lambda x, y: flows.get((x, y), 0.0))
    assert a == b
    assert len(a[0]) == 4


def test_swapping_stored_and_derived_totals_changes_nav_as_expected():
    """A rebase that raises the opening total must raise the opening NAV, and
    the ratio of first to last NAV is what TWR reports."""
    dates = ["d1", "d2"]
    old_nav, _ = recon.replay_chain(dates, [50_000.0, 40_000.0], lambda a, b: 0.0)
    new_nav, _ = recon.replay_chain(dates, [51_000.0, 40_000.0], lambda a, b: 0.0)
    assert new_nav[0] > old_nav[0]
    assert new_nav[1] == pytest.approx(old_nav[1])
