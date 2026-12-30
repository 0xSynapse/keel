#!/usr/bin/env python3
"""Multi-asset portfolio monitor entrypoint powered by monitor/engine and assets/*.json."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys
from typing import Any

_MONITOR_DIR = pathlib.Path(__file__).resolve().parent
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

from engine import (  # noqa: E402
    attach_legacy_views,
    classify_transfer,
    compute_asset_diffs,
    compute_earnings_countdown,
    compute_unlock_countdown,
    configure_network_policy,
    discover_assets,
    evaluate_deterministic_alerts,
    extract_prev_asset,
    fetch_discourse_forum,
    fetch_evm_chain_head,
    fetch_evm_erc20_state,
    fetch_evm_erc20_transfers,
    fetch_github_repo,
    fetch_live_macro,
    fetch_snapshot_space,
    fetch_solana_state,
    fetch_spot_prices,
    load_assets,
    load_global_config,
    normalize_role,
    parse_iso_ts,
    resolve_assets_dir,
    resolve_chain_rpc_urls,
    resolve_default_config_path,
    save_macro_snapshot,
    save_metric_history,
)

load_config = load_global_config


def _scan_erc20_transfers(
    asset_cfg: dict[str, Any],
    diffs: dict[str, Any],
    prev_data: dict[str, Any],
    prev_asset: dict[str, Any] | None,
    block_number: int,
    cfg: dict[str, Any],
    errors: list[str],
    logs_url: str | None = None,
) -> None:
    """Populate recent_gateway_transfers and recent_transfers for large ERC-20 deltas."""
    onchain = asset_cfg.get("onchain") or {}
    contract = onchain.get("contract")
    decimals = int(onchain.get("decimals", 18))
    watched = onchain.get("watched_addresses") or []
    if not contract or not watched:
        return

    thresh = asset_cfg.get("thresholds") or {}
    gateway_min = float(thresh.get("gateway_transfer_min", cfg["gateway_transfer_min"]))
    inspect_abs = float(
        thresh.get("transfer_inspect_abs_delta", cfg["transfer_inspect_abs_delta"])
    )
    resolved_logs_url = logs_url or cfg["eth_logs_rpc_url"]
    max_span = int(cfg["eth_logs_max_block_span"])
    max_chunks = int(cfg["eth_logs_max_chunks"])

    prev_blk = (prev_asset or {}).get("block_number") or (prev_data.get("eth") or {}).get(
        "block_number"
    )
    from_block = (
        (int(prev_blk) + 1)
        if isinstance(prev_blk, int)
        else max(0, block_number - max_span * max_chunks)
    )

    category_by_addr = {
        a["address"].lower(): a.get("category", "other") for a in watched if a.get("address")
    }
    explicit_gw = {a.lower() for a in (onchain.get("gateway_addresses") or []) if a}
    gw_roles = {normalize_role(r) for r in (onchain.get("gateway_roles") or ["cex_route"])}
    gateway_addrs = [
        a["address"]
        for a in watched
        if a.get("address")
        and (
            a["address"].lower() in explicit_gw
            or normalize_role(a.get("category")) in gw_roles
        )
    ]

    transfer_cache: dict[str, list[dict[str, Any]]] = {}
    prev_dt = parse_iso_ts(prev_data.get("fetched_at_utc"))
    if prev_dt and gateway_addrs:
        seen_keys: set[tuple[Any, ...]] = set()
        gw_transfers: list[dict[str, Any]] = []
        for addr in gateway_addrs:
            txs = fetch_evm_erc20_transfers(
                addr,
                contract,
                decimals,
                from_block,
                block_number,
                resolved_logs_url,
                max_span,
                max_chunks,
                errors,
                min_amount=gateway_min,
                limit=10,
            )
            transfer_cache[addr.lower()] = txs
            for tx in txs:
                tx_dt = parse_iso_ts(tx.get("timestamp"))
                if tx_dt and tx_dt <= prev_dt:
                    continue
                key = (tx.get("tx_hash"), tx.get("log_index"))
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                tagged = dict(tx)
                tagged["signal"] = classify_transfer(tagged, category_by_addr)
                gw_transfers.append(tagged)
        gw_transfers.sort(key=lambda x: (x.get("block_number") or 0), reverse=True)
        diffs["recent_gateway_transfers"] = gw_transfers

    for chg in diffs.get("watched_address_changes") or []:
        delta_val = float(chg.get("delta", chg.get("delta_strk", 0.0)))
        if abs(delta_val) >= inspect_abs:
            lower = chg["address"].lower()
            txs = transfer_cache.get(lower)
            if txs is None:
                txs = fetch_evm_erc20_transfers(
                    chg["address"],
                    contract,
                    decimals,
                    from_block,
                    block_number,
                    resolved_logs_url,
                    max_span,
                    max_chunks,
                    errors,
                    min_amount=gateway_min,
                    limit=5,
                )
            else:
                txs = txs[:5]
            chg["recent_transfers"] = [
                {**tx, "signal": classify_transfer(tx, category_by_addr)} for tx in txs
            ]


def run_fetch(
    config_path: pathlib.Path,
    assets_dir_override: str | None = None,
    prev_path: str | None = None,
    asset_filter: set[str] | None = None,
    include_disabled: bool = False,
) -> dict[str, Any]:
    """Run deterministic fetch across all enabled assets and assemble JSON output."""
    cfg = load_global_config(config_path)
    sec_cfg = cfg.get("security") or {}
    data_cfg = cfg.get("data") or {}
    configure_network_policy(
        enforce_allowlist=bool(sec_cfg.get("enforce_allowlist", True)),
        allowlisted_hosts=cfg.get("allowlisted_hosts") or None,
        allow_unofficial_sources=bool(data_cfg.get("allow_unofficial_sources", True)),
        allow_custom_llm_hosts=list(sec_cfg.get("custom_llm_hosts") or []),
    )
    assets_dir = resolve_assets_dir(config_path, cfg, assets_dir_override)
    errors: list[str] = []
    include_disabled_ids = asset_filter if (include_disabled and asset_filter) else None
    assets = load_assets(
        assets_dir,
        asset_filter=asset_filter,
        include_disabled_ids=include_disabled_ids,
        errors=errors,
    )

    spot = fetch_spot_prices(assets, errors)

    needs_eth_head = any(
        ((a.get("onchain") or {}).get("chain") == "ethereum")
        and ((a.get("onchain") or {}).get("type") in ("evm_native", "evm_erc20"))
        for a in assets
    )
    eth_block, eth_gas = (
        fetch_evm_chain_head(cfg["eth_rpc_urls"], errors) if needs_eth_head else (None, None)
    )

    prev_data = None
    if prev_path:
        p = pathlib.Path(prev_path)
        if p.is_file():
            try:
                prev_data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                errors.append(f"prev snapshot {p} invalid: {exc}")
        else:
            errors.append(f"prev snapshot path invalid or missing: {p}")

    chain_heads: dict[str, tuple[int | None, float | None]] = {}
    if eth_block is not None or eth_gas is not None:
        chain_heads["ethereum"] = (eth_block, eth_gas)

    today = dt.datetime.now(dt.timezone.utc).date()
    assets_out: dict[str, Any] = {}
    for asset_cfg in assets:
        aid = str(asset_cfg["id"]).lower()
        onchain = asset_cfg.get("onchain") or {}
        onchain_type = (onchain.get("type") or "none").lower()
        chain = (onchain.get("chain") or "ethereum").lower()
        cur: dict[str, Any] = {
            "id": aid,
            "symbol": asset_cfg.get("symbol", aid.upper()),
            "name": asset_cfg.get("name", aid.upper()),
            "enabled": asset_cfg.get("enabled") is True,
            "asset_class": asset_cfg.get("asset_class", "crypto"),
            "archetype": asset_cfg.get("archetype"),
            "spot": spot.get(aid) or {},
        }

        is_evm_onchain = False
        evm_chain_block: int | None = None
        evm_logs_url: str | None = None
        if onchain_type in ("solana", "spl", "sol") or chain == "solana":
            sol_urls, _ = resolve_chain_rpc_urls("solana", cfg)
            if not sol_urls:
                errors.append(f"{aid}: no Solana RPC URLs configured")
            else:
                mint = onchain.get("mint") or onchain.get("contract")
                sol_state = fetch_solana_state(
                    list(onchain.get("watched_addresses") or []),
                    mint=mint,
                    rpc_urls=sol_urls,
                    errors=errors,
                )
                cur["slot"] = sol_state.get("slot")
                cur["watched_addresses"] = sol_state.get("watched_addresses") or []
        elif onchain_type in ("evm_erc20", "evm_native"):
            chain_urls, evm_logs_url = resolve_chain_rpc_urls(chain, cfg)
            if not chain_urls:
                errors.append(f"{aid}: unsupported onchain chain '{chain}' (no RPC URLs configured)")
            else:
                is_evm_onchain = True
                if chain not in chain_heads:
                    chain_heads[chain] = fetch_evm_chain_head(chain_urls, errors)
                evm_chain_block, evm_chain_gas = chain_heads[chain]
                if onchain_type == "evm_erc20" and onchain.get("contract"):
                    supply, watched = fetch_evm_erc20_state(
                        onchain["contract"],
                        int(onchain.get("decimals", 18)),
                        list(onchain.get("watched_addresses") or []),
                        chain_urls,
                        errors,
                    )
                    cur["total_supply"] = supply
                    cur["watched_addresses"] = watched
                    cur["block_number"] = evm_chain_block
                elif onchain_type == "evm_native":
                    cur["avg_gas_gwei"] = evm_chain_gas
                    cur["block_number"] = evm_chain_block

        gh_repos = asset_cfg.get("github_repos") or []
        if gh_repos:
            repos_data = [fetch_github_repo(rc, errors) for rc in gh_repos]
            cur["github"] = repos_data[0]
            cur["github_repos"] = repos_data

        forums = asset_cfg.get("forums") or []
        if forums:
            forums_data = [fetch_discourse_forum(fc, errors) for fc in forums]
            cur["forum"] = forums_data[0]
            cur["forums"] = forums_data

        snapshot_spaces = asset_cfg.get("snapshot_spaces") or []
        if snapshot_spaces:
            spaces_data = [fetch_snapshot_space(str(sp), errors=errors) for sp in snapshot_spaces if sp]
            if spaces_data:
                cur["snapshot"] = spaces_data[0]
                cur["snapshot_spaces"] = spaces_data

        unlock = compute_unlock_countdown(asset_cfg.get("unlock_schedule"), today=today)
        if unlock is not None:
            cur["unlock_countdown"] = unlock

        earnings = compute_earnings_countdown(asset_cfg.get("earnings_schedule"), today=today)
        if earnings is not None:
            cur["earnings_countdown"] = earnings

        prev_asset = extract_prev_asset(prev_data, aid)
        diffs = compute_asset_diffs(asset_cfg, cur, prev_asset)
        if prev_data and is_evm_onchain and onchain_type == "evm_erc20" and evm_chain_block is not None:
            _scan_erc20_transfers(
                asset_cfg,
                diffs,
                prev_data,
                prev_asset,
                evm_chain_block,
                cfg,
                errors,
                logs_url=evm_logs_url,
            )
        cur["diffs"] = diffs
        cur["alerts"] = evaluate_deterministic_alerts(asset_cfg, cur, diffs, today=today)
        assets_out[aid] = cur

    result: dict[str, Any] = {
        "fetched_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "errors": errors,
        "spot": spot,
        "assets": assets_out,
    }
    return attach_legacy_views(result, eth_block, eth_gas)


def _persist_fetch_to_db(
    result: dict[str, Any],
    cfg: dict[str, Any],
    prev_path: str | None = None,
    with_macro: bool = False,
) -> bool:
    """Persist metric_history (and optional macro_snapshots) into PostgreSQL.

    Returns True on success. On failure, appends a readable error and returns False
    so `--record-db` can exit non-zero.
    """
    import os

    db_cfg = cfg.get("database") or {}
    url_env = str(db_cfg.get("url_env") or "KEEL_DATABASE_URL")
    db_url = (
        os.environ.get(url_env)
        or os.environ.get("KEEL_DATABASE_URL")
        or os.environ.get("PMON_DATABASE_URL")
        or db_cfg.get("default_url")
    )
    today_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    errors: list[str] = result.setdefault("errors", [])

    try:
        for aid, info in (result.get("assets") or {}).items():
            sp = info.get("spot") or {}
            price = sp.get("price_usd") if sp.get("price_usd") is not None else sp.get("price")
            currency = sp.get("currency") or "USD"
            metrics_payload = {
                "block_number": info.get("block_number"),
                "slot": info.get("slot"),
                "avg_gas_gwei": info.get("avg_gas_gwei"),
                "total_supply": info.get("total_supply"),
                "alerts": info.get("alerts") or [],
                "unlock_countdown": info.get("unlock_countdown"),
                "earnings_countdown": info.get("earnings_countdown"),
            }
            save_metric_history(
                snapshot_date=today_iso,
                asset_id=aid,
                price=price,
                currency=currency,
                change_24h_pct=sp.get("change_24h_pct"),
                metrics_json=metrics_payload,
                db_url=db_url,
            )

        if with_macro:
            prev_snap: dict[str, Any] | None = None
            if prev_path:
                p = pathlib.Path(prev_path)
                if p.is_file():
                    try:
                        prev_snap = json.loads(p.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        prev_snap = None
            macro_live = fetch_live_macro(
                prev_snapshot=prev_snap,
                risk_cfg=cfg.get("risk"),
                macro_cfg=cfg.get("macro"),
                errors=errors,
            )
            save_macro_snapshot(macro_live, db_url=db_url)
            result["macro_live"] = macro_live
        return True
    except Exception as exc:  # noqa: BLE001 - still emit JSON, but fail the process
        errors.append(f"postgres record-db failed: {exc}")
        return False


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch live allowlisted metrics for configured portfolio assets."
    )
    parser.add_argument(
        "--config",
        default=str(resolve_default_config_path(_MONITOR_DIR)),
        help="Path to config.yaml",
    )
    parser.add_argument("--assets-dir", default=None, help="Override path to assets/*.json")
    parser.add_argument("--prev", default=None, help="Optional path to previous snapshot JSON")
    parser.add_argument(
        "--asset",
        default=None,
        help="Optional comma-separated asset ids to fetch (e.g. strk,eth)",
    )
    parser.add_argument(
        "--list-assets",
        action="store_true",
        help="List discovered asset profiles and exit",
    )
    parser.add_argument(
        "--record-db",
        action="store_true",
        help="Persist fetched asset metrics (and macro with --with-macro) to PostgreSQL",
    )
    parser.add_argument(
        "--with-macro",
        action="store_true",
        help="Include live macro liquidity snapshot when recording to PostgreSQL",
    )
    args = parser.parse_args()

    cfg_path = pathlib.Path(args.config)
    if args.list_assets:
        cfg = load_global_config(cfg_path)
        assets_dir = resolve_assets_dir(cfg_path, cfg, args.assets_dir)
        for p in discover_assets(assets_dir):
            status = "ENABLED " if p.get("enabled") is True else "DISABLED"
            aclass = p.get("asset_class", "crypto")
            print(
                f"{status} | {p.get('id'):<8} | {aclass:<6} | {p.get('symbol'):<8} | "
                f"{p.get('archetype', '-'):<22} | {p.get('_source_file')}"
            )
        return 0

    asset_filter = (
        {x.strip().lower() for x in args.asset.split(",") if x.strip()} if args.asset else None
    )
    result = run_fetch(
        cfg_path,
        assets_dir_override=args.assets_dir,
        prev_path=args.prev,
        asset_filter=asset_filter,
        include_disabled=bool(asset_filter),
    )
    persist_ok = True
    if args.record_db:
        cfg = load_global_config(cfg_path)
        persist_ok = _persist_fetch_to_db(
            result, cfg, prev_path=args.prev, with_macro=bool(args.with_macro)
        )
    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return 0 if persist_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
