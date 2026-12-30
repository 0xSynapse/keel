"""PostgreSQL persistence layer (stdlib psql CLI default + optional psycopg driver)."""

from __future__ import annotations

import datetime as dt
import getpass
import glob
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import urllib.parse
from typing import Any

try:  # Optional [postgres] dependency
    import psycopg  # type: ignore[import-not-found]
except ImportError:
    psycopg = None  # type: ignore[assignment]

DEFAULT_DB_URL = "postgresql:///keel"
CORE_ASSET_IDS = frozenset({"btc", "eth", "spy", "qqq"})
VALID_TRADE_SIDES = frozenset({"buy", "sell", "deposit", "withdraw"})
EXPECTED_TABLES = (
    "positions",
    "trades",
    "thesis_notes",
    "macro_snapshots",
    "metric_history",
    "debates",
)
V3_TABLES = (
    "books",
    "fx_rates",
    "audit_events",
    "llm_audit_log",
    "schema_migrations",
)
SERVER_TABLES = (
    "research_cache",
    "agent_tasks",
)
EVAL_TABLES = (
    "debate_outcomes",
    "eval_runs",
)

_PG_QUERY_ENV_MAP = {
    "sslmode": "PGSSLMODE",
    "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
    "sslcrl": "PGSSLCRL",
    "connect_timeout": "PGCONNECT_TIMEOUT",
    "application_name": "PGAPPNAME",
    "options": "PGOPTIONS",
    "gssencmode": "PGGSSENCMODE",
    "target_session_attrs": "PGTARGETSESSIONATTRS",
    "channel_binding": "PGCHANNELBINDING",
    "service": "PGSERVICE",
    "dbname": "PGDATABASE",
    "user": "PGUSER",
    "password": "PGPASSWORD",
    "host": "PGHOST",
    "port": "PGPORT",
}

MIGRATION_001_SQL = """
CREATE TABLE IF NOT EXISTS positions (
    asset_id TEXT PRIMARY KEY,
    qty NUMERIC NOT NULL DEFAULT 0,
    avg_cost NUMERIC NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'USD',
    tier TEXT NOT NULL DEFAULT 'satellite',
    target_weight_pct NUMERIC,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS trades (
    id SERIAL PRIMARY KEY,
    asset_id TEXT NOT NULL,
    side TEXT NOT NULL,
    qty NUMERIC NOT NULL,
    price NUMERIC NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    fee NUMERIC NOT NULL DEFAULT 0,
    note TEXT,
    executed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS thesis_notes (
    id SERIAL PRIMARY KEY,
    asset_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    summary TEXT,
    invalidation TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    body TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS macro_snapshots (
    id SERIAL PRIMARY KEY,
    captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    snapshot_date DATE NOT NULL,
    soma_usd NUMERIC,
    tga_usd NUMERIC,
    rrp_usd NUMERIC,
    net_liquidity_usd NUMERIC,
    us2y_pct NUMERIC,
    us10y_pct NUMERIC,
    move_index NUMERIC,
    dxy NUMERIC,
    regime TEXT NOT NULL DEFAULT 'Neutral',
    regime_multiplier NUMERIC NOT NULL DEFAULT 0.9,
    raw_json JSONB
);

CREATE TABLE IF NOT EXISTS metric_history (
    id SERIAL PRIMARY KEY,
    captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    snapshot_date DATE NOT NULL,
    asset_id TEXT NOT NULL,
    price NUMERIC,
    currency TEXT,
    change_24h_pct NUMERIC,
    metrics_json JSONB
);

CREATE TABLE IF NOT EXISTS debates (
    id SERIAL PRIMARY KEY,
    asset_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    mode TEXT NOT NULL DEFAULT 'manual',
    focus TEXT,
    bull_case TEXT,
    bear_case TEXT,
    verdict TEXT,
    confidence_pct NUMERIC,
    context_hash TEXT,
    raw_json JSONB
);

CREATE INDEX IF NOT EXISTS idx_trades_asset_executed
    ON trades (asset_id, executed_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_thesis_notes_asset_kind
    ON thesis_notes (asset_id, kind, status, created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_macro_snapshots_date
    ON macro_snapshots (snapshot_date DESC, captured_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_metric_history_asset_date
    ON metric_history (asset_id, snapshot_date DESC, captured_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_debates_asset_created
    ON debates (asset_id, created_at DESC, id DESC);
""".strip()

MIGRATION_002_SQL = """
CREATE TABLE IF NOT EXISTS books (
    book_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    base_currency TEXT NOT NULL DEFAULT 'USD',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO books (book_id, name, base_currency)
VALUES ('default', 'Default Book', 'USD')
ON CONFLICT (book_id) DO NOTHING;

ALTER TABLE positions ADD COLUMN IF NOT EXISTS book_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE positions ADD COLUMN IF NOT EXISTS currency TEXT NOT NULL DEFAULT 'USD';
ALTER TABLE positions ADD COLUMN IF NOT EXISTS bucket TEXT;
ALTER TABLE positions ADD COLUMN IF NOT EXISTS sector TEXT;
ALTER TABLE positions ADD COLUMN IF NOT EXISTS notes TEXT;
ALTER TABLE positions ADD COLUMN IF NOT EXISTS meta JSONB NOT NULL DEFAULT '{}'::jsonb;

DO $keel_pk_mig$
DECLARE
    pk_name TEXT;
    pk_cols TEXT[];
BEGIN
    SELECT c.conname, array_agg(a.attname::text ORDER BY k.ord)
    INTO pk_name, pk_cols
    FROM pg_constraint c
    CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
    JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
    WHERE c.conrelid = 'positions'::regclass
      AND c.contype = 'p'
    GROUP BY c.conname;

    IF pk_name IS NOT NULL AND pk_cols <> ARRAY['book_id', 'asset_id']::TEXT[] THEN
        EXECUTE format('ALTER TABLE positions DROP CONSTRAINT %I', pk_name);
        pk_name := NULL;
    END IF;

    IF pk_name IS NULL THEN
        ALTER TABLE positions ADD CONSTRAINT positions_pkey PRIMARY KEY (book_id, asset_id);
    END IF;
END
$keel_pk_mig$;

ALTER TABLE trades ADD COLUMN IF NOT EXISTS book_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE trades ADD COLUMN IF NOT EXISTS currency TEXT NOT NULL DEFAULT 'USD';
ALTER TABLE trades ADD COLUMN IF NOT EXISTS fx_rate_to_base NUMERIC NOT NULL DEFAULT 1;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS realized_pnl_local NUMERIC;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS realized_pnl_base NUMERIC;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS actor_id TEXT;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS thesis_id BIGINT;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'manual';
ALTER TABLE trades ADD COLUMN IF NOT EXISTS settle_cash BOOLEAN NOT NULL DEFAULT TRUE;

CREATE INDEX IF NOT EXISTS idx_trades_book_executed
    ON trades (book_id, executed_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_trades_book_asset_executed
    ON trades (book_id, asset_id, executed_at DESC, id DESC);

ALTER TABLE thesis_notes ADD COLUMN IF NOT EXISTS book_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE thesis_notes ADD COLUMN IF NOT EXISTS actor_id TEXT;

CREATE INDEX IF NOT EXISTS idx_thesis_notes_book_asset_kind
    ON thesis_notes (book_id, asset_id, kind, status, created_at DESC, id DESC);

ALTER TABLE debates ADD COLUMN IF NOT EXISTS book_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE debates ADD COLUMN IF NOT EXISTS actor_id TEXT;
ALTER TABLE debates ADD COLUMN IF NOT EXISTS compliance_status TEXT;

CREATE INDEX IF NOT EXISTS idx_debates_book_asset_created
    ON debates (book_id, asset_id, created_at DESC, id DESC);

DO $keel_opt_tables$
BEGIN
    IF to_regclass('theses') IS NOT NULL THEN
        ALTER TABLE theses ADD COLUMN IF NOT EXISTS book_id TEXT NOT NULL DEFAULT 'default';
        ALTER TABLE theses ADD COLUMN IF NOT EXISTS actor_id TEXT;
    END IF;
    IF to_regclass('research_notes') IS NOT NULL THEN
        ALTER TABLE research_notes ADD COLUMN IF NOT EXISTS book_id TEXT NOT NULL DEFAULT 'default';
        ALTER TABLE research_notes ADD COLUMN IF NOT EXISTS actor_id TEXT;
    END IF;
END
$keel_opt_tables$;

CREATE TABLE IF NOT EXISTS fx_rates (
    quote_date DATE NOT NULL,
    base_currency TEXT NOT NULL,
    quote_currency TEXT NOT NULL,
    rate_to_base NUMERIC NOT NULL,
    source TEXT NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (quote_date, base_currency, quote_currency)
);

CREATE TABLE IF NOT EXISTS audit_events (
    id BIGSERIAL PRIMARY KEY,
    event_ts TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    book_id TEXT NOT NULL DEFAULT 'default',
    actor_id TEXT NOT NULL DEFAULT 'local',
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_audit_events_book_ts
    ON audit_events (book_id, event_ts DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_audit_events_action_ts
    ON audit_events (action, event_ts DESC, id DESC);

CREATE TABLE IF NOT EXISTS llm_audit_log (
    id BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    book_id TEXT NOT NULL DEFAULT 'default',
    actor_id TEXT NOT NULL DEFAULT 'local',
    asset_id TEXT,
    provider TEXT,
    model TEXT,
    endpoint TEXT,
    prompt_sha256 TEXT,
    response_sha256 TEXT,
    dlp_status TEXT NOT NULL,
    dlp_findings JSONB NOT NULL DEFAULT '[]'::jsonb,
    status TEXT NOT NULL,
    meta JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_llm_audit_log_book_ts
    ON llm_audit_log (book_id, created_at DESC, id DESC);
""".strip()

MIGRATION_003_SQL = """
CREATE TABLE IF NOT EXISTS research_cache (
    cache_key TEXT PRIMARY KEY,
    tool_name TEXT NOT NULL,
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_research_cache_expires
    ON research_cache (expires_at);

CREATE TABLE IF NOT EXISTS agent_tasks (
    task_id TEXT PRIMARY KEY,
    skill TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    status TEXT NOT NULL,
    request_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    result_json JSONB,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_agent_tasks_status_updated
    ON agent_tasks (status, updated_at DESC);

ALTER TABLE debates ADD COLUMN IF NOT EXISTS entry_price NUMERIC;
ALTER TABLE debates ADD COLUMN IF NOT EXISTS entry_currency TEXT;
ALTER TABLE debates ADD COLUMN IF NOT EXISTS benchmark_symbol TEXT;
ALTER TABLE debates ADD COLUMN IF NOT EXISTS benchmark_entry_price NUMERIC;
ALTER TABLE debates ADD COLUMN IF NOT EXISTS macro_regime TEXT;
""".strip()

MIGRATION_004_SQL = """
CREATE TABLE IF NOT EXISTS debate_outcomes (
    debate_id INTEGER PRIMARY KEY REFERENCES debates(id) ON DELETE CASCADE,
    asset_id TEXT NOT NULL,
    asset_class TEXT NOT NULL DEFAULT 'crypto',
    verdict TEXT NOT NULL,
    confidence_pct NUMERIC,
    macro_regime TEXT,
    entry_date DATE NOT NULL,
    entry_price NUMERIC NOT NULL,
    entry_currency TEXT NOT NULL DEFAULT 'USD',
    benchmark_symbol TEXT NOT NULL,
    benchmark_entry_price NUMERIC,
    price_30d NUMERIC,
    bench_30d NUMERIC,
    return_30d_pct NUMERIC,
    excess_30d_pct NUMERIC,
    price_90d NUMERIC,
    bench_90d NUMERIC,
    return_90d_pct NUMERIC,
    excess_90d_pct NUMERIC,
    price_180d NUMERIC,
    bench_180d NUMERIC,
    return_180d_pct NUMERIC,
    excess_180d_pct NUMERIC,
    brier_30d NUMERIC,
    brier_90d NUMERIC,
    brier_180d NUMERIC,
    drawdown_avoided_30d BOOLEAN,
    drawdown_avoided_90d BOOLEAN,
    human_score INTEGER,
    human_note TEXT,
    annotated_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_debate_outcomes_asset_date
    ON debate_outcomes (asset_id, entry_date DESC);

CREATE TABLE IF NOT EXISTS eval_runs (
    id BIGSERIAL PRIMARY KEY,
    run_ts TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    suite TEXT NOT NULL,
    mode TEXT NOT NULL,
    model TEXT,
    cases_total INTEGER NOT NULL,
    cases_passed INTEGER NOT NULL,
    faithfulness_pct NUMERIC,
    adherence_pct NUMERIC,
    privacy_pass_pct NUMERIC,
    ic_rubric_avg NUMERIC,
    ab_win_rate_pct NUMERIC,
    summary_json JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_eval_runs_suite_ts
    ON eval_runs (suite, run_ts DESC);
""".strip()

MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("001_initial_schema", MIGRATION_001_SQL),
    ("002_v3_foundation", MIGRATION_002_SQL),
    ("003_agent_server", MIGRATION_003_SQL),
    ("004_eval_scorecard", MIGRATION_004_SQL),
)

# Backwards-compatible alias combining v2 schema SQL.
SCHEMA_SQL = f"BEGIN;\n\n{MIGRATION_001_SQL}\n\nCOMMIT;"


def resolve_db_url(db_url: str | None = None) -> str:
    """Resolve PostgreSQL connection URL from argument, env, or local default."""
    return (
        db_url
        or os.environ.get("KEEL_DATABASE_URL")
        or os.environ.get("PMON_DATABASE_URL")
        or DEFAULT_DB_URL
    )


def _parse_db_url(url: str) -> tuple[dict[str, str], str, list[str]]:
    """Parse a Postgres URI or libpq conninfo into PG* env vars, redacted URL, and secret values."""
    raw = (url or "").strip() or DEFAULT_DB_URL
    pg_env: dict[str, str] = {}
    secrets: list[str] = []

    if "://" in raw:
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme not in ("postgresql", "postgres"):
            raise ValueError(f"Unsupported database URL scheme: {parsed.scheme!r}")

        if parsed.hostname:
            pg_env["PGHOST"] = parsed.hostname
        if parsed.port is not None:
            pg_env["PGPORT"] = str(parsed.port)
        dbname = urllib.parse.unquote((parsed.path or "").lstrip("/"))
        if dbname:
            pg_env["PGDATABASE"] = dbname
        if parsed.username is not None:
            user = urllib.parse.unquote(parsed.username)
            if user:
                pg_env["PGUSER"] = user
        if parsed.password is not None:
            pw = urllib.parse.unquote(parsed.password)
            pg_env["PGPASSWORD"] = pw
            if pw:
                secrets.append(pw)
                if parsed.password:
                    secrets.append(parsed.password)

        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        for key, vals in qs.items():
            if not vals:
                continue
            env_key = _PG_QUERY_ENV_MAP.get(key.lower())
            if env_key and env_key not in pg_env:
                pg_env[env_key] = vals[-1]
            if key.lower() == "password" and vals[-1]:
                secrets.append(vals[-1])

        redacted_netloc = parsed.netloc
        if parsed.password is not None and "@" in parsed.netloc:
            userinfo, hostinfo = parsed.netloc.rsplit("@", 1)
            user_part = userinfo.split(":", 1)[0]
            redacted_netloc = f"{user_part}:***@{hostinfo}"
        redacted_query = re.sub(
            r"(?i)(^|&)(password)=([^&]*)",
            r"\1\2=***",
            parsed.query,
        )
        if not redacted_netloc and (parsed.path or "").startswith("/"):
            redacted_url = f"{parsed.scheme}://{parsed.path}"
            if redacted_query:
                redacted_url = f"{redacted_url}?{redacted_query}"
            if parsed.fragment:
                redacted_url = f"{redacted_url}#{parsed.fragment}"
        else:
            redacted_url = urllib.parse.urlunsplit(
                (parsed.scheme, redacted_netloc, parsed.path, redacted_query, parsed.fragment)
            )
        if secrets:
            secrets.append(raw)
        return pg_env, redacted_url, secrets

    # Key=value libpq conninfo fallback
    tokens = shlex.split(raw)
    redacted_tokens: list[str] = []
    for tok in tokens:
        if "=" in tok:
            k, v = tok.split("=", 1)
            env_key = _PG_QUERY_ENV_MAP.get(k.lower())
            if env_key:
                pg_env[env_key] = v
            if k.lower() == "password":
                if v:
                    secrets.append(v)
                redacted_tokens.append(f"{k}=***")
                continue
        redacted_tokens.append(tok)
    redacted_dsn = " ".join(redacted_tokens)
    if secrets:
        secrets.append(raw)
    return pg_env, redacted_dsn, secrets


def _redact_text(text: str, secrets: list[str]) -> str:
    """Scrub any credential strings from error output before raising."""
    out = text
    for sec in secrets:
        if sec:
            out = out.replace(sec, "***")
    out = re.sub(r"(postgres(?:ql)?://[^:/@\s]+):([^@\s]+)@", r"\1:***@", out)
    out = re.sub(r"(?i)(password\s*=\s*)([^\s']+)", r"\1***", out)
    return out


def _resolve_psql() -> str:
    """Locate the psql binary (including Homebrew keg-only libpq and postgresql@* paths)."""
    candidates = [
        shutil.which("psql"),
        "/opt/homebrew/opt/libpq/bin/psql",
        "/usr/local/opt/libpq/bin/psql",
        *sorted(glob.glob("/opt/homebrew/opt/postgresql@*/bin/psql"), reverse=True),
        *sorted(glob.glob("/usr/local/opt/postgresql@*/bin/psql"), reverse=True),
        "/opt/homebrew/bin/psql",
        "/usr/local/bin/psql",
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    raise RuntimeError(
        "psql CLI not found; install PostgreSQL (`brew install postgresql@17 && brew services start postgresql@17`)"
    )


def _use_psycopg() -> bool:
    """Determine whether to route queries through optional psycopg or default psql."""
    pref = os.environ.get("KEEL_PG_DRIVER", "").strip().lower()
    if pref == "psql":
        return False
    if pref == "psycopg":
        if psycopg is None:
            raise RuntimeError("KEEL_PG_DRIVER=psycopg requested but psycopg is not installed")
        return True
    return psycopg is not None


def _json_default(obj: Any) -> Any:
    """Serialize dates/datetimes cleanly when encoding JSONB payloads."""
    if isinstance(obj, (dt.datetime, dt.date)):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _sql_lit(val: Any) -> str:
    """Safely format a Python value as a PostgreSQL SQL literal."""
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"
    if isinstance(val, (int, float)):
        if not math.isfinite(val):
            raise ValueError(f"Non-finite numeric value cannot be stored in SQL: {val!r}")
        return str(val)
    if isinstance(val, (dict, list)):
        raw = json.dumps(val, ensure_ascii=False, allow_nan=False, default=_json_default).replace("\x00", "")
        escaped = raw.replace("'", "''")
        return f"'{escaped}'::jsonb"
    if isinstance(val, dt.datetime):
        ts = val if val.tzinfo else val.replace(tzinfo=dt.timezone.utc)
        escaped = ts.isoformat().replace("'", "''")
        return f"'{escaped}'"
    if isinstance(val, dt.date):
        return f"'{val.isoformat()}'"
    text = str(val).replace("\x00", "")
    escaped = text.replace("'", "''")
    return f"'{escaped}'"


def _normalize_asset_id(asset_id: str | None, *, default: str | None = None) -> str:
    """Normalize and validate an asset_id."""
    cleaned = (asset_id or "").strip().lower()
    if not cleaned:
        if default is not None:
            return default
        raise ValueError("asset_id must be a non-empty string")
    return cleaned


def _normalize_book_id(book_id: str | None) -> str:
    """Normalize and validate a book_id."""
    cleaned = (book_id or "default").strip()
    if not cleaned:
        raise ValueError("book_id must be a non-empty string")
    return cleaned


def _normalize_currency(currency: str | None) -> str:
    """Normalize currency code while preserving GBp pence convention."""
    raw = (currency or "USD").strip()
    if not raw:
        return "USD"
    if raw == "GBp":
        return "GBp"
    return raw.upper()


def _resolve_actor_id(actor_id: str | None = None) -> str:
    """Resolve current actor identifier from explicit arg, KEEL_ACTOR, or OS user."""
    if actor_id and actor_id.strip():
        return actor_id.strip()
    env_actor = os.environ.get("KEEL_ACTOR", "").strip()
    if env_actor:
        return env_actor
    try:
        user = getpass.getuser().strip()
        if user:
            return user
    except Exception:
        pass
    return "local"


def cash_asset_id_for_currency(currency: str | None) -> str:
    """Return cash ledger asset_id ('cash' for USD, 'cash:<ccy>' for non-USD)."""
    ccy = _normalize_currency(currency)
    return "cash" if ccy.upper() == "USD" else f"cash:{ccy.lower()}"


def _default_tier(asset_id: str, explicit_tier: str | None = None, existing_tier: str | None = None) -> str:
    """Determine position tier cleanly."""
    if asset_id == "cash" or asset_id.startswith("cash:"):
        return "cash"
    if explicit_tier and explicit_tier.strip():
        return explicit_tier.strip().lower()
    if existing_tier and existing_tier.strip():
        return existing_tier.strip().lower()
    return "core" if asset_id in CORE_ASSET_IDS else "satellite"


def _raise_pg_error(raw_err: str, redacted_url: str, secrets: list[str]) -> None:
    """Convert KEEL_VALIDATION errors into ValueError and redact credentials otherwise."""
    cleaned = _redact_text(raw_err, secrets).strip()
    marker = "KEEL_VALIDATION:"
    if marker in cleaned:
        after = cleaned.split(marker, 1)[1].splitlines()[0].strip()
        raise ValueError(after)
    raise RuntimeError(f"PostgreSQL error ({redacted_url}): {cleaned or 'unknown PostgreSQL error'}")


def _run_psql(sql: str, db_url: str | None = None, *, script: bool = False) -> str:
    """Execute SQL via psql CLI using PG* env vars (never exposing credentials in argv)."""
    psql = _resolve_psql()
    url = resolve_db_url(db_url)
    pg_env, redacted_url, secrets = _parse_db_url(url)
    safe_env = os.environ.copy()
    safe_env.update(pg_env)

    cmd = [psql, "-X", "-A", "-t", "-q", "-v", "ON_ERROR_STOP=1"]
    if script:
        proc = subprocess.run(cmd, input=sql, capture_output=True, text=True, env=safe_env, check=False)
    else:
        cmd.extend(["-c", sql])
        proc = subprocess.run(cmd, capture_output=True, text=True, env=safe_env, check=False)
    if proc.returncode != 0:
        err = proc.stderr or proc.stdout or "unknown psql error"
        _raise_pg_error(err, redacted_url, secrets)
    return proc.stdout.strip()


def _connect_psycopg(db_url: str | None = None):
    """Open a psycopg connection using parsed PG* kwargs (no secret leakage on errors)."""
    if psycopg is None:
        raise RuntimeError("psycopg is not installed")
    url = resolve_db_url(db_url)
    pg_env, redacted_url, secrets = _parse_db_url(url)
    kwargs: dict[str, Any] = {}
    if "PGHOST" in pg_env:
        kwargs["host"] = pg_env["PGHOST"]
    if "PGPORT" in pg_env:
        kwargs["port"] = int(pg_env["PGPORT"])
    if "PGDATABASE" in pg_env:
        kwargs["dbname"] = pg_env["PGDATABASE"]
    if "PGUSER" in pg_env:
        kwargs["user"] = pg_env["PGUSER"]
    if "PGPASSWORD" in pg_env:
        kwargs["password"] = pg_env["PGPASSWORD"]
    if "PGSSLMODE" in pg_env:
        kwargs["sslmode"] = pg_env["PGSSLMODE"]
    if "PGCONNECT_TIMEOUT" in pg_env:
        kwargs["connect_timeout"] = int(pg_env["PGCONNECT_TIMEOUT"])
    if "PGAPPNAME" in pg_env:
        kwargs["application_name"] = pg_env["PGAPPNAME"]
    try:
        return psycopg.connect(**kwargs), redacted_url, secrets
    except Exception as exc:
        _raise_pg_error(str(exc), redacted_url, secrets)
        raise


def _run_tx_statements(
    statements: list[str],
    *,
    fetch_last: bool = False,
    db_url: str | None = None,
) -> Any:
    """Execute a sequence of SQL statements inside one atomic transaction."""
    if _use_psycopg():
        conn, redacted_url, secrets = _connect_psycopg(db_url)
        try:
            with conn:
                with conn.transaction():
                    last_val: Any = None
                    for idx, stmt in enumerate(statements):
                        cur = conn.execute(stmt)
                        if fetch_last and idx == len(statements) - 1:
                            row = cur.fetchone()
                            last_val = row[0] if row else None
                    return last_val
        except (ValueError, RuntimeError):
            raise
        except Exception as exc:
            _raise_pg_error(str(exc), redacted_url, secrets)
        finally:
            conn.close()
        return None

    script_sql = "BEGIN;\n" + "\n".join(s.rstrip(";") + ";" for s in statements) + "\nCOMMIT;"
    out = _run_psql(script_sql, db_url=db_url, script=True)
    if not fetch_last:
        return None
    if not out:
        return None
    return out.splitlines()[-1].strip()


def _parse_json_value(val: Any) -> Any:
    """Decode JSON text returned by psql or pass through already-decoded psycopg objects."""
    if val is None:
        return None
    if isinstance(val, (dict, list)):
        return val
    if isinstance(val, str):
        text = val.strip()
        if not text:
            return None
        return json.loads(text)
    return val


def query_json(select_sql: str, db_url: str | None = None) -> list[dict[str, Any]]:
    """Run a SELECT query and return rows as a list of Python dicts."""
    inner = select_sql.strip().rstrip(";")
    wrapped = f"SELECT COALESCE(json_agg(t), '[]'::json) FROM ({inner}) t;"
    if _use_psycopg():
        raw = _run_tx_statements([wrapped], fetch_last=True, db_url=db_url)
        parsed = _parse_json_value(raw)
        if parsed is None:
            return []
    else:
        out = _run_psql(wrapped, db_url=db_url)
        if not out:
            return []
        parsed = json.loads(out)
    if not isinstance(parsed, list):
        raise RuntimeError(f"Expected JSON array from query_json, got: {type(parsed).__name__}")
    return parsed


def _exec_json_row(sql: str, db_url: str | None = None, *, script: bool = False) -> dict[str, Any] | None:
    """Execute a SQL statement returning a single JSON object (or empty)."""
    if _use_psycopg():
        if script:
            raise ValueError("_exec_json_row(script=True) expects single statement or _run_tx_statements")
        raw = _run_tx_statements([sql], fetch_last=True, db_url=db_url)
        parsed = _parse_json_value(raw)
        return parsed if isinstance(parsed, dict) else None
    out = _run_psql(sql, db_url=db_url, script=script)
    if not out:
        return None
    line = out.splitlines()[-1].strip()
    if not line:
        return None
    parsed = json.loads(line)
    return parsed if isinstance(parsed, dict) else None


def migrate_db(db_url: str | None = None) -> dict[str, Any]:
    """Run idempotent versioned schema migrations tracked in schema_migrations."""
    ensure_mig_sql = """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version TEXT PRIMARY KEY,
        applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """
    _run_tx_statements([ensure_mig_sql], fetch_last=False, db_url=db_url)
    applied_rows = query_json(
        "SELECT version FROM schema_migrations ORDER BY version ASC",
        db_url=db_url,
    )
    applied_set = {str(r["version"]) for r in applied_rows}
    newly_applied: list[str] = []

    for version, body_sql in MIGRATIONS:
        if version in applied_set:
            continue
        rec_sql = (
            "INSERT INTO schema_migrations (version) "
            f"VALUES ({_sql_lit(version)}) ON CONFLICT (version) DO NOTHING;"
        )
        if _use_psycopg():
            # Split migration DDL cleanly on non-dollar-quoted top-level execution via psql-compatible blocks:
            # psycopg execute accepts multiple statements when no params are bound.
            _run_tx_statements([body_sql, rec_sql], fetch_last=False, db_url=db_url)
        else:
            _run_tx_statements([body_sql, rec_sql], fetch_last=False, db_url=db_url)
        newly_applied.append(version)
        applied_set.add(version)

    all_rows = query_json(
        "SELECT version FROM schema_migrations ORDER BY version ASC",
        db_url=db_url,
    )
    all_applied = [str(r["version"]) for r in all_rows]
    return {
        "applied": all_applied,
        "newly_applied": newly_applied,
        "current_version": all_applied[-1] if all_applied else None,
        "pending": 0,
    }


def init_db(db_url: str | None = None) -> dict[str, Any]:
    """Apply all schema migrations idempotently and return db_status."""
    migrate_db(db_url=db_url)
    return db_status(db_url=db_url)


def _count_existing_tables(
    table_names: tuple[str, ...],
    existing: set[str],
    db_url: str,
) -> dict[str, int]:
    """Count rows for each table in table_names that exists in the public schema."""
    counts: dict[str, int] = {}
    present = [t for t in table_names if t in existing]
    if present:
        union_sql = " UNION ALL ".join(
            f"SELECT {_sql_lit(t)} AS table_name, COUNT(*)::bigint AS row_count FROM {t}"
            for t in present
        )
        for row in query_json(union_sql, db_url=db_url):
            counts[row["table_name"]] = int(row["row_count"])
    return counts


def db_status(db_url: str | None = None) -> dict[str, Any]:
    """Verify database connectivity, schema migrations, books, and per-table row counts."""
    url = resolve_db_url(db_url)
    _, redacted_url, _ = _parse_db_url(url)
    if _use_psycopg():
        _run_tx_statements(["SELECT 1;"], fetch_last=True, db_url=url)
    else:
        _run_psql("SELECT 1;", db_url=url)

    existing_rows = query_json(
        """
        SELECT tablename
        FROM pg_tables
        WHERE schemaname = 'public'
        ORDER BY tablename
        """,
        db_url=url,
    )
    existing = {r["tablename"] for r in existing_rows}

    table_counts = _count_existing_tables(EXPECTED_TABLES, existing, url)
    v3_counts = _count_existing_tables(V3_TABLES, existing, url)
    server_counts = _count_existing_tables(SERVER_TABLES, existing, url)
    eval_counts = _count_existing_tables(EVAL_TABLES, existing, url)

    applied_migrations: list[str] = []
    if "schema_migrations" in existing:
        mig_rows = query_json("SELECT version FROM schema_migrations ORDER BY version ASC", db_url=url)
        applied_migrations = [str(r["version"]) for r in mig_rows]

    books_count = v3_counts.get("books", 0)
    return {
        "connected": True,
        "database_url": redacted_url,
        "initialized": (
            all(t in existing for t in EXPECTED_TABLES)
            and all(t in existing for t in V3_TABLES)
            and all(t in existing for t in SERVER_TABLES)
            and all(t in existing for t in EVAL_TABLES)
        ),
        "tables": table_counts,
        "v3_tables": v3_counts,
        "server_tables": server_counts,
        "eval_tables": eval_counts,
        "schema_version": applied_migrations[-1] if applied_migrations else None,
        "migrations": len(applied_migrations),
        "applied_migrations": applied_migrations,
        "books": books_count,
    }


def ensure_book(
    book_id: str,
    name: str | None = None,
    base_currency: str = "USD",
    db_url: str | None = None,
) -> dict[str, Any]:
    """Ensure a portfolio book exists and return its row."""
    norm_book = _normalize_book_id(book_id)
    norm_base = _normalize_currency(base_currency)
    clean_name = name.strip() if isinstance(name, str) and name.strip() else None
    insert_name = clean_name or norm_book
    sql = f"""
    WITH up AS (
        INSERT INTO books (book_id, name, base_currency)
        VALUES ({_sql_lit(norm_book)}, {_sql_lit(insert_name)}, {_sql_lit(norm_base)})
        ON CONFLICT (book_id) DO UPDATE SET
            name = CASE WHEN {_sql_lit(clean_name)} IS NOT NULL THEN EXCLUDED.name ELSE books.name END,
            base_currency = EXCLUDED.base_currency
        RETURNING *
    )
    SELECT row_to_json(up) FROM up;
    """
    row = _exec_json_row(sql, db_url=db_url)
    if not row:
        raise RuntimeError(f"Failed to ensure book {norm_book}")
    return row


def record_trade(
    asset_id: str | None,
    side: str,
    qty: float | None = None,
    price: float | None = None,
    currency: str = "USD",
    fee: float = 0.0,
    note: str | None = "",
    tier: str | None = None,
    target_weight_pct: float | None = None,
    executed_at: dt.datetime | str | None = None,
    db_url: str | None = None,
    *,
    quantity: float | None = None,
    thesis_id: int | None = None,
    source: str = "manual",
    book_id: str = "default",
    fx_rate_to_base: float = 1.0,
    settle_cash: bool = True,
    strict_cash: bool = False,
    actor_id: str | None = None,
) -> dict[str, Any]:
    """Record a trade/cashflow and atomically update asset + cash positions with audit logging."""
    norm_side = (side or "").strip().lower()
    if norm_side not in VALID_TRADE_SIDES:
        raise ValueError(f"Invalid trade side {side!r}; expected one of {sorted(VALID_TRADE_SIDES)}")

    if qty is not None and quantity is not None and float(qty) != float(quantity):
        raise ValueError("Provide either qty or quantity, not conflicting values")
    raw_qty = quantity if qty is None else qty
    if raw_qty is None:
        raise ValueError("qty is required")

    norm_currency = _normalize_currency(currency)
    is_cashflow = norm_side in ("deposit", "withdraw")
    cash_aid = cash_asset_id_for_currency(norm_currency)
    aid = _normalize_asset_id(asset_id, default=cash_aid if is_cashflow else None)

    if is_cashflow:
        if price is None:
            price = 1.0
        if tier is None and (aid == "cash" or aid.startswith("cash:")):
            tier = "cash"

    qty_f = float(raw_qty)
    if not math.isfinite(qty_f) or qty_f <= 0:
        raise ValueError(f"qty must be finite and > 0, got {raw_qty!r}")

    if price is None:
        raise ValueError(f"price is required for {norm_side}")
    price_f = float(price)
    if not math.isfinite(price_f) or price_f < 0 or (not is_cashflow and price_f <= 0):
        raise ValueError(f"Invalid price {price!r} for {norm_side}")

    fee_f = float(fee or 0.0)
    if not math.isfinite(fee_f) or fee_f < 0:
        raise ValueError(f"fee must be finite and >= 0, got {fee!r}")

    fx_f = float(1.0 if fx_rate_to_base is None else fx_rate_to_base)
    if not math.isfinite(fx_f) or fx_f <= 0:
        raise ValueError(f"fx_rate_to_base must be finite and > 0, got {fx_rate_to_base!r}")

    if target_weight_pct is not None:
        tw_f = float(target_weight_pct)
        if not math.isfinite(tw_f) or tw_f < 0 or tw_f > 100:
            raise ValueError(f"target_weight_pct must be between 0 and 100, got {target_weight_pct!r}")
        target_weight_pct = tw_f

    norm_book = _normalize_book_id(book_id)
    resolved_actor = _resolve_actor_id(actor_id)
    norm_source = (source or "manual").strip() or "manual"
    explicit_tier = tier.strip().lower() if isinstance(tier, str) and tier.strip() else None
    default_tier = _default_tier(aid, explicit_tier=explicit_tier)
    should_settle_cash = bool(settle_cash) and (not is_cashflow) and (aid != cash_aid)
    thesis_val = int(thesis_id) if thesis_id is not None else None
    exec_expr = "NOW()" if executed_at is None else f"{_sql_lit(executed_at)}::timestamptz"

    stmts = [
        """
        CREATE TEMP TABLE _keel_tx_args (
            book_id TEXT,
            aid TEXT,
            cash_aid TEXT,
            side TEXT,
            qty NUMERIC,
            price NUMERIC,
            fee NUMERIC,
            currency TEXT,
            fx_rate NUMERIC,
            settle_cash BOOLEAN,
            strict_cash BOOLEAN,
            explicit_tier TEXT,
            default_tier TEXT,
            target_weight_pct NUMERIC,
            note TEXT,
            executed_at TIMESTAMPTZ,
            thesis_id BIGINT,
            source TEXT,
            actor_id TEXT
        ) ON COMMIT DROP
        """.strip(),
        f"""
        INSERT INTO _keel_tx_args VALUES (
            {_sql_lit(norm_book)},
            {_sql_lit(aid)},
            {_sql_lit(cash_aid)},
            {_sql_lit(norm_side)},
            {_sql_lit(qty_f)},
            {_sql_lit(price_f)},
            {_sql_lit(fee_f)},
            {_sql_lit(norm_currency)},
            {_sql_lit(fx_f)},
            {_sql_lit(should_settle_cash)},
            {_sql_lit(bool(strict_cash))},
            {_sql_lit(explicit_tier)},
            {_sql_lit(default_tier)},
            {_sql_lit(target_weight_pct)},
            {_sql_lit(note)},
            {exec_expr},
            {_sql_lit(thesis_val)},
            {_sql_lit(norm_source)},
            {_sql_lit(resolved_actor)}
        )
        """.strip(),
        "CREATE TEMP TABLE _keel_tx_result (payload JSONB) ON COMMIT DROP",
        """
        DO $keel_trade_do$
        DECLARE
            arg RECORD;
            v_old_qty NUMERIC := 0;
            v_old_avg_cost NUMERIC := 0;
            v_old_tier TEXT := NULL;
            v_old_target NUMERIC := NULL;
            v_new_qty NUMERIC := 0;
            v_new_avg_cost NUMERIC := 0;
            v_fee_in_cost NUMERIC := 0;
            v_realized_local NUMERIC := NULL;
            v_realized_base NUMERIC := NULL;
            v_resolved_tier TEXT;
            v_resolved_target NUMERIC;
            v_old_cash NUMERIC := 0;
            v_cash_delta NUMERIC := 0;
            v_new_cash NUMERIC := NULL;
            v_margin_warning BOOLEAN := FALSE;
            v_pos_json JSONB;
            v_cash_pos_json JSONB := NULL;
            v_trade_json JSONB;
        BEGIN
            SELECT * INTO arg FROM _keel_tx_args LIMIT 1;

            INSERT INTO books (book_id, name, base_currency)
            VALUES (arg.book_id, arg.book_id, 'USD')
            ON CONFLICT (book_id) DO NOTHING;

            PERFORM 1 FROM books WHERE book_id = arg.book_id FOR UPDATE;

            PERFORM 1 FROM positions
            WHERE book_id = arg.book_id
              AND asset_id IN (arg.aid, arg.cash_aid)
            ORDER BY asset_id ASC
            FOR UPDATE;

            SELECT qty, avg_cost, tier, target_weight_pct
            INTO v_old_qty, v_old_avg_cost, v_old_tier, v_old_target
            FROM positions
            WHERE book_id = arg.book_id AND asset_id = arg.aid
            FOR UPDATE;

            IF NOT FOUND THEN
                v_old_qty := 0;
                v_old_avg_cost := 0;
                v_old_tier := NULL;
                v_old_target := NULL;
            END IF;

            IF arg.side IN ('sell', 'withdraw') AND arg.qty > v_old_qty + 1e-12 THEN
                RAISE EXCEPTION 'KEEL_VALIDATION: Cannot % % %: only % held',
                    arg.side, arg.qty, arg.aid, v_old_qty;
            END IF;

            IF arg.side IN ('buy', 'deposit') THEN
                v_new_qty := v_old_qty + arg.qty;
                v_fee_in_cost := CASE WHEN arg.side = 'buy' THEN arg.fee ELSE 0 END;
                IF v_new_qty > 0 THEN
                    v_new_avg_cost := (v_old_qty * v_old_avg_cost + arg.qty * arg.price + v_fee_in_cost) / v_new_qty;
                ELSE
                    v_new_avg_cost := 0;
                END IF;
            ELSE
                v_new_qty := v_old_qty - arg.qty;
                IF abs(v_new_qty) < 1e-12 THEN
                    v_new_qty := 0;
                END IF;
                IF v_new_qty > 0 THEN
                    v_new_avg_cost := v_old_avg_cost;
                ELSE
                    v_new_avg_cost := 0;
                END IF;
                IF arg.side = 'sell' THEN
                    v_realized_local := (arg.price - v_old_avg_cost) * arg.qty - arg.fee;
                    v_realized_base := v_realized_local * arg.fx_rate;
                END IF;
            END IF;

            IF arg.aid = 'cash' OR arg.aid LIKE 'cash:%' THEN
                v_resolved_tier := 'cash';
            ELSE
                v_resolved_tier := COALESCE(arg.explicit_tier, v_old_tier, arg.default_tier);
            END IF;
            v_resolved_target := COALESCE(arg.target_weight_pct, v_old_target);

            INSERT INTO positions (
                book_id, asset_id, qty, avg_cost, currency, tier, target_weight_pct, updated_at
            )
            VALUES (
                arg.book_id, arg.aid, v_new_qty, v_new_avg_cost, arg.currency,
                v_resolved_tier, v_resolved_target, NOW()
            )
            ON CONFLICT (book_id, asset_id) DO UPDATE SET
                qty = EXCLUDED.qty,
                avg_cost = EXCLUDED.avg_cost,
                currency = EXCLUDED.currency,
                tier = EXCLUDED.tier,
                target_weight_pct = EXCLUDED.target_weight_pct,
                updated_at = NOW()
            RETURNING row_to_json(positions.*)::jsonb INTO v_pos_json;

            IF arg.settle_cash THEN
                SELECT qty INTO v_old_cash
                FROM positions
                WHERE book_id = arg.book_id AND asset_id = arg.cash_aid
                FOR UPDATE;

                IF NOT FOUND THEN
                    v_old_cash := 0;
                END IF;

                IF arg.side = 'buy' THEN
                    v_cash_delta := -(arg.qty * arg.price + arg.fee);
                ELSE
                    v_cash_delta := (arg.qty * arg.price - arg.fee);
                END IF;

                v_new_cash := v_old_cash + v_cash_delta;
                IF abs(v_new_cash) < 1e-12 THEN
                    v_new_cash := 0;
                END IF;

                IF v_new_cash < -1e-12 AND arg.strict_cash THEN
                    RAISE EXCEPTION 'KEEL_VALIDATION: Insufficient cash in % (%): required %, available %',
                        arg.cash_aid, arg.currency, -v_cash_delta, v_old_cash;
                END IF;

                IF v_new_cash < -1e-12 THEN
                    v_margin_warning := TRUE;
                END IF;

                INSERT INTO positions (
                    book_id, asset_id, qty, avg_cost, currency, tier, updated_at
                )
                VALUES (
                    arg.book_id, arg.cash_aid, v_new_cash, 1.0, arg.currency, 'cash', NOW()
                )
                ON CONFLICT (book_id, asset_id) DO UPDATE SET
                    qty = EXCLUDED.qty,
                    avg_cost = 1.0,
                    currency = EXCLUDED.currency,
                    tier = 'cash',
                    updated_at = NOW()
                RETURNING row_to_json(positions.*)::jsonb INTO v_cash_pos_json;
            ELSIF arg.aid = arg.cash_aid THEN
                v_new_cash := v_new_qty;
                v_cash_pos_json := v_pos_json;
            END IF;

            INSERT INTO trades (
                book_id, asset_id, side, qty, price, currency, fx_rate_to_base,
                fee, realized_pnl_local, realized_pnl_base, note, executed_at,
                thesis_id, source, actor_id, settle_cash
            )
            VALUES (
                arg.book_id, arg.aid, arg.side, arg.qty, arg.price, arg.currency, arg.fx_rate,
                arg.fee, v_realized_local, v_realized_base, arg.note, arg.executed_at,
                arg.thesis_id, arg.source, arg.actor_id, arg.settle_cash
            )
            RETURNING row_to_json(trades.*)::jsonb INTO v_trade_json;

            INSERT INTO audit_events (book_id, actor_id, action, entity_type, entity_id, payload)
            VALUES (
                arg.book_id,
                arg.actor_id,
                'record_trade',
                'trade',
                v_trade_json->>'id',
                jsonb_build_object(
                    'asset_id', arg.aid,
                    'side', arg.side,
                    'qty', arg.qty,
                    'price', arg.price,
                    'currency', arg.currency,
                    'fx_rate_to_base', arg.fx_rate,
                    'fee', arg.fee,
                    'settle_cash', arg.settle_cash,
                    'margin_warning', v_margin_warning,
                    'cash_asset_id', CASE WHEN arg.settle_cash OR arg.aid = arg.cash_aid THEN arg.cash_aid ELSE NULL END,
                    'cash_balance', v_new_cash
                )
            );

            INSERT INTO _keel_tx_result (payload)
            VALUES (
                jsonb_build_object(
                    'trade', v_trade_json,
                    'position', v_pos_json,
                    'cash_position', v_cash_pos_json,
                    'cash_balance', v_new_cash,
                    'margin_warning', v_margin_warning,
                    'realized_pnl_local', v_realized_local,
                    'realized_pnl_base', v_realized_base
                )
            );
        END
        $keel_trade_do$;
        """.strip(),
        "SELECT payload::text FROM _keel_tx_result",
    ]

    raw = _run_tx_statements(stmts, fetch_last=True, db_url=db_url)
    result = _parse_json_value(raw)
    if not isinstance(result, dict):
        raise RuntimeError("record_trade returned no result")

    pnl_local = result.get("realized_pnl_local")
    pnl_base = result.get("realized_pnl_base")
    result["realized_pnl"] = round(float(pnl_local), 8) if pnl_local is not None else 0.0
    if pnl_local is not None:
        result["realized_pnl_local"] = round(float(pnl_local), 8)
    if pnl_base is not None:
        result["realized_pnl_base"] = round(float(pnl_base), 8)
    if result.get("cash_balance") is not None:
        result["cash_balance"] = float(result["cash_balance"])
    return result


def rebuild_ledger(
    book_id: str = "default",
    strict_cash: bool = False,
    actor_id: str | None = None,
    db_url: str | None = None,
) -> dict[str, Any]:
    """Atomically wipe and deterministically replay all trades for a book."""
    norm_book = _normalize_book_id(book_id)
    resolved_actor = _resolve_actor_id(actor_id)

    stmts = [
        "CREATE TEMP TABLE _keel_replay_result (payload JSONB) ON COMMIT DROP",
        f"""
        DO $keel_replay_do$
        DECLARE
            v_book_id TEXT := {_sql_lit(norm_book)};
            v_strict_cash BOOLEAN := {_sql_lit(bool(strict_cash))};
            v_actor_id TEXT := {_sql_lit(resolved_actor)};
            tr RECORD;
            meta_row RECORD;
            v_aid TEXT;
            v_side TEXT;
            v_qty NUMERIC;
            v_price NUMERIC;
            v_fee NUMERIC;
            v_ccy TEXT;
            v_fx NUMERIC;
            v_settle BOOLEAN;
            v_cash_aid TEXT;
            v_old_qty NUMERIC;
            v_old_avg_cost NUMERIC;
            v_new_qty NUMERIC;
            v_new_avg_cost NUMERIC;
            v_fee_in_cost NUMERIC;
            v_realized_local NUMERIC;
            v_realized_base NUMERIC;
            v_old_cash NUMERIC;
            v_cash_delta NUMERIC;
            v_new_cash NUMERIC;
            v_tier TEXT;
            v_target NUMERIC;
            v_bucket TEXT;
            v_sector TEXT;
            v_notes TEXT;
            v_meta JSONB;
            v_trades_count INTEGER := 0;
            v_margin_warnings INTEGER := 0;
            v_pos_arr JSONB;
        BEGIN
            INSERT INTO books (book_id, name, base_currency)
            VALUES (v_book_id, v_book_id, 'USD')
            ON CONFLICT (book_id) DO NOTHING;

            PERFORM 1 FROM books WHERE book_id = v_book_id FOR UPDATE;
            PERFORM 1 FROM positions WHERE book_id = v_book_id FOR UPDATE;
            PERFORM 1 FROM trades WHERE book_id = v_book_id ORDER BY executed_at ASC, id ASC FOR UPDATE;

            CREATE TEMP TABLE _keel_pos_meta ON COMMIT DROP AS
            SELECT asset_id, tier, target_weight_pct, bucket, sector, notes, meta, currency
            FROM positions
            WHERE book_id = v_book_id;

            DELETE FROM positions WHERE book_id = v_book_id;

            FOR tr IN
                SELECT * FROM trades
                WHERE book_id = v_book_id
                ORDER BY executed_at ASC, id ASC
            LOOP
                v_trades_count := v_trades_count + 1;
                v_aid := lower(trim(tr.asset_id));
                v_side := lower(trim(tr.side));
                v_qty := tr.qty::numeric;
                v_price := tr.price::numeric;
                v_fee := COALESCE(tr.fee, 0)::numeric;
                v_ccy := COALESCE(NULLIF(trim(tr.currency), ''), 'USD');
                v_fx := COALESCE(tr.fx_rate_to_base, 1)::numeric;
                v_settle := COALESCE(tr.settle_cash, TRUE);
                v_cash_aid := CASE WHEN upper(v_ccy) = 'USD' THEN 'cash' ELSE 'cash:' || lower(v_ccy) END;

                SELECT qty, avg_cost INTO v_old_qty, v_old_avg_cost
                FROM positions
                WHERE book_id = v_book_id AND asset_id = v_aid;

                IF NOT FOUND THEN
                    v_old_qty := 0;
                    v_old_avg_cost := 0;
                END IF;

                IF v_side IN ('sell', 'withdraw') AND v_qty > v_old_qty + 1e-12 THEN
                    RAISE EXCEPTION 'KEEL_VALIDATION: Cannot replay % % % on trade #%: only % held',
                        v_side, v_qty, v_aid, tr.id, v_old_qty;
                END IF;

                v_realized_local := NULL;
                v_realized_base := NULL;

                IF v_side IN ('buy', 'deposit') THEN
                    v_new_qty := v_old_qty + v_qty;
                    v_fee_in_cost := CASE WHEN v_side = 'buy' THEN v_fee ELSE 0 END;
                    IF v_new_qty > 0 THEN
                        v_new_avg_cost := (v_old_qty * v_old_avg_cost + v_qty * v_price + v_fee_in_cost) / v_new_qty;
                    ELSE
                        v_new_avg_cost := 0;
                    END IF;
                ELSE
                    v_new_qty := v_old_qty - v_qty;
                    IF abs(v_new_qty) < 1e-12 THEN
                        v_new_qty := 0;
                    END IF;
                    IF v_new_qty > 0 THEN
                        v_new_avg_cost := v_old_avg_cost;
                    ELSE
                        v_new_avg_cost := 0;
                    END IF;
                    IF v_side = 'sell' THEN
                        v_realized_local := (v_price - v_old_avg_cost) * v_qty - v_fee;
                        v_realized_base := v_realized_local * v_fx;
                    END IF;
                END IF;

                UPDATE trades
                SET realized_pnl_local = v_realized_local,
                    realized_pnl_base = v_realized_base
                WHERE id = tr.id;

                SELECT tier, target_weight_pct, bucket, sector, notes, meta
                INTO v_tier, v_target, v_bucket, v_sector, v_notes, v_meta
                FROM _keel_pos_meta
                WHERE asset_id = v_aid
                LIMIT 1;

                IF v_aid = 'cash' OR v_aid LIKE 'cash:%' THEN
                    v_tier := 'cash';
                ELSIF v_tier IS NULL OR trim(v_tier) = '' THEN
                    v_tier := CASE WHEN v_aid IN ('btc', 'eth', 'spy', 'qqq') THEN 'core' ELSE 'satellite' END;
                END IF;

                INSERT INTO positions (
                    book_id, asset_id, qty, avg_cost, currency, tier, target_weight_pct,
                    bucket, sector, notes, meta, updated_at
                )
                VALUES (
                    v_book_id, v_aid, v_new_qty, v_new_avg_cost, v_ccy, v_tier, v_target,
                    v_bucket, v_sector, v_notes, COALESCE(v_meta, '{{}}'::jsonb), NOW()
                )
                ON CONFLICT (book_id, asset_id) DO UPDATE SET
                    qty = EXCLUDED.qty,
                    avg_cost = EXCLUDED.avg_cost,
                    currency = EXCLUDED.currency,
                    tier = EXCLUDED.tier,
                    target_weight_pct = EXCLUDED.target_weight_pct,
                    bucket = EXCLUDED.bucket,
                    sector = EXCLUDED.sector,
                    notes = EXCLUDED.notes,
                    meta = EXCLUDED.meta,
                    updated_at = NOW();

                IF v_settle AND v_side IN ('buy', 'sell') AND v_price IS NOT NULL AND v_aid <> v_cash_aid THEN
                    SELECT qty INTO v_old_cash
                    FROM positions
                    WHERE book_id = v_book_id AND asset_id = v_cash_aid;

                    IF NOT FOUND THEN
                        v_old_cash := 0;
                    END IF;

                    IF v_side = 'buy' THEN
                        v_cash_delta := -(v_qty * v_price + v_fee);
                    ELSE
                        v_cash_delta := (v_qty * v_price - v_fee);
                    END IF;

                    v_new_cash := v_old_cash + v_cash_delta;
                    IF abs(v_new_cash) < 1e-12 THEN
                        v_new_cash := 0;
                    END IF;

                    IF v_new_cash < -1e-12 AND v_strict_cash THEN
                        RAISE EXCEPTION 'KEEL_VALIDATION: Insufficient cash in % during replay of trade #% (balance %)',
                            v_cash_aid, tr.id, v_new_cash;
                    END IF;

                    IF v_new_cash < -1e-12 THEN
                        v_margin_warnings := v_margin_warnings + 1;
                    END IF;

                    SELECT target_weight_pct, bucket, sector, notes, meta
                    INTO v_target, v_bucket, v_sector, v_notes, v_meta
                    FROM _keel_pos_meta
                    WHERE asset_id = v_cash_aid
                    LIMIT 1;

                    INSERT INTO positions (
                        book_id, asset_id, qty, avg_cost, currency, tier, target_weight_pct,
                        bucket, sector, notes, meta, updated_at
                    )
                    VALUES (
                        v_book_id, v_cash_aid, v_new_cash, 1.0, v_ccy, 'cash', v_target,
                        v_bucket, v_sector, v_notes, COALESCE(v_meta, '{{}}'::jsonb), NOW()
                    )
                    ON CONFLICT (book_id, asset_id) DO UPDATE SET
                        qty = EXCLUDED.qty,
                        avg_cost = 1.0,
                        currency = EXCLUDED.currency,
                        tier = 'cash',
                        target_weight_pct = EXCLUDED.target_weight_pct,
                        bucket = EXCLUDED.bucket,
                        sector = EXCLUDED.sector,
                        notes = EXCLUDED.notes,
                        meta = EXCLUDED.meta,
                        updated_at = NOW();
                END IF;
            END LOOP;

            -- Preserve zero-qty positions that only carried target/metadata before replay
            FOR meta_row IN
                SELECT * FROM _keel_pos_meta m
                WHERE NOT EXISTS (
                    SELECT 1 FROM positions p
                    WHERE p.book_id = v_book_id AND p.asset_id = m.asset_id
                )
                AND (
                    m.target_weight_pct IS NOT NULL
                    OR m.bucket IS NOT NULL
                    OR m.sector IS NOT NULL
                    OR m.notes IS NOT NULL
                    OR (m.meta IS NOT NULL AND m.meta <> '{{}}'::jsonb)
                )
            LOOP
                INSERT INTO positions (
                    book_id, asset_id, qty, avg_cost, currency, tier, target_weight_pct,
                    bucket, sector, notes, meta, updated_at
                )
                VALUES (
                    v_book_id, meta_row.asset_id, 0, 0, COALESCE(meta_row.currency, 'USD'),
                    COALESCE(meta_row.tier, 'satellite'), meta_row.target_weight_pct,
                    meta_row.bucket, meta_row.sector, meta_row.notes,
                    COALESCE(meta_row.meta, '{{}}'::jsonb), NOW()
                )
                ON CONFLICT (book_id, asset_id) DO NOTHING;
            END LOOP;

            SELECT COALESCE(jsonb_agg(row_to_json(p)::jsonb ORDER BY p.asset_id ASC), '[]'::jsonb)
            INTO v_pos_arr
            FROM positions p
            WHERE p.book_id = v_book_id;

            INSERT INTO audit_events (book_id, actor_id, action, entity_type, entity_id, payload)
            VALUES (
                v_book_id,
                v_actor_id,
                'rebuild_ledger',
                'book',
                v_book_id,
                jsonb_build_object(
                    'trades_replayed', v_trades_count,
                    'positions_count', jsonb_array_length(v_pos_arr),
                    'strict_cash', v_strict_cash,
                    'margin_warnings', v_margin_warnings
                )
            );

            INSERT INTO _keel_replay_result (payload)
            VALUES (
                jsonb_build_object(
                    'book_id', v_book_id,
                    'trades_replayed', v_trades_count,
                    'positions_count', jsonb_array_length(v_pos_arr),
                    'positions', v_pos_arr,
                    'margin_warnings', v_margin_warnings,
                    'margin_warning', (v_margin_warnings > 0)
                )
            );
        END
        $keel_replay_do$;
        """.strip(),
        "SELECT payload::text FROM _keel_replay_result",
    ]
    raw = _run_tx_statements(stmts, fetch_last=True, db_url=db_url)
    res = _parse_json_value(raw)
    if not isinstance(res, dict):
        raise RuntimeError(f"rebuild_ledger returned no result for {norm_book}")
    return res


def set_position_meta(
    asset_id: str,
    tier: str | None = None,
    target_weight_pct: float | None = None,
    *,
    bucket: str | None = None,
    sector: str | None = None,
    notes: str | None = None,
    meta: dict[str, Any] | None = None,
    currency: str | None = None,
    book_id: str = "default",
    db_url: str | None = None,
) -> dict[str, Any]:
    """Update tier, target_weight_pct, and optional metadata fields for a position."""
    aid = _normalize_asset_id(asset_id)
    norm_book = _normalize_book_id(book_id)
    if target_weight_pct is not None:
        tw_f = float(target_weight_pct)
        if not math.isfinite(tw_f) or tw_f < 0 or tw_f > 100:
            raise ValueError(f"target_weight_pct must be between 0 and 100, got {target_weight_pct!r}")
        target_weight_pct = tw_f

    norm_tier = tier.strip().lower() if isinstance(tier, str) and tier.strip() else None
    default_insert_tier = _default_tier(aid, explicit_tier=norm_tier)
    norm_ccy = _normalize_currency(currency) if currency is not None else None
    insert_ccy = norm_ccy or "USD"

    stmts = [
        f"""
        INSERT INTO books (book_id, name, base_currency)
        VALUES ({_sql_lit(norm_book)}, {_sql_lit(norm_book)}, 'USD')
        ON CONFLICT (book_id) DO NOTHING
        """.strip(),
        f"""
        WITH up AS (
            INSERT INTO positions (
                book_id, asset_id, qty, avg_cost, currency, tier, target_weight_pct,
                bucket, sector, notes, meta, updated_at
            )
            VALUES (
                {_sql_lit(norm_book)},
                {_sql_lit(aid)},
                0,
                0,
                {_sql_lit(insert_ccy)},
                {_sql_lit(default_insert_tier)},
                {_sql_lit(target_weight_pct)},
                {_sql_lit(bucket)},
                {_sql_lit(sector)},
                {_sql_lit(notes)},
                COALESCE({_sql_lit(meta)}, '{{}}'::jsonb),
                NOW()
            )
            ON CONFLICT (book_id, asset_id) DO UPDATE SET
                tier = COALESCE({_sql_lit(norm_tier)}, positions.tier),
                target_weight_pct = COALESCE({_sql_lit(target_weight_pct)}, positions.target_weight_pct),
                currency = COALESCE({_sql_lit(norm_ccy)}, positions.currency),
                bucket = COALESCE({_sql_lit(bucket)}, positions.bucket),
                sector = COALESCE({_sql_lit(sector)}, positions.sector),
                notes = COALESCE({_sql_lit(notes)}, positions.notes),
                meta = COALESCE({_sql_lit(meta)}, positions.meta),
                updated_at = NOW()
            RETURNING *
        )
        SELECT row_to_json(up) FROM up
        """.strip(),
    ]
    raw = _run_tx_statements(stmts, fetch_last=True, db_url=db_url)
    row = _parse_json_value(raw)
    if not isinstance(row, dict):
        raise RuntimeError(f"Failed to update position metadata for {aid}")
    return row


def list_positions(
    include_zero: bool = False,
    book_id: str = "default",
    db_url: str | None = None,
) -> list[dict[str, Any]]:
    """List positions for a book ordered by tier and asset_id."""
    norm_book = _normalize_book_id(book_id)
    clauses = [f"book_id = {_sql_lit(norm_book)}"]
    if not include_zero:
        clauses.append("ABS(qty) > 1e-12")
    where = "WHERE " + " AND ".join(clauses)
    return query_json(
        f"""
        SELECT *
        FROM positions
        {where}
        ORDER BY
            CASE tier WHEN 'core' THEN 0 WHEN 'satellite' THEN 1 WHEN 'cash' THEN 2 ELSE 3 END,
            asset_id ASC
        """,
        db_url=db_url,
    )


def list_trades(
    asset_id: str | None = None,
    limit: int = 30,
    book_id: str = "default",
    db_url: str | None = None,
) -> list[dict[str, Any]]:
    """List recent trades for a book, optionally filtered by asset_id."""
    lim = max(1, int(limit))
    norm_book = _normalize_book_id(book_id)
    clauses = [f"book_id = {_sql_lit(norm_book)}"]
    if asset_id:
        clauses.append(f"asset_id = {_sql_lit(_normalize_asset_id(asset_id))}")
    where = "WHERE " + " AND ".join(clauses)
    return query_json(
        f"""
        SELECT *
        FROM trades
        {where}
        ORDER BY executed_at DESC, id DESC
        LIMIT {lim}
        """,
        db_url=db_url,
    )


def set_thesis(
    asset_id: str,
    summary: str,
    invalidation: str,
    status: str = "active",
    book_id: str = "default",
    actor_id: str | None = None,
    db_url: str | None = None,
) -> dict[str, Any]:
    """Supersede any active thesis for (book_id, asset_id) and insert the new thesis."""
    aid = _normalize_asset_id(asset_id)
    norm_book = _normalize_book_id(book_id)
    resolved_actor = _resolve_actor_id(actor_id)
    if not (summary or "").strip():
        raise ValueError("Thesis summary must be non-empty")
    norm_status = (status or "active").strip().lower()
    stmts = [
        f"""
        UPDATE thesis_notes
        SET status = 'superseded', updated_at = NOW()
        WHERE book_id = {_sql_lit(norm_book)}
          AND asset_id = {_sql_lit(aid)}
          AND kind = 'thesis'
          AND status = 'active'
        """.strip(),
        f"""
        WITH ins AS (
            INSERT INTO thesis_notes (book_id, actor_id, asset_id, kind, summary, invalidation, status)
            VALUES (
                {_sql_lit(norm_book)},
                {_sql_lit(resolved_actor)},
                {_sql_lit(aid)},
                'thesis',
                {_sql_lit(summary)},
                {_sql_lit(invalidation)},
                {_sql_lit(norm_status)}
            )
            RETURNING *
        )
        SELECT row_to_json(ins) FROM ins
        """.strip(),
    ]
    raw = _run_tx_statements(stmts, fetch_last=True, db_url=db_url)
    row = _parse_json_value(raw)
    if not isinstance(row, dict):
        raise RuntimeError(f"Failed to insert thesis for {aid}")
    return row


def add_note(
    asset_id: str,
    body: str,
    book_id: str = "default",
    actor_id: str | None = None,
    db_url: str | None = None,
) -> dict[str, Any]:
    """Append a research/journal note for (book_id, asset_id)."""
    aid = _normalize_asset_id(asset_id)
    norm_book = _normalize_book_id(book_id)
    resolved_actor = _resolve_actor_id(actor_id)
    if not (body or "").strip():
        raise ValueError("Note body must be non-empty")
    sql = f"""
    WITH ins AS (
        INSERT INTO thesis_notes (book_id, actor_id, asset_id, kind, status, body)
        VALUES ({_sql_lit(norm_book)}, {_sql_lit(resolved_actor)}, {_sql_lit(aid)}, 'note', 'active', {_sql_lit(body)})
        RETURNING *
    )
    SELECT row_to_json(ins) FROM ins;
    """
    row = _exec_json_row(sql, db_url=db_url)
    if not row:
        raise RuntimeError(f"Failed to insert note for {aid}")
    return row


def invalidate_thesis(
    asset_id: str,
    reason: str = "",
    book_id: str = "default",
    actor_id: str | None = None,
    db_url: str | None = None,
) -> dict[str, Any]:
    """Mark active thesis for (book_id, asset_id) as invalidated and optionally record a note."""
    aid = _normalize_asset_id(asset_id)
    norm_book = _normalize_book_id(book_id)
    resolved_actor = _resolve_actor_id(actor_id)
    reason_clean = (reason or "").strip()
    note_cte = ""
    note_select = "NULL::json"
    if reason_clean:
        note_cte = f""",
    ins_note AS (
        INSERT INTO thesis_notes (book_id, actor_id, asset_id, kind, status, body)
        VALUES (
            {_sql_lit(norm_book)},
            {_sql_lit(resolved_actor)},
            {_sql_lit(aid)},
            'note',
            'active',
            {_sql_lit(f"[Thesis invalidated] {reason_clean}")}
        )
        RETURNING *
    )"""
        note_select = "(SELECT row_to_json(ins_note) FROM ins_note)"

    sql = f"""
    WITH upd AS (
        UPDATE thesis_notes
        SET status = 'invalidated', updated_at = NOW()
        WHERE book_id = {_sql_lit(norm_book)}
          AND asset_id = {_sql_lit(aid)}
          AND kind = 'thesis'
          AND status = 'active'
        RETURNING *
    ){note_cte}
    SELECT json_build_object(
        'asset_id', {_sql_lit(aid)},
        'book_id', {_sql_lit(norm_book)},
        'invalidated', COALESCE((SELECT json_agg(upd) FROM upd), '[]'::json),
        'note', {note_select}
    )
    """
    raw = _run_tx_statements([sql], fetch_last=True, db_url=db_url)
    row = _parse_json_value(raw)
    return row if isinstance(row, dict) else {"asset_id": aid, "book_id": norm_book, "invalidated": [], "note": None}


def get_thesis_and_notes(
    asset_id: str | None = None,
    limit_notes: int = 10,
    book_id: str = "default",
    db_url: str | None = None,
) -> dict[str, Any]:
    """Fetch thesis & notes for a specific asset or across all assets in a book."""
    lim = max(1, int(limit_notes))
    norm_book = _normalize_book_id(book_id)
    if asset_id is not None:
        aid = _normalize_asset_id(asset_id)
        history = query_json(
            f"""
            SELECT *
            FROM thesis_notes
            WHERE book_id = {_sql_lit(norm_book)}
              AND asset_id = {_sql_lit(aid)}
              AND kind = 'thesis'
            ORDER BY created_at DESC, id DESC
            """,
            db_url=db_url,
        )
        active = next((row for row in history if row.get("status") == "active"), None)
        notes = query_json(
            f"""
            SELECT *
            FROM thesis_notes
            WHERE book_id = {_sql_lit(norm_book)}
              AND asset_id = {_sql_lit(aid)}
              AND kind = 'note'
            ORDER BY created_at DESC, id DESC
            LIMIT {lim}
            """,
            db_url=db_url,
        )
        return {
            "asset_id": aid,
            "book_id": norm_book,
            "active_thesis": active,
            "history": history,
            "notes": notes,
        }

    active_theses = query_json(
        f"""
        SELECT *
        FROM thesis_notes
        WHERE book_id = {_sql_lit(norm_book)}
          AND kind = 'thesis'
          AND status = 'active'
        ORDER BY asset_id ASC, created_at DESC, id DESC
        """,
        db_url=db_url,
    )
    notes = query_json(
        f"""
        SELECT *
        FROM thesis_notes
        WHERE book_id = {_sql_lit(norm_book)}
          AND kind = 'note'
        ORDER BY created_at DESC, id DESC
        LIMIT {lim}
        """,
        db_url=db_url,
    )
    by_asset: dict[str, dict[str, Any]] = {}
    for row in active_theses:
        aid = row["asset_id"]
        by_asset.setdefault(aid, {"active_thesis": None, "notes": []})
        if by_asset[aid]["active_thesis"] is None:
            by_asset[aid]["active_thesis"] = row
    for row in notes:
        aid = row["asset_id"]
        by_asset.setdefault(aid, {"active_thesis": None, "notes": []})
        by_asset[aid]["notes"].append(row)
    return {
        "book_id": norm_book,
        "active_theses": active_theses,
        "notes": notes,
        "by_asset": by_asset,
    }


def save_macro_snapshot(snapshot: dict[str, Any], db_url: str | None = None) -> dict[str, Any]:
    """Persist a daily/intraday macro liquidity & regime snapshot."""
    snap_date = snapshot.get("snapshot_date") or dt.date.today().isoformat()
    raw_json = snapshot.get("raw_json") if "raw_json" in snapshot else snapshot
    sql = f"""
    WITH ins AS (
        INSERT INTO macro_snapshots (
            snapshot_date, soma_usd, tga_usd, rrp_usd, net_liquidity_usd,
            us2y_pct, us10y_pct, move_index, dxy, regime, regime_multiplier, raw_json
        )
        VALUES (
            {_sql_lit(snap_date)},
            {_sql_lit(snapshot.get("soma_usd"))},
            {_sql_lit(snapshot.get("tga_usd"))},
            {_sql_lit(snapshot.get("rrp_usd"))},
            {_sql_lit(snapshot.get("net_liquidity_usd"))},
            {_sql_lit(snapshot.get("us2y_pct"))},
            {_sql_lit(snapshot.get("us10y_pct"))},
            {_sql_lit(snapshot.get("move_index"))},
            {_sql_lit(snapshot.get("dxy"))},
            {_sql_lit(snapshot.get("regime") or "Neutral")},
            {_sql_lit(snapshot.get("regime_multiplier") if snapshot.get("regime_multiplier") is not None else 0.9)},
            {_sql_lit(raw_json)}
        )
        RETURNING *
    )
    SELECT row_to_json(ins) FROM ins;
    """
    row = _exec_json_row(sql, db_url=db_url)
    if not row:
        raise RuntimeError("Failed to save macro snapshot")
    return row


def get_latest_macro(db_url: str | None = None) -> dict[str, Any] | None:
    """Return the most recent macro snapshot or None."""
    rows = query_json(
        """
        SELECT *
        FROM macro_snapshots
        ORDER BY snapshot_date DESC, captured_at DESC, id DESC
        LIMIT 1
        """,
        db_url=db_url,
    )
    return rows[0] if rows else None


def get_macro_history(days: int = 30, db_url: str | None = None) -> list[dict[str, Any]]:
    """Return macro snapshots over the trailing N days."""
    d = max(0, int(days))
    return query_json(
        f"""
        SELECT *
        FROM macro_snapshots
        WHERE snapshot_date >= CURRENT_DATE - ({d} * INTERVAL '1 day')
        ORDER BY snapshot_date DESC, captured_at DESC, id DESC
        """,
        db_url=db_url,
    )


def save_metric_history(
    snapshot_date: dt.date | str,
    asset_id: str,
    price: float | None = None,
    currency: str = "USD",
    change_24h_pct: float | None = None,
    metrics_json: dict[str, Any] | list[Any] | None = None,
    db_url: str | None = None,
) -> dict[str, Any]:
    """Persist an asset spot + metrics history point."""
    aid = _normalize_asset_id(asset_id)
    sql = f"""
    WITH ins AS (
        INSERT INTO metric_history (snapshot_date, asset_id, price, currency, change_24h_pct, metrics_json)
        VALUES (
            {_sql_lit(snapshot_date)},
            {_sql_lit(aid)},
            {_sql_lit(price)},
            {_sql_lit(currency)},
            {_sql_lit(change_24h_pct)},
            {_sql_lit(metrics_json)}
        )
        RETURNING *
    )
    SELECT row_to_json(ins) FROM ins;
    """
    row = _exec_json_row(sql, db_url=db_url)
    if not row:
        raise RuntimeError(f"Failed to save metric_history for {aid}")
    return row


def get_metric_history(asset_id: str, days: int = 30, db_url: str | None = None) -> list[dict[str, Any]]:
    """Return metric history points for an asset over the trailing N days."""
    aid = _normalize_asset_id(asset_id)
    d = max(0, int(days))
    return query_json(
        f"""
        SELECT *
        FROM metric_history
        WHERE asset_id = {_sql_lit(aid)}
          AND snapshot_date >= CURRENT_DATE - ({d} * INTERVAL '1 day')
        ORDER BY snapshot_date DESC, captured_at DESC, id DESC
        """,
        db_url=db_url,
    )


def save_debate(
    asset_id: str,
    mode: str,
    focus: str | None = None,
    bull_case: str = "",
    bear_case: str = "",
    verdict: str = "",
    confidence_pct: float | None = None,
    context_hash: str | None = None,
    raw_json: dict[str, Any] | list[Any] | None = None,
    book_id: str = "default",
    actor_id: str | None = None,
    compliance_status: str | None = None,
    db_url: str | None = None,
    entry_price: float | None = None,
    entry_currency: str | None = None,
    benchmark_symbol: str | None = None,
    benchmark_entry_price: float | None = None,
    macro_regime: str | None = None,
) -> dict[str, Any]:
    """Persist an adversarial bull/bear debate record with optional eval telemetry."""
    aid = _normalize_asset_id(asset_id)
    norm_book = _normalize_book_id(book_id)
    resolved_actor = _resolve_actor_id(actor_id)
    norm_mode = (mode or "manual").strip().lower()
    ep_val = float(entry_price) if entry_price is not None else None
    ec_val = _normalize_currency(entry_currency) if isinstance(entry_currency, str) and entry_currency.strip() else None
    bs_val = benchmark_symbol.strip() if isinstance(benchmark_symbol, str) and benchmark_symbol.strip() else None
    bep_val = float(benchmark_entry_price) if benchmark_entry_price is not None else None
    mr_val = macro_regime.strip() if isinstance(macro_regime, str) and macro_regime.strip() else None
    sql = f"""
    WITH ins AS (
        INSERT INTO debates (
            book_id, actor_id, asset_id, mode, focus, bull_case, bear_case,
            verdict, confidence_pct, context_hash, compliance_status, raw_json,
            entry_price, entry_currency, benchmark_symbol, benchmark_entry_price, macro_regime
        )
        VALUES (
            {_sql_lit(norm_book)},
            {_sql_lit(resolved_actor)},
            {_sql_lit(aid)},
            {_sql_lit(norm_mode)},
            {_sql_lit(focus)},
            {_sql_lit(bull_case)},
            {_sql_lit(bear_case)},
            {_sql_lit(verdict)},
            {_sql_lit(confidence_pct)},
            {_sql_lit(context_hash)},
            {_sql_lit(compliance_status)},
            {_sql_lit(raw_json)},
            {_sql_lit(ep_val)},
            {_sql_lit(ec_val)},
            {_sql_lit(bs_val)},
            {_sql_lit(bep_val)},
            {_sql_lit(mr_val)}
        )
        RETURNING *
    )
    SELECT row_to_json(ins) FROM ins;
    """
    row = _exec_json_row(sql, db_url=db_url)
    if not row:
        raise RuntimeError(f"Failed to save debate for {aid}")
    return row


def list_debates(
    asset_id: str | None = None,
    limit: int = 20,
    book_id: str = "default",
    db_url: str | None = None,
) -> list[dict[str, Any]]:
    """List saved debates for a book, optionally filtered by asset_id."""
    lim = max(1, int(limit))
    norm_book = _normalize_book_id(book_id)
    clauses = [f"book_id = {_sql_lit(norm_book)}"]
    if asset_id:
        clauses.append(f"asset_id = {_sql_lit(_normalize_asset_id(asset_id))}")
    where = "WHERE " + " AND ".join(clauses)
    return query_json(
        f"""
        SELECT *
        FROM debates
        {where}
        ORDER BY created_at DESC, id DESC
        LIMIT {lim}
        """,
        db_url=db_url,
    )


def get_debate(
    debate_id: int,
    book_id: str | None = None,
    db_url: str | None = None,
) -> dict[str, Any] | None:
    """Fetch a single debate by ID (optionally scoped to book_id)."""
    did = int(debate_id)
    clauses = [f"id = {did}"]
    if book_id is not None:
        clauses.append(f"book_id = {_sql_lit(_normalize_book_id(book_id))}")
    where = "WHERE " + " AND ".join(clauses)
    rows = query_json(
        f"SELECT * FROM debates {where} LIMIT 1",
        db_url=db_url,
    )
    return rows[0] if rows else None


def upsert_fx_rates(rates: list[dict[str, Any]], db_url: str | None = None) -> int:
    """Upsert FX rate quotes into fx_rates inside a single atomic transaction."""
    if not rates:
        return 0
    stmts: list[str] = []
    for item in rates:
        qdate = item.get("quote_date")
        if not qdate:
            raise ValueError("FX rate entry missing quote_date")
        base_ccy = _normalize_currency(item.get("base_currency") or "USD").upper()
        quote_ccy = _normalize_currency(item.get("quote_currency")).upper()
        rate = float(item["rate_to_base"])
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError(f"Invalid rate_to_base {item.get('rate_to_base')!r} for {quote_ccy}")
        src = str(item.get("source") or "manual").strip() or "manual"
        stmts.append(
            f"""
            INSERT INTO fx_rates (quote_date, base_currency, quote_currency, rate_to_base, source, fetched_at)
            VALUES (
                {_sql_lit(qdate)}::date,
                {_sql_lit(base_ccy)},
                {_sql_lit(quote_ccy)},
                {_sql_lit(rate)},
                {_sql_lit(src)},
                NOW()
            )
            ON CONFLICT (quote_date, base_currency, quote_currency) DO UPDATE SET
                rate_to_base = EXCLUDED.rate_to_base,
                source = EXCLUDED.source,
                fetched_at = NOW()
            """.strip()
        )
    _run_tx_statements(stmts, fetch_last=False, db_url=db_url)
    return len(stmts)


def get_latest_fx_rates(base_currency: str = "USD", db_url: str | None = None) -> dict[str, dict[str, Any]]:
    """Return the most recent FX rate row per quote_currency for base_currency."""
    base_ccy = _normalize_currency(base_currency).upper()
    rows = query_json(
        f"""
        SELECT DISTINCT ON (UPPER(quote_currency))
            quote_date,
            UPPER(base_currency) AS base_currency,
            UPPER(quote_currency) AS quote_currency,
            rate_to_base,
            source,
            fetched_at
        FROM fx_rates
        WHERE UPPER(base_currency) = {_sql_lit(base_ccy)}
        ORDER BY UPPER(quote_currency) ASC, quote_date DESC, fetched_at DESC
        """,
        db_url=db_url,
    )
    return {str(r["quote_currency"]).upper(): r for r in rows}


def record_audit_event(
    action: str,
    entity_type: str,
    entity_id: str | None = None,
    payload: dict[str, Any] | None = None,
    book_id: str = "default",
    actor_id: str | None = None,
    db_url: str | None = None,
) -> int:
    """Insert an immutable audit event and return its id."""
    clean_action = (action or "").strip()
    clean_entity_type = (entity_type or "").strip()
    if not clean_action or not clean_entity_type:
        raise ValueError("action and entity_type must be non-empty strings")
    norm_book = _normalize_book_id(book_id)
    resolved_actor = _resolve_actor_id(actor_id)
    sql = f"""
    WITH ins AS (
        INSERT INTO audit_events (book_id, actor_id, action, entity_type, entity_id, payload)
        VALUES (
            {_sql_lit(norm_book)},
            {_sql_lit(resolved_actor)},
            {_sql_lit(clean_action)},
            {_sql_lit(clean_entity_type)},
            {_sql_lit(entity_id)},
            COALESCE({_sql_lit(payload if payload is not None else {})}, '{{}}'::jsonb)
        )
        RETURNING id
    )
    SELECT row_to_json(ins) FROM ins
    """
    row = _exec_json_row(sql, db_url=db_url)
    if not row or "id" not in row:
        raise RuntimeError("Failed to insert audit_events row")
    return int(row["id"])


def list_audit_events(
    limit: int = 50,
    action: str | None = None,
    book_id: str | None = None,
    db_url: str | None = None,
) -> list[dict[str, Any]]:
    """List audit events ordered newest-first, optionally filtered by action or book_id."""
    lim = max(1, int(limit))
    clauses: list[str] = []
    if action:
        clauses.append(f"action = {_sql_lit(action.strip())}")
    if book_id:
        clauses.append(f"book_id = {_sql_lit(_normalize_book_id(book_id))}")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return query_json(
        f"""
        SELECT *
        FROM audit_events
        {where}
        ORDER BY event_ts DESC, id DESC
        LIMIT {lim}
        """,
        db_url=db_url,
    )


def save_llm_audit_log(
    dlp_status: str = "clean",
    status: str = "ok",
    book_id: str = "default",
    actor_id: str | None = None,
    asset_id: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    endpoint: str | None = None,
    prompt_sha256: str | None = None,
    response_sha256: str | None = None,
    dlp_findings: list[Any] | None = None,
    meta: dict[str, Any] | None = None,
    db_url: str | None = None,
) -> int:
    """Persist an LLM gateway / DLP compliance audit log entry and return its id."""
    norm_book = _normalize_book_id(book_id)
    resolved_actor = _resolve_actor_id(actor_id)
    norm_asset = _normalize_asset_id(asset_id) if asset_id else None
    clean_dlp = (dlp_status or "clean").strip()
    clean_status = (status or "ok").strip()
    sql = f"""
    WITH ins AS (
        INSERT INTO llm_audit_log (
            book_id, actor_id, asset_id, provider, model, endpoint,
            prompt_sha256, response_sha256, dlp_status, dlp_findings, status, meta
        )
        VALUES (
            {_sql_lit(norm_book)},
            {_sql_lit(resolved_actor)},
            {_sql_lit(norm_asset)},
            {_sql_lit(provider)},
            {_sql_lit(model)},
            {_sql_lit(endpoint)},
            {_sql_lit(prompt_sha256)},
            {_sql_lit(response_sha256)},
            {_sql_lit(clean_dlp)},
            COALESCE({_sql_lit(dlp_findings if dlp_findings is not None else [])}, '[]'::jsonb),
            {_sql_lit(clean_status)},
            COALESCE({_sql_lit(meta if meta is not None else {})}, '{{}}'::jsonb)
        )
        RETURNING id
    )
    SELECT row_to_json(ins) FROM ins
    """
    row = _exec_json_row(sql, db_url=db_url)
    if not row or "id" not in row:
        raise RuntimeError("Failed to insert llm_audit_log row")
    return int(row["id"])


def list_llm_audit_logs(
    limit: int = 50,
    asset_id: str | None = None,
    book_id: str | None = None,
    dlp_status: str | None = None,
    db_url: str | None = None,
) -> list[dict[str, Any]]:
    """List LLM audit log entries ordered newest-first."""
    lim = max(1, int(limit))
    clauses: list[str] = []
    if asset_id:
        clauses.append(f"asset_id = {_sql_lit(_normalize_asset_id(asset_id))}")
    if book_id:
        clauses.append(f"book_id = {_sql_lit(_normalize_book_id(book_id))}")
    if dlp_status:
        clauses.append(f"dlp_status = {_sql_lit(dlp_status.strip())}")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return query_json(
        f"""
        SELECT *
        FROM llm_audit_log
        {where}
        ORDER BY created_at DESC, id DESC
        LIMIT {lim}
        """,
        db_url=db_url,
    )


def _require_non_empty(value: str, field_name: str) -> str:
    """Validate and strip a required non-empty string field."""
    cleaned = (value or "").strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be a non-empty string")
    return cleaned


def get_cached_research(cache_key: str, db_url: str | None = None) -> dict[str, Any] | None:
    """Fetch a non-expired research_cache entry by cache_key, or None if missing/expired."""
    clean_key = _require_non_empty(cache_key, "cache_key")
    rows = query_json(
        f"""
        SELECT cache_key, tool_name, payload, created_at, expires_at
        FROM research_cache
        WHERE cache_key = {_sql_lit(clean_key)}
          AND expires_at > NOW()
        LIMIT 1
        """,
        db_url=db_url,
    )
    return rows[0] if rows else None


def set_cached_research(
    cache_key: str,
    tool_name: str,
    payload: dict[str, Any] | list[Any],
    ttl_seconds: int = 300,
    db_url: str | None = None,
) -> dict[str, Any]:
    """Upsert a research_cache entry with TTL relative to NOW()."""
    clean_key = _require_non_empty(cache_key, "cache_key")
    clean_tool = _require_non_empty(tool_name, "tool_name")
    ttl = float(ttl_seconds)
    if not math.isfinite(ttl):
        raise ValueError(f"ttl_seconds must be finite, got {ttl_seconds!r}")
    sql = f"""
    WITH up AS (
        INSERT INTO research_cache (cache_key, tool_name, payload, created_at, expires_at)
        VALUES (
            {_sql_lit(clean_key)},
            {_sql_lit(clean_tool)},
            {_sql_lit(payload)},
            NOW(),
            NOW() + make_interval(secs => {_sql_lit(ttl)})
        )
        ON CONFLICT (cache_key) DO UPDATE SET
            tool_name = EXCLUDED.tool_name,
            payload = EXCLUDED.payload,
            created_at = NOW(),
            expires_at = EXCLUDED.expires_at
        RETURNING cache_key, tool_name, payload, created_at, expires_at
    )
    SELECT row_to_json(up) FROM up;
    """
    row = _exec_json_row(sql, db_url=db_url)
    if not row:
        raise RuntimeError(f"Failed to upsert research_cache for {clean_key}")
    return row


def purge_expired_cache(db_url: str | None = None) -> int:
    """Delete expired rows from research_cache and return the deleted count."""
    sql = """
    WITH deleted AS (
        DELETE FROM research_cache
        WHERE expires_at <= NOW()
        RETURNING cache_key
    )
    SELECT json_build_object('deleted', COUNT(*)::bigint) FROM deleted;
    """
    row = _exec_json_row(sql, db_url=db_url)
    return int(row["deleted"]) if row else 0


def create_agent_task(
    task_id: str,
    skill: str,
    actor_role: str,
    request_json: dict[str, Any],
    status: str = "submitted",
    db_url: str | None = None,
) -> dict[str, Any]:
    """Insert a new A2A agent_tasks row and return it."""
    clean_id = _require_non_empty(task_id, "task_id")
    clean_skill = _require_non_empty(skill, "skill")
    clean_role = _require_non_empty(actor_role, "actor_role")
    clean_status = _require_non_empty(status, "status")
    req_val = request_json if request_json is not None else {}
    sql = f"""
    WITH ins AS (
        INSERT INTO agent_tasks (task_id, skill, actor_role, status, request_json)
        VALUES (
            {_sql_lit(clean_id)},
            {_sql_lit(clean_skill)},
            {_sql_lit(clean_role)},
            {_sql_lit(clean_status)},
            {_sql_lit(req_val)}
        )
        RETURNING *
    )
    SELECT row_to_json(ins) FROM ins;
    """
    row = _exec_json_row(sql, db_url=db_url)
    if not row:
        raise RuntimeError(f"Failed to create agent_task {clean_id}")
    return row


def update_agent_task(
    task_id: str,
    status: str,
    result_json: dict[str, Any] | None = None,
    error: str | None = None,
    db_url: str | None = None,
) -> dict[str, Any] | None:
    """Update status, result_json, and error for an agent task and return the updated row."""
    clean_id = _require_non_empty(task_id, "task_id")
    clean_status = _require_non_empty(status, "status")
    sql = f"""
    WITH upd AS (
        UPDATE agent_tasks
        SET status = {_sql_lit(clean_status)},
            result_json = {_sql_lit(result_json)},
            error = {_sql_lit(error)},
            updated_at = NOW()
        WHERE task_id = {_sql_lit(clean_id)}
        RETURNING *
    )
    SELECT row_to_json(upd) FROM upd;
    """
    return _exec_json_row(sql, db_url=db_url)


def get_agent_task(task_id: str, db_url: str | None = None) -> dict[str, Any] | None:
    """Fetch an agent_tasks row by task_id, or None if not found."""
    clean_id = _require_non_empty(task_id, "task_id")
    rows = query_json(
        f"""
        SELECT *
        FROM agent_tasks
        WHERE task_id = {_sql_lit(clean_id)}
        LIMIT 1
        """,
        db_url=db_url,
    )
    return rows[0] if rows else None


def count_daily_debates(db_url: str | None = None) -> int:
    """Count non-manual, non-DLP-blocked LLM audit log rows created today in UTC."""
    rows = query_json(
        """
        SELECT COUNT(*)::bigint AS cnt
        FROM llm_audit_log
        WHERE (created_at AT TIME ZONE 'UTC')::date = (NOW() AT TIME ZONE 'UTC')::date
          AND status <> 'dlp_blocked'
          AND dlp_status <> 'manual'
        """,
        db_url=db_url,
    )
    return int(rows[0]["cnt"]) if rows else 0


def sync_debate_outcomes_from_debates(db_url: str | None = None) -> int:
    """Idempotently backfill debate_outcomes rows from debates with positive entry_price."""
    sql = """
    WITH ins AS (
        INSERT INTO debate_outcomes (
            debate_id,
            asset_id,
            asset_class,
            verdict,
            confidence_pct,
            macro_regime,
            entry_date,
            entry_price,
            entry_currency,
            benchmark_symbol,
            benchmark_entry_price
        )
        SELECT
            d.id,
            d.asset_id,
            CASE
                WHEN UPPER(COALESCE(d.benchmark_symbol, '')) = 'SPY' THEN 'equity'
                ELSE 'crypto'
            END,
            COALESCE(d.verdict, ''),
            d.confidence_pct,
            d.macro_regime,
            (d.created_at AT TIME ZONE 'UTC')::date,
            d.entry_price,
            COALESCE(NULLIF(BTRIM(d.entry_currency), ''), 'USD'),
            COALESCE(NULLIF(BTRIM(d.benchmark_symbol), ''), 'BTC'),
            d.benchmark_entry_price
        FROM debates d
        WHERE d.entry_price IS NOT NULL
          AND d.entry_price > 0
          AND NOT EXISTS (
              SELECT 1 FROM debate_outcomes o WHERE o.debate_id = d.id
          )
        ON CONFLICT (debate_id) DO NOTHING
        RETURNING debate_id
    )
    SELECT json_build_object('inserted', COUNT(*)::bigint) FROM ins;
    """
    row = _exec_json_row(sql, db_url=db_url)
    return int(row["inserted"]) if row else 0


def list_debate_outcomes(
    limit: int = 200,
    asset_id: str | None = None,
    db_url: str | None = None,
) -> list[dict[str, Any]]:
    """List debate outcome scorecard rows ordered newest first."""
    lim = max(1, int(limit))
    clauses: list[str] = []
    if asset_id:
        clauses.append(f"asset_id = {_sql_lit(_normalize_asset_id(asset_id))}")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return query_json(
        f"""
        SELECT *
        FROM debate_outcomes
        {where}
        ORDER BY entry_date DESC, debate_id DESC
        LIMIT {lim}
        """,
        db_url=db_url,
    )


def update_debate_outcome_horizon(
    debate_id: int,
    horizon_days: int,
    price: float,
    bench_price: float | None,
    return_pct: float,
    excess_pct: float | None,
    brier_score: float | None,
    drawdown_avoided: bool | None = None,
    db_url: str | None = None,
) -> dict[str, Any] | None:
    """Update 30d, 90d, or 180d outcome metrics for a debate_outcomes row."""
    if isinstance(horizon_days, bool) or int(horizon_days) not in (30, 90, 180):
        raise ValueError(f"horizon_days must be one of 30, 90, 180; got {horizon_days!r}")
    h = int(horizon_days)
    did = int(debate_id)
    assignments = [
        f"price_{h}d = {_sql_lit(float(price))}",
        f"bench_{h}d = {_sql_lit(float(bench_price) if bench_price is not None else None)}",
        f"return_{h}d_pct = {_sql_lit(float(return_pct))}",
        f"excess_{h}d_pct = {_sql_lit(float(excess_pct) if excess_pct is not None else None)}",
        f"brier_{h}d = {_sql_lit(float(brier_score) if brier_score is not None else None)}",
    ]
    if h in (30, 90):
        dd_val = bool(drawdown_avoided) if drawdown_avoided is not None else None
        assignments.append(f"drawdown_avoided_{h}d = {_sql_lit(dd_val)}")
    assignments.append("updated_at = NOW()")
    set_clause = ",\n            ".join(assignments)
    sql = f"""
    WITH upd AS (
        UPDATE debate_outcomes
        SET {set_clause}
        WHERE debate_id = {did}
        RETURNING *
    )
    SELECT row_to_json(upd) FROM upd;
    """
    return _exec_json_row(sql, db_url=db_url)


def annotate_debate_outcome(
    debate_id: int,
    human_score: int,
    human_note: str = "",
    db_url: str | None = None,
) -> dict[str, Any]:
    """Attach a 1..5 human quality score and optional note to a debate outcome."""
    if isinstance(human_score, bool):
        raise ValueError("human_score must be an integer between 1 and 5")
    score = int(human_score)
    if score < 1 or score > 5:
        raise ValueError(f"human_score must be between 1 and 5, got {score}")
    did = int(debate_id)
    note_val = "" if human_note is None else str(human_note)
    sql = f"""
    WITH upd AS (
        UPDATE debate_outcomes
        SET human_score = {_sql_lit(score)},
            human_note = {_sql_lit(note_val)},
            annotated_at = NOW(),
            updated_at = NOW()
        WHERE debate_id = {did}
        RETURNING *
    )
    SELECT row_to_json(upd) FROM upd;
    """
    row = _exec_json_row(sql, db_url=db_url)
    if row is None:
        # Sync any eligible debates (with positive entry_price) and retry once.
        sync_debate_outcomes_from_debates(db_url=db_url)
        row = _exec_json_row(sql, db_url=db_url)
    if row is None:
        raise ValueError(f"debate_outcomes row not found for debate_id={did}")
    return row


def save_eval_run(
    suite: str,
    mode: str,
    cases_total: int,
    cases_passed: int,
    faithfulness_pct: float | None = None,
    adherence_pct: float | None = None,
    privacy_pass_pct: float | None = None,
    ic_rubric_avg: float | None = None,
    ab_win_rate_pct: float | None = None,
    model: str | None = None,
    summary_json: dict[str, Any] | None = None,
    db_url: str | None = None,
) -> dict[str, Any]:
    """Persist an eval harness run summary into eval_runs."""
    clean_suite = _require_non_empty(suite, "suite")
    clean_mode = _require_non_empty(mode, "mode")
    clean_model = model.strip() if isinstance(model, str) and model.strip() else None
    total = int(cases_total)
    passed = int(cases_passed)
    summary_val = summary_json if summary_json is not None else {}

    def _opt_float(val: float | None) -> float | None:
        return float(val) if val is not None else None

    sql = f"""
    WITH ins AS (
        INSERT INTO eval_runs (
            suite,
            mode,
            model,
            cases_total,
            cases_passed,
            faithfulness_pct,
            adherence_pct,
            privacy_pass_pct,
            ic_rubric_avg,
            ab_win_rate_pct,
            summary_json
        )
        VALUES (
            {_sql_lit(clean_suite)},
            {_sql_lit(clean_mode)},
            {_sql_lit(clean_model)},
            {_sql_lit(total)},
            {_sql_lit(passed)},
            {_sql_lit(_opt_float(faithfulness_pct))},
            {_sql_lit(_opt_float(adherence_pct))},
            {_sql_lit(_opt_float(privacy_pass_pct))},
            {_sql_lit(_opt_float(ic_rubric_avg))},
            {_sql_lit(_opt_float(ab_win_rate_pct))},
            COALESCE({_sql_lit(summary_val)}, '{{}}'::jsonb)
        )
        RETURNING *
    )
    SELECT row_to_json(ins) FROM ins;
    """
    row = _exec_json_row(sql, db_url=db_url)
    if not row:
        raise RuntimeError(f"Failed to save eval_runs entry for suite={clean_suite}")
    return row


def list_eval_runs(
    limit: int = 20,
    suite: str | None = None,
    db_url: str | None = None,
) -> list[dict[str, Any]]:
    """List eval_runs entries ordered newest first, optionally filtered by suite."""
    lim = max(1, int(limit))
    clauses: list[str] = []
    if suite and suite.strip():
        clauses.append(f"suite = {_sql_lit(suite.strip())}")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return query_json(
        f"""
        SELECT *
        FROM eval_runs
        {where}
        ORDER BY run_ts DESC, id DESC
        LIMIT {lim}
        """,
        db_url=db_url,
    )
