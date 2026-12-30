"""Domain service facade for Keel v3.1.0 (100% Python stdlib + engine)."""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import inspect
import math
import os
import pathlib
import re
import sys
import threading
import time
from typing import Any, Callable

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

from engine import adapters as engine_adapters  # noqa: E402
from engine import config as engine_config  # noqa: E402
from engine import db as engine_db  # noqa: E402
from engine import debate as engine_debate  # noqa: E402
from engine import fx as engine_fx  # noqa: E402
from engine import http_client as engine_http  # noqa: E402
from engine import macro as engine_macro  # noqa: E402
from engine import multichain as engine_multichain  # noqa: E402
from engine import portfolio as engine_portfolio  # noqa: E402
from engine import rules as engine_rules  # noqa: E402
from engine import sec_edgar as engine_sec  # noqa: E402
from engine import valuation as engine_valuation  # noqa: E402

from .schemas import TOOL_SPECS, TOOL_SPECS_BY_NAME  # noqa: E402

DEBATE_CACHE_TTL_SECONDS = 21_600  # 6 hours
MACRO_CACHE_KEY = "macro:latest"
MACRO_CACHE_TTL_SECONDS = 900  # 15 minutes

_PRIVATE_SCORECARD_KEYS = frozenset(
    {
        "positions",
        "holdings",
        "trades",
        "cash",
        "cash_balance",
        "total_nav_usd",
        "total_nav_base",
        "nav_usd",
        "nav_base",
        "avg_cost",
        "realized_pnl",
        "weights_only",
        "book_id",
    }
)


def _load_evals_module() -> Any | None:
    """Best-effort dynamic import of `engine.evals`."""
    try:
        from engine import evals as engine_evals  # type: ignore[import-not-found]

        return engine_evals
    except Exception:
        return None


def _sanitize_public_scorecard(value: Any) -> Any:
    """Recursively strip any private holdings/positions/trades/cash fields."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            key_low = key_str.lower()
            if (
                key_low in _PRIVATE_SCORECARD_KEYS
                or key_low.startswith("private_")
                or key_low.endswith(("_nav_usd", "_nav_base"))
            ):
                continue
            cleaned[key_str] = _sanitize_public_scorecard(v)
        return cleaned
    if isinstance(value, list):
        return [_sanitize_public_scorecard(item) for item in value]
    return value

ProgressCallback = Callable[[str, dict[str, Any]], None]


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sanitize_asset_id(symbol_or_id: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", symbol_or_id.strip().lower()).strip("_")
    return cleaned or "asset"


def _is_likely_equity_symbol(sym: str) -> bool:
    up = sym.upper()
    return any(ch in up for ch in (".", "^", "="))


def _is_sec_eligible_equity(ticker: str, profile: dict[str, Any] | None = None) -> bool:
    """Return True when ticker looks like a US operating company with SEC XBRL filings."""
    if str((profile or {}).get("archetype") or "").lower() == "equity_etf_macro":
        return False
    return not _is_likely_equity_symbol(ticker)


def _default_runtime_config() -> dict[str, Any]:
    return {
        "timezone": "UTC",
        "assets_dir": "assets",
        "allowlisted_hosts": [],
        "security": {"enforce_allowlist": True, "custom_llm_hosts": []},
        "data": {"allow_unofficial_sources": True, "fx_primary": "frankfurter"},
        "portfolio": {
            "base_currency": "USD",
            "default_book": "default",
            "rebalance_abs_deadband_pct": 2.0,
            "rebalance_rel_deadband_pct": 20.0,
        },
        "compliance": {"dlp_enabled": True, "restricted_tickers": [], "block_patterns": []},
        "database": {"url_env": "KEEL_DATABASE_URL", "default_url": "postgresql:///keel"},
        "eth_rpc_urls": list(engine_config.DEFAULT_ETH_RPC_URLS),
        "eth_logs_rpc_url": engine_config.DEFAULT_LOGS_RPC_URL,
        "eth_logs_max_block_span": 8000,
        "eth_logs_max_chunks": 5,
        "chains": {},
        "risk": dict(engine_portfolio.DEFAULT_RISK_CONFIG),
        "macro": {"thresholds": {}, "upcoming_events": []},
    }


def _call_with_supported_kwargs(fn: Callable[..., Any], kwargs: dict[str, Any]) -> Any:
    """Filter kwargs to parameters accepted by fn (unless fn accepts **kwargs)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(**kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(**kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(**filtered)


_TOOL_ARG_ALIASES: dict[str, str] = {
    "asset_id": "symbol_or_id",
    "thesis": "thesis_summary",
    "qty": "qty_or_amount",
}


def _normalize_tool_arguments(arguments: dict[str, Any] | None) -> dict[str, Any]:
    """Map legacy argument names onto the current tool schema."""
    if arguments is None:
        return {}
    if not isinstance(arguments, dict):
        raise ValueError("Tool arguments must be a JSON object")
    args = dict(arguments)
    for alias, canonical in _TOOL_ARG_ALIASES.items():
        if alias not in args:
            continue
        if canonical not in args or args[canonical] is None:
            args[canonical] = args[alias]
        del args[alias]
    return args


def _validate_tool_arguments(spec: dict[str, Any], arguments: dict[str, Any] | None) -> dict[str, Any]:
    """Validate tool arguments against the spec's JSON Schema."""
    args = _normalize_tool_arguments(arguments)

    schema = spec.get("inputSchema") or {}
    props = schema.get("properties") or {}
    required = schema.get("required") or []

    if schema.get("additionalProperties") is False:
        unknown = sorted(set(args.keys()) - set(props.keys()))
        if unknown:
            raise ValueError(f"Unknown argument(s) for {spec['name']}: {', '.join(unknown)}")

    for req_key in required:
        if req_key not in args or args[req_key] is None:
            raise ValueError(f"Missing required argument '{req_key}' for {spec['name']}")

    for key, val in args.items():
        if val is None or key not in props:
            continue
        pschema = props[key]
        ptype = pschema.get("type")
        if ptype == "string":
            if not isinstance(val, str):
                raise ValueError(f"Argument '{key}' must be a string")
            if pschema.get("minLength") and len(val.strip()) < int(pschema["minLength"]):
                raise ValueError(f"Argument '{key}' must be a non-empty string")
        elif ptype == "boolean":
            if not isinstance(val, bool):
                raise ValueError(f"Argument '{key}' must be a boolean")
        elif ptype == "integer":
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"Argument '{key}' must be an integer")
            if "minimum" in pschema and val < pschema["minimum"]:
                raise ValueError(f"Argument '{key}' must be >= {pschema['minimum']}")
            if "maximum" in pschema and val > pschema["maximum"]:
                raise ValueError(f"Argument '{key}' must be <= {pschema['maximum']}")
        elif ptype == "number":
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(f"Argument '{key}' must be a number")
            num = float(val)
            if not math.isfinite(num):
                raise ValueError(f"Argument '{key}' must be a finite number")
            if "exclusiveMinimum" in pschema and not (num > float(pschema["exclusiveMinimum"])):
                raise ValueError(f"Argument '{key}' must be > {pschema['exclusiveMinimum']}")
            if "minimum" in pschema and num < float(pschema["minimum"]):
                raise ValueError(f"Argument '{key}' must be >= {pschema['minimum']}")
            if "exclusiveMaximum" in pschema and not (num < float(pschema["exclusiveMaximum"])):
                raise ValueError(f"Argument '{key}' must be < {pschema['exclusiveMaximum']}")
            if "maximum" in pschema and num > float(pschema["maximum"]):
                raise ValueError(f"Argument '{key}' must be <= {pschema['maximum']}")
        elif ptype == "array":
            if not isinstance(val, list):
                raise ValueError(f"Argument '{key}' must be an array")

        if "enum" in pschema and val not in pschema["enum"]:
            raise ValueError(
                f"Argument '{key}' must be one of {pschema['enum']}, got {val!r}"
            )

    return args


class KeelService:
    """Unified, role-scoped domain facade over Keel's stdlib research and ledger engines."""

    def __init__(
        self,
        config_path: str | pathlib.Path | None = None,
        assets_dir: str | pathlib.Path | None = None,
        db_url: str | None = None,
    ) -> None:
        if config_path is not None:
            self.config_path = pathlib.Path(config_path).expanduser()
            self.cfg = engine_config.load_global_config(self.config_path)
        else:
            self.config_path = engine_config.resolve_default_config_path(_MONITOR_DIR)
            if not self.config_path.is_file():
                engine_config.bootstrap_user_home(self.config_path, monitor_dir=_MONITOR_DIR)
            if self.config_path.is_file():
                self.cfg = engine_config.load_global_config(self.config_path)
            else:
                self.cfg = _default_runtime_config()

        sec_cfg = self.cfg.get("security") or {}
        data_cfg = self.cfg.get("data") or {}
        engine_http.configure_network_policy(
            enforce_allowlist=bool(sec_cfg.get("enforce_allowlist", True)),
            allowlisted_hosts=self.cfg.get("allowlisted_hosts") or None,
            allow_unofficial_sources=bool(data_cfg.get("allow_unofficial_sources", True)),
            allow_custom_llm_hosts=list(sec_cfg.get("custom_llm_hosts") or []),
        )

        self.assets_dir = engine_config.resolve_assets_dir(
            self.config_path,
            self.cfg,
            str(assets_dir) if assets_dir is not None else None,
        )

        db_cfg = self.cfg.get("database") or {}
        env_name = str(db_cfg.get("url_env") or "KEEL_DATABASE_URL")
        self.db_url = (
            db_url
            or os.environ.get(env_name)
            or os.environ.get("KEEL_DATABASE_URL")
            or os.environ.get("PMON_DATABASE_URL")
            or db_cfg.get("default_url")
            or engine_db.DEFAULT_DB_URL
        )

        self._cache_lock = threading.RLock()
        self._mem_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    # ------------------------------------------------------------------
    # Tool registry & RBAC dispatch
    # ------------------------------------------------------------------

    def list_tools_for_role(
        self, role: str, private_api_enabled: bool = False
    ) -> list[dict[str, Any]]:
        """Return tool specifications visible to the given role."""
        allow_private = role == "owner" and private_api_enabled is True
        return [
            copy.deepcopy(spec)
            for spec in TOOL_SPECS
            if spec["tier"] == "public" or allow_private
        ]

    def dispatch_tool(
        self,
        role: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        private_api_enabled: bool = False,
        progress_cb: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Authorize, validate, and dispatch a tool call, returning a uniform envelope."""
        spec = TOOL_SPECS_BY_NAME.get(tool_name)
        if spec is None:
            raise KeyError(f"Unknown tool: {tool_name}")

        if spec["tier"] == "private" and not (role == "owner" and private_api_enabled is True):
            raise PermissionError(
                f"Tool '{tool_name}' requires role='owner' and private_api_enabled=True"
            )

        args = _validate_tool_arguments(spec, arguments)
        handlers: dict[str, Callable[..., dict[str, Any]]] = {
            "analyze_asset": lambda: self.analyze_asset(**args),
            "get_macro_regime": lambda: self.get_macro_regime(**args),
            "evaluate_position_sizing": lambda: self.evaluate_position_sizing(**args),
            "compare_assets": lambda: self.compare_assets(**args),
            "red_team_thesis": lambda: self.red_team_thesis(**args, progress_cb=progress_cb),
            "get_fx_rates": lambda: self.get_fx_rates(**args),
            "get_watchlist_catalysts": lambda: self.get_watchlist_catalysts(**args),
            "get_portfolio_state": lambda: self.get_portfolio_state(**args),
            "record_trade_execution": lambda: self.record_trade_execution(**args),
            "manage_research_thesis": lambda: self.manage_research_thesis(**args),
        }
        return handlers[tool_name]()

    # ------------------------------------------------------------------
    # Internal helpers (cache, envelope, public quote/profile lookup)
    # ------------------------------------------------------------------

    @staticmethod
    def _wrap_envelope(
        *,
        ok: bool,
        summary: str,
        data: dict[str, Any],
        started_perf: float,
        cached: bool = False,
        sources: list[str] | None = None,
    ) -> dict[str, Any]:
        dedup_sources: list[str] = []
        for s in sources or []:
            if s and s not in dedup_sources:
                dedup_sources.append(s)
        latency_ms = round((time.perf_counter() - started_perf) * 1000.0, 2)
        return {
            "ok": bool(ok),
            "summary": summary,
            "data": data,
            "meta": {
                "as_of_utc": _utc_now_iso(),
                "cached": bool(cached),
                "sources": dedup_sources,
                "latency_ms": latency_ms,
            },
        }

    def _mem_cache_get(self, key: str) -> dict[str, Any] | None:
        now = time.time()
        with self._cache_lock:
            entry = self._mem_cache.get(key)
            if entry is None:
                return None
            expires_at, payload = entry
            if expires_at <= now:
                self._mem_cache.pop(key, None)
                return None
            return copy.deepcopy(payload)

    def _mem_cache_set(self, key: str, payload: dict[str, Any], ttl_sec: int) -> None:
        expires_at = time.time() + max(1, int(ttl_sec))
        with self._cache_lock:
            self._mem_cache[key] = (expires_at, copy.deepcopy(payload))

    def _db_cache_get(self, cache_key: str) -> dict[str, Any] | None:
        getter = getattr(engine_db, "get_cached_research", None)
        if not callable(getter):
            return None
        try:
            row = _call_with_supported_kwargs(
                getter,
                {"cache_key": cache_key, "key": cache_key, "db_url": self.db_url},
            )
        except Exception:
            return None
        if not isinstance(row, dict):
            return None
        if isinstance(row.get("payload"), dict) and "mode" not in row:
            return dict(row["payload"])
        if isinstance(row.get("data"), dict) and "mode" not in row:
            return dict(row["data"])
        return dict(row)

    def _db_cache_set(
        self, cache_key: str, payload: dict[str, Any], ttl_sec: int, tool_name: str = "red_team_thesis"
    ) -> None:
        setter = getattr(engine_db, "set_cached_research", None)
        if not callable(setter):
            return
        try:
            _call_with_supported_kwargs(
                setter,
                {
                    "cache_key": cache_key,
                    "key": cache_key,
                    "tool_name": tool_name,
                    "payload": payload,
                    "data": payload,
                    "value": payload,
                    "ttl_seconds": ttl_sec,
                    "ttl_sec": ttl_sec,
                    "ttl": ttl_sec,
                    "db_url": self.db_url,
                },
            )
        except Exception:
            pass

    def _find_asset_profile(self, symbol_or_id: str) -> dict[str, Any] | None:
        raw = symbol_or_id.strip()
        if ":" in raw:
            pfx, rest = raw.split(":", 1)
            if pfx.lower() in ("crypto", "equity"):
                raw = rest.strip()
        low = raw.lower()
        sanitized = _sanitize_asset_id(raw)
        profiles = engine_adapters.discover_assets(self.assets_dir)
        for p in profiles:
            pid = str(p.get("id") or "").strip().lower()
            psym = str(p.get("symbol") or "").strip().lower()
            if pid in (low, sanitized) or psym == low:
                return p
        return None

    def _fetch_public_spot(
        self,
        symbol_or_id: str,
        asset_class: str | None = None,
        profile: dict[str, Any] | None = None,
        errors: list[str] | None = None,
    ) -> tuple[str, str, dict[str, Any] | None]:
        errs = errors if errors is not None else []
        forced_cls: str | None = asset_class.strip().lower() if asset_class else None
        sym = symbol_or_id.strip()
        if ":" in sym:
            pfx, rest = sym.split(":", 1)
            if pfx.lower() in ("crypto", "equity"):
                forced_cls = forced_cls or pfx.lower()
                sym = rest.strip()

        up = sym.upper()
        if profile is not None:
            p_cls = forced_cls or str(profile.get("asset_class") or "crypto").lower()
            p_sym = str(profile.get("symbol") or up).upper()
            aid = str(profile.get("id") or _sanitize_asset_id(sym)).lower()
            spot_cfg = profile.get("spot") or {}
            if p_cls == "equity":
                ysym = str(spot_cfg.get("yahoo_symbol") or p_sym or up).strip()
                q = engine_adapters.fetch_equity_quote(ysym, errs)
                return p_sym, "equity", q

            spot_map = engine_adapters.fetch_spot_prices([profile], errs)
            if aid in spot_map:
                return p_sym, "crypto", spot_map[aid]
            if not spot_cfg.get("binance_symbol") and not spot_cfg.get("defillama_id"):
                q = engine_adapters.verify_crypto_binance(f"{re.sub(r'[^A-Z0-9]', '', p_sym)}USDT")
                if q:
                    return p_sym, "crypto", q
            return p_sym, "crypto", None

        if forced_cls == "crypto" or (forced_cls is None and not _is_likely_equity_symbol(up)):
            pair = up if up.endswith(("USDT", "USDC", "BTC", "ETH")) else f"{up}USDT"
            v = engine_adapters.verify_crypto_binance(pair)
            if v:
                return up, "crypto", v

        if forced_cls != "crypto":
            q = engine_adapters.fetch_equity_quote(up, errs)
            if q:
                return up, "equity", q

        resolved_cls = forced_cls or ("equity" if _is_likely_equity_symbol(up) else "crypto")
        return up, resolved_cls, None

    @staticmethod
    def _extract_price_and_currency(
        spot: dict[str, Any] | None,
    ) -> tuple[float | None, str]:
        if not isinstance(spot, dict):
            return None, "USD"
        raw_ccy = str(spot.get("currency") or "USD")
        price_usd = engine_http.to_float(spot.get("price_usd"))
        raw_price = engine_http.to_float(spot.get("price"))
        if raw_price is not None:
            norm_ccy, norm_px = engine_fx.normalize_quote_currency(raw_ccy, raw_price)
            return norm_px, norm_ccy
        if price_usd is not None:
            return price_usd, "USD"
        return None, "USD"

    def _cache_macro_snapshot(self, snapshot: dict[str, Any]) -> None:
        if isinstance(snapshot, dict) and snapshot.get("regime") is not None:
            self._mem_cache_set(MACRO_CACHE_KEY, snapshot, ttl_sec=MACRO_CACHE_TTL_SECONDS)
            self._db_cache_set(
                MACRO_CACHE_KEY,
                snapshot,
                ttl_sec=MACRO_CACHE_TTL_SECONDS,
                tool_name="get_macro_regime",
            )

    def _get_public_macro_best_effort(self) -> dict[str, Any] | None:
        try:
            row = engine_db.get_latest_macro(db_url=self.db_url)
            if isinstance(row, dict) and row.get("regime"):
                return {**row, "_source": "macro_snapshots"}
        except Exception:
            pass

        cached = self._mem_cache_get(MACRO_CACHE_KEY)
        if not (isinstance(cached, dict) and cached.get("regime")):
            cached = self._db_cache_get(MACRO_CACHE_KEY)
            if isinstance(cached, dict) and cached.get("regime"):
                self._mem_cache_set(MACRO_CACHE_KEY, cached, ttl_sec=MACRO_CACHE_TTL_SECONDS)
        if isinstance(cached, dict) and cached.get("regime"):
            return {**cached, "_source": "macro_cache"}

        try:
            live = engine_macro.fetch_live_macro(
                prev_snapshot=None,
                prev_30d_net_liq=None,
                risk_cfg=self.cfg.get("risk"),
                macro_cfg=self.cfg.get("macro"),
                errors=[],
            )
            if isinstance(live, dict) and live.get("regime"):
                self._cache_macro_snapshot(live)
                return {**live, "_source": "live_macro"}
        except Exception:
            pass
        return None

    # ------------------------------------------------------------------
    # 7 Public Tools
    # ------------------------------------------------------------------

    def analyze_asset(
        self,
        symbol_or_id: str,
        asset_class: str | None = None,
        include_valuation: bool = True,
        include_onchain: bool = True,
    ) -> dict[str, Any]:
        """Analyze a public crypto or equity asset without reading private holdings."""
        t0 = time.perf_counter()
        if not (symbol_or_id or "").strip():
            raise ValueError("symbol_or_id must be non-empty")
        if asset_class is not None and asset_class not in ("crypto", "equity"):
            raise ValueError("asset_class must be 'crypto' or 'equity'")

        errs: list[str] = []
        sources: list[str] = []
        profile = self._find_asset_profile(symbol_or_id)
        aid = str(profile["id"]).lower() if profile else _sanitize_asset_id(symbol_or_id)
        sym, resolved_cls, spot = self._fetch_public_spot(
            symbol_or_id, asset_class=asset_class, profile=profile, errors=errs
        )
        if spot and spot.get("source"):
            sources.append(str(spot["source"]))

        price_val, price_ccy = self._extract_price_and_currency(spot)
        thresholds = dict((profile or {}).get("thresholds") or {})
        price_levels = dict(
            (profile or {}).get("price_levels")
            or thresholds.get("price_levels")
            or thresholds.get("price_levels_usd")
            or {}
        )
        nearest_level = engine_debate.compute_nearest_price_level(
            price_val, thresholds, price_levels
        )

        today = dt.datetime.now(dt.timezone.utc).date()
        unlock_cd = (
            engine_rules.compute_unlock_countdown(profile.get("unlock_schedule"), today=today)
            if profile and profile.get("unlock_schedule")
            else None
        )
        earnings_cd = (
            engine_rules.compute_earnings_countdown(profile.get("earnings_schedule"), today=today)
            if profile and profile.get("earnings_schedule")
            else None
        )

        onchain_data: dict[str, Any] | None = None
        avg_gas_gwei: float | None = None
        if include_onchain and resolved_cls == "crypto" and profile:
            onchain_cfg = profile.get("onchain") or {}
            onchain_type = str(onchain_cfg.get("type") or "none").lower()
            chain = str(onchain_cfg.get("chain") or "ethereum").lower()
            if onchain_type in ("evm_erc20", "evm_native"):
                rpc_urls, _ = engine_multichain.resolve_chain_rpc_urls(chain, self.cfg)
                if rpc_urls:
                    blk, gas = engine_adapters.fetch_evm_chain_head(rpc_urls, errs)
                    avg_gas_gwei = gas
                    onchain_data = {
                        "type": onchain_type,
                        "chain": chain,
                        "block_number": blk,
                        "avg_gas_gwei": gas,
                    }
                    if onchain_type == "evm_erc20" and onchain_cfg.get("contract"):
                        supply, watched = engine_adapters.fetch_evm_erc20_state(
                            onchain_cfg["contract"],
                            int(onchain_cfg.get("decimals", 18)),
                            list(onchain_cfg.get("watched_addresses") or []),
                            rpc_urls,
                            errs,
                        )
                        onchain_data["total_supply"] = supply
                        onchain_data["watched_addresses"] = watched
                    sources.append(f"rpc:{chain}")
            elif onchain_type in ("solana", "spl", "sol") or chain == "solana":
                sol_urls, _ = engine_multichain.resolve_chain_rpc_urls("solana", self.cfg)
                if sol_urls:
                    sol_state = engine_multichain.fetch_solana_state(
                        list(onchain_cfg.get("watched_addresses") or []),
                        mint=onchain_cfg.get("mint") or onchain_cfg.get("contract"),
                        rpc_urls=sol_urls,
                        errors=errs,
                    )
                    onchain_data = {"type": "solana", "chain": "solana", **sol_state}
                    sources.append("rpc:solana")

        valuation_data: dict[str, Any] | None = None
        sec_data: dict[str, Any] | None = None
        if include_valuation:
            if resolved_cls == "equity":
                ticker_for_sec = str(
                    ((profile or {}).get("spot") or {}).get("yahoo_symbol")
                    or (profile or {}).get("symbol")
                    or sym
                ).upper()
                if _is_sec_eligible_equity(ticker_for_sec, profile):
                    sec_data = engine_sec.fetch_sec_fundamentals(ticker_for_sec, errors=errs)
                if sec_data:
                    sources.append("sec_edgar")
                    fcf = engine_http.to_float(sec_data.get("fcf"))
                    shares = engine_http.to_float(sec_data.get("shares_outstanding"))
                    net_debt = engine_http.to_float(sec_data.get("net_debt")) or 0.0
                    if fcf is not None and shares is not None and price_val is not None:
                        mcap = price_val * shares
                        valuation_data = {
                            "model": "reverse_dcf",
                            "sec_fundamentals": sec_data,
                            "reverse_dcf": engine_valuation.compute_reverse_dcf(
                                market_cap=mcap,
                                fcf_ttm=fcf,
                                net_debt=net_debt,
                            ),
                        }
                    else:
                        valuation_data = {
                            "model": "sec_fundamentals_only",
                            "sec_fundamentals": sec_data,
                        }
            elif resolved_cls == "crypto" and profile and isinstance(profile.get("tokenomics"), dict):
                tok = profile["tokenomics"]
                fdv = engine_http.to_float(tok.get("fdv_usd"))
                if fdv and fdv > 0:
                    take_rate = float(tok.get("buyback_take_rate_pct", 100.0)) / 100.0
                    take_rate = max(0.0, min(1.0, take_rate))
                    annual_fees = float(tok.get("annual_fees_usd") or 0.0)
                    annual_em = float(tok.get("annual_emissions_usd") or 0.0)
                    valuation_data = {
                        "model": "daay",
                        "daay": engine_valuation.compute_daay(
                            fdv_usd=fdv,
                            annual_fees_usd=annual_fees,
                            take_rate=take_rate,
                            annual_emissions_usd=annual_em,
                        ),
                    }

        alerts: list[dict[str, Any]] = []
        if profile is not None:
            cur_asset: dict[str, Any] = {
                "id": aid,
                "symbol": sym,
                "asset_class": resolved_cls,
                "spot": spot or {},
            }
            if avg_gas_gwei is not None:
                cur_asset["avg_gas_gwei"] = avg_gas_gwei
            alerts = engine_rules.evaluate_deterministic_alerts(
                profile, cur_asset, diffs={}, today=today
            )

        ok = spot is not None or sec_data is not None or onchain_data is not None
        price_summary = (
            f"{price_val:,.4g} {price_ccy}" if price_val is not None else "quote unavailable"
        )
        summary = f"{sym} ({resolved_cls}): {price_summary}"
        if alerts:
            summary += f", {len(alerts)} active alert(s)"

        return self._wrap_envelope(
            ok=ok,
            summary=summary,
            data={
                "asset_id": aid,
                "symbol": sym,
                "name": (profile or {}).get("name") or (spot or {}).get("short_name") or sym,
                "asset_class": resolved_cls,
                "archetype": (profile or {}).get("archetype"),
                "spot": spot,
                "price": price_val,
                "currency": price_ccy,
                "nearest_price_level": nearest_level,
                "unlock_countdown": unlock_cd,
                "earnings_countdown": earnings_cd,
                "alerts": alerts,
                "valuation": valuation_data,
                "onchain": onchain_data,
                "errors": errs,
            },
            started_perf=t0,
            cached=False,
            sources=sources,
        )

    def get_macro_regime(self, include_history_days: int = 0) -> dict[str, Any]:
        """Fetch live macro liquidity/rates and classify the active macro regime."""
        t0 = time.perf_counter()
        days = int(include_history_days)
        if days < 0:
            raise ValueError("include_history_days must be >= 0")

        db_errs: list[str] = []
        live_errs: list[str] = []
        prev_30d_net_liq: float | None = None
        try:
            hist_30 = engine_db.get_macro_history(days=35, db_url=self.db_url)
            if hist_30:
                prev_30d_net_liq = engine_http.to_float(hist_30[-1].get("net_liquidity_usd"))
        except Exception as exc:
            db_errs.append(f"macro history read failed: {exc}")
            prev_30d_net_liq = None
        live = engine_macro.fetch_live_macro(
            prev_snapshot=None,
            prev_30d_net_liq=prev_30d_net_liq,
            risk_cfg=self.cfg.get("risk"),
            macro_cfg=self.cfg.get("macro"),
            errors=live_errs,
        )
        if isinstance(live, dict) and live.get("regime") is not None:
            self._cache_macro_snapshot(live)

        history: list[dict[str, Any]] | None = None
        if days > 0:
            try:
                history = engine_db.get_macro_history(days=days, db_url=self.db_url)
            except Exception as exc:
                db_errs.append(f"macro history read failed: {exc}")
                history = []

        data = dict(live)
        if history is not None:
            data["history"] = history
        existing = list(data.get("errors") or []) if isinstance(data.get("errors"), list) else []
        combined_errs = list(dict.fromkeys(db_errs + existing))
        if combined_errs:
            data["errors"] = combined_errs

        sources: list[str] = []
        if live.get("soma_usd") is not None:
            sources.append("nyfed_soma")
        if live.get("tga_usd") is not None:
            sources.append("treasury_fiscaldata")
        if live.get("rrp_usd") is not None:
            sources.append("nyfed_rrp")
        if any(live.get(k) is not None for k in ("us2y_pct", "us10y_pct", "move_index", "dxy")):
            sources.append("yahoo_finance")

        has_signal = bool(sources) or live.get("regime") is not None
        summary = (
            f"Macro regime: {live.get('regime')} ({live.get('regime_multiplier')}x)"
        )
        return self._wrap_envelope(
            ok=has_signal,
            summary=summary,
            data=data,
            started_perf=t0,
            cached=False,
            sources=sources,
        )

    def evaluate_position_sizing(
        self,
        symbol_or_id: str,
        win_prob: float,
        upside: float,
        downside: float,
        current_weight_pct: float | None = None,
        fdv: float | None = None,
        annual_fees: float | None = None,
        take_rate: float | None = None,
        annual_emissions: float | None = None,
    ) -> dict[str, Any]:
        """Compute regime-adjusted fractional Kelly sizing (and optional DAAY) without private holdings."""
        t0 = time.perf_counter()
        if not (symbol_or_id or "").strip():
            raise ValueError("symbol_or_id must be non-empty")

        aid = _sanitize_asset_id(symbol_or_id)
        profile = self._find_asset_profile(symbol_or_id)
        asset_class = (
            str(profile.get("asset_class") or "crypto").lower()
            if profile
            else ("equity" if _is_likely_equity_symbol(symbol_or_id) else "crypto")
        )

        macro_row = self._get_public_macro_best_effort()
        macro_regime = (macro_row or {}).get("regime")
        if not macro_regime:
            raise ValueError("Macro regime unavailable; refusing to assume Neutral")
        macro_source = (macro_row or {}).get("_source")
        sources = [str(macro_source or "macro_snapshots")] if macro_row else []

        sizing = engine_portfolio.compute_kelly_sizing(
            win_prob=float(win_prob),
            upside_multiple=float(upside),
            downside_loss_frac=float(downside),
            asset_class=asset_class,
            asset_id=aid,
            macro_regime=macro_regime,
            current_weight_pct=float(current_weight_pct if current_weight_pct is not None else 0.0),
            risk_cfg=self.cfg.get("risk"),
            weights_only=True,
            asset_profiles=[profile] if profile else None,
        )

        daay_res: dict[str, Any] | None = None
        tok = (profile or {}).get("tokenomics") or {}
        eff_fdv = fdv if fdv is not None else engine_http.to_float(tok.get("fdv_usd"))
        if any(v is not None for v in (fdv, annual_fees, take_rate, annual_emissions)):
            if eff_fdv is None:
                raise ValueError("fdv is required to compute tokenomics DAAY")
            eff_take_rate = (
                float(take_rate)
                if take_rate is not None
                else float(tok.get("buyback_take_rate_pct", 100.0)) / 100.0
            )
            daay_res = engine_valuation.compute_daay(
                fdv_usd=float(eff_fdv),
                annual_fees_usd=float(annual_fees or 0.0),
                take_rate=eff_take_rate,
                annual_emissions_usd=float(annual_emissions or 0.0),
            )

        data = dict(sizing)
        if daay_res is not None:
            data["tokenomics_daay"] = daay_res

        summary = (
            f"{aid.upper()} sizing: recommend {sizing['recommended_weight_pct']:.2f}% "
            f"({sizing['action']}, regime={sizing['regime']})"
        )
        return self._wrap_envelope(
            ok=True,
            summary=summary,
            data=data,
            started_perf=t0,
            cached=False,
            sources=sources,
        )

    def compare_assets(
        self,
        base: str,
        quote: str,
        low: float | None = None,
        high: float | None = None,
    ) -> dict[str, Any]:
        """Compute cross-asset live price ratio and threshold status."""
        t0 = time.perf_counter()
        if not (base or "").strip() or not (quote or "").strip():
            raise ValueError("base and quote must be non-empty strings")

        errs: list[str] = []
        base_prof = self._find_asset_profile(base)
        quote_prof = self._find_asset_profile(quote)
        b_sym, b_cls, b_spot = self._fetch_public_spot(base, profile=base_prof, errors=errs)
        q_sym, q_cls, q_spot = self._fetch_public_spot(quote, profile=quote_prof, errors=errs)

        b_px, b_ccy = self._extract_price_and_currency(b_spot)
        q_px, q_ccy = self._extract_price_and_currency(q_spot)

        sources: list[str] = []
        for sp in (b_spot, q_spot):
            if isinstance(sp, dict) and sp.get("source"):
                sources.append(str(sp["source"]))

        if b_px is None or q_px is None or b_px <= 0 or q_px <= 0:
            return self._wrap_envelope(
                ok=False,
                summary=f"Could not resolve live quotes for {b_sym}/{q_sym}",
                data={
                    "pair": f"{b_sym}/{q_sym}",
                    "base": {"symbol": b_sym, "asset_class": b_cls, "price": b_px, "currency": b_ccy},
                    "quote": {"symbol": q_sym, "asset_class": q_cls, "price": q_px, "currency": q_ccy},
                    "errors": errs,
                },
                started_perf=t0,
                cached=False,
                sources=sources,
            )

        ratio_res = engine_valuation.compute_asset_ratio(
            b_sym,
            b_px,
            q_sym,
            q_px,
            threshold_low=low,
            threshold_high=high,
        )
        data = {
            **ratio_res,
            "base_asset_class": b_cls,
            "base_currency": b_ccy,
            "quote_asset_class": q_cls,
            "quote_currency": q_ccy,
            "errors": errs,
        }
        summary = f"{ratio_res['pair']} = {ratio_res['ratio']:.6g} [{ratio_res['status']}]"
        return self._wrap_envelope(
            ok=True,
            summary=summary,
            data=data,
            started_perf=t0,
            cached=False,
            sources=sources,
        )

    def red_team_thesis(
        self,
        symbol_or_id: str,
        thesis_summary: str | None = None,
        invalidation: str | None = None,
        focus: str | None = None,
        use_cache: bool = True,
        manual_fallback: bool = True,
        progress_cb: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Run holdings-free adversarial thesis debate with caching, DLP, and eval telemetry."""
        t0 = time.perf_counter()
        if not (symbol_or_id or "").strip():
            raise ValueError("symbol_or_id must be non-empty")

        errs: list[str] = []
        sources: list[str] = []
        profile = self._find_asset_profile(symbol_or_id)
        aid = str(profile["id"]).lower() if profile else _sanitize_asset_id(symbol_or_id)
        sym, resolved_cls, spot = self._fetch_public_spot(
            symbol_or_id, profile=profile, errors=errs
        )
        if spot and spot.get("source"):
            sources.append(str(spot["source"]))

        asset_cfg = (
            copy.deepcopy(profile)
            if profile is not None
            else {
                "id": aid,
                "symbol": sym,
                "name": sym,
                "asset_class": resolved_cls,
            }
        )
        live_data: dict[str, Any] = {
            "id": aid,
            "symbol": sym,
            "asset_class": resolved_cls,
            "spot": spot or {},
        }
        today = dt.datetime.now(dt.timezone.utc).date()
        if profile and profile.get("unlock_schedule"):
            live_data["unlock_countdown"] = engine_rules.compute_unlock_countdown(
                profile.get("unlock_schedule"), today=today
            )
        if profile and profile.get("earnings_schedule"):
            live_data["earnings_countdown"] = engine_rules.compute_earnings_countdown(
                profile.get("earnings_schedule"), today=today
            )

        sec_data: dict[str, Any] | None = None
        if resolved_cls == "equity":
            ticker_for_sec = str(
                (asset_cfg.get("spot") or {}).get("yahoo_symbol")
                or asset_cfg.get("symbol")
                or sym
            ).upper()
            if _is_sec_eligible_equity(ticker_for_sec, profile):
                try:
                    sec_data = engine_sec.fetch_sec_fundamentals(ticker_for_sec, errors=errs)
                except ValueError as exc:
                    errs.append(f"sec_edgar skipped: {exc}")
                    sec_data = None
                except Exception:
                    sec_data = None
                if sec_data:
                    sources.append("sec_edgar")

        macro_data = self._get_public_macro_best_effort()
        if macro_data:
            sources.append(str(macro_data.get("_source") or "macro_snapshots"))

        # Privacy invariant: NEVER read private Postgres holdings or private thesis_notes.
        thesis_data: dict[str, Any] | None = None
        if thesis_summary is not None or invalidation is not None:
            thesis_data = {
                "status": "request_supplied",
                "summary": thesis_summary,
                "invalidation": invalidation,
                "notes": [],
            }

        vault = engine_debate.build_context_vault(
            asset_cfg,
            live_data=live_data,
            thesis_data=thesis_data,
            macro_data=macro_data,
            sec_data=sec_data,
        )
        context_hash = vault["context_hash"]

        if progress_cb is not None:
            progress_cb("context_ready", {"asset_id": aid, "context_hash": context_hash})

        focus_norm = (focus or "").strip()
        focus_sha12 = hashlib.sha256(focus_norm.encode("utf-8")).hexdigest()[:12]
        cache_key = f"debate:{aid}:{context_hash}:{focus_sha12}"

        if use_cache:
            cached_payload = self._db_cache_get(cache_key)
            if cached_payload is None:
                cached_payload = self._mem_cache_get(cache_key)
            if isinstance(cached_payload, dict) and cached_payload:
                if progress_cb is not None:
                    progress_cb(
                        "completed",
                        {
                            "asset_id": aid,
                            "context_hash": context_hash,
                            "cached": True,
                            "verdict": cached_payload.get("verdict"),
                        },
                    )
                cached_verdict = cached_payload.get("verdict") or cached_payload.get("mode") or "cached"
                return self._wrap_envelope(
                    ok=True,
                    summary=f"{sym} debate (cached): {cached_verdict}",
                    data=cached_payload,
                    started_perf=t0,
                    cached=True,
                    sources=sources + ["research_cache"],
                )

        if progress_cb is not None:
            progress_cb("debate_running", {"asset_id": aid, "context_hash": context_hash})

        compliance_cfg = self.cfg.get("compliance") or {}
        dlp_enabled = bool(compliance_cfg.get("dlp_enabled", True))
        # Public API NEVER bypasses DLP (ack_dlp is strictly False).
        res = engine_debate.run_adversarial_debate(
            vault,
            focus=focus,
            force_manual=False,
            restricted_list=list(compliance_cfg.get("restricted_tickers") or []),
            dlp_enabled=dlp_enabled,
            ack_dlp=False,
            block_patterns=list(compliance_cfg.get("block_patterns") or []),
            allow_local_dlp_bypass=False,
        )

        # Best-effort audit logging for LLM, blocked, or fallback outcomes.
        llm_audit = res.get("llm_audit")
        if isinstance(llm_audit, dict) and (
            res.get("mode") == "llm"
            or res.get("status") == "dlp_blocked"
            or res.get("fallback_from")
        ):
            try:
                audit_id = engine_db.save_llm_audit_log(
                    dlp_status=str(llm_audit.get("dlp_status") or res.get("dlp_status") or "clear"),
                    status=str(llm_audit.get("status") or res.get("status") or "ok"),
                    book_id="default",
                    actor_id=llm_audit.get("actor_id") or "service",
                    asset_id=aid,
                    provider=llm_audit.get("provider"),
                    model=llm_audit.get("model"),
                    endpoint=llm_audit.get("endpoint"),
                    prompt_sha256=llm_audit.get("prompt_sha256"),
                    response_sha256=llm_audit.get("response_sha256"),
                    dlp_findings=llm_audit.get("dlp_findings") or [],
                    meta={"context_hash": context_hash, "focus": focus},
                    db_url=self.db_url,
                )
                res["llm_audit_id"] = audit_id
            except Exception:
                pass

        if res.get("status") == "dlp_blocked":
            if progress_cb is not None:
                progress_cb(
                    "completed",
                    {"asset_id": aid, "context_hash": context_hash, "status": "dlp_blocked"},
                )
            return self._wrap_envelope(
                ok=False,
                summary=f"DLP blocked external LLM egress for {sym}",
                data={
                    "status": "dlp_blocked",
                    "dlp_status": res.get("dlp_status") or "blocked",
                    "dlp_findings": res.get("dlp_findings") or [],
                    "context_hash": context_hash,
                    "error": res.get("error"),
                },
                started_perf=t0,
                cached=False,
                sources=sources,
            )

        parse_failed = res.get("status") == "parse_error" or (
            res.get("mode") == "llm" and not res.get("verdict")
        )
        if parse_failed:
            if progress_cb is not None:
                progress_cb(
                    "completed",
                    {"asset_id": aid, "context_hash": context_hash, "status": "parse_error"},
                )
            return self._wrap_envelope(
                ok=False,
                summary=f"Judge parse failed for {sym}; no verdict saved",
                data={
                    "status": "parse_error",
                    "mode": res.get("mode"),
                    "verdict": None,
                    "context_hash": context_hash,
                    "bull_case": res.get("bull_case"),
                    "bear_case": res.get("bear_case"),
                    "judge_raw": res.get("judge_raw"),
                    "error": res.get("error") or "Judge output could not be parsed into a verdict",
                    "dlp_status": res.get("dlp_status"),
                },
                started_perf=t0,
                cached=False,
                sources=sources,
            )

        if res.get("mode") == "manual" and not manual_fallback:
            if progress_cb is not None:
                progress_cb(
                    "completed",
                    {"asset_id": aid, "context_hash": context_hash, "status": "llm_unavailable"},
                )
            return self._wrap_envelope(
                ok=False,
                summary=f"LLM unavailable for {sym} and manual_fallback=False",
                data={
                    "status": "llm_unavailable",
                    "mode": "manual",
                    "context_hash": context_hash,
                    "error": res.get("error") or "No LLM provider configured",
                },
                started_perf=t0,
                cached=False,
                sources=sources,
            )

        # Eval baseline telemetry capture
        entry_price, entry_currency = self._extract_price_and_currency(spot)
        benchmark_symbol = "SPY" if resolved_cls == "equity" else "BTC"
        benchmark_entry_price: float | None = None
        if aid == benchmark_symbol.lower():
            benchmark_entry_price = entry_price
        else:
            try:
                bm_prof = self._find_asset_profile(benchmark_symbol)
                _bm_sym, _bm_cls, bm_spot = self._fetch_public_spot(
                    benchmark_symbol,
                    asset_class="equity" if benchmark_symbol == "SPY" else "crypto",
                    profile=bm_prof,
                    errors=errs,
                )
                benchmark_entry_price, _ = self._extract_price_and_currency(bm_spot)
            except Exception:
                benchmark_entry_price = None

        macro_regime = str((macro_data or {}).get("regime") or "unavailable")
        eval_telemetry = {
            "entry_price": entry_price,
            "entry_currency": entry_currency,
            "benchmark_symbol": benchmark_symbol,
            "benchmark_entry_price": benchmark_entry_price,
            "macro_regime": macro_regime,
        }

        payload = dict(res)
        payload["eval_telemetry"] = eval_telemetry
        payload["asset_id"] = aid
        payload["symbol"] = sym

        if res.get("mode") == "llm":
            if res.get("provider"):
                sources.append(f"llm:{res['provider']}")
            # Persist debate + eval telemetry best-effort
            save_fn = getattr(engine_db, "save_debate", None)
            if callable(save_fn):
                try:
                    saved = _call_with_supported_kwargs(
                        save_fn,
                        {
                            "asset_id": aid,
                            "mode": f"llm:{res.get('provider')}",
                            "focus": focus,
                            "bull_case": res.get("bull_case") or "",
                            "bear_case": res.get("bear_case") or "",
                            "verdict": res.get("verdict") or "",
                            "confidence_pct": res.get("confidence_pct"),
                            "context_hash": context_hash,
                            "raw_json": payload,
                            "book_id": "default",
                            "compliance_status": res.get("dlp_status"),
                            "entry_price": entry_price,
                            "entry_currency": entry_currency,
                            "benchmark_symbol": benchmark_symbol,
                            "benchmark_entry_price": benchmark_entry_price,
                            "macro_regime": macro_regime,
                            "db_url": self.db_url,
                        },
                    )
                    if isinstance(saved, dict) and saved.get("id") is not None:
                        payload["saved_id"] = saved["id"]
                except Exception:
                    pass

            if use_cache:
                self._mem_cache_set(cache_key, payload, ttl_sec=DEBATE_CACHE_TTL_SECONDS)
                self._db_cache_set(cache_key, payload, ttl_sec=DEBATE_CACHE_TTL_SECONDS)

        if progress_cb is not None:
            progress_cb(
                "completed",
                {
                    "asset_id": aid,
                    "context_hash": context_hash,
                    "cached": False,
                    "mode": payload.get("mode"),
                    "verdict": payload.get("verdict"),
                },
            )

        if payload.get("mode") == "llm":
            conf = payload.get("confidence_pct")
            conf_str = f" ({conf}%)" if conf is not None else ""
            summary = f"{sym} debate: {payload.get('verdict')}{conf_str}"
        else:
            summary = f"{sym} debate returned manual prompt (context_hash={context_hash})"

        return self._wrap_envelope(
            ok=True,
            summary=summary,
            data=payload,
            started_perf=t0,
            cached=False,
            sources=sources,
        )

    def get_fx_rates(
        self,
        base_currency: str = "USD",
        currencies: list[str] | None = None,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """Return FX rates normalized to base_currency from cache or live sources."""
        t0 = time.perf_counter()
        base_ccy, _ = engine_fx.normalize_quote_currency(base_currency or "USD")
        norm_ccys: list[str] | None = None
        if currencies is not None:
            seen: set[str] = set()
            norm_ccys = []
            for item in currencies:
                if not str(item).strip():
                    continue
                ccy, _ = engine_fx.normalize_quote_currency(str(item))
                if ccy not in seen:
                    seen.add(ccy)
                    norm_ccys.append(ccy)

        cache_key = f"fx:{base_ccy}"
        cache_errors: list[str] = []
        if not refresh:
            cached_map: dict[str, dict[str, Any]] | None = None
            try:
                db_rates = engine_db.get_latest_fx_rates(base_currency=base_ccy, db_url=self.db_url)
                if db_rates:
                    cached_map = db_rates
            except Exception as exc:
                cache_errors.append(f"FX cache read failed: {exc}")
                cached_map = None

            if cached_map is None:
                mem_entry = self._mem_cache_get(cache_key)
                if isinstance(mem_entry, dict):
                    cached_map = mem_entry.get("rates_map")

            if isinstance(cached_map, dict) and cached_map:
                if norm_ccys is None or all(
                    (c == base_ccy or c in cached_map) for c in norm_ccys
                ):
                    rows: list[dict[str, Any]] = []
                    if norm_ccys is not None:
                        for c in norm_ccys:
                            if c == base_ccy and c not in cached_map:
                                rows.append(
                                    {
                                        "base_currency": base_ccy,
                                        "quote_currency": base_ccy,
                                        "rate_to_base": 1.0,
                                        "source": "identity",
                                    }
                                )
                            elif c in cached_map:
                                rows.append(cached_map[c])
                    else:
                        rows = list(cached_map.values())
                    return self._wrap_envelope(
                        ok=True,
                        summary=f"FX rates for base {base_ccy} ({len(rows)} cached)",
                        data={
                            "ok": True,
                            "base_currency": base_ccy,
                            "source": "cache",
                            "rates": rows,
                            "errors": [],
                        },
                        started_perf=t0,
                        cached=True,
                        sources=["fx_cache"],
                    )

        allow_unofficial = bool((self.cfg.get("data") or {}).get("allow_unofficial_sources", True))
        live = engine_fx.fetch_fx_rates(
            base_currency=base_ccy,
            currencies=norm_ccys,
            allow_unofficial=allow_unofficial,
        )
        if cache_errors:
            live_errors = list(live.get("errors") or [])
            live = dict(live)
            live["errors"] = cache_errors + live_errors
        rows = live.get("rates") or []
        if rows:
            rates_map = {str(r["quote_currency"]).upper(): r for r in rows if r.get("quote_currency")}
            self._mem_cache_set(cache_key, {"rates_map": rates_map}, ttl_sec=3600)
            try:
                engine_db.upsert_fx_rates(rows, db_url=self.db_url)
            except Exception as exc:
                live = dict(live)
                live_errors = list(live.get("errors") or [])
                live_errors.append(f"FX cache write failed: {exc}")
                live["errors"] = live_errors

        return self._wrap_envelope(
            ok=bool(live.get("ok")),
            summary=f"FX rates for base {base_ccy}: {len(rows)} rate(s) via {live.get('source')}",
            data=live,
            started_perf=t0,
            cached=False,
            sources=[str(live.get("source") or "fx")],
        )

    def get_watchlist_catalysts(
        self,
        days: int = 45,
        asset_class: str | None = None,
    ) -> dict[str, Any]:
        """Return upcoming macro, unlock, and earnings catalysts within the lookahead window."""
        t0 = time.perf_counter()
        horizon = int(days)
        if horizon < 0:
            raise ValueError("days must be >= 0")
        if asset_class is not None and asset_class not in ("crypto", "equity"):
            raise ValueError("asset_class must be 'crypto' or 'equity'")

        today = dt.datetime.now(dt.timezone.utc).date()
        catalysts: list[dict[str, Any]] = []

        if asset_class is None:
            for ev in (self.cfg.get("macro") or {}).get("upcoming_events") or []:
                ds = str(ev.get("date") or "")
                try:
                    d = dt.date.fromisoformat(ds)
                except ValueError:
                    continue
                delta_days = (d - today).days
                if 0 <= delta_days <= horizon:
                    catalysts.append(
                        {
                            "date": d.isoformat(),
                            "days_remaining": delta_days,
                            "type": "MACRO",
                            "asset_id": None,
                            "symbol": "US",
                            "asset_class": "macro",
                            "description": f"{ev.get('name')} ({ev.get('time_et', '')} ET)".strip(),
                        }
                    )

        for p in engine_adapters.load_assets(self.assets_dir):
            p_cls = str(p.get("asset_class") or "crypto").lower()
            if asset_class is not None and p_cls != asset_class:
                continue
            aid = str(p.get("id") or "").lower()
            sym = str(p.get("symbol") or aid).upper()

            us = p.get("unlock_schedule") or {}
            for ds in us.get("dates") or []:
                try:
                    d = dt.date.fromisoformat(str(ds))
                except ValueError:
                    continue
                delta_days = (d - today).days
                if 0 <= delta_days <= horizon:
                    amt = us.get("amount")
                    desc = f"Token unlock ({amt:,.0f} {sym})" if amt else "Token unlock"
                    catalysts.append(
                        {
                            "date": d.isoformat(),
                            "days_remaining": delta_days,
                            "type": "UNLOCK",
                            "asset_id": aid,
                            "symbol": sym,
                            "asset_class": p_cls,
                            "description": desc,
                        }
                    )

            es = p.get("earnings_schedule") or {}
            for ds in es.get("dates") or []:
                try:
                    d = dt.date.fromisoformat(str(ds))
                except ValueError:
                    continue
                delta_days = (d - today).days
                if 0 <= delta_days <= horizon:
                    catalysts.append(
                        {
                            "date": d.isoformat(),
                            "days_remaining": delta_days,
                            "type": "EARN",
                            "asset_id": aid,
                            "symbol": sym,
                            "asset_class": p_cls,
                            "description": "Scheduled earnings release",
                        }
                    )

        catalysts.sort(key=lambda item: (item["date"], item["type"], item["symbol"]))
        return self._wrap_envelope(
            ok=True,
            summary=f"Found {len(catalysts)} catalyst(s) in next {horizon} days",
            data={
                "as_of_date": today.isoformat(),
                "days": horizon,
                "asset_class": asset_class,
                "count": len(catalysts),
                "catalysts": catalysts,
            },
            started_perf=t0,
            cached=False,
            sources=["config", "assets"],
        )

    def get_public_eval_scorecard(self) -> dict[str, Any]:
        """Return public online evaluation scorecard without any private portfolio data."""
        t0 = time.perf_counter()
        outcomes: list[dict[str, Any]] = []
        eval_runs: list[dict[str, Any]] = []
        sources: list[str] = []

        list_outcomes_fn = getattr(engine_db, "list_debate_outcomes", None)
        if callable(list_outcomes_fn):
            try:
                rows = _call_with_supported_kwargs(
                    list_outcomes_fn,
                    {"limit": 500, "db_url": self.db_url},
                )
                if isinstance(rows, list):
                    outcomes = [r for r in rows if isinstance(r, dict)]
                    sources.append("postgres")
            except Exception as exc:
                return self._wrap_envelope(
                    ok=False,
                    summary=f"Scorecard debate outcomes read failed: {exc}",
                    data={"error": str(exc), "total_tracked_debates": 0},
                    started_perf=t0,
                    cached=False,
                    sources=sources,
                )

        list_runs_fn = getattr(engine_db, "list_eval_runs", None)
        if callable(list_runs_fn):
            try:
                rows = _call_with_supported_kwargs(
                    list_runs_fn,
                    {"limit": 100, "db_url": self.db_url},
                )
                if isinstance(rows, list):
                    eval_runs = [r for r in rows if isinstance(r, dict)]
                    if "postgres" not in sources:
                        sources.append("postgres")
            except Exception as exc:
                return self._wrap_envelope(
                    ok=False,
                    summary=f"Scorecard eval_runs read failed: {exc}",
                    data={"error": str(exc), "total_tracked_debates": 0},
                    started_perf=t0,
                    cached=False,
                    sources=sources,
                )

        engine_evals = _load_evals_module()
        compute_fn = (
            getattr(engine_evals, "compute_online_scorecard", None)
            if engine_evals is not None
            else None
        )
        if callable(compute_fn):
            try:
                raw_scorecard = _call_with_supported_kwargs(
                    compute_fn,
                    {"outcomes": outcomes, "eval_runs": eval_runs},
                )
            except TypeError:
                raw_scorecard = compute_fn(outcomes, eval_runs=eval_runs)
        else:
            raw_scorecard = {
                "total_tracked_debates": len(outcomes),
                "scored_30d_count": 0,
                "scored_90d_count": 0,
                "hit_rate_30d": None,
                "hit_rate_90d": None,
                "avg_excess_return_30d": None,
                "avg_excess_return_90d": None,
                "by_verdict": {},
                "by_regime": {},
                "recent_eval_runs": eval_runs[:10],
            }

        scorecard = _sanitize_public_scorecard(
            raw_scorecard if isinstance(raw_scorecard, dict) else {}
        )
        total_tracked = int(scorecard.get("total_tracked_debates") or 0)
        scored_30d = int(scorecard.get("scored_30d_count") or 0)
        hit_rate_30d = scorecard.get("hit_rate_30d")
        if total_tracked == 0 and not eval_runs:
            summary = "No evaluation runs recorded yet."
        else:
            hr_part = (
                f", 30d hit_rate={hit_rate_30d:.1%}"
                if isinstance(hit_rate_30d, (int, float))
                else ""
            )
            summary = (
                f"Public eval scorecard: {total_tracked} tracked debate(s), "
                f"{scored_30d} scored (30d){hr_part}"
            )

        return self._wrap_envelope(
            ok=True,
            summary=summary,
            data=scorecard,
            started_perf=t0,
            cached=False,
            sources=sources,
        )

    # ------------------------------------------------------------------
    # 3 Owner-Only Private Tools
    # ------------------------------------------------------------------

    def _collect_live_spots_for_positions(
        self, positions: list[dict[str, Any]]
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
        profiles = engine_adapters.discover_assets(self.assets_dir)
        prof_by_id = {str(p["id"]).lower(): p for p in profiles}
        needed_ids = {
            str(p["asset_id"]).lower()
            for p in positions
            if not (
                str(p["asset_id"]).lower() == "cash"
                or str(p["asset_id"]).lower().startswith("cash:")
            )
        }
        spot_targets = [prof_by_id[aid] for aid in needed_ids if aid in prof_by_id]
        errs: list[str] = []
        spot = engine_adapters.fetch_spot_prices(spot_targets, errs) if spot_targets else {}
        for aid in needed_ids:
            if aid not in spot:
                _sym, _cls, q = self._fetch_public_spot(aid, errors=errs)
                if q:
                    spot[aid] = q
        return spot, profiles, errs

    def get_portfolio_state(
        self,
        book_id: str = "default",
        base_currency: str | None = None,
        weights_only: bool = True,
        include_rebalance: bool = False,
    ) -> dict[str, Any]:
        """Owner-only: inspect portfolio valuation (defaults to weights_only=True)."""
        t0 = time.perf_counter()
        eff_book = (
            book_id
            or (self.cfg.get("portfolio") or {}).get("default_book")
            or "default"
        ).strip() or "default"
        raw_base = (
            base_currency
            or (self.cfg.get("portfolio") or {}).get("base_currency")
            or "USD"
        )
        base_ccy, _ = engine_fx.normalize_quote_currency(str(raw_base))

        positions = engine_db.list_positions(
            include_zero=False, book_id=eff_book, db_url=self.db_url
        )
        errs: list[str] = []
        if positions:
            spot, profiles, errs = self._collect_live_spots_for_positions(positions)
        else:
            spot, profiles = {}, engine_adapters.discover_assets(self.assets_dir)

        fx_rates: dict[str, dict[str, Any]] = {}
        try:
            fx_rates = engine_db.get_latest_fx_rates(base_currency=base_ccy, db_url=self.db_url) or {}
        except Exception as exc:
            errs.append(f"FX cache read failed: {exc}")
            fx_rates = {}

        macro_row = self._get_public_macro_best_effort()
        val = engine_portfolio.compute_portfolio_valuation(
            positions,
            spot_prices=spot,
            asset_profiles=profiles,
            macro_regime=macro_row,
            risk_cfg=self.cfg.get("risk"),
            base_currency=base_ccy,
            fx_rates=fx_rates or None,
        )

        sources = ["postgres"]
        if spot:
            sources.append("spot_prices")

        if weights_only:
            safe_data = {
                "book_id": eff_book,
                "base_currency": val["base_currency"],
                "weights_only_mode": True,
                "macro_regime": val["macro_regime"],
                "regime_multiplier": val["regime_multiplier"],
                "core_and_cash_pct": round(val["core_and_cash_pct"], 2),
                "tiers": {
                    k: {"weight_pct": round(v["weight_pct"], 2)}
                    for k, v in val["tiers"].items()
                },
                "weights_only": val["weights_only"],
                "guardrail_breaches": val["guardrail_breaches"],
                "fx_complete": val.get("fx_complete", True),
                "missing_fx_currencies": val.get("missing_fx_currencies") or [],
                "errors": errs,
            }
            fx_ok = bool(val.get("fx_complete", True))
            missing = ", ".join(val.get("missing_fx_currencies") or [])
            return self._wrap_envelope(
                ok=fx_ok,
                summary=(
                    f"Portfolio [{eff_book}] weights_only: "
                    f"{len(val['weights_only'])} position(s), regime={val['macro_regime']}"
                    + ("" if fx_ok else f"; FX incomplete ({missing})")
                ),
                data=safe_data,
                started_perf=t0,
                cached=False,
                sources=sources,
            )

        full_data = dict(val)
        full_data["book_id"] = eff_book
        full_data["weights_only_mode"] = False
        full_data["include_rebalance"] = bool(include_rebalance)
        full_data["errors"] = errs
        fx_ok = bool(val.get("fx_complete", True))
        missing = ", ".join(val.get("missing_fx_currencies") or [])
        return self._wrap_envelope(
            ok=fx_ok,
            summary=(
                f"Portfolio [{eff_book}, {base_ccy}]: NAV={val['total_nav_base']:,.2f}, "
                f"{len(val['positions'])} position(s)"
                + ("" if fx_ok else f"; FX incomplete ({missing})")
            ),
            data=full_data,
            started_perf=t0,
            cached=False,
            sources=sources,
        )

    def record_trade_execution(
        self,
        side: str,
        qty_or_amount: float,
        symbol_or_id: str | None = None,
        price: float | None = None,
        currency: str = "USD",
        fee: float = 0.0,
        book_id: str = "default",
        strict_cash: bool = False,
        no_settle_cash: bool = False,
        tier: str | None = None,
        target_weight_pct: float | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Owner-only: record a trade or cashflow in the PostgreSQL ledger."""
        t0 = time.perf_counter()
        norm_side = (side or "").strip().lower()
        if norm_side not in ("buy", "sell", "deposit", "withdraw"):
            raise ValueError(f"Invalid side {side!r}; expected buy|sell|deposit|withdraw")

        eff_book = (book_id or "default").strip() or "default"
        base_ccy, _ = engine_fx.normalize_quote_currency(
            str((self.cfg.get("portfolio") or {}).get("base_currency") or "USD")
        )
        trade_ccy, _ = engine_fx.normalize_quote_currency(currency or "USD")

        if eff_book != "default":
            engine_db.ensure_book(eff_book, base_currency=base_ccy, db_url=self.db_url)

        fx_rate_to_base = 1.0
        fx_warnings: list[str] = []
        if trade_ccy != base_ccy:
            cached_fx: dict[str, Any] = {}
            try:
                cached_fx = engine_db.get_latest_fx_rates(
                    base_currency=base_ccy, db_url=self.db_url
                ) or {}
            except Exception as exc:
                fx_warnings.append(f"FX cache read failed: {exc}")
                cached_fx = {}
            fx_rate_to_base = engine_fx.require_fx_rate_to_base(
                trade_ccy,
                base_currency=base_ccy,
                cached_rates=cached_fx,
                allow_live=True,
            )

        if norm_side in ("deposit", "withdraw"):
            raw_asset = (symbol_or_id or "").strip()
            target_asset = None if raw_asset.lower() in ("", "cash") else _sanitize_asset_id(raw_asset)
            eff_cash_id = target_asset or engine_db.cash_asset_id_for_currency(trade_ccy)
            res = engine_db.record_trade(
                asset_id=target_asset,
                side=norm_side,
                qty=float(qty_or_amount),
                price=float(price) if price is not None else 1.0,
                currency=trade_ccy,
                fee=float(fee or 0.0),
                note=note or "",
                tier=tier or ("cash" if eff_cash_id.startswith("cash") else None),
                target_weight_pct=target_weight_pct,
                book_id=eff_book,
                fx_rate_to_base=fx_rate_to_base,
                settle_cash=False,
                source="service",
                db_url=self.db_url,
            )
        else:
            if not (symbol_or_id or "").strip():
                raise ValueError(f"symbol_or_id is required for {norm_side}")
            aid = _sanitize_asset_id(symbol_or_id)
            res = engine_db.record_trade(
                asset_id=aid,
                side=norm_side,
                qty=float(qty_or_amount),
                price=price,
                currency=trade_ccy,
                fee=float(fee or 0.0),
                note=note or "",
                tier=tier,
                target_weight_pct=target_weight_pct,
                book_id=eff_book,
                fx_rate_to_base=fx_rate_to_base,
                settle_cash=not bool(no_settle_cash),
                strict_cash=bool(strict_cash),
                source="service",
                db_url=self.db_url,
            )

        tr = res.get("trade") or {}
        summary = (
            f"Recorded {norm_side.upper()} {tr.get('qty', qty_or_amount)} "
            f"{str(tr.get('asset_id') or symbol_or_id or 'cash').upper()} [{eff_book}]"
        )
        data = dict(res)
        if fx_warnings:
            data["warnings"] = fx_warnings
        return self._wrap_envelope(
            ok=True,
            summary=summary,
            data=data,
            started_perf=t0,
            cached=False,
            sources=["postgres"],
        )

    def manage_research_thesis(
        self,
        action: str,
        symbol_or_id: str | None = None,
        book_id: str = "default",
        summary: str | None = None,
        invalidation: str | None = None,
        note_text: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Owner-only: show, set, invalidate, or append notes to private research theses."""
        t0 = time.perf_counter()
        norm_action = (action or "").strip().lower()
        if norm_action not in ("show", "set", "invalidate", "add_note"):
            raise ValueError(f"Invalid thesis action {action!r}")

        eff_book = (book_id or "default").strip() or "default"
        aid = _sanitize_asset_id(symbol_or_id) if (symbol_or_id or "").strip() else None

        if norm_action == "show":
            res = engine_db.get_thesis_and_notes(
                asset_id=aid, book_id=eff_book, db_url=self.db_url
            )
            msg = f"Fetched thesis state for {aid.upper()}" if aid else f"Fetched active theses [{eff_book}]"
        elif norm_action == "set":
            if not aid:
                raise ValueError("symbol_or_id is required for action='set'")
            if not (summary or "").strip():
                raise ValueError("summary is required for action='set'")
            res = engine_db.set_thesis(
                aid,
                summary,
                invalidation or "",
                book_id=eff_book,
                db_url=self.db_url,
            )
            msg = f"Set active thesis for {aid.upper()} [{eff_book}]"
        elif norm_action == "invalidate":
            if not aid:
                raise ValueError("symbol_or_id is required for action='invalidate'")
            res = engine_db.invalidate_thesis(
                aid,
                reason=reason or "",
                book_id=eff_book,
                db_url=self.db_url,
            )
            msg = f"Invalidated thesis for {aid.upper()} [{eff_book}]"
        else:  # add_note
            if not aid:
                raise ValueError("symbol_or_id is required for action='add_note'")
            if not (note_text or "").strip():
                raise ValueError("note_text is required for action='add_note'")
            res = engine_db.add_note(
                aid,
                note_text,
                book_id=eff_book,
                db_url=self.db_url,
            )
            msg = f"Added research note for {aid.upper()} [{eff_book}]"

        return self._wrap_envelope(
            ok=True,
            summary=msg,
            data=res,
            started_perf=t0,
            cached=False,
            sources=["postgres"],
        )
