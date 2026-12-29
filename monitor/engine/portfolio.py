"""Portfolio valuation, guardrail checks, privacy projections, and Kelly sizing."""

from __future__ import annotations

import math
from typing import Any

DEFAULT_RISK_CONFIG: dict[str, Any] = {
    "kelly_fraction": 0.25,
    "max_single_altcoin_pct": 25.0,
    "max_single_equity_pct": 20.0,
    "min_core_and_cash_pct": 30.0,
    "regime_multipliers": {
        "Tightening": 0.7,
        "Neutral": 0.9,
        "Easing": 1.0,
    },
}

CORE_ASSET_IDS = frozenset({"btc", "eth", "spy", "qqq"})
EQUITY_CORE_IDS = frozenset({"spy", "qqq"})


def _merge_risk_config(risk_cfg: dict[str, Any] | None) -> dict[str, Any]:
    """Merge user overrides into DEFAULT_RISK_CONFIG without mutating defaults."""
    merged = {
        **DEFAULT_RISK_CONFIG,
        "regime_multipliers": dict(DEFAULT_RISK_CONFIG["regime_multipliers"]),
    }
    if not risk_cfg:
        return merged
    for key, val in risk_cfg.items():
        if key == "regime_multipliers" and isinstance(val, dict):
            merged["regime_multipliers"].update(val)
        elif val is not None:
            merged[key] = val
    return merged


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
    """Resolve live price (with GBp->GBP normalization) or fall back to avg_cost."""
    if asset_id == "cash":
        return 1.0, "USD", "cash_par"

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
                if spot_currency == "GBp":
                    return price_f / 100.0, "GBP", "live"
                return price_f, spot_currency, "live"
        except (TypeError, ValueError):
            pass

    fallback_cost = avg_cost / 100.0 if pos_currency == "GBp" else avg_cost
    fallback_ccy = "GBP" if pos_currency == "GBp" else pos_currency
    return fallback_cost, fallback_ccy, "avg_cost_fallback"


def _resolve_asset_class(asset_id: str, profile: dict[str, Any]) -> str:
    """Resolve asset class from profile or built-in conventions."""
    if asset_id == "cash":
        return "cash"
    explicit = profile.get("asset_class")
    if explicit:
        return str(explicit).strip().lower()
    if asset_id in EQUITY_CORE_IDS:
        return "equity"
    return "crypto"


def _resolve_tier(asset_id: str, pos_tier: Any) -> str:
    """Resolve tier (core / satellite / cash)."""
    if asset_id == "cash":
        return "cash"
    if isinstance(pos_tier, str) and pos_tier.strip():
        return pos_tier.strip().lower()
    return "core" if asset_id in CORE_ASSET_IDS else "satellite"


def compute_portfolio_valuation(
    positions: list[dict[str, Any]],
    spot_prices: dict[str, Any] | None = None,
    asset_profiles: dict[str, dict[str, Any]] | list[dict[str, Any]] | None = None,
    macro_regime: str | dict[str, Any] | None = None,
    risk_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute mark-to-market valuation, drift, guardrails, and privacy-safe weights_only projection."""
    cfg = _merge_risk_config(risk_cfg)
    profiles = _normalize_profiles(asset_profiles)
    regime_label, regime_mult, _ = _resolve_regime(macro_regime, cfg["regime_multipliers"])

    valued: list[dict[str, Any]] = []
    for pos in positions:
        aid = str(pos.get("asset_id") or "").strip().lower()
        if not aid:
            continue
        qty = float(pos.get("qty") or 0.0)
        target_raw = pos.get("target_weight_pct")
        target_weight_pct = float(target_raw) if target_raw is not None else None
        if qty <= 0 and (target_weight_pct is None or target_weight_pct <= 0):
            continue

        avg_cost_raw = float(pos.get("avg_cost") or 0.0)
        pos_currency = str(pos.get("currency") or "USD")
        profile = profiles.get(aid, {})
        asset_class = _resolve_asset_class(aid, profile)
        tier = _resolve_tier(aid, pos.get("tier"))

        live_price, price_ccy, price_source = _resolve_spot_price(
            aid, avg_cost_raw, pos_currency, spot_prices, profile
        )
        avg_cost_norm = avg_cost_raw / 100.0 if pos_currency == "GBp" else avg_cost_raw

        market_value = qty * live_price
        cost_basis = qty * avg_cost_norm
        unrealized_pnl = market_value - cost_basis
        unrealized_pnl_pct = (unrealized_pnl / cost_basis * 100.0) if cost_basis > 0 else 0.0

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
                "market_value_usd": market_value,
                "cost_basis_usd": cost_basis,
                "unrealized_pnl_usd": unrealized_pnl,
                "unrealized_pnl_pct": unrealized_pnl_pct,
                "target_weight_pct": target_weight_pct,
            }
        )

    total_nav_usd = sum(item["market_value_usd"] for item in valued)
    total_cost_basis_usd = sum(item["cost_basis_usd"] for item in valued)
    total_unrealized_pnl_usd = total_nav_usd - total_cost_basis_usd
    total_unrealized_pnl_pct = (
        (total_unrealized_pnl_usd / total_cost_basis_usd) * 100.0
        if total_cost_basis_usd > 0
        else 0.0
    )

    tiers: dict[str, dict[str, float]] = {
        "core": {"market_value_usd": 0.0, "weight_pct": 0.0},
        "satellite": {"market_value_usd": 0.0, "weight_pct": 0.0},
        "cash": {"market_value_usd": 0.0, "weight_pct": 0.0},
    }
    guardrail_breaches: list[dict[str, Any]] = []
    weights_only: list[dict[str, Any]] = []

    max_alt = float(cfg["max_single_altcoin_pct"])
    max_eq = float(cfg["max_single_equity_pct"])
    min_core_cash = float(cfg["min_core_and_cash_pct"])

    for item in valued:
        mv = item["market_value_usd"]
        weight_pct = (mv / total_nav_usd * 100.0) if total_nav_usd > 0 else 0.0
        item["weight_pct"] = weight_pct

        t_key = item["tier"]
        if t_key not in tiers:
            tiers[t_key] = {"market_value_usd": 0.0, "weight_pct": 0.0}
        tiers[t_key]["market_value_usd"] += mv
        tiers[t_key]["weight_pct"] += weight_pct

        target_w = item["target_weight_pct"]
        if target_w is not None:
            drift_pct = weight_pct - target_w
            target_val = total_nav_usd * (target_w / 100.0)
            delta_usd = target_val - mv
            delta_qty = (delta_usd / item["price"]) if item["price"] > 0 else 0.0
            if drift_pct <= -0.1:
                action = "BUY"
            elif drift_pct >= 0.1:
                action = "SELL"
            else:
                action = "HOLD"
            item["drift_pct"] = drift_pct
            item["rebalance_delta_usd"] = delta_usd
            item["rebalance_delta_qty"] = delta_qty
            item["rebalance_action"] = action
        else:
            item["drift_pct"] = None
            item["rebalance_delta_usd"] = None
            item["rebalance_delta_qty"] = None
            item["rebalance_action"] = "HOLD"

        aid = item["asset_id"]
        ac = item["asset_class"]
        if ac == "crypto" and aid not in ("btc", "eth") and weight_pct > max_alt:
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
    if total_nav_usd > 0 and core_and_cash_pct < min_core_cash:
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

    return {
        "total_nav_usd": total_nav_usd,
        "total_cost_basis_usd": total_cost_basis_usd,
        "total_unrealized_pnl_usd": total_unrealized_pnl_usd,
        "total_unrealized_pnl_pct": total_unrealized_pnl_pct,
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
) -> dict[str, Any]:
    """Compute fractional Kelly position sizing adjusted for macro regime and hard caps."""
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

    cfg = _merge_risk_config(risk_cfg)
    kelly_fraction = float(cfg["kelly_fraction"])
    regime_label, regime_mult, regime_note = _resolve_regime(macro_regime, cfg["regime_multipliers"])

    q = 1.0 - p
    full_kelly = max(0.0, (p / d) - (q / b))
    full_kelly_pct = full_kelly * 100.0
    quarter_kelly_pct = full_kelly_pct * kelly_fraction
    regime_adjusted_pct = quarter_kelly_pct * regime_mult

    aid = (asset_id or "").strip().lower()
    ac = (asset_class or "crypto").strip().lower()
    if aid == "cash":
        cap_pct = 100.0
    elif ac == "equity":
        cap_pct = float(cfg["max_single_equity_pct"])
    elif aid in ("btc", "eth"):
        cap_pct = 100.0
    else:
        cap_pct = float(cfg["max_single_altcoin_pct"])

    recommended_weight_pct = min(regime_adjusted_pct, cap_pct)
    capped_by_guardrail = regime_adjusted_pct > cap_pct
    delta_weight_pct = recommended_weight_pct - cur_w

    notes: list[str] = []
    if regime_note:
        notes.append(regime_note)
    if full_kelly == 0.0:
        notes.append("Negative or zero edge: full Kelly is 0%, recommend 0% allocation.")
    if capped_by_guardrail:
        notes.append(
            f"Regime-adjusted Kelly ({regime_adjusted_pct:.2f}%) capped at guardrail {cap_pct:.2f}%."
        )

    return {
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
        "capped_by_guardrail": capped_by_guardrail,
        "notes": notes,
    }
