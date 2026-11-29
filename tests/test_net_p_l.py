"""Tests for the net P/L aggregation: realised cash plus position values.

Pure-logic tests only (no database, no network): the aggregation lives in
module-level helpers that take plain DataFrames shaped like the real tables.
Run from the project root:  python -m pytest tests/ -q
"""
import os
import re
import sys

import pandas as pd
import pytest

# Ensure the project root is importable so `config` and `source` resolve.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from source import db as sdb
from source.db import OPTION_PATTERN, combine_net_p_l, realised_cash_by_symbol

ORDERS_COLUMNS = ["Symbol", "Name", "Market", "Buy_Sell", "Quantity",
                  "Order_ID", "Current_Price", "Currency", "date_time"]
POSITIONS_COLUMNS = ["Symbol", "Market", "Market_Value", "P_L", "Currency"]
REALISED_COLUMNS = ["Symbol", "Market", "Currency", "Net_P_L"]


def _orders(rows):
    """A historical_orders-shaped frame: real columns, TEXT date_time."""
    return pd.DataFrame(rows, columns=ORDERS_COLUMNS)


def _positions(rows):
    """A positions-shaped frame as returned by unrealised_p_l()."""
    return pd.DataFrame(rows, columns=POSITIONS_COLUMNS)


def _realised(rows):
    """A realised-cash frame as returned by realised_cash_by_symbol()."""
    return pd.DataFrame(rows, columns=REALISED_COLUMNS)


def test_option_row_contributes_market_value_not_pl():
    # Worked ASTS leg: broker reported Market_Value=3128.58, P_L=478.58.
    pos = _positions([["ASTS280121C70000", "US", 3128.58, 478.58, "USD"]])
    out = combine_net_p_l(_realised([]), pos)
    assert out.loc[0, "Net_P_L"] == pytest.approx(3128.58)


def test_worked_example_asts_realised_plus_value():
    # Bought 1 @ 26.50 on 2026-08-03, sold 1 @ 33.20 on 2026-08-17 (x100):
    # realised cash = +670; agreed convention = realised + Market_Value.
    realised = _realised([["ASTS280121C70000", "US", "USD", 670.0]])
    pos = _positions([["ASTS280121C70000", "US", 3128.58, 478.58, "USD"]])
    out = combine_net_p_l(realised, pos)
    assert out.loc[0, "Net_P_L"] == pytest.approx(3798.58)


def test_stock_row_contributes_market_value():
    pos = _positions([["SOFI", "US", 2090.0, 250.0, "USD"]])
    out = combine_net_p_l(_realised([]), pos)
    assert out.loc[0, "Net_P_L"] == pytest.approx(2090.0)


def test_symbol_in_both_frames_is_summed():
    realised = _realised([["SOFI", "US", "USD", -1000.0]])
    pos = _positions([["SOFI", "US", 1200.0, 50.0, "USD"]])
    out = combine_net_p_l(realised, pos)
    assert out.loc[0, "Net_P_L"] == pytest.approx(200.0)


def test_symbol_realised_but_not_held_contributes_realised_cash_only():
    realised = _realised([
        ["CHA", "US", "USD", 558.5],
        ["SOFI", "US", "USD", -522.5],
    ])
    pos = _positions([["SOFI", "US", 1200.0, 50.0, "USD"]])  # CHA no longer held
    out = combine_net_p_l(realised, pos)
    vals = dict(zip(out["Symbol"], out["Net_P_L"]))
    assert vals["CHA"] == pytest.approx(558.5)
    assert vals["SOFI"] == pytest.approx(-522.5 + 1200.0)


def test_empty_positions_frame_does_not_raise():
    # An empty positions frame -- even one with no columns at all -- must
    # pass the realised rows through without a KeyError or FX call.
    realised = _realised([["CHA", "US", "USD", 558.5]])
    for empty_pos in (_positions([]), pd.DataFrame()):
        out = combine_net_p_l(realised, empty_pos)
        assert set(out["Symbol"]) == {"CHA"}


def test_both_frames_empty_yield_the_column_contract():
    out = combine_net_p_l(_realised([]), _positions([]))
    assert out.empty
    assert list(out.columns) == REALISED_COLUMNS


def test_combine_result_columns_contract():
    pos = _positions([["SOFI", "US", 2090.0, 250.0, "USD"]])
    out = combine_net_p_l(_realised([]), pos)
    assert list(out.columns) == REALISED_COLUMNS  # no Market_Value/P_L leak


def test_empty_orders_frame_short_circuits_before_apply(monkeypatch):
    # pandas calls a row helper once with a dummy all-NaN row on empty
    # frames; the aggregation must return before reaching it.
    def _fail(row):
        raise AssertionError("calculate_change reached on an empty frame")
    monkeypatch.setattr(sdb, "calculate_change", _fail)
    out = realised_cash_by_symbol(_orders([]))
    assert out.empty
    out = realised_cash_by_symbol(_orders([]), date_up_to="2026-08-17")
    assert out.empty
    assert list(out.columns) == REALISED_COLUMNS


def test_option_pattern_matches_only_occ_symbols():
    for equity in ("SOFI", "AMZN", "WULF", "CHA"):
        assert not re.search(OPTION_PATTERN, equity)
    assert re.search(OPTION_PATTERN, "ASTS280121C70000")
    assert re.search(OPTION_PATTERN, "GRAB270115C7500")


def test_option_fill_uses_x100_multiplier():
    orders = _orders([["ASTS280121C70000", "ASTS 28/01/21 C70", "US", "BUY",
                       1, "1001", 26.50, "USD", "2026-08-03 15:00:00.000"]])
    out = realised_cash_by_symbol(orders)
    assert out.loc[0, "Net_P_L"] == pytest.approx(-2650.0)


def test_equity_fill_uses_multiplier_one():
    orders = _orders([["SOFI", "SoFi Technologies", "US", "BUY",
                       25, "1002", 20.9, "USD", "2026-01-02 09:30:00.000"]])
    out = realised_cash_by_symbol(orders)
    assert out.loc[0, "Net_P_L"] == pytest.approx(-522.5)


def test_date_up_to_excludes_later_fills():
    orders = _orders([
        ["SOFI", "SoFi Technologies", "US", "BUY", 25, "1003", 20.9, "USD",
         "2026-08-03 15:00:00.000"],
        ["SOFI", "SoFi Technologies", "US", "SELL", 25, "1004", 21.5, "USD",
         "2026-08-17 15:00:00.000"],
    ])
    out = realised_cash_by_symbol(orders, date_up_to="2026-08-03")
    assert out.loc[0, "Net_P_L"] == pytest.approx(-522.5)


def test_date_up_to_includes_same_day_fills():
    # date_time is TEXT 'YYYY-MM-DD HH:MM:SS.mmm': a naive compare against
    # the bare day string would drop every same-day fill.
    orders = _orders([
        ["SOFI", "SoFi Technologies", "US", "BUY", 25, "1005", 20.9, "USD",
         "2026-08-17 09:30:00.000"],
        ["SOFI", "SoFi Technologies", "US", "SELL", 25, "1006", 21.5, "USD",
         "2026-08-17 15:00:00.000"],
    ])
    out = realised_cash_by_symbol(orders, date_up_to="2026-08-17")
    assert out.loc[0, "Net_P_L"] == pytest.approx(15.0)
