# Keel Agent Server Protocol Reference (`keel serve`)

Use this reference when integrating external agents via HTTPS REST, Remote MCP, or A2A.

## Endpoints & Auth Tiers

- **Unauthenticated discovery**:
  - `GET /health` -> `{"status": "ok", "version": "<ver>"}`
  - `GET /.well-known/agent.json` & `GET /.well-known/agent-card.json` -> A2A AgentCard
- **Public tier** (`Authorization: Bearer <key>` or `X-API-Key: <key>` matching `KEEL_PUBLIC_API_KEYS` or `KEEL_OWNER_API_KEYS`, zero holdings/balances returned):
  - `POST /v1/research/analyze` (`symbol_or_id`, optional `asset_class`, `include_valuation`, `include_onchain`)
  - `GET /v1/macro/regime` (query `include_history_days`)
  - `POST /v1/risk/sizing` (`symbol_or_id`, `win_prob`, `upside`, `downside`, optional `current_weight_pct`, `fdv`, `annual_fees`, `take_rate`, `annual_emissions`)
  - `GET /v1/research/ratio` (`base`, `quote`, optional `low`, `high`)
  - `POST /v1/research/debate` (`symbol_or_id`, optional `thesis_summary`, `invalidation`, `focus`, `use_cache`, `manual_fallback`)
  - `GET /v1/fx/rates` (optional `base_currency`, `currencies`, `refresh`)
  - `GET /v1/research/catalysts` (optional `days`, `asset_class`)
  - `GET /v1/eval/scorecard` (sanitized online 3D scorecard; requires public API key)
- **Owner tier** (requires `KEEL_ENABLE_PRIVATE_API=true` + key in `KEEL_OWNER_API_KEYS`):
  - `GET /v1/portfolio`, `POST /v1/portfolio/trades`, `POST /v1/portfolio/thesis`
- **Remote MCP**: `POST /mcp` (`initialize`, `tools/list`, `tools/call`, `resources/list`, `resources/read` including `keel://eval/scorecard`).
- **A2A JSON-RPC**: `POST /a2a` (`tasks/send`, `tasks/sendSubscribe` SSE streaming, `tasks/get`, `tasks/cancel`). `tasks/get` and `tasks/cancel` enforce caller key ownership.

## Operational Notes

- `analyze_asset` and `red_team_thesis` for operating equities require `KEEL_SEC_USER_AGENT`; ETFs (`equity_etf_macro`) skip SEC XBRL lookup.
- Canonical schema fields are `symbol_or_id`, `thesis_summary`, `qty_or_amount` (legacy aliases `asset_id`, `thesis`, `qty` are normalized at dispatch).
- Per-key RPM / debate RPH limiters live in process memory; the UTC daily debate cap (`daily_debate_cap`) queries PostgreSQL (`count_daily_debates`) and fails closed (`429` / JSON-RPC `-32029`) if DB count is unavailable.
- In `.env` for `docker compose`, keep `POSTGRES_PASSWORD` limited to URL-safe characters (`A-Z`, `a-z`, `0-9`, `-`, `_`) because Compose interpolates it into `KEEL_DATABASE_URL`.
