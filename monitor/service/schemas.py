"""JSON Schema tool specifications and RBAC tier definitions for Keel v3.1.0."""

from __future__ import annotations

from typing import Any

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "analyze_asset",
        "tier": "public",
        "rest_method": "POST",
        "rest_path": "/v1/research/analyze",
        "description": (
            "Analyze a public crypto or equity asset using live spot quotes, configured price levels, "
            "deterministic catalyst/alert rules, optional intrinsic valuation (Reverse DCF / DAAY), "
            "and optional on-chain RPC state. Never exposes private portfolio holdings."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol_or_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Asset ID or ticker symbol (e.g. 'btc', 'strk', 'NVDA', '0700.HK').",
                },
                "asset_class": {
                    "type": "string",
                    "enum": ["crypto", "equity"],
                    "description": "Optional asset class override ('crypto' or 'equity').",
                },
                "include_valuation": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include SEC EDGAR Reverse DCF (equities) or tokenomics DAAY (crypto).",
                },
                "include_onchain": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include live EVM/Solana on-chain state when configured on the asset profile.",
                },
            },
            "required": ["symbol_or_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_macro_regime",
        "tier": "public",
        "rest_method": "GET",
        "rest_path": "/v1/macro/regime",
        "description": (
            "Fetch live US Fed/Treasury liquidity (SOMA, TGA, ON RRP, Net Liquidity) and rates "
            "(US2Y, US10Y, MOVE, DXY) with classified macro regime and optional historical snapshots."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_history_days": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Optional trailing days of macro snapshot history to include.",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "evaluate_position_sizing",
        "tier": "public",
        "rest_method": "POST",
        "rest_path": "/v1/risk/sizing",
        "description": (
            "Compute fractional Kelly position sizing adjusted for active macro regime and risk "
            "guardrail caps, plus optional tokenomics DAAY evaluation. Operates weights-only with "
            "no access to private holdings or USD balances."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol_or_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Asset ID or ticker symbol.",
                },
                "win_prob": {
                    "type": "number",
                    "exclusiveMinimum": 0.0,
                    "exclusiveMaximum": 1.0,
                    "description": "Estimated probability of win strictly between 0 and 1.",
                },
                "upside": {
                    "type": "number",
                    "exclusiveMinimum": 0.0,
                    "description": "Expected upside return multiple (> 0, e.g. 2.5 for +250%).",
                },
                "downside": {
                    "type": "number",
                    "exclusiveMinimum": 0.0,
                    "maximum": 1.0,
                    "description": "Expected downside loss fraction in (0, 1].",
                },
                "current_weight_pct": {
                    "type": "number",
                    "minimum": 0.0,
                    "description": "Optional current portfolio weight percentage (supplied by caller).",
                },
                "fdv": {
                    "type": "number",
                    "exclusiveMinimum": 0.0,
                    "description": "Optional fully diluted valuation in USD for tokenomics DAAY.",
                },
                "annual_fees": {
                    "type": "number",
                    "minimum": 0.0,
                    "description": "Optional annualized protocol fees in USD.",
                },
                "take_rate": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 1.0,
                    "description": "Optional fee accrual / buyback take rate in [0, 1].",
                },
                "annual_emissions": {
                    "type": "number",
                    "minimum": 0.0,
                    "description": "Optional annualized token emissions in USD.",
                },
            },
            "required": ["symbol_or_id", "win_prob", "upside", "downside"],
            "additionalProperties": False,
        },
    },
    {
        "name": "compare_assets",
        "tier": "public",
        "rest_method": "GET",
        "rest_path": "/v1/research/ratio",
        "description": (
            "Compare two assets by computing their live cross-asset price ratio and optional "
            "low/high threshold status and percentage distances."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "base": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Base asset ticker or ID (numerator).",
                },
                "quote": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Quote asset ticker or ID (denominator).",
                },
                "low": {
                    "type": "number",
                    "description": "Optional lower ratio threshold.",
                },
                "high": {
                    "type": "number",
                    "description": "Optional upper ratio threshold.",
                },
            },
            "required": ["base", "quote"],
            "additionalProperties": False,
        },
    },
    {
        "name": "red_team_thesis",
        "tier": "public",
        "rest_method": "POST",
        "rest_path": "/v1/research/debate",
        "description": (
            "Run a 3-stage adversarial Bull -> Bear -> Risk Judge debate on a holdings-free "
            "Context Vault with pre-egress DLP enforcement, 6-hour response caching, and "
            "benchmark eval telemetry."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol_or_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Asset ID or ticker symbol.",
                },
                "thesis_summary": {
                    "type": "string",
                    "description": "Optional request-supplied thesis summary to stress-test.",
                },
                "invalidation": {
                    "type": "string",
                    "description": "Optional request-supplied invalidation criteria.",
                },
                "focus": {
                    "type": "string",
                    "description": "Optional focus question or analytical angle.",
                },
                "use_cache": {
                    "type": "boolean",
                    "default": True,
                    "description": "Check and populate the 6-hour debate cache for LLM outputs.",
                },
                "manual_fallback": {
                    "type": "boolean",
                    "default": True,
                    "description": "Return manual prompt payload if no LLM provider is configured or fails.",
                },
            },
            "required": ["symbol_or_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_fx_rates",
        "tier": "public",
        "rest_method": "GET",
        "rest_path": "/v1/fx/rates",
        "description": (
            "Retrieve FX rates normalized to a base currency from cache or live Frankfurter ECB / "
            "Yahoo Finance feeds."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "base_currency": {
                    "type": "string",
                    "default": "USD",
                    "description": "Target base ISO currency (default 'USD').",
                },
                "currencies": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of quote currencies to resolve.",
                },
                "refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "Force a live FX fetch instead of returning cached rates.",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_watchlist_catalysts",
        "tier": "public",
        "rest_method": "GET",
        "rest_path": "/v1/research/catalysts",
        "description": (
            "List upcoming macro calendar events, token unlock schedules, and equity earnings "
            "catalysts across monitored public asset profiles."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 45,
                    "description": "Lookahead horizon in days from today UTC (default 45).",
                },
                "asset_class": {
                    "type": "string",
                    "enum": ["crypto", "equity"],
                    "description": "Optional asset class filter ('crypto' or 'equity').",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_portfolio_state",
        "tier": "private",
        "rest_method": "GET",
        "rest_path": "/v1/portfolio",
        "description": (
            "Owner-only: inspect portfolio valuation, tier allocations, and guardrail breaches "
            "(defaults to weights_only=True)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "book_id": {
                    "type": "string",
                    "default": "default",
                    "description": "Portfolio book identifier (default 'default').",
                },
                "base_currency": {
                    "type": "string",
                    "description": "Optional base currency override (e.g. 'USD', 'EUR').",
                },
                "weights_only": {
                    "type": "boolean",
                    "default": True,
                    "description": "Omit quantities, cost basis, and absolute currency amounts.",
                },
                "include_rebalance": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include rebalance delta details when weights_only=False.",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "record_trade_execution",
        "tier": "private",
        "rest_method": "POST",
        "rest_path": "/v1/portfolio/trades",
        "description": (
            "Owner-only: record a buy, sell, deposit, or withdraw transaction in the PostgreSQL "
            "portfolio ledger with optional cash settlement."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "side": {
                    "type": "string",
                    "enum": ["buy", "sell", "deposit", "withdraw"],
                    "description": "Transaction side ('buy', 'sell', 'deposit', or 'withdraw').",
                },
                "qty_or_amount": {
                    "type": "number",
                    "exclusiveMinimum": 0.0,
                    "description": "Asset quantity (for buy/sell) or cash amount (for deposit/withdraw).",
                },
                "symbol_or_id": {
                    "type": "string",
                    "description": "Asset ID or symbol (required for buy/sell; optional for cashflows).",
                },
                "price": {
                    "type": "number",
                    "exclusiveMinimum": 0.0,
                    "description": "Execution unit price (required for buy/sell).",
                },
                "currency": {
                    "type": "string",
                    "default": "USD",
                    "description": "Trade settlement currency (default 'USD').",
                },
                "fee": {
                    "type": "number",
                    "minimum": 0.0,
                    "default": 0.0,
                    "description": "Execution fee in trade currency.",
                },
                "book_id": {
                    "type": "string",
                    "default": "default",
                    "description": "Portfolio book identifier (default 'default').",
                },
                "strict_cash": {
                    "type": "boolean",
                    "default": False,
                    "description": "Reject buys when settled cash balance would go negative.",
                },
                "no_settle_cash": {
                    "type": "boolean",
                    "default": False,
                    "description": "Do not adjust cash balance on buy/sell execution.",
                },
                "tier": {
                    "type": "string",
                    "enum": ["core", "satellite", "cash"],
                    "description": "Optional portfolio tier assignment.",
                },
                "target_weight_pct": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 100.0,
                    "description": "Optional target portfolio weight percentage.",
                },
                "note": {
                    "type": "string",
                    "description": "Optional trade note.",
                },
            },
            "required": ["side", "qty_or_amount"],
            "additionalProperties": False,
        },
    },
    {
        "name": "manage_research_thesis",
        "tier": "private",
        "rest_method": "POST",
        "rest_path": "/v1/portfolio/thesis",
        "description": (
            "Owner-only: inspect, set, invalidate, or append journal notes to private investment "
            "theses stored in PostgreSQL."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["show", "set", "invalidate", "add_note"],
                    "description": "Thesis operation to execute.",
                },
                "symbol_or_id": {
                    "type": "string",
                    "description": "Asset ID or symbol (optional for 'show'; required for mutations).",
                },
                "book_id": {
                    "type": "string",
                    "default": "default",
                    "description": "Portfolio book identifier (default 'default').",
                },
                "summary": {
                    "type": "string",
                    "description": "Thesis summary (required when action='set').",
                },
                "invalidation": {
                    "type": "string",
                    "description": "Thesis invalidation trigger(s) when action='set'.",
                },
                "note_text": {
                    "type": "string",
                    "description": "Research note text (required when action='add_note').",
                },
                "reason": {
                    "type": "string",
                    "description": "Optional invalidation rationale when action='invalidate'.",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
]

TOOL_SPECS_BY_NAME: dict[str, dict[str, Any]] = {spec["name"]: spec for spec in TOOL_SPECS}

PUBLIC_TOOL_NAMES: frozenset[str] = frozenset(
    spec["name"] for spec in TOOL_SPECS if spec["tier"] == "public"
)

PRIVATE_TOOL_NAMES: frozenset[str] = frozenset(
    spec["name"] for spec in TOOL_SPECS if spec["tier"] == "private"
)
