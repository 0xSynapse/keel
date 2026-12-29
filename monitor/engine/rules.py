"""Deterministic rules, role classification, diffs, and alert evaluation."""

from __future__ import annotations

import datetime as dt
from typing import Any


def normalize_role(category: str | None) -> str:
    """Map legacy and generalized wallet roles onto canonical roles."""
    cat = (category or "other").strip().lower()
    if cat in ("foundation_whale", "treasury"):
        return "treasury"
    return cat


def classify_transfer(tx: dict[str, Any], category_by_addr: dict[str, str]) -> str:
    """Classify an on-chain transfer by watched source/destination wallet role."""
    fr = (tx.get("from") or "").lower()
    to = (tx.get("to") or "").lower()
    from_cat = normalize_role(category_by_addr.get(fr))
    to_cat = normalize_role(category_by_addr.get(to))
    if from_cat == "treasury" and to_cat in ("cex_route", "cex"):
        return "P0_RED_CEX_ROUTE"
    if from_cat == "cex_route" and to_cat == "treasury":
        return "INFO_RETURN_FROM_MM"
    if from_cat == "cex_route" and to_cat not in ("treasury", "cex_route"):
        return "P0_RED_CEX_ROUTE_OUTFLOW"
    if from_cat == "treasury" and to_cat == "treasury":
        return "INFO_INTERNAL_REFILL"
    if from_cat == "treasury" and to_cat == "bridge":
        return "INFO_BRIDGE_TO_L2"
    return "WARN_UNLABELED_MOVE"


def update_etf_streak(
    prev_etf: dict[str, Any] | None, flow_date: str | None, net_flow_usd: float | None
) -> dict[str, Any]:
    """Update ETF consecutive inflow/outflow streak only when flow_date advances."""
    prev = prev_etf or {}
    prev_date = prev.get("flow_date") or ""
    prev_streak = int(prev.get("streak_days") or 0)
    prev_flow = prev.get("net_flow_usd")

    if not flow_date or (prev_date and flow_date <= prev_date):
        return {
            "flow_date": prev_date or flow_date,
            "net_flow_usd": prev_flow if prev_date else net_flow_usd,
            "streak_days": prev_streak,
            "updated": False,
        }

    if net_flow_usd is None:
        streak = prev_streak
    elif net_flow_usd > 0:
        streak = (prev_streak + 1) if prev_streak > 0 else 1
    elif net_flow_usd < 0:
        streak = (prev_streak - 1) if prev_streak < 0 else -1
    else:
        streak = 0
    return {
        "flow_date": flow_date,
        "net_flow_usd": net_flow_usd,
        "streak_days": streak,
        "updated": True,
    }


def compute_buyback_coverage(
    fees_30d_usd: float | None,
    take_rate_pct: float,
    mcap_usd: float | None,
    inflation_pct: float,
) -> dict[str, float | None]:
    """Compute annualized buyback, inflation USD, and coverage percentage."""
    if fees_30d_usd is None or mcap_usd is None or mcap_usd <= 0 or inflation_pct <= 0:
        return {
            "est_annual_buyback_usd": None,
            "est_annual_inflation_usd": None,
            "buyback_inflation_coverage_pct": None,
        }
    buyback = round(fees_30d_usd * 12.0 * (take_rate_pct / 100.0), 2)
    inflation_usd = round(mcap_usd * (inflation_pct / 100.0), 2)
    coverage = round((buyback / inflation_usd) * 100.0, 1) if inflation_usd > 0 else None
    return {
        "est_annual_buyback_usd": buyback,
        "est_annual_inflation_usd": inflation_usd,
        "buyback_inflation_coverage_pct": coverage,
    }


def _compute_event_countdown(
    cfg: dict[str, Any] | None,
    default_warn_days: int,
    count_key: str,
    today: dt.date | None = None,
) -> dict[str, Any] | None:
    if not cfg:
        return None
    dates = sorted(str(d) for d in (cfg.get("dates") or []) if d)
    if not dates:
        return None
    ref_day = today or dt.datetime.now(dt.timezone.utc).date()
    future: list[tuple[str, int]] = []
    for ds in dates:
        try:
            d = dt.date.fromisoformat(ds)
        except ValueError:
            continue
        if d >= ref_day:
            future.append((ds, (d - ref_day).days))
    if not future:
        out: dict[str, Any] = {
            "date": None,
            "days_remaining": None,
            count_key: 0,
            "warn_triggered": False,
        }
        if "amount" in cfg:
            out["amount"] = cfg.get("amount")
        return out
    next_date, days_rem = future[0]
    warn_days = int(cfg.get("warn_days_before", default_warn_days))
    out = {
        "date": next_date,
        "days_remaining": days_rem,
        count_key: len(future),
        "warn_triggered": 0 <= days_rem <= warn_days,
    }
    if "amount" in cfg:
        out["amount"] = cfg.get("amount")
    return out


def compute_unlock_countdown(
    unlock_cfg: dict[str, Any] | None, today: dt.date | None = None
) -> dict[str, Any] | None:
    """Compute days remaining until the earliest future/today token unlock."""
    return _compute_event_countdown(unlock_cfg, 3, "remaining_unlocks", today=today)


def compute_earnings_countdown(
    earnings_cfg: dict[str, Any] | None, today: dt.date | None = None
) -> dict[str, Any] | None:
    """Compute days remaining until the earliest future/today equity earnings date."""
    return _compute_event_countdown(earnings_cfg, 5, "remaining_events", today=today)


def _addr_balance(entry: dict[str, Any] | None) -> float | None:
    if not entry:
        return None
    if entry.get("balance") is not None:
        return float(entry["balance"])
    if entry.get("balance_strk") is not None:
        return float(entry["balance_strk"])
    return None


def _fmt_num(val: float) -> str:
    """Format prices cleanly without scientific notation."""
    if abs(val) >= 100:
        return f"{val:,.2f}".rstrip("0").rstrip(".")
    if abs(val) >= 1:
        return f"{val:,.4f}".rstrip("0").rstrip(".")
    return f"{val:.6f}".rstrip("0").rstrip(".")


def _short_addr_id(addr: str) -> str:
    s = addr.strip().lower()
    if len(s) >= 12:
        return f"{s[:6]}_{s[-4:]}"
    return s


def _github_list(block: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not block:
        return []
    repos = block.get("github_repos")
    if isinstance(repos, list) and repos:
        return [r for r in repos if isinstance(r, dict) and r.get("repo")]
    gh = block.get("github")
    if isinstance(gh, dict) and gh.get("repo"):
        return [gh]
    return []


def _forum_list(block: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not block:
        return []
    forums = block.get("forums")
    if isinstance(forums, list) and forums:
        return [f for f in forums if isinstance(f, dict) and f.get("url")]
    fm = block.get("forum")
    if isinstance(fm, dict) and fm.get("url"):
        return [fm]
    return []


def compute_asset_diffs(
    asset_cfg: dict[str, Any],
    cur_asset: dict[str, Any],
    prev_asset: dict[str, Any] | None,
) -> dict[str, Any]:
    """Compute deterministic balance, multi-repo GitHub, and multi-forum diffs."""
    if not prev_asset:
        return {
            "watched_address_changes": [],
            "recent_gateway_transfers": [],
            "new_commits": [],
            "readme_changed": False,
            "readme_status_added": [],
            "readme_status_removed": [],
            "file_changes": [],
            "forum_new_topics": [],
            "forum_updated_topics": [],
            "forum_keyword_hits": [],
        }

    prev_addrs = {
        a["address"].lower(): a
        for a in (prev_asset.get("watched_addresses") or [])
        if a.get("address")
    }
    addr_changes: list[dict[str, Any]] = []
    for item in cur_asset.get("watched_addresses") or []:
        addr = item.get("address") or ""
        p = prev_addrs.get(addr.lower())
        cur_b = _addr_balance(item)
        prev_b = _addr_balance(p)
        if cur_b is not None and prev_b is not None:
            delta = round(cur_b - prev_b, 2)
            if delta != 0:
                addr_changes.append(
                    {
                        "address": addr,
                        "label": item.get("label", addr),
                        "category": item.get("category", "other"),
                        "prev_balance": prev_b,
                        "balance": cur_b,
                        "delta": delta,
                    }
                )

    prev_repos_by_name = {r["repo"]: r for r in _github_list(prev_asset)}
    new_commits: list[dict[str, Any]] = []
    readme_changed = False
    readme_added: list[str] = []
    readme_removed: list[str] = []
    file_changes: list[dict[str, Any]] = []

    for cur_gh in _github_list(cur_asset):
        repo_name = cur_gh["repo"]
        prev_gh = prev_repos_by_name.get(repo_name) or {}
        prev_sha = prev_gh.get("latest_commit_sha")
        if not prev_sha and prev_gh.get("commits"):
            prev_sha = prev_gh["commits"][0].get("sha")
        for c in cur_gh.get("commits") or []:
            if prev_sha and c.get("sha") == prev_sha:
                break
            if prev_sha:
                new_commits.append({**c, "repo": repo_name})

        # Diff every watched file, strictly ignoring transient fetch failures (sha is None).
        cur_files = dict(cur_gh.get("files") or {})
        prev_files = dict(prev_gh.get("files") or {})
        if not cur_files and cur_gh.get("readme_sha256") is not None:
            cur_files["README.md"] = {
                "sha256": cur_gh.get("readme_sha256"),
                "status_rows": cur_gh.get("readme_status_rows") or [],
            }
        if not prev_files and prev_gh.get("readme_sha256") is not None:
            prev_files["README.md"] = {
                "sha256": prev_gh.get("readme_sha256"),
                "status_rows": prev_gh.get("readme_status_rows") or [],
            }

        for rel_path, cur_meta in cur_files.items():
            prev_meta = prev_files.get(rel_path)
            if not prev_meta:
                continue
            c_sha = cur_meta.get("sha256")
            p_sha = prev_meta.get("sha256")
            if c_sha is not None and p_sha is not None and c_sha != p_sha:
                c_rows = list(cur_meta.get("status_rows") or [])
                p_rows = list(prev_meta.get("status_rows") or [])
                added = [r for r in c_rows if r not in set(p_rows)]
                removed = [r for r in p_rows if r not in set(c_rows)]
                file_changes.append(
                    {
                        "repo": repo_name,
                        "path": rel_path,
                        "added_rows": added,
                        "removed_rows": removed,
                    }
                )
                if rel_path.upper() == "README.MD":
                    readme_changed = True
                    readme_added.extend(added)
                    readme_removed.extend(removed)

    keywords_by_url: dict[str, list[str]] = {}
    for fcfg in asset_cfg.get("forums") or []:
        u = fcfg.get("url")
        if u:
            keywords_by_url[u] = [str(kw).lower() for kw in (fcfg.get("keywords") or []) if kw]

    prev_forums_by_url = {f["url"]: f for f in _forum_list(prev_asset)}
    new_topics: list[dict[str, Any]] = []
    updated_topics: list[dict[str, Any]] = []
    kw_hits: list[dict[str, Any]] = []
    for cur_fm in _forum_list(cur_asset):
        furl = cur_fm["url"]
        prev_fm = prev_forums_by_url.get(furl) or {}
        prev_topics = {t.get("id"): t for t in (prev_fm.get("topics") or []) if t.get("id")}
        kws = keywords_by_url.get(furl, [])
        for t in cur_fm.get("topics") or []:
            tid = t.get("id")
            pt = prev_topics.get(tid)
            matched = sorted({kw for kw in kws if kw in (t.get("title") or "").lower()})
            if pt is None and prev_topics:
                new_topics.append({**t, "forum_url": furl})
                if matched:
                    kw_hits.append({"id": tid, "title": t.get("title"), "keywords": matched, "forum_url": furl})
            elif pt is not None and (
                (t.get("posts_count") or 0) > (pt.get("posts_count") or 0)
                or (t.get("highest_post_number") or 0) > (pt.get("highest_post_number") or 0)
            ):
                updated_topics.append(
                    {
                        "id": tid,
                        "title": t.get("title"),
                        "prev_posts_count": pt.get("posts_count"),
                        "posts_count": t.get("posts_count"),
                        "highest_post_number": t.get("highest_post_number"),
                        "forum_url": furl,
                    }
                )
                if matched:
                    kw_hits.append({"id": tid, "title": t.get("title"), "keywords": matched, "forum_url": furl})

    return {
        "watched_address_changes": addr_changes,
        "recent_gateway_transfers": [],
        "new_commits": new_commits,
        "readme_changed": readme_changed,
        "readme_status_added": readme_added,
        "readme_status_removed": readme_removed,
        "file_changes": file_changes,
        "forum_new_topics": new_topics,
        "forum_updated_topics": updated_topics,
        "forum_keyword_hits": kw_hits,
    }


def evaluate_deterministic_alerts(
    asset_cfg: dict[str, Any],
    cur_asset: dict[str, Any],
    diffs: dict[str, Any],
    today: dt.date | None = None,
) -> list[dict[str, Any]]:
    """Evaluate deterministic P0 red/green alerts for a single asset."""
    aid = str(asset_cfg.get("id") or "asset").lower()
    sym = str(asset_cfg.get("symbol") or aid.upper())
    thresh = asset_cfg.get("thresholds") or {}
    alerts: list[dict[str, Any]] = []

    treasury_min = float(
        thresh.get("treasury_abs_delta", thresh.get("foundation_whale_abs_delta_strk", 1_000_000))
    )
    route_min = float(
        thresh.get("cex_route_abs_delta", thresh.get("cex_route_abs_delta_strk", 1_000_000))
    )
    bridge_cex_min = float(
        thresh.get("bridge_or_cex_abs_delta", thresh.get("bridge_or_cex_abs_delta_strk", 15_000_000))
    )
    gateway_alert_min = min(treasury_min, route_min)

    for tx in diffs.get("recent_gateway_transfers") or []:
        sig = tx.get("signal")
        amt = float(tx.get("amount", tx.get("amount_strk", 0.0)))
        if sig in ("P0_RED_CEX_ROUTE", "P0_RED_CEX_ROUTE_OUTFLOW") and amt >= gateway_alert_min:
            txh = (tx.get("tx_hash") or "tx")[:10].lower()
            alerts.append(
                {
                    "id": f"{aid}_gw_{sig.lower()}_{txh}",
                    "severity": "RED",
                    "category": "onchain_gateway",
                    "message": f"{sym} gateway {sig}: {_fmt_num(amt)} ({tx.get('from','')[:8]}->{tx.get('to','')[:8]})",
                }
            )

    for chg in diffs.get("watched_address_changes") or []:
        role = normalize_role(chg.get("category"))
        delta = float(chg.get("delta", chg.get("delta_strk", 0.0)))
        abs_d = abs(delta)
        label = chg.get("label", chg.get("address"))
        short_id = _short_addr_id(chg.get("address") or label)
        tx_sigs = {t.get("signal") for t in (chg.get("recent_transfers") or []) if t.get("signal")}

        if role == "treasury" and abs_d >= treasury_min:
            if tx_sigs and tx_sigs.issubset({"INFO_INTERNAL_REFILL", "INFO_BRIDGE_TO_L2"}):
                sev = "INFO"
            else:
                sev = "RED" if delta < 0 else "INFO"
            alerts.append(
                {
                    "id": f"{aid}_treasury_{short_id}",
                    "severity": sev,
                    "category": "onchain_treasury",
                    "message": f"{sym} Treasury {label} delta {delta:+,.0f}",
                }
            )
        elif role == "cex_route" and abs_d >= route_min:
            if tx_sigs and tx_sigs == {"INFO_RETURN_FROM_MM"}:
                sev = "GREEN"
            elif tx_sigs and tx_sigs.issubset({"INFO_INTERNAL_REFILL", "INFO_BRIDGE_TO_L2", "INFO_RETURN_FROM_MM"}):
                sev = "INFO"
            else:
                sev = "RED"
            alerts.append(
                {
                    "id": f"{aid}_cex_route_{short_id}",
                    "severity": sev,
                    "category": "onchain_cex_route",
                    "message": f"{sym} CEX route {label} delta {delta:+,.0f}",
                }
            )
        elif role == "cex" and abs_d >= bridge_cex_min:
            sev = "GREEN" if delta < 0 else "RED"
            alerts.append(
                {
                    "id": f"{aid}_cex_{short_id}",
                    "severity": sev,
                    "category": "onchain_cex",
                    "message": f"{sym} CEX {label} delta {delta:+,.0f}",
                }
            )
        elif role == "bridge" and abs_d >= bridge_cex_min:
            sev = "GREEN" if delta > 0 else "RED"
            alerts.append(
                {
                    "id": f"{aid}_bridge_{short_id}",
                    "severity": sev,
                    "category": "onchain_bridge",
                    "message": f"{sym} Bridge {label} delta {delta:+,.0f}",
                }
            )

    if diffs.get("readme_changed") or diffs.get("readme_status_added") or diffs.get("readme_status_removed") or diffs.get("file_changes"):
        alerts.append(
            {
                "id": f"{aid}_readme_changed",
                "severity": "GREEN",
                "category": "github_readme",
                "message": f"{sym} repository file/status table updated",
            }
        )

    for hit in diffs.get("forum_keyword_hits") or []:
        alerts.append(
            {
                "id": f"{aid}_forum_hit_{hit['id']}",
                "severity": "GREEN",
                "category": "forum_governance",
                "message": f"{sym} forum #{hit['id']} matched {hit['keywords']}",
            }
        )

    unlock_info = compute_unlock_countdown(asset_cfg.get("unlock_schedule"), today=today)
    if unlock_info and unlock_info.get("warn_triggered"):
        alerts.append(
            {
                "id": f"{aid}_unlock_imminent",
                "severity": "RED",
                "category": "supply_unlock",
                "message": f"{sym} unlock on {unlock_info['date']} in {unlock_info['days_remaining']}d",
            }
        )

    earnings_info = compute_earnings_countdown(asset_cfg.get("earnings_schedule"), today=today)
    if earnings_info and earnings_info.get("warn_triggered"):
        alerts.append(
            {
                "id": f"{aid}_earnings_imminent",
                "severity": "RED",
                "category": "equity_earnings",
                "message": f"{sym} earnings on {earnings_info['date']} in {earnings_info['days_remaining']}d",
            }
        )

    spot = cur_asset.get("spot") or {}
    price = spot.get("price_usd") if spot.get("price_usd") is not None else spot.get("price")
    ccy = spot.get("currency") or "USD"
    if price is not None:
        levels = thresh["price_levels"] if "price_levels" in thresh else (thresh.get("price_levels_usd") or {})
        for k in ("support_1", "support_2"):
            lvl = levels.get(k)
            if lvl is not None and float(price) <= float(lvl):
                alerts.append(
                    {
                        "id": f"{aid}_price_{k}",
                        "severity": "GREEN",
                        "category": "price_level",
                        "message": f"{sym} price {_fmt_num(float(price))} {ccy} touched/below {k} {_fmt_num(float(lvl))}",
                    }
                )
        brk = levels.get("breakout_1")
        if brk is not None and float(price) >= float(brk):
            alerts.append(
                {
                    "id": f"{aid}_price_breakout_1",
                    "severity": "GREEN",
                    "category": "price_level",
                    "message": f"{sym} price {_fmt_num(float(price))} {ccy} broke above {_fmt_num(float(brk))}",
                }
            )
        else:
            p_brk = (
                thresh["price_breakout"]
                if "price_breakout" in thresh
                else thresh.get("price_breakout_usd")
            )
            if p_brk is not None and float(price) >= float(p_brk):
                alerts.append(
                    {
                        "id": f"{aid}_price_breakout",
                        "severity": "GREEN",
                        "category": "price_level",
                        "message": f"{sym} price {_fmt_num(float(price))} {ccy} broke above {_fmt_num(float(p_brk))}",
                    }
                )

        zone = (
            thresh["price_accumulation_zone"]
            if "price_accumulation_zone" in thresh
            else thresh.get("price_accumulation_zone_usd")
        )
        if isinstance(zone, list) and len(zone) == 2:
            lo, hi = float(zone[0]), float(zone[1])
            if lo <= float(price) <= hi:
                alerts.append(
                    {
                        "id": f"{aid}_price_zone",
                        "severity": "GREEN",
                        "category": "price_level",
                        "message": f"{sym} price {_fmt_num(float(price))} {ccy} inside accumulation zone [{_fmt_num(lo)}, {_fmt_num(hi)}]",
                    }
                )

        low_52w = spot.get("fifty_two_week_low")
        near_pct = thresh.get("near_52w_low_pct")
        if low_52w is not None and near_pct is not None and float(low_52w) > 0:
            if float(price) <= float(low_52w) * (1.0 + float(near_pct) / 100.0):
                alerts.append(
                    {
                        "id": f"{aid}_near_52w_low",
                        "severity": "GREEN",
                        "category": "price_level",
                        "message": f"{sym} price {_fmt_num(float(price))} {ccy} within {near_pct}% of 52W low {_fmt_num(float(low_52w))}",
                    }
                )

    gas = cur_asset.get("avg_gas_gwei")
    gas_hi = thresh.get("avg_gas_gwei_high")
    if gas is not None and gas_hi is not None and float(gas) > float(gas_hi):
        alerts.append(
            {
                "id": f"{aid}_gas_high",
                "severity": "RED",
                "category": "onchain_gas",
                "message": f"{sym} gas {gas} gwei > {gas_hi}",
            }
        )

    return alerts
