"""Tests for the dated FX layer (FRED DEXSIUS) and the SGD conversion helper.

Pure logic only -- no database file, no network:
  * parse_fred_csv: inline CSV strings (the '.' placeholder row, the column
    contract, corrupt-line handling).
  * select_rate: inline Date/Rate DataFrames (exact date, most-recent-prior
    fallback, raise when no prior date exists).
  * rate_on / value_in_sgd: the DB-backed wrappers are exercised with
    monkeypatched db.read_db / fx.rate_on, so no fx_rate table is needed.

Run from the project root:  python -m pytest tests/ -q
"""
import os
import sys

import pandas as pd
import pytest

# Ensure the project root is importable so `config` and `source` resolve.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from source import db, fx
from source.db import value_in_sgd


SAMPLE_FRED_CSV = (
    "observation_date,DEXSIUS\n"
    "2026-11-18,1.2896\n"
    "2026-11-19,.\n"          # FRED's missing-observation placeholder
    "2026-11-20,1.2893\n"
    "\n"
)


def _hist(rows):
    """A fx_rate-shaped frame as returned by db.read_db in rate_on."""
    return pd.DataFrame(rows, columns=["Date", "Rate"])


# --- parse_fred_csv: pure parsing of the FRED CSV body ---

def test_parse_fred_csv_skips_the_dot_placeholder():
    out = fx.parse_fred_csv(SAMPLE_FRED_CSV)
    assert list(out["Date"]) == ["2026-11-18", "2026-11-20"]  # no crash, row skipped
    assert list(out["Rate"]) == [1.2896, 1.2893]


def test_parse_fred_csv_column_contract():
    out = fx.parse_fred_csv(SAMPLE_FRED_CSV)
    assert list(out.columns) == ["Date", "Pair", "Rate", "Source"]
    assert set(out["Pair"]) == {"USD/SGD"}
    assert set(out["Source"]) == {"FRED:DEXSIUS"}


def test_parse_fred_csv_header_only_yields_empty_frame():
    out = fx.parse_fred_csv("observation_date,DEXSIUS\n")
    assert out.empty
    assert list(out.columns) == ["Date", "Pair", "Rate", "Source"]


def test_parse_fred_csv_raises_on_a_corrupt_line():
    with pytest.raises(RuntimeError, match="unparseable"):
        fx.parse_fred_csv("observation_date,DEXSIUS\nnot-a-date,1.2\n")


def test_parse_fred_csv_raises_on_a_nonpositive_rate():
    with pytest.raises(RuntimeError, match="nonsensical"):
        fx.parse_fred_csv("observation_date,DEXSIUS\n2026-11-20,0\n")


def test_parse_fred_csv_rejects_other_pairs():
    with pytest.raises(ValueError, match="unsupported FX pair"):
        fx.parse_fred_csv(SAMPLE_FRED_CSV, pair="EUR/USD")


def test_load_fx_history_rejects_other_pairs_before_any_network():
    # Validation runs before the download, so this never touches the network.
    with pytest.raises(ValueError, match="unsupported FX pair"):
        fx.load_fx_history(pair="EUR/USD")


# --- select_rate: pure date selection on a DataFrame ---

def test_select_rate_prefers_the_exact_date():
    hist = _hist([["2026-01-02", 2.0930], ["2026-01-05", 2.0810]])
    rate, used = fx.select_rate(hist, "2026-01-05")
    assert rate == 2.0810 and used == "2026-01-05"


def test_select_rate_falls_back_to_the_most_recent_prior_date():
    hist = _hist([["2026-01-02", 2.0930], ["2026-01-05", 2.0810]])
    rate, used = fx.select_rate(hist, "2026-01-06")
    assert rate == 2.0810 and used == "2026-01-05"


def test_select_rate_uses_the_latest_prior_not_the_earliest():
    hist = _hist([["2026-01-02", 2.0930], ["2026-01-05", 2.0810], ["2026-01-06", 2.0]])
    rate, used = fx.select_rate(hist, "2026-01-10")
    assert rate == 2.0 and used == "2026-01-06"


def test_select_rate_raises_on_empty_history():
    with pytest.raises(RuntimeError, match="USD/SGD"):
        fx.select_rate(_hist([]), "2026-01-05")


def test_select_rate_raises_when_no_prior_date_exists():
    hist = _hist([["2026-01-05", 2.0810]])
    with pytest.raises(RuntimeError, match="2026-01-02"):
        fx.select_rate(hist, "2026-01-02")


# --- rate_on: identity, validation, and the DB-backed wrapper ---

def test_rate_on_identity_fast_path_for_a_same_currency_pair():
    assert fx.rate_on("2026-11-29", "SGD/SGD") == (1.0, "2026-11-29")
    assert fx.rate_on("2026-11-29", "usd/usd") == (1.0, "2026-11-29")


def test_rate_on_rejects_unsupported_pairs():
    with pytest.raises(ValueError, match="unsupported FX pair"):
        fx.rate_on("2026-11-29", "EUR/SGD")


def test_rate_on_rejects_malformed_pairs():
    for bad in ("USD", "USDSGD", "U/SGD", "XX/SGD"):
        with pytest.raises(ValueError):
            fx.rate_on("2026-11-29", bad)


def test_rate_on_reads_the_fx_rate_table(monkeypatch):
    fx._RATE_CACHE.clear()
    seen = {}

    def fake_read_db(query):
        seen["query"] = query
        return _hist([["2030-06-14", 1.5], ["2030-06-15", 1.6]])

    monkeypatch.setattr(db, "read_db", fake_read_db)
    assert fx.rate_on("2030-06-15") == (1.6, "2030-06-15")   # exact date
    assert fx.rate_on("2030-06-16") == (1.6, "2030-06-15")   # prior fallback
    with pytest.raises(RuntimeError):
        fx.rate_on("2030-06-13")                              # nothing prior
    assert "Pair = 'USD/SGD'" in seen["query"]


# --- value_in_sgd: the db helper over fx.rate_on ---

def test_value_in_sgd_multiplies_at_the_dated_rate(monkeypatch):
    monkeypatch.setattr(fx, "rate_on", lambda d, pair="USD/SGD": (1.29, "2026-11-20"))
    assert value_in_sgd(100.0, "USD", "2026-11-29") == 129.0
    assert value_in_sgd(37.37, "usd", "2026-11-29") == 48.21  # case-insensitive, 2dp


def test_value_in_sgd_same_currency_never_looks_up_a_rate(monkeypatch):
    def _boom(*a, **k):
        raise AssertionError("rate lookup on a same-currency conversion")
    monkeypatch.setattr(fx, "rate_on", _boom)
    assert value_in_sgd(123.45, "SGD", "2026-11-29") == 123.45


def test_value_in_sgd_missing_rate_raises_rather_than_returning_1_0(monkeypatch):
    def _missing(date_str, pair="USD/SGD"):
        raise RuntimeError(f"no FX rate for {pair} on or before {date_str}")
    monkeypatch.setattr(fx, "rate_on", _missing)
    with pytest.raises(RuntimeError, match="no FX rate"):
        value_in_sgd(100.0, "USD", "2026-01-01")


def test_value_in_sgd_rejects_a_nan_currency():
    # A NaN currency stringifies to 'nan' and would pass naive
    # len==3/isalpha() checks; it must be rejected explicitly.
    with pytest.raises(ValueError, match="invalid currency"):
        value_in_sgd(100.0, float("nan"), "2026-11-29")
