"""Intrinsic equity valuation (Reverse DCF) and crypto tokenomics (DAAY / Buyback / Ratios)."""

from __future__ import annotations

from typing import Any


def compute_dcf_ev(
    fcf_0: float,
    growth_5y: float,
    wacc: float = 0.10,
    terminal_growth: float = 0.03,
    years: int = 5,
) -> tuple[float, float]:
    """Compute enterprise value and discounted terminal value PV from a base FCF and CAGR."""
    if years < 1:
        raise ValueError("years must be >= 1")
    if wacc <= terminal_growth:
        raise ValueError("wacc must be strictly greater than terminal_growth")

    pv_explicit = 0.0
    fcf_t = float(fcf_0)
    for t in range(1, years + 1):
        fcf_t *= 1.0 + growth_5y
        pv_explicit += fcf_t / ((1.0 + wacc) ** t)

    terminal_value = fcf_t * (1.0 + terminal_growth) / (wacc - terminal_growth)
    terminal_value_pv = terminal_value / ((1.0 + wacc) ** years)
    return pv_explicit + terminal_value_pv, terminal_value_pv


def _solve_implied_growth(
    target_ev: float,
    fcf_ttm: float,
    wacc: float,
    terminal_growth: float,
    years: int,
    low: float = -0.60,
    high: float = 3.00,
    iterations: int = 60,
) -> tuple[float, str | None, float, float]:
    """Binary-search growth_5y in [low, high] where compute_dcf_ev == target_ev."""
    ev_low, tv_low = compute_dcf_ev(fcf_ttm, low, wacc, terminal_growth, years)
    if target_ev <= ev_low:
        return low, "below_lower_bound", ev_low, tv_low

    ev_high, tv_high = compute_dcf_ev(fcf_ttm, high, wacc, terminal_growth, years)
    if target_ev >= ev_high:
        return high, "above_upper_bound", ev_high, tv_high

    lo, hi = low, high
    for _ in range(iterations):
        mid = (lo + hi) / 2.0
        ev_mid, _ = compute_dcf_ev(fcf_ttm, mid, wacc, terminal_growth, years)
        if ev_mid < target_ev:
            lo = mid
        else:
            hi = mid

    solved_g = (lo + hi) / 2.0
    solved_ev, solved_tv_pv = compute_dcf_ev(fcf_ttm, solved_g, wacc, terminal_growth, years)
    return solved_g, None, solved_ev, solved_tv_pv


def compute_reverse_dcf(
    market_cap: float,
    fcf_ttm: float,
    net_debt: float = 0.0,
    wacc: float = 0.10,
    terminal_growth: float = 0.03,
    years: int = 5,
    wacc_sensitivity: tuple[float, ...] = (0.08, 0.10, 0.12),
) -> dict[str, Any]:
    """Solve implied N-year FCF CAGR embedded in current market cap + net debt."""
    ev = float(market_cap) + float(net_debt)
    base_diag: dict[str, Any] = {
        "market_cap": market_cap,
        "net_debt": net_debt,
        "ev": ev,
        "fcf_ttm": fcf_ttm,
        "wacc": wacc,
        "terminal_growth": terminal_growth,
        "years": years,
    }
    if years < 1:
        return {**base_diag, "status": "not_applicable", "reason": "years must be >= 1"}
    if market_cap <= 0:
        return {**base_diag, "status": "not_applicable", "reason": "market_cap must be positive"}
    if fcf_ttm <= 0:
        return {**base_diag, "status": "not_applicable", "reason": "non-positive FCF (fcf_ttm <= 0)"}
    if ev <= 0:
        return {**base_diag, "status": "not_applicable", "reason": "non-positive enterprise value (ev <= 0)"}
    if wacc <= terminal_growth:
        return {
            **base_diag,
            "status": "not_applicable",
            "reason": "wacc must be strictly greater than terminal_growth",
        }

    implied_g, bounded_flag, model_ev, tv_pv = _solve_implied_growth(
        ev, fcf_ttm, wacc, terminal_growth, years
    )
    tv_share_pct = round((tv_pv / model_ev) * 100.0, 2) if model_ev > 0 else None
    ev_to_fcf = round(ev / fcf_ttm, 2)
    implied_fcf_year_n = fcf_ttm * ((1.0 + implied_g) ** years)

    sensitivity: list[dict[str, Any]] = []
    for w in wacc_sensitivity:
        if w <= terminal_growth:
            sensitivity.append(
                {
                    "wacc": w,
                    "status": "not_applicable",
                    "reason": "wacc <= terminal_growth",
                }
            )
            continue
        sg, s_bound, s_ev, s_tv_pv = _solve_implied_growth(
            ev, fcf_ttm, w, terminal_growth, years
        )
        sensitivity.append(
            {
                "wacc": w,
                "status": "ok",
                "implied_growth_5y": sg,
                "implied_cagr_pct": round(sg * 100.0, 2),
                "bounded_flag": s_bound,
                "terminal_value_share_pct": round((s_tv_pv / s_ev) * 100.0, 2) if s_ev > 0 else None,
                "implied_fcf_year_n": fcf_ttm * ((1.0 + sg) ** years),
            }
        )

    return {
        **base_diag,
        "status": "ok",
        "implied_growth_5y": implied_g,
        "implied_cagr_pct": round(implied_g * 100.0, 2),
        "bounded_flag": bounded_flag,
        "model_ev": model_ev,
        "terminal_value_pv": tv_pv,
        "terminal_value_share_pct": tv_share_pct,
        "ev_to_fcf": ev_to_fcf,
        "implied_fcf_year_n": implied_fcf_year_n,
        "sensitivity": sensitivity,
    }


def compute_daay(
    fdv_usd: float,
    annual_fees_usd: float = 0.0,
    take_rate: float = 1.0,
    annual_emissions_usd: float = 0.0,
    annual_unlocks_usd: float = 0.0,
) -> dict[str, Any]:
    """Compute Dilution-Adjusted Annualized Accrual Yield (DAAY) for a token."""
    if fdv_usd <= 0:
        raise ValueError("fdv_usd must be positive")
    if not (0.0 <= take_rate <= 1.0):
        raise ValueError("take_rate must be between 0.0 and 1.0")
    if annual_fees_usd < 0 or annual_emissions_usd < 0 or annual_unlocks_usd < 0:
        raise ValueError("fee, emission, and unlock dollar amounts must be non-negative")

    gross_accrual_usd = annual_fees_usd * take_rate
    gross_yield_pct = (gross_accrual_usd / fdv_usd) * 100.0
    total_dilution_usd = annual_emissions_usd + annual_unlocks_usd
    dilution_rate_pct = (total_dilution_usd / fdv_usd) * 100.0
    net_daay_pct = gross_yield_pct - dilution_rate_pct

    if net_daay_pct > 0.5:
        verdict = "Net Accretive"
    elif annual_fees_usd == 0 and dilution_rate_pct <= 3.0:
        verdict = "Scarcity / Non-Cashflow"
    elif -1.0 <= net_daay_pct <= 0.5:
        verdict = "Near Break-Even"
    else:
        verdict = "Net Dilutive"

    return {
        "fdv_usd": fdv_usd,
        "annual_fees_usd": annual_fees_usd,
        "take_rate": take_rate,
        "annual_emissions_usd": annual_emissions_usd,
        "annual_unlocks_usd": annual_unlocks_usd,
        "gross_accrual_usd": round(gross_accrual_usd, 2),
        "gross_yield_pct": round(gross_yield_pct, 4),
        "total_dilution_usd": round(total_dilution_usd, 2),
        "dilution_rate_pct": round(dilution_rate_pct, 4),
        "net_daay_pct": round(net_daay_pct, 4),
        "verdict": verdict,
    }


def compute_buyback_sensitivity(
    daily_fee_scenarios: list[float],
    take_rate: float,
    daily_emissions_usd: float,
    circ_mcap_usd: float | None = None,
) -> dict[str, Any]:
    """Model buyback coverage of daily token emissions across daily fee scenarios."""
    if not (0.0 <= take_rate <= 1.0):
        raise ValueError("take_rate must be between 0.0 and 1.0")
    if daily_emissions_usd < 0:
        raise ValueError("daily_emissions_usd must be non-negative")
    if circ_mcap_usd is not None and circ_mcap_usd <= 0:
        raise ValueError("circ_mcap_usd must be positive when provided")

    breakeven_daily_fee_usd = (
        round(daily_emissions_usd / take_rate, 2) if take_rate > 0 else None
    )

    rows: list[dict[str, Any]] = []
    for daily_fee in daily_fee_scenarios:
        buyback = daily_fee * take_rate
        coverage_pct = (
            round((buyback / daily_emissions_usd) * 100.0, 2)
            if daily_emissions_usd > 0
            else None
        )
        net_daily_usd = buyback - daily_emissions_usd
        annualized_net_yield_pct = (
            round(((net_daily_usd * 365.0) / circ_mcap_usd) * 100.0, 4)
            if circ_mcap_usd is not None
            else None
        )
        rows.append(
            {
                "daily_fee_usd": daily_fee,
                "daily_buyback_usd": round(buyback, 2),
                "coverage_pct": coverage_pct,
                "net_daily_usd": round(net_daily_usd, 2),
                "annualized_net_yield_pct": annualized_net_yield_pct,
            }
        )

    return {
        "take_rate": take_rate,
        "daily_emissions_usd": daily_emissions_usd,
        "circ_mcap_usd": circ_mcap_usd,
        "breakeven_daily_fee_usd": breakeven_daily_fee_usd,
        "scenarios": rows,
    }


def compute_asset_ratio(
    base_label: str,
    base_price: float,
    quote_label: str,
    quote_price: float,
    threshold_low: float | None = None,
    threshold_high: float | None = None,
) -> dict[str, Any]:
    """Compute a cross-asset price ratio and threshold status/distances."""
    if base_price <= 0 or quote_price <= 0:
        raise ValueError("base_price and quote_price must be positive")
    if (
        threshold_low is not None
        and threshold_high is not None
        and threshold_low > threshold_high
    ):
        raise ValueError("threshold_low must be <= threshold_high")

    ratio = base_price / quote_price
    if threshold_low is not None and ratio < threshold_low:
        status = "BELOW_LOW"
    elif threshold_high is not None and ratio > threshold_high:
        status = "ABOVE_HIGH"
    elif threshold_low is not None or threshold_high is not None:
        status = "IN_RANGE"
    else:
        status = "NEUTRAL"

    distance_to_low_pct = (
        round(((ratio - threshold_low) / threshold_low) * 100.0, 4)
        if (threshold_low is not None and threshold_low > 0)
        else None
    )
    distance_to_high_pct = (
        round(((ratio - threshold_high) / threshold_high) * 100.0, 4)
        if (threshold_high is not None and threshold_high > 0)
        else None
    )

    return {
        "pair": f"{base_label}/{quote_label}",
        "base_label": base_label,
        "base_price": base_price,
        "quote_label": quote_label,
        "quote_price": quote_price,
        "ratio": ratio,
        "status": status,
        "threshold_low": threshold_low,
        "threshold_high": threshold_high,
        "distance_to_low_pct": distance_to_low_pct,
        "distance_to_high_pct": distance_to_high_pct,
    }
