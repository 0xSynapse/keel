"""Live macro liquidity and market regime data adapters (stdlib only)."""

from __future__ import annotations

import datetime as dt
from typing import Any

from .adapters import fetch_equity_quote
from .http_client import http_get, to_float

TREASURY_TGA_URL = (
    "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/"
    "accounting/dts/operating_cash_balance?sort=-record_date&page[size]=15"
)
NYFED_RRP_BASE_URL = (
    "https://markets.newyorkfed.org/api/rp/reverserepo/propositions/search.json"
)
NYFED_SOMA_URL = "https://markets.newyorkfed.org/api/soma/summary.json"

DEFAULT_REGIME_MULTIPLIERS: dict[str, float] = {
    "Tightening": 0.7,
    "Neutral": 0.9,
    "Easing": 1.0,
}
DEFAULT_US2Y_HIGH_PCT = 4.25
DEFAULT_US2Y_LOW_PCT = 3.75


def _threshold_maps(
    risk_cfg: dict[str, Any] | None,
    macro_cfg: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    maps: list[dict[str, Any]] = []
    for cfg in (risk_cfg, macro_cfg):
        if not isinstance(cfg, dict):
            continue
        maps.append(cfg)
        nested = cfg.get("thresholds")
        if isinstance(nested, dict):
            maps.append(nested)
    return maps


def _resolve_us2y_bands(
    risk_cfg: dict[str, Any] | None = None,
    macro_cfg: dict[str, Any] | None = None,
) -> tuple[float, float]:
    high = DEFAULT_US2Y_HIGH_PCT
    low = DEFAULT_US2Y_LOW_PCT
    for src in _threshold_maps(risk_cfg, macro_cfg):
        high_val = to_float(src.get("us2y_yield_high_pct"))
        low_val = to_float(src.get("us2y_yield_low_pct"))
        if high_val is not None:
            high = high_val
        if low_val is not None:
            low = low_val
    return high, low

SOMA_COMPONENT_FIELDS = (
    "bills",
    "notesbonds",
    "frn",
    "tips",
    "tipsInflationCompensation",
    "agencies",
    "mbs",
    "cmbs",
)


def fetch_treasury_tga(errors: list[str]) -> tuple[float | None, str | None]:
    """Fetch latest Treasury General Account (TGA) balance in USD and record date.

    Fiscal Data DTS returns balances in millions of USD. Newer DTS schemas
    store the closing balance in ``open_today_bal`` on the ``Closing Balance``
    row while leaving ``close_today_bal`` as ``"null"``, so we check
    ``close_today_bal`` first and fall back to ``open_today_bal`` on the
    closing-balance row, then to the opening-balance row.
    """
    raw, err = http_get(TREASURY_TGA_URL, timeout=15)
    if err:
        errors.append(err)
        return None, None

    rows = (raw or {}).get("data") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        errors.append(f"{TREASURY_TGA_URL} -> missing 'data' list")
        return None, None

    for row in rows:
        if not isinstance(row, dict):
            continue
        acct = str(row.get("account_type") or "")
        if "Treasury General Account (TGA) Closing Balance" in acct:
            val_m = to_float(row.get("close_today_bal"))
            if val_m is None:
                val_m = to_float(row.get("open_today_bal"))
            if val_m is not None:
                return round(val_m * 1_000_000.0, 2), row.get("record_date")

    for row in rows:
        if not isinstance(row, dict):
            continue
        acct = str(row.get("account_type") or "")
        if "Treasury General Account (TGA) Opening Balance" in acct:
            val_m = to_float(row.get("open_today_bal"))
            if val_m is not None:
                return round(val_m * 1_000_000.0, 2), row.get("record_date")

    errors.append(f"{TREASURY_TGA_URL} -> no numeric TGA balance row found")
    return None, None


def fetch_nyfed_rrp(
    errors: list[str], today: dt.date | None = None
) -> tuple[float | None, str | None]:
    """Fetch latest NY Fed Overnight Reverse Repo (ON RRP) accepted USD and date."""
    ref_date = today or dt.datetime.now(dt.timezone.utc).date()
    start_date = (ref_date - dt.timedelta(days=21)).isoformat()
    url = f"{NYFED_RRP_BASE_URL}?startDate={start_date}"

    raw, err = http_get(url, timeout=15)
    if err:
        errors.append(err)
        return None, None

    ops = ((raw or {}).get("repo") or {}).get("operations") if isinstance(raw, dict) else None
    if not isinstance(ops, list):
        errors.append(f"{url} -> missing 'repo.operations' list")
        return None, None

    for op in ops:
        if not isinstance(op, dict):
            continue
        if op.get("operationType") == "Reverse Repo":
            amt = to_float(op.get("totalAmtAccepted"))
            if amt is not None:
                return round(amt, 2), op.get("operationDate")

    errors.append(f"{url} -> no Reverse Repo operation found")
    return None, None


def fetch_nyfed_soma(errors: list[str]) -> tuple[float | None, str | None]:
    """Fetch latest NY Fed SOMA total holdings in USD and asOfDate."""
    raw, err = http_get(NYFED_SOMA_URL, timeout=15)
    if err:
        errors.append(err)
        return None, None

    summary = ((raw or {}).get("soma") or {}).get("summary") if isinstance(raw, dict) else None
    if not isinstance(summary, list) or not summary:
        errors.append(f"{NYFED_SOMA_URL} -> missing or empty 'soma.summary'")
        return None, None

    latest = summary[-1]
    if not isinstance(latest, dict):
        errors.append(f"{NYFED_SOMA_URL} -> invalid latest summary entry")
        return None, None

    total = to_float(latest.get("total"))
    if total is None:
        parts = [to_float(latest.get(k)) for k in SOMA_COMPONENT_FIELDS]
        numeric_parts = [p for p in parts if p is not None]
        if numeric_parts:
            total = sum(numeric_parts)

    if total is None:
        errors.append(f"{NYFED_SOMA_URL} -> no numeric SOMA total or components")
        return None, latest.get("asOfDate")

    return round(total, 2), latest.get("asOfDate")


def fetch_yahoo_macro_rates(errors: list[str]) -> dict[str, Any]:
    """Fetch MOVE, DXY, US10Y, and US2Y proxy rates from Yahoo Finance."""
    specs = (
        ("^MOVE", "move_index"),
        ("DX-Y.NYB", "dxy"),
        ("^TNX", "us10y_pct"),
        ("2YY=F", "us2y_pct"),
    )
    out: dict[str, Any] = {
        "move_index": None,
        "dxy": None,
        "us10y_pct": None,
        "us2y_pct": None,
        "timestamps": {},
    }
    for symbol, field in specs:
        quote = fetch_equity_quote(symbol, errors)
        if not quote:
            continue
        price = to_float(quote.get("price"))
        if field == "us2y_pct":
            if price is not None and 0.1 < price < 20.0:
                out[field] = round(price, 4)
            else:
                out[field] = None
        else:
            out[field] = round(price, 4) if price is not None else None
        if quote.get("regular_market_time"):
            out["timestamps"][field] = quote["regular_market_time"]
    return out


def classify_macro_regime(
    us2y_pct: float | None,
    move_index: float | None,
    net_liquidity_delta_30d: float | None = None,
    risk_cfg: dict[str, Any] | None = None,
    macro_cfg: dict[str, Any] | None = None,
) -> tuple[str, float, list[str]]:
    """Classify macro liquidity/rate regime and return (regime, multiplier, reasons)."""
    multipliers = dict(DEFAULT_REGIME_MULTIPLIERS)
    raw_mults = (risk_cfg or {}).get("regime_multipliers")
    if isinstance(raw_mults, dict):
        for key in DEFAULT_REGIME_MULTIPLIERS:
            val = to_float(raw_mults.get(key))
            if val is not None:
                multipliers[key] = val

    us2y_high, us2y_low = _resolve_us2y_bands(risk_cfg, macro_cfg)
    tight_rate = us2y_pct is not None and us2y_pct >= us2y_high
    tight_liq = (
        move_index is not None
        and move_index >= 100
        and net_liquidity_delta_30d is not None
        and net_liquidity_delta_30d < 0
    )

    reasons: list[str] = []
    if tight_rate or tight_liq:
        if tight_rate and us2y_pct is not None:
            reasons.append(f"US 2Y yield {us2y_pct:.2f}% >= {us2y_high:.2f}%")
        if tight_liq and move_index is not None and net_liquidity_delta_30d is not None:
            reasons.append(
                f"MOVE {move_index:.1f} >= 100 with 30d net liquidity delta {net_liquidity_delta_30d:+,.0f} USD"
            )
        return "Tightening", multipliers["Tightening"], reasons

    easing_rate = us2y_pct is not None and us2y_pct < us2y_low
    easing_move = move_index is None or move_index < 90
    easing_liq = net_liquidity_delta_30d is None or net_liquidity_delta_30d >= 0
    if easing_rate and easing_move and easing_liq:
        assert us2y_pct is not None
        reasons.append(f"US 2Y yield {us2y_pct:.2f}% < {us2y_low:.2f}%")
        if move_index is not None:
            reasons.append(f"MOVE {move_index:.1f} < 90")
        if net_liquidity_delta_30d is not None:
            reasons.append(f"30d net liquidity delta {net_liquidity_delta_30d:+,.0f} USD >= 0")
        return "Easing", multipliers["Easing"], reasons

    if us2y_pct is None:
        reasons.append("US 2Y yield unavailable")
    else:
        reasons.append(
            f"US 2Y yield {us2y_pct:.2f}% in neutral band [{us2y_low:.2f}%, {us2y_high:.2f}%) or offset"
        )
    if move_index is not None and move_index >= 90:
        reasons.append(f"MOVE {move_index:.1f} >= 90")
    if net_liquidity_delta_30d is not None and net_liquidity_delta_30d < 0:
        reasons.append(f"30d net liquidity delta {net_liquidity_delta_30d:+,.0f} USD < 0")
    return "Neutral", multipliers["Neutral"], reasons


def _extract_prev_us2y(prev_snapshot: dict[str, Any] | None) -> float | None:
    if not isinstance(prev_snapshot, dict):
        return None
    macro_block = prev_snapshot.get("macro")
    source = macro_block if isinstance(macro_block, dict) else prev_snapshot
    for key in ("us2y_pct", "us2y_yield_pct"):
        val = to_float(source.get(key))
        if val is not None:
            return val
    return None


def fetch_live_macro(
    prev_snapshot: dict[str, Any] | None = None,
    prev_30d_net_liq: float | None = None,
    risk_cfg: dict[str, Any] | None = None,
    errors: list[str] | None = None,
    macro_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fetch live Fed/Treasury net liquidity + rates and classify macro regime."""
    errs = errors if errors is not None else []
    now_utc = dt.datetime.now(dt.timezone.utc)

    tga_usd, tga_date = fetch_treasury_tga(errs)
    rrp_usd, rrp_date = fetch_nyfed_rrp(errs, today=now_utc.date())
    soma_usd, soma_date = fetch_nyfed_soma(errs)
    rates = fetch_yahoo_macro_rates(errs)

    us2y_pct = to_float(rates.get("us2y_pct"))
    us2y_source: str | None = "yahoo:2YY=F" if us2y_pct is not None else None
    if us2y_pct is None:
        fallback_2y = _extract_prev_us2y(prev_snapshot)
        if fallback_2y is not None:
            us2y_pct = fallback_2y
            us2y_source = "prev_snapshot"

    if soma_usd is not None and tga_usd is not None and rrp_usd is not None:
        net_liquidity_usd: float | None = round(soma_usd - tga_usd - rrp_usd, 2)
    else:
        net_liquidity_usd = None

    prev_30d_val = to_float(prev_30d_net_liq)
    if net_liquidity_usd is not None and prev_30d_val is not None:
        net_liquidity_delta_30d: float | None = round(net_liquidity_usd - prev_30d_val, 2)
    else:
        net_liquidity_delta_30d = None

    move_index = to_float(rates.get("move_index"))
    regime, regime_multiplier, regime_reasons = classify_macro_regime(
        us2y_pct=us2y_pct,
        move_index=move_index,
        net_liquidity_delta_30d=net_liquidity_delta_30d,
        risk_cfg=risk_cfg,
        macro_cfg=macro_cfg,
    )

    return {
        "snapshot_date": now_utc.strftime("%Y-%m-%d"),
        "captured_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "soma_usd": soma_usd,
        "soma_date": soma_date,
        "tga_usd": tga_usd,
        "tga_date": tga_date,
        "rrp_usd": rrp_usd,
        "rrp_date": rrp_date,
        "net_liquidity_usd": net_liquidity_usd,
        "net_liquidity_delta_30d": net_liquidity_delta_30d,
        "us2y_pct": us2y_pct,
        "us2y_source": us2y_source,
        "us10y_pct": to_float(rates.get("us10y_pct")),
        "move_index": move_index,
        "dxy": to_float(rates.get("dxy")),
        "regime": regime,
        "regime_multiplier": regime_multiplier,
        "regime_reasons": regime_reasons,
        "errors": list(errs),
        "raw_json": {
            "rates": rates,
            "components": {
                "soma": {"usd": soma_usd, "date": soma_date},
                "tga": {"usd": tga_usd, "date": tga_date},
                "rrp": {"usd": rrp_usd, "date": rrp_date},
            },
        },
    }
