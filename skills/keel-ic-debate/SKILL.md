---
name: keel-ic-debate
description: >
  Manage structured investment theses, timestamped research notes, immutable Context Vault briefs,
  DLP-guarded Bull/Bear/Judge adversarial debates, and 3-layer eval scorecards with `keel`
  (投委会红队辩论、投资论点管理、研究笔记、Context Vault简报、评测记分卡).
  Use when setting or invalidating an asset thesis, running `keel debate`, or benchmarking research quality via `keel eval`.
  Do not use for trade entry or portfolio valuation (use `keel-portfolio`).
---

# Keel IC Debate & Evaluation

Run auditable Investment Committee (IC) thesis tracking, adversarial red-team debates, and offline/online research evaluations. Prefer `--json` and pass `--book <book_id>` explicitly in multi-book environments.

## Prerequisites & Exit Codes

- Theses, notes, debates, and eval telemetry require PostgreSQL (`keel db status` via `keel-setup` if offline).
- Live LLM debates (`keel debate <id>`) use `KEEL_LLM_BASE_URL`, `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, or `OPENAI_API_KEY`; without credentials, use `--manual` for air-gapped prompt export.
- **Exit codes**: `0` ok, `1` DB error / Judge `parse_error` / eval suite fail, `2` invalid arguments or missing LLM provider (`--mode llm|ab`), `3` DLP / restricted-ticker policy block (`dlp_blocked`).

## Workflow 1: Thesis & Context Vault Discipline

1. Inspect current conviction and notes before forming or updating views:
   ```bash
   keel thesis show strk --book default --json
   ```
2. Record falsifiable theses (always pair a clear summary with explicit invalidation criteria):
   ```bash
   keel thesis set strk --summary "PQ hash L1 + AuxPoW + hard cap 11.5-12B" --invalidation "Cap>15B or bridge delayed past 2027" --book default
   keel note strk "Verified lean/pow_finality.lean theorem in repo" --book default
   ```
   Invalidate when a falsifier triggers:
   ```bash
   keel thesis invalidate strk --reason "Hard cap set above 15B" --book default
   ```
3. Compile the immutable, holdings-free Context Vault (`16-char SHA-256 context_hash`) before debating:
   ```bash
   keel brief strk --book default --json
   ```

## Workflow 2: Adversarial Red-Team Debate

- **Connected LLM mode** (pre-egress DLP scanned + archived to `llm_audit_log`):
  ```bash
  keel debate strk --book default --focus "Evaluate cold-start security and hard-cap sell pressure" --save --json
  ```
- **Air-gapped / manual mode** (zero external LLM egress):
  ```bash
  keel debate strk --book default --manual
  keel debate save strk --book default --verdict HOLD_NEUTRAL --confidence 60 --bull "..." --bear "..." --context-hash <hash>
  ```
- Review saved IC records:
  ```bash
  keel debate list strk --book default --json
  keel debate show 1 --book default --json
  ```

## Workflow 3: Benchmark & Online Outcome Scorecard

```bash
keel eval run --mode deterministic --save --json
keel eval run --mode llm --save --json
keel eval backfill --json
keel eval scorecard --book default --json
keel eval annotate 1 --score 4 --note "Sharp falsification conditions" --book default
```
- **Critical distinction**: `--mode deterministic` self-checks the curated 24-case golden `reference_output` (`candidate_source=reference_output`). Only `--mode llm` or `--mode ab` evaluates a live LLM candidate (and exits `2` if no LLM provider is configured).

## Safety & Integrity Guardrails

- **DLP & compliance hard stop (Exit 3)**: if `keel debate` returns `dlp_blocked`, stop and report the redacted finding types/previews (`restricted_ticker`, API keys, private ledger fields). **Never** add `--ack-dlp` on your own — only rerun with `--ack-dlp` after explicit user review and confirmation.
- **Judge parse failures (Exit 1)**: when `status == "parse_error"`, report the failure honestly; `--save` refuses to persist an unparsed verdict (`HOLD_NEUTRAL` is never faked).
- **Tiered confirmation**:
  - **Autonomous (read-only)**: `thesis show`, `brief`, `debate list/show`, `eval scorecard`.
  - **Direct on user request**: `thesis set/invalidate`, `note`, `debate --save`, `debate save`, `eval run --save`, `eval backfill`, `eval annotate`.
  - **Require explicit confirmation**: `keel debate ... --ack-dlp`.
