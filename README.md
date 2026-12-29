<div align="center">
  <img src="assets/keel-icon.svg" alt="Keel Icon" width="88" height="88" />
  <h1>Keel</h1>
  <p>
    <strong>Zero-dependency multi-asset investment research, valuation, and portfolio risk terminal.</strong>
  </p>
  <p>
    <a href="https://github.com/0xSynapse/keel/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/0xSynapse/keel/ci.yml?branch=main&style=flat-square&label=CI" alt="CI Status" /></a>
    <a href="https://github.com/0xSynapse/keel/releases/tag/v3.0.0"><img src="https://img.shields.io/badge/release-v3.0.0-0284C7?style=flat-square" alt="Release v3.0.0" /></a>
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
    <a href="#command-reference">Command Reference</a> ·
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
| **1. Macro Liquidity & Regime Valve** | Computes **US Net Liquidity** (`SOMA - TGA - ON RRP`), tracks sovereign yields and rates volatility (`US2Y`, `US10Y`, `MOVE`, `DXY`), and classifies the active regime (`Tightening 0.7x` / `Neutral 0.9x` / `Easing 1.0x`) | NY Fed SOMA API, NY Fed ON RRP API, US Treasury DTS Operating Cash Balance API, Yahoo Finance (`^MOVE`, `DX-Y.NYB`, `^TNX`, `2YY=F`) |
| **2. Valuation & Sizing Workbench** | **Reverse DCF** (solves market-implied 5Y FCF CAGR across WACC sensitivity bands), **Fractional Kelly** position sizing with regime haircut & mandate caps, **Cross-Asset Ratios**, **DAAY**, and **Buyback Sensitivity** | SEC EDGAR `company_tickers.json` & XBRL `companyfacts` (`TTM` / `FY` revenue, OpM, OCF, CapEx, FCF, net debt) |
| **3. Private Book Ledger & Guardrails** | Multi-book PostgreSQL double-entry ledger (`buy`, `sell`, `deposit`, `withdraw`, `ledger rebuild`) with cash settlement, overdraft/margin warnings, strict-cash mode, multi-currency FX attribution (`fx sync/set/list`), rebalance deadbands, and hard mandate limits | Self-hosted PostgreSQL 14–17 (or managed instance via `KEEL_DATABASE_URL`, optional `[postgres]` `psycopg` driver) + Frankfurter ECB FX & Yahoo FX fallback |
| **4. Multi-Asset Signal & Catalyst Engine** | Monitors global equities, ETFs, and alternative/digital assets (`52W` ranges, earnings/unlock countdowns, repository & status-table diffs, governance forums, Snapshot polls, and optional EVM/Solana telemetry) | Yahoo v8 Chart, GitHub API, Discourse, Snapshot GraphQL, Binance, DeFiLlama, configurable multi-chain RPCs |
| **5. IC Context Vault & Red-Team Debate** | Compiles an immutable, holdings-free Context Vault (`16-char SHA-256 context_hash`) and runs a 3-stage **Bull -> Bear (thesis falsification) -> Risk Judge** debate with fail-closed pre-egress DLP scanning, `KEEL_LLM_BASE_URL` local/ZDR gateway support, and mandatory `llm_audit_log` archival | Official HTTPS endpoints (API keys via HTTP headers), local Ollama/vLLM or Azure/OpenAI-compatible gateways, or air-gapped `--manual` prompt export |
| **6. Desk Terminal Dashboard** | Live ANSI terminal dashboard summarizing macro regime, net liquidity, asset pricing, distance to key price levels, book weight vs. target, triggered alerts, and 14-day catalysts | Pure stdlib ANSI renderer (`keel dash --watch 60`) |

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
keel db init
keel db status
```

When installed via Homebrew, `keel` bootstraps `~/.config/keel/` automatically on first run from packaged seed templates. In shared team environments, point `KEEL_HOME` to a version-controlled watchlist directory and `KEEL_DATABASE_URL` to your PostgreSQL server.

### 3. End-to-End Analyst & PM Workflow

```bash
# 1. Capture live Fed/Treasury liquidity & classify regime
keel macro --live --save
keel history macro --days 30

# 2. Run SEC EDGAR XBRL Reverse DCF on US equities (zero API keys)
keel calc rdcf NVDA

# 3. Compute regime-adjusted Fractional Kelly target weight & relative ratios
keel calc kelly nvda --win-prob 0.60 --upside 1.8 --downside 0.30
keel ratio nvda/spy

# 4. Record book trades, check rebalance deltas & export weights-only summary
keel trade deposit 1000000 --note "Desk allocation"
keel trade buy nvda --qty 1000 --price 140 --target-weight 10
keel portfolio --rebalance
keel portfolio --weights-only

# 5. Register investment thesis, assemble Context Vault & run IC red-team debate
keel thesis set nvda \
  --summary "Datacenter compute moat drives durable FCF conversion" \
  --invalidation "Operating margin < 55% or hyperscaler capex contraction"
keel note nvda "Q4 supply-chain checks confirmed; monitoring capex guidance"
keel brief nvda
keel debate nvda --focus "Stress-test implied 5Y FCF CAGR against capex cycle"

# 6. Launch live monitoring desk view
keel dash --watch 60
```

---

## Command Reference

| Domain | Command | Purpose |
| :--- | :--- | :--- |
| **Database** | `keel db init\|migrate\|status` | Run versioned schema migrations (`001` -> `002`) or inspect connectivity & row counts |
| **FX Rates** | `keel fx sync\|set\|list` | Sync daily ECB reference FX rates (`api.frankfurter.dev`), set overrides, or inspect cached rates |
| **Ledger** | `keel trade buy\|sell\|deposit\|withdraw\|list` / `keel ledger rebuild` | Atomic multi-book double-entry trades (`--book`, `--strict-cash`, `--no-settle-cash`) & deterministic ledger replay |
| **Compliance** | `keel audit list\|export` | Query or export immutable `audit_events` and `llm_audit_log` compliance trails |
| **Portfolio** | `keel portfolio [--book B] [--base CCY] [--rebalance] [--weights-only]` | Multi-currency NAV, Price vs FX PnL split, margin warnings, deadband rebalancing, or zero-dollar weights |
| **Macro** | `keel macro [--live] [--save] [--json]` | Inspect baseline or fetch live SOMA/TGA/RRP net liquidity & rate regime |
| **History** | `keel history <asset\|macro> [--days 30]` | Query persisted historical macro regimes or asset telemetry from PostgreSQL |
| **Valuation** | `keel calc rdcf <ticker>` | Mauboussin Reverse DCF from SEC EDGAR XBRL + live spot (`--wacc`, `--market-cap`, `--fcf`) |
| **Sizing** | `keel calc kelly <id> --win-prob P --upside B --downside A` | 1/4 Fractional Kelly adjusted by active macro regime & hard mandate caps |
| **Relative Value** | `keel ratio <base/quote> [--low X] [--high Y]` | Live cross-asset ratio monitor (`nvda/spy`, `eth/btc`, etc.) |
| **Tokenomics** | `keel calc daay <id>` / `keel calc buyback <id>` | Optional digital-asset dilution-adjusted accrual yield & buyback emission coverage |
| **Thesis** | `keel thesis set\|show\|invalidate <id>` / `keel note <id> <text>` | Structured conviction & invalidation registry with timestamped research notes |
| **IC Review** | `keel brief <id> [--json]` / `keel debate <id\|save\|list\|show> [--ack-dlp]` | Deterministic Context Vault brief & DLP-guarded Bull/Bear/Judge review |
| **Watchlist** | `keel quote` / `list` / `add` / `set` / `check` / `cal` / `alerts` | Zero-JSON-editing watchlist administration, catalyst calendar & live threshold checks |
| **Terminal UI** | `keel dash [--watch 60] [--no-color]` | Live multi-asset & macro desk monitor |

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
| `KEEL_SEC_USER_AGENT` | Organizational `User-Agent` required by SEC EDGAR fair-access policy | `keel-research-terminal research@local.invalid` |
| `KEEL_LLM_BASE_URL` | Enterprise ZDR / OpenAI-compatible gateway or local Ollama/vLLM URL | Unset (falls back to provider env keys or `--manual`) |
| `KEEL_LLM_API_KEY` / `KEEL_LLM_MODEL` | Credentials & model for `KEEL_LLM_BASE_URL` (optional for `localhost`) | Unset |
| `GEMINI_API_KEY` / `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` | Optional LLM credentials (passed via headers; pre-egress DLP guarded) | Unset (uses air-gapped prompt export) |

*(Legacy `PMON_*` environment variables are supported automatically as fallbacks.)*

### Recommended Team Topology

1. **Shared Watchlist Repository**: Keep team `monitor/config.yaml` (mandate risk caps, macro calendar, allowlisted RPCs) and `monitor/assets/*.json` synced via a private Git repo (`export KEEL_HOME=/path/to/team-repo/monitor`).
2. **Isolated Desk Ledgers**: Each PM or strategy desk sets its own encrypted `KEEL_DATABASE_URL` while sharing the unified valuation, macro, and watchlist stack.
3. **Automated Scheduled Ingestion**: Run `python3 monitor/fetch.py --config ... --prev ... --record-db --with-macro` via cron or CI scheduler to build historical macro liquidity and asset-metric series cleanly in PostgreSQL.

---

## Repository Layout

```text
keel/
├── assets/
│   └── keel-icon.svg            # Vector brand mark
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
│   ├── engine/                  # Stdlib modules (db, portfolio, macro, multichain,
│   │                            # sec_edgar, valuation, debate, dashboard, adapters, rules)
│   └── tests/                   # Automated unit & integration test suite (56 tests)
├── HOMEBREW.md                  # Packaging & tap publishing guide
└── LICENSE                      # MIT License
```

---

## Verification

Run the full unit and integration suite:

```bash
python3 -m unittest discover -s monitor/tests -v
```

Database integration tests run inside ephemeral `keel_test_*` databases when PostgreSQL/`psql` is available and skip cleanly in DB-less CI runners.

---

## License

MIT — see [LICENSE](LICENSE).
