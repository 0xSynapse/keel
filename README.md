# Keel

**A zero-dependency personal multi-strategy investment research terminal for Crypto, Equities/ETFs, and US Macro Liquidity.**

Keel is named after a ship's ballast keel: before taking high-conviction risk on top, the structure underneath stays anchored to hard first-hand numbers, macro liquidity regimes, and strict position-sizing guardrails.

- **Zero Python `pip` dependencies**: Built strictly on the Python 3.11+ standard library (uses local `psql` CLI for PostgreSQL).
- **Hard Privacy Boundary**: Real positions, cost basis, trade ledger, and cash balances live **only inside your local PostgreSQL database**—never in plaintext repository files or public Markdown exports.
- **First-Hand Data Without API Key Gatekeeping**: Pulls live data directly from US Treasury Fiscal Data, NY Fed SOMA & ON RRP, SEC EDGAR XBRL, Yahoo Finance, Binance, DeFiLlama, Ethereum/Arbitrum/Base/Solana RPCs, GitHub, Discourse forums, and Snapshot GraphQL.

---

## Core Capabilities

| Layer | What Keel Does | Data Sources / Methods |
| :--- | :--- | :--- |
| **Macro Liquidity Valve** | Computes **Net Liquidity** (`SOMA - TGA - ON RRP`), tracks rates/vol (`US2Y`, `US10Y`, `MOVE`, `DXY`), and classifies the current **Macro Regime** (`Tightening` `0.7x` / `Neutral` `0.9x` / `Easing` `1.0x`) | NY Fed SOMA API, US Treasury DTS TGA API, NY Fed ON RRP API, Yahoo Finance (`^MOVE`, `DX-Y.NYB`, `^TNX`, `2YY=F`) |
| **Valuation & Sizing Workbench** | **Reverse DCF** (solves market-implied 5Y FCF CAGR + WACC sensitivity), **Crypto DAAY** (Dilution-Adjusted Accrual Yield), **Buyback Coverage Matrix**, **1/4 Fractional Kelly** with regime multiplier & hard caps, **Cross-Asset Ratios** | SEC EDGAR `company_tickers.json` + XBRL `companyfacts` (`TTM` / `FY` revenue, OpM, OCF, CapEx, FCF, net debt), asset tokenomics |
| **Private Portfolio Ledger** | Records `buy`, `sell`, `deposit`, `withdraw` in PostgreSQL (`positions`, `trades`), computes weighted-avg cost, realized/unrealized PnL, target drift rebalance, and hard guardrails (single altcoin `<=25%`, single equity `<=20%`, core+cash `>=30%`); supports `--weights-only` for safe reporting | PostgreSQL 14–17 via stdlib `psql` wrapper |
| **Multi-Asset & Multi-Chain Signal Engine** | Tracks watchlist spot/52W ranges, unlock & earnings countdowns, role-based EVM L1 gateway/treasury flows (`eth_getLogs`), Solana balances, GitHub commits/file diffs, Discourse forum keywords, and Snapshot governance votes | Binance, DeFiLlama, Yahoo v8 Chart, EVM & Solana JSON-RPC, GitHub API, Discourse, Snapshot GraphQL |
| **Auditable Context Vault & Hybrid Debate** | Assembles a stripped, deterministic JSON Context Vault (`SHA-256 context_hash`) and runs a 3-stage **Bull -> Bear (thesis falsification) -> Risk Judge** debate via `GEMINI_API_KEY` / `ANTHROPIC_API_KEY` / `OPENAI_API_KEY`, or outputs a ready-to-run prompt for manual saving | Built-in HTTPS REST adapters or manual `keel debate save` |
| **Live Terminal Dashboard** | Renders macro regime, prices, distance to key levels, weight %, triggered alerts, and 14-day catalysts (`keel dash --watch 60`) | Pure ANSI stdlib renderer |

---

## Quick Start

### 1. Install via Homebrew (macOS)

From this repository (local tap):

```bash
./scripts/brew-install-local.sh
keel --version
```

Or install from a GitHub tap once released:

```bash
brew tap 0xSynapse/keel https://github.com/0xSynapse/keel
brew install keel
```

Or run directly from a checkout without installing:

```bash
./monitor/keel --version
```

### 2. Initialize PostgreSQL

Keel persists private positions, trades, theses, macro history, asset metric history, and debate logs in PostgreSQL (default URL: `postgresql:///keel`):

```bash
brew install postgresql@17 && brew services start postgresql@17
createdb keel
keel db init
keel db status
```

When installed via Homebrew, `keel` automatically bootstraps `~/.config/keel/` on first run. Point `KEEL_HOME` to a custom workspace if preferred (e.g., `export KEEL_HOME=/path/to/keel/monitor`).

### 3. Essential Workflow Commands

```bash
# Macro Liquidity & Regime
keel macro --live --save
keel history macro --days 30

# Equity Reverse DCF (SEC EDGAR + live price, zero API keys)
keel calc rdcf NVDA

# Crypto Dilution-Adjusted Yield & Buyback Sensitivity
keel calc daay strk --fdv 400000000 --annual-fees 2000000 --take-rate 0.5 --annual-emissions 24000000 --annual-unlocks 40000000
keel calc buyback near --daily-fees 20000,50000,100000,250000 --take-rate 0.5 --daily-emissions 120000

# 1/4 Fractional Kelly Sizing (auto-reads latest Postgres macro regime)
keel calc kelly strk --win-prob 0.55 --upside 2.5 --downside 0.4
keel ratio eth/btc

# Private Trade Ledger, Rebalancing & Privacy-Safe Weights
keel trade deposit 50000 --note "Initial capital"
keel trade buy strk --qty 20000 --price 0.045 --target-weight 10
keel portfolio --rebalance
keel portfolio --weights-only

# Investment Thesis, Research Brief, Adversarial Debate & Dashboard
keel thesis set strk --summary "Core thesis here" --invalidation "Explicit invalidation trigger"
keel note strk "Governance poll observed on Snapshot"
keel brief strk
keel debate strk --focus "Stress-test dilution vs catalysts"
keel dash --watch 60
```

### 4. Managing Your Watchlist Without Editing JSON

```bash
keel quote NVDA 0700.HK SOL
keel list
keel add equity NVDA --archetype equity_growth --support 125 --breakout 160 --earnings 2027-02-26
keel add crypto SOL --archetype platform_ecosystem --support 90 --breakout 140
keel check
keel cal --days 45
```

---

## Configuration & Environment Variables

- `KEEL_HOME`: Directory holding `config.yaml`, `assets/`, `snapshots/`, and `reports/` (defaults to repo checkout `monitor/`, or `~/.config/keel/` when installed via Homebrew).
- `KEEL_CONFIG`: Explicit path to `config.yaml`.
- `KEEL_DATABASE_URL`: PostgreSQL connection string (default `postgresql:///keel`).
- `KEEL_SEC_USER_AGENT`: Descriptive `User-Agent` sent to SEC EDGAR APIs.
- Optional LLM keys for automated `keel debate`: `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, or `OPENAI_API_KEY` (if unset, `keel debate` runs in manual prompt mode).

*(Legacy `PMON_*` environment variables are also recognized automatically for backward compatibility.)*

---

## Project Structure

```text
keel/
├── Formula/keel.rb              # Homebrew formula (python@3.13 + multi-version psql discovery)
├── scripts/
│   ├── brew-install-local.sh    # Package & install local/keel tap on macOS
│   └── package-release.sh       # Build release tarball + SHA-256
├── monitor/
│   ├── keel                     # CLI launcher
│   ├── cli.py                   # CLI command router
│   ├── fetch.py                 # Multi-asset data orchestrator & optional DB recorder
│   ├── config.yaml              # Global runtime config, RPCs, risk guardrails & macro events
│   ├── assets/                  # Per-asset JSON profiles & templates
│   ├── engine/                  # Zero-dep core modules (db, portfolio, macro, multichain,
│   │                            # sec_edgar, valuation, debate, dashboard, adapters, rules)
│   └── tests/                   # Unit & integration test suite
└── HOMEBREW.md                  # Homebrew packaging & tap publishing guide
```

---

## Running Tests

```bash
python3 -m unittest discover -s monitor/tests -v
```

*(Database integration tests automatically skip if PostgreSQL/`psql` is unavailable in the environment, and create/drop isolated temporary `keel_test_*` databases when PostgreSQL is running.)*

---

## License

MIT — see [LICENSE](LICENSE).
