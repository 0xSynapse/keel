"""Multi-currency FX normalization, live rate fetching, and resolution."""

from __future__ import annotations

import datetime as dt
import math
import urllib.parse
from typing import Any

from .http_client import http_get, to_float

FRANKFURTER_LATEST_URL = "https://api.frankfurter.dev/v1/latest"
YAHOO_FX_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{pair}=X?interval=1d&range=5d"

# Case-sensitive minor units where lowercase suffix distinguishes pence/cents/agorot from major ISO code.
_EXACT_MINOR_UNITS: dict[str, tuple[str, float]] = {
    "GBp": ("GBP", 100.0),
    "ZAc": ("ZAR", 100.0),
    "ILa": ("ILS", 100.0),
}

# Unambiguous minor-unit codes that do not collide with ISO 4217 major codes.
_UPPER_MINOR_UNITS: dict[str, tuple[str, float]] = {
    "GBX": ("GBP", 100.0),
    "ZAC": ("ZAR", 100.0),
    "ILX": ("ILS", 100.0),
}


def _split_currency_unit(currency: str) -> tuple[str, float]:
    """Return (major_iso_currency, minor_unit_divisor)."""
    raw = (currency or "USD").strip()
    if not raw:
        return "USD", 1.0
    if raw in _EXACT_MINOR_UNITS:
        return _EXACT_MINOR_UNITS[raw]
    up = raw.upper()
    if up in _UPPER_MINOR_UNITS:
        return _UPPER_MINOR_UNITS[up]
    return up, 1.0


def normalize_quote_currency(
    currency: str,
    raw_price: float | int | None = None,
) -> tuple[str, float | None]:
    """Normalize Yahoo minor-unit currencies (GBp/GBX, ZAc/ZAC, ILa/ILX) to major ISO code and price."""
    major_ccy, divisor = _split_currency_unit(currency)
    if raw_price is None:
        return major_ccy, None
    price_f = float(raw_price)
    return major_ccy, (price_f / divisor if divisor != 1.0 else price_f)


def _parse_quote_date(quote_date: str | None) -> dt.date | None:
    if not quote_date:
        return None
    text = str(quote_date).strip()
    if not text:
        return None
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError:
        return None


def _is_quote_stale(
    quote_date: str | None,
    max_age_days: int = 3,
    as_of_date: dt.date | None = None,
) -> bool:
    parsed = _parse_quote_date(quote_date)
    if parsed is None:
        return False
    ref_date = as_of_date or dt.datetime.now(dt.timezone.utc).date()
    return (ref_date - parsed).days > max_age_days


def fetch_fx_rates(
    base_currency: str = "USD",
    currencies: list[str] | None = None,
    allow_unofficial: bool = True,
) -> dict[str, Any]:
    """Fetch FX rates expressed as rate_to_base (1 QUOTE = rate_to_base BASE)."""
    base, _ = normalize_quote_currency(base_currency or "USD")
    today_str = dt.datetime.now(dt.timezone.utc).date().isoformat()

    requested: list[str] | None = None
    requested_set: set[str] | None = None
    if currencies is not None:
        seen: set[str] = set()
        requested = []
        for raw_ccy in currencies:
            if not raw_ccy or not str(raw_ccy).strip():
                continue
            ccy, _ = normalize_quote_currency(str(raw_ccy))
            if ccy not in seen:
                seen.add(ccy)
                requested.append(ccy)
        requested_set = seen

    rates_by_ccy: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    quote_date = today_str
    used_frankfurter = False
    used_yahoo = False

    # 1. Primary official source: Frankfurter (ECB reference mirror).
    # Frankfurter returns 1 BASE = X QUOTE, so rate_to_base (BASE per 1 QUOTE) = 1.0 / X.
    ff_url = f"{FRANKFURTER_LATEST_URL}?base={urllib.parse.quote(base)}"
    ff_data, ff_err = http_get(ff_url, timeout=12)
    if ff_err:
        errors.append(ff_err)
    elif isinstance(ff_data, dict) and isinstance(ff_data.get("rates"), dict):
        used_frankfurter = True
        if ff_data.get("date"):
            quote_date = str(ff_data["date"])
        for raw_q_ccy, raw_val in ff_data["rates"].items():
            q_ccy, _ = normalize_quote_currency(str(raw_q_ccy))
            if requested_set is not None and q_ccy not in requested_set and q_ccy != base:
                continue
            val_f = to_float(raw_val)
            if val_f is None or not math.isfinite(val_f) or val_f <= 0.0:
                continue
            rates_by_ccy[q_ccy] = {
                "quote_date": quote_date,
                "base_currency": base,
                "quote_currency": q_ccy,
                "rate_to_base": 1.0 / val_f,
                "source": "frankfurter_ecb",
            }
    else:
        errors.append(f"{ff_url} -> invalid Frankfurter payload")

    # Always include BASE -> BASE = 1.0 identity rate.
    rates_by_ccy[base] = {
        "quote_date": quote_date,
        "base_currency": base,
        "quote_currency": base,
        "rate_to_base": 1.0,
        "source": "identity",
    }

    # 2. Unofficial fallback: Yahoo Finance v8 chart ({CCY}{BASE}=X -> BASE per 1 CCY).
    if allow_unofficial and requested is not None:
        missing = [c for c in requested if c not in rates_by_ccy]
        for ccy in missing:
            pair = urllib.parse.quote(f"{ccy}{base}")
            y_url = YAHOO_FX_CHART_URL.format(pair=pair)
            y_data, y_err = http_get(y_url, timeout=12)
            if y_err:
                errors.append(y_err)
                continue
            results = (y_data.get("chart") or {}).get("result") if isinstance(y_data, dict) else None
            if not isinstance(results, list) or not results:
                errors.append(f"{y_url} -> empty chart result")
                continue
            res0 = results[0] or {}
            meta = res0.get("meta") or {}
            rate_val = to_float(meta.get("regularMarketPrice"))
            if rate_val is None:
                quotes = ((res0.get("indicators") or {}).get("quote") or [{}])[0]
                closes = [to_float(c) for c in (quotes.get("close") or [])]
                valid_closes = [c for c in closes if c is not None and math.isfinite(c) and c > 0.0]
                if valid_closes:
                    rate_val = valid_closes[-1]
            if rate_val is None or not math.isfinite(rate_val) or rate_val <= 0.0:
                errors.append(f"{y_url} -> missing regularMarketPrice")
                continue

            mkt_ts = meta.get("regularMarketTime")
            y_date = (
                dt.datetime.fromtimestamp(int(mkt_ts), tz=dt.timezone.utc).date().isoformat()
                if isinstance(mkt_ts, (int, float))
                else quote_date
            )
            used_yahoo = True
            rates_by_ccy[ccy] = {
                "quote_date": y_date,
                "base_currency": base,
                "quote_currency": ccy,
                "rate_to_base": rate_val,
                "source": "yahoo_finance_fx",
            }

    if requested is not None:
        unresolved = [c for c in requested if c not in rates_by_ccy]
        ok = len(unresolved) == 0 and (len(requested) > 0 or used_frankfurter)
    else:
        ok = used_frankfurter

    if used_frankfurter and used_yahoo:
        top_source = "frankfurter_ecb+yahoo_finance_fx"
    elif used_frankfurter:
        top_source = "frankfurter_ecb"
    elif used_yahoo:
        top_source = "yahoo_finance_fx"
    elif requested == [base]:
        top_source = "identity"
    else:
        top_source = "unavailable"

    return {
        "ok": ok,
        "base_currency": base,
        "quote_date": quote_date,
        "source": top_source,
        "rates": list(rates_by_ccy.values()),
        "errors": errors,
    }


def _normalize_cached_rates(
    cached_rates: dict[str, Any] | None,
    target_base: str,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Build (from_ccy, to_base_ccy) -> rate entry mapping from flexible cache structures."""
    if not cached_rates or not isinstance(cached_rates, dict):
        return {}

    entries: list[tuple[str, Any]] = []
    default_cache_base: str | None = None

    if isinstance(cached_rates.get("rates"), list):
        if cached_rates.get("base_currency"):
            default_cache_base, _ = _split_currency_unit(str(cached_rates["base_currency"]))
        for row in cached_rates["rates"]:
            if isinstance(row, dict) and row.get("quote_currency"):
                entries.append((str(row["quote_currency"]), row))
    else:
        for k, v in cached_rates.items():
            entries.append((str(k), v))

    # Infer implicit base when entries omit base_currency.
    if default_cache_base is None:
        for raw_k, val in entries:
            k_ccy, _ = _split_currency_unit(raw_k)
            if isinstance(val, dict) and val.get("base_currency"):
                default_cache_base, _ = _split_currency_unit(str(val["base_currency"]))
                break
            r_val = (
                to_float(val.get("rate_to_base") if val.get("rate_to_base") is not None else val.get("rate"))
                if isinstance(val, dict)
                else to_float(val)
            )
            if r_val == 1.0:
                default_cache_base = k_ccy
                break
        if default_cache_base is None:
            # If target_base itself appears as a non-1.0 entry, entries are likely USD-quoted.
            for raw_k, val in entries:
                k_ccy, _ = _split_currency_unit(raw_k)
                r_val = (
                    to_float(val.get("rate_to_base") if val.get("rate_to_base") is not None else val.get("rate"))
                    if isinstance(val, dict)
                    else to_float(val)
                )
                if k_ccy == target_base and r_val is not None and r_val != 1.0:
                    default_cache_base = "USD"
                    break
        if default_cache_base is None:
            default_cache_base = target_base

    edges: dict[tuple[str, str], dict[str, Any]] = {}
    for raw_k, val in entries:
        q_ccy, q_div = _split_currency_unit(raw_k)
        if isinstance(val, dict):
            raw_r = val.get("rate_to_base") if val.get("rate_to_base") is not None else val.get("rate")
            rate_f = to_float(raw_r)
            entry_base = (
                _split_currency_unit(str(val["base_currency"]))[0]
                if val.get("base_currency")
                else default_cache_base
            )
            q_date = str(val["quote_date"]) if val.get("quote_date") else None
            src = str(val.get("source") or "cache")
        else:
            rate_f = to_float(val)
            entry_base = default_cache_base
            q_date = None
            src = "cache"

        if rate_f is None or not math.isfinite(rate_f) or rate_f <= 0.0:
            continue
        # If cache key itself was a minor unit (e.g. GBp), normalize to major currency rate.
        major_rate = rate_f * q_div
        edges[(q_ccy, entry_base)] = {
            "rate_to_base": major_rate,
            "quote_date": q_date,
            "source": src,
        }
    return edges


def _lookup_edge_or_inverse(
    edges: dict[tuple[str, str], dict[str, Any]],
    from_ccy: str,
    to_ccy: str,
) -> dict[str, Any] | None:
    if (from_ccy, to_ccy) in edges:
        return edges[(from_ccy, to_ccy)]
    if (to_ccy, from_ccy) in edges:
        inv = edges[(to_ccy, from_ccy)]
        return {
            "rate_to_base": 1.0 / inv["rate_to_base"],
            "quote_date": inv["quote_date"],
            "source": f"{inv['source']}_inverse",
        }
    return None


def resolve_fx_rate(
    from_currency: str,
    base_currency: str = "USD",
    cached_rates: dict[str, Any] | None = None,
    allow_live: bool = False,
    allow_unofficial: bool = True,
    max_age_days: int = 3,
    as_of_date: dt.date | None = None,
) -> dict[str, Any]:
    """Resolve conversion multiplier rate_to_base (1 from_currency = rate_to_base base_currency)."""
    major_from, minor_divisor = _split_currency_unit(from_currency or "USD")
    major_base, _ = _split_currency_unit(base_currency or "USD")

    if major_from == major_base:
        return {
            "rate_to_base": 1.0 / minor_divisor,
            "source": "identity",
            "quote_date": None,
            "stale": False,
        }

    edges = _normalize_cached_rates(cached_rates, major_base)

    # 1. Direct or inverse cached lookup.
    hit = _lookup_edge_or_inverse(edges, major_from, major_base)
    if hit is not None:
        return {
            "rate_to_base": hit["rate_to_base"] / minor_divisor,
            "source": hit["source"],
            "quote_date": hit["quote_date"],
            "stale": _is_quote_stale(hit["quote_date"], max_age_days=max_age_days, as_of_date=as_of_date),
        }

    # 2. Triangulate via USD pivot if both legs are available in cache.
    if major_from != "USD" and major_base != "USD":
        leg_from = _lookup_edge_or_inverse(edges, major_from, "USD")
        leg_base = _lookup_edge_or_inverse(edges, major_base, "USD")
        if leg_from is not None and leg_base is not None:
            dates = [d for d in (leg_from["quote_date"], leg_base["quote_date"]) if d]
            oldest_date = min(dates) if dates else None
            stale = _is_quote_stale(
                leg_from["quote_date"], max_age_days=max_age_days, as_of_date=as_of_date
            ) or _is_quote_stale(
                leg_base["quote_date"], max_age_days=max_age_days, as_of_date=as_of_date
            )
            return {
                "rate_to_base": (leg_from["rate_to_base"] / leg_base["rate_to_base"]) / minor_divisor,
                "source": "triangulated_usd",
                "quote_date": oldest_date,
                "stale": stale,
            }

    # 3. Optional live fetch.
    if allow_live:
        live = fetch_fx_rates(
            base_currency=major_base,
            currencies=[major_from],
            allow_unofficial=allow_unofficial,
        )
        for row in live.get("rates") or []:
            if row.get("quote_currency") == major_from:
                q_date = row.get("quote_date")
                return {
                    "rate_to_base": float(row["rate_to_base"]) / minor_divisor,
                    "source": str(row.get("source") or live.get("source") or "live"),
                    "quote_date": q_date,
                    "stale": _is_quote_stale(q_date, max_age_days=max_age_days, as_of_date=as_of_date),
                }

    return {
        "rate_to_base": None,
        "source": "unavailable",
        "quote_date": None,
        "stale": False,
    }


def require_fx_rate_to_base(
    from_currency: str,
    base_currency: str = "USD",
    cached_rates: dict[str, Any] | None = None,
    *,
    allow_live: bool = True,
    allow_unofficial: bool = True,
) -> float:
    """Return a usable FX rate or raise ValueError when conversion is impossible."""
    resolved = resolve_fx_rate(
        from_currency,
        base_currency=base_currency,
        cached_rates=cached_rates,
        allow_live=allow_live,
        allow_unofficial=allow_unofficial,
    )
    rate = resolved.get("rate_to_base")
    try:
        rate_f = float(rate) if rate is not None else None
    except (TypeError, ValueError):
        rate_f = None
    if rate_f is None or not math.isfinite(rate_f) or rate_f <= 0.0:
        raise ValueError(
            f"FX rate unavailable for {from_currency}->{base_currency}; "
            f"run `keel fx sync --base {base_currency}` and retry"
        )
    return rate_f
