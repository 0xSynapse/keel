---
name: keel-daily-monitor
description: >
  Execute Keel's deterministic daily/weekly multi-asset monitoring patrol, macro liquidity capture,
  catalyst calendar scan, stale-level audit, and privacy-safe morning briefing
  (每日投研巡检、定时监控、催化剂日历、异常告警、早报生成).
  Use for scheduled monitoring runs, morning market briefings, or updating PostgreSQL `metric_history` via `fetch.py`.
  See `references/manual-enrichment.md` for fields marked `collection: manual`.
---

# Keel Daily Monitor

Run a repeatable daily or scheduled monitoring pass that records deterministic telemetry, surfaces triggered alerts and near-term catalysts, and avoids leaking private balances.

## Prerequisites & Exit Codes

- Confirm active config/assets path (`KEEL_HOME` or `monitor/config.yaml`) and PostgreSQL status (`keel db status` if `--record-db` is used).
- `python3 monitor/fetch.py --record-db` exits **non-zero (`1`)** if PostgreSQL persistence fails (while still emitting JSON telemetry to stdout). Never ignore a non-zero exit when `--record-db` is set.
- `keel dash --watch` defaults to a `300`-second interval and refetches live external quotes on every cycle.

## Daily Patrol Procedure

1. **Run Deterministic Collector**
   - With PostgreSQL telemetry persistence (`metric_history` + `macro_snapshots`):
     ```bash
     python3 monitor/fetch.py --config monitor/config.yaml --prev monitor/snapshots/latest.json --record-db --with-macro
     ```
   - CLI-only quick patrol (when running against a Homebrew install or single-command checks):
     ```bash
     keel macro --live --save --json
     keel alerts --live
     keel cal --days 14
     keel list
     ```
2. **Inspect Output & Hygiene Signals**
   - Check `keel alerts --live` for `RED` / `GREEN` rule triggers and inspect `diffs.watched_address_changes` / `recent_gateway_transfers` in `fetch.py` output.
   - Check `keel list` / `keel check` for `STALE LEVELS` warnings on configured support/breakout prices; refresh outdated targets via `keel set <id> --support ... --breakout ...`.
   - Check `keel cal --days 14` for upcoming token unlocks, equity earnings, FOMC, CPI, and NFP events.
3. **Optional Portfolio Drift Summary (Privacy-Safe)**
   - Only if the user maintains a local book and wants weight/drift context in the briefing:
     ```bash
     keel portfolio --weights-only --json
     ```
   - **Hard Privacy Rule**: include only weight `%`, tier allocation, target drift, and guardrail breaches — **never** include absolute USD balances, share counts, or cost basis in generated snapshots or daily markdown reports.
4. **Optional Manual Web Enrichment**
   - Deterministic `fetch.py` does **not** fetch `web_enrichment` metrics (`"collection": "manual"`, such as ETF net flows, Fear & Greed Index, Forward P/E, or DeFi TVL) or Core PCE / Unemployment. Follow [references/manual-enrichment.md](references/manual-enrichment.md) if the user wants web-enriched commentary.

## Integrity & Anti-Bypass Guardrails

- **Never fabricate missing metrics**: if an exchange, RPC, Yahoo chart, or SEC feed fails or markets are closed, record `null` / `N/A (<reason>)` (or note weekend/holiday close).
- **Never bypass anti-bot or Cloudflare gates**: do not call blocked endpoints directly or attempt to defeat Cloudflare/CAPTCHA challenges.
- **Tiered confirmation**:
  - **Autonomous (read-only)**: `macro`, `alerts`, `cal`, `list`, `check`, `portfolio --weights-only`, `report --list`.
  - **Direct on scheduled/requested patrol**: `fetch.py --record-db --with-macro`, `keel macro --live --save`.
  - **Require confirmation**: any `trade` action or destructive asset removal (`keel remove`).
