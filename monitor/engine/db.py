"""PostgreSQL 14 persistence layer via Homebrew psql CLI (stdlib only)."""

from __future__ import annotations

import datetime as dt
import glob
import json
import math
import os
import shutil
import subprocess
from typing import Any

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

SCHEMA_SQL = """
BEGIN;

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

COMMIT;
""".strip()


def resolve_db_url(db_url: str | None = None) -> str:
    """Resolve PostgreSQL connection URL from argument, env, or local default."""
    return (
        db_url
        or os.environ.get("KEEL_DATABASE_URL")
        or os.environ.get("PMON_DATABASE_URL")
        or DEFAULT_DB_URL
    )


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


def _default_tier(asset_id: str, explicit_tier: str | None = None, existing_tier: str | None = None) -> str:
    """Determine position tier cleanly."""
    if asset_id == "cash":
        return "cash"
    if explicit_tier and explicit_tier.strip():
        return explicit_tier.strip().lower()
    if existing_tier and existing_tier.strip():
        return existing_tier.strip().lower()
    return "core" if asset_id in CORE_ASSET_IDS else "satellite"


def _run_psql(sql: str, db_url: str | None = None, *, script: bool = False) -> str:
    """Execute SQL via psql CLI with ON_ERROR_STOP=1."""
    psql = _resolve_psql()
    url = resolve_db_url(db_url)
    cmd = [psql, url, "-X", "-v", "ON_ERROR_STOP=1", "-At"]
    if script:
        cmd.append("-q")
        proc = subprocess.run(cmd, input=sql, capture_output=True, text=True, check=False)
    else:
        cmd.extend(["-c", sql])
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "unknown psql error").strip()
        raise RuntimeError(f"PostgreSQL error ({url}): {err}")
    return proc.stdout.strip()


def query_json(select_sql: str, db_url: str | None = None) -> list[dict[str, Any]]:
    """Run a SELECT query and return rows as a list of Python dicts."""
    inner = select_sql.strip().rstrip(";")
    wrapped = f"SELECT COALESCE(json_agg(t), '[]'::json) FROM ({inner}) t;"
    out = _run_psql(wrapped, db_url=db_url)
    if not out:
        return []
    parsed = json.loads(out)
    if not isinstance(parsed, list):
        raise RuntimeError(f"Expected JSON array from query_json, got: {type(parsed).__name__}")
    return parsed


def _exec_json_row(sql: str, db_url: str | None = None, *, script: bool = False) -> dict[str, Any] | None:
    """Execute a SQL statement returning a single JSON object (or empty)."""
    out = _run_psql(sql, db_url=db_url, script=script)
    if not out:
        return None
    line = out.splitlines()[-1].strip()
    if not line:
        return None
    parsed = json.loads(line)
    return parsed if isinstance(parsed, dict) else None


def init_db(db_url: str | None = None) -> dict[str, Any]:
    """Create all pmon tables and indexes idempotently and return db_status."""
    _run_psql(SCHEMA_SQL, db_url=db_url, script=True)
    return db_status(db_url=db_url)


def db_status(db_url: str | None = None) -> dict[str, Any]:
    """Verify database connectivity, existing tables, and per-table row counts."""
    url = resolve_db_url(db_url)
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
    table_counts: dict[str, int] = {}
    present = [t for t in EXPECTED_TABLES if t in existing]
    if present:
        union_sql = " UNION ALL ".join(
            f"SELECT {_sql_lit(t)} AS table_name, COUNT(*)::bigint AS row_count FROM {t}"
            for t in present
        )
        for row in query_json(union_sql, db_url=url):
            table_counts[row["table_name"]] = int(row["row_count"])
    return {
        "connected": True,
        "database_url": url,
        "initialized": all(t in existing for t in EXPECTED_TABLES),
        "tables": table_counts,
    }


def record_trade(
    asset_id: str | None,
    side: str,
    qty: float,
    price: float | None = None,
    currency: str = "USD",
    fee: float = 0.0,
    note: str = "",
    tier: str | None = None,
    target_weight_pct: float | None = None,
    executed_at: dt.datetime | str | None = None,
    db_url: str | None = None,
) -> dict[str, Any]:
    """Record a trade/cashflow and atomically update the positions ledger."""
    norm_side = (side or "").strip().lower()
    if norm_side not in VALID_TRADE_SIDES:
        raise ValueError(f"Invalid trade side {side!r}; expected one of {sorted(VALID_TRADE_SIDES)}")

    is_cashflow = norm_side in ("deposit", "withdraw")
    aid = _normalize_asset_id(asset_id, default="cash" if is_cashflow else None)

    if is_cashflow:
        if price is None:
            price = 1.0
        if tier is None and aid == "cash":
            tier = "cash"

    qty_f = float(qty)
    if not math.isfinite(qty_f) or qty_f <= 0:
        raise ValueError(f"qty must be finite and > 0, got {qty!r}")

    if price is None:
        raise ValueError(f"price is required for {norm_side}")
    price_f = float(price)
    if not math.isfinite(price_f) or price_f < 0 or (not is_cashflow and price_f <= 0):
        raise ValueError(f"Invalid price {price!r} for {norm_side}")

    fee_f = float(fee or 0.0)
    if not math.isfinite(fee_f) or fee_f < 0:
        raise ValueError(f"fee must be finite and >= 0, got {fee!r}")

    if target_weight_pct is not None:
        tw_f = float(target_weight_pct)
        if not math.isfinite(tw_f) or tw_f < 0 or tw_f > 100:
            raise ValueError(f"target_weight_pct must be between 0 and 100, got {target_weight_pct!r}")
        target_weight_pct = tw_f

    norm_currency = (currency or "USD").strip() or "USD"

    existing_rows = query_json(
        f"SELECT * FROM positions WHERE asset_id = {_sql_lit(aid)} LIMIT 1",
        db_url=db_url,
    )
    existing = existing_rows[0] if existing_rows else None
    old_qty = float(existing["qty"]) if existing else 0.0
    old_avg_cost = float(existing["avg_cost"]) if existing else 0.0
    existing_tier = existing.get("tier") if existing else None
    resolved_tier = _default_tier(aid, explicit_tier=tier, existing_tier=existing_tier)
    resolved_target = (
        target_weight_pct
        if target_weight_pct is not None
        else (existing.get("target_weight_pct") if existing else None)
    )

    if norm_side in ("sell", "withdraw") and qty_f > old_qty + 1e-12:
        raise ValueError(f"Cannot {norm_side} {qty_f} {aid}: only {old_qty} held")

    if norm_side in ("buy", "deposit"):
        new_qty = old_qty + qty_f
        fee_in_cost = fee_f if norm_side == "buy" else 0.0
        new_cost_total = old_qty * old_avg_cost + qty_f * price_f + fee_in_cost
        new_avg_cost = new_cost_total / new_qty if new_qty > 0 else 0.0
        realized_pnl = 0.0
    else:
        new_qty = old_qty - qty_f
        if new_qty < 1e-12:
            new_qty = 0.0
        new_avg_cost = old_avg_cost if new_qty > 0 else 0.0
        realized_pnl = (price_f - old_avg_cost) * qty_f - fee_f if norm_side == "sell" else 0.0

    exec_expr = "NOW()" if executed_at is None else _sql_lit(executed_at)
    tx_sql = f"""
    BEGIN;
    WITH ins_trade AS (
        INSERT INTO trades (asset_id, side, qty, price, currency, fee, note, executed_at)
        VALUES (
            {_sql_lit(aid)},
            {_sql_lit(norm_side)},
            {_sql_lit(qty_f)},
            {_sql_lit(price_f)},
            {_sql_lit(norm_currency)},
            {_sql_lit(fee_f)},
            {_sql_lit(note)},
            {exec_expr}
        )
        RETURNING *
    ),
    up_pos AS (
        INSERT INTO positions (asset_id, qty, avg_cost, currency, tier, target_weight_pct, updated_at)
        VALUES (
            {_sql_lit(aid)},
            {_sql_lit(new_qty)},
            {_sql_lit(new_avg_cost)},
            {_sql_lit(norm_currency)},
            {_sql_lit(resolved_tier)},
            {_sql_lit(resolved_target)},
            NOW()
        )
        ON CONFLICT (asset_id) DO UPDATE SET
            qty = EXCLUDED.qty,
            avg_cost = EXCLUDED.avg_cost,
            currency = EXCLUDED.currency,
            tier = EXCLUDED.tier,
            target_weight_pct = EXCLUDED.target_weight_pct,
            updated_at = NOW()
        RETURNING *
    )
    SELECT json_build_object(
        'trade', (SELECT row_to_json(ins_trade) FROM ins_trade),
        'position', (SELECT row_to_json(up_pos) FROM up_pos)
    );
    COMMIT;
    """
    result = _exec_json_row(tx_sql, db_url=db_url, script=True)
    if not result:
        raise RuntimeError("record_trade returned no result")
    result["realized_pnl"] = round(realized_pnl, 8)
    return result


def set_position_meta(
    asset_id: str,
    tier: str | None = None,
    target_weight_pct: float | None = None,
    db_url: str | None = None,
) -> dict[str, Any]:
    """Update tier and/or target_weight_pct for an asset position."""
    aid = _normalize_asset_id(asset_id)
    if target_weight_pct is not None:
        tw_f = float(target_weight_pct)
        if not math.isfinite(tw_f) or tw_f < 0 or tw_f > 100:
            raise ValueError(f"target_weight_pct must be between 0 and 100, got {target_weight_pct!r}")
        target_weight_pct = tw_f

    norm_tier = tier.strip().lower() if isinstance(tier, str) and tier.strip() else None
    default_insert_tier = _default_tier(aid, explicit_tier=norm_tier)
    sql = f"""
    WITH up AS (
        INSERT INTO positions (asset_id, qty, avg_cost, currency, tier, target_weight_pct, updated_at)
        VALUES (
            {_sql_lit(aid)},
            0,
            0,
            'USD',
            {_sql_lit(default_insert_tier)},
            {_sql_lit(target_weight_pct)},
            NOW()
        )
        ON CONFLICT (asset_id) DO UPDATE SET
            tier = COALESCE({_sql_lit(norm_tier)}, positions.tier),
            target_weight_pct = COALESCE({_sql_lit(target_weight_pct)}, positions.target_weight_pct),
            updated_at = NOW()
        RETURNING *
    )
    SELECT row_to_json(up) FROM up;
    """
    row = _exec_json_row(sql, db_url=db_url)
    if not row:
        raise RuntimeError(f"Failed to update position metadata for {aid}")
    return row


def list_positions(include_zero: bool = False, db_url: str | None = None) -> list[dict[str, Any]]:
    """List positions ordered by tier and asset_id."""
    where = "" if include_zero else "WHERE qty > 0"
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


def list_trades(asset_id: str | None = None, limit: int = 30, db_url: str | None = None) -> list[dict[str, Any]]:
    """List recent trades, optionally filtered by asset_id."""
    lim = max(1, int(limit))
    where = f"WHERE asset_id = {_sql_lit(_normalize_asset_id(asset_id))}" if asset_id else ""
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
    db_url: str | None = None,
) -> dict[str, Any]:
    """Supersede any active thesis for asset_id and insert the new thesis."""
    aid = _normalize_asset_id(asset_id)
    if not (summary or "").strip():
        raise ValueError("Thesis summary must be non-empty")
    norm_status = (status or "active").strip().lower()
    sql = f"""
    BEGIN;
    UPDATE thesis_notes
    SET status = 'superseded', updated_at = NOW()
    WHERE asset_id = {_sql_lit(aid)}
      AND kind = 'thesis'
      AND status = 'active';
    WITH ins AS (
        INSERT INTO thesis_notes (asset_id, kind, summary, invalidation, status)
        VALUES (
            {_sql_lit(aid)},
            'thesis',
            {_sql_lit(summary)},
            {_sql_lit(invalidation)},
            {_sql_lit(norm_status)}
        )
        RETURNING *
    )
    SELECT row_to_json(ins) FROM ins;
    COMMIT;
    """
    row = _exec_json_row(sql, db_url=db_url, script=True)
    if not row:
        raise RuntimeError(f"Failed to insert thesis for {aid}")
    return row


def add_note(asset_id: str, body: str, db_url: str | None = None) -> dict[str, Any]:
    """Append a research/journal note for asset_id."""
    aid = _normalize_asset_id(asset_id)
    if not (body or "").strip():
        raise ValueError("Note body must be non-empty")
    sql = f"""
    WITH ins AS (
        INSERT INTO thesis_notes (asset_id, kind, status, body)
        VALUES ({_sql_lit(aid)}, 'note', 'active', {_sql_lit(body)})
        RETURNING *
    )
    SELECT row_to_json(ins) FROM ins;
    """
    row = _exec_json_row(sql, db_url=db_url)
    if not row:
        raise RuntimeError(f"Failed to insert note for {aid}")
    return row


def invalidate_thesis(asset_id: str, reason: str = "", db_url: str | None = None) -> dict[str, Any]:
    """Mark active thesis for asset_id as invalidated and optionally record a note."""
    aid = _normalize_asset_id(asset_id)
    reason_clean = (reason or "").strip()
    note_cte = ""
    note_select = "NULL::json"
    if reason_clean:
        note_cte = f""",
    ins_note AS (
        INSERT INTO thesis_notes (asset_id, kind, status, body)
        VALUES ({_sql_lit(aid)}, 'note', 'active', {_sql_lit(f"[Thesis invalidated] {reason_clean}")})
        RETURNING *
    )"""
        note_select = "(SELECT row_to_json(ins_note) FROM ins_note)"

    sql = f"""
    BEGIN;
    WITH upd AS (
        UPDATE thesis_notes
        SET status = 'invalidated', updated_at = NOW()
        WHERE asset_id = {_sql_lit(aid)}
          AND kind = 'thesis'
          AND status = 'active'
        RETURNING *
    ){note_cte}
    SELECT json_build_object(
        'asset_id', {_sql_lit(aid)},
        'invalidated', COALESCE((SELECT json_agg(upd) FROM upd), '[]'::json),
        'note', {note_select}
    );
    COMMIT;
    """
    row = _exec_json_row(sql, db_url=db_url, script=True)
    return row or {"asset_id": aid, "invalidated": [], "note": None}


def get_thesis_and_notes(
    asset_id: str | None = None,
    limit_notes: int = 10,
    db_url: str | None = None,
) -> dict[str, Any]:
    """Fetch thesis & notes for a specific asset or across all assets."""
    lim = max(1, int(limit_notes))
    if asset_id is not None:
        aid = _normalize_asset_id(asset_id)
        history = query_json(
            f"""
            SELECT *
            FROM thesis_notes
            WHERE asset_id = {_sql_lit(aid)} AND kind = 'thesis'
            ORDER BY created_at DESC, id DESC
            """,
            db_url=db_url,
        )
        active = next((row for row in history if row.get("status") == "active"), None)
        notes = query_json(
            f"""
            SELECT *
            FROM thesis_notes
            WHERE asset_id = {_sql_lit(aid)} AND kind = 'note'
            ORDER BY created_at DESC, id DESC
            LIMIT {lim}
            """,
            db_url=db_url,
        )
        return {
            "asset_id": aid,
            "active_thesis": active,
            "history": history,
            "notes": notes,
        }

    active_theses = query_json(
        """
        SELECT *
        FROM thesis_notes
        WHERE kind = 'thesis' AND status = 'active'
        ORDER BY asset_id ASC, created_at DESC, id DESC
        """,
        db_url=db_url,
    )
    notes = query_json(
        f"""
        SELECT *
        FROM thesis_notes
        WHERE kind = 'note'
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
    db_url: str | None = None,
) -> dict[str, Any]:
    """Persist an adversarial bull/bear debate record."""
    aid = _normalize_asset_id(asset_id)
    norm_mode = (mode or "manual").strip().lower()
    sql = f"""
    WITH ins AS (
        INSERT INTO debates (
            asset_id, mode, focus, bull_case, bear_case,
            verdict, confidence_pct, context_hash, raw_json
        )
        VALUES (
            {_sql_lit(aid)},
            {_sql_lit(norm_mode)},
            {_sql_lit(focus)},
            {_sql_lit(bull_case)},
            {_sql_lit(bear_case)},
            {_sql_lit(verdict)},
            {_sql_lit(confidence_pct)},
            {_sql_lit(context_hash)},
            {_sql_lit(raw_json)}
        )
        RETURNING *
    )
    SELECT row_to_json(ins) FROM ins;
    """
    row = _exec_json_row(sql, db_url=db_url)
    if not row:
        raise RuntimeError(f"Failed to save debate for {aid}")
    return row


def list_debates(asset_id: str | None = None, limit: int = 20, db_url: str | None = None) -> list[dict[str, Any]]:
    """List saved debates, optionally filtered by asset_id."""
    lim = max(1, int(limit))
    where = f"WHERE asset_id = {_sql_lit(_normalize_asset_id(asset_id))}" if asset_id else ""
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


def get_debate(debate_id: int, db_url: str | None = None) -> dict[str, Any] | None:
    """Fetch a single debate by ID."""
    did = int(debate_id)
    rows = query_json(
        f"SELECT * FROM debates WHERE id = {did} LIMIT 1",
        db_url=db_url,
    )
    return rows[0] if rows else None
