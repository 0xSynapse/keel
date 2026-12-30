"""Global runtime configuration loader for config.yaml (Single Source of Truth)."""

from __future__ import annotations

import os
import pathlib
import shutil
from typing import Any

KEEL_VERSION = "3.3.0"
PMON_VERSION = KEEL_VERSION

DEFAULT_ETH_RPC_URLS = [
    "https://1rpc.io/eth",
    "https://ethereum.drpc.org",
    "https://ethereum-rpc.publicnode.com",
]
DEFAULT_LOGS_RPC_URL = "https://ethereum-rpc.publicnode.com"


def _unquote(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def _parse_scalar(val: str) -> Any:
    s = val.strip()
    if s in ("null", "~", ""):
        return None
    if s == "true":
        return True
    if s == "false":
        return False
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(x) for x in inner.split(",")]
    u = _unquote(s)
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return u
    try:
        return int(u)
    except ValueError:
        pass
    try:
        return float(u)
    except ValueError:
        pass
    return u


def _strip_comment(line: str) -> str:
    in_s = False
    in_d = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif ch == "#" and not in_s and not in_d:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line.rstrip()


def _parse_minimal_yaml(text: str) -> dict[str, Any]:
    """Parse indented YAML mappings/lists using Python stdlib only."""
    tokens: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        cleaned = _strip_comment(raw_line)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        tokens.append((indent, cleaned.strip()))

    def parse_block(idx: int, min_indent: int) -> tuple[Any, int]:
        if idx >= len(tokens):
            return {}, idx
        if tokens[idx][1].startswith("- "):
            arr: list[Any] = []
            list_indent = tokens[idx][0]
            while idx < len(tokens):
                ind, txt = tokens[idx]
                if ind < list_indent or not txt.startswith("- "):
                    break
                if ind > list_indent:
                    break
                rest = txt[2:].strip()
                if not rest:
                    child, idx = parse_block(idx + 1, list_indent + 1)
                    arr.append(child)
                elif ":" in rest and not rest.startswith(('"', "'")):
                    k, v = rest.split(":", 1)
                    item: dict[str, Any] = {k.strip(): _parse_scalar(v) if v.strip() else None}
                    idx += 1
                    if idx < len(tokens) and tokens[idx][0] > list_indent:
                        more, idx = parse_block(idx, list_indent + 1)
                        if isinstance(more, dict):
                            item.update(more)
                    arr.append(item)
                else:
                    arr.append(_parse_scalar(rest))
                    idx += 1
            return arr, idx

        mapping: dict[str, Any] = {}
        map_indent = tokens[idx][0]
        while idx < len(tokens):
            ind, txt = tokens[idx]
            if ind < min_indent or ind < map_indent:
                break
            if txt.startswith("- ") or ":" not in txt:
                break
            k, v = txt.split(":", 1)
            key = _unquote(k)
            val_str = v.strip()
            idx += 1
            if not val_str:
                if idx < len(tokens) and tokens[idx][0] > ind:
                    child, idx = parse_block(idx, ind + 1)
                    mapping[key] = child
                else:
                    mapping[key] = None
            else:
                mapping[key] = _parse_scalar(val_str)
        return mapping, idx

    parsed, _ = parse_block(0, 0)
    return parsed if isinstance(parsed, dict) else {}


def load_global_config(path: str | pathlib.Path) -> dict[str, Any]:
    """Load global configuration from config.yaml via PyYAML or stdlib fallback."""
    text = pathlib.Path(path).read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        raw = yaml.safe_load(text) or {}
    except ImportError:
        raw = _parse_minimal_yaml(text)

    eth_rpc = raw.get("eth_rpc") or {}
    defaults = raw.get("defaults") or {}
    notif = raw.get("notifications") or {}
    lark = notif.get("lark_im") or {}
    macro = raw.get("macro") or {}
    database_raw = raw.get("database") or {}
    chains_raw = raw.get("chains") or {}
    risk_raw = raw.get("risk") or {}
    mult_raw = risk_raw.get("regime_multipliers") or {}
    security_raw = raw.get("security") or {}
    data_raw = raw.get("data") or {}
    portfolio_raw = raw.get("portfolio") or {}
    compliance_raw = raw.get("compliance") or {}
    strk_legacy = raw.get("strk") or {}
    strk_thresh = strk_legacy.get("thresholds") or {}

    return {
        "timezone": raw.get("timezone", "Europe/Amsterdam"),
        "assets_dir": raw.get("assets_dir", "assets"),
        "allowlisted_hosts": list(raw.get("allowlisted_hosts") or []),
        "security": {
            "enforce_allowlist": bool(security_raw.get("enforce_allowlist", True)),
            "custom_llm_hosts": list(security_raw.get("custom_llm_hosts") or []),
        },
        "data": {
            "allow_unofficial_sources": bool(data_raw.get("allow_unofficial_sources", True)),
            "fx_primary": str(data_raw.get("fx_primary") or "frankfurter"),
        },
        "portfolio": {
            "base_currency": str(portfolio_raw.get("base_currency") or "USD").upper(),
            "default_book": str(portfolio_raw.get("default_book") or "default"),
            "rebalance_abs_deadband_pct": float(
                portfolio_raw.get(
                    "rebalance_abs_deadband_pct",
                    risk_raw.get("rebalance_abs_deadband_pct", 2.0),
                )
            ),
            "rebalance_rel_deadband_pct": float(
                portfolio_raw.get(
                    "rebalance_rel_deadband_pct",
                    risk_raw.get("rebalance_rel_deadband_pct", 20.0),
                )
            ),
        },
        "compliance": {
            "dlp_enabled": bool(compliance_raw.get("dlp_enabled", True)),
            "restricted_tickers": [str(x).strip() for x in (compliance_raw.get("restricted_tickers") or []) if str(x).strip()],
            "block_patterns": [str(x) for x in (compliance_raw.get("block_patterns") or []) if str(x)],
        },
        "database": {
            "url_env": str(database_raw.get("url_env") or "KEEL_DATABASE_URL"),
            "default_url": str(database_raw.get("default_url") or "postgresql:///keel"),
        },
        "notifications": {
            "local_markdown": bool(notif.get("local_markdown", True)),
            "lark_im": {
                "enabled": bool(lark.get("enabled", False)),
                "target_type": lark.get("target_type"),
                "target_id": lark.get("target_id"),
            },
        },
        "eth_rpc_urls": list(eth_rpc.get("urls") or DEFAULT_ETH_RPC_URLS),
        "eth_logs_rpc_url": eth_rpc.get("logs_url", DEFAULT_LOGS_RPC_URL),
        "eth_logs_max_block_span": int(eth_rpc.get("logs_max_block_span", 8000)),
        "eth_logs_max_chunks": int(eth_rpc.get("logs_max_chunks", 5)),
        "chains": dict(chains_raw) if isinstance(chains_raw, dict) else {},
        "risk": {
            "kelly_fraction": float(risk_raw.get("kelly_fraction", 0.25)),
            "max_single_altcoin_pct": float(risk_raw.get("max_single_altcoin_pct", 25.0)),
            "max_single_equity_pct": float(risk_raw.get("max_single_equity_pct", 20.0)),
            "max_core_single_asset_pct": float(risk_raw.get("max_core_single_asset_pct", 100.0)),
            "min_core_and_cash_pct": float(risk_raw.get("min_core_and_cash_pct", 30.0)),
            "min_cash_pct": float(risk_raw.get("min_cash_pct", 0.0)),
            "rebalance_abs_deadband_pct": float(
                risk_raw.get(
                    "rebalance_abs_deadband_pct",
                    portfolio_raw.get("rebalance_abs_deadband_pct", 2.0),
                )
            ),
            "rebalance_rel_deadband_pct": float(
                risk_raw.get(
                    "rebalance_rel_deadband_pct",
                    portfolio_raw.get("rebalance_rel_deadband_pct", 20.0),
                )
            ),
            "regime_multipliers": {
                "Tightening": float(mult_raw.get("Tightening", 0.7)),
                "Neutral": float(mult_raw.get("Neutral", 0.9)),
                "Easing": float(mult_raw.get("Easing", 1.0)),
            },
        },
        "gateway_transfer_min": float(
            defaults.get("gateway_transfer_min", strk_thresh.get("gateway_transfer_min_strk", 1_000))
        ),
        "transfer_inspect_abs_delta": float(
            defaults.get(
                "transfer_inspect_abs_delta", strk_thresh.get("transfer_inspect_abs_delta_strk", 1_000_000)
            )
        ),
        # Compatibility aliases for callers expecting older names
        "gateway_transfer_min_strk": float(
            defaults.get("gateway_transfer_min", strk_thresh.get("gateway_transfer_min_strk", 1_000))
        ),
        "transfer_inspect_abs_delta_strk": float(
            defaults.get(
                "transfer_inspect_abs_delta", strk_thresh.get("transfer_inspect_abs_delta_strk", 1_000_000)
            )
        ),
        "macro": {
            "thresholds": dict(macro.get("thresholds") or {}),
            "upcoming_events": list(macro.get("upcoming_events") or []),
        },
        "raw": raw,
    }


def resolve_assets_dir(
    config_path: pathlib.Path, cfg: dict[str, Any], override: str | None = None
) -> pathlib.Path:
    """Resolve the asset cards directory relative to config.yaml unless overridden."""
    if override:
        return pathlib.Path(override)
    rel = pathlib.Path(str(cfg.get("assets_dir") or "assets"))
    return rel if rel.is_absolute() else (config_path.resolve().parent / rel)


def resolve_default_config_path(monitor_dir: pathlib.Path) -> pathlib.Path:
    """Resolve default config.yaml path cleanly across local checkouts and Homebrew Cellar."""
    env_cfg = (os.environ.get("KEEL_CONFIG") or os.environ.get("PMON_CONFIG") or "").strip()
    if env_cfg:
        return pathlib.Path(env_cfg).expanduser()

    env_home = (os.environ.get("KEEL_HOME") or os.environ.get("PMON_HOME") or "").strip()
    if env_home:
        return pathlib.Path(env_home).expanduser() / "config.yaml"

    local_cfg = monitor_dir / "config.yaml"
    if local_cfg.is_file() and "/Cellar/" not in str(monitor_dir.resolve()):
        return local_cfg

    keel_cfg = pathlib.Path.home() / ".config" / "keel" / "config.yaml"
    pmon_cfg = pathlib.Path.home() / ".config" / "pmon" / "config.yaml"
    if not keel_cfg.is_file() and pmon_cfg.is_file():
        return pmon_cfg
    return keel_cfg


def _resolve_seed_dir(
    seed_dir: pathlib.Path | None = None,
    monitor_dir: pathlib.Path | None = None,
) -> pathlib.Path | None:
    candidates: list[pathlib.Path] = []
    if seed_dir is not None:
        candidates.append(seed_dir)
    share_env = (os.environ.get("KEEL_SHARE_DIR") or os.environ.get("PMON_SHARE_DIR") or "").strip()
    if share_env:
        candidates.append(pathlib.Path(share_env).expanduser())
    if monitor_dir is not None:
        candidates.append(monitor_dir.resolve().parent / "share" / "keel")
        candidates.append(monitor_dir.resolve().parent / "share" / "pmon")
        candidates.append(monitor_dir.resolve())
    for cand in candidates:
        if (cand / "config.yaml").is_file():
            return cand
    return None


def bootstrap_user_home(
    config_path: pathlib.Path,
    seed_dir: pathlib.Path | None = None,
    monitor_dir: pathlib.Path | None = None,
) -> bool:
    """Initialize a persistent user config & assets directory from packaged seed files."""
    if config_path.is_file():
        return False
    resolved_seed = _resolve_seed_dir(seed_dir=seed_dir, monitor_dir=monitor_dir)
    if resolved_seed is None:
        return False

    home_dir = config_path.parent
    assets_dst = home_dir / "assets"
    for d in (home_dir, assets_dst, home_dir / "snapshots", home_dir / "reports"):
        d.mkdir(parents=True, exist_ok=True)

    shutil.copy2(resolved_seed / "config.yaml", config_path)
    assets_src = resolved_seed / "assets"
    if assets_src.is_dir():
        for src_file in sorted(assets_src.glob("*.json")):
            dst_file = assets_dst / src_file.name
            if not dst_file.exists():
                shutil.copy2(src_file, dst_file)
    return True
