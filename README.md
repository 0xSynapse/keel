<div align="center">
  <img src="assets/keel-icon.svg" alt="Keel Icon" width="88" height="88" />
  <h1>Keel</h1>
  <p>
    <strong>Zero-dependency multi-asset investment research, valuation, and portfolio risk terminal.</strong>
  </p>
  <p>
    <a href="https://github.com/0xSynapse/keel/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/0xSynapse/keel/ci.yml?branch=main&style=flat-square&label=CI" alt="CI Status" /></a>
    <a href="https://github.com/0xSynapse/keel/releases/tag/v3.3.0"><img src="https://img.shields.io/badge/release-v3.3.0-0284C7?style=flat-square" alt="Release v3.3.0" /></a>
    <img src="https://img.shields.io/badge/python-3.11%2B-334155?style=flat-square" alt="Python 3.11+" />
    <img src="https://img.shields.io/badge/core%20pip%20deps-0%20(optional%20extras)-0F766E?style=flat-square" alt="Zero core pip dependencies" />
    <img src="https://img.shields.io/badge/storage-PostgreSQL%2014--17-1E293B?style=flat-square" alt="PostgreSQL 14-17" />
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-475569?style=flat-square" alt="MIT License" /></a>
  </p>
  <p>
    <a href="#overview">Overview</a> ·
    <a href="#architecture">Architecture</a> ·
    <a href="#capabilities">Capabilities</a> ·
    <a href="#quick-start">Quick Start</a> ·
    <a href="#hands-on-tutorial">Tutorial</a> ·
    <a href="#command-reference">Command Reference</a> ·
    <a href="#public-agent-server">Agent Server (MCP · A2A · HTTPS)</a> ·
    <a href="#benchmark--scorecard">Benchmark &amp; Scorecard</a> ·
    <a href="#security--privacy">Security &amp; Privacy</a> ·
    <a href="#enterprise-deployment">Deployment</a>
  </p>
</div>

---

## Overview

**Keel** is an institutional-grade investment research and portfolio risk workbench designed for multi-strategy desks, fundamental analysts, and family offices operating across global equities, ETFs, macro liquidity, and alternative/digital assets.

Named after a vessel's ballast keel, it enforces structural discipline beneath high-conviction capital allocation: every valuation model, macro liquidity check, position-sizing calculation, and Investment Committee (IC) red-team review runs directly on **primary-source data** inside a **zero-third-party-dependency Python runtime**, with all confidential book records strictly isolated inside self-hosted **PostgreSQL**.

```text
$ keel macro --live --save
Live Macro Liquidity & Regime (2026-12-29T14:50:18Z)
----------------------------------------------------------------------------
  Regime           : Tightening (multiplier=0.7x)
                     - US 2Y yield 4.82% >= 4.25%
  Fed SOMA Assets  : $6.374T  (asOf 2026-12-23)
  Treasury TGA     : $877.33B (asOf 2026-12-24)
  NY Fed ON RRP    : $850.00M (asOf 2026-12-28)
  Net Liquidity    : $5.495T
  US2Y / US10Y     : 4.82% (yahoo:2YY=F)  |  5.066%
  MOVE / DXY       : 88.952  |  106.372

$ keel calc rdcf NVDA
Reverse DCF: NVDA (NVIDIA CORP)
--------------------------------------------------------------------------
  SEC Basis (TTM, end=2026-10-25): Rev $361.81B | OpM 66.08% | FCF $148.72B | NetDebt $3.28B
  Market Cap: $3.404T | EV: $3.408T | Base FCF: $148.72B
  Implied 5Y FCF CAGR (WACC=10.0%, g_inf=3.0%): +13.73%  | EV/FCF: 22.91x | TV Share: 75.86%
  WACC Sensitivity:
    - WACC  8.0% -> Implied CAGR  +5.43% (TV 79.69%)
    - WACC 10.0% -> Implied CAGR +13.73% (TV 75.86%)
    - WACC 12.0% -> Implied CAGR +20.68% (TV 72.55%)
```

### Why Institutions Adopt Keel

| Pillar | Institutional Requirement | How Keel Solves It |
| :--- | :--- | :--- |
| **Supply-Chain Minimalism** | Fast InfoSec approval without auditing dozens of transitive PyPI packages | 100% Python 3.11+ standard library + system `psql` CLI (`0` `pip` dependencies) |
| **Book Sovereignty & Privacy** | Confidential positions, cost basis, and execution ledgers must never touch Git, Markdown reports, or external LLMs | Real holdings reside exclusively in your self-hosted PostgreSQL database; reports & AI prompts strip USD balances automatically (`--weights-only`) |
| **Primary-Source Provenance** | Avoid opaque data-vendor black boxes and unverified secondary commentary | Direct integration with NY Fed SOMA/RRP, US Treasury Fiscal Data, SEC EDGAR XBRL, Yahoo Finance, GitHub, and governance endpoints |
| **Reproducible IC Governance** | Auditable decision trail tying macro state, thesis assumptions, and red-team challenges together | Deterministic `SHA-256` Context Vaults + PostgreSQL thesis/invalidation registry + structured 3-stage Bull / Bear / Risk Judge logs |

---

## Architecture

Keel cleanly separates **stateless primary-source ingestion**, **self-hosted book storage**, and **sanitized research/reporting outputs**:

```mermaid
flowchart LR
    Sources["Primary Public Sources\n(NY Fed · US Treasury · SEC EDGAR · Markets · Governance)"] --> Engine["Keel Stdlib Engine\n(macro · sec_edgar · valuation · portfolio · debate)"]
    Engine --> DB["Self-Hosted PostgreSQL\n(positions · trades · theses · macro · metrics · debates)"]
    DB --> Terminal["Private Desk Terminal\n(keel portfolio · trade · kelly)"]
    Engine --> Sanitized["Sanitized Research & IC Outputs\n(dash · brief · debate · --weights-only)"]
    DB -. "weights & theses only\n(qty & cost stripped)" .-> Sanitized
```

---

## Capabilities

| Layer | Capabilities | Primary Sources & Models |
| :--- | :--- | :--- |
| **1. Macro Liquidity & Regime Valve** | Computes **US Net Liquidity** (`SOMA - TGA - ON RRP`), tracks sovereign yields and rates volatility (`US2Y`, `US10Y`, `MOVE`, `DXY`), and classifies the active regime (`Tightening 0.7x` / `Neutral 0.9x` / `Easing 1.0x`). Live fetch currently covers those liquidity and rate fields; Core PCE and unemployment remain snapshot/config display fields. Live US2Y uses Yahoo `2YY=F`, an unofficial 2-year Treasury futures proxy rather than the cash yield | NY Fed SOMA API, NY Fed ON RRP API, US Treasury DTS Operating Cash Balance API, Yahoo Finance (`^MOVE`, `DX-Y.NYB`, `^TNX`, `2YY=F` futures proxy) |
| **2. Valuation & Sizing Workbench** | **Reverse DCF** (solves market-implied 5Y FCF CAGR across WACC sensitivity bands), **Fractional Kelly** position sizing with regime haircut & mandate caps, **Cross-Asset Ratios**, **DAAY**, and **Buyback Sensitivity** | SEC EDGAR `company_tickers.json` & XBRL `companyfacts` (`TTM` / `FY` revenue, OpM, OCF, CapEx, FCF, net debt) |
| **3. Private Book Ledger & Guardrails** | Multi-book PostgreSQL double-entry ledger (`buy`, `sell`, `deposit`, `withdraw`, `ledger rebuild`) with cash settlement, overdraft/margin warnings, strict-cash mode, multi-currency FX attribution (`fx sync/set/list`), rebalance deadbands, and hard mandate limits | Self-hosted PostgreSQL 14–17 (or managed instance via `KEEL_DATABASE_URL`, optional `[postgres]` `psycopg` driver) + Frankfurter ECB FX & Yahoo FX fallback |
| **4. Multi-Asset Signal & Catalyst Engine** | Monitors global equities, ETFs, and alternative/digital assets (`52W` ranges, earnings/unlock countdowns, repository & status-table diffs, governance forums, Snapshot polls, and optional EVM/Solana telemetry) | Yahoo v8 Chart, GitHub API, Discourse, Snapshot GraphQL, Binance, DeFiLlama, configurable multi-chain RPCs |
| **5. IC Context Vault & Red-Team Debate** | Compiles an immutable, holdings-free Context Vault (`16-char SHA-256 context_hash`) and runs a 3-stage **Bull -> Bear (thesis falsification) -> Risk Judge** debate with fail-closed pre-egress DLP scanning, `KEEL_LLM_BASE_URL` local/ZDR gateway support, and mandatory `llm_audit_log` archival | Official HTTPS endpoints (API keys via HTTP headers), local Ollama/vLLM or Azure/OpenAI-compatible gateways, or air-gapped `--manual` prompt export |
| **6. Desk Terminal Dashboard** | Live ANSI terminal dashboard summarizing macro regime, net liquidity, asset pricing, distance to key price levels, book weight vs. target, triggered alerts, and 14-day catalysts | Pure stdlib ANSI renderer (`keel dash --watch`, default 300s; each refresh fetches live external quotes) |

---

## Quick Start

### 1. Install CLI

**macOS via public Homebrew Tap (Recommended):**

```bash
brew tap 0xSynapse/keel
brew install 0xSynapse/keel/keel
keel --version
```

**Python (`pip`) with zero core dependencies or optional extensions:**

```bash
git clone https://github.com/0xSynapse/keel.git
cd keel
pip install .                # Core stdlib CLI (0 third-party deps)
# Optional extensions:
pip install ".[postgres]"    # Fast native psycopg driver
pip install ".[all]"         # psycopg + numpy quant extras
```

**Direct from source (macOS / Linux):**

```bash
git clone https://github.com/0xSynapse/keel.git
cd keel
./monitor/keel --version
```

*(See [HOMEBREW.md](HOMEBREW.md) for dedicated Homebrew tap publishing and upgrade workflows.)*

### 2. Provision PostgreSQL

Keel persists book records, theses, macro snapshots, metric history, and IC debates in PostgreSQL (default URI: `postgresql:///keel`):

```bash
brew install postgresql@17 && brew services start postgresql@17
createdb keel
keel db migrate
keel db status
```

When installed via Homebrew, `keel` bootstraps `~/.config/keel/` automatically on first run from packaged seed templates. In shared team environments, point `KEEL_HOME` to a version-controlled watchlist directory and `KEEL_DATABASE_URL` to your PostgreSQL server.

---

## Hands-On Tutorial

Run this end-to-end walkthrough inside an isolated PostgreSQL sandbox (`keel_demo`) so your live ledger remains untouched.

### Step 0: Provision an Isolated Sandbox Database

```bash
keel --version
createdb keel_demo
export KEEL_DATABASE_URL="postgresql:///keel_demo"

# Apply versioned migrations (001_initial_schema -> 002_v3_foundation)
keel db migrate
keel db status
```

### Step 1: Sync Daily FX Rates & Capture Macro Regime

```bash
# 1. Fetch official ECB reference FX rates from api.frankfurter.dev
keel fx sync
keel fx list | head -n 15

# 2. Optional manual FX desk override
keel fx set HKD 0.1282
keel fx list | grep HKD

# 3. Fetch live Fed SOMA / Treasury TGA / NY Fed ON RRP liquidity and classify regime
keel macro --live --save
keel history macro --days 30
```

### Step 2: Run Valuation, Watchlist Telemetry & Kelly Sizing

```bash
# 1. Secular equity valuation via SEC EDGAR XBRL Reverse DCF
# SEC fair-access policy requires an organizational User-Agent with a contact email.
export KEEL_SEC_USER_AGENT="Example Research research@example.com"
keel calc rdcf NVDA
keel ratio nvda/spy
keel list --class equity

# 2. Live on-chain / market signal check & tokenomics DAAY calculator (e.g., STRK)
keel check strk
keel calc daay strk \
  --fdv 400000000 \
  --annual-fees 2000000 \
  --take-rate 0.5 \
  --annual-emissions 20000000

# 3. Macro-adjusted 1/4 Fractional Kelly target weight
keel calc kelly nvda --win-prob 0.60 --upside 1.8 --downside 0.30
```

### Step 3: Multi-Book Double-Entry Ledger, FX Attribution & Replay

```bash
# 1. Fund a dedicated desk book (`desk_a`)
keel trade deposit 100000 --book desk_a --note "Initial multi-asset desk allocation"

# 2. Record equity & digital-asset trades (settles `cash` atomically)
keel trade buy nvda --qty 100 --price 140 --fee 2 --target-weight 15 --book desk_a --note "Core AI compute"
keel trade buy strk --qty 50000 --price 0.04 --fee 5 --target-weight 10 --book desk_a --note "L1 thesis tranche"

# 3. Verify strict-cash guard (blocks overdraft atomically with exit code 2)
keel trade buy nvda --qty 5000 --price 140 --strict-cash --book desk_a || echo "Strict-cash blocked overdraft"

# 4. Record non-USD trade (`0700.HK` in HKD): overdraft on `cash:hkd` is permitted by default with a Margin Warning
keel trade buy 0700_hk --qty 10 --price 400 --currency HKD --book desk_a --note "HK tech allocation"

# 5. Inspect mark-to-market NAV, Price vs. FX PnL attribution, rebalance deltas & zero-dollar weights
keel portfolio --book desk_a --rebalance
keel portfolio --book desk_a --base EUR
keel portfolio --book desk_a --weights-only

# 6. Trim a position & verify deterministic ledger replay
keel trade sell strk --qty 10000 --price 0.05 --fee 2 --book desk_a --note "Trim into strength"
keel trade list --book desk_a
keel ledger rebuild --book desk_a
```

### Step 4: Thesis Governance, IC Debate & DLP Compliance Audit

```bash
# 1. Register structured conviction & explicit invalidation criteria
keel thesis set nvda \
  --summary "Datacenter compute moat drives durable FCF conversion" \
  --invalidation "Operating margin < 55% or hyperscaler capex contraction"
keel note nvda "Verified supply-chain lead times; monitoring quarterly capex guidance"
keel thesis show nvda

# 2. Export holdings-free deterministic Context Vault (`SHA-256` hashed)
keel brief nvda

# 3. Run offline IC Bull / Bear / Judge prompt (zero external egress)
keel debate nvda --manual --focus "Stress-test implied 5Y FCF CAGR against custom ASICs"

# Optional Enterprise ZDR / Local Ollama gateway (no API key required for localhost):
#   KEEL_LLM_BASE_URL="http://localhost:11434/v1" KEEL_LLM_MODEL="qwen2.5:14b" keel debate nvda --save
# Cloud LLM calls run fail-closed pre-egress DLP scanning; pass `--ack-dlp` only when overriding intentionally.

# 4. Persist verdict & export compliance audit logs
keel debate save nvda \
  --verdict "HOLD_NEUTRAL" \
  --confidence 68 \
  --bull "Compute moat and FCF conversion remain best-in-class" \
  --bear "Valuation prices in sustained hyperscaler capex expansion"
keel debate list nvda

keel audit list --limit 20
keel audit export --out /tmp/keel_demo_audit.json
```

### Step 5: Live Desk Dashboard & Sandbox Teardown

```bash
# Single render (add `--watch` for continuous desk refresh; default interval 300s)
# Each watch refresh fetches live external quotes.
keel dash --no-color

# Remove temporary sandbox DB & artifacts when finished
unset KEEL_DATABASE_URL
dropdb --if-exists keel_demo
rm -f /tmp/keel_demo_audit.json
```

---

## Command Reference

| Domain | Command | Purpose |
| :--- | :--- | :--- |
| **Database** | `keel db init\|migrate\|status` | Run versioned schema migrations (`001` -> `004`) or inspect connectivity & row counts |
| **FX Rates** | `keel fx sync\|set\|list` | Sync daily ECB reference FX rates (`api.frankfurter.dev`), set overrides, or inspect cached rates |
| **Ledger** | `keel trade buy\|sell\|deposit\|withdraw\|list` / `keel ledger rebuild` | Atomic multi-book double-entry trades (`--book`, `--strict-cash`, `--no-settle-cash`) & deterministic ledger replay |
| **Compliance** | `keel audit list\|export` | Query or export immutable `audit_events` and `llm_audit_log` compliance trails |
| **Portfolio** | `keel portfolio [--book B] [--base CCY] [--rebalance] [--weights-only]` | Multi-currency NAV, Price vs FX PnL split, margin warnings, deadband rebalancing, or zero-dollar weights |
| **Macro** | `keel macro [--live] [--save] [--json]` | Inspect baseline or fetch live SOMA/TGA/RRP net liquidity & rate regime |
| **History** | `keel history <asset\|macro> [--days 30]` | Query persisted historical macro regimes or asset telemetry from PostgreSQL |
| **Valuation** | `keel calc rdcf <ticker>` | Mauboussin Reverse DCF from SEC EDGAR XBRL + live spot (`--wacc`, `--market-cap`, `--fcf`) |
| **Sizing** | `keel calc kelly <id> --win-prob P --upside B --downside A [--book B]` | 1/4 Fractional Kelly adjusted by active macro regime & hard mandate caps |
| **Relative Value** | `keel ratio <base/quote> [--low X] [--high Y]` | Live cross-asset ratio monitor (`nvda/spy`, `eth/btc`, etc.) |
| **Tokenomics** | `keel calc daay <id>` / `keel calc buyback <id>` | Optional digital-asset dilution-adjusted accrual yield & buyback emission coverage |
| **Thesis** | `keel thesis set\|show\|invalidate <id> [--book B]` / `keel note <id> <text> [--book B]` | Structured conviction & invalidation registry with timestamped research notes |
| **IC Review** | `keel brief <id> [--json] [--book B]` / `keel debate <id\|save\|list\|show> [--ack-dlp] [--book B]` | Deterministic Context Vault brief & DLP-guarded Bull/Bear/Judge review |
| **Watchlist** | `keel quote` / `list` / `add` / `set` / `check` / `cal` / `alerts` | Zero-JSON-editing watchlist administration, catalyst calendar & live threshold checks |
| **Terminal UI** | `keel dash [--watch [SEC]] [--no-color] [--book B]` | Live multi-asset & macro desk monitor; `--watch` defaults to 300s and refetches live quotes |
| **Agent Server** | `keel serve [--host 127.0.0.1] [--port 8080]` | Serve HTTPS REST, Remote MCP (`/mcp`), and A2A (`/a2a`) via optional `[server]` extras; requires `KEEL_PUBLIC_API_KEYS` |
| **Agent Skills** | `keel skills list\|path\|install [--target agents]` | Inspect or install bundled AI Agent Skills (`~/.agents/skills/`, Claude Code, Codex, Antigravity) |
| **Evaluation** | `keel eval run\|backfill\|scorecard\|annotate [--book B]` | Run offline benchmark suite, backfill 30/90/180D returns, compute 3D scorecard |

---

## Agent Skills

Keel ships **5 official workflow Skills** under `skills/` (following the open `SKILL.md` standard and `.claude-plugin/marketplace.json`) so coding and research agents follow buy-side discipline, fail-closed FX/DLP rules, and `--weights-only` privacy boundaries automatically:

| Skill | Workflow Scope |
| :--- | :--- |
| **`keel-research`** | Macro liquidity regime (`macro --live`), Reverse DCF, DAAY/buyback, relative ratios, watchlist hygiene (`STALE LEVELS`) |
| **`keel-ic-debate`** | Falsifiable theses, Context Vault briefs, DLP-guarded Bull/Bear/Judge debates (`--save` / `--manual`), eval scorecards |
| **`keel-portfolio`** | Multi-book PostgreSQL double-entry trades, ECB FX sync, rebalancing guardrails, Fractional Kelly sizing (`--weights-only` safe) |
| **`keel-daily-monitor`** | Deterministic scheduled patrols (`fetch.py --record-db`), alerts, catalyst calendar, manual-enrichment checklist |
| **`keel-setup`** | Installation, PostgreSQL migrations, required env vars (`KEEL_SEC_USER_AGENT`), Docker Compose & `keel serve` (REST/MCP/A2A) |

Install with the open CLI, Claude Code marketplace, or Keel's zero-dep installer:

```bash
# 1. Universal open skills CLI
npx skills add 0xSynapse/keel

# 2. Bundled installer (after brew install keel / pip install -e .)
keel skills list
keel skills install --target agents       # ~/.agents/skills/ (use claude | codex | antigravity or --dir PATH)
```

---

## Public Agent Server

Deploy Keel as a public or team-internal research agent supporting **HTTPS REST + OpenAPI**, **Remote MCP (Streamable HTTP)**, and **A2A (Agent2Agent with SSE streaming)** without adding third-party dependencies to the core CLI.

### Tool Surface & Role Isolation

A thin decision-level Domain Facade (`monitor/service/`) exposes **7 public research tools** and keeps **3 owner-only book tools** completely hidden unless both `KEEL_OWNER_API_KEYS` and `KEEL_ENABLE_PRIVATE_API=true` are enabled:

| Scope | MCP / A2A Skill | HTTPS Endpoint | Purpose |
| :--- | :--- | :--- | :--- |
| **Public** | `analyze_asset` | `POST /v1/research/analyze` | Quote, price levels, SEC EDGAR rDCF or on-chain signals, alerts |
| **Public** | `get_macro_regime` | `GET /v1/macro/regime` | Live Fed/Treasury Net Liquidity & regime multiplier |
| **Public** | `evaluate_position_sizing` | `POST /v1/risk/sizing` | Macro-adjusted Fractional Kelly & optional DAAY check |
| **Public** | `compare_assets` | `GET /v1/research/ratio` | Live cross-asset relative ratio & range percentile |
| **Public** | `red_team_thesis` | `POST /v1/research/debate` | Cached, DLP-guarded 3-stage Bull / Bear / Risk Judge debate |
| **Public** | `get_fx_rates` | `GET /v1/fx/rates` | Cached or live ECB reference FX rates |
| **Public** | `get_watchlist_catalysts` | `GET /v1/research/catalysts` | Macro events, earnings/unlock calendar & active alerts |
| **Owner** | `get_portfolio_state` | `GET /v1/portfolio` | Multi-currency NAV, FX attribution, weights (default `weights_only=true`) |
| **Owner** | `record_trade_execution` | `POST /v1/portfolio/trades` | Atomic double-entry trade/cashflow execution |
| **Owner** | `manage_research_thesis` | `POST /v1/portfolio/thesis` | Read/update private theses and research notes |

### Request Body Fields

Public REST and MCP tools use the canonical names in `monitor/service/schemas.py`. Dispatch still accepts legacy aliases `asset_id`, `thesis`, and `qty`.

| Tool | Required fields | Optional fields |
| :--- | :--- | :--- |
| `analyze_asset` / `POST /v1/research/analyze` | `symbol_or_id` | `asset_class`, `include_valuation`, `include_onchain` |
| `get_macro_regime` / `GET /v1/macro/regime` | — | `include_history_days` |
| `evaluate_position_sizing` / `POST /v1/risk/sizing` | `symbol_or_id`, `win_prob`, `upside`, `downside` | `current_weight_pct`, `fdv`, `annual_fees`, `take_rate`, `annual_emissions` |
| `compare_assets` / `GET /v1/research/ratio` | `base`, `quote` | `low`, `high` |
| `red_team_thesis` / `POST /v1/research/debate` | `symbol_or_id` | `thesis_summary`, `invalidation`, `focus`, `use_cache`, `manual_fallback` |
| `get_fx_rates` / `GET /v1/fx/rates` | — | `base_currency`, `currencies`, `refresh` |
| `get_watchlist_catalysts` / `GET /v1/research/catalysts` | — | `days`, `asset_class` |
| `get_portfolio_state` / `GET /v1/portfolio` | — | `book_id`, `base_currency`, `weights_only`, `include_rebalance` |
| `record_trade_execution` / `POST /v1/portfolio/trades` | `side`, `qty_or_amount` | `symbol_or_id`, `price`, `currency`, `fee`, `book_id`, `strict_cash`, `no_settle_cash`, `tier`, `target_weight_pct`, `note` |
| `manage_research_thesis` / `POST /v1/portfolio/thesis` | `action` | `symbol_or_id`, `book_id`, `summary`, `invalidation`, `note_text`, `reason` |

`--book` is accepted by CLI `trade`, `portfolio`, `ledger`, `audit`, `debate`, `thesis`, `note`, `brief`, `calc kelly`, `dash`, and `eval`. Watchlist commands such as `list`, `check`, `quote`, and `macro` are not book-scoped. Public scorecard still aggregates all books because `debate_outcomes` has no `book_id`.

### Protocol Endpoints & Docker Deployment

- **HTTPS REST & OpenAPI**: `GET /health` (`status`, `version`), `GET /v1/eval/scorecard` (requires a public API key), `GET /openapi.json`, `GET /docs` (interactive docs remain enabled), `/v1/*`
- **Rate limits**: per-key RPM / debate RPH counters live in process memory and are not shared across replicas. The UTC daily debate cap reads PostgreSQL and rejects the request if that count cannot be read.
- **Remote MCP (Streamable HTTP)**: `POST /mcp` (`initialize`, `tools/list`, `tools/call`, `resources/list`, `resources/read` including `keel://eval/scorecard`)
- **A2A Protocol**: `GET /.well-known/agent.json`, `POST /a2a` (`tasks/send`, `tasks/sendSubscribe` SSE streaming, `tasks/get`, `tasks/cancel`). `tasks/get` and `tasks/cancel` require the caller to own the task.

```bash
# Local dev server (install optional server extras first: pip install -e ".[server,postgres]")
export KEEL_PUBLIC_API_KEYS="research-token-change-me"
keel serve --host 127.0.0.1 --port 8080

# Containerized deployment with PostgreSQL. Copy .env.example to .env and set
# POSTGRES_PASSWORD plus KEEL_PUBLIC_API_KEYS before starting. Compose publishes
# 8080 on 127.0.0.1 only.
cp .env.example .env
docker compose up --build -d
```

---

## Benchmark & Scorecard

Keel evaluates research quality across a **two-loop verification system** with strict anti-memorization and zero-private-data guarantees:

1. **Offline Regression Suite (`monitor/evals/datasets/golden_v1.json`, 24 cases)**
   - **Anonymized anti-memorization snapshots** (`ASSET_ALPHA`, `PROTOCOL_BETA`), frozen SEC EDGAR / macro / on-chain grounding cases, and adversarial DLP / invalidation checks.
   - **3-Layer Graders (`engine/evals.py`)**: deterministic **Numeric Faithfulness** (`0%` hallucinated numbers), **Risk & Policy Adherence**, **Privacy Zero-Leak**, plus optional **Cross-Model IC Rubric & Blind A/B Judge** (`keel` vs. baseline LLM).
2. **Online Forward Outcome Scorecard (`debate_outcomes` + `eval_runs`)**
   - Automatically tracks `entry_price`, benchmark (`SPY` for equities / `BTC` for crypto), and macro regime on debates, backfilling **T+30D / T+90D / T+180D** returns to compute **Excess Alpha**, **Brier Score calibration**, and **Drawdown Avoided rate**.
   - Exposed via **`GET /v1/eval/scorecard`** (public API key required) and MCP resource **`keel://eval/scorecard`** (strictly sanitized; zero holdings or balances). Public scorecard still aggregates all books; `debate_outcomes` has no `book_id` yet. CLI `eval annotate --book` checks `debates.book_id`, and `eval scorecard --book` filters by that book's debate ids.
   - `eval --mode deterministic` self-checks golden `reference_output` and reports `candidate_source=reference_output`. It does not grade a live model.
   - `eval --mode llm|ab` grades a live candidate and fails if no LLM provider is configured.

```bash
keel eval run --mode deterministic --save   # Self-check 24-case golden reference_output
keel eval run --mode llm                    # Grade a live LLM candidate; requires a provider
keel eval backfill                          # Backfill T+30/90/180D debate outcomes
keel eval scorecard                         # Print 3D buy-side scorecard
keel eval annotate 1 --score 4 --note "Sharp falsification"
```

---

## Security & Privacy

Keel is engineered around a strict data-classification boundary so teams can safely version-control watchlists, commit research runbooks, and run AI-assisted IC critiques without exposing proprietary position data:

| Data Category | Storage Layer | Exposed in Git / Markdown Reports / IC Context Vault? |
| :--- | :--- | :--- |
| Asset profiles, thresholds, catalysts, allowlisted endpoints | `config.yaml`, `assets/*.json` | Yes (shareable across team via Git) |
| Positions (`qty`), `avg_cost`, cash balances, trade ledger | Self-hosted PostgreSQL (`positions`, `trades`) | **Never** (terminal-only via `keel portfolio`) |
| Target weights (`weight_pct`, `drift_pct`) & mandate alerts | Computed dynamically (`--weights-only`) | Optional in internal reports (contains **zero** USD amounts or unit counts) |
| Thesis statements, invalidation rules, notes, debate verdicts | PostgreSQL (`thesis_notes`, `debates`) | Holdings-free Context Vault (`SHA-256` hashed) |

All external requests use strict TLS verification (`/etc/ssl/cert.pem` / `certifi`) against allowlisted public hosts defined in `monitor/config.yaml`, and outbound notification integrations (`lark_im.enabled`) ship disabled (`false`) by default.

---

## Enterprise Deployment

### Environment Variables

| Variable | Purpose | Default |
| :--- | :--- | :--- |
| `KEEL_HOME` | Directory holding `config.yaml`, `assets/`, `snapshots/`, `reports/` | Checkout `monitor/` or `~/.config/keel/` |
| `KEEL_CONFIG` | Explicit path override for `config.yaml` | `$KEEL_HOME/config.yaml` |
| `KEEL_DATABASE_URL` | PostgreSQL connection string (local or managed/TLS Postgres) | `postgresql:///keel` |
| `KEEL_SEC_USER_AGENT` | Organizational `User-Agent` required by SEC EDGAR fair-access policy. Unset values fail `calc rdcf` and equity analyze with a readable error | Required; no default |
| `KEEL_PUBLIC_API_KEYS` | Comma-separated public API keys required to start `keel serve` | Required for the agent server |
| `KEEL_OWNER_API_KEYS` | Owner keys for private portfolio/trade/thesis endpoints | Unset |
| `KEEL_LLM_BASE_URL` | Enterprise ZDR / OpenAI-compatible gateway or local Ollama/vLLM URL | Unset (falls back to provider env keys or `--manual`) |
| `KEEL_LLM_API_KEY` / `KEEL_LLM_MODEL` | Credentials & model for `KEEL_LLM_BASE_URL` (optional for `localhost`) | Unset |
| `GEMINI_API_KEY` / `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` | Optional LLM credentials (passed via headers; pre-egress DLP guarded) | Unset (uses air-gapped prompt export) |

*(Legacy `PMON_*` environment variables are supported automatically as fallbacks.)*

### Recommended Team Topology

1. **Shared Watchlist Repository**: Keep team `monitor/config.yaml` (mandate risk caps, macro calendar, allowlisted RPCs) and `monitor/assets/*.json` synced via a private Git repo (`export KEEL_HOME=/path/to/team-repo/monitor`).
2. **Isolated Desk Ledgers**: Each PM or strategy desk sets its own encrypted `KEEL_DATABASE_URL` while sharing the unified valuation, macro, and watchlist stack.
3. **Automated Scheduled Ingestion**: Run `python3 monitor/fetch.py --config ... --prev ... --record-db --with-macro` via cron or CI scheduler to build historical macro liquidity and asset-metric series cleanly in PostgreSQL. `--record-db` exits non-zero if the PostgreSQL write fails.
4. **Seed watchlist**: Default profiles include crypto cards plus enabled `spy`, `qqq`, and `nvda`. BTC/ETH support and breakout levels are historical examples; `keel list` and `keel check` warn when those levels look stale. `web_enrichment.metrics` such as Fear & Greed, ETF net flow, and Forward P/E are manual research fields and are not collected by `fetch.py`.

---

## Repository Layout

```text
keel/
├── .claude-plugin/
│   └── marketplace.json         # Claude Code plugin marketplace manifest
├── assets/
│   └── keel-icon.svg            # Vector brand mark
├── skills/                      # Official Agent Skills (`keel-research`, `keel-ic-debate`,
│                                # `keel-portfolio`, `keel-daily-monitor`, `keel-setup`)
├── Formula/
│   └── keel.rb                  # Homebrew formula (python@3.13 + multi-version psql discovery)
├── scripts/
│   ├── brew-install-local.sh    # Local Homebrew tap builder & installer
│   └── package-release.sh       # Reproducible release tarball & SHA-256 generator
├── monitor/
│   ├── keel                     # CLI wrapper script
│   ├── cli.py                   # Command router & subcommand handlers
│   ├── fetch.py                 # Multi-asset data orchestrator & optional Postgres historian
│   ├── config.yaml              # Allowlisted hosts, RPCs, mandate risk caps & macro calendar
│   ├── assets/                  # Declarative per-asset profiles & templates
│   ├── engine/                  # Stdlib modules (db, fx, portfolio, macro, multichain,
│   │                            # sec_edgar, valuation, evals, debate, dashboard, adapters, rules)
│   ├── service/                 # Stdlib Domain Facade (7 public + 3 owner tools, schemas)
│   ├── server/                  # Auth/RBAC, rate-limits, MCP, A2A, lazy FastAPI/Uvicorn app
│   ├── evals/                   # Curated 24-case benchmark dataset (`golden_v1.json`)
│   └── tests/                   # Automated unit & integration test suite
├── Dockerfile                   # Non-root Python 3.13 container for `keel serve`
├── docker-compose.yml           # PostgreSQL 16 + Keel Agent Server stack (localhost 8080)
├── .env.example                 # Compose password, API keys, and SEC User-Agent placeholders
├── CHANGELOG.md                 # Behavior changes for this release cycle
├── pyproject.toml               # PEP 621 zero-dep core + optional [postgres]/[quant]/[server] extras
├── HOMEBREW.md                  # Packaging & tap publishing guide
└── LICENSE                      # MIT License
```

---

## Verification

Run the full unit and integration suite:

```bash
python3 -m unittest discover -s monitor/tests -v
```

Database integration tests run inside ephemeral `keel_test_*` databases. CI starts PostgreSQL 16 and fails if those cases skip. FastAPI contract tests run in the `server-test` job and must not skip there.

---

## License

MIT — see [LICENSE](LICENSE).
