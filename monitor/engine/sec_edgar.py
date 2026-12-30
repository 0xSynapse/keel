"""SEC EDGAR ticker resolution and XBRL companyfacts fundamental extraction."""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import tempfile
import time
from typing import Any

from .http_client import http_get, to_float

SEC_UA_REQUIRED_MSG = (
    "SEC EDGAR requires KEEL_SEC_USER_AGENT (legacy PMON_SEC_USER_AGENT is also accepted). "
    "Set an organizational User-Agent with a contact email, for example: "
    "'Example Research research@example.com'."
)
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_COMPANYFACTS_URL_TMPL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"

REVENUE_TAGS = (
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "SalesRevenueNet",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
)
OP_INCOME_TAGS = ("OperatingIncomeLoss",)
OCF_TAGS = (
    "NetCashProvidedByUsedInOperatingActivities",
    "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
)
CAPEX_TAGS = (
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsToAcquireProductiveAssets",
    "CapitalExpendituresIncurredButNotYetPaid",
)
CASH_TAGS = (
    "CashCashEquivalentsAndShortTermInvestments",
    "CashAndCashEquivalentsAtCarryingValue",
)
DEBT_GRANULAR_TAGS = (
    "LongTermDebtNoncurrent",
    "LongTermDebtCurrent",
    "ShortTermBorrowings",
)
DEBT_SUMMARY_TAGS = (
    "LongTermDebt",
    "DebtCurrent",
)


def _parse_date(date_str: str | None) -> dt.date | None:
    if not date_str or not isinstance(date_str, str):
        return None
    try:
        return dt.date.fromisoformat(date_str[:10])
    except ValueError:
        return None


def _ticker_variants(ticker: str) -> list[str]:
    clean = ticker.strip().upper()
    if not clean:
        return []
    variants = [clean]
    if "." in clean:
        variants.append(clean.replace(".", "-"))
    if "-" in clean:
        variants.append(clean.replace("-", "."))
    return list(dict.fromkeys(variants))


def resolve_sec_user_agent() -> str:
    """Return the configured SEC EDGAR User-Agent, or raise if none is set."""
    ua = (
        os.environ.get("KEEL_SEC_USER_AGENT")
        or os.environ.get("PMON_SEC_USER_AGENT")
        or ""
    ).strip()
    if not ua:
        raise ValueError(SEC_UA_REQUIRED_MSG)
    return ua


def default_sec_cache_path() -> pathlib.Path:
    """Resolve user-private SEC ticker cache path under $KEEL_HOME/cache/sec_tickers.json."""
    keel_home = (os.environ.get("KEEL_HOME") or os.environ.get("PMON_HOME") or "").strip()
    base = pathlib.Path(keel_home).expanduser() if keel_home else (pathlib.Path.home() / ".keel")
    return base / "cache" / "sec_tickers.json"


def _atomic_write_json(path: pathlib.Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_ticker_map(
    cache_path: pathlib.Path,
    max_age_days: int,
    errors: list[str] | None,
) -> dict[str, dict[str, str]] | None:
    raw: Any = None
    if cache_path.is_file():
        age_sec = time.time() - cache_path.stat().st_mtime
        if age_sec < max(0, max_age_days) * 86400:
            try:
                raw = json.loads(cache_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raw = None

    if raw is None:
        fetched, err = http_get(SEC_TICKERS_URL, timeout=20, user_agent=resolve_sec_user_agent())
        if err or not isinstance(fetched, (dict, list)):
            if errors is not None and err:
                errors.append(err)
            return None
        raw = fetched
        try:
            _atomic_write_json(cache_path, raw)
        except OSError as exc:
            if errors is not None:
                errors.append(f"SEC ticker cache write failed: {exc}")

    entries = raw.values() if isinstance(raw, dict) else raw
    if not isinstance(entries, (list, dict)) and not hasattr(entries, "__iter__"):
        return None

    ticker_map: dict[str, dict[str, str]] = {}
    for row in entries:
        if not isinstance(row, dict):
            continue
        sym = str(row.get("ticker") or "").strip().upper()
        cik_raw = row.get("cik_str")
        if not sym or cik_raw is None:
            continue
        try:
            cik = f"{int(cik_raw):010d}"
        except (TypeError, ValueError):
            continue
        ticker_map[sym] = {
            "cik": cik,
            "ticker": sym,
            "title": str(row.get("title") or "").strip(),
        }
    return ticker_map


def resolve_ticker_to_cik(
    ticker: str,
    errors: list[str] | None = None,
    cache_path: str | pathlib.Path | None = None,
    max_age_days: int = 7,
) -> dict[str, str] | None:
    """Resolve an equity ticker (e.g. NVDA, BRK.B, BRK-B) to a 10-digit SEC CIK."""
    variants = _ticker_variants(ticker)
    if not variants:
        return None
    resolved_cache = (
        pathlib.Path(cache_path).expanduser()
        if cache_path is not None
        else default_sec_cache_path()
    )
    ticker_map = _load_ticker_map(resolved_cache, max_age_days, errors)
    if not ticker_map:
        return None
    for variant in variants:
        if variant in ticker_map:
            return dict(ticker_map[variant])
    if errors is not None:
        errors.append(f"SEC ticker not found: {ticker}")
    return None


def _is_form_family(form: str | None, prefix: str) -> bool:
    if not form:
        return False
    up = form.strip().upper()
    return up == prefix or up.startswith(f"{prefix}/")


def _dedup_duration_facts(entries: list[dict[str, Any]], form_prefix: str) -> list[dict[str, Any]]:
    """Keep the latest-filed entry per (start, end) for the requested SEC form family."""
    best_by_span: dict[tuple[str, str], dict[str, Any]] = {}
    for row in entries:
        if not isinstance(row, dict):
            continue
        if not _is_form_family(row.get("form"), form_prefix):
            continue
        start_s = row.get("start")
        end_s = row.get("end")
        start_d = _parse_date(start_s)
        end_d = _parse_date(end_s)
        val = to_float(row.get("val"))
        if start_d is None or end_d is None or val is None or end_d <= start_d:
            continue
        key = (start_d.isoformat(), end_d.isoformat())
        filed = str(row.get("filed") or "")
        prev = best_by_span.get(key)
        if prev is None or filed >= prev["filed"]:
            best_by_span[key] = {
                "start": start_d,
                "end": end_d,
                "days": (end_d - start_d).days,
                "val": val,
                "filed": filed,
                "form": str(row.get("form") or ""),
            }
    return list(best_by_span.values())


def _extract_duration_tag(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Extract TTM (via FY + YTD_curr - YTD_prior) or latest FY value for one XBRL tag."""
    fy_rows = [r for r in _dedup_duration_facts(entries, "10-K") if 320 <= r["days"] <= 380]
    if not fy_rows:
        return None
    fy_rows.sort(key=lambda r: (r["end"], r["filed"]))
    latest_fy = fy_rows[-1]
    fy_end: dt.date = latest_fy["end"]

    q_rows = _dedup_duration_facts(entries, "10-Q")
    # Candidate current-year YTD rows strictly after latest 10-K end, starting near new FY start.
    ytd_curr_candidates = [
        r
        for r in q_rows
        if r["end"] > fy_end
        and r["days"] < 320
        and -7 <= (r["start"] - (fy_end + dt.timedelta(days=1))).days <= 14
    ]
    if ytd_curr_candidates:
        ytd_curr_candidates.sort(key=lambda r: (r["end"], r["days"], r["filed"]))
        ytd_curr = ytd_curr_candidates[-1]
        # Match prior-year YTD with comparable end (~1 year earlier) and duration (+-10 days).
        prior_candidates = [
            r
            for r in q_rows
            if 345 <= (ytd_curr["end"] - r["end"]).days <= 385
            and abs(r["days"] - ytd_curr["days"]) <= 10
        ]
        if prior_candidates:
            prior_candidates.sort(
                key=lambda r: (
                    abs(r["days"] - ytd_curr["days"]),
                    abs((ytd_curr["end"] - r["end"]).days - 365),
                )
            )
            ytd_prior = prior_candidates[0]
            ttm_val = latest_fy["val"] + ytd_curr["val"] - ytd_prior["val"]
            return {
                "value": ttm_val,
                "period_basis": "TTM",
                "fiscal_end": ytd_curr["end"].isoformat(),
                "fy_end": fy_end.isoformat(),
            }

    return {
        "value": latest_fy["val"],
        "period_basis": "FY",
        "fiscal_end": fy_end.isoformat(),
        "fy_end": fy_end.isoformat(),
    }


def _select_duration_metric(
    us_gaap: dict[str, Any], tags: tuple[str, ...]
) -> dict[str, Any] | None:
    """Pick the most recent duration metric across candidate XBRL tags (priority tie-break)."""
    candidates: list[tuple[int, dict[str, Any], str]] = []
    for priority_idx, tag in enumerate(tags):
        usd_entries = (((us_gaap.get(tag) or {}).get("units") or {}).get("USD") or [])
        if not isinstance(usd_entries, list):
            continue
        parsed = _extract_duration_tag(usd_entries)
        if parsed is not None:
            candidates.append((priority_idx, parsed, tag))
    if not candidates:
        return None
    # Latest fiscal_end wins so legacy ASC-605 tags do not shadow active ASC-606 tags;
    # ties break by TTM over FY, then by tag priority order.
    candidates.sort(
        key=lambda item: (
            item[1]["fiscal_end"],
            1 if item[1]["period_basis"] == "TTM" else 0,
            -item[0],
        ),
        reverse=True,
    )
    _, best, best_tag = candidates[0]
    best["tag"] = best_tag
    return best


def _latest_instant_series(
    section: dict[str, Any], tag: str, unit: str = "USD"
) -> dict[str, dict[str, Any]]:
    """Return latest-filed instant value per end date for a tag and unit."""
    raw = (((section.get(tag) or {}).get("units") or {}).get(unit) or [])
    if not isinstance(raw, list):
        return {}
    by_end: dict[str, dict[str, Any]] = {}
    for row in raw:
        if not isinstance(row, dict):
            continue
        form = str(row.get("form") or "").upper()
        if form and not (_is_form_family(form, "10-K") or _is_form_family(form, "10-Q")):
            continue
        end_d = _parse_date(row.get("end"))
        val = to_float(row.get("val"))
        if end_d is None or val is None:
            continue
        end_key = end_d.isoformat()
        filed = str(row.get("filed") or "")
        prev = by_end.get(end_key)
        if prev is None or filed >= prev["filed"]:
            by_end[end_key] = {"end": end_key, "val": val, "filed": filed}
    return by_end


def _extract_latest_cash(us_gaap: dict[str, Any]) -> float | None:
    best: tuple[str, int, float] | None = None
    for idx, tag in enumerate(CASH_TAGS):
        series = _latest_instant_series(us_gaap, tag, unit="USD")
        if not series:
            continue
        latest_end = max(series.keys())
        cand = (latest_end, -idx, series[latest_end]["val"])
        if best is None or cand[:2] > best[:2]:
            best = cand
    return best[2] if best is not None else None


def _extract_latest_debt(us_gaap: dict[str, Any]) -> float:
    """Extract total debt while avoiding double counting between summary and split tags."""
    granular_series = {tag: _latest_instant_series(us_gaap, tag, "USD") for tag in DEBT_GRANULAR_TAGS}
    summary_series = {tag: _latest_instant_series(us_gaap, tag, "USD") for tag in DEBT_SUMMARY_TAGS}

    def _aligned_sum(series_map: dict[str, dict[str, dict[str, Any]]]) -> tuple[str | None, float]:
        all_ends = [end for s in series_map.values() for end in s.keys()]
        if not all_ends:
            return None, 0.0
        latest_end = max(all_ends)
        total = sum(s[latest_end]["val"] for s in series_map.values() if latest_end in s)
        return latest_end, max(0.0, total)

    g_end, g_total = _aligned_sum(granular_series)
    s_end, s_total = _aligned_sum(summary_series)

    if g_end and s_end:
        if g_end > s_end:
            return g_total
        if s_end > g_end:
            return s_total
        # Prefer granular split when LongTermDebtNoncurrent is reported at latest_end.
        if g_end in granular_series["LongTermDebtNoncurrent"]:
            return g_total
        if s_end in summary_series["LongTermDebt"]:
            return s_total
        return g_total
    if g_end:
        return g_total
    if s_end:
        return s_total
    return 0.0


def _extract_shares_outstanding(
    us_gaap: dict[str, Any], dei: dict[str, Any]
) -> float | None:
    dei_series = _latest_instant_series(dei, "EntityCommonStockSharesOutstanding", unit="shares")
    gaap_common = _latest_instant_series(us_gaap, "CommonStockSharesOutstanding", unit="shares")
    gaap_diluted = _latest_instant_series(
        us_gaap, "WeightedAverageNumberOfDilutedSharesOutstanding", unit="shares"
    )

    best_dei = max(dei_series.items()) if dei_series else None
    best_common = max(gaap_common.items()) if gaap_common else None
    best_diluted = max(gaap_diluted.items()) if gaap_diluted else None

    if best_dei is not None:
        dei_date = _parse_date(best_dei[0])
        other_dates = [
            d for d in (_parse_date(best_common[0]) if best_common else None, _parse_date(best_diluted[0]) if best_diluted else None) if d is not None
        ]
        # Cover-page DEI share counts are often dated a few weeks after period end,
        # so prefer DEI unless it is materially stale (>45 days older) vs GAAP shares.
        if dei_date is not None and (not other_dates or dei_date >= max(other_dates) - dt.timedelta(days=45)):
            return best_dei[1]["val"]

    if best_common is not None and best_diluted is not None:
        return best_common[1]["val"] if best_common[0] >= best_diluted[0] else best_diluted[1]["val"]
    if best_common is not None:
        return best_common[1]["val"]
    if best_diluted is not None:
        return best_diluted[1]["val"]
    return best_dei[1]["val"] if best_dei is not None else None


def fetch_sec_fundamentals(
    ticker: str, errors: list[str] | None = None
) -> dict[str, Any] | None:
    """Fetch and parse SEC EDGAR XBRL companyfacts into TTM/FY equity fundamentals."""
    user_agent = resolve_sec_user_agent()
    resolved = resolve_ticker_to_cik(ticker, errors=errors)
    if not resolved:
        return None
    cik = resolved["cik"]
    url = SEC_COMPANYFACTS_URL_TMPL.format(cik=cik)
    raw, err = http_get(url, timeout=25, user_agent=user_agent)
    if err or not isinstance(raw, dict):
        if errors is not None and err:
            errors.append(err)
        return None

    facts = raw.get("facts") or {}
    us_gaap = facts.get("us-gaap") or {}
    dei = facts.get("dei") or {}

    rev_info = _select_duration_metric(us_gaap, REVENUE_TAGS)
    opinc_info = _select_duration_metric(us_gaap, OP_INCOME_TAGS)
    ocf_info = _select_duration_metric(us_gaap, OCF_TAGS)
    capex_info = _select_duration_metric(us_gaap, CAPEX_TAGS)

    revenue = rev_info["value"] if rev_info else None
    operating_income = opinc_info["value"] if opinc_info else None
    ocf = ocf_info["value"] if ocf_info else None
    # In US GAAP XBRL, PaymentsToAcquirePropertyPlantAndEquipment is reported as a positive
    # cash outflow; take abs() defensively in case a filer emits a negative sign.
    capex = abs(capex_info["value"]) if capex_info else None
    fcf = (ocf - capex) if (ocf is not None and capex is not None) else None

    primary_period = rev_info or ocf_info or opinc_info or capex_info
    period_basis = primary_period["period_basis"] if primary_period else None
    fiscal_end = primary_period["fiscal_end"] if primary_period else None

    cash = _extract_latest_cash(us_gaap)
    total_debt = _extract_latest_debt(us_gaap)
    net_debt = (total_debt - cash) if cash is not None else None
    shares_outstanding = _extract_shares_outstanding(us_gaap, dei)

    op_margin_pct = (
        round((operating_income / revenue) * 100.0, 2)
        if (operating_income is not None and revenue is not None and revenue > 0)
        else None
    )
    fcf_margin_pct = (
        round((fcf / revenue) * 100.0, 2)
        if (fcf is not None and revenue is not None and revenue > 0)
        else None
    )

    return {
        "cik": cik,
        "company_name": str(raw.get("entityName") or resolved.get("title") or "").strip(),
        "ticker": resolved["ticker"],
        "period_basis": period_basis,
        "fiscal_end": fiscal_end,
        "revenue": revenue,
        "operating_income": operating_income,
        "ocf": ocf,
        "capex": capex,
        "fcf": fcf,
        "cash": cash,
        "total_debt": total_debt,
        "net_debt": net_debt,
        "shares_outstanding": shares_outstanding,
        "op_margin_pct": op_margin_pct,
        "fcf_margin_pct": fcf_margin_pct,
    }
