# Manual Enrichment Checklist (`collection: manual`)

`monitor/fetch.py` only collects deterministic feeds (Binance/DeFiLlama/Yahoo spots, NY Fed SOMA/ON RRP, Treasury TGA, EVM/Solana RPCs, GitHub, Discourse, Snapshot). Fields marked `"collection": "manual"` in asset cards must be gathered separately (e.g., via web search) and dated clearly.

## By Asset Archetype

- **`monetary_scarcity`** (`btc`, `strk`, `zec`, etc.):
  - `btc`: Latest US spot ETF net flow + exact `flow_date` (`YYYY-MM-DD`), Crypto Fear & Greed Index (`0–100`), `eth_btc = eth.price_usd / btc.price_usd`.
  - `strk`: Staked STRK / APY / validators, BTC staking TVL, `strkBTC` supply, DeFi TVL, stablecoin supply, perp OI, 8h funding rate.
- **`platform_ecosystem`** (`eth`, etc.):
  - Latest US spot ETF net flow + exact `flow_date`, validator exit queue (ETH), DeFi TVL / stablecoins.
- **`cashflow_buyback`** (`near`, etc.):
  - Protocol trailing 30D fees, cumulative volume, Confidential TVL, annualized buyback vs. emission coverage (`keel calc daay` / `keel calc buyback`).
- **`equity_growth` / `equity_value_dividend` / `equity_etf_macro`** (`nvda`, `spy`, `qqq`):
  - Forward P/E or trailing P/E, latest quarter revenue YoY / gross margin / management guidance, ETF daily fund flows, next scheduled earnings date (if `earnings_schedule.dates` is empty — save via `keel set <id> --earnings YYYY-MM-DD`).
  - On market-closed weekends/holidays, carry forward the last close and mark `Market Closed`.

## Macro Fields Not in `keel macro --live`

- `keel macro --live` fetches live `SOMA`, `TGA`, `ON RRP`, `US2Y` (`2YY=F` futures proxy), `US10Y`, `MOVE`, and `DXY`.
- `Core PCE YoY` and `Unemployment %` print `n/a (not in live feed)` unless present in a snapshot — check official BLS/BEA releases around scheduled dates rather than inventing figures.
