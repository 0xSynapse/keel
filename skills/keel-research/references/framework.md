# Keel 4-Layer Institutional Research Framework Reference

Use this reference when interpreting `keel` valuation, regime, and archetype outputs.

## Layer 1: Macro Liquidity & Regime Valve

- **Net Liquidity**: `SOMA - TGA - ON RRP` (NY Fed SOMA, US Treasury DTS Operating Cash Balance, NY Fed ON RRP).
- **Default US2Y Regime Classification** (overridable via `macro.thresholds` in `config.yaml`):
  - `Tightening` (`0.7x`): `US2Y >= 4.25%` **or** (`MOVE >= 100` and 30D Net Liquidity delta `< 0`).
  - `Easing` (`1.0x`): `US2Y < 3.75%` **and** `MOVE < 90` **and** (30D Net Liquidity delta is `>= 0` or unavailable).
  - `Neutral` (`0.9x`): all intermediate or conflicting states.
- **Data Caveats**:
  - Live `US2Y` uses Yahoo Finance `2YY=F` (2Y Treasury futures proxy, not cash yield).
  - `core_pce_yoy_pct` and `unemployment_pct` come from snapshots/manual configuration, not the live API collector.

## Layer 2: Asset Archetypes & Valuation Anchors

- **Equities**:
  - `equity_growth`: SEC EDGAR XBRL TTM/FY FCF + shares + net debt -> Reverse DCF (`keel calc rdcf`) solving market-implied 5Y FCF CAGR across WACC bands (`8%–12%`).
  - `equity_value_dividend`: FCF yield, payout sustainability, and 52W mean-reversion triggers (`near_52w_low_pct`).
  - `equity_etf_macro`: Macro benchmarks (`SPY`, `QQQ`). No SEC XBRL 10-K filings; rely on price levels, 52W range, and cross-asset ratios (`keel ratio nvda/spy`).
- **Digital Assets**:
  - `monetary_scarcity` (`btc`, `strk`, `zec`): Hard-cap credibility, unlock schedules (`unlock_schedule.dates`), issuer/foundation wallet flows.
  - `platform_ecosystem` (`eth`): Activity, staking/exit queue dynamics, ecosystem fee accrual.
  - `cashflow_buyback` (`near`): Fee generation vs. inflation emissions — `DAAY = (Annual_Fees * Take_Rate - Annual_Emissions) / FDV` (`keel calc daay`, `keel calc buyback`).

## Layer 3 & 4: Deterministic Signals vs. Manual Enrichment

- Deterministic `fetch.py` / `keel check` covers live spots, 52W ranges, EVM/Solana RPCs, GitHub commit/README diffs, Discourse topics, and Snapshot proposals.
- Fields under `web_enrichment` marked `"collection": "manual"` (e.g., US spot ETF net flows, Fear & Greed Index, Forward P/E, DeFi TVL, funding rates) are never collected automatically by `fetch.py`.
