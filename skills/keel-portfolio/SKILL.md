---
name: keel-portfolio
description: >
  Manage Keel's private multi-book PostgreSQL double-entry ledger, multi-currency FX attribution,
  guardrail rebalance checks, audit exports, and regime-adjusted Fractional Kelly position sizing
  (私密双分录账本、多币种汇率同步、仓位再平衡、凯利公式仓位计算、审计导出).
  Use when checking portfolio weights/NAV, recording trades/deposits, syncing FX rates, or sizing positions.
  Enforces strict privacy (`--weights-only` for external output) and mandatory trade confirmation.
---

# Keel Portfolio & Risk

Operate Keel's multi-book PostgreSQL ledger, multi-currency FX engine, and mandate-capped Fractional Kelly sizer safely. Always pass `--book <book_id>` explicitly when working across books (`default`, `family`, etc.) and prefer `--json`.

## Hard Privacy Rule (Non-Negotiable)

- **Zero leakage of private amounts**: never write absolute NAV, cash balances, token/share quantities, or cost basis into shared reports, markdown summaries, public channels, or external LLM prompts.
- Whenever portfolio state is needed for reporting, drift checks, or public context, run **weights-only**:
  ```bash
  keel portfolio --book default --weights-only --json
  ```
- Only inspect full NAV/PnL (`keel portfolio --book <B> --base <CCY> --rebalance`) directly for the local user in private sessions.

## Prerequisites & Exit Codes

- Ledger, FX cache, and Kelly book-weight lookups require PostgreSQL (`keel-setup` if offline).
- **Exit codes**: `0` ok, `1` DB unavailable / incomplete FX (`fx_complete=false`) / missing macro snapshot for Kelly, `2` validation error (insufficient cash under `--strict-cash`, oversell, invalid FX/arguments).

## Workflow 1: Multi-Currency FX & Portfolio Valuation

1. Sync FX rates before non-base trades or cross-currency valuation:
   ```bash
   keel fx sync --base USD --currencies HKD,EUR,JPY --json
   keel fx list --base USD --json
   ```
   Manual override if official/Yahoo FX is unavailable:
   ```bash
   keel fx set HKD 0.1282 --base USD --date 2026-12-30
   ```
2. Run valuation & mandate guardrail check:
   ```bash
   keel portfolio --book default --base USD --rebalance --json
   ```
   - Never treat partial weights or NAV as complete when `fx_complete` is `false` (exit `1`); run `keel fx sync` first.
   - Watch `price_source`: `avg_cost_fallback` (`COST`) means live quote was missing and unrealized PnL is `-` (`None`).

## Workflow 2: Trade Execution, Rebuild & Audit

- Read-only history and audit queries:
  ```bash
  keel trade list --book default --limit 50 --json
  keel audit list --book default --limit 50 --json
  ```
- Recording cashflows & trades (requires explicit user confirmation before running):
  ```bash
  keel trade deposit 10000 --currency USD --book default --note "Initial funding"
  keel trade buy NVDA --qty 10 --price 135 --currency USD --tier core --target-weight 10 --book default --strict-cash
  keel trade sell 0700.HK --qty 100 --price 410 --currency HKD --fee 15 --book default
  ```
- Recompute cached positions from immutable trade history after manual corrections:
  ```bash
  keel ledger rebuild --book default --strict-cash --json
  ```
- Export audit JSONL/JSON log (`--out` writes a local file):
  ```bash
  keel audit export --book default --out /tmp/keel_audit.json
  ```

## Workflow 3: Regime-Adjusted Fractional Kelly Sizing

```bash
keel calc kelly strk --win-prob 0.55 --upside 2.5 --downside 0.4 --book default --json
```
- **Fail-closed requirements**:
  1. `calc kelly` requires a stored macro snapshot (`keel macro --live --save`) unless you explicitly pass `--regime Tightening|Neutral|Easing`. It refuses to silently assume `Neutral`.
  2. When reading book weights (`--current-weight` omitted), missing FX for any position in the book fails closed (exit `1`). Sync FX first or pass `--current-weight <pct>` for offline sizing.

## Tiered Confirmation Guardrails

- **Autonomous (read-only)**: `portfolio`, `fx list`, `trade list`, `audit list`.
- **Direct on user request**: `fx sync`, `fx set`, `calc kelly` (and `macro --live --save` to refresh the regime prerequisite).
- **Mandatory explicit confirmation**: before executing **`keel trade buy|sell|deposit|withdraw`**, **`keel ledger rebuild`**, or **`keel audit export --out ...`**, restate every parameter (`book_id`, `side`, `asset`, `qty`/`amount`, `price`, `currency`, `fee`, `--strict-cash` / `--no-settle-cash`, `--out`) to the user and wait for explicit approval.
