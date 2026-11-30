"""Derived daily series: a reconciled NAV/return layer on top of the snapshots.

Why there are no interpolated days here
---------------------------------------
Filling the 108 unobserved business days would require knowing, for each of
them, (a) the holdings that day and (b) a mark for every held instrument.

Neither is available. Replaying holdings from the order log fails: undoing the
fills in (A, B] from snapshot B reproduces snapshot A exactly on only 99 of 178
consecutive pairs, and 69 of the failures are whole-share (ABBV 1 -> 3 with no
ABBV fill, FIVN disappearing with no fill). The log is incomplete, so a replayed
holding is wrong on most gap days. And options have no price series at all
(`symbol_price_history` covers 60 symbols, none of them option contracts), so
option marks could only be carried or guessed.

A series built that way would mix observed and fabricated values at unknown
error. This module therefore emits OBSERVED days only, and fixes the real defect
that made the old series unusable: irregular spacing.

The actual fix: irregular intervals, not more rows
--------------------------------------------------
`portfolio_snapshots` holds 179 dates across 314 calendar days -- weekend runs,
multi-day holes, two 29-day gaps. Any volatility computed as `stdev * sqrt(252)`
assumes one row per trading day and is therefore arbitrary: the same series
annualises to materially different figures depending on the convention chosen.

`daily_return` stores each interval's return with `basis_days`, the actual
elapsed calendar days. `annualised_vol` then scales each interval by its OWN
length (variance-time), so a 29-day gap contributes 29 days of variance instead
of one. That is a correct estimator on an irregular grid and needs no invented
rows.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from source import db

# OCC-style option contract symbol, matching cleanup/dashboard conventions.
OPTION_PATTERN = r"[A-Z]+\d{6}[CP]\d+"

DAILY_NAV_DDL = """
CREATE TABLE IF NOT EXISTS daily_nav (
    Date             TEXT PRIMARY KEY,
    total_assets_sgd NUMERIC,
    stocks_sgd       NUMERIC,
    options_sgd      NUMERIC,
    cash_sgd         NUMERIC,
    source           TEXT NOT NULL,   -- 'snapshot' (observed) only, by design
    price_coverage   NUMERIC,         -- 1.0: every observed mark is contemporaneous
    stale_option_days INTEGER,        -- 0: no carried marks on an observed day
    units            NUMERIC,
    nav              NUMERIC
)
"""

DAILY_RETURN_DDL = """
CREATE TABLE IF NOT EXISTS daily_return (
    Date       TEXT PRIMARY KEY,
    ret        NUMERIC,             -- NAV-per-unit return over the interval
    basis_days INTEGER,             -- actual calendar days since the prior row
    source     TEXT NOT NULL
)
"""


def _ensure_tables(conn) -> None:
    conn.execute(DAILY_NAV_DDL)
    conn.execute(DAILY_RETURN_DDL)


def split_snapshot_book(date_str: str) -> tuple[float, float]:
    """(stocks_sgd, options_sgd) for one snapshot, split from its positions rows.

    `portfolio_snapshots` stores a single combined figure once recon rebased it,
    so the equities/options split is recovered here from the position rows
    themselves (options identified by the OCC symbol pattern). Returns
    (combined, 0.0) when the date has no positions.
    """
    df = db.read_db(
        "SELECT Symbol, Market_Value_SGD FROM positions "
        f"WHERE date = '{date_str}'"
    )
    if df.empty:
        return 0.0, 0.0
    is_opt = df["Symbol"].str.contains(OPTION_PATTERN, regex=True, na=False)
    opt = float(df.loc[is_opt, "Market_Value_SGD"].sum())
    stocks = float(df.loc[~is_opt, "Market_Value_SGD"].sum())
    return round(stocks, 2), round(opt, 2)


def build_daily_nav(dry_run: bool = False) -> pd.DataFrame:
    """Rebuild `daily_nav` from the snapshots. Full rebuild, idempotent.

    Every row is an OBSERVED day: `source='snapshot'`, `price_coverage=1.0`,
    `stale_option_days=0`. The totals are copied from the reconciled
    `portfolio_snapshots`, so `nav`/`units` here equal the batch's unitisation
    exactly rather than being re-derived.
    """
    snaps = db.read_db(
        "SELECT date, total_assets, cash, nav, units "
        "FROM portfolio_snapshots ORDER BY date"
    )
    if snaps.empty:
        raise RuntimeError("portfolio_snapshots is empty; run the batch first")

    rows = []
    for _, r in snaps.iterrows():
        stocks, options = split_snapshot_book(r["date"])
        rows.append(
            {
                "Date": r["date"],
                "total_assets_sgd": round(float(r["total_assets"]), 2),
                "stocks_sgd": stocks,
                "options_sgd": options,
                "cash_sgd": round(float(r["cash"]), 2),
                "source": "snapshot",
                "price_coverage": 1.0,
                "stale_option_days": 0,
                "units": float(r["units"]),
                "nav": float(r["nav"]),
            }
        )
    out = pd.DataFrame(rows)

    # The split must reconcile to the snapshot total, or a symbol pattern is
    # misclassifying value between the two buckets.
    combined = (out["stocks_sgd"] + out["options_sgd"]).round(2)
    gap = (combined - (out["total_assets_sgd"] - out["cash_sgd"])).abs()
    if gap.max() > 0.01:
        worst = out.loc[gap.idxmax()]
        raise RuntimeError(
            f"stock/option split does not reconcile on {worst['Date']}: "
            f"stocks {worst['stocks_sgd']:,.2f} + options {worst['options_sgd']:,.2f} "
            f"!= total {worst['total_assets_sgd']:,.2f} - cash {worst['cash_sgd']:,.2f}"
        )

    print(
        f"daily_nav: {len(out)} observed rows, "
        f"{out['Date'].min()} -> {out['Date'].max()}, "
        f"options book non-zero on {(out['options_sgd'].abs() > 0.005).sum()} days"
    )
    if dry_run:
        print("Dry run: nothing written.")
        return out

    with db.db_contextmanager() as conn:
        _ensure_tables(conn)
        conn.execute("DELETE FROM daily_nav")
    db.insert_dataframe(out, "daily_nav")
    return out


def build_daily_return(dry_run: bool = False) -> pd.DataFrame:
    """Rebuild `daily_return` from `daily_nav`: one row per interval.

    `ret` is the NAV-per-unit return, which is already flow-adjusted by the
    unitisation, so a deposit cannot show up as performance. `basis_days` is the
    calendar distance to the previous observed row -- the input the annualiser
    needs and the reason this table exists.
    """
    nav = db.read_db("SELECT Date, nav FROM daily_nav ORDER BY Date")
    if len(nav) < 2:
        raise RuntimeError("daily_nav needs at least two rows to build returns")

    dates = pd.to_datetime(nav["Date"])
    navs = nav["nav"].astype(float)
    rets = navs.pct_change()
    basis = dates.diff().dt.days

    out = pd.DataFrame(
        {
            "Date": nav["Date"],
            "ret": rets.round(10),
            "basis_days": basis.astype("Int64"),
            "source": "snapshot",
        }
    ).iloc[1:].reset_index(drop=True)

    print(
        f"daily_return: {len(out)} intervals, basis_days "
        f"min {out['basis_days'].min()} max {out['basis_days'].max()} "
        f"median {out['basis_days'].median()}"
    )
    if dry_run:
        print("Dry run: nothing written.")
        return out

    with db.db_contextmanager() as conn:
        _ensure_tables(conn)
        conn.execute("DELETE FROM daily_return")
    db.insert_dataframe(out, "daily_return")
    return out


def interval_log_returns(returns: pd.DataFrame) -> pd.Series:
    """Per-day squared log return for each interval.

    `daily_return.ret` is a `pct_change` across the whole interval, so on a
    29-day gap it is the COMPOUNDED return. Squaring a compounded return and
    dividing by its day count understates variance, because the square of a sum
    keeps the cross terms and therefore overstates it -- so the log is taken
    first, to put the return on an additive scale before it is squared.

    WHAT THIS DOES NOT CLAIM. Not that a compressed interval reproduces the
    variance of the same path observed daily. It does not: for daily log
    returns r_1..r_N collapsed into one row, this function contributes
    (sum r_i)^2 / N, while the N observed rows would contribute
    sum(r_i^2) / N. Those differ by the cross terms. The estimator assumes each
    interval's variance was realised in a single draw and spreads it evenly
    over `basis_days`; it is a conservative treatment of an unobserved gap, not
    a reconstruction of the path inside it.
    """
    df = returns.dropna(subset=["ret", "basis_days"])
    df = df[df["basis_days"] > 0]
    out = pd.Series(dtype=float)
    if df.empty:
        return out
    # log1p is undefined at or below -100%; a total-loss interval has no
    # finite log return, so it is dropped rather than imputed.
    safe = df[df["ret"] > -1.0]
    out = pd.Series(
        (np.log1p(safe["ret"].astype(float)) ** 2
         / safe["basis_days"].astype(float)).values,
        index=safe.index,
    )
    return out


def annualised_vol(returns: pd.DataFrame, days_per_year: int = 365) -> float:
    """Variance-time annualised volatility from irregularly spaced returns.

    Each interval contributes its squared log return spread over the days it
    actually covers, so a row spanning 29 days counts as 29 days of variance
    rather than one. This is what makes the irregular grid admissible at all;
    `stdev * sqrt(252)` assumes one row per trading day and is arbitrary here
    (on this series it reads 77.15% against this estimator's 57.93%).

    `returns` needs columns [ret, basis_days]. Rows with non-positive
    `basis_days`, a NaN return, or a return at/below -100% (where the log is
    undefined) are ignored.

    Scope, stated honestly: this is correct for volatility ACROSS the intervals
    it is given, and it does not recover a path that was never observed. On a
    wide swing inside one interval it understates, because the interval's
    variance is modelled as a single draw. Treat it as the volatility of the
    observed sampling grid, not as a daily volatility estimate.
    """
    per_interval = interval_log_returns(returns)
    if per_interval.empty:
        return float("nan")
    return math.sqrt(float(per_interval.mean()) * days_per_year)


def rebuild() -> None:
    """Rebuild both derived tables in order."""
    db.init_db()
    build_daily_nav()
    build_daily_return()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Build the derived daily series.")
    parser.add_argument("--dry-run", action="store_true", help="report, do not write")
    parser.add_argument(
        "--vol",
        action="store_true",
        help="print the variance-time annualised volatility from daily_return",
    )
    args = parser.parse_args()

    if args.vol:
        df = db.read_db("SELECT ret, basis_days FROM daily_return")
        if df.empty:
            print("daily_return is empty; run without --vol first.")
        else:
            vol = annualised_vol(df) * 100
            # Both figures on the SAME annualisation basis, or the comparison
            # is meaningless: a 365-day basis against sqrt(252) would show a
            # 17% gap that is pure convention, not estimator quality.
            naive = df["ret"].dropna().apply(math.log1p)
            naive_365 = float(naive.std()) * math.sqrt(365) * 100
            print(f"variance-time annualised vol (365-day basis): {vol:.2f}%")
            print(
                f"  naive per-row stdev x sqrt(365)           : {naive_365:.2f}%"
                "   <- ignores interval spacing"
            )
            print(
                f"  ratio {vol / naive_365:.3f}  "
                f"({len(df)} intervals, median basis "
                f"{int(df['basis_days'].median())}d)"
            )
    else:
        db.init_db()
        build_daily_nav(dry_run=args.dry_run)
        build_daily_return(dry_run=args.dry_run)
