"""Research Brief, Context Vault builder, and Hybrid Adversarial Debate engine."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .http_client import LOCAL_HOSTS, SSL_CTX, http_post_json, to_float, validate_url_egress
from .rules import _fmt_num, compute_earnings_countdown, compute_unlock_countdown

_SENSITIVE_KEY_EXACT = frozenset(
    {
        "qty",
        "quantity",
        "shares",
        "units",
        "avg_cost",
        "avg_cost_usd",
        "average_cost",
        "cost_basis",
        "cost_basis_usd",
        "total_cost_usd",
        "cash_balance",
        "cash_balance_usd",
        "cash_usd",
        "available_cash_usd",
        "position_usd",
        "position_size",
        "position_size_usd",
        "position_value",
        "position_value_usd",
        "market_value_usd",
        "holdings",
        "holdings_usd",
        "holding_usd",
        "portfolio_usd",
        "portfolio_value",
        "portfolio_value_usd",
        "positions",
        "pnl_usd",
        "unrealized_pnl_usd",
        "realized_pnl_usd",
        "nav_usd",
        "account_balance",
        "account_balance_usd",
    }
)

_SENSITIVE_KEY_RE = re.compile(
    r"(^|_)(qty|quantity|avg_cost|cost_basis|cash_balance|position_size|"
    r"position_value|position_usd|holdings?|portfolio_value|unrealized_pnl|"
    r"realized_pnl)(_|$)",
    re.IGNORECASE,
)

GEMINI_DEFAULT_MODEL = "gemini-2.5-flash"
ANTHROPIC_DEFAULT_MODEL = "claude-sonnet-4-20250514"
OPENAI_DEFAULT_MODEL = "gpt-4o-mini"


def _is_sensitive_key(key: str) -> bool:
    k = key.strip().lower()
    return k in _SENSITIVE_KEY_EXACT or bool(_SENSITIVE_KEY_RE.search(k))


def _strip_sensitive_fields(obj: Any) -> Any:
    """Recursively remove portfolio quantity, cost basis, cash balance, and USD position fields."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if _is_sensitive_key(str(k)):
                continue
            cleaned[k] = _strip_sensitive_fields(v)
        return cleaned
    if isinstance(obj, list):
        return [_strip_sensitive_fields(item) for item in obj]
    return obj


def _classify_level_kind(key: str) -> str:
    k = key.lower()
    if any(tok in k for tok in ("alert", "stop", "invalidation", "warn")):
        return "ALERT"
    if any(tok in k for tok in ("trim", "sell", "target", "breakout", "resist")):
        return "TRIM"
    if any(tok in k for tok in ("buy", "support", "accum", "entry", "dip")):
        return "BUY"
    return "ALERT"


def compute_nearest_price_level(
    price: float | None,
    thresholds: dict[str, Any] | None = None,
    price_levels: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Find the closest configured BUY/TRIM/ALERT level and signed percentage distance."""
    if price is None or price <= 0:
        return None
    th = thresholds or {}
    lvls = dict(price_levels or th.get("price_levels") or th.get("price_levels_usd") or {})
    candidates: list[tuple[str, str, float]] = []

    for key, val in lvls.items():
        num = to_float(val)
        if num is not None and num > 0:
            candidates.append((_classify_level_kind(str(key)), str(key), num))

    for flat_key in (
        "price_breakout",
        "price_breakout_usd",
        "buy",
        "trim",
        "alert",
        "stop",
        "support_1",
        "breakout_1",
    ):
        if flat_key in th:
            num = to_float(th.get(flat_key))
            if num is not None and num > 0:
                candidates.append((_classify_level_kind(flat_key), flat_key, num))

    zone = th.get("price_accumulation_zone") or th.get("price_accumulation_zone_usd")
    if isinstance(zone, list) and len(zone) == 2:
        lo = to_float(zone[0])
        hi = to_float(zone[1])
        if lo is not None and lo > 0:
            candidates.append(("BUY", "zone_low", lo))
        if hi is not None and hi > 0:
            candidates.append(("BUY", "zone_high", hi))

    if not candidates:
        return None

    deduped: list[tuple[str, str, float]] = list(dict.fromkeys(candidates))
    best_entry: tuple[float, str, str, float, float] | None = None
    for kind, label, lvl in deduped:
        dist_pct = round((lvl / float(price) - 1.0) * 100.0, 2)
        score = (abs(dist_pct), kind, label)
        if best_entry is None or score < (abs(best_entry[0]), best_entry[1], best_entry[2]):
            best_entry = (dist_pct, kind, label, lvl, abs(dist_pct))

    if best_entry is None:
        return None
    dist_pct, kind, label, lvl, _ = best_entry
    return {
        "kind": kind,
        "label": label,
        "level": lvl,
        "distance_pct": dist_pct,
    }


def _unwrap_live_asset(asset_id: str, live_data: dict[str, Any] | None) -> dict[str, Any]:
    if not live_data or not isinstance(live_data, dict):
        return {}
    if "spot" not in live_data and isinstance(live_data.get("assets"), dict):
        assets_map = live_data["assets"]
        if asset_id in assets_map and isinstance(assets_map[asset_id], dict):
            return assets_map[asset_id]
    return live_data


def _extract_github_highlights(live: dict[str, Any]) -> list[dict[str, Any]]:
    repos: list[dict[str, Any]] = []
    raw_repos = live.get("github_repos")
    if isinstance(raw_repos, list) and raw_repos:
        repos = [r for r in raw_repos if isinstance(r, dict)]
    elif isinstance(live.get("github"), dict):
        repos = [live["github"]]

    highlights: list[dict[str, Any]] = []
    for r in repos:
        commits = []
        for c in (r.get("commits") or [])[:5]:
            if isinstance(c, dict):
                commits.append(
                    {
                        "sha": str(c.get("sha") or "")[:10],
                        "message": (c.get("message") or "").splitlines()[0][:160],
                        "date": c.get("date"),
                    }
                )
        highlights.append(
            {
                "repo": r.get("repo"),
                "latest_commit_sha": str(r.get("latest_commit_sha") or "")[:10] or None,
                "recent_commits": commits,
                "status_rows": list(r.get("readme_status_rows") or [])[:10],
            }
        )
    return highlights


def _extract_forum_highlights(live: dict[str, Any]) -> dict[str, Any]:
    forums: list[dict[str, Any]] = []
    raw_forums = live.get("forums")
    if isinstance(raw_forums, list) and raw_forums:
        forums = [f for f in raw_forums if isinstance(f, dict)]
    elif isinstance(live.get("forum"), dict):
        forums = [live["forum"]]

    topics: list[dict[str, Any]] = []
    for fm in forums:
        furl = fm.get("url")
        for t in (fm.get("topics") or [])[:5]:
            if isinstance(t, dict):
                topics.append(
                    {
                        "id": t.get("id"),
                        "title": t.get("title"),
                        "posts_count": t.get("posts_count"),
                        "url": t.get("url") or furl,
                    }
                )

    diffs = live.get("diffs") if isinstance(live.get("diffs"), dict) else {}
    return {
        "topics": topics[:10],
        "keyword_hits": list(diffs.get("forum_keyword_hits") or [])[:10],
        "new_topics": list(diffs.get("forum_new_topics") or [])[:5],
    }


def _normalize_governance(
    snapshot_gov: dict[str, Any] | list[dict[str, Any]] | None,
    live_snapshot: dict[str, Any] | list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    raw = snapshot_gov if snapshot_gov is not None else live_snapshot
    if raw is None:
        return None

    space: str | None = None
    proposals_raw: list[Any] = []
    if isinstance(raw, list):
        proposals_raw = raw
    elif isinstance(raw, dict):
        space = raw.get("space")
        proposals_raw = list(raw.get("proposals") or [])

    proposals: list[dict[str, Any]] = []
    for p in proposals_raw[:10]:
        if not isinstance(p, dict):
            continue
        proposals.append(
            {
                "id": p.get("id"),
                "title": p.get("title"),
                "state": p.get("state"),
                "end": p.get("end"),
                "choices": p.get("choices"),
                "scores_total": p.get("scores_total"),
            }
        )
    active_count = sum(1 for p in proposals if str(p.get("state") or "").lower() == "active")
    return {
        "space": space,
        "proposal_count": len(proposals_raw),
        "active_count": active_count,
        "proposals": proposals,
    }


def _normalize_fundamentals(sec_data: dict[str, Any] | None) -> dict[str, Any] | None:
    if not sec_data or not isinstance(sec_data, dict):
        return None
    out: dict[str, Any] = {
        "revenue": to_float(sec_data.get("revenue")) if sec_data.get("revenue") is not None else None,
        "op_margin_pct": to_float(sec_data.get("op_margin_pct")),
        "fcf": to_float(sec_data.get("fcf")) if sec_data.get("fcf") is not None else None,
        "net_debt": to_float(sec_data.get("net_debt")) if sec_data.get("net_debt") is not None else None,
        "period_basis": sec_data.get("period_basis"),
    }
    for extra in ("revenue_yoy_pct", "gross_margin_pct", "filing_date", "form", "entity_name", "cik"):
        if extra in sec_data and sec_data[extra] is not None:
            out[extra] = sec_data[extra]
    return out


def _normalize_thesis(thesis_data: dict[str, Any] | None) -> dict[str, Any]:
    td = thesis_data if isinstance(thesis_data, dict) else {}
    raw_notes = td.get("notes") or td.get("recent_notes") or []
    notes: list[dict[str, Any]] = []
    if isinstance(raw_notes, list):
        for item in raw_notes[:10]:
            if isinstance(item, dict):
                notes.append(
                    {
                        "created_at": item.get("created_at") or item.get("timestamp") or item.get("date"),
                        "note": item.get("note") or item.get("content") or item.get("text") or "",
                        **({"tag": item["tag"]} if item.get("tag") else {}),
                    }
                )
            elif item is not None:
                notes.append({"created_at": None, "note": str(item)})

    invalidation = td.get("invalidation")
    if invalidation is None:
        invalidation = td.get("invalidation_triggers")

    return {
        "status": td.get("status"),
        "summary": td.get("summary") or td.get("thesis_summary") or td.get("thesis"),
        "invalidation": invalidation,
        "notes": notes,
    }


def _normalize_macro(macro_data: dict[str, Any] | None) -> dict[str, Any]:
    md = macro_data if isinstance(macro_data, dict) else {}
    mult = md.get("regime_multiplier") if md.get("regime_multiplier") is not None else md.get("multiplier")
    net_liq = md.get("net_liquidity_usd") if md.get("net_liquidity_usd") is not None else md.get("net_liquidity")
    us2y = md.get("us2y_pct") if md.get("us2y_pct") is not None else md.get("us2y")
    us10y = md.get("us10y_pct") if md.get("us10y_pct") is not None else md.get("us10y")
    move = md.get("move_index") if md.get("move_index") is not None else md.get("move")
    return {
        "regime": md.get("regime"),
        "regime_multiplier": to_float(mult),
        "net_liquidity_usd": to_float(net_liq),
        "us2y_pct": to_float(us2y),
        "us10y_pct": to_float(us10y),
        "move_index": to_float(move),
        "dxy": to_float(md.get("dxy")),
        "snapshot_date": md.get("snapshot_date") or md.get("date") or md.get("as_of_date"),
    }


def build_context_vault(
    asset_cfg: dict[str, Any],
    live_data: dict[str, Any] | None = None,
    thesis_data: dict[str, Any] | None = None,
    macro_data: dict[str, Any] | None = None,
    sec_data: dict[str, Any] | None = None,
    snapshot_gov: dict[str, Any] | list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build an auditable, deterministic, privacy-safe Context Vault JSON dict."""
    aid = str(asset_cfg.get("id") or asset_cfg.get("symbol") or "asset").strip().lower()
    thresholds = dict(asset_cfg.get("thresholds") or {})
    price_levels = dict(
        asset_cfg.get("price_levels")
        or thresholds.get("price_levels")
        or thresholds.get("price_levels_usd")
        or {}
    )

    live = _unwrap_live_asset(aid, live_data)
    spot = live.get("spot") if isinstance(live.get("spot"), dict) else {}
    spot_price = to_float(spot.get("price_usd"))
    if spot_price is None:
        spot_price = to_float(spot.get("price"))
    chg_24h = spot.get("change_24h_pct") if spot.get("change_24h_pct") is not None else spot.get("change_1d_pct")

    governance = _normalize_governance(snapshot_gov, live.get("snapshot"))

    unlock_cd = live.get("unlock_countdown")
    if unlock_cd is None and live and asset_cfg.get("unlock_schedule"):
        unlock_cd = compute_unlock_countdown(asset_cfg.get("unlock_schedule"))

    earnings_cd = live.get("earnings_countdown")
    if earnings_cd is None and live and asset_cfg.get("earnings_schedule"):
        earnings_cd = compute_earnings_countdown(asset_cfg.get("earnings_schedule"))

    alerts = [
        {
            "id": a.get("id"),
            "severity": a.get("severity"),
            "category": a.get("category"),
            "message": a.get("message"),
        }
        for a in (live.get("alerts") or [])
        if isinstance(a, dict)
    ]

    snapshot_highlights = (
        [
            {"title": p.get("title"), "state": p.get("state")}
            for p in (governance.get("proposals") or [])[:5]
        ]
        if governance
        else []
    )

    core_payload: dict[str, Any] = {
        "asset": {
            "id": aid,
            "symbol": str(asset_cfg.get("symbol") or aid.upper()),
            "name": str(asset_cfg.get("name") or asset_cfg.get("symbol") or aid.upper()),
            "asset_class": str(asset_cfg.get("asset_class") or "crypto"),
            "archetype": asset_cfg.get("archetype"),
            "price_levels": price_levels,
            "thresholds": thresholds,
            "unlock_schedule": asset_cfg.get("unlock_schedule"),
            "earnings_schedule": asset_cfg.get("earnings_schedule"),
        },
        "live_market": {
            "price": to_float(spot.get("price")) if spot.get("price") is not None else spot_price,
            "price_usd": to_float(spot.get("price_usd")),
            "currency": spot.get("currency") or "USD",
            "change_24h_pct": to_float(chg_24h),
            "fifty_two_week_high": to_float(spot.get("fifty_two_week_high")),
            "fifty_two_week_low": to_float(spot.get("fifty_two_week_low")),
            "source": spot.get("source"),
            "nearest_price_level": compute_nearest_price_level(spot_price, thresholds, price_levels),
            "alerts": alerts,
            "github_highlights": _extract_github_highlights(live),
            "forum_highlights": _extract_forum_highlights(live),
            "snapshot_highlights": snapshot_highlights,
            "unlock_countdown": unlock_cd,
            "earnings_countdown": earnings_cd,
        },
        "governance": governance,
        "fundamentals": _normalize_fundamentals(sec_data),
        "thesis": _normalize_thesis(thesis_data),
        "macro_regime": _normalize_macro(macro_data),
    }

    sanitized: dict[str, Any] = _strip_sensitive_fields(core_payload)
    context_hash = hashlib.sha256(
        json.dumps(sanitized, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]

    return {
        **sanitized,
        "context_hash": context_hash,
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _fmt_large_usd(val: float | None) -> str:
    if val is None:
        return "-"
    sign = "-" if val < 0 else ""
    av = abs(val)
    if av >= 1e12:
        return f"{sign}${av / 1e12:.2f}T"
    if av >= 1e9:
        return f"{sign}${av / 1e9:.2f}B"
    if av >= 1e6:
        return f"{sign}${av / 1e6:.2f}M"
    return f"{sign}${av:,.2f}"


def format_brief_markdown(vault: dict[str, Any]) -> str:
    """Render a structured Markdown research brief from a Context Vault."""
    asset = vault.get("asset") or {}
    live = vault.get("live_market") or {}
    macro = vault.get("macro_regime") or {}
    thesis = vault.get("thesis") or {}
    fundamentals = vault.get("fundamentals")
    governance = vault.get("governance")

    lines: list[str] = [
        f"# Research Brief: {asset.get('symbol', '-')} ({asset.get('name', '-')})",
        "",
        f"- **Context Hash**: `{vault.get('context_hash', '-')}`",
        f"- **Generated At (UTC)**: `{vault.get('generated_at_utc', '-')}`",
        "",
        "## Asset Profile & Levels",
        f"- **ID / Class / Archetype**: `{asset.get('id', '-')}` | `{asset.get('asset_class', '-')}` | `{asset.get('archetype') or '-'}`",
    ]

    price_levels = asset.get("price_levels") or {}
    if price_levels:
        lvl_str = ", ".join(f"{k}={v}" for k, v in price_levels.items() if v is not None)
        lines.append(f"- **Price Levels**: {lvl_str or '-'}")
    else:
        lines.append("- **Price Levels**: -")

    lines.extend(
        [
            "",
            "## Macro Regime",
            f"- **Regime**: {macro.get('regime') or '-'} (Multiplier: {macro.get('regime_multiplier') if macro.get('regime_multiplier') is not None else '-'}x)",
            f"- **Net Liquidity**: {_fmt_large_usd(macro.get('net_liquidity_usd'))} | **US2Y**: {macro.get('us2y_pct') if macro.get('us2y_pct') is not None else '-'}% | **US10Y**: {macro.get('us10y_pct') if macro.get('us10y_pct') is not None else '-'}%",
            f"- **MOVE**: {macro.get('move_index') if macro.get('move_index') is not None else '-'} | **DXY**: {macro.get('dxy') if macro.get('dxy') is not None else '-'} | **Date**: {macro.get('snapshot_date') or '-'}",
            "",
            "## Active Thesis & Invalidation",
            f"- **Status**: {thesis.get('status') or '-'}",
            f"- **Summary**: {thesis.get('summary') or '-'}",
        ]
    )

    inv = thesis.get("invalidation")
    if isinstance(inv, list) and inv:
        lines.append("- **Invalidation Triggers**:")
        for trig in inv:
            lines.append(f"  - {trig}")
    else:
        lines.append(f"- **Invalidation Triggers**: {inv or '-'}")

    lines.extend(["", "## Notes"])
    notes = thesis.get("notes") or []
    if notes:
        for n in notes:
            ts = n.get("created_at") or "-"
            lines.append(f"- `[{ts}]` {n.get('note', '')}")
    else:
        lines.append("- No recent notes.")

    price = live.get("price")
    ccy = live.get("currency") or "USD"
    price_str = f"{'$' if ccy == 'USD' else ccy + ' '}{_fmt_num(float(price))}" if price is not None else "-"
    chg = live.get("change_24h_pct")
    chg_str = f"{float(chg):+.2f}%" if chg is not None else "-"
    hi_52 = live.get("fifty_two_week_high")
    lo_52 = live.get("fifty_two_week_low")
    rng_str = f"{_fmt_num(float(lo_52))} - {_fmt_num(float(hi_52))}" if (lo_52 is not None and hi_52 is not None) else "-"

    nearest = live.get("nearest_price_level")
    nearest_str = (
        f"{nearest['kind']} ({nearest['label']}={_fmt_num(float(nearest['level']))}, {nearest['distance_pct']:+.2f}%)"
        if isinstance(nearest, dict)
        else "-"
    )

    lines.extend(
        [
            "",
            "## Live Market & Catalysts",
            f"- **Spot**: {price_str} | **24h/1D**: {chg_str} | **52W Range**: {rng_str}",
            f"- **Nearest Level**: {nearest_str}",
        ]
    )

    uc = live.get("unlock_countdown")
    if isinstance(uc, dict) and uc.get("date"):
        lines.append(f"- **Unlock Countdown**: {uc['date']} ({uc.get('days_remaining')}d remaining)")
    ec = live.get("earnings_countdown")
    if isinstance(ec, dict) and ec.get("date"):
        lines.append(f"- **Earnings Countdown**: {ec['date']} ({ec.get('days_remaining')}d remaining)")

    alerts = live.get("alerts") or []
    if alerts:
        lines.append("- **Active Alerts**:")
        for a in alerts:
            lines.append(f"  - `[{a.get('severity', 'INFO')}]` {a.get('message', '')}")

    gh_list = live.get("github_highlights") or []
    if gh_list:
        for gh in gh_list:
            lines.append(f"- **GitHub ({gh.get('repo')})**: latest `{gh.get('latest_commit_sha') or '-'}`")
            for c in (gh.get("recent_commits") or [])[:3]:
                lines.append(f"  - `{c.get('sha')}` {c.get('message')}")

    fh = live.get("forum_highlights") or {}
    if fh.get("topics") or fh.get("keyword_hits"):
        lines.append("- **Forum Highlights**:")
        for t in (fh.get("topics") or [])[:3]:
            lines.append(f"  - #{t.get('id')} {t.get('title')} ({t.get('posts_count')} posts)")
        for hit in (fh.get("keyword_hits") or [])[:3]:
            lines.append(f"  - Keyword hit #{hit.get('id')}: {hit.get('title')} {hit.get('keywords')}")

    lines.extend(["", "## Fundamentals / Governance"])
    if fundamentals:
        lines.append(
            f"- **SEC EDGAR ({fundamentals.get('period_basis') or '-'})**: "
            f"Revenue={_fmt_large_usd(fundamentals.get('revenue'))}, "
            f"OpMargin={fundamentals.get('op_margin_pct') if fundamentals.get('op_margin_pct') is not None else '-'}%, "
            f"FCF={_fmt_large_usd(fundamentals.get('fcf'))}, "
            f"NetDebt={_fmt_large_usd(fundamentals.get('net_debt'))}"
        )
    else:
        lines.append("- **SEC EDGAR Fundamentals**: -")

    if governance:
        lines.append(
            f"- **Snapshot Governance ({governance.get('space') or '-'})**: "
            f"{governance.get('proposal_count', 0)} proposals ({governance.get('active_count', 0)} active)"
        )
        for p in (governance.get("proposals") or [])[:5]:
            lines.append(f"  - `[{p.get('state', '-')}]` {p.get('title')}")
    else:
        lines.append("- **Snapshot Governance**: -")

    return "\n".join(lines) + "\n"


def build_adversarial_prompt(vault: dict[str, Any], focus: str | None = None) -> str:
    """Build a 3-stage adversarial Bull -> Bear -> Risk Judge prompt embedding the Context Vault."""
    focus_block = f"\nFocus Question / Angle: {focus}\n" if focus else ""
    vault_json = json.dumps(vault, indent=2, ensure_ascii=False)
    return (
        "You are executing a 3-stage adversarial investment research debate grounded strictly in the Context Vault below.\n"
        "Do NOT invent numbers, catalysts, or portfolio sizes outside the vault.\n"
        f"{focus_block}\n"
        "### Stage 1: Bull Case\n"
        "- Steelman the bull thesis using concrete facts, price levels, fundamentals, governance, and catalysts in the Context Vault.\n\n"
        "### Stage 2: Bear Case\n"
        "- Explicitly attempt to FALSIFY `thesis.summary`.\n"
        "- Audit every item in `thesis.invalidation` against base rates, dilution/unlocks/SBC, valuation/expectations, and `macro_regime`.\n"
        "- Attack the weakest assumptions in Stage 1.\n\n"
        "### Stage 3: Risk Judge Verdict\n"
        "- Synthesize Stage 1 and Stage 2 objectively.\n"
        "- Output a verdict (`HIGH_CONVICTION_HOLD`, `ACCUMULATE`, `HOLD_NEUTRAL`, `TRIM_RISK`, or `EXIT_INVALIDATED`),\n"
        "  a numeric `confidence` (0-100%), and the single clearest concrete condition to upgrade or exit.\n\n"
        "### Context Vault JSON\n"
        f"```json\n{vault_json}\n```\n"
    )


_DLP_BUILTIN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("api_key", re.compile(r"\bsk-(?:ant-|proj-|svcacct-)?[A-Za-z0-9_-]{10,}\b")),
    ("api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("api_key", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b")),
    ("api_key", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("api_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("api_key", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}")),
    ("api_key", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    (
        "connection_string",
        re.compile(
            r"\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|amqps?)://"
            r"[^\s/@\"']+(?::[^\s/@\"']*)?@[^\s\"'`]+"
        ),
    ),
    ("email", re.compile(r"\b[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]*[a-zA-Z]{2,}\b")),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("iban", re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")),
)

_SENSITIVE_QUERY_KEYS = frozenset(
    {"key", "api_key", "api-key", "apikey", "token", "access_token", "secret", "password"}
)


def _redact_match(raw: str) -> str:
    s = raw.strip()
    if len(s) <= 2:
        return "***"
    if len(s) <= 6:
        return f"{s[0]}***"
    return f"{s[:3]}...{s[-2:]}"


def scan_dlp_and_restricted(
    text: str,
    restricted_list: list[str] | None = None,
    block_patterns: list[str] | None = None,
) -> dict[str, Any]:
    """Scan text pre-egress for secrets, PII, connection strings, restricted tickers, and custom rules."""
    content = text or ""
    findings: list[dict[str, str]] = []
    seen: set[tuple[str, int, int]] = set()

    for finding_type, pattern in _DLP_BUILTIN_PATTERNS:
        for match in pattern.finditer(content):
            key = (finding_type, match.start(), match.end())
            if key in seen:
                continue
            seen.add(key)
            findings.append(
                {
                    "type": finding_type,
                    "match_preview": _redact_match(match.group(0)),
                }
            )

    for raw_item in restricted_list or []:
        item = str(raw_item or "").strip()
        if not item:
            continue
        pat = re.compile(rf"(?i)(?<!\w){re.escape(item)}(?!\w)")
        for match in pat.finditer(content):
            key = ("restricted_ticker", match.start(), match.end())
            if key in seen:
                continue
            seen.add(key)
            findings.append(
                {
                    "type": "restricted_ticker",
                    "match_preview": _redact_match(match.group(0)),
                }
            )

    for raw_pat in block_patterns or []:
        pat_str = str(raw_pat or "").strip()
        if not pat_str:
            continue
        compiled = re.compile(pat_str)
        for match in compiled.finditer(content):
            key = ("custom_pattern", match.start(), match.end())
            if key in seen:
                continue
            seen.add(key)
            findings.append(
                {
                    "type": "custom_pattern",
                    "match_preview": _redact_match(match.group(0)),
                }
            )

    return {
        "blocked": bool(findings),
        "findings": findings,
    }


def _build_openai_compat_endpoint(base_url: str) -> str:
    parsed = urllib.parse.urlparse(base_url.strip())
    path = parsed.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path = f"{path}/chat/completions" if path else "/chat/completions"
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, path, parsed.params, parsed.query, ""))


def _sanitize_endpoint(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port else host
    query = ""
    if parsed.query:
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        safe_pairs = [
            (k, "***" if k.lower() in _SENSITIVE_QUERY_KEYS else v)
            for k, v in pairs
        ]
        query = urllib.parse.urlencode(safe_pairs)
    return urllib.parse.urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, query, ""))


def _parse_custom_llm_headers() -> dict[str, str]:
    raw = (os.environ.get("KEEL_LLM_HEADERS") or "").strip()
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("KEEL_LLM_HEADERS must be a JSON object")
    return {str(k): str(v) for k, v in parsed.items()}


def _resolve_llm_config() -> dict[str, Any] | None:
    base_url = (os.environ.get("KEEL_LLM_BASE_URL") or "").strip()
    if base_url:
        endpoint = _build_openai_compat_endpoint(base_url)
        parsed = urllib.parse.urlparse(endpoint)
        host = (parsed.hostname or "").lower().strip("[]")
        is_local = host in LOCAL_HOSTS
        api_key = (os.environ.get("KEEL_LLM_API_KEY") or "").strip()
        extra_headers = _parse_custom_llm_headers()
        if not is_local and not api_key and not extra_headers:
            return None
        model = (
            os.environ.get("KEEL_LLM_MODEL")
            or os.environ.get("KEEL_OPENAI_MODEL")
            or OPENAI_DEFAULT_MODEL
        ).strip() or OPENAI_DEFAULT_MODEL
        provider_info = {
            "provider": "openai_compatible",
            "model": model,
            "endpoint": _sanitize_endpoint(endpoint),
            "is_local": is_local,
            "key_configured": bool(api_key or extra_headers),
        }
        return {
            "provider_info": provider_info,
            "endpoint": endpoint,
            "api_key": api_key,
            "extra_headers": extra_headers,
        }

    for env_var, provider in (
        ("GEMINI_API_KEY", "gemini"),
        ("ANTHROPIC_API_KEY", "anthropic"),
        ("OPENAI_API_KEY", "openai"),
    ):
        val = (os.environ.get(env_var) or "").strip()
        if not val:
            continue
        if provider == "gemini":
            model = (
                os.environ.get("KEEL_GEMINI_MODEL")
                or os.environ.get("PMON_GEMINI_MODEL")
                or GEMINI_DEFAULT_MODEL
            ).strip() or GEMINI_DEFAULT_MODEL
            endpoint = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{urllib.parse.quote(model)}:generateContent"
            )
        elif provider == "anthropic":
            model = (
                os.environ.get("KEEL_ANTHROPIC_MODEL")
                or os.environ.get("PMON_ANTHROPIC_MODEL")
                or ANTHROPIC_DEFAULT_MODEL
            ).strip() or ANTHROPIC_DEFAULT_MODEL
            endpoint = "https://api.anthropic.com/v1/messages"
        else:
            model = (
                os.environ.get("KEEL_OPENAI_MODEL")
                or os.environ.get("PMON_OPENAI_MODEL")
                or OPENAI_DEFAULT_MODEL
            ).strip() or OPENAI_DEFAULT_MODEL
            endpoint = "https://api.openai.com/v1/chat/completions"

        provider_info = {
            "provider": provider,
            "model": model,
            "endpoint": _sanitize_endpoint(endpoint),
            "is_local": False,
            "key_configured": True,
        }
        return {
            "provider_info": provider_info,
            "endpoint": endpoint,
            "api_key": val,
            "extra_headers": {},
        }
    return None


def detect_llm_provider(return_info: bool = False) -> tuple[str, str] | dict[str, Any] | None:
    """Detect the first configured LLM provider in priority order (or return rich provider_info)."""
    cfg = _resolve_llm_config()
    if cfg is None:
        return None
    if return_info:
        return dict(cfg["provider_info"])
    return cfg["provider_info"]["provider"], cfg["api_key"]


def detect_llm_provider_info() -> dict[str, Any] | None:
    """Return secret-free provider_info metadata for the active LLM provider."""
    cfg = _resolve_llm_config()
    return dict(cfg["provider_info"]) if cfg is not None else None


def _post_json(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: int) -> dict[str, Any]:
    validate_url_egress(url)
    parsed, err = http_post_json(url, payload, headers=headers, timeout=timeout)
    if err or parsed is None:
        raise ValueError(err or "Expected JSON object response from LLM API")
    return parsed


def _call_llm(
    provider: str,
    api_key: str,
    system_prompt: str,
    user_prompt: str,
    timeout: int,
    *,
    endpoint: str | None = None,
    model: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Execute one LLM turn against Gemini, Anthropic, OpenAI, or custom OpenAI-compatible API."""
    if provider == "gemini":
        resolved_model = (
            model
            or os.environ.get("KEEL_GEMINI_MODEL")
            or os.environ.get("PMON_GEMINI_MODEL")
            or GEMINI_DEFAULT_MODEL
        ).strip() or GEMINI_DEFAULT_MODEL
        url = endpoint or (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{urllib.parse.quote(resolved_model)}:generateContent"
        )
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"parts": [{"text": user_prompt}]}],
        }
        data = _post_json(url, headers, payload, timeout)
        candidates = data.get("candidates") or []
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
        text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
        if not text:
            raise ValueError("Empty text in Gemini response")
        return text, resolved_model

    if provider == "anthropic":
        resolved_model = (
            model
            or os.environ.get("KEEL_ANTHROPIC_MODEL")
            or os.environ.get("PMON_ANTHROPIC_MODEL")
            or ANTHROPIC_DEFAULT_MODEL
        ).strip() or ANTHROPIC_DEFAULT_MODEL
        url = endpoint or "https://api.anthropic.com/v1/messages"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }
        payload = {
            "model": resolved_model,
            "max_tokens": 1500,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        data = _post_json(url, headers, payload, timeout)
        blocks = data.get("content") or []
        text = "".join(
            str(b.get("text") or "")
            for b in blocks
            if isinstance(b, dict) and b.get("type") == "text"
        ).strip()
        if not text:
            raise ValueError("Empty text in Anthropic response")
        return text, resolved_model

    if provider in ("openai", "openai_compatible"):
        resolved_model = (
            model
            or os.environ.get("KEEL_LLM_MODEL")
            or os.environ.get("KEEL_OPENAI_MODEL")
            or os.environ.get("PMON_OPENAI_MODEL")
            or OPENAI_DEFAULT_MODEL
        ).strip() or OPENAI_DEFAULT_MODEL
        url = endpoint or "https://api.openai.com/v1/chat/completions"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if extra_headers:
            headers.update(extra_headers)
        payload = {
            "model": resolved_model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        data = _post_json(url, headers, payload, timeout)
        choices = data.get("choices") or []
        msg = (choices[0].get("message") or {}) if choices else {}
        text = str(msg.get("content") or "").strip()
        if not text:
            raise ValueError("Empty content in OpenAI response")
        return text, resolved_model

    raise ValueError(f"Unsupported LLM provider: {provider}")


def _parse_judge_output(raw_text: str) -> dict[str, Any]:
    """Parse structured Risk Judge JSON with regex fallback for verdict & confidence."""
    verdict: str | None = None
    confidence_pct: int | None = None
    upgrade_condition: str | None = None
    exit_condition: str | None = None

    json_candidates: list[str] = []
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", raw_text, flags=re.DOTALL | re.IGNORECASE)
    json_candidates.extend(fenced)
    stripped = raw_text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        json_candidates.append(stripped)
    else:
        brace_match = re.search(r"\{.*\}", raw_text, flags=re.DOTALL)
        if brace_match:
            json_candidates.append(brace_match.group(0))

    for cand in json_candidates:
        try:
            obj = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            if obj.get("verdict"):
                verdict = str(obj["verdict"]).strip()
            raw_conf = obj.get("confidence_pct") if obj.get("confidence_pct") is not None else obj.get("confidence")
            if raw_conf is not None:
                c_val = to_float(str(raw_conf).rstrip("%"))
                if c_val is not None:
                    confidence_pct = max(0, min(100, int(round(c_val))))
            if obj.get("upgrade_condition"):
                upgrade_condition = str(obj["upgrade_condition"]).strip()
            if obj.get("exit_condition"):
                exit_condition = str(obj["exit_condition"]).strip()
            break

    if verdict is None:
        m_v = re.search(r"(?im)^\s*[-*]?\s*verdict\s*[:\-]\s*([^\n]+)", raw_text)
        if m_v:
            verdict = m_v.group(1).strip().strip("`*")

    if confidence_pct is None:
        m_c = re.search(r"(?i)confidence(?:_pct)?\s*[:\-]?\s*(\d{1,3})\s*%?", raw_text)
        if m_c:
            confidence_pct = max(0, min(100, int(m_c.group(1))))

    parse_error = not bool(verdict)
    return {
        "verdict": None if parse_error else verdict,
        "confidence_pct": confidence_pct,
        "upgrade_condition": upgrade_condition,
        "exit_condition": exit_condition,
        "parse_error": parse_error,
    }


def _manual_result(
    vault: dict[str, Any],
    focus: str | None,
    fallback_from: str | None = None,
    error: str | None = None,
    llm_audit: dict[str, Any] | None = None,
) -> dict[str, Any]:
    asset_id = (vault.get("asset") or {}).get("id") or "asset"
    prompt = build_adversarial_prompt(vault, focus)
    prompt_sha256 = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    audit = llm_audit or {
        "provider": None,
        "model": None,
        "endpoint": None,
        "prompt_sha256": prompt_sha256,
        "response_sha256": None,
        "dlp_status": "manual",
        "dlp_findings": [],
        "status": "manual",
        "is_local": False,
        "actor_id": None,
    }
    res: dict[str, Any] = {
        "mode": "manual",
        "provider": None,
        "prompt": prompt,
        "context_hash": vault["context_hash"],
        "save_hint": (
            f"keel debate save {asset_id} --verdict '...' --bull '...' --bear '...' --confidence 60"
        ),
        "dlp_status": audit["dlp_status"],
        "dlp_findings": audit["dlp_findings"],
        "llm_audit": audit,
    }
    if fallback_from is not None:
        res["fallback_from"] = fallback_from
    if error is not None:
        res["error"] = error
    return res


def run_adversarial_debate(
    vault: dict[str, Any],
    focus: str | None = None,
    force_manual: bool = False,
    timeout: int = 45,
    restricted_list: list[str] | None = None,
    dlp_enabled: bool = True,
    ack_dlp: bool = False,
    block_patterns: list[str] | None = None,
    actor_id: str | None = None,
    allow_local_dlp_bypass: bool = True,
) -> dict[str, Any]:
    """Run hybrid 3-stage Bull -> Bear -> Risk Judge debate with pre-egress DLP and audit logging."""
    resolved_cfg = None if force_manual else _resolve_llm_config()
    if not resolved_cfg:
        prompt_preview = build_adversarial_prompt(vault, focus)
        manual_audit = {
            "provider": None,
            "model": None,
            "endpoint": None,
            "prompt_sha256": hashlib.sha256(prompt_preview.encode("utf-8")).hexdigest(),
            "response_sha256": None,
            "dlp_status": "manual",
            "dlp_findings": [],
            "status": "manual",
            "is_local": False,
            "actor_id": actor_id,
        }
        return _manual_result(vault, focus, llm_audit=manual_audit)

    provider_info = resolved_cfg["provider_info"]
    provider = provider_info["provider"]
    model = provider_info["model"]
    endpoint = resolved_cfg["endpoint"]
    api_key = resolved_cfg["api_key"]
    extra_headers = resolved_cfg["extra_headers"]
    is_local = bool(provider_info["is_local"])

    assembled_prompt = build_adversarial_prompt(vault, focus)
    prompt_sha256 = hashlib.sha256(assembled_prompt.encode("utf-8")).hexdigest()

    dlp_findings: list[dict[str, str]] = []
    if is_local and allow_local_dlp_bypass:
        dlp_status = "bypassed_local"
    elif dlp_enabled:
        scan_res = scan_dlp_and_restricted(
            assembled_prompt,
            restricted_list=restricted_list,
            block_patterns=block_patterns,
        )
        dlp_findings = list(scan_res["findings"])
        if dlp_findings:
            if not ack_dlp:
                blocked_audit = {
                    "provider": provider,
                    "model": model,
                    "endpoint": provider_info["endpoint"],
                    "prompt_sha256": prompt_sha256,
                    "response_sha256": None,
                    "dlp_status": "blocked",
                    "dlp_findings": dlp_findings,
                    "status": "dlp_blocked",
                    "is_local": False,
                    "actor_id": actor_id,
                }
                return {
                    "ok": False,
                    "mode": "blocked",
                    "status": "dlp_blocked",
                    "provider": provider,
                    "model": model,
                    "provider_info": provider_info,
                    "context_hash": vault["context_hash"],
                    "focus": focus,
                    "dlp_status": "blocked",
                    "dlp_findings": dlp_findings,
                    "error": (
                        f"DLP blocked external LLM egress ({len(dlp_findings)} finding(s)); "
                        "remove sensitive data or pass ack_dlp=True to override."
                    ),
                    "llm_audit": blocked_audit,
                }
            dlp_status = "overridden"
        else:
            dlp_status = "clear"
    else:
        dlp_status = "disabled"

    vault_json = json.dumps(vault, indent=2, ensure_ascii=False)
    focus_line = f"\nFocus: {focus}\n" if focus else ""

    bull_sys = (
        "You are an institutional Bull Research Analyst. Build a concise, evidence-based steelman "
        "bull case strictly grounded in the provided Context Vault JSON."
    )
    bull_usr = f"{focus_line}\nContext Vault:\n```json\n{vault_json}\n```"

    bear_sys = (
        "You are an adversarial Bear Research Analyst. Explicitly falsify `thesis.summary` and audit "
        "`thesis.invalidation` against base rates, dilution/unlocks/SBC, valuation, and `macro_regime`. "
        "Attack every weakness in the Bull Case using only facts in the Context Vault."
    )

    judge_sys = (
        "You are an impartial Chief Risk Judge. Synthesize Bull and Bear cases and reply in JSON with keys: "
        "verdict (HIGH_CONVICTION_HOLD|ACCUMULATE|HOLD_NEUTRAL|TRIM_RISK|EXIT_INVALIDATED), "
        "confidence_pct (0-100 integer), upgrade_condition, exit_condition, and rationale."
    )

    try:
        bull_text, used_model = _call_llm(
            provider,
            api_key,
            bull_sys,
            bull_usr,
            timeout=timeout,
            endpoint=endpoint,
            model=model,
            extra_headers=extra_headers,
        )

        bear_usr = (
            f"{focus_line}\nStage 1 Bull Case:\n{bull_text}\n\n"
            f"Context Vault:\n```json\n{vault_json}\n```"
        )
        bear_text, _ = _call_llm(
            provider,
            api_key,
            bear_sys,
            bear_usr,
            timeout=timeout,
            endpoint=endpoint,
            model=model,
            extra_headers=extra_headers,
        )

        judge_usr = (
            f"{focus_line}\nStage 1 Bull Case:\n{bull_text}\n\n"
            f"Stage 2 Bear Case:\n{bear_text}\n\n"
            f"Context Vault:\n```json\n{vault_json}\n```"
        )
        judge_text, _ = _call_llm(
            provider,
            api_key,
            judge_sys,
            judge_usr,
            timeout=timeout,
            endpoint=endpoint,
            model=model,
            extra_headers=extra_headers,
        )
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        TimeoutError,
        json.JSONDecodeError,
        KeyError,
        IndexError,
        ValueError,
        OSError,
    ) as exc:
        err_audit = {
            "provider": provider,
            "model": model,
            "endpoint": provider_info["endpoint"],
            "prompt_sha256": prompt_sha256,
            "response_sha256": None,
            "dlp_status": dlp_status,
            "dlp_findings": dlp_findings,
            "status": "policy_blocked" if isinstance(exc, PermissionError) else "error_fallback",
            "is_local": is_local,
            "actor_id": actor_id,
        }
        return _manual_result(
            vault,
            focus,
            fallback_from=provider,
            error=str(exc),
            llm_audit=err_audit,
        )

    parsed = _parse_judge_output(judge_text)
    combined_response = f"{bull_text}\n---\n{bear_text}\n---\n{judge_text}"
    response_sha256 = hashlib.sha256(combined_response.encode("utf-8")).hexdigest()
    parse_error = bool(parsed.get("parse_error"))
    llm_audit = {
        "provider": provider,
        "model": used_model,
        "endpoint": provider_info["endpoint"],
        "prompt_sha256": prompt_sha256,
        "response_sha256": response_sha256,
        "dlp_status": dlp_status,
        "dlp_findings": dlp_findings,
        "status": "parse_error" if parse_error else "completed",
        "is_local": is_local,
        "actor_id": actor_id,
    }
    result = {
        "ok": not parse_error,
        "mode": "llm",
        "status": "parse_error" if parse_error else "completed",
        "provider": provider,
        "model": used_model,
        "provider_info": provider_info,
        "context_hash": vault["context_hash"],
        "focus": focus,
        "bull_case": bull_text,
        "bear_case": bear_text,
        "judge_raw": judge_text,
        "verdict": parsed["verdict"],
        "confidence_pct": parsed["confidence_pct"],
        "upgrade_condition": parsed["upgrade_condition"],
        "exit_condition": parsed["exit_condition"],
        "dlp_status": dlp_status,
        "dlp_findings": dlp_findings,
        "llm_audit": llm_audit,
    }
    if parse_error:
        result["error"] = "Judge output could not be parsed into a verdict"
    return result
