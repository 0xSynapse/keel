# Changelog

## 3.3.0 (2026-12-30)

### Agent Skills
- Added 5 official workflow skills under `skills/` (`keel-research`, `keel-ic-debate`, `keel-portfolio`, `keel-daily-monitor`, `keel-setup`) and `.claude-plugin/marketplace.json`.
- Added `keel skills list|path|install` with symlink/copy installers and Homebrew `pkgshare/skills` packaging.
- Added automated CLI parser & manifest contract tests (`test_skills_contract.py`).

### Fail-closed accounting and evals
- Missing FX rates no longer fall back to `1.0`. Portfolio, trade, and dashboard paths fail closed or surface the missing currency.
- Judge parse failure returns `parse_error` instead of `HOLD_NEUTRAL`.
- `keel eval --mode deterministic` self-checks golden `reference_output`. `llm` and `ab` grade a live candidate and require a configured provider.

### Authorization and public server
- A2A `tasks/get` and `tasks/cancel` require the caller to own the task.
- Public tool schemas require `symbol_or_id`, `thesis_summary`, and `qty_or_amount`. Legacy aliases remain accepted at dispatch.
- `/health` returns only `status` and `version`.
- `/v1/eval/scorecard` requires a public API key.
- `keel serve` refuses to start without `KEEL_PUBLIC_API_KEYS` or `KEEL_OWNER_API_KEYS`.

### Runtime and packaging
- CLI database failures print `Error: ...` without a traceback.
- HTTP redirects re-check the allowlist. JSON POST retries a limited number of 429/5xx responses.
- SEC EDGAR calls require `KEEL_SEC_USER_AGENT` (legacy `PMON_SEC_USER_AGENT` still accepted). There is no default `research@local.invalid` User-Agent.
- Docker Compose reads the Postgres password and public API keys from `.env`, and publishes `8080` on `127.0.0.1`.
- `fetch.py --record-db` exits non-zero when the PostgreSQL write fails.
- `keel dash --watch` defaults to 300 seconds and documents that each refresh fetches live external quotes.
- Default HTTP User-Agent is `keel-research-terminal/3.3.0`.

### Seed watchlist and docs
- Default watchlist includes enabled `spy`, `qqq`, and `nvda` cards.
- BTC/ETH seed price levels are unchanged. `keel list` and `keel check` warn when those levels look stale.
- Uncollected `web_enrichment.metrics` are marked `collection: manual`.
- Live US2Y is documented as the Yahoo `2YY=F` futures proxy.
- Snapshot `keel macro` prints `n/a (not in live feed)` when Core PCE or unemployment is missing.
