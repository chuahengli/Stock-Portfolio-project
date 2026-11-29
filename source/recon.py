"""Rebuild snapshot totals and the NAV/unit chain from the stored positions.

Why this module exists
----------------------
`portfolio_snapshots.stocks`, `.options` and `.total_assets` were written by
successive versions of the FX path: the early rows carry an intraday yfinance
quote (rounded to 3 dp) while the same date's `positions` rows carry the
official dated rate (FRED DEXSIUS, 4 dp). The two disagree by a few dollars on
most dates and by a factor of 1.07 on at least one (2026-04-15, where the stored
options figure also disagrees with the date's own positions by 3,654 SGD -- that
snapshot was internally wrong, not merely rate-stale).

`SUM(positions.Market_Value_SGD)` is the only internally consistent figure: the
batch stamps every row of a snapshot at that snapshot's dated rate, so the sum
is reproducible from (value, currency, date). The snapshot totals and the whole
`nav`/`units` chain are therefore DERIVED from it here.

What is trustworthy and what is not
-----------------------------------
- `positions` (native values + `Market_Value_SGD`): trustworthy, observed once
  per date and never rewritten afterwards.
- `cash`: observed by the broker, KEPT as stored. It is not reconstructable from
  anything else in this database, and its independence is what makes it the
  honest residual for the reconciliation check rather than a tautology.
- `stocks`, `options`, `total_assets`, `nav`, `units`: recomputed here.

The chain is replayed with the same recurrence `db.calc_nav_units` uses, so a
rebuild lands exactly where a fresh batch would.
"""
from __future__ import annotations

from typing import Callable, Iterable

import pandas as pd

from source import db


def snapshot_totals() -> pd.DataFrame:
    """One row per snapshot date: stored totals beside the positions-derived ones.

    Columns: date, stocks, options, cash, total_assets, nav, units (as stored),
    then pos_sgd, new_assets, d_assets (derived) and has_positions.
    """
    snaps = db.read_db(
        "SELECT date, stocks, options, cash, total_assets, nav, units "
        "FROM portfolio_snapshots ORDER BY date"
    )
    possum = db.read_db(
        "SELECT date, ROUND(SUM(Market_Value_SGD), 2) AS pos_sgd "
        "FROM positions GROUP BY date"
    )
    df = snaps.merge(possum, on="date", how="left")
    # A snapshot with no positions rows cannot be derived; flag it and leave
    # the stored values alone rather than silently zeroing a real portfolio.
    df["has_positions"] = df["pos_sgd"].notna()
    df["pos_sgd"] = df["pos_sgd"].fillna(0.0)
    df["new_assets"] = (df["pos_sgd"] + df["cash"]).round(2)
    df["d_assets"] = (df["new_assets"] - df["total_assets"]).round(2)
    return df


def replay_chain(
    dates: Iterable[str],
    totals: Iterable[float],
    net_cf: Callable[[str, str], float],
    seed_units: float = 1000.0,
):
    """Recompute (nav, units) for a date sequence and its total-asset series.

    This is the same recurrence as `db.calc_nav_units`, lifted out so it can be
    replayed over history and unit-tested without a database:

        nav[i]   = (total[i] - net_cf(prev, date[i])) / units[i-1]
        units[i] = units[i-1] + net_cf / nav[i]

    The first date seeds `seed_units` at the opening NAV, matching the batch.
    `net_cf(after_date, up_to_date)` returns the net EXTERNAL cash flow in SGD
    in (after_date, up_to_date] -- flows on the earlier date were already
    counted in its snapshot.
    """
    dates = list(dates)
    totals = list(totals)
    if len(dates) != len(totals):
        raise ValueError(f"dates/totals length mismatch: {len(dates)} vs {len(totals)}")

    navs: list[float] = []
    unit_series: list[float] = []
    units = float(seed_units)
    prev = None
    for d, total in zip(dates, totals):
        if prev is None:
            nav = float(total) / seed_units
        else:
            flow = net_cf(prev, d)
            nav = (float(total) - flow) / units
            units = units + (flow / nav)
        navs.append(nav)
        unit_series.append(units)
        prev = d
    return navs, unit_series


def rebuild_snapshot_totals(dry_run: bool = False) -> pd.DataFrame:
    """Rebase snapshot totals onto SUM(positions.Market_Value_SGD) and replay
    the NAV/unit chain. Returns the per-date drift report.

    Cash is preserved. Every other snapshot column is derived, so this is
    idempotent: running it twice changes nothing the second time.
    """
    df = snapshot_totals()
    missing = df.loc[~df["has_positions"], "date"].tolist()
    if missing:
        raise RuntimeError(
            "snapshots with no positions rows cannot be derived: "
            f"{', '.join(missing)}"
        )

    navs, units = replay_chain(
        df["date"].tolist(), df["new_assets"].tolist(), db.net_cashflow
    )
    df["nav_new"] = [round(n, 6) for n in navs]
    df["units_new"] = [round(u, 6) for u in units]
    df["d_nav"] = (df["nav_new"] - df["nav"]).round(6)

    drift = df[df["d_assets"].abs() >= 0.02]
    print(
        f"Snapshot rebase: {len(drift)} of {len(df)} dates drift "
        f"(sum {df['d_assets'].sum():+,.2f} SGD)"
    )
    if not drift.empty:
        worst = drift.reindex(drift["d_assets"].abs().sort_values(ascending=False).index).head(5)
        for _, r in worst.iterrows():
            print(
                f"  {r['date']}: total {r['total_assets']:>10,.2f} -> "
                f"{r['new_assets']:>10,.2f}  ({r['d_assets']:+,.2f})"
            )
    print(
        f"NAV chain: {df['nav'].iloc[0]:.4f} -> {df['nav_new'].iloc[0]:.4f} first, "
        f"{df['nav'].iloc[-1]:.4f} -> {df['nav_new'].iloc[-1]:.4f} last  "
        f"(max |dnav| {df['d_nav'].abs().max():.4f})"
    )

    if dry_run:
        print("Dry run: nothing written.")
        return df

    with db.db_contextmanager() as conn:
        for _, r in df.iterrows():
            conn.execute(
                "UPDATE portfolio_snapshots "
                "SET stocks = ?, options = ?, total_assets = ?, nav = ?, units = ? "
                "WHERE date = ?",
                (
                    r["pos_sgd"],
                    0.0,
                    r["new_assets"],
                    r["nav_new"],
                    r["units_new"],
                    r["date"],
                ),
            )
    print(f"Rebased {len(df)} snapshot rows; cash preserved as observed.")
    return df


def snapshot_reconciliation(limit: int = 10) -> pd.DataFrame:
    """Per-date reconciliation of stored positions against stored snapshots.

    Returns date, pos_sgd, stocks+options, delta, and the cash bridge
    (total_assets - stocks - options - cash). A non-zero delta means a position
    row was written at a different rate than its snapshot, or a partial write.
    A non-zero bridge means a snapshot total disagrees with its own components
    (the observed-cash residual).
    """
    df = db.read_db(
        "SELECT s.date, s.stocks, s.options, s.cash, s.total_assets, "
        "       ROUND(SUM(p.Market_Value_SGD), 2) AS pos_sgd "
        "FROM portfolio_snapshots s JOIN positions p ON p.date = s.date "
        "GROUP BY s.date ORDER BY s.date"
    )
    if df.empty:
        return df
    df["stocks_options"] = (df["stocks"] + df["options"]).round(2)
    df["delta"] = (df["pos_sgd"] - df["stocks_options"]).round(2)
    df["cash_bridge"] = (
        df["total_assets"] - df["stocks_options"] - df["cash"]
    ).round(2)
    df = df[df["delta"].abs() >= 0.02]
    return df.head(limit)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Snapshot totals / NAV-chain maintenance and reconciliation."
    )
    parser.add_argument(
        "--rebuild-snapshot-totals",
        action="store_true",
        help="rebase snapshot totals onto SUM(positions.Market_Value_SGD) and "
             "replay the NAV/unit chain (cash preserved)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report the drift without writing",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="list snapshot dates whose stored totals disagree with their "
             "positions (read-only)",
    )
    args = parser.parse_args()

    if args.rebuild_snapshot_totals:
        rebuild_snapshot_totals(dry_run=args.dry_run)
    elif args.check:
        bad = snapshot_reconciliation()
        if bad.empty:
            print("Snapshot reconciliation OK: every date's stored totals match "
                  "its positions.")
        else:
            print(f"{len(bad)} date(s) disagree:\n")
            print(bad.to_string(index=False))
    else:
        parser.print_help()
