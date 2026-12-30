#!/usr/bin/env python3
"""Keel — Investment Research Terminal (`keel`) for Crypto, Equities/ETFs & Macro."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import urllib.parse
from typing import Any

_MONITOR_DIR = pathlib.Path(__file__).resolve().parent
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

import fetch  # noqa: E402
from engine import (  # noqa: E402
    KEEL_VERSION,
    add_note,
    annotate_debate_outcome,
    backfill_debate_outcomes,
    bootstrap_user_home,
    build_context_vault,
    cash_asset_id_for_currency,
    compute_asset_ratio,
    compute_buyback_sensitivity,
    compute_daay,
    compute_kelly_sizing,
    compute_online_scorecard,
    compute_portfolio_valuation,
    compute_reverse_dcf,
    configure_network_policy,
    db_status,
    detect_llm_provider_info,
    discover_assets,
    ensure_book,
    evaluate_deterministic_alerts,
    fetch_equity_quote,
    fetch_fx_rates,
    fetch_live_macro,
    fetch_sec_fundamentals,
    fetch_snapshot_space,
    format_brief_markdown,
    get_debate,
    get_latest_fx_rates,
    get_latest_macro,
    get_macro_history,
    get_metric_history,
    get_thesis_and_notes,
    init_db,
    invalidate_thesis,
    is_valid_evm_address,
    list_audit_events,
    list_debate_outcomes,
    list_debates,
    list_eval_runs,
    list_llm_audit_logs,
    list_positions,
    list_trades,
    load_assets,
    load_global_config,
    migrate_db,
    normalize_quote_currency,
    normalize_role,
    rebuild_ledger,
    record_audit_event,
    record_trade,
    render_dashboard,
    require_fx_rate_to_base,
    resolve_assets_dir,
    resolve_default_config_path,
    resolve_fx_rate,
    run_adversarial_debate,
    run_dashboard_watch,
    run_eval_suite,
    save_debate,
    save_llm_audit_log,
    save_macro_snapshot,
    set_thesis,
    to_float,
    upsert_fx_rates,
    verify_crypto_binance,
)

CRYPTO_ARCHETYPES = (
    "monetary_scarcity",
    "cashflow_buyback",
    "platform_ecosystem",
)
EQUITY_ARCHETYPES = (
    "equity_growth",
    "equity_value_dividend",
    "equity_etf_macro",
)
ALL_ARCHETYPES = CRYPTO_ARCHETYPES + EQUITY_ARCHETYPES
VALID_WALLET_ROLES = ("treasury", "foundation_whale", "cex_route", "bridge", "cex", "other")


class _Ansi:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def wrap(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.enabled else text

    def green(self, text: str) -> str:
        return self.wrap("32", text)

    def red(self, text: str) -> str:
        return self.wrap("31", text)

    def yellow(self, text: str) -> str:
        return self.wrap("33", text)

    def dim(self, text: str) -> str:
        return self.wrap("2", text)

    def bold(self, text: str) -> str:
        return self.wrap("1", text)


def _ansi(no_color: bool = False) -> _Ansi:
    use_color = (not no_color) and sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    return _Ansi(use_color)


def sanitize_asset_id(symbol: str) -> str:
    """Convert any ticker (e.g. '0700.HK', 'BRK-B', '^GSPC') into a safe lowercase id."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", symbol.strip().lower()).strip("_")
    return cleaned or "asset"


def _resolve_dirs(args: argparse.Namespace) -> tuple[pathlib.Path, dict[str, Any], pathlib.Path]:
    cfg_path = pathlib.Path(args.config)
    if not cfg_path.is_file() and cfg_path == resolve_default_config_path(_MONITOR_DIR):
        bootstrap_user_home(cfg_path, monitor_dir=_MONITOR_DIR)
    cfg = load_global_config(cfg_path)
    sec_cfg = cfg.get("security") or {}
    data_cfg = cfg.get("data") or {}
    configure_network_policy(
        enforce_allowlist=bool(sec_cfg.get("enforce_allowlist", True)),
        allowlisted_hosts=cfg.get("allowlisted_hosts") or None,
        allow_unofficial_sources=bool(data_cfg.get("allow_unofficial_sources", True)),
        allow_custom_llm_hosts=list(sec_cfg.get("custom_llm_hosts") or []),
    )
    assets_dir = resolve_assets_dir(cfg_path, cfg, getattr(args, "assets_dir", None))
    assets_dir.mkdir(parents=True, exist_ok=True)
    return cfg_path, cfg, assets_dir


def _resolve_book(args: argparse.Namespace, cfg: dict[str, Any]) -> str:
    raw = (
        getattr(args, "book", None)
        or os.environ.get("KEEL_BOOK")
        or (cfg.get("portfolio") or {}).get("default_book")
        or "default"
    )
    return str(raw).strip() or "default"


def _resolve_base_currency(args: argparse.Namespace, cfg: dict[str, Any]) -> str:
    raw = (
        getattr(args, "base", None)
        or os.environ.get("KEEL_BASE_CURRENCY")
        or (cfg.get("portfolio") or {}).get("base_currency")
        or "USD"
    )
    ccy, _ = normalize_quote_currency(str(raw))
    return ccy


def _find_asset_file(
    assets_dir: pathlib.Path, asset_id: str
) -> tuple[pathlib.Path | None, dict[str, Any] | None]:
    """Find an asset JSON profile by `id` across all non-template files."""
    target = asset_id.strip().lower()
    for p in discover_assets(assets_dir):
        if str(p.get("id") or "").lower() == target:
            src = assets_dir / str(p["_source_file"])
            raw = json.loads(src.read_text(encoding="utf-8"))
            return src, raw
    direct = assets_dir / f"{sanitize_asset_id(target)}.json"
    if direct.is_file():
        return direct, json.loads(direct.read_text(encoding="utf-8"))
    return None, None


def _write_asset_json(path: pathlib.Path, data: dict[str, Any]) -> None:
    """Atomically write an asset JSON profile to prevent torn reads during cron runs."""
    clean = {k: v for k, v in data.items() if not str(k).startswith("_source")}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _parse_dates(raw: str | None) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    for part in raw.split(","):
        ds = part.strip()
        if not ds:
            continue
        dt.date.fromisoformat(ds)
        out.append(ds)
    return sorted(set(out))


def _parse_zone(raw: str | None) -> list[float] | None:
    if not raw:
        return None
    parts = [float(x.strip()) for x in raw.split(",") if x.strip()]
    if len(parts) != 2:
        raise ValueError("--zone requires two comma-separated numbers, e.g. 1.5,1.8")
    return sorted(parts)


def _validate_class_archetype(asset_class: str, archetype: str) -> None:
    if asset_class == "crypto" and archetype not in CRYPTO_ARCHETYPES:
        raise ValueError(
            f"Crypto asset cannot use archetype '{archetype}'. Choose: {', '.join(CRYPTO_ARCHETYPES)}"
        )
    if asset_class == "equity" and archetype not in EQUITY_ARCHETYPES:
        raise ValueError(
            f"Equity asset cannot use archetype '{archetype}'. Choose: {', '.join(EQUITY_ARCHETYPES)}"
        )


def _warn_allowlist(url: str, cfg: dict[str, Any]) -> None:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    allowed = {str(h).lower() for h in (cfg.get("allowlisted_hosts") or [])}
    if host and allowed and host not in allowed:
        print(
            f"Warning: host '{host}' is not in config.yaml allowlisted_hosts "
            "(add it before running in aegis-os mode).",
            file=sys.stderr,
        )


def _build_default_web_metrics(asset_class: str, archetype: str) -> dict[str, Any]:
    if asset_class == "equity":
        if archetype == "equity_value_dividend":
            metrics = ["pe_ttm", "dividend_yield_pct", "fcf_yield_pct", "payout_ratio"]
        elif archetype == "equity_etf_macro":
            metrics = ["daily_fund_flow_usd", "aum_usd", "expense_ratio_pct"]
        else:
            metrics = ["forward_pe", "revenue_yoy_pct", "gross_margin_pct", "analyst_guidance"]
        return {"metrics": metrics, "collection": "manual"}
    if archetype == "cashflow_buyback":
        metrics = ["mcap_usd", "protocol_30d_fees_usd", "buyback_coverage_pct"]
    elif archetype == "platform_ecosystem":
        metrics = ["defi_tvl_usd", "stablecoin_supply_usd", "staking_ratio_pct"]
    else:
        metrics = ["circulating_supply", "cex_net_flow", "oi_usd"]
    return {"metrics": metrics, "collection": "manual"}


def _prompt(label: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default is not None else ""
    val = input(f"{label}{suffix}: ").strip()
    return val if val else (default or "")


def _prompt_float_loop(label: str) -> float | None:
    while True:
        raw = _prompt(label, "")
        if not raw:
            return None
        try:
            return float(raw.replace(",", "").lstrip("$"))
        except ValueError:
            print("  Invalid number, please re-enter (or press Enter to skip).")


def _prompt_dates_loop(label: str) -> str | None:
    while True:
        raw = _prompt(label, "")
        if not raw:
            return None
        try:
            _parse_dates(raw)
            return raw
        except ValueError:
            print("  Invalid date format (expected YYYY-MM-DD), please re-enter or skip.")


def _interactive_wizard(args: argparse.Namespace) -> tuple[argparse.Namespace, dict[str, Any] | None]:
    """Interactive wizard that verifies live price BEFORE prompting for levels."""
    print("=== Add New Research Asset (Crypto / Equity / ETF) — Ctrl-C to cancel ===")
    while True:
        aclass = _prompt("Asset class (crypto / equity)", args.asset_class or "crypto").lower()
        if aclass in ("crypto", "equity"):
            args.asset_class = aclass
            break
        print("  Please enter 'crypto' or 'equity'.")

    prefetched_spot: dict[str, Any] | None = None
    while True:
        sym_hint = "NVDA / 0700.HK / SPY" if aclass == "equity" else "SOL / ZEC / HYPE"
        sym = _prompt(f"Ticker symbol ({sym_hint})", args.symbol or "").upper()
        if not sym:
            print("  Symbol cannot be empty.")
            continue
        args.symbol = sym
        if args.no_verify:
            break
        if aclass == "equity":
            errs: list[str] = []
            q = fetch_equity_quote(args.yahoo_symbol or sym, errs)
            if q:
                prefetched_spot = q
                lo, hi = q.get("fifty_two_week_low"), q.get("fifty_two_week_high")
                rng = f" | 52W {lo:g}-{hi:g}" if (lo is not None and hi is not None) else ""
                print(
                    f"  Verified: {q.get('short_name') or sym} | "
                    f"{q.get('price')} {q.get('currency')} ({q.get('change_24h_pct')}%)"
                    f"{rng} [{q.get('exchange')}]"
                )
                break
            ans = _prompt(f"  Yahoo lookup failed ({'; '.join(errs)}). Retry symbol? [Y/n]", "y").lower()
            if ans in ("n", "no"):
                args.no_verify = True
                break
        else:
            bsym = (args.binance_symbol or f"{re.sub(r'[^A-Z0-9]', '', sym)}USDT").upper()
            v = verify_crypto_binance(bsym)
            if v:
                prefetched_spot = v
                print(f"  Verified: {bsym} @ ${v.get('price_usd')} (24h {v.get('change_24h_pct')}%)")
                break
            ans = _prompt(
                f"  Binance ticker '{bsym}' not found. Retry symbol? (Enter 'n' to keep offline) [Y/n]",
                "y",
            ).lower()
            if ans in ("n", "no"):
                break

    choices = EQUITY_ARCHETYPES if aclass == "equity" else CRYPTO_ARCHETYPES
    default_arch = choices[0]
    print(f"Archetypes: {', '.join(choices)}")
    while True:
        arch = _prompt("Archetype", args.archetype or default_arch)
        if arch in choices:
            args.archetype = arch
            break
        print(f"  Choose one of: {', '.join(choices)}")

    if args.support is None:
        args.support = _prompt_float_loop("Support level support_1 (optional)")
    if args.breakout is None:
        args.breakout = _prompt_float_loop("Breakout level breakout_1 (optional)")

    if aclass == "equity":
        if not args.earnings:
            args.earnings = _prompt_dates_loop("Next earnings date YYYY-MM-DD (optional)")
    else:
        if not args.github:
            gh = _prompt("GitHub repo owner/repo (optional)", "")
            if gh:
                args.github = [gh]
        if not args.forum:
            fm = _prompt("Discourse forum JSON URL (optional)", "")
            if fm:
                args.forum = fm
        if args.forum and not args.keywords:
            args.keywords = _prompt("Forum keywords comma-separated (optional)", "")

    confirm = _prompt(
        f"Create {sanitize_asset_id(args.id or args.symbol)} ({aclass} / {args.archetype})? [Y/n]",
        "y",
    ).lower()
    if confirm in ("n", "no"):
        raise KeyboardInterrupt()
    return args, prefetched_spot


def _cmd_list(args: argparse.Namespace) -> int:
    _cfg_path, _cfg, assets_dir = _resolve_dirs(args)
    errs: list[str] = []
    profiles = discover_assets(assets_dir, errors=errs)
    if args.enabled_only:
        profiles = [p for p in profiles if p.get("enabled") is True]
    if args.asset_class:
        profiles = [p for p in profiles if (p.get("asset_class") or "crypto") == args.asset_class]
    if args.archetype:
        profiles = [p for p in profiles if p.get("archetype") == args.archetype]

    if not profiles:
        print(f"(No matching asset profiles found in {assets_dir})")
    else:
        print(
            f"{'STATUS':<8} | {'ID':<9} | {'CLASS':<6} | {'SYMBOL':<8} | "
            f"{'ARCHETYPE':<21} | {'LEVELS / CATALYSTS'}"
        )
        print("-" * 102)
        for p in profiles:
            status = "ENABLED" if p.get("enabled") is True else "DISABLED"
            aclass = str(p.get("asset_class") or "crypto")
            aid = str(p.get("id") or "")
            sym = str(p.get("symbol") or "")
            arch = str(p.get("archetype") or "-")
            th = p.get("thresholds") or {}
            lvls = th.get("price_levels") or th.get("price_levels_usd") or {}
            hints: list[str] = []
            if lvls.get("support_1") is not None:
                hints.append(f"S1={lvls['support_1']:g}")
            if lvls.get("breakout_1") is not None:
                hints.append(f"B1={lvls['breakout_1']:g}")
            wcnt = len(((p.get("onchain") or {}).get("watched_addresses")) or [])
            if wcnt:
                hints.append(f"{wcnt} wallets")
            if (p.get("unlock_schedule") or {}).get("dates"):
                hints.append(f"unlock:{p['unlock_schedule']['dates'][0]}")
            if (p.get("earnings_schedule") or {}).get("dates"):
                hints.append(f"earn:{p['earnings_schedule']['dates'][0]}")
            stale = _stale_price_level_note(p)
            if stale:
                hints.append("STALE LEVELS")
            print(
                f"{status:<8} | {aid:<9} | {aclass:<6} | {sym:<8} | "
                f"{arch:<21} | {', '.join(hints) or str(p.get('name') or '')}"
            )
    stale_notes = [
        f"{p.get('id')}: {_stale_price_level_note(p)}"
        for p in profiles
        if _stale_price_level_note(p)
    ]
    if stale_notes:
        print("\nStale price-level warnings:")
        for note in stale_notes:
            print(f"  - {note}")
    if errs:
        for e in errs:
            print(f"Warning: {e}", file=sys.stderr)
    return 0


def _cmd_add(args: argparse.Namespace) -> int:
    _cfg_path, cfg, assets_dir = _resolve_dirs(args)
    prefetched: dict[str, Any] | None = None

    if args.interactive or not args.asset_class or not args.symbol:
        args, prefetched = _interactive_wizard(args)

    aclass = args.asset_class.strip().lower()
    symbol = args.symbol.strip().upper()
    aid = sanitize_asset_id(args.id or symbol)

    existing_path, _existing_data = _find_asset_file(assets_dir, aid)
    if existing_path is not None and not args.force:
        raise ValueError(
            f"Asset '{aid}' already exists at {existing_path}. "
            f"Use --force to overwrite or `keel set {aid}` to update."
        )
    target_path = existing_path if (existing_path and args.force) else (assets_dir / f"{aid}.json")

    archetype = args.archetype or ("equity_growth" if aclass == "equity" else "monetary_scarcity")
    _validate_class_archetype(aclass, archetype)

    display_name = args.name
    spot_cfg: dict[str, Any] = {}
    verified_msg = "skipped (--no-verify)"

    if aclass == "equity":
        ysym = (args.yahoo_symbol or symbol).strip()
        spot_cfg = {"yahoo_symbol": ysym, "currency": "USD"}
        if not args.no_verify:
            q = prefetched
            errs: list[str] = []
            if q is None:
                q = fetch_equity_quote(ysym, errs)
            if not q:
                raise ValueError(
                    f"Could not verify Yahoo Finance ticker '{ysym}' ({'; '.join(errs)}). "
                    "Pass --no-verify to create offline."
                )
            spot_cfg["currency"] = q.get("currency") or "USD"
            if not display_name:
                display_name = q.get("short_name") or symbol
            verified_msg = (
                f"Yahoo Finance OK: {display_name} | {q.get('price')} "
                f"{spot_cfg['currency']} ({q.get('exchange')})"
            )
        elif not display_name:
            display_name = symbol
    else:
        bsym = (args.binance_symbol or f"{re.sub(r'[^A-Z0-9]', '', symbol)}USDT").upper()
        spot_cfg = {}
        dl_id = args.defillama_id.strip() if args.defillama_id else (
            f"ethereum:{args.erc20.strip()}" if args.erc20 else None
        )
        if not args.no_verify:
            v = prefetched or verify_crypto_binance(bsym)
            if v:
                spot_cfg["binance_symbol"] = bsym
                if dl_id:
                    spot_cfg["defillama_id"] = dl_id
                verified_msg = f"Binance OK: {bsym} @ ${v.get('price_usd')}"
            else:
                # Never write an invalid binance_symbol (Binance rejects whole ?symbols batch on 400).
                if dl_id:
                    spot_cfg["defillama_id"] = dl_id
                verified_msg = (
                    f"Binance '{bsym}' not listed (omitted to protect batch); "
                    + (f"using defillama_id={dl_id}" if dl_id else "pass --defillama-id for spot feed")
                )
                print(f"Warning: {verified_msg}", file=sys.stderr)
        else:
            spot_cfg["binance_symbol"] = bsym
            if dl_id:
                spot_cfg["defillama_id"] = dl_id
        if not display_name:
            display_name = symbol

    onchain_cfg: dict[str, Any] = {"type": "none"}
    if aclass == "crypto" and args.erc20:
        contract = args.erc20.strip()
        if not is_valid_evm_address(contract):
            raise ValueError(f"Invalid ERC-20 contract address: {contract}")
        onchain_cfg = {
            "type": "evm_erc20",
            "chain": args.chain.strip().lower(),
            "contract": contract,
            "decimals": int(args.decimals),
            "gateway_addresses": [],
            "gateway_roles": ["cex_route"],
            "watched_addresses": [],
        }

    thresholds: dict[str, Any] = {}
    levels: dict[str, Any] = {}
    if args.support is not None:
        levels["support_1"] = float(args.support)
    if args.support2 is not None:
        levels["support_2"] = float(args.support2)
    if args.breakout is not None:
        levels["breakout_1"] = float(args.breakout)
    if levels:
        thresholds["price_levels"] = levels
        thresholds["price_levels_updated"] = dt.datetime.now(dt.timezone.utc).date().isoformat()
    if args.zone:
        thresholds["price_accumulation_zone"] = _parse_zone(args.zone)
    if aclass == "equity":
        thresholds["near_52w_low_pct"] = 5.0
    if onchain_cfg.get("type") == "evm_erc20":
        thresholds.update(
            {
                "treasury_abs_delta": 1_000_000,
                "cex_route_abs_delta": 1_000_000,
                "bridge_or_cex_abs_delta": 15_000_000,
                "transfer_inspect_abs_delta": 1_000_000,
                "gateway_transfer_min": 1_000,
            }
        )

    profile: dict[str, Any] = {
        "id": aid,
        "symbol": symbol,
        "name": display_name,
        "asset_class": aclass,
        "enabled": not args.disabled,
        "archetype": archetype,
        "spot": spot_cfg,
        "onchain": onchain_cfg,
        "github_repos": [
            {
                "repo": r.strip(),
                "commits_limit": 10,
                "watch_files": ["README.md"],
                "extract_status_table": False,
            }
            for r in (args.github or [])
            if r.strip()
        ],
        "forums": [],
        "web_enrichment": _build_default_web_metrics(aclass, archetype),
        "thresholds": thresholds,
    }

    if args.forum:
        furl = args.forum.strip()
        _warn_allowlist(furl, cfg)
        kws = [k.strip().lower() for k in (args.keywords or "").split(",") if k.strip()]
        profile["forums"].append({"type": "discourse", "url": furl, "keywords": kws})

    if aclass == "equity" and args.earnings:
        profile["earnings_schedule"] = {
            "warn_days_before": 5,
            "dates": _parse_dates(args.earnings),
        }
    elif aclass == "crypto" and args.unlock_dates:
        profile["unlock_schedule"] = {
            "amount": float(args.unlock_amount or 0),
            "warn_days_before": 3,
            "dates": _parse_dates(args.unlock_dates),
        }

    if args.inflation is not None or args.take_rate is not None:
        profile["tokenomics"] = {
            "inflation_pct": float(args.inflation or 0.0),
            "buyback_take_rate_pct": float(args.take_rate or 0.0),
        }

    _write_asset_json(target_path, profile)
    print(f"Added {aid} ({aclass} / {archetype}) -> {target_path}")
    print(f"  Verify : {verified_msg}")
    print(f"  Enabled: {profile['enabled']}")
    print(f"  Test   : keel check {aid}")
    return 0


def _parse_wallet_spec(spec: str) -> tuple[str, str, str]:
    first_colon = spec.find(":")
    if first_colon <= 0:
        raise ValueError(f"--add-wallet expects address:label[:role], got '{spec}'")
    addr = spec[:first_colon].strip()
    rest = spec[first_colon + 1 :]
    if not is_valid_evm_address(addr):
        raise ValueError(f"Invalid EVM wallet address in --add-wallet: {addr}")
    if ":" in rest:
        label_part, maybe_role = rest.rsplit(":", 1)
        if maybe_role.strip().lower() in VALID_WALLET_ROLES:
            return addr, label_part.strip(), maybe_role.strip().lower()
    return addr, rest.strip(), "treasury"


def _cmd_set(args: argparse.Namespace) -> int:
    _cfg_path, cfg, assets_dir = _resolve_dirs(args)
    path, data = _find_asset_file(assets_dir, args.id)
    if not path or not data:
        raise ValueError(f"Asset '{args.id}' not found in {assets_dir}")

    aclass = (data.get("asset_class") or "crypto").lower()
    if args.name:
        data["name"] = args.name
    if args.archetype:
        _validate_class_archetype(aclass, args.archetype)
        data["archetype"] = args.archetype

    thresh = data.setdefault("thresholds", {})
    if args.clear_levels:
        for k in (
            "price_levels",
            "price_levels_usd",
            "price_levels_updated",
            "price_accumulation_zone",
            "price_accumulation_zone_usd",
            "price_breakout",
            "price_breakout_usd",
        ):
            thresh.pop(k, None)
        data.pop("price_levels_updated", None)

    lvl_key = "price_levels_usd" if "price_levels_usd" in thresh else "price_levels"
    if any(v is not None for v in (args.support, args.support2, args.breakout)):
        levels = thresh.setdefault(lvl_key, {})
        if args.support is not None:
            levels["support_1"] = float(args.support)
        if args.support2 is not None:
            levels["support_2"] = float(args.support2)
        if args.breakout is not None:
            levels["breakout_1"] = float(args.breakout)
            thresh.pop("price_breakout", None)
            thresh.pop("price_breakout_usd", None)
        thresh["price_levels_updated"] = dt.datetime.now(dt.timezone.utc).date().isoformat()

    if args.zone:
        zkey = (
            "price_accumulation_zone_usd"
            if "price_accumulation_zone_usd" in thresh
            else "price_accumulation_zone"
        )
        thresh[zkey] = _parse_zone(args.zone)

    if args.near_52w_low_pct is not None:
        thresh["near_52w_low_pct"] = float(args.near_52w_low_pct)

    if args.inflation is not None or args.take_rate is not None:
        tok = data.setdefault("tokenomics", {})
        if args.inflation is not None:
            tok["inflation_pct"] = float(args.inflation)
        if args.take_rate is not None:
            tok["buyback_take_rate_pct"] = float(args.take_rate)

    if args.etf is not None:
        we = data.setdefault("web_enrichment", {})
        we["etf"] = args.etf == "true"

    if args.earnings:
        sched = data.setdefault("earnings_schedule", {"warn_days_before": 5, "dates": []})
        sched["dates"] = sorted(set(sched.get("dates") or []) | set(_parse_dates(args.earnings)))
    if args.rm_earnings and data.get("earnings_schedule"):
        rm_e = set(_parse_dates(args.rm_earnings))
        data["earnings_schedule"]["dates"] = [
            d for d in (data["earnings_schedule"].get("dates") or []) if d not in rm_e
        ]
    if args.warn_days is not None:
        if "earnings_schedule" in data:
            data["earnings_schedule"]["warn_days_before"] = int(args.warn_days)
        if "unlock_schedule" in data:
            data["unlock_schedule"]["warn_days_before"] = int(args.warn_days)

    if args.unlock_dates or args.unlock_amount is not None:
        sched = data.setdefault("unlock_schedule", {"amount": 0, "warn_days_before": 3, "dates": []})
        if args.unlock_dates:
            sched["dates"] = sorted(
                set(sched.get("dates") or []) | set(_parse_dates(args.unlock_dates))
            )
        if args.unlock_amount is not None:
            sched["amount"] = float(args.unlock_amount)
    if args.rm_unlock_dates and data.get("unlock_schedule"):
        rm_u = set(_parse_dates(args.rm_unlock_dates))
        data["unlock_schedule"]["dates"] = [
            d for d in (data["unlock_schedule"].get("dates") or []) if d not in rm_u
        ]

    if args.add_github:
        repos = data.setdefault("github_repos", [])
        existing = {r.get("repo") for r in repos}
        for repo in args.add_github:
            if repo.strip() and repo.strip() not in existing:
                repos.append(
                    {
                        "repo": repo.strip(),
                        "commits_limit": 10,
                        "watch_files": ["README.md"],
                        "extract_status_table": False,
                    }
                )
    if args.rm_github and data.get("github_repos"):
        rm_g = {r.strip() for r in args.rm_github}
        data["github_repos"] = [r for r in data["github_repos"] if r.get("repo") not in rm_g]

    if args.add_forum:
        furl = args.add_forum.strip()
        _warn_allowlist(furl, cfg)
        forums = data.setdefault("forums", [])
        if not any(f.get("url") == furl for f in forums):
            forums.append({"type": "discourse", "url": furl, "keywords": []})
    if args.rm_forum and data.get("forums"):
        rm_f = {u.strip() for u in args.rm_forum}
        data["forums"] = [f for f in data["forums"] if f.get("url") not in rm_f]

    if args.add_keywords:
        forums = data.setdefault("forums", [])
        if not forums:
            raise ValueError("No forum configured to attach keywords to; pass --add-forum first.")
        kws = [k.strip().lower() for k in args.add_keywords.split(",") if k.strip()]
        existing_kw = list(forums[0].get("keywords") or [])
        for k in kws:
            if k not in existing_kw:
                existing_kw.append(k)
        forums[0]["keywords"] = existing_kw

    if args.add_wallet:
        onchain = data.setdefault("onchain", {"type": "none"})
        if onchain.get("type") in (None, "none"):
            print(
                f"Warning: {data.get('id')} has onchain.type='none'; wallets won't be polled until ERC-20 is set.",
                file=sys.stderr,
            )
        watched = onchain.setdefault("watched_addresses", [])
        for spec in args.add_wallet:
            addr, label, role = _parse_wallet_spec(spec)
            if not any(w.get("address", "").lower() == addr.lower() for w in watched):
                watched.append({"address": addr, "label": label, "category": role})
    if args.rm_wallet and (data.get("onchain") or {}).get("watched_addresses"):
        rm_w = {a.strip().lower() for a in args.rm_wallet}
        data["onchain"]["watched_addresses"] = [
            w for w in data["onchain"]["watched_addresses"]
            if (w.get("address") or "").lower() not in rm_w
        ]

    _write_asset_json(path, data)
    print(f"Updated {data.get('id')} ({path})")
    return 0


def _cmd_toggle(args: argparse.Namespace, enable: bool) -> int:
    _cfg_path, _cfg, assets_dir = _resolve_dirs(args)
    path, data = _find_asset_file(assets_dir, args.id)
    if not path or not data:
        raise ValueError(f"Asset '{args.id}' not found in {assets_dir}")
    data["enabled"] = enable
    _write_asset_json(path, data)
    print(f"{'ENABLED' if enable else 'DISABLED'} {data.get('id')} ({path.name})")
    return 0


def _cmd_edit(args: argparse.Namespace) -> int:
    _cfg_path, _cfg, assets_dir = _resolve_dirs(args)
    path, _data = _find_asset_file(assets_dir, args.id)
    if not path:
        raise ValueError(f"Asset '{args.id}' not found in {assets_dir}")
    backup = path.read_text(encoding="utf-8")
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    subprocess.run([editor, str(path)], check=False)
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict) or not parsed.get("id"):
            raise ValueError("Missing required 'id' field")
    except Exception as exc:
        path.write_text(backup, encoding="utf-8")
        raise ValueError(f"Invalid JSON after edit ({exc}); restored original file.")
    print(f"Validated and saved {path}")
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    _cfg_path, _cfg, assets_dir = _resolve_dirs(args)
    path, data = _find_asset_file(assets_dir, args.id)
    if not path or not data:
        raise ValueError(f"Asset '{args.id}' not found in {assets_dir}")
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print(f"Asset      : {data.get('symbol')} ({data.get('name')}) [id={data.get('id')}]")
    print(f"File       : {path}")
    print(f"Class/Arch : {data.get('asset_class', 'crypto')} / {data.get('archetype')} | enabled={data.get('enabled')}")
    print(f"Spot       : {json.dumps(data.get('spot') or {}, ensure_ascii=False)}")
    onchain = data.get("onchain") or {}
    watched = onchain.get("watched_addresses") or []
    print(f"On-chain   : {onchain.get('type', 'none')} (chain={onchain.get('chain', '-')}, watched={len(watched)})")
    for w in watched[:15]:
        print(f"             - {w.get('label')} [{normalize_role(w.get('category'))}] {w.get('address')}")
    for r in data.get("github_repos") or []:
        print(f"GitHub     : {r.get('repo')} (watch_files={r.get('watch_files')})")
    for f in data.get("forums") or []:
        print(f"Forum      : {f.get('url')} (keywords={len(f.get('keywords') or [])})")
    if data.get("tokenomics"):
        print(f"Tokenomics : {json.dumps(data['tokenomics'], ensure_ascii=False)}")
    if data.get("unlock_schedule"):
        print(f"Unlocks    : {json.dumps(data['unlock_schedule'], ensure_ascii=False)}")
    if data.get("earnings_schedule"):
        print(f"Earnings   : {json.dumps(data['earnings_schedule'], ensure_ascii=False)}")
    print(f"Thresholds : {json.dumps(data.get('thresholds') or {}, ensure_ascii=False)}")
    return 0


def _cmd_remove(args: argparse.Namespace) -> int:
    _cfg_path, _cfg, assets_dir = _resolve_dirs(args)
    path, data = _find_asset_file(assets_dir, args.id)
    if not path or not data:
        raise ValueError(f"Asset '{args.id}' not found in {assets_dir}")
    if path.name.startswith("_"):
        raise ValueError(f"Refusing to remove template file {path.name}")
    if not args.force:
        ans = input(f"Delete asset profile {data.get('id')} ({path})? [y/N]: ").strip().lower()
        if ans not in ("y", "yes"):
            print("Aborted.")
            return 0
    path.unlink()
    print(f"Removed {data.get('id')} ({path})")
    return 0


def _fmt_price(spot: dict[str, Any]) -> str:
    val = spot.get("price_usd") if spot.get("price_usd") is not None else spot.get("price")
    if val is None:
        return "N/A"
    ccy = spot.get("currency") or "USD"
    prefix = "$" if ccy == "USD" else f"{ccy} "
    if val < 1:
        return f"{prefix}{val:.5g}"
    if val < 100:
        return f"{prefix}{val:,.3f}".rstrip("0").rstrip(".")
    return f"{prefix}{val:,.2f}"


def _format_level_distance(spot: dict[str, Any], asset_cfg: dict[str, Any]) -> str:
    val = spot.get("price_usd") if spot.get("price_usd") is not None else spot.get("price")
    if val is None:
        return "-"
    th = asset_cfg.get("thresholds") or {}
    lvls = th.get("price_levels") or th.get("price_levels_usd") or {}
    zone = th.get("price_accumulation_zone") or th.get("price_accumulation_zone_usd")
    parts: list[str] = []
    if lvls.get("support_1") is not None:
        s1 = float(lvls["support_1"])
        pct = (s1 / float(val) - 1.0) * 100.0
        parts.append(f"S1 {s1:g}({pct:+.1f}%)")
    brk = lvls.get("breakout_1") or th.get("price_breakout") or th.get("price_breakout_usd")
    if brk is not None:
        b1 = float(brk)
        pct = (b1 / float(val) - 1.0) * 100.0
        parts.append(f"B1 {b1:g}({pct:+.1f}%)")
    if isinstance(zone, list) and len(zone) == 2:
        parts.append(f"Zone {zone[0]:g}-{zone[1]:g}")
    return " | ".join(parts) if parts else "-"


def _stale_price_level_note(
    profile: dict[str, Any],
    live_price: float | None = None,
) -> str | None:
    """Warn when configured S1/B1 look outdated or live price is far beyond them."""
    th = profile.get("thresholds") or {}
    lvls = th.get("price_levels") or th.get("price_levels_usd") or {}
    if not any(lvls.get(k) is not None for k in ("support_1", "support_2", "breakout_1")):
        return None
    reasons: list[str] = []
    updated = profile.get("price_levels_updated") or th.get("price_levels_updated")
    if not updated:
        reasons.append("no price_levels_updated date")
    else:
        try:
            updated_d = dt.date.fromisoformat(str(updated)[:10])
            age_days = (dt.datetime.now(dt.timezone.utc).date() - updated_d).days
            if age_days > 180:
                reasons.append(f"levels last updated {updated_d.isoformat()}")
        except ValueError:
            reasons.append("invalid price_levels_updated")
    if live_price is not None:
        try:
            px = float(live_price)
        except (TypeError, ValueError):
            px = None
        if px is not None:
            b1 = lvls.get("breakout_1")
            s1 = lvls.get("support_1")
            if b1 is not None and px > float(b1) * 1.5:
                reasons.append(f"live price {px:g} is far above B1 {float(b1):g}")
            if s1 is not None and px < float(s1) * 0.5:
                reasons.append(f"live price {px:g} is far below S1 {float(s1):g}")
    if not reasons:
        return None
    return "stale price levels: " + "; ".join(reasons)


def _cmd_check(args: argparse.Namespace) -> int:
    cfg_path, cfg, assets_dir = _resolve_dirs(args)
    c = _ansi(args.no_color)

    tokens: list[str] = []
    for item in args.ids or []:
        for part in item.split(","):
            if part.strip():
                tokens.append(sanitize_asset_id(part))
    asset_filter = set(tokens) if tokens else None

    default_assets_dir = resolve_assets_dir(cfg_path, cfg, None).resolve()
    prev_path: str | None = None
    if not args.no_prev:
        if args.prev:
            p = pathlib.Path(args.prev)
            if not p.is_file():
                raise ValueError(f"--prev file does not exist: {p}")
            prev_path = str(p)
        elif assets_dir.resolve() == default_assets_dir:
            default_prev = cfg_path.resolve().parent / "snapshots" / "latest.json"
            if default_prev.is_file():
                prev_path = str(default_prev)

    res = fetch.run_fetch(
        cfg_path,
        assets_dir_override=str(assets_dir),
        prev_path=prev_path,
        asset_filter=asset_filter,
        include_disabled=bool(asset_filter),
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    assets_map = res.get("assets") or {}
    if not assets_map:
        print("No matching assets found.")
        return 1 if asset_filter else 0

    cfg_by_id = {str(p["id"]).lower(): p for p in discover_assets(assets_dir)}
    tz_label = cfg.get("timezone", "UTC")
    prev_label = pathlib.Path(prev_path).name if prev_path else "none"
    print(f"Portfolio Check @ {res.get('fetched_at_utc')} (tz={tz_label}, diff_vs={prev_label}, n={len(assets_map)})")
    print(
        f"{'ID':<9} | {'CLASS':<6} | {'PRICE':<13} | {'1D/24H':<8} | "
        f"{'DIST TO LEVEL':<26} | {'KEY INFO'}"
    )
    print("-" * 108)

    all_alerts: list[dict[str, Any]] = []
    priced_count = 0
    for aid, info in assets_map.items():
        aclass = str(info.get("asset_class") or "crypto")
        sp = info.get("spot") or {}
        if (sp.get("price_usd") is not None) or (sp.get("price") is not None):
            priced_count += 1
        p_str = _fmt_price(sp)
        chg = sp.get("change_24h_pct")
        if chg is not None:
            raw_chg = f"{chg:+.2f}%"
            chg_str = c.green(f"{raw_chg:<8}") if chg > 0 else (c.red(f"{raw_chg:<8}") if chg < 0 else f"{raw_chg:<8}")
        else:
            chg_str = f"{'N/A':<8}"

        dist_str = _format_level_distance(sp, cfg_by_id.get(aid, {}))
        details: list[str] = []
        if not info.get("enabled", True):
            details.append("[DISABLED]")
        if aclass == "equity":
            if sp.get("market_state") and sp["market_state"] != "REGULAR":
                details.append(str(sp["market_state"]))
            lo, hi = sp.get("fifty_two_week_low"), sp.get("fifty_two_week_high")
            if lo is not None and hi is not None:
                details.append(f"52W {lo:g}-{hi:g}")
            ec = info.get("earnings_countdown")
            if ec and ec.get("days_remaining") is not None:
                details.append(f"Earn {ec['days_remaining']}d")
        else:
            if info.get("block_number"):
                details.append(f"Blk {info['block_number']}")
            if info.get("avg_gas_gwei") is not None:
                details.append(f"Gas {info['avg_gas_gwei']}g")
            diffs = info.get("diffs") or {}
            if diffs.get("watched_address_changes"):
                details.append(f"AddrΔ {len(diffs['watched_address_changes'])}")
            if diffs.get("new_commits"):
                details.append(f"+{len(diffs['new_commits'])} commits")
            if diffs.get("forum_keyword_hits"):
                details.append(f"ForumHit {len(diffs['forum_keyword_hits'])}")
            uc = info.get("unlock_countdown")
            if uc and uc.get("days_remaining") is not None:
                details.append(f"Unlock {uc['days_remaining']}d")

        live_px = sp.get("price_usd") if sp.get("price_usd") is not None else sp.get("price")
        stale = _stale_price_level_note(cfg_by_id.get(aid, {}), live_price=to_float(live_px))
        if stale:
            details.append("STALE LEVELS")
        det_str = ", ".join(details) if details else (sp.get("source") or "-")
        line = f"{aid:<9} | {aclass:<6} | {p_str:<13} | {chg_str} | {dist_str[:26]:<26} | {det_str}"
        print(c.dim(line) if not info.get("enabled", True) else line)
        all_alerts.extend(info.get("alerts") or [])
        if stale:
            print(f"  Warning: {aid}: {stale}")

    if all_alerts:
        print("\nTriggered Signals:")
        for a in all_alerts:
            sev = a.get("severity", "INFO")
            badge = c.red("🔴 RED  ") if sev == "RED" else (c.green("🟢 GREEN") if sev == "GREEN" else "⚪ INFO ")
            print(f"  {badge} {a.get('message')}")

    errs = res.get("errors") or []
    if errs:
        print(f"\nWarnings/Errors ({len(errs)}):")
        for e in errs[:5]:
            print(f"  - {e}")
    return 1 if (len(assets_map) > 0 and priced_count == 0) else 0


def _is_likely_equity_symbol(sym: str) -> bool:
    up = sym.upper()
    return any(x in up for x in (".", "^", "="))


def _resolve_db_url_from_cfg(cfg: dict[str, Any] | None = None) -> str | None:
    db_cfg = (cfg or {}).get("database") or {}
    env_name = str(db_cfg.get("url_env") or "KEEL_DATABASE_URL")
    return (
        os.environ.get(env_name)
        or os.environ.get("KEEL_DATABASE_URL")
        or os.environ.get("PMON_DATABASE_URL")
        or db_cfg.get("default_url")
    )


def _fmt_usd_compact(val: float | None) -> str:
    if val is None:
        return "-"
    sign = "-" if val < 0 else ""
    av = abs(val)
    if av >= 1e12:
        return f"{sign}${av / 1e12:.3f}T"
    if av >= 1e9:
        return f"{sign}${av / 1e9:.2f}B"
    if av >= 1e6:
        return f"{sign}${av / 1e6:.2f}M"
    return f"{sign}${av:,.2f}"


def _fetch_any_quote(raw_sym: str, assets_dir: pathlib.Path | None = None) -> tuple[str, str, dict[str, Any] | None]:
    """Resolve live quote across configured asset profiles, Binance, and Yahoo Finance."""
    forced_cls: str | None = None
    sym = raw_sym.strip()
    if ":" in sym:
        pfx, rest = sym.split(":", 1)
        if pfx.lower() in ("crypto", "equity"):
            forced_cls = pfx.lower()
            sym = rest.strip()
    up = sym.upper()
    low = sym.lower()

    if assets_dir is not None:
        _p, prof = _find_asset_file(assets_dir, low)
        if prof:
            sp_cfg = prof.get("spot") or {}
            aclass = str(prof.get("asset_class") or "crypto").lower()
            if aclass == "equity":
                q = fetch_equity_quote(sp_cfg.get("yahoo_symbol") or prof.get("symbol") or up, [])
                if q:
                    return str(prof.get("symbol") or up), "equity", q
            else:
                pair = sp_cfg.get("binance_symbol") or f"{up}USDT"
                v = verify_crypto_binance(pair)
                if v:
                    return str(prof.get("symbol") or up), "crypto", v

    if forced_cls == "crypto" or (forced_cls is None and not _is_likely_equity_symbol(up)):
        pair = up if up.endswith(("USDT", "USDC", "BTC", "ETH")) else f"{up}USDT"
        v = verify_crypto_binance(pair)
        if v:
            return up, "crypto", v

    if forced_cls != "crypto":
        errs: list[str] = []
        q = fetch_equity_quote(up, errs)
        if q:
            return up, "equity", q

    return up, "?", None


def _cmd_quote(args: argparse.Namespace) -> int:
    _cfg_path, _cfg, assets_dir = _resolve_dirs(args)
    c = _ansi(args.no_color)
    print(f"{'TICKER':<11} | {'CLASS':<6} | {'PRICE':<14} | {'1D/24H':<8} | {'STATE / RANGE / VOL':<32} | {'SOURCE'}")
    print("-" * 96)
    ok = 0
    for raw in args.tickers:
        up, row_cls, sp = _fetch_any_quote(raw, assets_dir=assets_dir)
        if sp is None:
            print(f"{up:<11} | {'?':<6} | {'N/A':<14} | {'N/A':<8} | {'Not found on Binance/Yahoo':<32} | -")
            continue

        ok += 1
        p_str = _fmt_price(sp)
        chg = sp.get("change_24h_pct")
        chg_str = (
            c.green(f"{chg:+.2f}%  ") if (chg is not None and chg > 0)
            else (c.red(f"{chg:+.2f}%  ") if (chg is not None and chg < 0) else f"{'N/A':<8}")
        )
        if row_cls == "equity":
            lo, hi = sp.get("fifty_two_week_low"), sp.get("fifty_two_week_high")
            st = sp.get("market_state") or ""
            rng = f"52W {lo:g}-{hi:g}" if (lo is not None and hi is not None) else "-"
            info_str = f"{st} {rng}".strip()
        else:
            vol = sp.get("volume_24h_usd")
            info_str = f"24hVol ${vol/1e6:,.1f}M" if vol else "-"
        print(f"{up:<11} | {row_cls:<6} | {p_str:<14} | {chg_str:<8} | {info_str[:32]:<32} | {sp.get('source')}")
    return 0 if ok > 0 else 1


def _load_latest_snapshot(cfg_path: pathlib.Path) -> dict[str, Any]:
    snap_path = cfg_path.resolve().parent / "snapshots" / "latest.json"
    if not snap_path.is_file():
        raise ValueError(f"No snapshot found at {snap_path}")
    return json.loads(snap_path.read_text(encoding="utf-8"))


def _load_optional_snapshot(cfg_path: pathlib.Path) -> dict[str, Any] | None:
    snap_path = cfg_path.resolve().parent / "snapshots" / "latest.json"
    if not snap_path.is_file():
        return None
    try:
        return json.loads(snap_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _cmd_report(args: argparse.Namespace) -> int:
    cfg_path, _cfg, _assets_dir = _resolve_dirs(args)
    rep_dir = cfg_path.resolve().parent / "reports"
    if not rep_dir.is_dir():
        raise ValueError(f"Reports directory missing: {rep_dir}")
    reports = sorted(rep_dir.glob("*.md"), reverse=True)
    if not reports:
        print("No reports generated yet.")
        return 0
    if args.list_reports:
        for r in reports:
            print(f"{r.stem}  ({r})")
        return 0
    target = (rep_dir / f"{args.date}.md") if args.date else reports[0]
    if not target.is_file():
        raise ValueError(f"Report not found: {target}")
    print(target.read_text(encoding="utf-8").rstrip())
    return 0


def _cmd_macro(args: argparse.Namespace) -> int:
    cfg_path, cfg, _assets_dir = _resolve_dirs(args)
    db_url = _resolve_db_url_from_cfg(cfg)

    if getattr(args, "live", False) or getattr(args, "save", False):
        prev_snap = _load_optional_snapshot(cfg_path)
        prev_30d_net_liq: float | None = None
        try:
            hist = get_macro_history(days=35, db_url=db_url)
            if hist:
                oldest = hist[-1]
                prev_30d_net_liq = to_float(oldest.get("net_liquidity_usd"))
        except Exception as exc:
            print(f"WARNING: macro history read failed; 30d net liquidity delta unavailable: {exc}", file=sys.stderr)
            prev_30d_net_liq = None

        errs: list[str] = []
        live = fetch_live_macro(
            prev_snapshot=prev_snap,
            prev_30d_net_liq=prev_30d_net_liq,
            risk_cfg=cfg.get("risk"),
            macro_cfg=cfg.get("macro"),
            errors=errs,
        )
        saved_row: dict[str, Any] | None = None
        if getattr(args, "save", False):
            saved_row = save_macro_snapshot(live, db_url=db_url)
            live["saved_id"] = saved_row.get("id")

        if getattr(args, "json", False):
            print(json.dumps(live, ensure_ascii=False, indent=2))
            return 0

        print(f"Live Macro Liquidity & Regime ({live.get('captured_at')})")
        print("-" * 76)
        print(
            f"  Regime           : {live.get('regime')} "
            f"(multiplier={live.get('regime_multiplier')}x)"
        )
        for reason in live.get("regime_reasons") or []:
            print(f"                     - {reason}")
        print(f"  Fed SOMA Assets  : {_fmt_usd_compact(live.get('soma_usd'))}  (asOf {live.get('soma_date') or '-'})")
        print(f"  Treasury TGA     : {_fmt_usd_compact(live.get('tga_usd'))}  (asOf {live.get('tga_date') or '-'})")
        print(f"  NY Fed ON RRP    : {_fmt_usd_compact(live.get('rrp_usd'))}  (asOf {live.get('rrp_date') or '-'})")
        delta_30d = live.get("net_liquidity_delta_30d")
        delta_str = f"  [30d delta: {_fmt_usd_compact(delta_30d)}]" if delta_30d is not None else ""
        print(f"  Net Liquidity    : {_fmt_usd_compact(live.get('net_liquidity_usd'))}{delta_str}")
        print(
            f"  US2Y / US10Y     : {live.get('us2y_pct') or '-'}% ({live.get('us2y_source') or '-'})"
            f"  |  {live.get('us10y_pct') or '-'}%"
        )
        print(f"  MOVE / DXY       : {live.get('move_index') or '-'}  |  {live.get('dxy') or '-'}")
        if saved_row:
            print(f"  PostgreSQL       : Saved macro_snapshots id={saved_row.get('id')}")
        if errs:
            print(f"\nWarnings ({len(errs)}):")
            for e in errs[:5]:
                print(f"  - {e}")
        return 0

    snap = _load_latest_snapshot(cfg_path)
    macro = snap.get("macro") or {}
    if getattr(args, "json", False):
        print(json.dumps(macro, ensure_ascii=False, indent=2))
        return 0

    thresh = (cfg.get("macro") or {}).get("thresholds") or {}
    events = macro.get("upcoming_events") or (cfg.get("macro") or {}).get("upcoming_events") or []

    print(f"Macro Liquidity Baseline (snapshot: {snap.get('snapshot_date')})")
    print("-" * 72)
    fed = macro.get("fed_rate_range_pct")
    print(f"  Fed Target Range : {fed[0]:.2f}% - {fed[1]:.2f}% ({macro.get('last_fomc', '-')})" if isinstance(fed, list) and len(fed) == 2 else f"  Fed Rate         : {fed}")
    us2y = macro.get("us2y_yield_pct")
    us2y_th = thresh.get("us2y_yield_low_pct", 4.0)
    print(f"  US2Y Yield       : {us2y}%  [green trigger < {us2y_th}%]")
    pce = macro.get("core_pce_yoy_pct")
    pce_th = thresh.get("core_pce_yoy_low_pct", 2.8)
    pce_disp = f"{pce}%" if pce is not None else "n/a (not in live feed)"
    print(f"  Core PCE YoY     : {pce_disp}  [green trigger < {pce_th}%]")
    unemp = macro.get("unemployment_pct")
    unemp_th = thresh.get("unemployment_high_pct", 4.5)
    unemp_disp = f"{unemp}%" if unemp is not None else "n/a (not in live feed)"
    print(f"  Unemployment     : {unemp_disp}  [red trigger > {unemp_th}%]")
    print(f"  ECB Deposit Rate : {macro.get('ecb_deposit_rate_pct')}%")

    today = dt.datetime.now(dt.timezone.utc).date()
    if events:
        print("\nUpcoming Macro Events:")
        for ev in events:
            ds = ev.get("date")
            try:
                days = (dt.date.fromisoformat(ds) - today).days
                d_str = f"D-{days}" if days >= 0 else f"D+{abs(days)}"
            except ValueError:
                d_str = "-"
            print(f"  {ds} {ev.get('time_et', '')} ET ({d_str:>5}) | {ev.get('name')}")
    return 0


def _cmd_cal(args: argparse.Namespace) -> int:
    cfg_path, cfg, assets_dir = _resolve_dirs(args)
    today = dt.datetime.now(dt.timezone.utc).date()
    horizon = int(args.days)
    items: list[tuple[dt.date, str, str, str]] = []

    for ev in (cfg.get("macro") or {}).get("upcoming_events") or []:
        try:
            d = dt.date.fromisoformat(str(ev.get("date")))
            items.append((d, "MACRO", "US", f"{ev.get('name')} ({ev.get('time_et', '')} ET)"))
        except ValueError:
            continue

    for p in load_assets(assets_dir):
        sym = str(p.get("symbol") or p["id"]).upper()
        us = p.get("unlock_schedule") or {}
        for ds in us.get("dates") or []:
            try:
                d = dt.date.fromisoformat(str(ds))
                amt = us.get("amount")
                items.append((d, "UNLOCK", sym, f"Token unlock ({amt:,.0f} {sym})" if amt else "Token unlock"))
            except ValueError:
                continue
        es = p.get("earnings_schedule") or {}
        for ds in es.get("dates") or []:
            try:
                d = dt.date.fromisoformat(str(ds))
                items.append((d, "EARN", sym, "Scheduled earnings release"))
            except ValueError:
                continue

    upcoming = sorted((it for it in items if 0 <= (it[0] - today).days <= horizon), key=lambda x: x[0])
    if not upcoming:
        print(f"No scheduled catalysts in the next {horizon} days.")
        return 0

    print(f"Catalyst Calendar (next {horizon} days from {today.isoformat()})")
    print(f"{'DATE':<10} | {'COUNTDOWN':<9} | {'TYPE':<7} | {'ASSET':<8} | {'EVENT'}")
    print("-" * 80)
    for d, typ, sym, desc in upcoming:
        days = (d - today).days
        print(f"{d.isoformat():<10} | D-{days:<7} | {typ:<7} | {sym:<8} | {desc}")
    return 0


def _cmd_alerts(args: argparse.Namespace) -> int:
    cfg_path, _cfg, assets_dir = _resolve_dirs(args)
    c = _ansi(args.no_color)
    snap = _load_latest_snapshot(cfg_path)
    print(f"Saved Active Alerts @ {snap.get('snapshot_date')}:")
    for aid in snap.get("active_alerts") or []:
        print(f"  - {aid}")

    if args.live:
        print("\nLive Deterministic Check Across Enabled Assets:")
        default_prev = cfg_path.resolve().parent / "snapshots" / "latest.json"
        res = fetch.run_fetch(
            cfg_path,
            assets_dir_override=str(assets_dir),
            prev_path=str(default_prev) if default_prev.is_file() else None,
        )
        found = 0
        for aid, info in (res.get("assets") or {}).items():
            for a in info.get("alerts") or []:
                found += 1
                sev = a.get("severity", "INFO")
                badge = c.red("🔴 RED  ") if sev == "RED" else (c.green("🟢 GREEN") if sev == "GREEN" else "⚪ INFO ")
                print(f"  {badge} [{aid}] {a.get('message')}")
        if not found:
            print("  ⚪ No live deterministic thresholds triggered.")
    return 0


def _cmd_db(args: argparse.Namespace) -> int:
    _cfg_path, cfg, _assets_dir = _resolve_dirs(args)
    db_url = _resolve_db_url_from_cfg(cfg)
    if args.db_action == "migrate":
        mig = migrate_db(db_url=db_url)
        st = db_status(db_url=db_url)
        st["migration"] = mig
    elif args.db_action == "init":
        st = init_db(db_url=db_url)
    else:
        st = db_status(db_url=db_url)
    if args.json:
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0
    print(f"PostgreSQL Status : {'CONNECTED' if st.get('connected') else 'DISCONNECTED'} ({st.get('database_url')})")
    print(f"Schema Initialized: {st.get('initialized')} (version={st.get('schema_version') or '-'})")
    if st.get("applied_migrations"):
        print(f"Migrations Applied: {', '.join(st['applied_migrations'])}")
    for tbl, cnt in (st.get("tables") or {}).items():
        print(f"  - {tbl:<18}: {cnt} rows")
    for tbl, cnt in (st.get("v3_tables") or {}).items():
        print(f"  - {tbl:<18}: {cnt} rows")
    return 0 if st.get("connected") else 1


def _cmd_trade(args: argparse.Namespace) -> int:
    _cfg_path, cfg, _assets_dir = _resolve_dirs(args)
    db_url = _resolve_db_url_from_cfg(cfg)
    book_id = _resolve_book(args, cfg)
    base_ccy = _resolve_base_currency(args, cfg)
    action = args.trade_action

    if action == "list":
        rows = list_trades(asset_id=args.asset, limit=args.limit, book_id=book_id, db_url=db_url)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        if not rows:
            print(f"No trades recorded yet (book={book_id}).")
            return 0
        print(f"{'ID':<4} | {'BOOK':<10} | {'DATE':<19} | {'ASSET':<10} | {'SIDE':<8} | {'QTY':>12} | {'PRICE':>11} | {'CCY':<5} | {'NOTE'}")
        print("-" * 104)
        for r in rows:
            ts = str(r.get("executed_at") or "")[:19].replace("T", " ")
            print(
                f"{r.get('id'):<4} | {str(r.get('book_id') or book_id):<10} | {ts:<19} | {str(r.get('asset_id')).upper():<10} | "
                f"{str(r.get('side')).upper():<8} | {float(r.get('qty') or 0):>12,.4f} | "
                f"{float(r.get('price') or 0):>11,.4f} | {str(r.get('currency') or 'USD'):<5} | {r.get('note') or ''}"
            )
        return 0

    trade_ccy, _ = normalize_quote_currency(getattr(args, "currency", "USD") or "USD")
    if book_id != "default":
        ensure_book(book_id, base_currency=base_ccy, db_url=db_url)

    fx_rate_to_base = 1.0
    if trade_ccy != base_ccy:
        cached_fx: dict[str, Any] = {}
        try:
            cached_fx = get_latest_fx_rates(base_currency=base_ccy, db_url=db_url) or {}
        except Exception as exc:
            print(f"WARNING: FX cache read failed: {exc}", file=sys.stderr)
            cached_fx = {}
        fx_rate_to_base = require_fx_rate_to_base(
            trade_ccy,
            base_currency=base_ccy,
            cached_rates=cached_fx,
            allow_live=True,
        )

    if action in ("deposit", "withdraw"):
        raw_asset = (getattr(args, "asset", None) or "").strip()
        target_asset = None if raw_asset in ("", "cash") else raw_asset
        eff_cash_id = target_asset or cash_asset_id_for_currency(trade_ccy)
        res = record_trade(
            asset_id=target_asset,
            side=action,
            qty=args.amount,
            price=1.0,
            currency=trade_ccy,
            fee=0.0,
            note=args.note or "",
            tier="cash" if eff_cash_id.startswith("cash") else None,
            book_id=book_id,
            fx_rate_to_base=fx_rate_to_base,
            settle_cash=False,
            db_url=db_url,
        )
    else:
        res = record_trade(
            asset_id=args.id,
            side=action,
            qty=args.qty,
            price=args.price,
            currency=trade_ccy,
            fee=args.fee,
            note=args.note or "",
            tier=getattr(args, "tier", None),
            target_weight_pct=getattr(args, "target_weight", None),
            book_id=book_id,
            fx_rate_to_base=fx_rate_to_base,
            settle_cash=not bool(getattr(args, "no_settle_cash", False)),
            strict_cash=bool(getattr(args, "strict_cash", False)),
            db_url=db_url,
        )

    if getattr(args, "json", False):
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    pos = res["position"]
    tr = res["trade"]
    print(
        f"Recorded #{tr['id']} [{book_id}] {str(tr['side']).upper()} {float(tr['qty']):g} {str(tr['asset_id']).upper()} "
        f"@ {float(tr['price']):g} {tr['currency']} -> pos qty={float(pos['qty']):g}, avg_cost={float(pos['avg_cost']):g}"
        + (f", realized_pnl={res['realized_pnl']:+,.2f}" if tr["side"] == "sell" else "")
    )
    if res.get("margin_warning"):
        cash_pos = res.get("cash_position") or {}
        print(
            f"WARNING: Cash overdraft / margin balance ({cash_pos.get('asset_id', 'cash')}: "
            f"{float(res.get('cash_balance') or 0):+,.2f} {trade_ccy})",
            file=sys.stderr,
        )
    return 0


def _collect_live_spots_for_positions(
    positions: list[dict[str, Any]],
    assets_dir: pathlib.Path,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    profiles = discover_assets(assets_dir)
    prof_by_id = {str(p["id"]).lower(): p for p in profiles}
    needed_ids = {
        str(p["asset_id"]).lower()
        for p in positions
        if not (str(p["asset_id"]).lower() == "cash" or str(p["asset_id"]).lower().startswith("cash:"))
    }
    spot_targets = [prof_by_id[aid] for aid in needed_ids if aid in prof_by_id]
    errs: list[str] = []
    spot = fetch.fetch_spot_prices(spot_targets, errs) if spot_targets else {}
    for aid in needed_ids:
        if aid not in spot:
            _sym, _cls, q = _fetch_any_quote(aid, assets_dir=assets_dir)
            if q:
                spot[aid] = q
    return spot, profiles


def _portfolio_fx_exit_code(val: dict[str, Any], base_ccy: str) -> int:
    if val.get("fx_complete", True):
        return 0
    missing = ", ".join(val.get("missing_fx_currencies") or []) or "unknown"
    print(
        f"ERROR: FX rates missing for {missing} vs {base_ccy}. "
        f"Run `keel fx sync --base {base_ccy}` and retry.",
        file=sys.stderr,
    )
    return 1


def _cmd_portfolio(args: argparse.Namespace) -> int:
    _cfg_path, cfg, assets_dir = _resolve_dirs(args)
    db_url = _resolve_db_url_from_cfg(cfg)
    book_id = _resolve_book(args, cfg)
    base_ccy = _resolve_base_currency(args, cfg)
    c = _ansi(args.no_color)

    positions = list_positions(include_zero=False, book_id=book_id, db_url=db_url)
    spot, profiles = _collect_live_spots_for_positions(positions, assets_dir) if positions else ({}, discover_assets(assets_dir))

    fx_rates: dict[str, dict[str, Any]] = {}
    try:
        fx_rates = get_latest_fx_rates(base_currency=base_ccy, db_url=db_url) or {}
    except Exception as exc:
        print(f"WARNING: FX cache read failed: {exc}", file=sys.stderr)
        fx_rates = {}

    macro_row: dict[str, Any] | None = None
    try:
        macro_row = get_latest_macro(db_url=db_url)
    except Exception as exc:
        print(f"WARNING: macro snapshot read failed; portfolio regime unavailable: {exc}", file=sys.stderr)
        macro_row = None

    val = compute_portfolio_valuation(
        positions,
        spot_prices=spot,
        asset_profiles=profiles,
        macro_regime=macro_row,
        risk_cfg=cfg.get("risk"),
        base_currency=base_ccy,
        fx_rates=fx_rates or None,
    )
    fx_exit = _portfolio_fx_exit_code(val, base_ccy)

    if args.weights_only:
        safe_payload = {
            "book_id": book_id,
            "macro_regime": val["macro_regime"],
            "regime_multiplier": val["regime_multiplier"],
            "core_and_cash_pct": round(val["core_and_cash_pct"], 2),
            "tiers": {k: {"weight_pct": round(v["weight_pct"], 2)} for k, v in val["tiers"].items()},
            "weights_only": val["weights_only"],
            "guardrail_breaches": val["guardrail_breaches"],
            "fx_complete": val.get("fx_complete", True),
            "missing_fx_currencies": val.get("missing_fx_currencies") or [],
        }
        if args.json:
            print(json.dumps(safe_payload, ensure_ascii=False, indent=2))
            return fx_exit
        print(f"Portfolio Weights-Only [{book_id}] (Regime: {val['macro_regime']} {val['regime_multiplier']}x)")
        print(f"{'ASSET':<10} | {'TIER':<10} | {'WEIGHT':>8} | {'TARGET':>8} | {'DRIFT':>8} | {'ACTION'}")
        print("-" * 68)
        for row in val["weights_only"]:
            tgt = f"{row['target_weight_pct']:.1f}%" if row["target_weight_pct"] is not None else "-"
            dr = f"{row['drift_pct']:+.1f}%" if row["drift_pct"] is not None else "-"
            w_str = f"{row['weight_pct']:>7.2f}%" if row.get("weight_pct") is not None else f"{'-':>8}"
            print(
                f"{row['asset_id'].upper():<10} | {row['tier']:<10} | {w_str} | "
                f"{tgt:>8} | {dr:>8} | {row['rebalance_action']}"
            )
        if val["guardrail_breaches"]:
            print("\nGuardrail Warnings:")
            for g in val["guardrail_breaches"]:
                print(f"  {c.red('WARN')} {g['message']}")
        return fx_exit

    if args.json:
        val["book_id"] = book_id
        print(json.dumps(val, ensure_ascii=False, indent=2))
        return fx_exit

    if not val["positions"]:
        print(f"Portfolio ledger is empty (book={book_id}). Use `keel trade deposit <amount>` and `keel trade buy <id> --qty ... --price ...`.")
        return 0

    pnl = val["total_unrealized_pnl_usd"]
    pnl_pct = val["total_unrealized_pnl_pct"]
    print(
        f"Portfolio NAV [{book_id}, {base_ccy}]: {val['total_nav_base']:,.2f} | Cost: {val['total_cost_basis_usd']:,.2f} | "
        f"Unrealized PnL: {pnl:+,.2f} ({pnl_pct:+.2f}%) | Regime: {val['macro_regime']} ({val['regime_multiplier']}x)"
    )
    print(
        f"Tiers: Core {val['tiers']['core']['weight_pct']:.1f}% | "
        f"Satellite {val['tiers']['satellite']['weight_pct']:.1f}% | "
        f"Cash {val['tiers']['cash']['weight_pct']:.1f}% | "
        f"PnL Split: Price {val.get('total_price_pnl', 0.0):+,.2f} / FX {val.get('total_fx_pnl', 0.0):+,.2f}"
    )
    if val.get("margin_warning"):
        print(
            f"  {c.yellow('MARGIN')} Overdraft detected in cash currency: {', '.join(val.get('margin_currencies') or [])}"
        )
    hdr_extra = f" | REBAL Δ{base_ccy} (QTY)" if args.rebalance else ""
    print(
        f"\n{'ASSET':<10} | {'CCY':<4} | {'TIER':<9} | {'QTY':>10} | {'PRICE':>10} | {'SRC':<4} | "
        f"{'VALUE(' + base_ccy + ')':>13} | {'WEIGHT':>7} | {'PNL%':>7}{hdr_extra}"
    )
    print("-" * (116 if args.rebalance else 96))
    fallback_ids: list[str] = []
    for p in val["positions"]:
        rebal_str = ""
        if args.rebalance:
            if p["rebalance_delta_usd"] is not None:
                rebal_str = f" | {p['rebalance_action']} {p['rebalance_delta_usd']:+,.0f} ({p['rebalance_delta_qty']:+.2f})"
            else:
                rebal_str = f" | {p.get('rebalance_action') or '-'}"
        mv = p.get("market_value_base")
        wt = p.get("weight_pct")
        pnl_pct_row = p.get("unrealized_pnl_pct")
        src = str(p.get("price_source") or "")
        src_label = "COST" if src == "avg_cost_fallback" else ("CASH" if src == "cash_par" else "LIVE")
        if src == "avg_cost_fallback":
            fallback_ids.append(str(p["asset_id"]).upper())
        mv_str = f"{mv:>13,.2f}" if mv is not None else f"{'-':>13}"
        wt_str = f"{wt:>6.2f}%" if wt is not None else f"{'-':>7}"
        if src == "avg_cost_fallback":
            pnl_str = f"{'-':>7}"
        else:
            pnl_str = f"{pnl_pct_row:>+6.1f}%" if pnl_pct_row is not None else f"{'-':>7}"
        print(
            f"{p['asset_id'].upper():<10} | {str(p.get('currency') or 'USD'):<4} | {p['tier']:<9} | {p['qty']:>10,.4g} | "
            f"{p['price']:>10,.4g} | {src_label:<4} | {mv_str} | "
            f"{wt_str} | {pnl_str}{rebal_str}"
        )
    if fallback_ids:
        print(
            "WARNING: Live quotes missing for "
            + ", ".join(fallback_ids)
            + "; prices fall back to avg_cost and unrealized PnL is unavailable.",
            file=sys.stderr,
        )
    if val["guardrail_breaches"]:
        print("\nGuardrail Breaches:")
        for b in val["guardrail_breaches"]:
            print(f"  {c.red('BREACH')} {b['message']}")
    return fx_exit


def _cmd_fx(args: argparse.Namespace) -> int:
    _cfg_path, cfg, _assets_dir = _resolve_dirs(args)
    db_url = _resolve_db_url_from_cfg(cfg)
    data_cfg = cfg.get("data") or {}
    base_ccy = _resolve_base_currency(args, cfg)
    action = args.fx_action

    if action == "sync":
        raw_ccys = [x.strip() for x in str(args.currencies or "").split(",") if x.strip()] if args.currencies else None
        res = fetch_fx_rates(
            base_currency=base_ccy,
            currencies=raw_ccys,
            allow_unofficial=bool(data_cfg.get("allow_unofficial_sources", True)),
        )
        rows = res.get("rates") or []
        stored = upsert_fx_rates(rows, db_url=db_url) if rows else 0
        record_audit_event(
            action="fx_sync",
            entity_type="fx_rates",
            entity_id=base_ccy,
            payload={"base_currency": base_ccy, "stored": stored, "source": res.get("source"), "errors": res.get("errors") or []},
            db_url=db_url,
        )
        out = {**res, "stored": stored}
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        print(f"FX Sync ({base_ccy}, date={res.get('quote_date')}, source={res.get('source')}): stored {stored} rate(s)")
        for e in res.get("errors") or []:
            print(f"  WARN: {e}", file=sys.stderr)
        return 0 if res.get("ok") else 1

    if action == "set":
        quote_ccy, _ = normalize_quote_currency(args.currency)
        rate_val = float(args.rate)
        if rate_val <= 0:
            raise ValueError("FX rate must be > 0")
        qdate = args.date or dt.datetime.now(dt.timezone.utc).date().isoformat()
        row = {
            "quote_date": qdate,
            "base_currency": base_ccy,
            "quote_currency": quote_ccy,
            "rate_to_base": rate_val,
            "source": "manual",
        }
        upsert_fx_rates([row], db_url=db_url)
        record_audit_event(
            action="fx_set",
            entity_type="fx_rates",
            entity_id=f"{quote_ccy}/{base_ccy}",
            payload=row,
            db_url=db_url,
        )
        if args.json:
            print(json.dumps(row, ensure_ascii=False, indent=2))
            return 0
        print(f"Set FX override: 1 {quote_ccy} = {rate_val:g} {base_ccy} (date={qdate}, source=manual)")
        return 0

    rates = get_latest_fx_rates(base_currency=base_ccy, db_url=db_url)
    if args.json:
        print(json.dumps({"base_currency": base_ccy, "rates": rates}, ensure_ascii=False, indent=2))
        return 0
    if not rates:
        print(f"No FX rates cached for base {base_ccy}. Run `keel fx sync --base {base_ccy}`.")
        return 0
    print(f"Cached FX Rates (base={base_ccy}, 1 QUOTE = RATE {base_ccy}):")
    print(f"{'CURRENCY':<8} | {'RATE_TO_BASE':>14} | {'QUOTE_DATE':<10} | {'SOURCE'}")
    print("-" * 52)
    for ccy, info in sorted(rates.items()):
        print(
            f"{ccy:<8} | {float(info.get('rate_to_base') or 0):>14.6f} | "
            f"{str(info.get('quote_date') or '')[:10]:<10} | {info.get('source') or '-'}"
        )
    return 0


def _cmd_ledger(args: argparse.Namespace) -> int:
    _cfg_path, cfg, _assets_dir = _resolve_dirs(args)
    db_url = _resolve_db_url_from_cfg(cfg)
    book_id = _resolve_book(args, cfg)
    if args.ledger_action == "rebuild":
        res = rebuild_ledger(
            book_id=book_id,
            strict_cash=bool(getattr(args, "strict_cash", False)),
            db_url=db_url,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        print(
            f"Ledger Rebuilt [{res.get('book_id', book_id)}]: replayed {res.get('trades_replayed', 0)} trade(s), "
            f"{res.get('positions_count', 0)} position(s), realized_pnl_local={float(res.get('realized_pnl_local') or 0):+,.2f}"
        )
        return 0
    raise ValueError(f"Unsupported ledger action: {args.ledger_action}")


def _cmd_audit(args: argparse.Namespace) -> int:
    _cfg_path, cfg, _assets_dir = _resolve_dirs(args)
    db_url = _resolve_db_url_from_cfg(cfg)
    book_filter = getattr(args, "book", None)
    kind = getattr(args, "kind", "all")
    limit = int(getattr(args, "limit", 50))

    events = (
        list_audit_events(
            limit=limit,
            action=getattr(args, "action", None),
            book_id=book_filter,
            db_url=db_url,
        )
        if kind in ("all", "events")
        else []
    )
    llm_logs = (
        list_llm_audit_logs(
            limit=limit,
            book_id=book_filter,
            db_url=db_url,
        )
        if kind in ("all", "llm")
        else []
    )
    bundle = {"audit_events": events, "llm_audit_log": llm_logs}

    if args.audit_action == "export":
        text = json.dumps(bundle, ensure_ascii=False, indent=2) + "\n"
        if getattr(args, "out", None):
            out_path = pathlib.Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(text, encoding="utf-8")
            print(f"Exported {len(events)} audit event(s) and {len(llm_logs)} LLM log(s) to {out_path}")
        else:
            sys.stdout.write(text)
        return 0

    if getattr(args, "json", False):
        print(json.dumps(bundle, ensure_ascii=False, indent=2))
        return 0

    print(f"Audit Events ({len(events)}):")
    for ev in events:
        ts = str(ev.get("event_ts") or "")[:19].replace("T", " ")
        print(
            f"  #{ev.get('id')} [{ts}] {ev.get('book_id', 'default')} | {ev.get('actor_id', 'local')} | "
            f"{ev.get('action')} ({ev.get('entity_type')}:{ev.get('entity_id') or '-'})"
        )
    if kind in ("all", "llm"):
        print(f"\nLLM Compliance Audit Log ({len(llm_logs)}):")
        for lg in llm_logs:
            ts = str(lg.get("created_at") or "")[:19].replace("T", " ")
            print(
                f"  #{lg.get('id')} [{ts}] {lg.get('asset_id') or '-'} | {lg.get('provider') or '-'} ({lg.get('model') or '-'}) | "
                f"dlp={lg.get('dlp_status')} | status={lg.get('status')}"
            )
    return 0


def _cmd_thesis(args: argparse.Namespace) -> int:
    _cfg_path, cfg, _assets_dir = _resolve_dirs(args)
    db_url = _resolve_db_url_from_cfg(cfg)
    book_id = _resolve_book(args, cfg)
    action = args.thesis_action
    if book_id != "default":
        ensure_book(book_id, db_url=db_url)

    if action == "set":
        row = set_thesis(args.id, args.summary, args.invalidation, book_id=book_id, db_url=db_url)
        if args.json:
            print(json.dumps(row, ensure_ascii=False, indent=2))
            return 0
        print(f"[{row['asset_id']}] Active thesis set (id={row['id']}, book={book_id}): {row['summary']}")
        print(f"  Invalidation: {row['invalidation']}")
        return 0

    if action == "invalidate":
        res = invalidate_thesis(args.id, reason=args.reason or "", book_id=book_id, db_url=db_url)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        print(f"[{res['asset_id']}] Invalidated {len(res.get('invalidated') or [])} active thesis row(s) [{book_id}].")
        return 0

    data = get_thesis_and_notes(asset_id=args.id, book_id=book_id, db_url=db_url)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    if args.id:
        th = data.get("active_thesis")
        print(f"Thesis for {data['asset_id'].upper()} [{book_id}]:")
        if th:
            print(f"  Status      : {th['status']} (id={th['id']}, {str(th['created_at'])[:19]})")
            print(f"  Summary     : {th['summary']}")
            print(f"  Invalidation: {th['invalidation']}")
        else:
            print("  No active thesis.")
        if data.get("notes"):
            print("Recent Notes:")
            for n in data["notes"]:
                print(f"  - [{str(n['created_at'])[:19]}] {n['body']}")
    else:
        for th in data.get("active_theses") or []:
            print(f"[{th['asset_id'].upper()}] {th['summary']}  |  Invalidation: {th['invalidation']}")
        if not (data.get("active_theses") or []):
            print("No active theses stored in PostgreSQL.")
    return 0


def _cmd_note(args: argparse.Namespace) -> int:
    _cfg_path, cfg, _assets_dir = _resolve_dirs(args)
    db_url = _resolve_db_url_from_cfg(cfg)
    book_id = _resolve_book(args, cfg)
    if book_id != "default":
        ensure_book(book_id, db_url=db_url)
    body = " ".join(args.text).strip()
    row = add_note(args.id, body, book_id=book_id, db_url=db_url)
    if args.json:
        print(json.dumps(row, ensure_ascii=False, indent=2))
        return 0
    print(f"[{row['asset_id']}] Saved note id={row['id']} [{book_id}]: {row['body']}")
    return 0


def _cmd_history(args: argparse.Namespace) -> int:
    _cfg_path, cfg, _assets_dir = _resolve_dirs(args)
    db_url = _resolve_db_url_from_cfg(cfg)
    target = sanitize_asset_id(args.target)
    if target == "macro":
        rows = get_macro_history(days=args.days, db_url=db_url)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        if not rows:
            print(f"No macro_snapshots rows in last {args.days}d.")
            return 0
        print(f"{'DATE':<10} | {'REGIME':<11} | {'MULT':>4} | {'NET LIQ':>10} | {'US2Y':>6} | {'MOVE':>6} | {'DXY':>6}")
        print("-" * 74)
        for r in rows:
            us2y = f"{float(r['us2y_pct']):.2f}%" if r.get("us2y_pct") is not None else "-"
            mv = f"{float(r['move_index']):.1f}" if r.get("move_index") is not None else "-"
            dx = f"{float(r['dxy']):.2f}" if r.get("dxy") is not None else "-"
            print(
                f"{str(r.get('snapshot_date')):<10} | {str(r.get('regime')):<11} | "
                f"{float(r.get('regime_multiplier') or 0):>3.1f}x | {_fmt_usd_compact(to_float(r.get('net_liquidity_usd'))):>10} | "
                f"{us2y:>6} | {mv:>6} | {dx:>6}"
            )
        return 0

    rows = get_metric_history(target, days=args.days, db_url=db_url)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print(f"No metric_history rows for {target} in last {args.days}d.")
        return 0
    print(f"{'DATE':<10} | {'ASSET':<8} | {'PRICE':>12} | {'24H/1D':>8} | {'ALERTS'}")
    print("-" * 64)
    for r in rows:
        p = float(r["price"]) if r.get("price") is not None else None
        p_str = f"{r.get('currency') or 'USD'} {p:,.4g}" if p is not None else "-"
        chg = f"{float(r['change_24h_pct']):+.2f}%" if r.get("change_24h_pct") is not None else "-"
        al = len(((r.get("metrics_json") or {}).get("alerts") or []))
        print(f"{str(r.get('snapshot_date')):<10} | {str(r.get('asset_id')).upper():<8} | {p_str:>12} | {chg:>8} | {al}")
    return 0


def _cmd_calc_rdcf(args: argparse.Namespace) -> int:
    _cfg_path, _cfg, assets_dir = _resolve_dirs(args)
    raw = args.ticker.strip()
    _p, prof = _find_asset_file(assets_dir, raw.lower())
    ticker = (
        ((prof.get("spot") or {}).get("yahoo_symbol") or prof.get("symbol"))
        if prof
        else raw
    ).upper()

    errs: list[str] = []
    sec_data: dict[str, Any] | None = None
    if args.fcf is None or args.market_cap is None or args.net_debt is None:
        sec_data = fetch_sec_fundamentals(ticker, errors=errs)

    quote_data: dict[str, Any] | None = None
    if args.market_cap is None:
        _s, _c, quote_data = _fetch_any_quote(ticker, assets_dir=assets_dir)

    fcf_ttm = args.fcf if args.fcf is not None else (to_float((sec_data or {}).get("fcf")))
    net_debt = args.net_debt if args.net_debt is not None else (to_float((sec_data or {}).get("net_debt")) or 0.0)

    market_cap = args.market_cap
    if market_cap is None and quote_data and sec_data and sec_data.get("shares_outstanding"):
        px = to_float(quote_data.get("price_usd")) or to_float(quote_data.get("price"))
        if px:
            market_cap = px * float(sec_data["shares_outstanding"])

    if fcf_ttm is None or market_cap is None:
        raise ValueError(
            f"Unable to resolve both market_cap and FCF for {ticker} "
            f"(errors={errs or ['missing fields']}). Pass --market-cap and --fcf manually for non-US stocks."
        )

    res = compute_reverse_dcf(
        market_cap=float(market_cap),
        fcf_ttm=float(fcf_ttm),
        net_debt=float(net_debt),
        wacc=float(args.wacc),
        terminal_growth=float(args.terminal_growth),
        years=int(args.years),
    )
    payload = {"ticker": ticker, "sec": sec_data, "quote": quote_data, "reverse_dcf": res, "warnings": errs}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f"Reverse DCF: {ticker} ({(sec_data or {}).get('company_name') or ticker})")
    print("-" * 74)
    if sec_data:
        print(
            f"  SEC Basis ({sec_data.get('period_basis') or '-'}, end={sec_data.get('fiscal_end') or '-'}): "
            f"Rev {_fmt_usd_compact(to_float(sec_data.get('revenue')))} | "
            f"OpM {sec_data.get('op_margin_pct') or '-'}% | "
            f"FCF {_fmt_usd_compact(to_float(sec_data.get('fcf')))} | "
            f"NetDebt {_fmt_usd_compact(to_float(sec_data.get('net_debt')))}"
        )
    print(f"  Market Cap: {_fmt_usd_compact(res.get('market_cap'))} | EV: {_fmt_usd_compact(res.get('ev'))} | Base FCF: {_fmt_usd_compact(res.get('fcf_ttm'))}")
    if res["status"] != "ok":
        print(f"  Status    : NOT APPLICABLE ({res.get('reason')})")
        return 0
    print(
        f"  Implied {args.years}Y FCF CAGR (WACC={args.wacc*100:.1f}%, g_inf={args.terminal_growth*100:.1f}%): "
        f"{res['implied_cagr_pct']:+.2f}%  | EV/FCF: {res['ev_to_fcf']}x | TV Share: {res['terminal_value_share_pct']}%"
    )
    print("  WACC Sensitivity:")
    for row in res.get("sensitivity") or []:
        if row.get("status") == "ok":
            print(f"    - WACC {row['wacc']*100:>4.1f}% -> Implied CAGR {row['implied_cagr_pct']:>+6.2f}% (TV {row['terminal_value_share_pct']}%)")
    return 0


def _cmd_calc_daay(args: argparse.Namespace) -> int:
    _cfg_path, _cfg, assets_dir = _resolve_dirs(args)
    _p, prof = _find_asset_file(assets_dir, args.id.lower())
    tok = (prof or {}).get("tokenomics") or {}
    fdv = args.fdv
    if fdv is None:
        fdv = to_float(tok.get("fdv_usd"))
    if fdv is None:
        raise ValueError("Pass --fdv (USD) or set tokenomics.fdv_usd on the asset profile")
    take_rate = args.take_rate if args.take_rate is not None else float(tok.get("buyback_take_rate_pct", 100.0)) / 100.0
    annual_unlocks = args.annual_unlocks if args.annual_unlocks is not None else 0.0
    res = compute_daay(
        fdv_usd=float(fdv),
        annual_fees_usd=float(args.annual_fees),
        take_rate=float(take_rate),
        annual_emissions_usd=float(args.annual_emissions),
        annual_unlocks_usd=float(annual_unlocks),
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    print(f"Dilution-Adjusted Accrual Yield (DAAY): {args.id.upper()}")
    print(f"  FDV: {_fmt_usd_compact(res['fdv_usd'])} | Take Rate: {res['take_rate']*100:.1f}%")
    print(f"  Gross Accrual Yield : {res['gross_yield_pct']:+.2f}% ({_fmt_usd_compact(res['gross_accrual_usd'])}/yr)")
    print(f"  Dilution + Unlocks  : -{res['dilution_rate_pct']:.2f}% ({_fmt_usd_compact(res['total_dilution_usd'])}/yr)")
    print(f"  Net DAAY            : {res['net_daay_pct']:+.2f}%  =>  {res['verdict']}")
    return 0


def _cmd_calc_buyback(args: argparse.Namespace) -> int:
    _cfg_path, _cfg, assets_dir = _resolve_dirs(args)
    _p, prof = _find_asset_file(assets_dir, args.id.lower())
    tok = (prof or {}).get("tokenomics") or {}
    take_rate = args.take_rate if args.take_rate is not None else float(tok.get("buyback_take_rate_pct", 50.0)) / 100.0
    daily_em = args.daily_emissions
    if daily_em is None:
        raise ValueError("Pass --daily-emissions (USD per day)")
    scenarios = [float(x.strip()) for x in args.daily_fees.split(",") if x.strip()]
    res = compute_buyback_sensitivity(
        daily_fee_scenarios=scenarios,
        take_rate=float(take_rate),
        daily_emissions_usd=float(daily_em),
        circ_mcap_usd=args.circ_mcap,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    print(
        f"Buyback Coverage Matrix: {args.id.upper()} "
        f"(take_rate={res['take_rate']*100:.1f}%, daily_emissions={_fmt_usd_compact(res['daily_emissions_usd'])}, "
        f"breakeven_fee={_fmt_usd_compact(res['breakeven_daily_fee_usd'])}/day)"
    )
    print(f"{'DAILY FEES':>12} | {'DAILY BUYBACK':>14} | {'COVERAGE':>9} | {'NET FLOW/DAY':>13} | {'ANN YIELD'}")
    print("-" * 70)
    for row in res["scenarios"]:
        cov = f"{row['coverage_pct']:.1f}%" if row["coverage_pct"] is not None else "-"
        ay = f"{row['annualized_net_yield_pct']:+.2f}%" if row["annualized_net_yield_pct"] is not None else "-"
        print(
            f"{_fmt_usd_compact(row['daily_fee_usd']):>12} | {_fmt_usd_compact(row['daily_buyback_usd']):>14} | "
            f"{cov:>9} | {_fmt_usd_compact(row['net_daily_usd']):>13} | {ay}"
        )
    return 0


def _cmd_calc_kelly(args: argparse.Namespace) -> int:
    _cfg_path, cfg, assets_dir = _resolve_dirs(args)
    db_url = _resolve_db_url_from_cfg(cfg)
    book_id = _resolve_book(args, cfg)
    aid = sanitize_asset_id(args.id)
    _p, prof = _find_asset_file(assets_dir, aid)
    asset_class = args.asset_class or (prof.get("asset_class") if prof else None) or ("equity" if _is_likely_equity_symbol(args.id) else "crypto")

    regime = args.regime
    if not regime:
        try:
            latest_macro = get_latest_macro(db_url=db_url)
            regime = (latest_macro or {}).get("regime")
        except Exception as exc:
            raise RuntimeError(
                f"Kelly sizing requires --regime or a readable macro snapshot ({exc}); "
                "run `keel macro --live --save` or pass `--regime Neutral`."
            ) from exc
        if not regime:
            raise RuntimeError(
                "Kelly sizing requires --regime or a stored macro snapshot; "
                "refusing to assume Neutral (run `keel macro --live --save` or pass `--regime`)."
            )

    cur_w = args.current_weight
    if cur_w is None:
        cur_w = 0.0
        base_ccy = _resolve_base_currency(args, cfg)
        try:
            positions = list_positions(include_zero=False, book_id=book_id, db_url=db_url)
            if positions:
                spot, profiles = _collect_live_spots_for_positions(positions, assets_dir)
                fx_rates: dict[str, dict[str, Any]] = {}
                try:
                    fx_rates = get_latest_fx_rates(base_currency=base_ccy, db_url=db_url) or {}
                except Exception as exc:
                    print(f"WARNING: FX cache read failed: {exc}", file=sys.stderr)
                    fx_rates = {}
                val = compute_portfolio_valuation(
                    positions,
                    spot_prices=spot,
                    asset_profiles=profiles,
                    risk_cfg=cfg.get("risk"),
                    base_currency=base_ccy,
                    fx_rates=fx_rates or None,
                )
                if not val.get("fx_complete", True):
                    missing = ", ".join(val.get("missing_fx_currencies") or []) or "unknown"
                    raise RuntimeError(
                        f"Kelly sizing FX rates missing for {missing} vs {base_ccy}; "
                        f"run `keel fx sync --base {base_ccy}` or pass `--current-weight`."
                    )
                match = next((p for p in val["positions"] if p["asset_id"] == aid), None)
                if match and match.get("weight_pct") is not None:
                    cur_w = float(match["weight_pct"])
        except RuntimeError as exc:
            if "FX rates missing" in str(exc):
                raise
            raise RuntimeError(
                f"Kelly sizing could not read book weights for {book_id}: {exc}. "
                "Pass `--current-weight 0` to size without book positions."
            ) from exc
        except Exception as exc:
            raise RuntimeError(
                f"Kelly sizing could not read book weights for {book_id}: {exc}. "
                "Pass `--current-weight 0` to size without book positions."
            ) from exc

    res = compute_kelly_sizing(
        win_prob=float(args.win_prob),
        upside_multiple=float(args.upside),
        downside_loss_frac=float(args.downside),
        asset_class=asset_class,
        asset_id=aid,
        macro_regime=regime,
        current_weight_pct=float(cur_w),
        risk_cfg=cfg.get("risk"),
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    print(f"Fractional Kelly Sizing: {aid.upper()} ({res['asset_class']})")
    print(f"  Inputs             : p={res['win_prob']:.2f}, upside={res['upside_multiple']:.2f}x, downside={res['downside_loss_frac']*100:.1f}%")
    print(f"  Full Kelly         : {res['full_kelly_pct']:.2f}%")
    print(f"  1/4 Kelly          : {res['quarter_kelly_pct']:.2f}%")
    print(f"  Macro Regime ({res['regime']} {res['regime_multiplier']}x): {res['regime_adjusted_pct']:.2f}%")
    print(f"  Hard Guardrail Cap : {res['cap_pct']:.2f}%  ({'CAPPED' if res['capped_by_guardrail'] else 'OK'})")
    print(f"  Recommended Weight : {res['recommended_weight_pct']:.2f}%  (current={res['current_weight_pct']:.2f}%, delta={res['delta_weight_pct']:+.2f}%)")
    for n in res.get("notes") or []:
        print(f"  Note: {n}")
    return 0


def _cmd_ratio(args: argparse.Namespace) -> int:
    _cfg_path, _cfg, assets_dir = _resolve_dirs(args)
    if "/" not in args.pair:
        raise ValueError("Pair must use slash format, e.g. eth/btc, strk/eth, nvda/spy")
    raw_base, raw_quote = [x.strip() for x in args.pair.split("/", 1)]
    b_sym, _bc, b_q = _fetch_any_quote(raw_base, assets_dir=assets_dir)
    q_sym, _qc, q_q = _fetch_any_quote(raw_quote, assets_dir=assets_dir)
    b_px = to_float((b_q or {}).get("price_usd")) or to_float((b_q or {}).get("price"))
    q_px = to_float((q_q or {}).get("price_usd")) or to_float((q_q or {}).get("price"))
    if b_px is None or q_px is None:
        raise ValueError(f"Could not resolve live quotes for both legs ({raw_base}={b_px}, {raw_quote}={q_px})")
    res = compute_asset_ratio(b_sym, b_px, q_sym, q_px, threshold_low=args.low, threshold_high=args.high)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    print(f"Cross-Asset Ratio {res['pair']}: {res['ratio']:.6g}  [{res['status']}]")
    print(f"  {b_sym}={b_px:,.6g}  |  {q_sym}={q_px:,.6g}")
    if res["distance_to_low_pct"] is not None:
        print(f"  vs Low ({res['threshold_low']}): {res['distance_to_low_pct']:+.2f}%")
    if res["distance_to_high_pct"] is not None:
        print(f"  vs High ({res['threshold_high']}): {res['distance_to_high_pct']:+.2f}%")
    return 0


def _assemble_vault(
    cfg_path: pathlib.Path,
    cfg: dict[str, Any],
    assets_dir: pathlib.Path,
    raw_id: str,
    book_id: str = "default",
) -> dict[str, Any]:
    aid = sanitize_asset_id(raw_id)
    db_url = _resolve_db_url_from_cfg(cfg)
    _p, prof = _find_asset_file(assets_dir, aid)

    live_asset: dict[str, Any] | None = None
    if prof:
        default_prev = cfg_path.resolve().parent / "snapshots" / "latest.json"
        res = fetch.run_fetch(
            cfg_path,
            assets_dir_override=str(assets_dir),
            prev_path=str(default_prev) if default_prev.is_file() else None,
            asset_filter={aid},
            include_disabled=True,
        )
        live_asset = (res.get("assets") or {}).get(aid)
        asset_cfg = prof
    else:
        sym, aclass, sp = _fetch_any_quote(raw_id, assets_dir=assets_dir)
        asset_cfg = {
            "id": aid,
            "symbol": sym,
            "name": sym,
            "asset_class": "equity" if aclass == "equity" else "crypto",
        }
        live_asset = {"id": aid, "symbol": sym, "asset_class": asset_cfg["asset_class"], "spot": sp or {}}

    thesis_payload: dict[str, Any] | None = None
    try:
        tn = get_thesis_and_notes(asset_id=aid, limit_notes=10, book_id=book_id, db_url=db_url)
        th = tn.get("active_thesis") or {}
        thesis_payload = {
            "status": th.get("status"),
            "summary": th.get("summary"),
            "invalidation": th.get("invalidation"),
            "notes": tn.get("notes") or [],
        }
    except Exception as exc:
        print(f"WARNING: thesis read failed for {aid} [{book_id}]: {exc}", file=sys.stderr)
        thesis_payload = {
            "status": "unavailable",
            "summary": None,
            "invalidation": None,
            "notes": [],
            "error": str(exc),
        }

    macro_data: dict[str, Any] | None = None
    try:
        macro_data = get_latest_macro(db_url=db_url)
    except Exception as exc:
        print(f"WARNING: macro snapshot read failed: {exc}", file=sys.stderr)
        macro_data = None
    if not macro_data:
        snap = _load_optional_snapshot(cfg_path)
        if snap and isinstance(snap.get("macro"), dict):
            macro_data = {
                "us2y_pct": snap["macro"].get("us2y_yield_pct"),
                "snapshot_date": snap.get("snapshot_date"),
            }

    sec_data: dict[str, Any] | None = None
    if str(asset_cfg.get("asset_class") or "").lower() == "equity":
        sym = str((asset_cfg.get("spot") or {}).get("yahoo_symbol") or asset_cfg.get("symbol") or raw_id).upper()
        if not any(x in sym for x in (".", "^", "=")):
            sec_data = fetch_sec_fundamentals(sym, errors=[])

    return build_context_vault(
        asset_cfg,
        live_data=live_asset,
        thesis_data=thesis_payload,
        macro_data=macro_data,
        sec_data=sec_data,
    )


def _cmd_brief(args: argparse.Namespace) -> int:
    cfg_path, cfg, assets_dir = _resolve_dirs(args)
    vault = _assemble_vault(cfg_path, cfg, assets_dir, args.id, book_id=_resolve_book(args, cfg))
    if args.json:
        print(json.dumps(vault, ensure_ascii=False, indent=2))
        return 0
    print(format_brief_markdown(vault).rstrip())
    return 0


def _cmd_debate(args: argparse.Namespace) -> int:
    cfg_path, cfg, assets_dir = _resolve_dirs(args)
    db_url = _resolve_db_url_from_cfg(cfg)
    book_id = _resolve_book(args, cfg)
    compliance_cfg = cfg.get("compliance") or {}
    verb_or_id = args.action_or_id.strip()

    if verb_or_id == "list":
        rows = list_debates(asset_id=args.target, limit=args.limit, book_id=book_id, db_url=db_url)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        if not rows:
            print("No saved debates yet.")
            return 0
        print(f"{'ID':<4} | {'CREATED':<19} | {'ASSET':<8} | {'MODE':<7} | {'VERDICT':<22} | {'CONF'} | {'HASH'}")
        print("-" * 88)
        for r in rows:
            ts = str(r.get("created_at") or "")[:19].replace("T", " ")
            conf = f"{float(r['confidence_pct']):.0f}%" if r.get("confidence_pct") is not None else "-"
            print(
                f"{r['id']:<4} | {ts:<19} | {str(r['asset_id']).upper():<8} | "
                f"{str(r.get('mode') or '-'):<7} | {str(r.get('verdict') or '-')[:22]:<22} | {conf:<4} | {r.get('context_hash') or '-'}"
            )
        return 0

    if verb_or_id == "show":
        if not args.target:
            raise ValueError("Usage: keel debate show <debate_id>")
        row = get_debate(int(args.target), book_id=book_id, db_url=db_url)
        if not row:
            raise ValueError(f"Debate #{args.target} not found in book {book_id}")
        if args.json:
            print(json.dumps(row, ensure_ascii=False, indent=2))
            return 0
        print(f"Debate #{row['id']} [{str(row['asset_id']).upper()}] ({row.get('mode')}) @ {row.get('created_at')}")
        print(f"Verdict: {row.get('verdict')} | Confidence: {row.get('confidence_pct')}% | Hash: {row.get('context_hash')}")
        if row.get("focus"):
            print(f"Focus: {row['focus']}")
        print(f"\n--- Bull Case ---\n{row.get('bull_case') or '-'}")
        print(f"\n--- Bear Case ---\n{row.get('bear_case') or '-'}")
        return 0

    if verb_or_id == "save":
        if not args.target or not args.verdict:
            raise ValueError("Usage: keel debate save <asset_id> --verdict '...' [--bull '...'] [--bear '...']")
        saved = save_debate(
            asset_id=sanitize_asset_id(args.target),
            mode="manual",
            focus=args.focus,
            bull_case=args.bull or "",
            bear_case=args.bear or "",
            verdict=args.verdict,
            confidence_pct=args.confidence,
            context_hash=args.context_hash,
            book_id=book_id,
            db_url=db_url,
        )
        if args.json:
            print(json.dumps(saved, ensure_ascii=False, indent=2))
            return 0
        print(f"Saved debate #{saved['id']} for {saved['asset_id'].upper()} (verdict={saved['verdict']})")
        return 0

    aid = sanitize_asset_id(verb_or_id)
    vault = _assemble_vault(cfg_path, cfg, assets_dir, aid, book_id=book_id)
    res = run_adversarial_debate(
        vault,
        focus=args.focus,
        force_manual=args.manual,
        restricted_list=list(compliance_cfg.get("restricted_tickers") or []),
        dlp_enabled=bool(compliance_cfg.get("dlp_enabled", True)),
        ack_dlp=bool(getattr(args, "ack_dlp", False)),
        block_patterns=list(compliance_cfg.get("block_patterns") or []),
    )

    llm_audit = res.get("llm_audit")
    if isinstance(llm_audit, dict) and (
        res.get("mode") == "llm" or res.get("status") == "dlp_blocked" or res.get("fallback_from")
    ):
        try:
            audit_id = save_llm_audit_log(
                dlp_status=str(llm_audit.get("dlp_status") or res.get("dlp_status") or "clear"),
                status=str(llm_audit.get("status") or res.get("status") or "ok"),
                book_id=book_id,
                actor_id=llm_audit.get("actor_id"),
                asset_id=aid,
                provider=llm_audit.get("provider"),
                model=llm_audit.get("model"),
                endpoint=llm_audit.get("endpoint"),
                prompt_sha256=llm_audit.get("prompt_sha256"),
                response_sha256=llm_audit.get("response_sha256"),
                dlp_findings=llm_audit.get("dlp_findings") or [],
                meta={"context_hash": res.get("context_hash"), "focus": args.focus},
                db_url=db_url,
            )
            res["llm_audit_id"] = audit_id
        except Exception as exc:
            print(f"WARNING: LLM audit log write failed: {exc}", file=sys.stderr)

    if res.get("status") == "dlp_blocked":
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 3
        findings = res.get("dlp_findings") or []
        summary = ", ".join(str(f.get("type") or "policy") for f in findings) or "compliance policy"
        print(
            f"Blocked LLM egress for [{aid.upper()}] due to DLP/compliance policy ({summary}). "
            "Use `--manual` or a local LLM gateway, or pass `--ack-dlp` to override intentionally.",
            file=sys.stderr,
        )
        return 3

    parse_failed = res.get("status") == "parse_error" or (
        res.get("mode") == "llm" and not res.get("verdict")
    )
    llm_fallback = bool(res.get("fallback_from")) or (
        bool(getattr(args, "save", False)) and res.get("mode") != "llm"
    )

    if args.save and res.get("mode") == "llm" and not parse_failed:
        saved = save_debate(
            asset_id=aid,
            mode=f"llm:{res.get('provider')}",
            focus=args.focus,
            bull_case=res.get("bull_case") or "",
            bear_case=res.get("bear_case") or "",
            verdict=res.get("verdict") or "",
            confidence_pct=res.get("confidence_pct"),
            context_hash=res.get("context_hash"),
            raw_json=res,
            book_id=book_id,
            compliance_status=res.get("dlp_status"),
            db_url=db_url,
        )
        res["saved_id"] = saved.get("id")
    elif args.save:
        print(
            "ERROR: --save requires a successfully parsed LLM verdict; debate was not written.",
            file=sys.stderr,
        )

    exit_code = 1 if parse_failed or (args.save and (parse_failed or llm_fallback or res.get("mode") != "llm")) else 0

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return exit_code

    if res["mode"] == "manual":
        if res.get("error"):
            print(f"[Fallback from {res.get('fallback_from')}: {res['error']}]\n", file=sys.stderr)
        print(res["prompt"])
        print(f"\nSave result later with:\n  {res['save_hint']}")
        return exit_code

    print(f"Adversarial Debate [{aid.upper()}] via {res.get('provider')} ({res.get('model')}) | Hash: {res.get('context_hash')}")
    print(f"\n### Bull Case\n{res.get('bull_case')}")
    print(f"\n### Bear Case\n{res.get('bear_case')}")
    if parse_failed:
        print("\n### Risk Judge Verdict: PARSE_ERROR (no usable verdict)", file=sys.stderr)
        return 1
    print(f"\n### Risk Judge Verdict: {res.get('verdict')} (Confidence: {res.get('confidence_pct')}%)")
    if res.get("saved_id"):
        print(f"\nSaved to PostgreSQL debates id={res['saved_id']}")
    return exit_code


def _cmd_dash(args: argparse.Namespace) -> int:
    cfg_path, cfg, assets_dir = _resolve_dirs(args)
    db_url = _resolve_db_url_from_cfg(cfg)
    book_id = _resolve_book(args, cfg)
    base_ccy = _resolve_base_currency(args, cfg)

    fx_incomplete = False

    def _render_once() -> str:
        nonlocal fx_incomplete
        fx_incomplete = False
        default_prev = cfg_path.resolve().parent / "snapshots" / "latest.json"
        res = fetch.run_fetch(
            cfg_path,
            assets_dir_override=str(assets_dir),
            prev_path=str(default_prev) if default_prev.is_file() else None,
        )
        macro_data: dict[str, Any] | None = None
        portfolio_summary: dict[str, Any] | None = None
        try:
            macro_data = get_latest_macro(db_url=db_url)
        except Exception as exc:
            print(f"WARNING: macro snapshot read failed: {exc}", file=sys.stderr)
            macro_data = None
        if not macro_data and default_prev.is_file():
            snap = _load_optional_snapshot(cfg_path)
            if snap and isinstance(snap.get("macro"), dict):
                macro_data = {
                    "us2y_pct": snap["macro"].get("us2y_yield_pct"),
                    "snapshot_date": snap.get("snapshot_date"),
                }

        try:
            positions = list_positions(include_zero=False, book_id=book_id, db_url=db_url)
            if positions:
                profiles = discover_assets(assets_dir)
                spot = dict(res.get("spot") or {})
                for p in positions:
                    paid = str(p["asset_id"]).lower()
                    if not (paid == "cash" or paid.startswith("cash:")) and paid not in spot:
                        _, _, q = _fetch_any_quote(paid, assets_dir=assets_dir)
                        if q:
                            spot[paid] = q
                fx_rates: dict[str, dict[str, Any]] = {}
                try:
                    fx_rates = get_latest_fx_rates(base_currency=base_ccy, db_url=db_url) or {}
                except Exception as exc:
                    print(f"WARNING: FX cache read failed: {exc}", file=sys.stderr)
                    fx_rates = {}
                val = compute_portfolio_valuation(
                    positions,
                    spot_prices=spot,
                    asset_profiles=profiles,
                    macro_regime=macro_data,
                    risk_cfg=cfg.get("risk"),
                    base_currency=base_ccy,
                    fx_rates=fx_rates or None,
                )
                fx_incomplete = not bool(val.get("fx_complete", True))
                portfolio_summary = {
                    "weights_only": val["weights_only"],
                    "guardrail_warnings": val["guardrail_breaches"],
                    "fx_complete": val.get("fx_complete", True),
                    "missing_fx_currencies": val.get("missing_fx_currencies") or [],
                }
        except PermissionError:
            raise
        except Exception as exc:
            print(f"WARNING: dashboard portfolio read failed: {exc}", file=sys.stderr)
            portfolio_summary = None

        cfg_by_id = {str(p["id"]).lower(): p for p in discover_assets(assets_dir)}
        assets_map = dict(res.get("assets") or {})
        for aid, info in assets_map.items():
            if isinstance(info, dict) and aid in cfg_by_id:
                info["asset_cfg"] = cfg_by_id[aid]

        events = (cfg.get("macro") or {}).get("upcoming_events") or []
        return render_dashboard(
            assets_map,
            macro_data=macro_data,
            portfolio_summary=portfolio_summary,
            upcoming_events=events,
            no_color=bool(args.no_color),
            generated_at=res.get("fetched_at_utc"),
        )

    if args.watch is not None and int(args.watch) > 0:
        return run_dashboard_watch(_render_once, interval_sec=int(args.watch))
    print(_render_once(), end="")
    if fx_incomplete:
        missing_note = "ERROR: Portfolio FX is incomplete. Run `keel fx sync` and retry."
        print(missing_note, file=sys.stderr)
        return 1
    return 0


def _eval_llm_candidate(case: dict[str, Any]) -> dict[str, Any]:
    vault = case.get("context_vault") or {}
    res = run_adversarial_debate(vault, focus=case.get("focus"), force_manual=False)
    if res.get("status") == "dlp_blocked":
        return dict(res)
    if res.get("mode") != "llm" or res.get("status") == "parse_error" or not res.get("verdict"):
        raise ValueError(
            res.get("error")
            or "eval llm/ab candidate requires a configured LLM provider and a parsed verdict"
        )
    return dict(res)


def _cmd_eval(args: argparse.Namespace) -> int:
    _cfg_path, cfg, _assets_dir = _resolve_dirs(args)
    db_url = _resolve_db_url_from_cfg(cfg)
    book_id = _resolve_book(args, cfg)
    action = args.eval_action

    if action == "run":
        mode = str(getattr(args, "mode", "deterministic"))
        candidate_fn = None
        candidate_source = "reference_output"
        if mode in ("llm", "ab"):
            if detect_llm_provider_info() is None:
                raise ValueError(
                    "eval --mode llm|ab requires a configured LLM provider; "
                    "deterministic mode only self-checks golden reference_output"
                )
            candidate_fn = _eval_llm_candidate
            candidate_source = "llm"
        res = run_eval_suite(
            dataset_path=getattr(args, "dataset", None),
            mode=mode,
            save=bool(getattr(args, "save", False)),
            db_url=db_url,
            candidate_fn=candidate_fn,
            candidate_source=candidate_source,
        )
        if getattr(args, "json", False):
            print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
            return 0 if res.get("cases_passed") == res.get("cases_total") else 1
        faith = res.get("faithfulness_pct")
        faith_str = "n/a" if faith is None else f"{faith}%"
        print(
            f"Keel Eval [{res.get('suite')}, mode={res.get('mode')}, candidate={res.get('candidate_source')}]: "
            f"{res.get('cases_passed')}/{res.get('cases_total')} passed | "
            f"Faithfulness={faith_str} | "
            f"Adherence={res.get('adherence_pct')}% | "
            f"Privacy={res.get('privacy_pass_pct')}%"
        )
        if res.get("ic_rubric_avg") is not None or res.get("ab_win_rate_pct") is not None:
            print(f"  IC Rubric Avg: {res.get('ic_rubric_avg')} | A/B Win Rate: {res.get('ab_win_rate_pct')}%")
        saved_run = res.get("saved_run") if isinstance(res.get("saved_run"), dict) else {}
        saved_id = saved_run.get("id") or res.get("saved_id")
        if saved_id is not None:
            print(f"  Saved eval_runs id={saved_id}")
        return 0 if res.get("cases_passed") == res.get("cases_total") else 1

    if action == "backfill":
        res = backfill_debate_outcomes(db_url=db_url)
        if getattr(args, "json", False):
            print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
            return 0
        print(
            f"Backfill Complete: synced={res.get('synced', 0)} | "
            f"tracked={res.get('total_tracked', 0)} | updated_horizons={res.get('updated_horizons', 0)}"
        )
        return 0

    if action == "annotate":
        debate_row = get_debate(int(args.debate_id), book_id=book_id, db_url=db_url)
        if not debate_row:
            raise ValueError(f"Debate #{args.debate_id} not found in book {book_id}")
        row = annotate_debate_outcome(
            int(args.debate_id),
            int(args.score),
            human_note=str(getattr(args, "note", "") or ""),
            db_url=db_url,
        )
        if getattr(args, "json", False):
            print(json.dumps(row, ensure_ascii=False, indent=2, default=str))
            return 0
        print(f"Annotated debate #{row.get('debate_id')} [{book_id}]: human_score={row.get('human_score')}/5")
        return 0

    has_book_filter = bool(getattr(args, "book", None))
    outcomes = list_debate_outcomes(limit=1000 if has_book_filter else 200, db_url=db_url)
    if has_book_filter:
        book_ids = {int(r["id"]) for r in list_debates(limit=1000, book_id=book_id, db_url=db_url)}
        outcomes = [row for row in outcomes if int(row.get("debate_id") or 0) in book_ids]
    runs = list_eval_runs(limit=10, db_url=db_url)
    sc = compute_online_scorecard(outcomes, eval_runs=runs)
    if getattr(args, "json", False):
        print(json.dumps(sc, ensure_ascii=False, indent=2, default=str))
        return 0
    print(f"Keel Research Scorecard (Tracked Debates: {sc.get('total_tracked_debates', 0)})")
    print("-" * 72)
    h30 = ((sc.get("horizons") or {}).get("30d")) or {}
    cal = sc.get("calibration") or {}
    rp = sc.get("risk_protection") or {}
    off = sc.get("latest_offline_eval") or {}
    print(
        f"  30D Outcomes   : count={h30.get('count', 0)} | avg_ret={h30.get('avg_return_pct')}% | "
        f"avg_excess={h30.get('avg_excess_pct')}%"
    )
    print(f"  Calibration    : mean_brier_30d={cal.get('mean_brier_30d')} (n={cal.get('brier_sample_count', 0)})")
    print(
        f"  Risk Guard     : drawdown_avoided_30d={rp.get('drawdown_avoided_30d_rate_pct')}% "
        f"({rp.get('drawdown_avoided_count', 0)}/{rp.get('defensive_signals_evaluated', 0)})"
    )
    if off:
        print(
            f"  Offline Eval   : suite={off.get('suite')} ({off.get('cases_passed')}/{off.get('cases_total')}) | "
            f"faithfulness={off.get('faithfulness_pct')}% | adherence={off.get('adherence_pct')}%"
        )
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    cfg_path, _cfg, _assets_dir = _resolve_dirs(args)
    try:
        from server import run_server  # noqa: PLC0415 - lazy optional [server] dependency

        run_server(
            host=str(args.host),
            port=int(args.port),
            config_path=str(cfg_path),
            enable_private_api=bool(getattr(args, "enable_private_api", False)),
            reload=bool(getattr(args, "reload", False)),
        )
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0


_SKILL_TARGET_DIRS: dict[str, pathlib.Path] = {
    "agents": pathlib.Path.home() / ".agents" / "skills",
    "claude": pathlib.Path.home() / ".claude" / "skills",
    "codex": pathlib.Path.home() / ".codex" / "skills",
    "antigravity": pathlib.Path.home() / ".gemini" / "antigravity" / "skills",
}


def resolve_skills_dir() -> pathlib.Path:
    """Resolve bundled Keel Agent Skills directory from env overrides, share dir, or repo checkout."""
    candidates: list[pathlib.Path] = []
    explicit = (os.environ.get("KEEL_SKILLS_DIR") or "").strip()
    if explicit:
        candidates.append(pathlib.Path(explicit).expanduser())
    share = (os.environ.get("KEEL_SHARE_DIR") or os.environ.get("PMON_SHARE_DIR") or "").strip()
    if share:
        candidates.append(pathlib.Path(share).expanduser() / "skills")
    candidates.append(_MONITOR_DIR.parent / "skills")
    candidates.append(_MONITOR_DIR / "skills")
    for cand in candidates:
        if cand.is_dir():
            return cand.resolve()
    raise RuntimeError(
        "Bundled Keel skills directory not found. Set KEEL_SKILLS_DIR or install from the Keel repository/Homebrew package."
    )


def _parse_skill_frontmatter(skill_md: pathlib.Path) -> dict[str, str]:
    text = skill_md.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}

    meta: dict[str, str] = {}
    cur_key: str | None = None
    cur_parts: list[str] = []
    for raw in lines[1:end_idx]:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not raw.startswith((" ", "\t")) and ":" in raw:
            if cur_key is not None:
                meta[cur_key] = " ".join(cur_parts).strip()
            key, val = raw.split(":", 1)
            cur_key = key.strip()
            val_s = val.strip()
            if val_s in (">", "|", ">-", "|-"):
                cur_parts = []
            else:
                if len(val_s) >= 2 and val_s[0] == val_s[-1] and val_s[0] in ('"', "'"):
                    val_s = val_s[1:-1]
                cur_parts = [val_s] if val_s else []
        elif cur_key is not None:
            cur_parts.append(stripped)
    if cur_key is not None:
        meta[cur_key] = " ".join(cur_parts).strip()
    return meta


def _discover_bundled_skills(skills_dir: pathlib.Path) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name):
        skill_md = entry / "SKILL.md"
        if entry.is_dir() and skill_md.is_file():
            meta = _parse_skill_frontmatter(skill_md)
            items.append(
                {
                    "name": meta.get("name") or entry.name,
                    "description": meta.get("description") or "",
                    "path": str(skill_md),
                    "dir": str(entry),
                }
            )
    return items


def _cmd_skills(args: argparse.Namespace) -> int:
    action = args.skills_action
    skills_dir = resolve_skills_dir()
    if action == "path":
        if getattr(args, "json", False):
            print(json.dumps({"skills_dir": str(skills_dir)}, ensure_ascii=False, indent=2))
        else:
            print(str(skills_dir))
        return 0

    skills = _discover_bundled_skills(skills_dir)
    if action == "list":
        if getattr(args, "json", False):
            print(json.dumps(skills, ensure_ascii=False, indent=2))
            return 0
        if not skills:
            print(f"No bundled skills found in {skills_dir}")
            return 0
        print(f"Bundled Keel Skills ({skills_dir}):")
        print(f"{'SKILL':<20} | {'DESCRIPTION'}")
        print("-" * 80)
        for item in skills:
            desc = item["description"]
            short_desc = desc if len(desc) <= 96 else (desc[:93] + "...")
            print(f"{item['name']:<20} | {short_desc}")
        return 0

    raw_dir = getattr(args, "dir", None)
    if raw_dir:
        dest_root = pathlib.Path(raw_dir).expanduser().resolve()
    else:
        target = str(getattr(args, "target", "agents") or "agents").lower()
        dest_root = _SKILL_TARGET_DIRS[target]

    selected_names = [str(s).strip() for s in (getattr(args, "skill", None) or []) if str(s).strip()]
    by_name = {item["name"]: item for item in skills}
    if selected_names:
        unknown = [s for s in selected_names if s not in by_name]
        if unknown:
            raise ValueError(
                f"Unknown skill(s): {', '.join(unknown)}. Available: {', '.join(sorted(by_name))}"
            )
        targets = [by_name[s] for s in selected_names]
    else:
        targets = skills

    dest_root.mkdir(parents=True, exist_ok=True)
    use_copy = bool(getattr(args, "copy", False))
    force = bool(getattr(args, "force", False))
    installed: list[dict[str, str]] = []

    for item in targets:
        name = item["name"]
        src = pathlib.Path(item["dir"]).resolve()
        dest = dest_root / name
        exists = dest.exists() or dest.is_symlink()

        if not use_copy and dest.is_symlink():
            try:
                if dest.resolve() == src:
                    installed.append({"name": name, "status": "unchanged", "dest": str(dest), "source": str(src)})
                    continue
            except OSError:
                pass

        if exists:
            if not force:
                raise ValueError(f"Destination already exists: {dest}. Pass --force to overwrite.")
            if dest.is_symlink() or dest.is_file():
                dest.unlink()
            else:
                shutil.rmtree(dest)

        if use_copy:
            shutil.copytree(src, dest)
            status = "copied"
        else:
            dest.symlink_to(src, target_is_directory=True)
            status = "linked"
        installed.append({"name": name, "status": status, "dest": str(dest), "source": str(src)})

    payload = {
        "dest_root": str(dest_root),
        "mode": "copy" if use_copy else "symlink",
        "skills": installed,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(f"Installed {len(installed)} skill(s) into {dest_root} ({payload['mode']}):")
    for row in installed:
        print(f"  - {row['name']}: {row['status']} -> {row['dest']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS, help="Path to config.yaml")
    common.add_argument("--assets-dir", default=argparse.SUPPRESS, help="Override assets directory")

    parser = argparse.ArgumentParser(
        prog="keel",
        description="Keel — Investment Research Terminal for Crypto, Equities/ETFs & Macro.",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {KEEL_VERSION}",
    )
    parser.add_argument(
        "--config",
        default=str(resolve_default_config_path(_MONITOR_DIR)),
        help="Path to config.yaml",
    )
    parser.add_argument("--assets-dir", default=None, help="Override path to assets directory")

    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", parents=[common], help="List all asset profiles")
    p_list.add_argument("--enabled-only", action="store_true")
    p_list.add_argument("--class", dest="asset_class", choices=["crypto", "equity"], default=None)
    p_list.add_argument("--archetype", choices=list(ALL_ARCHETYPES), default=None)
    p_list.set_defaults(func=_cmd_list)

    p_add = sub.add_parser("add", parents=[common], help="Add a crypto or equity/ETF asset")
    p_add.add_argument("asset_class", nargs="?", choices=["crypto", "equity"], help="crypto or equity")
    p_add.add_argument("symbol", nargs="?", help="Ticker e.g. SOL, ZEC, NVDA, 0700.HK, SPY")
    p_add.add_argument("-i", "--interactive", action="store_true", help="Launch interactive wizard")
    p_add.add_argument("--id", default=None, help="Custom asset id")
    p_add.add_argument("--name", default=None, help="Display name")
    p_add.add_argument("--archetype", default=None, choices=list(ALL_ARCHETYPES))
    p_add.add_argument("--disabled", action="store_true", help="Create disabled initially")
    p_add.add_argument("--no-verify", action="store_true", help="Skip live Binance/Yahoo lookup")
    p_add.add_argument("--force", action="store_true", help="Overwrite existing profile")

    g_crypto = p_add.add_argument_group("Crypto Source & On-chain")
    g_crypto.add_argument("--binance-symbol", default=None, help="Binance pair (default SYMBOLUSDT)")
    g_crypto.add_argument("--defillama-id", default=None, help="Fallback DeFiLlama key e.g. coingecko:solana")
    g_crypto.add_argument("--erc20", default=None, help="L1 ERC-20 contract address")
    g_crypto.add_argument("--chain", default="ethereum", help="On-chain network (default ethereum)")
    g_crypto.add_argument("--decimals", type=int, default=18)
    g_crypto.add_argument("--unlock-dates", default=None, help="Comma-separated YYYY-MM-DD")
    g_crypto.add_argument("--unlock-amount", type=float, default=None)
    g_crypto.add_argument("--inflation", type=float, default=None)
    g_crypto.add_argument("--take-rate", type=float, default=None)

    g_eq = p_add.add_argument_group("Equity Source & Catalysts")
    g_eq.add_argument("--yahoo-symbol", default=None, help="Yahoo Finance symbol")
    g_eq.add_argument("--earnings", default=None, help="Comma-separated earnings YYYY-MM-DD")

    g_lvl = p_add.add_argument_group("Price Levels & Research Feeds")
    g_lvl.add_argument("--support", type=float, default=None)
    g_lvl.add_argument("--support2", type=float, default=None)
    g_lvl.add_argument("--breakout", type=float, default=None)
    g_lvl.add_argument("--zone", default=None, help="lo,hi e.g. 1.5,1.8")
    g_lvl.add_argument("--github", action="append", default=[])
    g_lvl.add_argument("--forum", default=None)
    g_lvl.add_argument("--keywords", default=None)
    p_add.set_defaults(func=_cmd_add)

    p_set = sub.add_parser("set", parents=[common], help="Update or remove fields on an asset")
    p_set.add_argument("id")
    p_set.add_argument("--name", default=None)
    p_set.add_argument("--archetype", default=None, choices=list(ALL_ARCHETYPES))
    p_set.add_argument("--support", type=float, default=None)
    p_set.add_argument("--support2", type=float, default=None)
    p_set.add_argument("--breakout", type=float, default=None)
    p_set.add_argument("--zone", default=None)
    p_set.add_argument("--clear-levels", action="store_true")
    p_set.add_argument("--near-52w-low-pct", type=float, default=None)
    p_set.add_argument("--inflation", type=float, default=None)
    p_set.add_argument("--take-rate", type=float, default=None)
    p_set.add_argument("--etf", choices=["true", "false"], default=None)
    p_set.add_argument("--warn-days", type=int, default=None)
    p_set.add_argument("--earnings", default=None)
    p_set.add_argument("--rm-earnings", default=None)
    p_set.add_argument("--unlock-dates", default=None)
    p_set.add_argument("--rm-unlock-dates", default=None)
    p_set.add_argument("--unlock-amount", type=float, default=None)
    p_set.add_argument("--add-github", action="append", default=[])
    p_set.add_argument("--rm-github", action="append", default=[])
    p_set.add_argument("--add-forum", default=None)
    p_set.add_argument("--rm-forum", action="append", default=[])
    p_set.add_argument("--add-keywords", default=None)
    p_set.add_argument("--add-wallet", action="append", default=[], help="address:label[:role]")
    p_set.add_argument("--rm-wallet", action="append", default=[], help="Wallet address to remove")
    p_set.set_defaults(func=_cmd_set)

    p_en = sub.add_parser("enable", parents=[common], help="Enable an asset")
    p_en.add_argument("id")
    p_en.set_defaults(func=lambda a: _cmd_toggle(a, True))

    p_dis = sub.add_parser("disable", parents=[common], help="Disable an asset")
    p_dis.add_argument("id")
    p_dis.set_defaults(func=lambda a: _cmd_toggle(a, False))

    p_edit = sub.add_parser("edit", parents=[common], help="Open asset JSON in $EDITOR with validation")
    p_edit.add_argument("id")
    p_edit.set_defaults(func=_cmd_edit)

    p_show = sub.add_parser("show", parents=[common], help="Inspect an asset profile")
    p_show.add_argument("id")
    p_show.add_argument("--json", action="store_true")
    p_show.set_defaults(func=_cmd_show)

    p_rm = sub.add_parser("remove", parents=[common], help="Delete an asset profile")
    p_rm.add_argument("id")
    p_rm.add_argument("--force", action="store_true")
    p_rm.set_defaults(func=_cmd_remove)

    p_chk = sub.add_parser("check", parents=[common], help="Run live price/on-chain/alert check")
    p_chk.add_argument("ids", nargs="*", help="Asset ids (space or comma separated)")
    p_chk.add_argument("--prev", default=None, help="Previous snapshot JSON")
    p_chk.add_argument("--no-prev", action="store_true", help="Do not compare against latest.json")
    p_chk.add_argument("--json", action="store_true", help="Output raw JSON")
    p_chk.add_argument("--no-color", action="store_true", help="Disable ANSI color output")
    p_chk.set_defaults(func=_cmd_check)

    p_qt = sub.add_parser("quote", parents=[common], help="Quick live quote without modifying watchlist")
    p_qt.add_argument("tickers", nargs="+", help="Tickers e.g. NVDA 0700.HK SOL crypto:ZEC")
    p_qt.add_argument("--no-color", action="store_true")
    p_qt.set_defaults(func=_cmd_quote)

    p_rep = sub.add_parser("report", parents=[common], help="Read daily Markdown research report")
    p_rep.add_argument("date", nargs="?", default=None, help="Report date YYYY-MM-DD (default latest)")
    p_rep.add_argument("--list", dest="list_reports", action="store_true", help="List available reports")
    p_rep.set_defaults(func=_cmd_report)

    p_mac = sub.add_parser("macro", parents=[common], help="Show latest macro baseline or live Fed/Treasury liquidity")
    p_mac.add_argument("--live", action="store_true", help="Fetch live SOMA/TGA/RRP, MOVE/DXY/TNX/2Y, and classify regime")
    p_mac.add_argument("--save", action="store_true", help="Persist live macro snapshot into PostgreSQL")
    p_mac.add_argument("--json", action="store_true")
    p_mac.set_defaults(func=_cmd_macro)

    p_cal = sub.add_parser("cal", parents=[common], help="Show unified macro/unlock/earnings catalyst calendar")
    p_cal.add_argument("--days", type=int, default=45, help="Lookahead window in days (default 45)")
    p_cal.set_defaults(func=_cmd_cal)

    p_alt = sub.add_parser("alerts", parents=[common], help="Show active alerts (and optional live check)")
    p_alt.add_argument("--live", action="store_true", help="Run live deterministic alert evaluation")
    p_alt.add_argument("--no-color", action="store_true")
    p_alt.set_defaults(func=_cmd_alerts)

    # ---- v2/v3 PostgreSQL Ledger, FX, Audit, Portfolio Risk, Valuation, Debate & Dashboard ----
    p_db = sub.add_parser("db", parents=[common], help="Initialize, migrate, or inspect PostgreSQL ledger database")
    db_sub = p_db.add_subparsers(dest="db_action", required=True)
    for db_act in ("init", "migrate", "status"):
        p_dba = db_sub.add_parser(db_act, parents=[common])
        p_dba.add_argument("--json", action="store_true")
        p_dba.set_defaults(func=_cmd_db)

    p_tr = sub.add_parser("trade", parents=[common], help="Record trades/cashflows or view trade history")
    tr_sub = p_tr.add_subparsers(dest="trade_action", required=True)
    for side_act in ("buy", "sell"):
        p_ts = tr_sub.add_parser(side_act, parents=[common])
        p_ts.add_argument("id")
        p_ts.add_argument("--qty", type=float, required=True)
        p_ts.add_argument("--price", type=float, required=True)
        p_ts.add_argument("--fee", type=float, default=0.0)
        p_ts.add_argument("--currency", default="USD")
        p_ts.add_argument("--book", default=None, help="Book ID (default config portfolio.default_book or 'default')")
        p_ts.add_argument("--strict-cash", dest="strict_cash", action="store_true", help="Reject trades causing cash overdraft")
        p_ts.add_argument("--no-settle-cash", dest="no_settle_cash", action="store_true", help="Record opening trade without cash debit/credit")
        p_ts.add_argument("--tier", choices=["core", "satellite", "cash"], default=None)
        p_ts.add_argument("--target-weight", dest="target_weight", type=float, default=None)
        p_ts.add_argument("--note", default="")
        p_ts.add_argument("--json", action="store_true")
        p_ts.set_defaults(func=_cmd_trade)
    for cf_act in ("deposit", "withdraw"):
        p_cf = tr_sub.add_parser(cf_act, parents=[common])
        p_cf.add_argument("amount", type=float)
        p_cf.add_argument("--asset", default="cash")
        p_cf.add_argument("--currency", default="USD")
        p_cf.add_argument("--book", default=None)
        p_cf.add_argument("--note", default="")
        p_cf.add_argument("--json", action="store_true")
        p_cf.set_defaults(func=_cmd_trade)
    p_tl = tr_sub.add_parser("list", parents=[common])
    p_tl.add_argument("--asset", default=None)
    p_tl.add_argument("--book", default=None)
    p_tl.add_argument("--limit", type=int, default=30)
    p_tl.add_argument("--json", action="store_true")
    p_tl.set_defaults(func=_cmd_trade)

    p_fx = sub.add_parser("fx", parents=[common], help="Sync, set, or inspect multi-currency FX rates")
    fx_sub = p_fx.add_subparsers(dest="fx_action", required=True)
    p_fxs = fx_sub.add_parser("sync", parents=[common])
    p_fxs.add_argument("--base", default=None, help="Base currency ISO code (default config base_currency)")
    p_fxs.add_argument("--currencies", default=None, help="Optional comma-separated quote currencies")
    p_fxs.add_argument("--json", action="store_true")
    p_fxs.set_defaults(func=_cmd_fx)
    p_fxm = fx_sub.add_parser("set", parents=[common])
    p_fxm.add_argument("currency", help="Quote currency ISO code (e.g. HKD, EUR)")
    p_fxm.add_argument("rate", type=float, help="Units of base currency per 1 quote currency (rate_to_base)")
    p_fxm.add_argument("--base", default=None)
    p_fxm.add_argument("--date", default=None, help="Quote date YYYY-MM-DD (default today UTC)")
    p_fxm.add_argument("--json", action="store_true")
    p_fxm.set_defaults(func=_cmd_fx)
    p_fxl = fx_sub.add_parser("list", parents=[common])
    p_fxl.add_argument("--base", default=None)
    p_fxl.add_argument("--json", action="store_true")
    p_fxl.set_defaults(func=_cmd_fx)

    p_ldg = sub.add_parser("ledger", parents=[common], help="Deterministic ledger maintenance & replay")
    ldg_sub = p_ldg.add_subparsers(dest="ledger_action", required=True)
    p_ldr = ldg_sub.add_parser("rebuild", parents=[common], help="Deterministically replay trades to rebuild book positions")
    p_ldr.add_argument("--book", default=None)
    p_ldr.add_argument("--strict-cash", dest="strict_cash", action="store_true")
    p_ldr.add_argument("--json", action="store_true")
    p_ldr.set_defaults(func=_cmd_ledger)

    p_aud = sub.add_parser("audit", parents=[common], help="Inspect or export immutable compliance & LLM audit logs")
    aud_sub = p_aud.add_subparsers(dest="audit_action", required=True)
    for aud_act in ("list", "export"):
        p_aa = aud_sub.add_parser(aud_act, parents=[common])
        p_aa.add_argument("--kind", choices=["all", "events", "llm"], default="all")
        p_aa.add_argument("--book", default=None)
        p_aa.add_argument("--action", default=None)
        p_aa.add_argument("--limit", type=int, default=50)
        if aud_act == "export":
            p_aa.add_argument("--out", default=None, help="Optional output JSON file path")
        else:
            p_aa.add_argument("--json", action="store_true")
        p_aa.set_defaults(func=_cmd_audit)

    p_pf = sub.add_parser("portfolio", parents=[common], help="Live mark-to-market portfolio, FX attribution, rebalance & guardrails")
    p_pf.add_argument("--book", default=None)
    p_pf.add_argument("--base", default=None, help="Reporting base currency (default config base_currency)")
    p_pf.add_argument("--rebalance", action="store_true", help="Show base currency & qty deltas vs target weights")
    p_pf.add_argument("--weights-only", action="store_true", help="Privacy-safe output: weight %% and drift only")
    p_pf.add_argument("--json", action="store_true")
    p_pf.add_argument("--no-color", action="store_true")
    p_pf.set_defaults(func=_cmd_portfolio)

    p_th = sub.add_parser("thesis", parents=[common], help="Manage per-asset investment thesis & invalidations")
    th_sub = p_th.add_subparsers(dest="thesis_action", required=True)
    p_ths = th_sub.add_parser("set", parents=[common])
    p_ths.add_argument("id")
    p_ths.add_argument("--summary", required=True)
    p_ths.add_argument("--invalidation", required=True)
    p_ths.add_argument("--book", default=None)
    p_ths.add_argument("--json", action="store_true")
    p_ths.set_defaults(func=_cmd_thesis)
    p_thv = th_sub.add_parser("show", parents=[common])
    p_thv.add_argument("id", nargs="?", default=None)
    p_thv.add_argument("--book", default=None)
    p_thv.add_argument("--json", action="store_true")
    p_thv.set_defaults(func=_cmd_thesis)
    p_thi = th_sub.add_parser("invalidate", parents=[common])
    p_thi.add_argument("id")
    p_thi.add_argument("--reason", default="")
    p_thi.add_argument("--book", default=None)
    p_thi.add_argument("--json", action="store_true")
    p_thi.set_defaults(func=_cmd_thesis)

    p_nt = sub.add_parser("note", parents=[common], help="Append a timestamped research note for an asset")
    p_nt.add_argument("id")
    p_nt.add_argument("text", nargs="+")
    p_nt.add_argument("--book", default=None)
    p_nt.add_argument("--json", action="store_true")
    p_nt.set_defaults(func=_cmd_note)

    p_hist = sub.add_parser("history", parents=[common], help="Query historical metrics or macro snapshots")
    p_hist.add_argument("target", help="Asset id (e.g. strk) or 'macro'")
    p_hist.add_argument("--days", type=int, default=30)
    p_hist.add_argument("--json", action="store_true")
    p_hist.set_defaults(func=_cmd_history)

    p_calc = sub.add_parser("calc", parents=[common], help="Valuation & sizing calculators (rdcf, daay, buyback, kelly)")
    calc_sub = p_calc.add_subparsers(dest="calc_action", required=True)

    p_rdcf = calc_sub.add_parser("rdcf", parents=[common], help="Mauboussin Reverse DCF using SEC EDGAR + live price")
    p_rdcf.add_argument("ticker")
    p_rdcf.add_argument("--wacc", type=float, default=0.10)
    p_rdcf.add_argument("--terminal-growth", dest="terminal_growth", type=float, default=0.03)
    p_rdcf.add_argument("--years", type=int, default=5)
    p_rdcf.add_argument("--fcf", type=float, default=None, help="Manual TTM FCF override (USD)")
    p_rdcf.add_argument("--market-cap", dest="market_cap", type=float, default=None, help="Manual market cap override (USD)")
    p_rdcf.add_argument("--net-debt", dest="net_debt", type=float, default=None, help="Manual net debt override (USD)")
    p_rdcf.add_argument("--json", action="store_true")
    p_rdcf.set_defaults(func=_cmd_calc_rdcf)

    p_daay = calc_sub.add_parser("daay", parents=[common], help="Crypto Dilution-Adjusted Accrual Yield (DAAY)")
    p_daay.add_argument("id")
    p_daay.add_argument("--fdv", type=float, default=None)
    p_daay.add_argument("--annual-fees", dest="annual_fees", type=float, default=0.0)
    p_daay.add_argument("--take-rate", dest="take_rate", type=float, default=None)
    p_daay.add_argument("--annual-emissions", dest="annual_emissions", type=float, default=0.0)
    p_daay.add_argument("--annual-unlocks", dest="annual_unlocks", type=float, default=None)
    p_daay.add_argument("--json", action="store_true")
    p_daay.set_defaults(func=_cmd_calc_daay)

    p_bb = calc_sub.add_parser("buyback", parents=[common], help="Buyback emission-coverage sensitivity matrix")
    p_bb.add_argument("id")
    p_bb.add_argument("--daily-fees", dest="daily_fees", default="20000,50000,100000,250000")
    p_bb.add_argument("--take-rate", dest="take_rate", type=float, default=None)
    p_bb.add_argument("--daily-emissions", dest="daily_emissions", type=float, default=None)
    p_bb.add_argument("--circ-mcap", dest="circ_mcap", type=float, default=None)
    p_bb.add_argument("--json", action="store_true")
    p_bb.set_defaults(func=_cmd_calc_buyback)

    p_kel = calc_sub.add_parser("kelly", parents=[common], help="1/4 Fractional Kelly + Macro Regime & Guardrail sizing")
    p_kel.add_argument("id")
    p_kel.add_argument("--win-prob", dest="win_prob", type=float, required=True)
    p_kel.add_argument("--upside", type=float, required=True)
    p_kel.add_argument("--downside", type=float, required=True)
    p_kel.add_argument("--class", dest="asset_class", choices=["crypto", "equity"], default=None)
    p_kel.add_argument("--regime", choices=["Tightening", "Neutral", "Easing"], default=None)
    p_kel.add_argument("--current-weight", dest="current_weight", type=float, default=None)
    p_kel.add_argument("--book", default=None)
    p_kel.add_argument("--json", action="store_true")
    p_kel.set_defaults(func=_cmd_calc_kelly)

    p_rat = sub.add_parser("ratio", parents=[common], help="Live cross-asset ratio (e.g. eth/btc, strk/eth, nvda/spy)")
    p_rat.add_argument("pair")
    p_rat.add_argument("--low", type=float, default=None)
    p_rat.add_argument("--high", type=float, default=None)
    p_rat.add_argument("--json", action="store_true")
    p_rat.set_defaults(func=_cmd_ratio)

    p_brf = sub.add_parser("brief", parents=[common], help="Assemble deterministic Context Vault research brief")
    p_brf.add_argument("id")
    p_brf.add_argument("--book", default=None)
    p_brf.add_argument("--json", action="store_true")
    p_brf.set_defaults(func=_cmd_brief)

    p_deb = sub.add_parser("debate", parents=[common], help="Hybrid Bull/Bear/Judge debate (auto-LLM or manual prompt + save/list/show)")
    p_deb.add_argument("action_or_id", help="Asset id (e.g. strk) or action: save, list, show")
    p_deb.add_argument("target", nargs="?", default=None, help="Asset id (for save/list) or debate id (for show)")
    p_deb.add_argument("--book", default=None)
    p_deb.add_argument("--focus", default=None)
    p_deb.add_argument("--manual", action="store_true", help="Force structured manual prompt output")
    p_deb.add_argument("--ack-dlp", dest="ack_dlp", action="store_true", help="Explicitly override pre-egress DLP check (logged)")
    p_deb.add_argument("--save", action="store_true", help="Persist LLM debate verdict into PostgreSQL")
    p_deb.add_argument("--verdict", default=None)
    p_deb.add_argument("--bull", default=None)
    p_deb.add_argument("--bear", default=None)
    p_deb.add_argument("--confidence", type=float, default=None)
    p_deb.add_argument("--context-hash", dest="context_hash", default=None)
    p_deb.add_argument("--limit", type=int, default=20)
    p_deb.add_argument("--json", action="store_true")
    p_deb.set_defaults(func=_cmd_debate)

    p_dsh = sub.add_parser("dash", parents=[common], help="Zero-dependency terminal dashboard")
    p_dsh.add_argument(
        "--watch",
        nargs="?",
        const=300,
        type=int,
        default=None,
        help="Auto-refresh interval in seconds (default 300). Each refresh fetches live external quotes.",
    )
    p_dsh.add_argument("--book", default=None)
    p_dsh.add_argument("--no-color", action="store_true")
    p_dsh.set_defaults(func=_cmd_dash)

    p_srv = sub.add_parser("serve", parents=[common], help="Start Public Agent Server (HTTPS REST, Remote MCP & A2A)")
    p_srv.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1; use 0.0.0.0 in Docker)")
    p_srv.add_argument("--port", type=int, default=8080, help="Listen port (default 8080)")
    p_srv.add_argument(
        "--enable-private-api",
        dest="enable_private_api",
        action="store_true",
        help="Explicitly expose owner-only portfolio/trade/thesis endpoints (also requires KEEL_OWNER_API_KEYS)",
    )
    p_srv.add_argument("--reload", action="store_true", help="Enable Uvicorn auto-reload (development)")
    p_srv.set_defaults(func=_cmd_serve)

    p_ev = sub.add_parser("eval", parents=[common], help="Offline benchmark suite & online outcome scorecard")
    ev_sub = p_ev.add_subparsers(dest="eval_action", required=True)
    p_evr = ev_sub.add_parser("run", parents=[common], help="Run golden benchmark suite")
    p_evr.add_argument("--dataset", default=None, help="Path to benchmark dataset JSON")
    p_evr.add_argument("--mode", choices=["deterministic", "llm", "ab"], default="deterministic")
    p_evr.add_argument("--save", action="store_true", help="Persist eval run metrics to PostgreSQL eval_runs")
    p_evr.add_argument("--book", default=None)
    p_evr.add_argument("--json", action="store_true")
    p_evr.set_defaults(func=_cmd_eval)
    p_evb = ev_sub.add_parser("backfill", parents=[common], help="Backfill T+30D/90D/180D debate outcomes")
    p_evb.add_argument("--book", default=None)
    p_evb.add_argument("--json", action="store_true")
    p_evb.set_defaults(func=_cmd_eval)
    p_evs = ev_sub.add_parser("scorecard", parents=[common], help="Display online 3D buy-side scorecard")
    p_evs.add_argument("--book", default=None)
    p_evs.add_argument("--json", action="store_true")
    p_evs.set_defaults(func=_cmd_eval)
    p_eva = ev_sub.add_parser("annotate", parents=[common], help="Record human review score (1-5) for a debate")
    p_eva.add_argument("debate_id", type=int)
    p_eva.add_argument("--score", type=int, required=True)
    p_eva.add_argument("--note", default="")
    p_eva.add_argument("--book", default=None)
    p_eva.add_argument("--json", action="store_true")
    p_eva.set_defaults(func=_cmd_eval)

    p_sk = sub.add_parser("skills", parents=[common], help="Inspect or install bundled Keel Agent Skills")
    sk_sub = p_sk.add_subparsers(dest="skills_action", required=True)
    p_skp = sk_sub.add_parser("path", parents=[common], help="Print path to bundled skills directory")
    p_skp.add_argument("--json", action="store_true")
    p_skp.set_defaults(func=_cmd_skills)
    p_skl = sk_sub.add_parser("list", parents=[common], help="List bundled Keel Agent Skills")
    p_skl.add_argument("--json", action="store_true")
    p_skl.set_defaults(func=_cmd_skills)
    p_ski = sk_sub.add_parser("install", parents=[common], help="Install bundled skills into an agent skills directory")
    p_ski.add_argument(
        "--target",
        choices=["agents", "claude", "codex", "antigravity"],
        default="agents",
        help="Target agent skills preset directory (default: agents -> ~/.agents/skills)",
    )
    p_ski.add_argument("--dir", default=None, help="Explicit target directory (overrides --target)")
    p_ski.add_argument("--skill", action="append", default=None, help="Specific skill name to install (repeatable)")
    p_ski.add_argument("--copy", action="store_true", help="Copy files instead of creating symlinks")
    p_ski.add_argument("--force", action="store_true", help="Overwrite existing skills at destination")
    p_ski.add_argument("--json", action="store_true")
    p_ski.set_defaults(func=_cmd_skills)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    except EOFError:
        print("\nAborted (EOF).", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except PermissionError as exc:
        print(f"Blocked: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
