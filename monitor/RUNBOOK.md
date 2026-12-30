# Daily Portfolio & Macro Monitor Runbook (Crypto + Equities)

Execution playbook for the scheduled daily monitoring agent covering all enabled profiles under `monitor/assets/*.json` + **US Macro Liquidity**. See [FRAMEWORK.md](FRAMEWORK.md) for the 5-layer methodology, 6 valuation archetypes, PostgreSQL ledger, and `Keel` (`keel`) CLI.

## 0. Hard Rules, Privacy Boundary & Confidentiality
1. **Tooling Mode Detection**:
   - Check `<mcp_servers>`: if `aegis-os` is active, use `fs_read`, `fs_write`, `egress_http_request` (**bare URLs only, NO custom headers**, strictly limited to `allowlisted_hosts` in `config.yaml`), and `workspace_commit` at completion.
   - Otherwise, use native `read_file`, `write_file`, and run:
     `python3 monitor/fetch.py --config monitor/config.yaml --prev monitor/snapshots/latest.json --record-db --with-macro`
     (Use `--record-db` / `keel macro --live --save` when local PostgreSQL is active so historical `metric_history` & `macro_snapshots` accumulate automatically; omit if DB is unavailable. `--record-db` exits non-zero if the PostgreSQL write fails.)
   - **Hard Privacy Rule**: Real position quantities, cost basis, trades, and cash balances live **ONLY in PostgreSQL (`keel` DB)**. **NEVER** write absolute USD balances, shares, or token counts into `snapshots/*.json` or `reports/*.md`. If portfolio drift is included in daily reports, run `keel portfolio --weights-only` and display **weight % / target deviation only**.
   - **NEVER** call `api.coingecko.com`, `eth.blockscout.com` (gated by Cloudflare challenge), or other unlisted endpoints directly — never attempt to bypass anti-bot/Cloudflare gates.
   - **NEVER** fabricate numbers when a source fails or markets are closed — record `null` and state `N/A (原因)`.
   - **NEVER** include private DMs or unpublished communication in any external search query or committed report.

---

## 1. Load Previous State & Enabled Assets
1. Read `monitor/config.yaml` and inspect enabled asset cards in `monitor/assets/*.json` (skipping `_*` templates and `"enabled": false` profiles).
2. Read `monitor/snapshots/latest.json` (previous day's baseline `prev`).
3. Check whether `snapshots/<YYYY-MM-DD of today minus 7 days>.json` exists; if present, read it for 7d comparisons (otherwise compare against available baseline and label exact day count).

---

## 2. Fetch Deterministic JSON + Enrich Market & Macro Metrics
1. **Deterministic Plugin Execution (`fetch.py`)**:
   - `fetch.py` dynamically executes adapters for every enabled asset profile in `monitor/assets/*.json`:
     - **Batched Crypto Spot**: Binance 24h ticker with `coins.llama.fi` fallback into `spot.<id>` and `assets.<id>.spot`.
     - **Equities / ETFs Spot**: Yahoo Finance v8 chart API (`query1` with `query2` fallback) for any asset with `"asset_class": "equity"`, fetching live price, native `currency` (`USD`/`HKD`/etc.), 1D change %, volume, and 52-week range.
     - **Ethereum L1 State & Logs (`eth_rpc`)**: Direct head-state `eth_call` (`totalSupply` / `balanceOf`), `eth_blockNumber`, `eth_gasPrice`, and chunked `eth_getLogs` for `evm_erc20` gateway/large-delta inspection (`>= gateway_transfer_min`).
     - **GitHub & Discourse Forums**: Commits, watched file SHA256/status-table diffs (`README.md`), and Discourse topic increments + keyword hits per asset.
   - **Transfer Audit Rule (`recent_gateway_transfers`)**: Always inspect `diffs.recent_gateway_transfers` (and `assets.<id>.diffs`) alongside `watched_address_changes`.
2. **Archetype Web Enrichment via `search_web`** (manual research fields; `fetch.py` does not collect them):
   - Asset cards mark these fields with `web_enrichment.collection: "manual"`.
   - **`monetary_scarcity` assets** (`btc`, `strk`, plus any enabled e.g. `zec`):
     - If `web_enrichment.etf: true`: Latest US trading day ETF net flows & exact **`flow_date` (`YYYY-MM-DD`)**. Manual.
     - `btc`: Fear & Greed Index (0–100). Manual. Compute `eth_btc = eth.price_usd / btc.price_usd` when `eth` is enabled.
     - `strk`: Staked STRK (**StakingRewards** primary), APY, validators, BTC staking TVL, `strkBTC` supply, DeFi TVL, stablecoins, perp OI & 8h funding rate. Manual.
   - **`platform_ecosystem` assets** (`eth`, etc.):
     - `eth`: Latest US spot ETF net flows + exact `flow_date`, validator exit queue (ETH). Manual.
   - **`cashflow_buyback` assets** (`near`, etc.):
     - `near`: Market cap, `NEAR Intents` cumulative volume & trailing 30d gross fees, Confidential TVL. Manual. Compute `est_annual_buyback_usd`, `est_annual_inflation_usd`, and `buyback_inflation_coverage_pct`.
   - **Equity assets** (`equity_growth`, `equity_value_dividend`, `equity_etf_macro`; seed cards include `spy`, `qqq`, `nvda`):
     - When any equity asset is enabled, query latest Forward P/E / PE_TTM, latest quarter revenue YoY / guidance or dividend yield, next scheduled earnings date (if not already populated in `earnings_schedule`), and major overnight catalysts. Manual. On market-closed weekends/holidays, carry forward the latest close and note `休市`.
     - BTC/ETH `price_levels` in seed cards are historical examples. If `keel list` / `keel check` prints `STALE LEVELS`, refresh support/breakout before treating distance-to-level as a live signal.
   - **Macro**: Daily **US2Y**. Live `keel macro --live` currently uses Yahoo `2YY=F`, an unofficial 2-year Treasury futures proxy. Query Core PCE / Unemployment / FOMC decision only when a scheduled date in `upcoming_events` occurred in the last 48h or is within 3 days; otherwise carry forward `prev.macro`. Snapshot `keel macro` prints `n/a (not in live feed)` when PCE or unemployment is absent.

---

## 3. Apply State Rules & Evaluate Red/Green Thresholds
1. **Weekend / US Market Holiday ETF Streak Rule (CRITICAL)**:
   - Compare fetched `flow_date` against `prev.<asset>.etf.flow_date`.
   - **ONLY if `flow_date > prev.flow_date`**: update `streak_days` and `net_flow_usd`; otherwise preserve `prev.streak_days` and `prev.net_flow_usd` unchanged, displaying `休市/沿用 MM-DD`.
2. **Event Countdowns**: `fetch.py` computes `unlock_countdown` (crypto unlocks `<= 3d` -> RED) and `earnings_countdown` (equity earnings `<= 5d` -> RED).
3. **Alert Classification (`NEW` vs `ONGOING`, `P0-RED` 🔴 vs `P0-GREEN` 🟢)**:
   - Merge deterministic `assets.<id>.alerts` from `fetch.py` (`price_levels`, `near_52w_low`, `unlock_imminent`, `earnings_imminent`, role-based on-chain, GitHub README, forum keyword hits) with web-enriched thresholds (ETF streaks, ETH exit queue, NEAR buyback coverage, BTC Fear & Greed `<20`, Macro rates, and equity guidance/valuation alerts).
   - Store triggered alert IDs in `snapshot.active_alerts`. Compare against `prev.active_alerts` to tag **`NEW`** vs **`ONGOING`**.
4. **Distill New Commits & Forum Posts**: Summarize any `diffs.new_commits` / `diffs.forum_*` concisely in 1 Chinese line inside Section 3.

---

## 4. Persist Snapshot & Write Report
1. Write `monitor/snapshots/YYYY-MM-DD.json` (with `assets.<id>` populated for all enabled crypto & equity assets).
2. Write byte-identical `monitor/snapshots/latest.json`.
3. Write `monitor/reports/YYYY-MM-DD.md` using the fixed **4-section, ≤1 screen (~25–55 lines)** Chinese template below (one row per enabled asset in Section 2; show native currency `USD`/`HKD`, 52W range, and earnings countdown for any enabled equity):

```markdown
# 4+1 资产监控日报 · YYYY-MM-DD (CET)

## 1. 今日红绿灯总览
- **[NEW 🟢/🔴]** （仅列出今日新增/增量触发的 P0 警报；若无则写：`⚪ 今日无新增 P0 异动，静默持有。`）
- **持续警戒（ONGOING）**：（将昨日已在触发、今日延续的状态压缩为 1 行灰调提示；若无则省略）

## 2. 多资产快照对比
| 资产 | 现价 | 24h/1D | 7d | 核心指标 | 距关键阈值 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **STRK** | ... | ... | ... | ... | ... |

## 3. 链上巨鲸 · 财报/基本面 · 代码/论坛 Diff
- **L1 巨鲸/通道/CEX**：列出全部启用的链上资产的异动与常规内部划转；末句标注 `其余 N/M 个监控地址 0 变动`。
- **生态基本面 / 股市财报**：汇总 STRK L2/OI/费率，以及任何启用股票/ETF 的 52W 区间、PE 与财报倒计时。
- **GitHub & 论坛**：各启用资产的最新 commit、`README.md` 状态表 Diff、论坛新帖/关键词命中。

## 4. 今日行动提示 & 宏观闹钟
- **宏观基线**：Core PCE x.x% | 失业率 x.x% | **US2Y x.xx%** vs Fed 4.00–4.25% | 下一事件：MM-DD ...（剩 x 天）
- **行动一句话**：（克制、具体、仅基于触发信号；无信号则提示继续静默定投/观察边界）
```

4. If `aegis-os` MCP is active, call `workspace_commit` on the created snapshot and report files.

---

## 5. Notify & Reply
1. **Feishu Gate**: Read `config.yaml` `notifications.lark_im`. **ONLY** if `enabled: true` AND `target_id` is non-null, send a compact alert/summary card via `lark-im`. When `enabled: false`, do **NOT** call any Feishu tool.
2. **Concise Terminal Reply**: Output a 3–5 line Chinese summary stating only `NEW` P0 alerts (or `今日无新增 P0 异动，静默持有`), key snapshot deltas, and a clickable `file://` link to `monitor/reports/YYYY-MM-DD.md`.
