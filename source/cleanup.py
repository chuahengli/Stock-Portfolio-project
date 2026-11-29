"""Transform raw moomoo API frames into the database schema.

Also holds the pure classification logic (cash-flow type -> external capital /
investment income, option-symbol detection), which is what the unit tests cover.
"""
from datetime import datetime
from typing import Optional, Dict, List
import pandas as pd
import re
import yfinance as yf
import functools

def cleanup_acc_info(acc_info:pd.DataFrame):
    filter_list = ['total_assets','securities_assets', 'fund_assets','bond_assets','cash','pending_asset','frozen_cash','avl_withdrawal_cash','risk_status',
               'us_cash', 'us_avl_withdrawal_cash','usd_net_cash_power','usd_assets',
               'sg_cash', 'sg_avl_withdrawal_cash','sgd_net_cash_power', 'sgd_assets']
    acc_info = acc_info.loc[:, filter_list]
    columns_to_round = [
    'total_assets', 'securities_assets', 'fund_assets', 'bond_assets',
    'cash', 'pending_asset', 'frozen_cash', 'avl_withdrawal_cash',
    'us_cash', 'us_avl_withdrawal_cash', 'usd_net_cash_power',
    'usd_assets', 'sg_cash', 'sg_avl_withdrawal_cash',
    'sgd_net_cash_power', 'sgd_assets'
    ]
    acc_info.loc[:, columns_to_round] = acc_info[columns_to_round].round(2)
    return acc_info

def get_cash(acc_info: pd.DataFrame) -> float:

    cash_columns = ['fund_assets', 'cash']
    return acc_info[cash_columns].sum(axis=1)[0].round(2)

def get_total_assets(acc_info: pd.DataFrame) -> float:
    return acc_info['total_assets'][0].round(2)

def get_securities_assets(acc_info: pd.DataFrame) -> float:
    return acc_info['securities_assets'][0].round(2) - get_cash(acc_info)

def get_bonds(acc_info: pd.DataFrame) -> float:
    return acc_info['bond_assets'][0].round(2)

def extract_ticker(code: str) -> str:
    pattern = r"^[A-Z]+\.(?P<ticker>[A-Z0-9]+).*"
    match = re.match(pattern, code)
    if match:
        return match.group("ticker")
    else:
        return None
    
def cleanup_positions(positions:pd.DataFrame):
    pos_filter_col = ['code', 'stock_name', 'position_market', 'qty','diluted_cost','market_val','nominal_price', 'pl_ratio','pl_val','today_pl_val','currency']
    positions = positions.loc[:, pos_filter_col]
    rounding_dict = {
                    'qty': 2,
                    'diluted_cost': 2,
                    'market_val': 2,
                    'nominal_price': 2,
                    'pl_ratio': 2,
                    'pl_val': 2,
                    'today_pl_val': 2
                    }
    positions = positions.round(rounding_dict)
    positions = positions.sort_values(by='market_val', ascending=False).reset_index(drop=True)
    positions.rename(columns={'code': 'Symbol',
                            'stock_name':'Name',
                            'position_market':'Market',
                            'qty':'Quantity',
                            'diluted_cost':'Diluted_Cost',
                            'market_val':'Market_Value',
                            'nominal_price':'Current_Price',
                            'pl_ratio':'P_L_Percent',
                            'pl_val':'P_L',
                            'today_pl_val':"Today_s_P_L",
                            'currency':'Currency'}, inplace=True)
    # Drop rows with a zero/NaN market value or a missing currency. NaN != 0 is
    # True, so an explicit notna() is required or the row survives the filter and
    # reaches the FX path as a nonsensical pair.
    positions = positions[
        positions['Market_Value'].notna() & (positions['Market_Value'] != 0)
        & positions['Currency'].notna()
    ]
    # Strip the market prefix and suffix (US.AMZN -> AMZN); OCC option codes pass through unchanged.
    positions['Symbol'] = positions['Symbol'].apply(extract_ticker)
    return positions

# Cache last 16, and every hour, according to datetime object
@functools.lru_cache(maxsize=16)
def get_exchange_rate(from_currency:str,to_currency:str,current_hour_tag):
    fc = str(from_currency).strip().upper()
    tc = str(to_currency).strip().upper()
    if fc == tc:
        return 1.0
    # Guard against garbage codes reaching Yahoo: a NaN currency stringifies to
    # 'nan' (isalpha and 3 letters!), which produced the recurring NANSGD=X 404
    # and would silently convert at the 1.0 fallback below.
    def _valid(code: str) -> bool:
        return len(code) == 3 and code.isalpha() and code != 'NAN'
    if not (_valid(fc) and _valid(tc)):
        raise ValueError(
            f"invalid currency pair ({from_currency!r} -> {to_currency!r}); "
            "refusing to convert at an assumed rate of 1.0"
        )
    ticker = f"{fc}{tc}=X" if tc != 'USD' else f"{fc}=X"
    try:
        price_data = yf.download(tickers=ticker, period='1d',
                                auto_adjust=True,
                                interval='1m',
                                progress=False,
                                prepost=True)
        if not price_data.empty:
            # Forward-fill to propagate the last valid price, then select the last row.
            # This handles cases where some tickers may not have traded in the last minute.
            return price_data['Close'].ffill().iloc[-1].round(decimals=3).item()
        raise RuntimeError(f"no FX data returned for {ticker}")
    except Exception as e:
        # Raise rather than guess a rate: a fallback would value positions at an
        # assumed number with no trace in the data.
        raise RuntimeError(
            f"could not fetch FX rate {fc}->{tc} ({ticker}): {e}"
        ) from e

    
            

def convert_currency(value, from_currency:str, to_currency:str,current_hour_tag = None) -> Optional[float]:
    """Converts a given amount from one currency to another."""
    # Set the current hour tag for caching for get_exchange_rate
    if current_hour_tag is None:
        current_hour_tag = datetime.now().strftime("%Y-%m-%d-%H")
    rate = get_exchange_rate(from_currency, to_currency,current_hour_tag)
    if rate:
        converted_amount = value * rate
        return round(converted_amount, 2)
    else:
        return None

def update_portfolio_percentage(pos: pd.DataFrame, total_assets: float, date: str = None) -> None:
    """Set Portfolio_Percent: each row's SGD market value as a % of total assets.

    With `date`, rows convert at the OFFICIAL dated FRED rate (db.value_in_sgd),
    the same rate positions_table stamps into Market_Value_SGD, so the STORED
    percentage agrees with the STORED SGD columns. A percentage computed from a
    live intraday quote would silently disagree with both on the next load.
    """
    if total_assets == 0:
        pos['Portfolio_Percent'] = 0.0
    else:
        # Convert each row from its own currency (USD or SGD) to the SGD base.
        if date:
            from source import db
            mv_sgd = pos.apply(
                lambda row: db.value_in_sgd(row['Market_Value'], row['Currency'], date), axis=1
            )
        else:
            mv_sgd = pos.apply(
                lambda row: convert_currency(row['Market_Value'], row['Currency'], 'SGD'), axis=1
            )
        pos['Portfolio_Percent'] = (mv_sgd / total_assets * 100).round(2)
        pos['Portfolio_Percent'] = pos['Portfolio_Percent'].apply(
            lambda x: f"{x:.2f}%"
        )

def cleanup_historical_orders(historical_orders:pd.DataFrame):
    if historical_orders is None or historical_orders.empty:
        return pd.DataFrame(columns=['Symbol', 'Name', 'Market', 'Buy_Sell', 'Quantity', 'Order_ID', 'Current_Price', 'Currency', 'date_time'])
    # Record the FILLED quantity and price, not the ordered ones. The SDK returns
    # dealt_qty / dealt_avg_price alongside qty (order size) and price (limit
    # price set); for a partial fill the latter two describe an order that never
    # fully happened. Fall back to qty/price when dealt_* is absent.
    if 'dealt_qty' in historical_orders.columns:
        historical_orders = historical_orders.copy()
        historical_orders['qty'] = historical_orders['dealt_qty'].fillna(historical_orders['qty'])
        # dealt_avg_price is 0 (not NaN) for market orders reported before the
        # fill settled. Only take it when it is a real positive price, otherwise
        # keep the order's own price rather than overwrite it with 0.
        filled_price = historical_orders['dealt_avg_price']
        use_it = filled_price.notna() & (filled_price > 0)
        historical_orders.loc[use_it, 'price'] = filled_price[use_it]
    # Every status that carries an actual fill: fully filled, still-open
    # partials, and orders cancelled after a partial fill. Pure CANCELLED /
    # UNFILLED / FAILED rows never reached the market and stay out.
    filled_statuses = {'FILLED_ALL', 'FILLED_PARTIAL', 'CANCELLED_PART_FILLED'}
    historical_orders = historical_orders.loc[historical_orders['order_status'].isin(filled_statuses),
                                          ['code', 'stock_name','order_market', 'trd_side','order_id','qty', 'price','currency','updated_time']]
    historical_orders.rename(columns={'code': 'Symbol',
                            'stock_name':'Name',
                            'order_market':'Market',
                            'trd_side':'Buy_Sell',
                            'order_id':'Order_ID',
                            'qty':'Quantity',
                            'price':'Current_Price',
                            'currency':'Currency',
                            'updated_time':'date_time'}, inplace=True)
    historical_orders['Symbol'] = historical_orders['Symbol'].apply(extract_ticker)
    return historical_orders

# --- Cash-flow classification for TWR / return attribution ---
# is_external == True  -> real money moving in/out of the account (deposits/withdrawals).
#                         These are CAPITAL: they adjust NAV *units*, NOT investment return.
# is_income    == True  -> dividend / coupon / interest income (net of their taxes & fees).
#                         These are RETURN: they flow into total_assets -> NAV, and should
#                         NOT create units.
# Both False           -> internal transfer / FX conversion / fund subscription-redemption.
#                         No net effect on NAV or units (wealth stays inside the account).

EXTERNAL_CASHFLOW_TYPES = {
    'Bank Transfer Deposits',
    'Bank Transfer Withdrawals',
    'Money Transfers',
}

INCOME_CASHFLOW_TYPES = {
    'Cash Dividend',
    'Dividend',
    'Coupon',
    'Dividend Tax',     # withholding tax reduces net dividend received
    'NRA Withholding Tax',   # non-resident withholding on US dividends
    'Foreign Tax Withholding',
    'ADR Dividend Fee', # fee deducted alongside a dividend
    'GST',              # goods & services tax on dividend fees
}

# 'Others' rows are ambiguous -- decide from the remark text.
INTERNAL_REMARK_HINTS = ('fund', 'subscription', 'redemption')
INCOME_REMARK_HINTS = ('coupon', 'dividend', 'tax', 'fee')

# Broker rewards (Moomoo cash vouchers / coupon deposits) are NOT investment
# return: the broker is gifting money into the account, like a capital gift.
# Classify them as external capital so they adjust NAV *units*, not performance.
# Checked before everything else because 'Coupon Deposit' contains 'coupon'
# (an income hint) and 'Cash Voucher' arrives under the 'Coupon' type.
EXTERNAL_REMARK_HINTS = ('voucher', 'coupon deposit')


def classify_cashflow(cashflow_type, remark):
    """Return (is_external, is_income) for a single cash-flow row.

    This is pure logic (no I/O) so it stays unit-testable.
    """
    type_s = str(cashflow_type).strip() if cashflow_type is not None else ''
    remark_s = str(remark).strip() if remark is not None else ''
    rem_lower = remark_s.lower()

    # Broker rewards take precedence: voucher / coupon-deposit remarks are
    # external capital regardless of the declared type.
    if any(hint in rem_lower for hint in EXTERNAL_REMARK_HINTS):
        return True, False

    is_external = type_s in EXTERNAL_CASHFLOW_TYPES
    is_income = type_s in INCOME_CASHFLOW_TYPES

    # 'Others' is ambiguous -- classify from the remark text.
    if type_s == 'Others':
        if any(hint in rem_lower for hint in INCOME_REMARK_HINTS):
            is_income, is_external = True, False
        elif any(hint in rem_lower for hint in INTERNAL_REMARK_HINTS):
            is_income, is_external = False, False
        else:
            # Payment / deposit references (PAYNOW, deposit IDs, etc.) -> external capital.
            is_income, is_external = False, True

    return is_external, is_income


def cleanup_cashflow(cashflow:pd.DataFrame):
    if cashflow is None or cashflow.empty:
        return pd.DataFrame()
    cashflow_filter = ['cashflow_id','clearing_date','currency','cashflow_type','cashflow_direction','cashflow_amount','cashflow_remark']
    cashflow = cashflow.loc[:, cashflow_filter]
    cashflow.rename(columns={'clearing_date':'Date',
                            'currency':'Currency',
                            'cashflow_type':'Type',
                            'cashflow_direction':'in_out',
                            'cashflow_amount':'Amount',
                            'cashflow_remark':'Remark'}, inplace=True)
    cashflow['Amount'] = cashflow['Amount'].round(2)
    classified = cashflow.apply(lambda r: classify_cashflow(r['Type'], r['Remark']), axis=1)
    cashflow['is_external'] = classified.apply(lambda t: 1 if t[0] else 0)
    cashflow['is_income'] = classified.apply(lambda t: 1 if t[1] else 0)
    return cashflow


def separate_assets(positions:pd.DataFrame):
    # Regex for Option: Root + 6 digits (date) + C/P + 8 digits (strike)
    option_pattern = r'[A-Z]+\d{6}[CP]\d+'
    # Create a boolean mask
    is_option = positions['Symbol'].str.contains(option_pattern, regex=True)
    df_options = positions[is_option].copy()
    df_stocks = positions[~is_option].copy()

    return df_stocks, df_options

def sum_of_mv(df:pd.DataFrame, date:str=None):
    """Total SGD value of a positions frame.

    With `date`, each row converts at the OFFICIAL dated FRED rate
    (db.value_in_sgd) -- the same rate positions_table stamps into the
    Market_Value_SGD columns. That is what makes the snapshot total
    reproducible and lets it reconcile with SUM(Market_Value_SGD) instead of
    differing from it by an intraday quote. Without `date`, falls back to the
    intraday yfinance quote.
    """
    if df.empty:
        # pandas calls apply(axis=1) once with a dummy all-NaN row on an empty
        # frame, to infer the result dtype. That row would hit the FX path with
        # NaN currencies, so return early rather than invoke the conversion.
        return 0.0
    converted_df = df.loc[:, ['Market_Value', 'Currency']].copy()
    if date:
        from source import db
        converted_df['Market_Value'] = converted_df.apply(
            lambda row: db.value_in_sgd(row['Market_Value'], row['Currency'], date),
            axis=1,
        )
    else:
        converted_df['Market_Value'] = converted_df.apply(
            lambda row: convert_currency(row['Market_Value'], row['Currency'], 'SGD'),
            axis=1,
        )
    return converted_df['Market_Value'].sum().round(2)


def portfolio_snapshot_table(date: str, shares_mv:float, options_mv:float, cash:float):
    data = {
        'date': [date],
        'total_assets': [shares_mv+options_mv+cash],
        'stocks': [shares_mv],
        'options': [options_mv],
        'cash': [cash]
    }
    snapshot_df = pd.DataFrame(data)
    return snapshot_df
def positions_table(positions:pd.DataFrame, date: str):
    """Add the date key and the per-row SGD columns to the cleaned positions.

    Market_Value_SGD / P_L_SGD convert each row's own-currency value at the
    OFFICIAL dated rate for `date` (db.value_in_sgd -> fx.rate_on). Every
    row of a snapshot therefore carries the same dated rate, so the stored
    values are reproducible from (value, currency, date). A missing rate
    RAISES: the SGD columns are required data, not best-effort.

    db is imported lazily inside the function: db imports cleanup at
    module level, so a top-level import here would be a cycle.
    """
    from source import db

    positions_df = positions.copy()
    positions_df['date'] = date
    out_cols = list(positions_df.columns) + ['Market_Value_SGD', 'P_L_SGD']
    if positions_df.empty:
        # pandas calls apply(axis=1) ONCE with a dummy all-NaN row on an
        # empty frame (dtype inference) and discards the result; that dummy
        # would hit the conversion path with a NaN currency. Return the
        # correctly-shaped empty frame (same column names; dtypes are
        # irrelevant for a zero-row insert) before any .apply(axis=1).
        return positions_df.reindex(columns=out_cols)
    positions_df['Market_Value_SGD'] = positions_df.apply(
        lambda row: db.value_in_sgd(row['Market_Value'], row['Currency'], date),
        axis=1,
    )
    positions_df['P_L_SGD'] = positions_df.apply(
        lambda row: db.value_in_sgd(row['P_L'], row['Currency'], date),
        axis=1,
    )
    # Same rate for every row: fx.rate_on memoises (pair, date) per process,
    # so each row above resolved the one dated rate for this snapshot.
    return positions_df


def main():
    return 0

if __name__ == "__main__":
    main()