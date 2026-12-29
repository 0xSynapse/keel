# Keel

**A zero-dependency multi-asset investment research, valuation, and portfolio risk terminal.**

Designed for institutional investment teams, multi-strategy desks, family offices, and fundamental analysts, Keel anchors conviction decisions to primary-source data, macro liquidity regimes, and programmatic risk guardrails—without proprietary vendor lock-in or third-party supply-chain bloat.

## Why Institutions Adopt Keel

- **Minimal Supply-Chain Surface**: Built purely on the Python 3.11+ standard library and system `psql` CLI—zero external `pip` packages to audit, pin, or patch.
- **Data Sovereignty & Book Privacy**: Position quantities, cost basis, cash balances, and execution ledgers reside exclusively in your self-hosted PostgreSQL database (`KEEL_DATABASE_URL`). Reports, dashboards, and IC briefs enforce strict `--weights-only` / schema-level stripping so sensitive book sizes never leak into plaintext artifacts or LLM prompts.
- **Primary-Source Verifiability**: Queries official central bank, treasury, and regulatory endpoints directly (NY Fed SOMA, NY Fed ON RRP, US Treasury Fiscal Data, SEC EDGAR XBRL) alongside market feeds—never opaque black-box aggregators.
- **Auditable Investment Committee (IC) Workflow**: Every asset thesis, invalidation trigger, valuation model, and bull/bear red-team debate hashes into a deterministic `SHA-256` Context Vault for reproducible IC review.

---

## Core Architecture

| Module | Function | Primary Data & Methodology |
| :--- | :--- | :--- |
| **Macro Liquidity & Regime Valve** | Computes **US Net Liquidity** (`Fed SOMA - Treasury TGA - ON RRP`), monitors `US2Y`, `US10Y`, `MOVE`, and `DXY`, and classifies the prevailing liquidity regime (`Tightening` `0.7x` / `Neutral` `0.9x` / `Easing` `1.0x`) | NY Fed SOMA & ON RRP APIs, US Treasury DTS Fiscal Data, Yahoo Finance rates & volatility indices |
| **Expectations & Valuation Workbench** | **Reverse DCF** (solves market-implied 5Y FCF CAGR across WACC sensitivity bands), **Dilution-Adjusted Accrual Yield**, **Buyback Coverage Sensitivity**, **Fractional Kelly** position sizing with regime haircuts, and **Cross-Asset Relative Ratios** | SEC EDGAR `company_tickers.json` & XBRL `companyfacts` (`TTM` / `FY` revenue, operating margin, OCF, CapEx, FCF, net debt) |
| **Portfolio Ledger & Mandate Guardrails** | PostgreSQL-backed ledger (`positions`, `trades`, `thesis_notes`, `macro_snapshots`, `metric_history`, `debates`) with weighted-average cost accounting, realized/unrealized PnL, target-weight rebalancing, and configurable mandate caps | Self-hosted PostgreSQL 14–17 (or managed Postgres via `KEEL_DATABASE_URL`) |
| **First-Hand Catalyst & Signal Engine** | Monitors global equities, ETFs, and alternative/digital assets (`52W` ranges, earnings/unlock calendars, repository & technical governance diffs, and optional EVM/Solana on-chain telemetry) | Yahoo Finance v8 Chart, GitHub API, Discourse, Snapshot GraphQL, Binance, DeFiLlama, configurable RPCs |
| **IC Context Vault & Red-Team Debate** | Compiles an immutable, holdings-free Context Vault (`SHA-256 context_hash`) and runs a structured 3-stage **Bull -> Bear (thesis falsification) -> Risk Judge** review automatically (`GEMINI_API_KEY` / `ANTHROPIC_API_KEY` / `OPENAI_API_KEY`) or in air-gapped prompt mode | Official REST endpoints or auditable manual entry via `keel debate save` |
| **Live Desk Terminal** | Zero-dependency ANSI dashboard displaying macro regime, spot/1D moves, distance to key price levels, book weights vs. targets, active alerts, and 14-day catalysts (`keel dash --watch 60`) | Stdlib ANSI terminal renderer |

---

## Quick Start

### 1. Installation

Via Homebrew on macOS (local tap):

```bash
git clone https://github.com/0xSynapse/keel.git
cd keel
./scripts/brew-install-local.sh
keel --version
```

Or run directly from source (macOS / Linux):

```bash
./monitor/keel --version
```

*(See [HOMEBREW.md](HOMEBREW.md) for dedicated tap distribution instructions.)*

### 2. Initialize PostgreSQL

Keel persists book positions, trades, theses, macro snapshots, metric history, and IC debate logs in PostgreSQL (default URL: `postgresql:///keel`):

```bash
brew install postgresql@17 && brew services start postgresql@17
createdb keel
keel db init
keel db status
```

Set `KEEL_DATABASE_URL` in production/team environments to point at a shared or encrypted institutional PostgreSQL instance, and `KEEL_HOME` to share team asset profiles and config (`config.yaml` + `assets/*.json`).

### 3. Analyst & PM Workflow

```bash
# Macro Liquidity Baseline & Regime Classification
keel macro --live --save
keel history macro --days 30

# Equity Reverse DCF (SEC EDGAR XBRL + live spot, zero API keys)
keel calc rdcf NVDA

# Regime-Adjusted Fractional Kelly Sizing (auto-reads latest Postgres macro regime)
keel calc kelly nvda --win-prob 0.60 --upside 1.8 --downside 0.30
keel ratio nvda/spy

# Book Recording, Target-Weight Rebalancing & Weights-Only Export
keel trade deposit 1000000 --note "Desk allocation"
keel trade buy nvda --qty 1000 --price 140 --target-weight 10
keel portfolio --rebalance
keel portfolio --weights-only

# Thesis Registry, Auditable Context Vault, IC Red-Team Debate & Desk Dashboard
keel thesis set nvda --summary "Datacenter compute moat & sustained FCF conversion" --invalidation "Operating margin < 55% or hyperscaler capex contraction"
keel note nvda "Q4 channel checks verified; watching capex guidance"
keel brief nvda
keel debate nvda --focus "Test implied FCF CAGR against hyperscaler capex cycle"
keel dash --watch 60
```

### 4. Watchlist Management & Multi-Asset Extensions

```bash
keel quote NVDA 0700.HK SPY
keel list
keel add equity NVDA --archetype equity_growth --support 125 --breakout 160 --earnings 2027-02-26
keel add equity 0700.HK --archetype equity_value_dividend --support 320 --breakout 400
keel check
keel cal --days 45
```

For desks covering digital assets or on-chain mandates, Keel also supports pluggable tokenomics models (`keel calc daay`, `keel calc buyback`) and configurable multi-chain RPC/governance feeds (`ethereum`, `arbitrum`, `base`, `solana`, Snapshot).

---

## Configuration & Environment Variables

- `KEEL_HOME`: Directory containing `config.yaml`, `assets/`, `snapshots/`, and `reports/` (defaults to checkout `monitor/`, or `~/.config/keel/` under Homebrew).
- `KEEL_CONFIG`: Explicit path to `config.yaml`.
- `KEEL_DATABASE_URL`: PostgreSQL connection URI (default `postgresql:///keel`).
- `KEEL_SEC_USER_AGENT`: Compliant SEC EDGAR `User-Agent` header for organizational deployments.
- `GEMINI_API_KEY` / `ANTHROPIC_API_KEY` / `OPENAI_API_KEY`: Optional credentials for automated 3-stage IC red-team execution (defaults to structured offline prompt export when unset).

---

## Repository Layout

```text
keel/
├── Formula/keel.rb              # Homebrew formula (python@3.13 + multi-version psql discovery)
├── scripts/
│   ├── brew-install-local.sh    # Local tap builder & installer for macOS
│   └── package-release.sh       # Reproducible release tarball & SHA-256 generator
├── monitor/
│   ├── keel                     # CLI entrypoint
│   ├── cli.py                   # Command router
│   ├── fetch.py                 # Multi-asset data orchestrator & optional Postgres historian
│   ├── config.yaml              # Allowlisted hosts, RPCs, mandate risk limits & macro calendar
│   ├── assets/                  # Declarative per-asset profiles & templates
│   ├── engine/                  # Stdlib modules (db, portfolio, macro, multichain,
│   │                            # sec_edgar, valuation, debate, dashboard, adapters, rules)
│   └── tests/                   # Automated unit & integration test suite
└── HOMEBREW.md                  # Packaging & tap distribution guide
```

---

## Verification

```bash
python3 -m unittest discover -s monitor/tests -v
```

Database integration tests run inside isolated ephemeral `keel_test_*` schemas when local PostgreSQL is active and skip cleanly in DB-less CI environments.

---

## License

MIT — see [LICENSE](LICENSE).
