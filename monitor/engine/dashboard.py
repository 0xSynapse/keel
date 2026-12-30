"""ANSI Terminal Dashboard and live watch loop for Keel."""

from __future__ import annotations

import datetime as dt
import time
from typing import Any, Callable

from .debate import compute_nearest_price_level
from .http_client import to_float
from .rules import _fmt_num


class _Ansi:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def wrap(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.enabled else text

    def red(self, text: str) -> str:
        return self.wrap("31", text)

    def green(self, text: str) -> str:
        return self.wrap("32", text)

    def yellow(self, text: str) -> str:
        return self.wrap("33", text)

    def cyan(self, text: str) -> str:
        return self.wrap("36", text)

    def bold(self, text: str) -> str:
        return self.wrap("1", text)

    def dim(self, text: str) -> str:
        return self.wrap("2", text)


def _fmt_spot_price(spot: dict[str, Any]) -> str:
    val = to_float(spot.get("price_usd"))
    if val is None:
        val = to_float(spot.get("price"))
    if val is None:
        return "-"
    ccy = str(spot.get("currency") or "USD")
    prefix = "$" if ccy == "USD" else f"{ccy} "
    return f"{prefix}{_fmt_num(val)}"


def _fmt_net_liquidity(val: float | None) -> str:
    if val is None:
        return "-"
    av = abs(val)
    sign = "-" if val < 0 else ""
    if av >= 1e12:
        return f"{sign}${av / 1e12:.2f}T"
    if av >= 1e9:
        return f"{sign}${av / 1e9:.2f}B"
    if av >= 1e6:
        return f"{sign}${av / 1e6:.2f}M"
    return f"{sign}${av:,.0f}"


def _extract_weights_map(portfolio_summary: dict[str, Any] | None) -> dict[str, dict[str, float | None]]:
    """Extract normalized weight % and target weight % only (never USD values or qty)."""
    if not portfolio_summary or not isinstance(portfolio_summary, dict):
        return {}
    raw = portfolio_summary.get("positions")
    if raw is None:
        raw = portfolio_summary.get("weights_only")
    out: dict[str, dict[str, float | None]] = {}

    if isinstance(raw, dict):
        for key, item in raw.items():
            if not isinstance(item, dict):
                continue
            w = to_float(item.get("weight_pct") if item.get("weight_pct") is not None else item.get("weight"))
            t = to_float(
                item.get("target_weight_pct")
                if item.get("target_weight_pct") is not None
                else item.get("target_pct")
            )
            out[str(key).strip().lower()] = {"weight_pct": w, "target_weight_pct": t}
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            k = str(item.get("asset_id") or item.get("id") or item.get("symbol") or "").strip().lower()
            if not k:
                continue
            w = to_float(item.get("weight_pct") if item.get("weight_pct") is not None else item.get("weight"))
            t = to_float(
                item.get("target_weight_pct")
                if item.get("target_weight_pct") is not None
                else item.get("target_pct")
            )
            out[k] = {"weight_pct": w, "target_weight_pct": t}
    return out


def _alert_sort_key(alert: dict[str, Any]) -> tuple[int, str]:
    sev = str(alert.get("severity") or "INFO").upper()
    if "P0" in sev or sev == "RED":
        rank = 0
    elif sev in ("YELLOW", "WARN", "WARNING"):
        rank = 1
    elif sev == "GREEN":
        rank = 2
    else:
        rank = 3
    return rank, str(alert.get("message") or "")


def _severity_badge(sev: str, c: _Ansi) -> str:
    s = sev.upper()
    if "P0" in s or s == "RED":
        return c.red(f"{s:<7}")
    if s in ("YELLOW", "WARN", "WARNING"):
        return c.yellow(f"{s:<7}")
    if s == "GREEN":
        return c.green(f"{s:<7}")
    return c.dim(f"{s:<7}")


def _regime_badge(regime: str | None, multiplier: float | None, c: _Ansi) -> str:
    reg = str(regime or "-").strip()
    low = reg.lower()
    mult_str = f" {multiplier:g}x" if multiplier is not None else ""
    label = f"{reg}{mult_str}" if reg != "-" else f"-{mult_str}".strip()
    if "tight" in low:
        return c.red(label)
    if "eas" in low:
        return c.green(label)
    if "neut" in low:
        return c.yellow(label)
    return label


def _reference_date(generated_at: str | None) -> dt.date:
    if generated_at:
        try:
            parsed = dt.datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
            return parsed.date()
        except ValueError:
            pass
    return dt.datetime.now(dt.timezone.utc).date()


def render_dashboard(
    assets_data: dict[str, Any],
    macro_data: dict[str, Any] | None = None,
    portfolio_summary: dict[str, Any] | None = None,
    upcoming_events: list[dict[str, Any]] | None = None,
    no_color: bool = False,
    generated_at: str | None = None,
) -> str:
    """Render the Keel pure-stdlib ANSI terminal dashboard."""
    c = _Ansi(enabled=not no_color)
    snapshot_ts = generated_at
    if (
        isinstance(assets_data, dict)
        and "assets" in assets_data
        and isinstance(assets_data["assets"], dict)
        and "spot" not in assets_data
    ):
        assets_map = assets_data["assets"]
        if not snapshot_ts:
            snapshot_ts = assets_data.get("fetched_at_utc")
    else:
        assets_map = assets_data if isinstance(assets_data, dict) else {}

    ts_label = snapshot_ts or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    macro = macro_data if isinstance(macro_data, dict) else {}
    regime_str = _regime_badge(
        macro.get("regime"),
        to_float(macro.get("regime_multiplier") if macro.get("regime_multiplier") is not None else macro.get("multiplier")),
        c,
    )
    net_liq_val = to_float(
        macro.get("net_liquidity_usd") if macro.get("net_liquidity_usd") is not None else macro.get("net_liquidity")
    )
    us2y_val = to_float(macro.get("us2y_pct") if macro.get("us2y_pct") is not None else macro.get("us2y"))
    move_val = to_float(macro.get("move_index") if macro.get("move_index") is not None else macro.get("move"))
    dxy_val = to_float(macro.get("dxy"))

    net_liq_str = _fmt_net_liquidity(net_liq_val)
    us2y_str = f"{us2y_val:.2f}%" if us2y_val is not None else "-"
    move_str = f"{move_val:.1f}" if move_val is not None else "-"
    dxy_str = f"{dxy_val:.2f}" if dxy_val is not None else "-"

    lines: list[str] = [
        c.bold("Keel Terminal") + f" | {ts_label}",
        (
            f"Macro: {regime_str} | NetLiq: {net_liq_str} | "
            f"US2Y: {us2y_str} | MOVE: {move_str} | DXY: {dxy_str}"
        ),
        "",
        (
            f"{'ASSET':<10} | {'CLASS':<6} | {'PRICE':<12} | {'1D/24H':<8} | "
            f"{'DIST TO LEVEL':<26} | {'WEIGHT (TGT)'}"
        ),
        "-" * 88,
    ]

    weights_map = _extract_weights_map(portfolio_summary)
    all_alerts: list[dict[str, Any]] = []
    catalysts: list[tuple[int, str]] = []

    for aid, info in assets_map.items():
        if not isinstance(info, dict):
            continue
        sym = str(info.get("symbol") or aid).upper()
        aclass = str(info.get("asset_class") or "crypto")
        spot = info.get("spot") if isinstance(info.get("spot"), dict) else {}
        price_str = _fmt_spot_price(spot)

        spot_price = to_float(spot.get("price_usd"))
        if spot_price is None:
            spot_price = to_float(spot.get("price"))

        chg = to_float(spot.get("change_24h_pct") if spot.get("change_24h_pct") is not None else spot.get("change_1d_pct"))
        if chg is not None:
            raw_chg = f"{chg:+.2f}%"
            if chg > 0:
                chg_str = c.green(f"{raw_chg:<8}")
            elif chg < 0:
                chg_str = c.red(f"{raw_chg:<8}")
            else:
                chg_str = f"{raw_chg:<8}"
        else:
            chg_str = f"{'-':<8}"

        cfg_block = info.get("asset_cfg") if isinstance(info.get("asset_cfg"), dict) else {}
        thresholds = info.get("thresholds") or cfg_block.get("thresholds") or {}
        price_levels = info.get("price_levels") or cfg_block.get("price_levels")
        nearest = compute_nearest_price_level(spot_price, thresholds, price_levels)
        if nearest:
            dist_raw = f"{nearest['kind']} {_fmt_num(nearest['level'])} ({nearest['distance_pct']:+.1f}%)"
        else:
            dist_raw = "-"

        w_entry = weights_map.get(str(aid).lower()) or weights_map.get(sym.lower())
        if w_entry and w_entry.get("weight_pct") is not None:
            w_pct = f"{w_entry['weight_pct']:.1f}%"
            t_pct = f"{w_entry['target_weight_pct']:.1f}%" if w_entry.get("target_weight_pct") is not None else "-"
            weight_str = f"{w_pct} ({t_pct})"
        elif w_entry and w_entry.get("target_weight_pct") is not None:
            weight_str = f"- ({w_entry['target_weight_pct']:.1f}%)"
        else:
            weight_str = "-"

        lines.append(
            f"{sym:<10} | {aclass:<6} | {price_str:<12} | {chg_str} | {dist_raw[:26]:<26} | {weight_str}"
        )

        for a in info.get("alerts") or []:
            if isinstance(a, dict):
                all_alerts.append(a)

        uc = info.get("unlock_countdown")
        if isinstance(uc, dict):
            days = uc.get("days_remaining")
            if isinstance(days, int) and 0 <= days <= 14:
                catalysts.append((days, f"{days:>2}d | {sym} Token Unlock ({uc.get('date')})"))

        ec = info.get("earnings_countdown")
        if isinstance(ec, dict):
            days = ec.get("days_remaining")
            if isinstance(days, int) and 0 <= days <= 14:
                catalysts.append((days, f"{days:>2}d | {sym} Earnings ({ec.get('date')})"))

    if portfolio_summary and portfolio_summary.get("fx_complete") is False:
        missing = ", ".join(portfolio_summary.get("missing_fx_currencies") or []) or "unknown"
        all_alerts.append(
            {
                "severity": "P0_RED",
                "message": f"FX incomplete for {missing}; portfolio weights exclude unvalued positions",
            }
        )

    for warn in (
        (portfolio_summary or {}).get("guardrail_warnings")
        or (portfolio_summary or {}).get("guardrail_breaches")
        or []
    ):
        if isinstance(warn, dict):
            all_alerts.append(
                {
                    "severity": warn.get("severity") or "YELLOW",
                    "message": warn.get("message") or str(warn),
                }
            )
        elif warn:
            all_alerts.append({"severity": "YELLOW", "message": str(warn)})

    all_alerts.sort(key=_alert_sort_key)
    lines.extend(["", c.bold("Triggered Alerts")])
    if all_alerts:
        for a in all_alerts:
            sev = str(a.get("severity") or "INFO").upper()
            lines.append(f"  [{_severity_badge(sev, c)}] {a.get('message', '')}")
    else:
        lines.append("  None (all assets within thresholds)")

    ref_day = _reference_date(snapshot_ts)
    for ev in upcoming_events or []:
        if not isinstance(ev, dict) or not ev.get("date"):
            continue
        try:
            ev_day = dt.date.fromisoformat(str(ev["date"]))
        except ValueError:
            continue
        days = (ev_day - ref_day).days
        if 0 <= days <= 14:
            name = ev.get("name") or ev.get("title") or "Event"
            time_et = f" {ev['time_et']} ET" if ev.get("time_et") else ""
            catalysts.append((days, f"{days:>2}d | {ev['date']}{time_et} - {name}"))

    catalysts.sort(key=lambda item: (item[0], item[1]))
    lines.extend(["", c.bold("Upcoming Catalysts (<= 14d)")])
    if catalysts:
        for _, text in catalysts:
            lines.append(f"  {text}")
    else:
        lines.append("  None within 14d")

    return "\n".join(lines) + "\n"


def run_dashboard_watch(
    render_fn: Callable[[], str],
    interval_sec: int = 60,
    max_iterations: int | None = None,
) -> int:
    """Continuously clear screen and render dashboard until interrupted or max_iterations reached."""
    iterations = 0
    try:
        while True:
            print("\033[2J\033[H" + render_fn(), end="", flush=True)
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                return 0
            time.sleep(interval_sec)
    except KeyboardInterrupt:
        return 0
