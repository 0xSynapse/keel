"""Backward-compatibility boundary for legacy snapshot schemas and STRK field names."""

from __future__ import annotations

from typing import Any

RESERVED_SNAPSHOT_KEYS = {
    "snapshot_date",
    "fetched_at_utc",
    "errors",
    "spot",
    "assets",
    "macro",
    "active_alerts",
    "notes",
    "diffs",
}


def _normalize_watched_addresses(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if item.get("balance") is None and item.get("balance_strk") is not None:
            item["balance"] = item["balance_strk"]
        out.append(item)
    return out


def extract_prev_asset(prev_data: dict[str, Any] | None, aid: str) -> dict[str, Any] | None:
    """Extract canonical previous asset state, safely merging legacy blocks if present."""
    if not prev_data or not isinstance(prev_data, dict):
        return None
    norm_id = aid.strip().lower()
    assets_map = prev_data.get("assets")
    canonical = (
        dict(assets_map[norm_id])
        if isinstance(assets_map, dict) and isinstance(assets_map.get(norm_id), dict)
        else None
    )

    legacy = None
    if norm_id not in RESERVED_SNAPSHOT_KEYS and isinstance(prev_data.get(norm_id), dict):
        legacy = dict(prev_data[norm_id])

    if canonical is None and legacy is None:
        return None

    merged: dict[str, Any] = {}
    if legacy:
        merged.update(legacy)
    if canonical:
        merged.update(canonical)

    if isinstance(merged.get("watched_addresses"), list):
        merged["watched_addresses"] = _normalize_watched_addresses(merged["watched_addresses"])
    if merged.get("block_number") is None and isinstance(prev_data.get("eth"), dict):
        if norm_id in ("strk", "eth"):
            merged["block_number"] = prev_data["eth"].get("block_number")
    return merged


def _with_strk_aliases(diffs: dict[str, Any]) -> dict[str, Any]:
    out = dict(diffs)
    chgs = []
    for c in diffs.get("watched_address_changes") or []:
        item = dict(c)
        item.setdefault("prev_balance_strk", item.get("prev_balance"))
        item.setdefault("balance_strk", item.get("balance"))
        item.setdefault("delta_strk", item.get("delta"))
        if isinstance(item.get("recent_transfers"), list):
            item["recent_transfers"] = [
                {**tx, "amount_strk": tx.get("amount", tx.get("amount_strk"))}
                for tx in item["recent_transfers"]
            ]
        chgs.append(item)
    out["watched_address_changes"] = chgs

    gw = []
    for tx in diffs.get("recent_gateway_transfers") or []:
        gw.append({**tx, "amount_strk": tx.get("amount", tx.get("amount_strk"))})
    out["recent_gateway_transfers"] = gw
    return out


def attach_legacy_views(
    result: dict[str, Any], eth_block: int | None, eth_gas: float | None
) -> dict[str, Any]:
    """Attach legacy top-level `strk`, `eth`, and `diffs` views for cron compatibility."""
    assets_out = result.get("assets") or {}
    spot = result.get("spot") or {}

    if "strk" in assets_out:
        s = assets_out["strk"]
        sp = spot.get("strk") or {}
        watched_legacy = []
        for w in s.get("watched_addresses") or []:
            watched_legacy.append({**w, "balance_strk": w.get("balance", w.get("balance_strk"))})
        result["strk"] = {
            "token": {
                "price_usd": sp.get("price_usd"),
                "change_24h_pct": sp.get("change_24h_pct"),
                "volume_24h_usd": sp.get("volume_24h_usd"),
                "total_supply": s.get("total_supply"),
            },
            "watched_addresses": watched_legacy,
            "github": s.get("github", {}),
            "forum": s.get("forum", {}),
        }
        result["diffs"] = _with_strk_aliases(s.get("diffs") or {})

    if "eth" in assets_out:
        e = assets_out["eth"]
        ep = spot.get("eth") or {}
        result["eth"] = {
            "price_usd": ep.get("price_usd"),
            "change_24h_pct": ep.get("change_24h_pct"),
            "volume_24h_usd": ep.get("volume_24h_usd"),
            "avg_gas_gwei": e.get("avg_gas_gwei"),
            "block_number": e.get("block_number"),
        }
    elif eth_block is not None or eth_gas is not None:
        result["eth"] = {
            "avg_gas_gwei": eth_gas,
            "block_number": eth_block,
        }

    return result
