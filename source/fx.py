"""Dated FX rate layer: FRED DEXSIUS history + per-date rate lookup.

Scope (deliberately narrow): this portfolio holds exactly TWO currencies,
USD and SGD, so there is exactly ONE pair. This module is NOT a general
multi-currency subsystem: any pair other than USD/SGD raises, and a
same-currency pair is an identity (rate 1.0, no lookup).

Rates are official DAILY observations (FRED series DEXSIUS: the Federal
Reserve's noon USD/SGD rate), not intraday quotes. A historical rate never
changes, so every stored SGD value is recomputable from
(value, currency, date) alone -- that is the whole point of this layer.

FRED lag: the series runs about a week behind and has no rows on US holidays,
so a rate for TODAY is usually absent. rate_on() therefore falls back to the
most recent PRIOR date and reports which date it used. A date with no prior
observation RAISES -- a missing rate is a data-integrity failure, never an
assumed 1.0.

Import direction (stated, no cycle): source.fx imports source.db at the
TOP level (it needs the connection helpers); source.db imports source.fx
only LAZILY, inside the functions that need a rate (db.value_in_sgd and
the --backfill-positions-sgd CLI path). db already imports cleanup at the
top level, so the reverse direction would be a cycle.
"""
from __future__ import annotations

import re
import sqlite3
import urllib.request

import pandas as pd

from source import db

# The only real pair. Anything else must fail loudly, never be guessed.
FRED_SERIES = {"USD/SGD": "DEXSIUS"}
FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
SOURCE_TAG = "FRED:{series_id}"

# FRED CSV: header 'observation_date,DEXSIUS', then 'YYYY-MM-DD,1.2893' rows.
# Missing observations are the literal string '.', which must be SKIPPED,
# not parsed.
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Per-process memos: one FRED download per run, and one rate resolution per
# (pair, date) -- a snapshot's rows must all resolve the SAME dated rate.
_ENSURE_MEMO: dict[str, str] = {}
_RATE_CACHE: dict[tuple[str, str], tuple[float, str]] = {}


def _valid_code(code: str) -> bool:
    """A real ISO-ish currency code. 'nan' (from a NaN currency stringified
    by pandas) is 3 letters and isalpha, so it must be rejected explicitly --
    the same guard cleanup.get_exchange_rate has; do not regress it."""
    return len(code) == 3 and code.isalpha() and code != "NAN"


def _split_pair(pair: str) -> tuple[str, str]:
    """'USD/SGD' -> ('USD', 'SGD'). Raises for anything malformed."""
    parts = str(pair).strip().upper().split("/")
    if len(parts) != 2 or not all(_valid_code(p) for p in parts):
        raise ValueError(
            f"invalid FX pair {pair!r}: expected 'BASE/QUOTE' with two "
            "3-letter currency codes"
        )
    return parts[0], parts[1]


def _supported_pair(pair: str) -> str:
    """Validate a pair that needs a RATE HISTORY. Same-currency pairs never
    reach here (identity, nothing to load). Raises for any pair without a
    FRED series -- this module serves exactly one pair by design."""
    base, quote = _split_pair(pair)
    pair = f"{base}/{quote}"
    if pair not in FRED_SERIES:
        raise ValueError(
            f"unsupported FX pair {pair!r}: no FRED series is configured. "
            f"Supported pairs: {sorted(FRED_SERIES)}"
        )
    return pair


def parse_fred_csv(text: str, pair: str = "USD/SGD") -> pd.DataFrame:
    """Parse a FRED fredgraph.csv body into fx_rate rows.

    Pure logic (no network, no DB): unit-testable on inline CSV strings.

    Returns a frame with columns [Date, Pair, Rate, Source]:
      Date 'YYYY-MM-DD', Pair, Rate float, Source 'FRED:DEXSIUS'.

    Rows with FRED's '.' placeholder (missing observation, e.g. US holidays)
    are SKIPPED, not parsed. Anything else unparseable RAISES: a silently
    dropped line would be a silently missing rate later.
    """
    pair = _supported_pair(pair)
    series = FRED_SERIES[pair]
    source = SOURCE_TAG.format(series_id=series)
    rows: list[tuple[str, str, float, str]] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        date_s, _, value_s = line.partition(",")
        date_s, value_s = date_s.strip(), value_s.strip()
        if lineno == 1 and date_s.lower() == "observation_date":
            continue  # header
        if not _DATE_RE.match(date_s):
            raise RuntimeError(
                f"FRED {series}: unparseable line {lineno}: {line!r}"
            )
        if value_s in (".", ""):
            continue  # FRED's missing-observation placeholder: skip the row
        try:
            rate = float(value_s)
        except ValueError:
            raise RuntimeError(
                f"FRED {series}: unparseable rate on line {lineno}: {line!r}"
            ) from None
        if not (rate > 0):
            raise RuntimeError(
                f"FRED {series}: nonsensical rate {rate!r} on line {lineno}"
            )
        rows.append((date_s, pair, rate, source))
    return pd.DataFrame(rows, columns=["Date", "Pair", "Rate", "Source"])


def select_rate(hist: pd.DataFrame, date_str: str, pair: str = "USD/SGD") -> tuple[float, str]:
    """Pick the rate for date_str from a Date/Rate frame. PURE logic.

    Exact date if present, else the most recent STRICTLY PRIOR date (FRED
    lags and skips holidays), else RAISE RuntimeError naming the pair and
    the date. Never looks forward and never invents a rate.
    """
    date_str = str(date_str).strip()
    if hist is None or hist.empty:
        raise RuntimeError(
            f"no FX rate for {pair} on or before {date_str}: "
            "rate history is empty"
        )
    exact = hist[hist["Date"] == date_str]
    if not exact.empty:
        return float(exact.iloc[-1]["Rate"]), date_str
    prior = hist[hist["Date"] < date_str]
    if prior.empty:
        raise RuntimeError(
            f"no FX rate for {pair} on or before {date_str}: "
            f"earliest available observation is {hist['Date'].min()}"
        )
    # ISO 'YYYY-MM-DD' strings sort chronologically, so max() is the latest.
    used = prior["Date"].max()
    return float(prior[prior["Date"] == used].iloc[-1]["Rate"]), str(used)


def rate_on(date_str: str, pair: str = "USD/SGD") -> tuple[float, str]:
    """Return (rate, rate_date_used) for `date_str` ('YYYY-MM-DD').

    Exact date if present, else the most recent PRIOR date, else RAISE
    RuntimeError naming the pair and the date.

    Same-currency pair (e.g. 'SGD/SGD'): identity fast-path, rate 1.0, no
    table access, no network. Any other unsupported pair raises.

    Results are memoised per (pair, date) for the process: a daily
    historical rate never changes, and one snapshot's rows must all
    resolve the same rate.
    """
    base, quote = _split_pair(pair)
    pair = f"{base}/{quote}"
    if base == quote:
        return 1.0, str(date_str)  # identity: nothing to look up
    _supported_pair(pair)
    cache_key = (pair, str(date_str))
    if cache_key in _RATE_CACHE:
        return _RATE_CACHE[cache_key]
    hist = db.read_db(
        "SELECT Date, Rate FROM fx_rate "
        f"WHERE Pair = '{pair}'"
    )
    rate, used = select_rate(hist, str(date_str), pair)
    _RATE_CACHE[cache_key] = (rate, used)
    return rate, used


def _download(url: str, timeout: int = 60) -> str:
    """Fetch a URL body as text via stdlib urllib (no new dependency)."""
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (portfolio-fx-layer)"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
    # utf-8-sig tolerates a BOM; strict decode surfaces a corrupt download
    # loudly instead of silently mangling values.
    return data.decode("utf-8-sig")


def load_fx_history(pair: str = "USD/SGD") -> int:
    """Download the FRED series for `pair` and upsert it into fx_rate.

    Idempotent: rows are INSERT OR REPLACE on the (Date, Pair) primary key,
    so a re-run neither duplicates rows nor changes stored values. Returns
    the number of rows written.
    """
    pair = _supported_pair(pair)
    db.init_db()  # create fx_rate (and run idempotent migrations) if needed
    text = _download(FRED_URL.format(series_id=FRED_SERIES[pair]))
    df = parse_fred_csv(text, pair)
    if df.empty:
        raise RuntimeError(
            f"FRED series {FRED_SERIES[pair]} returned no usable rows; "
            "refusing to store an empty FX history"
        )
    db.insert_dataframe(df, "fx_rate")
    return len(df)


def _max_fx_date(pair: str = "USD/SGD") -> str | None:
    """Latest stored observation date for `pair`, or None when empty.

    `pair` is whitelist-validated (only USD/SGD), so interpolation is safe.
    Raises sqlite3.OperationalError when the fx_rate table does not exist.
    """
    df = db.read_db(
        f"SELECT MAX(Date) AS d FROM fx_rate WHERE Pair = '{pair}'"
    )
    if df.empty or pd.isna(df.iloc[0]["d"]):
        return None
    return str(df.iloc[0]["d"])


def fx_history_fresh(target_date: str, pair: str = "USD/SGD") -> bool:
    """True when the stored history for `pair` covers `target_date`.

    A same-day or later observation means no FRED row has appeared since the
    last run (FRED publishes with a ~1-week lag), so reloading would fetch
    exactly the same rows: the history is fresh and no network is needed.
    """
    latest = _max_fx_date(pair)
    return latest is not None and latest >= str(target_date)


def ensure_fx_history(pair: str = "USD/SGD", anchor_date: str = None) -> int:
    """Load the FRED history when it is empty or stale; otherwise no-op.

    Stale = the stored history ends BEFORE `anchor_date` (default: the latest
    snapshot date), i.e. FRED may have published observations the table lacks.
    In practice FRED lags by about a week, so the nightly batch reloads once
    per run (one small HTTP GET, memoised per process); the no-op path applies
    when the history already covers the anchor (re-runs of an old date, or a
    FRED catch-up). A failed refresh is fatal ONLY when no history exists at
    all -- otherwise the stored (slightly stale) history still answers every
    rate_on() via its most-recent-prior fallback.

    `anchor_date` lets a caller that already knows the batch date skip the
    extra MAX(date) probe and, more importantly, ensures the history covers
    the date being written rather than merely the newest stored snapshot.

    Returns rows written (0 on the no-op / failed-refresh-continue path).
    """
    pair = _supported_pair(pair)
    if _ENSURE_MEMO.get(pair) == "done":
        return 0
    try:
        latest_fx = _max_fx_date(pair)
    except sqlite3.OperationalError:
        latest_fx = None  # table missing entirely: load
    target = anchor_date
    if target is None and latest_fx is not None:
        try:
            snap = db.read_db("SELECT MAX(date) AS d FROM portfolio_snapshots")
            if not snap.empty and pd.notna(snap.iloc[0]["d"]):
                target = str(snap.iloc[0]["d"])
        except sqlite3.OperationalError:
            target = None  # no snapshots table yet (fresh database)
    fresh = latest_fx is not None and target is not None and latest_fx >= target
    if fresh:
        _ENSURE_MEMO[pair] = "done"
        return 0
    try:
        n = load_fx_history(pair)
    except Exception as e:
        if latest_fx is None:
            raise
        print(
            f"WARNING: FX history refresh failed ({e}); continuing on "
            f"stored history ending {latest_fx}."
        )
        n = 0
    _ENSURE_MEMO[pair] = "done"
    if n:
        print(f"FX history loaded: {n} rows for {pair} into fx_rate.")
    return n
