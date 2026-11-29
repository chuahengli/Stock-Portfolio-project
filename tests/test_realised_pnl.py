"""Tests for the FIFO cost-basis realised P&L builder.

Pure-logic tests only (no database, no network): build_realised_pnl takes a
historical_orders-shaped frame and an optional cost_lookup callable.
Run from the project root:  python -m pytest tests/test_realised_pnl.py -q
"""
import os
import sys

import pandas as pd
import pytest

# Ensure the project root is importable so `config` and `source` resolve.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from source.db import REALISED_PNL_COLUMNS, build_realised_pnl

ORDERS_COLUMNS = ["Symbol", "Name", "Market", "Buy_Sell", "Quantity",
                  "Order_ID", "Current_Price", "Currency", "date_time"]


def _orders(rows):
    """A historical_orders-shaped frame: real columns, TEXT date_time."""
    return pd.DataFrame(rows, columns=ORDERS_COLUMNS)


def test_one_buy_then_one_sell_gives_correct_pnl():
    orders = _orders([
        ["SOFI", "SoFi Technologies", "US", "BUY", 25, "1001", 20.9, "USD",
         "2026-01-02 09:30:00.000"],
        ["SOFI", "SoFi Technologies", "US", "SELL", 25, "1002", 21.5, "USD",
         "2026-01-05 15:00:00.000"],
    ])
    out = build_realised_pnl(orders)
    assert len(out) == 1
    row = out.iloc[0]
    assert row["source"] == "fifo"
    assert row["quantity"] == 25
    assert row["entry_price"] == pytest.approx(20.9)
    assert row["exit_price"] == pytest.approx(21.5)
    assert row["realised_pnl"] == pytest.approx(15.0)  # (21.5 - 20.9) * 25 * 1
    assert row["entry_date"] == "2026-01-02"
    assert row["exit_date"] == "2026-01-05"


def test_fifo_consumes_the_oldest_lot_first():
    orders = _orders([
        ["TSLA", "Tesla", "US", "BUY", 10, "2001", 100.0, "USD",
         "2026-01-02 09:30:00.000"],
        ["TSLA", "Tesla", "US", "BUY", 10, "2002", 200.0, "USD",
         "2026-01-03 09:30:00.000"],
        ["TSLA", "Tesla", "US", "SELL", 10, "2003", 300.0, "USD",
         "2026-01-04 09:30:00.000"],
    ])
    out = build_realised_pnl(orders)
    assert len(out) == 1
    # The 10 shares sold must come from the OLDEST (100.0) lot, not 200.0.
    assert out.iloc[0]["entry_price"] == pytest.approx(100.0)
    assert out.iloc[0]["realised_pnl"] == pytest.approx(2000.0)  # (300-100)*10


def test_partial_sell_leaves_a_remainder_lot():
    orders = _orders([
        ["AMZN", "Amazon", "US", "BUY", 10, "3001", 100.0, "USD",
         "2026-01-02 09:30:00.000"],
        ["AMZN", "Amazon", "US", "SELL", 4, "3002", 110.0, "USD",
         "2026-01-03 09:30:00.000"],
        ["AMZN", "Amazon", "US", "SELL", 6, "3003", 120.0, "USD",
         "2026-01-04 09:30:00.000"],
    ])
    out = build_realised_pnl(orders)
    # First sell: 4 shares off lot 1, leaving 6; second sell: the 6 remainder.
    assert len(out) == 2
    assert out.iloc[0]["quantity"] == pytest.approx(4)
    assert out.iloc[0]["realised_pnl"] == pytest.approx(40.0)  # (110-100)*4
    assert out.iloc[1]["quantity"] == pytest.approx(6)
    assert out.iloc[1]["realised_pnl"] == pytest.approx(120.0)  # (120-100)*6
    # Both legs exit from the SAME original lot at entry 100.0.
    assert out.iloc[1]["entry_price"] == pytest.approx(100.0)


def test_option_pnl_uses_the_x100_multiplier():
    orders = _orders([
        ["ASTS280121C70000", "ASTS 28/01/21 C70", "US", "BUY", 1, "4001",
         26.50, "USD", "2026-08-03 15:00:00.000"],
        ["ASTS280121C70000", "ASTS 28/01/21 C70", "US", "SELL", 1, "4002",
         33.20, "USD", "2026-08-17 15:00:00.000"],
    ])
    out = build_realised_pnl(orders)
    assert len(out) == 1
    row = out.iloc[0]
    assert row["multiplier"] == 100
    # (33.20 - 26.50) * 1 * 100 -- the worked ASTS leg from test_net_p_l.
    assert row["realised_pnl"] == pytest.approx(670.0)


def test_no_prior_buy_uses_avg_cost_or_marks_basis_unknown():
    orders = _orders([
        ["CHA", "ChaSerg", "US", "SELL", 50, "5001", 11.17, "USD",
         "2024-07-01 10:00:00.000"],
    ])
    # A cost is supplied -> avg_cost row with a computed P&L.
    out = build_realised_pnl(orders, cost_lookup=lambda s: 10.0)
    assert len(out) == 1
    row = out.iloc[0]
    assert row["source"] == "avg_cost"
    assert row["entry_price"] == pytest.approx(10.0)
    assert row["realised_pnl"] == pytest.approx(58.5)  # (11.17 - 10.0) * 50
    # No cost available -> basis_unknown with a NULL P&L, never zero-filled.
    out = build_realised_pnl(orders, cost_lookup=lambda s: None)
    assert len(out) == 1
    row = out.iloc[0]
    assert row["source"] == "basis_unknown"
    assert row["quantity"] == pytest.approx(50)
    assert pd.isna(row["realised_pnl"])
    assert pd.isna(row["entry_price"])
    # And with no lookup callable at all: still basis_unknown, not dropped.
    out = build_realised_pnl(orders)
    assert len(out) == 1
    assert out.iloc[0]["source"] == "basis_unknown"


def test_empty_orders_frame_does_not_crash():
    out = build_realised_pnl(_orders([]))
    assert out.empty
    assert list(out.columns) == REALISED_PNL_COLUMNS
    # A frame with no rows and no columns at all must not raise either.
    out = build_realised_pnl(pd.DataFrame())
    assert out.empty
    assert list(out.columns) == REALISED_PNL_COLUMNS


def test_column_contract_on_every_row():
    orders = _orders([
        ["AAPL", "Apple", "US", "SELL", 1, "6001", 210.0, "USD",
         "2024-07-01 10:00:00.000"],
        ["AAPL", "Apple", "US", "BUY", 1, "6002", 200.0, "USD",
         "2024-07-02 10:00:00.000"],
        ["AAPL", "Apple", "US", "SELL", 1, "6003", 220.0, "USD",
         "2024-07-03 10:00:00.000"],
    ])
    out = build_realised_pnl(orders)
    assert list(out.columns) == REALISED_PNL_COLUMNS
    # The out-of-order arrival must still replay chronologically:
    # the sell on the 1st has no prior BUY -> basis_unknown; the sell on the
    # 3rd matches the BUY on the 2nd -> fifo at entry 200.0.
    assert out.iloc[0]["source"] == "basis_unknown"
    assert out.iloc[1]["source"] == "fifo"
    assert out.iloc[1]["entry_price"] == pytest.approx(200.0)
    assert out.iloc[1]["realised_pnl"] == pytest.approx(20.0)


def test_symbol_book_is_isolated_per_symbol():
    orders = _orders([
        ["SOFI", "SoFi", "US", "BUY", 10, "7001", 20.0, "USD",
         "2026-01-02 09:30:00.000"],
        ["AMZN", "Amazon", "US", "SELL", 10, "7002", 200.0, "USD",
         "2026-01-03 09:30:00.000"],
    ])
    out = build_realised_pnl(orders)
    # AMZN's sell must not consume SOFI's lot.
    assert len(out) == 1
    assert out.iloc[0]["Symbol"] == "AMZN"
    assert out.iloc[0]["source"] == "basis_unknown"
