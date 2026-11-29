# Stock Portfolio project


## Architecture

- Data pipeline: moomoo OpenD -> cleaning -> main.py -> SQLite (`db/moomoo_portfolio.db`).
- `main.py` is the SINGLE writer. The Streamlit dashboard is read-only.
- Two output layers on the SAME database:
  1. Streamlit dashboard (operational): `streamlit_app.py`
  2. Power BI analysis/reporting: `source/export_powerbi.py` ->
     `powerbi/export/*.csv`, `powerbi/PowerBI` PBIP project files with images
- Two currencies only; one FX pair. Rates come from FRED `DEXSIUS` (noon
  USD/SGD) in `fx_rate`. Resolve ONLY via `fx.rate_on(date)` or
  `db.value_in_sgd(...)`: exact date, else most recent prior, else RAISE.
  Never assume 1.0, never use intraday yfinance in a stored path.
- `positions.Market_Value_SGD` / `P_L_SGD` use the snapshot date's rate.
  Snapshot totals, `Portfolio_Percent`, `net_cashflow` (drives NAV/units) and
  `income_by_date` use the same rate, so they reconcile. Each run prints a
  consistency line; a delta there is a defect, not an FX spread.
- `realised_pnl_table` is derived FIFO, rebuilt in full each run. A sell not
  covered by log BUYs is `avg_cost` or `basis_unknown` (NULL P&L) — never
  dropped, never zero-filled.

## Credentials

- Secrets live in the OS keyring (Windows Credential Manager / Keychain /
  Secret Service). Resolve them ONLY via `config.credentials.get_secret(field)`.
  Never read `os.getenv` for a secret in new code, and never print a resolved value.
- Setup: `python -m config.credentials setup` | `status` | `clear`
- The env vars (`MOOMOO_LOGIN_ACCOUNT`, `MOOMOO_LOGIN_PWD`, `MOOMOO_RSA_KEY`) are
  the headless/CI fallback only.
- `.env` holds NON-SECRET config only (`START_DATE`, `OPEND_DIR`).
- `OpenD.example.xml` is committed (template, placeholders only). `OpenD.xml` is
  GENERATED at runtime from that template + the keyring, contains the password,
  and is gitignored.

## Power BI export contract (Power BI queries depend on it)

- Command: `pipenv run python -m source.export_powerbi` (add `--no-enrich` to skip
  yahoo sector/industry lookups; the daily batch uses `--no-enrich`).
- Eight CSV files exported: dim_date, dim_symbol, fact_snapshots, fact_positions,
  fact_cashflow, fact_trades, fact_benchmark, fact_prices.
- `fact_prices` grain: one Close per ever-held equity per market day, windowed to
  snapshot inception; columns `Date, Symbol, Close`. Sourced from
  `symbol_price_history` (yfinance, auto-adjusted), refreshed by the daily batch
  (`update_symbol_prices_for_positions` in main.py update_db).
- `powerbi/symbol_meta.json` caches yfinance sector/industry (regenerable,
  gitignored).

## Conventions

- The dashboard is read-only. `main.py` is the only writer; refresh is the
  scheduled batch (run_daily.bat). No sidebar, no refresh button.

## Power BI learning project

- The user must do ALL Power Query / DAX / modeling / visual work hands-on.
- Agent helps user learn, data plumbing if needed
- The learning path lives in `powerbi/POWERBI_ROADMAP.md`
- Learning journal: `powerbi/PowerBI/NOTES.md` — written by the USER only (agent may
  not ghostwrite it).
- Checkpoint screenshots live in `powerbi/PowerBI/Media/`.
