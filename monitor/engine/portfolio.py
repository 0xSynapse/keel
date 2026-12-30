"""Portfolio valuation, guardrail checks, privacy projections, and Kelly sizing."""

from __future__ import annotations

import math
from typing import Any

from .fx import normalize_quote_currency, resolve_fx_rate

DEFAULT_RISK_CONFIG: dict[str, Any] = {
    "kelly_fraction": 0.25,
    "max_single_altcoin_pct": 25.0,
    "max_single_equity_pct": 20.0,
    "max_core_single_asset_pct": 100.0,
    "min_core_and_cash_pct": 30.0,
    "min_cash_pct": 0.0,
    "rebalance_abs_deadband_pct": 2.0,
    "rebalance_rel_deadband_pct": 20.0,
    "regime_multipliers": {
        "Tightening": 0.7,
        "Neutral": 0.9,
        "Easing": 1.0,
    },
}

CORE_ASSET_IDS = frozenset({"btc", "eth", "spy", "qqq"})
EQUITY_CORE_IDS = frozenset({"spy", "qqq"})


def _merge_risk_config(
    risk_cfg: dict[str, Any] | None,
    risk_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge user overrides into DEFAULT_RISK_CONFIG without mutating defaults."""
    merged = {
        **DEFAULT_RISK_CONFIG,
        "regime_multipliers": dict(DEFAULT_RISK_CONFIG["regime_multipliers"]),
    }
    for override in (risk_cfg, risk_config):
        if not override:
            continue
        for key, val in override.items():
            if key == "regime_multipliers" and isinstance(val, dict):
                merged["regime_multipliers"].update(val)
            elif val is not None:
                merged[key] = val
        if "max_single_alt_pct" in override and override["max_single_alt_pct"] is not None:
            if "max_single_altcoin_pct" not in override or override["max_single_altcoin_pct"] is None:
                merged["max_single_altcoin_pct"] = override["max_single_alt_pct"]
    merged["max_single_alt_pct"] = merged["max_single_altcoin_pct"]
    return merged


def _is_cash_asset(asset_id: str) -> bool:
    """Return True for base cash or currency-qualified cash positions (e.g. cash:hkd)."""
    return asset_id == "cash" or asset_id.startswith("cash:")


def _cash_currency(asset_id: str, pos_currency: str | None = None) -> str:
    """Resolve major ISO currency for a cash position."""
    if asset_id.startswith("cash:"):
        raw = asset_id.split(":", 1)[1].strip()
        if raw:
            ccy, _ = normalize_quote_currency(raw)
            return ccy
    ccy, _ = normalize_quote_currency(pos_currency or "USD")
    return ccy


def _build_effective_core_ids(
    profiles: dict[str, dict[str, Any]],
    cfg: dict[str, Any],
) -> set[str]:
    """Collect core asset IDs from built-ins, risk config overrides, and asset profiles."""
    effective = set(CORE_ASSET_IDS) | set(EQUITY_CORE_IDS)
    for cid in cfg.get("core_asset_ids") or []:
        if cid and str(cid).strip():
            effective.add(str(cid).strip().lower())
    for pid, prof in profiles.items():
        if str(prof.get("tier") or "").strip().lower() == "core":
            effective.add(pid)
    return effective


def _normalize_profiles(asset_profiles: dict[str, dict[str, Any]] | list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    """Normalize asset profiles into a lowercase asset_id -> profile mapping."""
    if not asset_profiles:
        return {}
    if isinstance(asset_profiles, list):
        out: dict[str, dict[str, Any]] = {}
        for prof in asset_profiles:
            if isinstance(prof, dict) and prof.get("id"):
                out[str(prof["id"]).strip().lower()] = prof
        return out
    return {str(k).strip().lower(): v for k, v in asset_profiles.items() if isinstance(v, dict)}


def _resolve_regime(
    macro_regime: str | dict[str, Any] | None,
    multipliers: dict[str, float],
) -> tuple[str, float, str | None]:
    """Resolve macro regime label and multiplier cleanly."""
    if isinstance(macro_regime, dict):
        label = str(macro_regime.get("regime") or "Neutral").strip()
        raw_mult = macro_regime.get("regime_multiplier")
    else:
        label = str(macro_regime or "Neutral").strip()
        raw_mult = None

    canonical_map = {k.lower(): (k, float(v)) for k, v in multipliers.items()}
    if label.lower() in canonical_map:
        canon, mult = canonical_map[label.lower()]
        if raw_mult is not None and math.isfinite(float(raw_mult)):
            mult = float(raw_mult)
        return canon, mult, None

    if raw_mult is not None and math.isfinite(float(raw_mult)):
        return label or "Neutral", float(raw_mult), None

    fallback_mult = float(multipliers.get("Neutral", 0.9))
    return "Neutral", fallback_mult, f"Unknown macro regime {label!r}; defaulted to Neutral ({fallback_mult}x)"


def _resolve_spot_price(
    asset_id: str,
    avg_cost: float,
    pos_currency: str,
    spot_prices: dict[str, Any] | None,
    profile: dict[str, Any],
) -> tuple[float, str, str]:
    """Resolve live price (with minor-unit normalization) or fall back to avg_cost."""
    if _is_cash_asset(asset_id):
        return 1.0, _cash_currency(asset_id, pos_currency), "cash_par"

    spot_entry = (spot_prices or {}).get(asset_id)
    raw_price: Any = None
    spot_currency = str(
        (profile.get("spot") or {}).get("currency")
        or pos_currency
        or "USD"
    )
    if isinstance(spot_entry, dict):
        raw_price = spot_entry.get("price")
        if spot_entry.get("currency"):
            spot_currency = str(spot_entry["currency"])
    elif isinstance(spot_entry, (int, float)):
        raw_price = spot_entry

    if raw_price is not None:
        try:
            price_f = float(raw_price)
            if math.isfinite(price_f) and price_f > 0:
                norm_ccy, norm_price = normalize_quote_currency(spot_currency, price_f)
                assert norm_price is not None
                return norm_price, norm_ccy, "live"
        except (TypeError, ValueError):
            pass

    fallback_ccy, fallback_cost = normalize_quote_currency(pos_currency, avg_cost)
    return (fallback_cost if fallback_cost is not None else 0.0), fallback_ccy, "avg_cost_fallback"


def _resolve_asset_class(asset_id: str, profile: dict[str, Any]) -> str:
    """Resolve asset class from profile or built-in conventions."""
    if _is_cash_asset(asset_id):
        return "cash"
    explicit = profile.get("asset_class")
    if explicit:
        return str(explicit).strip().lower()
    if asset_id in EQUITY_CORE_IDS:
        return "equity"
    return "crypto"


def _resolve_tier(asset_id: str, pos_tier: Any) -> str:
    """Resolve tier (core / satellite / cash)."""
    if _is_cash_asset(asset_id):
        return "cash"
    if isinstance(pos_tier, str) and pos_tier.strip():
        return pos_tier.strip().lower()
    return "core" if (asset_id in CORE_ASSET_IDS or asset_id in EQUITY_CORE_IDS) else "satellite"


def compute_portfolio_valuation(
    positions: list[dict[str, Any]],
    spot_prices: dict[str, Any] | None = None,
    asset_profiles: dict[str, dict[str, Any]] | list[dict[str, Any]] | None = None,
    macro_regime: str | dict[str, Any] | None = None,
    risk_cfg: dict[str, Any] | None = None,
    base_currency: str = "USD",
    fx_rates: dict[str, Any] | None = None,
    risk_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute mark-to-market valuation, multi-currency FX decomposition, guardrails, and weights_only."""
    cfg = _merge_risk_config(risk_cfg, risk_config)
    profiles = _normalize_profiles(asset_profiles)
    effective_core_ids = _build_effective_core_ids(profiles, cfg)
    regime_label, regime_mult, _ = _resolve_regime(macro_regime, cfg["regime_multipliers"])
    base_ccy, _ = normalize_quote_currency(base_currency or "USD")

    margin_warning = False
    margin_currencies: list[str] = []
    missing_fx_currencies: set[str] = set()
    valued: list[dict[str, Any]] = []

    for pos in positions:
        aid = str(pos.get("asset_id") or "").strip().lower()
        if not aid:
            continue
        is_cash = _is_cash_asset(aid)
        qty = float(pos.get("qty") or 0.0)
        target_raw = pos.get("target_weight_pct")
        target_weight_pct = float(target_raw) if target_raw is not None else None
        if is_cash:
            if qty == 0.0 and (target_weight_pct is None or target_weight_pct <= 0):
                continue
        elif qty <= 0 and (target_weight_pct is None or target_weight_pct <= 0):
            continue

        avg_cost_raw = float(pos.get("avg_cost") or 0.0)
        pos_currency = str(pos.get("currency") or "USD")
        profile = profiles.get(aid, {})
        asset_class = _resolve_asset_class(aid, profile)
        tier = _resolve_tier(aid, pos.get("tier"))

        live_price, price_ccy, price_source = _resolve_spot_price(
            aid, avg_cost_raw, pos_currency, spot_prices, profile
        )
        if is_cash:
            avg_cost_norm = 1.0
            if qty < 0:
                margin_warning = True
                if price_ccy not in margin_currencies:
                    margin_currencies.append(price_ccy)
        else:
            _, norm_cost = normalize_quote_currency(pos_currency, avg_cost_raw)
            avg_cost_norm = norm_cost if norm_cost is not None else 0.0

        fx_info = resolve_fx_rate(
            price_ccy,
            base_currency=base_ccy,
            cached_rates=fx_rates,
            allow_live=False,
        )
        fx_rate_to_base = fx_info["rate_to_base"]
        fx_source = str(fx_info["source"])
        fx_stale = bool(fx_info["stale"])
        fx_available = fx_rate_to_base is not None
        if not fx_available:
            fx_source = "unavailable"
            missing_fx_currencies.add(str(price_ccy or pos_currency or "USD").upper())

        raw_entry_fx = (
            pos.get("entry_fx_rate")
            if pos.get("entry_fx_rate") is not None
            else (pos.get("avg_fx_rate") if pos.get("avg_fx_rate") is not None else pos.get("fx_rate_to_base"))
        )
        if raw_entry_fx is not None:
            entry_fx_rate = float(raw_entry_fx)
        elif fx_available:
            entry_fx_rate = float(fx_rate_to_base)
        else:
            entry_fx_rate = None

        market_value_local = qty * live_price
        cost_basis_local = qty * avg_cost_norm
        price_pnl_local = (live_price - avg_cost_norm) * qty
        if fx_available and entry_fx_rate is not None:
            market_value_base = market_value_local * float(fx_rate_to_base)
            cost_basis_base = cost_basis_local * float(entry_fx_rate)
            price_pnl_base = price_pnl_local * float(fx_rate_to_base)
            total_pnl_base = market_value_base - cost_basis_base
            fx_pnl_base = total_pnl_base - price_pnl_base
            unrealized_pnl_pct = (total_pnl_base / cost_basis_base * 100.0) if cost_basis_base > 0 else 0.0
        else:
            market_value_base = None
            cost_basis_base = None
            price_pnl_base = None
            total_pnl_base = None
            fx_pnl_base = None
            unrealized_pnl_pct = None

        valued.append(
            {
                "asset_id": aid,
                "asset_class": asset_class,
                "tier": tier,
                "qty": qty,
                "avg_cost": avg_cost_norm,
                "price": live_price,
                "currency": price_ccy,
                "price_source": price_source,
                "fx_rate_to_base": float(fx_rate_to_base) if fx_available else None,
                "fx_source": fx_source,
                "fx_stale": fx_stale,
                "entry_fx_rate": entry_fx_rate,
                "market_value_local": market_value_local,
                "cost_basis_local": cost_basis_local,
                "market_value_base": market_value_base,
                "cost_basis_base": cost_basis_base,
                "unrealized_pnl_base": total_pnl_base,
                "price_pnl_local": price_pnl_local,
                "price_pnl_base": price_pnl_base,
                "fx_pnl_base": fx_pnl_base,
                "market_value_usd": market_value_base,
                "cost_basis_usd": cost_basis_base,
                "unrealized_pnl_usd": total_pnl_base,
                "unrealized_pnl_pct": unrealized_pnl_pct,
                "target_weight_pct": target_weight_pct,
            }
        )

    fx_complete = not missing_fx_currencies
    valued_complete = [item for item in valued if item["market_value_base"] is not None]
    total_nav_base = sum(float(item["market_value_base"]) for item in valued_complete)
    total_cost_basis_base = sum(float(item["cost_basis_base"] or 0.0) for item in valued_complete)
    total_unrealized_pnl_base = total_nav_base - total_cost_basis_base
    total_price_pnl = sum(float(item["price_pnl_base"] or 0.0) for item in valued_complete)
    total_fx_pnl = sum(float(item["fx_pnl_base"] or 0.0) for item in valued_complete)
    total_unrealized_pnl_pct = (
        (total_unrealized_pnl_base / total_cost_basis_base) * 100.0
        if total_cost_basis_base > 0
        else 0.0
    )

    tiers: dict[str, dict[str, float]] = {
        "core": {"market_value_usd": 0.0, "market_value_base": 0.0, "weight_pct": 0.0},
        "satellite": {"market_value_usd": 0.0, "market_value_base": 0.0, "weight_pct": 0.0},
        "cash": {"market_value_usd": 0.0, "market_value_base": 0.0, "weight_pct": 0.0},
    }
    guardrail_breaches: list[dict[str, Any]] = []
    weights_only: list[dict[str, Any]] = []

    max_alt = float(cfg["max_single_altcoin_pct"])
    max_eq = float(cfg["max_single_equity_pct"])
    max_core = float(cfg.get("max_core_single_asset_pct", 100.0))
    min_core_cash = float(cfg["min_core_and_cash_pct"])
    min_cash = float(cfg.get("min_cash_pct", 0.0))

    for item in valued:
        mv = item["market_value_base"]
        if mv is None:
            item["weight_pct"] = None
            item["drift_pct"] = None
            item["rebalance_delta_base"] = None
            item["rebalance_delta_usd"] = None
            item["rebalance_delta_qty"] = None
            item["rebalance_action"] = "HOLD"
            weights_only.append(
                {
                    "asset_id": item["asset_id"],
                    "tier": item["tier"],
                    "weight_pct": None,
                    "target_weight_pct": item["target_weight_pct"],
                    "drift_pct": None,
                    "rebalance_action": "HOLD",
                }
            )
            continue

        weight_pct = (mv / total_nav_base * 100.0) if total_nav_base > 0 else 0.0
        item["weight_pct"] = weight_pct

        t_key = item["tier"]
        if t_key not in tiers:
            tiers[t_key] = {"market_value_usd": 0.0, "market_value_base": 0.0, "weight_pct": 0.0}
        tiers[t_key]["market_value_usd"] += mv
        tiers[t_key]["market_value_base"] += mv
        tiers[t_key]["weight_pct"] += weight_pct

        target_w = item["target_weight_pct"]
        if target_w is not None:
            drift_pct = weight_pct - target_w
            target_val = total_nav_base * (target_w / 100.0)
            delta_base = target_val - mv
            fx_r = item["fx_rate_to_base"]
            delta_local = (delta_base / fx_r) if fx_r and fx_r > 0 else 0.0
            delta_qty = (delta_local / item["price"]) if item["price"] > 0 else 0.0
            abs_deadband = float(cfg.get("rebalance_abs_deadband_pct", 2.0))
            rel_deadband = float(cfg.get("rebalance_rel_deadband_pct", 20.0))
            abs_diff = abs(drift_pct)
            if target_w == 0.0:
                rel_within_deadband = abs_diff == 0.0
            else:
                rel_within_deadband = (abs_diff / max(abs(target_w), 1e-9) * 100.0) < rel_deadband
            in_deadband = abs_diff < abs_deadband and rel_within_deadband
            if in_deadband:
                action = "HOLD"
            elif drift_pct < 0.0:
                action = "BUY"
            elif drift_pct > 0.0:
                action = "SELL"
            else:
                action = "HOLD"
            item["drift_pct"] = drift_pct
            item["rebalance_delta_base"] = delta_base
            item["rebalance_delta_usd"] = delta_base
            item["rebalance_delta_qty"] = delta_qty
            item["rebalance_action"] = action
        else:
            item["drift_pct"] = None
            item["rebalance_delta_base"] = None
            item["rebalance_delta_usd"] = None
            item["rebalance_delta_qty"] = None
            item["rebalance_action"] = "HOLD"

        aid = item["asset_id"]
        ac = item["asset_class"]
        is_core = aid in CORE_ASSET_IDS or aid in EQUITY_CORE_IDS or aid in effective_core_ids
        if not _is_cash_asset(aid) and total_nav_base > 0:
            if is_core:
                if weight_pct > max_core:
                    guardrail_breaches.append(
                        {
                            "rule": "max_core_single_asset_pct",
                            "asset_id": aid,
                            "actual_pct": round(weight_pct, 2),
                            "limit_pct": max_core,
                            "message": f"{aid.upper()} weight {weight_pct:.2f}% exceeds core single-asset cap {max_core:.2f}%",
                        }
                    )
            elif ac == "crypto" and weight_pct > max_alt:
                guardrail_breaches.append(
                    {
                        "rule": "max_single_altcoin_pct",
                        "asset_id": aid,
                        "actual_pct": round(weight_pct, 2),
                        "limit_pct": max_alt,
                        "message": f"{aid.upper()} weight {weight_pct:.2f}% exceeds single-altcoin cap {max_alt:.2f}%",
                    }
                )
            elif ac == "equity" and weight_pct > max_eq:
                guardrail_breaches.append(
                    {
                        "rule": "max_single_equity_pct",
                        "asset_id": aid,
                        "actual_pct": round(weight_pct, 2),
                        "limit_pct": max_eq,
                        "message": f"{aid.upper()} weight {weight_pct:.2f}% exceeds single-equity cap {max_eq:.2f}%",
                    }
                )

        weights_only.append(
            {
                "asset_id": aid,
                "tier": t_key,
                "weight_pct": round(weight_pct, 4),
                "target_weight_pct": target_w,
                "drift_pct": round(item["drift_pct"], 4) if item["drift_pct"] is not None else None,
                "rebalance_action": item["rebalance_action"],
            }
        )

    core_and_cash_pct = tiers["core"]["weight_pct"] + tiers["cash"]["weight_pct"]
    if total_nav_base > 0 and core_and_cash_pct < min_core_cash:
        guardrail_breaches.append(
            {
                "rule": "min_core_and_cash_pct",
                "asset_id": None,
                "actual_pct": round(core_and_cash_pct, 2),
                "limit_pct": min_core_cash,
                "message": (
                    f"Core + Cash allocation {core_and_cash_pct:.2f}% is below "
                    f"minimum {min_core_cash:.2f}%"
                ),
            }
        )
    if total_nav_base > 0 and min_cash > 0 and tiers["cash"]["weight_pct"] < min_cash:
        guardrail_breaches.append(
            {
                "rule": "min_cash_pct",
                "asset_id": None,
                "actual_pct": round(tiers["cash"]["weight_pct"], 2),
                "limit_pct": min_cash,
                "message": f"Cash allocation {tiers['cash']['weight_pct']:.2f}% is below minimum {min_cash:.2f}%",
            }
        )

    return {
        "base_currency": base_ccy,
        "total_nav_base": total_nav_base,
        "total_cost_basis_base": total_cost_basis_base,
        "total_unrealized_pnl_base": total_unrealized_pnl_base,
        "total_price_pnl": total_price_pnl,
        "total_fx_pnl": total_fx_pnl,
        "total_nav_usd": total_nav_base,
        "total_cost_basis_usd": total_cost_basis_base,
        "total_unrealized_pnl_usd": total_unrealized_pnl_base,
        "total_unrealized_pnl_pct": total_unrealized_pnl_pct,
        "margin_warning": margin_warning,
        "margin_currencies": margin_currencies,
        "fx_complete": fx_complete,
        "missing_fx_currencies": sorted(missing_fx_currencies),
        "macro_regime": regime_label,
        "regime_multiplier": regime_mult,
        "core_and_cash_pct": core_and_cash_pct,
        "tiers": tiers,
        "positions": valued,
        "guardrail_breaches": guardrail_breaches,
        "weights_only": weights_only,
    }


def compute_kelly_sizing(
    win_prob: float,
    upside_multiple: float,
    downside_loss_frac: float,
    asset_class: str = "crypto",
    asset_id: str = "",
    macro_regime: str = "Neutral",
    current_weight_pct: float = 0.0,
    risk_cfg: dict[str, Any] | None = None,
    risk_config: dict[str, Any] | None = None,
    total_value_usd: float | None = None,
    weights_only: bool = False,
    asset_profiles: dict[str, dict[str, Any]] | list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute fractional Kelly position sizing adjusted for macro regime, caps, and deadband."""
    p = float(win_prob)
    b = float(upside_multiple)
    d = float(downside_loss_frac)
    cur_w = float(current_weight_pct)

    if not math.isfinite(p) or not (0.0 < p < 1.0):
        raise ValueError(f"win_prob must be strictly between 0 and 1, got {win_prob!r}")
    if not math.isfinite(b) or b <= 0.0:
        raise ValueError(f"upside_multiple must be > 0, got {upside_multiple!r}")
    if not math.isfinite(d) or not (0.0 < d <= 1.0):
        raise ValueError(f"downside_loss_frac must be in (0, 1], got {downside_loss_frac!r}")
    if not math.isfinite(cur_w) or cur_w < 0.0:
        raise ValueError(f"current_weight_pct must be >= 0, got {current_weight_pct!r}")

    cfg = _merge_risk_config(risk_cfg, risk_config)
    profiles = _normalize_profiles(asset_profiles)
    effective_core_ids = _build_effective_core_ids(profiles, cfg)

    kelly_fraction = float(cfg["kelly_fraction"])
    regime_label, regime_mult, regime_note = _resolve_regime(macro_regime, cfg["regime_multipliers"])

    q = 1.0 - p
    full_kelly = max(0.0, (p / d) - (q / b))
    full_kelly_pct = full_kelly * 100.0
    quarter_kelly_pct = full_kelly_pct * kelly_fraction
    regime_adjusted_pct = quarter_kelly_pct * regime_mult

    aid = (asset_id or "").strip().lower()
    ac = (asset_class or "crypto").strip().lower()
    is_core = aid in CORE_ASSET_IDS or aid in EQUITY_CORE_IDS or aid in effective_core_ids
    if _is_cash_asset(aid):
        cap_pct = 100.0
    elif is_core:
        cap_pct = float(cfg.get("max_core_single_asset_pct", 100.0))
    elif ac == "equity":
        cap_pct = float(cfg["max_single_equity_pct"])
    else:
        cap_pct = float(cfg["max_single_altcoin_pct"])

    recommended_weight_pct = min(regime_adjusted_pct, cap_pct)
    capped_by_guardrail = regime_adjusted_pct > cap_pct
    delta_weight_pct = recommended_weight_pct - cur_w

    abs_deadband = float(cfg.get("rebalance_abs_deadband_pct", 2.0))
    rel_deadband = float(cfg.get("rebalance_rel_deadband_pct", 20.0))
    abs_diff = abs(delta_weight_pct)
    if recommended_weight_pct == 0.0:
        rel_within_deadband = abs_diff == 0.0
    else:
        rel_within_deadband = (abs_diff / max(recommended_weight_pct, 1e-9) * 100.0) < rel_deadband
    in_deadband = abs_diff < abs_deadband and rel_within_deadband

    if in_deadband:
        action = "HOLD (deadband)"
    elif delta_weight_pct > 0.0:
        action = "BUY"
    elif delta_weight_pct < 0.0:
        action = "TRIM"
    else:
        action = "HOLD"

    notes: list[str] = []
    if regime_note:
        notes.append(regime_note)
    if full_kelly == 0.0:
        notes.append("Negative or zero edge: full Kelly is 0%, recommend 0% allocation.")
    if capped_by_guardrail:
        notes.append(
            f"Regime-adjusted Kelly ({regime_adjusted_pct:.2f}%) capped at guardrail {cap_pct:.2f}%."
        )
    if in_deadband:
        notes.append(
            f"Delta {delta_weight_pct:+.2f}% is within rebalance deadband "
            f"(abs<{abs_deadband:.2f}%, rel<{rel_deadband:.1f}%); holding."
        )

    out: dict[str, Any] = {
        "asset_id": aid,
        "asset_class": ac,
        "win_prob": p,
        "upside_multiple": b,
        "downside_loss_frac": d,
        "kelly_fraction": kelly_fraction,
        "full_kelly_pct": round(full_kelly_pct, 4),
        "quarter_kelly_pct": round(quarter_kelly_pct, 4),
        "regime": regime_label,
        "regime_multiplier": regime_mult,
        "regime_adjusted_pct": round(regime_adjusted_pct, 4),
        "cap_pct": cap_pct,
        "recommended_weight_pct": round(recommended_weight_pct, 4),
        "current_weight_pct": round(cur_w, 4),
        "delta_weight_pct": round(delta_weight_pct, 4),
        "action": action,
        "rebalance_action": action,
        "in_deadband": in_deadband,
        "capped_by_guardrail": capped_by_guardrail,
        "weights_only": bool(weights_only),
        "notes": notes,
    }
    if total_value_usd is not None and not weights_only:
        total_val = float(total_value_usd)
        if not math.isfinite(total_val) or total_val < 0.0:
            raise ValueError(f"total_value_usd must be >= 0, got {total_value_usd!r}")
        out["total_value_usd"] = round(total_val, 2)
        out["suggested_usd"] = round(total_val * (recommended_weight_pct / 100.0), 2)
        out["delta_usd"] = round(total_val * (delta_weight_pct / 100.0), 2)
    return out
