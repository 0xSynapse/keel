---
name: keel-research
description: >
  Conduct institutional buy-side investment research, macro liquidity regime checks, SEC EDGAR Reverse DCF,
  tokenomics DAAY/buyback valuation, cross-asset relative-value ratios, and watchlist management with the
  `keel` CLI (投研分析、宏观流动性阀门、逆向DCF估值、代币经济DAAY与回购分析、跨资产比价、监控清单维护).
  Use when analyzing crypto or equity tickers, checking live quotes/catalysts, or managing Keel asset profiles.
  Do not use for trade execution or private book balances (use `keel-portfolio`) or red-team IC debates (use `keel-ic-debate`).
---

# Keel Research

Run buy-side equity and crypto analysis in deterministic layer order using the local `keel` CLI. Prefer `--json` whenever structured parsing is needed.

## Prerequisites & Exit Codes

- If `keel` is missing from `PATH`, or if you need remote `keel serve` HTTP/MCP endpoints instead of the local CLI, switch to `keel-setup`.
- Operating-company SEC Reverse DCF (`keel calc rdcf`) requires `KEEL_SEC_USER_AGENT` (e.g. `export KEEL_SEC_USER_AGENT="Example Research research@example.com"`). ETFs (`SPY`, `QQQ`) and non-US tickers (e.g. `0700.HK`) lack US SEC XBRL 10-K filings — pass `--fcf` and `--market-cap` manually or use `--no-verify` when adding.
- **Exit codes**: `0` ok, `1` runtime failure, `2` invalid arguments or missing required env var (such as `KEEL_SEC_USER_AGENT`), `3` network allowlist / policy block.

## Core 4-Layer Research Workflow

Follow this top-down sequence rather than quoting a ticker in isolation (see [references/framework.md](references/framework.md) for threshold formulas and archetypes):

1. **Macro Liquidity Valve (Risk-Asset Beta Ceiling)**
   ```bash
   keel macro --live --json
   keel history macro --days 30 --json
   ```
   - Classifies `Tightening` (`0.7x`), `Neutral` (`0.9x`), or `Easing` (`1.0x`) from US Net Liquidity (`SOMA - TGA - ON RRP`), `US2Y` (Yahoo `2YY=F` futures proxy), `MOVE`, and `DXY`.
   - `Core PCE` and `Unemployment` are snapshot/config fields (`n/a (not in live feed)` when unpopulated).

2. **Valuation & Relative Value**
   - US operating equity (Reverse DCF from SEC EDGAR XBRL + live spot):
     ```bash
     keel calc rdcf NVDA --json
     ```
   - Crypto tokenomics dilution & buyback coverage:
     ```bash
     keel calc daay strk --fdv 650000000 --annual-fees 2000000 --take-rate 0.5 --annual-emissions 24000000 --json
     keel calc buyback near --daily-fees 20000,50000,100000 --take-rate 0.5 --daily-emissions 120000 --json
     ```
   - Cross-asset ratio monitor:
     ```bash
     keel ratio nvda/spy --json
     keel ratio eth/btc --low 0.03 --high 0.05 --json
     ```

3. **Asset Check, Quotes & Watchlist Hygiene**
   ```bash
   keel list
   keel show strk --json
   keel check strk --json
   keel quote NVDA 0700.HK SOL
   ```
   - If `keel list` or `keel check` emits `STALE LEVELS`, refresh levels via `keel set <id> --support <S1> --breakout <B1>` (automatically stamps `price_levels_updated`).

## Watchlist Administration

- Add crypto or equity profiles zero-JSON-edit:
  ```bash
  keel add equity AAPL --support 210 --breakout 260
  keel add crypto ZEC --no-verify
  ```
- Update thresholds, schedules, repos, or forums:
  ```bash
  keel set btc --support 45000 --breakout 60000
  keel enable spy
  keel disable zec
  ```
- Always inspect `keel show <id> --json` before modifying an unfamiliar card.

## Integrity & Confirmation Guardrails

- **Never fabricate missing metrics**: if an upstream feed returns `null` or fails, report `N/A (<reason>)` and never fill in stale training-memory figures.
- **No private holdings**: keep reports focused on public telemetry and valuation; route sizing or book holdings questions to `keel-portfolio`.
- **Tiered confirmation**:
  - **Autonomous (read-only)**: `macro` (without `--save`), `history`, `calc`, `ratio`, `list`, `show`, `check`, `quote`, `dash --no-color`.
  - **Direct on user request**: `macro --live --save`, `add`, `set`, `enable`, `disable`.
  - **Require explicit confirmation**: restate the exact target asset ID before running `keel remove <id>`.
