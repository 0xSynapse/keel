"""Unit tests for Research Brief, Context Vault, Adversarial Debate, and Dashboard."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import pathlib
import re
import sys
import unittest
import urllib.error
from unittest import mock

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

from engine.dashboard import render_dashboard, run_dashboard_watch  # noqa: E402
from engine.debate import (  # noqa: E402
    build_adversarial_prompt,
    build_context_vault,
    detect_llm_provider,
    format_brief_markdown,
    run_adversarial_debate,
)


def _sample_asset_cfg() -> dict:
    return {
        "id": "nvda",
        "symbol": "NVDA",
        "name": "NVIDIA Corporation",
        "asset_class": "equity",
        "archetype": "equity_growth",
        "earnings_schedule": {"warn_days_before": 5, "dates": ["2027-01-10"]},
        "thresholds": {
            "price_levels": {
                "support_1": 120.0,
                "breakout_1": 160.0,
                "alert_1": 110.0,
            }
        },
    }


def _sample_live_data() -> dict:
    return {
        "spot": {
            "price": 135.0,
            "price_usd": 135.0,
            "currency": "USD",
            "change_24h_pct": 2.45,
            "fifty_two_week_low": 90.0,
            "fifty_two_week_high": 155.0,
            "source": "yahoo_finance",
        },
        "alerts": [
            {"id": "nvda_info", "severity": "INFO", "category": "market", "message": "Volume normal"},
            {"id": "nvda_red", "severity": "RED", "category": "earnings", "message": "Earnings in 3d"},
        ],
        "github_repos": [
            {
                "repo": "nvidia/cuda-samples",
                "latest_commit_sha": "abcdef123456",
                "commits": [{"sha": "abcdef123456", "message": "Add Blackwell sample", "date": "2026-12-28"}],
                "readme_status_rows": ["CUDA 13.0 | Active"],
            }
        ],
        "forums": [
            {
                "url": "https://forum.example.com/latest.json",
                "topics": [{"id": 42, "title": "Rubin roadmap", "posts_count": 18}],
            }
        ],
        "diffs": {
            "forum_keyword_hits": [{"id": 42, "title": "Rubin roadmap", "keywords": ["rubin"]}],
        },
        "earnings_countdown": {"date": "2027-01-10", "days_remaining": 12, "warn_triggered": False},
    }


def _sample_thesis() -> dict:
    return {
        "status": "active",
        "summary": "Datacenter AI compute moat drives sustained margin expansion.",
        "invalidation": [
            "Gross margin drops below 68% for two consecutive quarters",
            "Hyperscaler custom ASIC share exceeds 40% of inference workloads",
        ],
        "notes": [
            {"created_at": "2026-12-20T10:00:00Z", "note": "Channel checks confirm rack-scale demand."},
        ],
    }


def _sample_macro() -> dict:
    return {
        "regime": "Tightening",
        "regime_multiplier": 0.7,
        "net_liquidity_usd": 6_120_000_000_000,
        "us2y_pct": 4.35,
        "us10y_pct": 4.52,
        "move_index": 108.4,
        "dxy": 106.25,
        "snapshot_date": "2026-12-29",
    }


def _sample_sec() -> dict:
    return {
        "revenue": 35_100_000_000,
        "op_margin_pct": 62.3,
        "fcf": 16_800_000_000,
        "net_debt": -29_000_000_000,
        "period_basis": "Q3 FY26",
    }


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class TestContextVaultAndBrief(unittest.TestCase):
    def test_context_hash_deterministic_across_timestamps(self) -> None:
        cfg = _sample_asset_cfg()
        live = _sample_live_data()
        thesis = _sample_thesis()
        macro = _sample_macro()
        sec = _sample_sec()
        gov = {"space": "nvidia.eth", "proposals": [{"id": "p1", "title": "Grant", "state": "active"}]}

        t1 = dt.datetime(2026, 12, 29, 8, 0, 0, tzinfo=dt.timezone.utc)
        t2 = dt.datetime(2026, 12, 29, 23, 59, 59, tzinfo=dt.timezone.utc)

        with mock.patch("engine.debate.dt") as mock_dt:
            mock_dt.datetime.now.return_value = t1
            mock_dt.timezone = dt.timezone
            v1 = build_context_vault(cfg, live, thesis, macro, sec, gov)

            mock_dt.datetime.now.return_value = t2
            v2 = build_context_vault(cfg, live, thesis, macro, sec, gov)

        self.assertEqual(v1["context_hash"], v2["context_hash"])
        self.assertEqual(len(v1["context_hash"]), 16)
        self.assertNotEqual(v1["generated_at_utc"], v2["generated_at_utc"])
        self.assertEqual(v1["fundamentals"]["revenue"], 35_100_000_000)
        self.assertEqual(v1["governance"]["active_count"], 1)
        self.assertEqual(v1["live_market"]["nearest_price_level"]["kind"], "BUY")

    def test_privacy_invariant_strips_holdings_and_cost_fields(self) -> None:
        malformed_cfg = {
            **_sample_asset_cfg(),
            "qty": 999,
            "avg_cost": 42.5,
            "cost_basis_usd": 42457.5,
        }
        malformed_live = {
            **_sample_live_data(),
            "position_usd": 134865.0,
            "holdings": {"qty": 999, "holdings_usd": 134865.0},
        }
        malformed_thesis = {
            **_sample_thesis(),
            "cash_balance": 88888.0,
            "position_size_usd": 134865.0,
            "unrealized_pnl_usd": 92407.5,
        }

        vault = build_context_vault(
            malformed_cfg,
            live_data=malformed_live,
            thesis_data=malformed_thesis,
            macro_data=_sample_macro(),
        )
        dumped = json.dumps(vault)

        for forbidden_key in (
            "qty",
            "avg_cost",
            "cost_basis_usd",
            "position_usd",
            "holdings",
            "holdings_usd",
            "cash_balance",
            "position_size_usd",
            "unrealized_pnl_usd",
        ):
            self.assertNotIn(f'"{forbidden_key}"', dumped)

        for forbidden_val in ("999", "42457.5", "134865", "88888", "92407.5"):
            self.assertNotIn(forbidden_val, dumped)

        # Market-wide macro liquidity must NOT be stripped.
        self.assertEqual(vault["macro_regime"]["net_liquidity_usd"], 6_120_000_000_000)

    def test_format_brief_markdown_contains_all_sections(self) -> None:
        vault = build_context_vault(
            _sample_asset_cfg(),
            live_data=_sample_live_data(),
            thesis_data=_sample_thesis(),
            macro_data=_sample_macro(),
            sec_data=_sample_sec(),
            snapshot_gov={"space": "dao.eth", "proposals": [{"id": "1", "title": "Proposal A", "state": "active"}]},
        )
        md = format_brief_markdown(vault)
        for heading in (
            "Context Hash",
            "Asset Profile & Levels",
            "Macro Regime",
            "Active Thesis & Invalidation",
            "Notes",
            "Live Market & Catalysts",
            "Fundamentals / Governance",
        ):
            self.assertIn(heading, md)
        self.assertIn(vault["context_hash"], md)
        self.assertIn("Q3 FY26", md)
        self.assertIn("Proposal A", md)


class TestAdversarialDebate(unittest.TestCase):
    def test_detect_llm_provider_priority_order(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(detect_llm_provider())

        with mock.patch.dict(
            os.environ,
            {
                "GEMINI_API_KEY": "g-key",
                "ANTHROPIC_API_KEY": "a-key",
                "OPENAI_API_KEY": "o-key",
            },
            clear=True,
        ):
            self.assertEqual(detect_llm_provider(), ("gemini", "g-key"))

        with mock.patch.dict(
            os.environ,
            {"GEMINI_API_KEY": "   ", "ANTHROPIC_API_KEY": "a-key", "OPENAI_API_KEY": "o-key"},
            clear=True,
        ):
            self.assertEqual(detect_llm_provider(), ("anthropic", "a-key"))

        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "o-key"}, clear=True):
            self.assertEqual(detect_llm_provider(), ("openai", "o-key"))

    def test_manual_prompt_and_force_manual(self) -> None:
        vault = build_context_vault(_sample_asset_cfg(), _sample_live_data(), _sample_thesis(), _sample_macro())
        prompt = build_adversarial_prompt(vault, focus="Check margin durability")
        self.assertIn("Stage 1: Bull Case", prompt)
        self.assertIn("Stage 2: Bear Case", prompt)
        self.assertIn("Stage 3: Risk Judge Verdict", prompt)
        self.assertIn("Check margin durability", prompt)
        self.assertIn(vault["context_hash"], prompt)

        with mock.patch.dict(os.environ, {}, clear=True):
            res = run_adversarial_debate(vault, focus="Check margin durability")
        self.assertEqual(res["mode"], "manual")
        self.assertIsNone(res["provider"])
        self.assertEqual(res["context_hash"], vault["context_hash"])
        self.assertIn("keel debate save nvda", res["save_hint"])

        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "secret"}, clear=True):
            forced = run_adversarial_debate(vault, force_manual=True)
        self.assertEqual(forced["mode"], "manual")
        self.assertIsNone(forced["provider"])

    def test_mocked_gemini_three_stage_debate(self) -> None:
        vault = build_context_vault(_sample_asset_cfg(), _sample_live_data(), _sample_thesis(), _sample_macro())
        calls: list[tuple[str, dict]] = []

        def fake_urlopen(req, timeout=None, context=None):
            body = json.loads(req.data.decode("utf-8"))
            headers = {k.lower(): v for k, v in req.header_items()}
            calls.append((req.full_url, body, headers))
            idx = len(calls)
            if idx == 1:
                txt = "Steelman Bull: Compute moat and FCF strength."
            elif idx == 2:
                txt = "Bear Falsification: Custom ASIC pressure + Tightening 0.7x macro."
            else:
                txt = json.dumps(
                    {
                        "verdict": "HOLD_NEUTRAL",
                        "confidence_pct": 68,
                        "upgrade_condition": "Net liquidity turns Easing",
                        "exit_condition": "Gross margin < 68%",
                    }
                )
            return _FakeHTTPResponse({"candidates": [{"content": {"parts": [{"text": txt}]}}]})

        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "gem-123"}, clear=True):
            with mock.patch("engine.http_client.urllib.request.urlopen", side_effect=fake_urlopen):
                res = run_adversarial_debate(vault, focus="ASIC threat")

        self.assertEqual(len(calls), 3)
        self.assertIn("gemini-2.5-flash:generateContent", calls[0][0])
        self.assertNotIn("key=", calls[0][0])
        self.assertEqual(calls[0][2].get("x-goog-api-key"), "gem-123")
        self.assertIn("Steelman Bull", calls[1][1]["contents"][0]["parts"][0]["text"])
        self.assertIn("Bear Falsification", calls[2][1]["contents"][0]["parts"][0]["text"])
        self.assertEqual(res["mode"], "llm")
        self.assertEqual(res["provider"], "gemini")
        self.assertEqual(res["verdict"], "HOLD_NEUTRAL")
        self.assertEqual(res["confidence_pct"], 68)

    def test_mocked_anthropic_regex_fallback_parsing(self) -> None:
        vault = build_context_vault(_sample_asset_cfg(), _sample_live_data(), _sample_thesis(), _sample_macro())
        calls: list[tuple[str, dict]] = []

        def fake_urlopen(req, timeout=None, context=None):
            calls.append((req.full_url, dict(req.header_items())))
            idx = len(calls)
            if idx == 1:
                txt = "Bull output"
            elif idx == 2:
                txt = "Bear output"
            else:
                txt = "Verdict: TRIM_RISK\nConfidence: 74%\nKey condition: Wait for CPI."
            return _FakeHTTPResponse({"content": [{"type": "text", "text": txt}]})

        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "ant-123"}, clear=True):
            with mock.patch("engine.http_client.urllib.request.urlopen", side_effect=fake_urlopen):
                res = run_adversarial_debate(vault)

        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][0], "https://api.anthropic.com/v1/messages")
        self.assertEqual(res["provider"], "anthropic")
        self.assertEqual(res["verdict"], "TRIM_RISK")
        self.assertEqual(res["confidence_pct"], 74)

    def test_mocked_openai_and_http_error_fallback(self) -> None:
        vault = build_context_vault(_sample_asset_cfg(), _sample_live_data(), _sample_thesis(), _sample_macro())
        calls = []

        def fake_openai_ok(req, timeout=None, context=None):
            calls.append(req.full_url)
            idx = len(calls)
            if idx < 3:
                txt = f"Stage {idx}"
            else:
                txt = '```json\n{"verdict": "ACCUMULATE", "confidence_pct": 81}\n```'
            return _FakeHTTPResponse({"choices": [{"message": {"content": txt}}]})

        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "oa-123"}, clear=True):
            with mock.patch("engine.debate.urllib.request.urlopen", side_effect=fake_openai_ok):
                res = run_adversarial_debate(vault)
        self.assertEqual(res["provider"], "openai")
        self.assertEqual(res["verdict"], "ACCUMULATE")
        self.assertEqual(res["confidence_pct"], 81)

        # Stage 2 network failure must fall back cleanly to manual mode without raising
        stage = {"n": 0}

        def fake_fail_stage2(req, timeout=None, context=None):
            stage["n"] += 1
            if stage["n"] == 1:
                return _FakeHTTPResponse({"choices": [{"message": {"content": "Stage 1 OK"}}]})
            raise urllib.error.URLError("network timeout")

        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "oa-123"}, clear=True):
            with mock.patch("engine.debate.urllib.request.urlopen", side_effect=fake_fail_stage2):
                fb = run_adversarial_debate(vault)
        self.assertEqual(fb["mode"], "manual")
        self.assertEqual(fb["fallback_from"], "openai")
        self.assertIn("network timeout", fb["error"])
        self.assertIn("Stage 1: Bull Case", fb["prompt"])

    def test_unparseable_judge_is_parse_error_not_hold(self) -> None:
        vault = build_context_vault(_sample_asset_cfg(), _sample_live_data(), _sample_thesis(), _sample_macro())
        calls: list[int] = []

        def fake_openai(req, timeout=None, context=None):
            calls.append(1)
            txt = f"Stage {len(calls)}" if len(calls) < 3 else "The committee remains constructive but offers no structured verdict."
            return _FakeHTTPResponse({"choices": [{"message": {"content": txt}}]})

        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "oa-123"}, clear=True):
            with mock.patch("engine.debate.urllib.request.urlopen", side_effect=fake_openai):
                res = run_adversarial_debate(vault)

        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "parse_error")
        self.assertIsNone(res["verdict"])
        self.assertNotEqual(res.get("verdict"), "HOLD_NEUTRAL")
        self.assertEqual(res["llm_audit"]["status"], "parse_error")


class TestDashboard(unittest.TestCase):
    def test_render_dashboard_no_color_and_ansi_color(self) -> None:
        assets_data = {
            "strk": {
                "symbol": "STRK",
                "asset_class": "crypto",
                "spot": {"price": 0.45, "price_usd": 0.45, "change_24h_pct": -3.2},
                "thresholds": {"price_levels": {"buy": 0.40, "trim": 0.80}},
                "unlock_countdown": {"date": "2027-01-03", "days_remaining": 5},
                "alerts": [
                    {"severity": "INFO", "message": "STRK info note"},
                    {"severity": "P0_RED", "message": "STRK CEX route outflow"},
                ],
            },
            "nvda": {
                "symbol": "NVDA",
                "asset_class": "equity",
                "spot": {"price": 135.0, "price_usd": 135.0, "change_24h_pct": 2.5},
                "thresholds": {"price_levels": {"support_1": 120.0, "breakout_1": 140.0}},
                "earnings_countdown": {"date": "2027-01-09", "days_remaining": 11},
                "alerts": [
                    {"severity": "GREEN", "message": "NVDA near breakout"},
                ],
            },
        }
        portfolio_summary = {
            "positions": {
                "strk": {"weight_pct": 12.5, "target_weight_pct": 15.0, "position_usd": 99999},
                "nvda": {"weight_pct": 22.0, "target_weight_pct": 20.0, "qty": 500},
            },
            "guardrail_warnings": [
                {"severity": "YELLOW", "message": "NVDA weight above 20% target"},
            ],
        }
        upcoming_events = [
            {"date": "2027-01-01", "time_et": "08:30", "name": "US PMI"},
            {"date": "2027-02-15", "name": "Too Far Future"},
        ]

        plain = render_dashboard(
            assets_data,
            macro_data=_sample_macro(),
            portfolio_summary=portfolio_summary,
            upcoming_events=upcoming_events,
            no_color=True,
            generated_at="2026-12-29T12:00:00Z",
        )
        # Zero ANSI escape codes when no_color=True
        self.assertIsNone(re.search(r"\x1b\[|\033\[", plain))
        self.assertIn("Keel Terminal | 2026-12-29T12:00:00Z", plain)
        self.assertIn("Tightening 0.7x", plain)
        self.assertIn("$6.12T", plain)
        self.assertIn("ASSET      | CLASS  | PRICE        | 1D/24H   | DIST TO LEVEL              | WEIGHT (TGT)", plain)
        self.assertIn("12.5% (15.0%)", plain)
        self.assertIn("22.0% (20.0%)", plain)
        # Never leak USD position values or qty on dashboard
        self.assertNotIn("99999", plain)
        self.assertNotIn("500", plain)

        # Alert sorting: P0_RED -> YELLOW -> GREEN -> INFO
        idx_p0 = plain.index("STRK CEX route outflow")
        idx_yel = plain.index("NVDA weight above 20% target")
        idx_grn = plain.index("NVDA near breakout")
        idx_inf = plain.index("STRK info note")
        self.assertTrue(idx_p0 < idx_yel < idx_grn < idx_inf)

        # Upcoming catalysts sorted ascending and <= 14d filtered
        idx_pmi = plain.index("US PMI")
        idx_unlock = plain.index("STRK Token Unlock")
        idx_earn = plain.index("NVDA Earnings")
        self.assertTrue(idx_pmi < idx_unlock < idx_earn)
        self.assertNotIn("Too Far Future", plain)

        colored = render_dashboard(
            assets_data,
            macro_data=_sample_macro(),
            portfolio_summary=portfolio_summary,
            upcoming_events=upcoming_events,
            no_color=False,
            generated_at="2026-12-29T12:00:00Z",
        )
        self.assertIn("\033[31m", colored)
        self.assertIn("\033[32m", colored)
        self.assertIn("\033[33m", colored)

    def test_render_dashboard_empty_weights_and_missing_macro(self) -> None:
        assets_data = {
            "btc": {
                "symbol": "BTC",
                "asset_class": "crypto",
                "spot": {"price": 50000.0},
            }
        }
        out = render_dashboard(assets_data, macro_data=None, portfolio_summary=None, no_color=True)
        self.assertIn("NetLiq: - | US2Y: - | MOVE: - | DXY: -", out)
        self.assertIn("BTC        | crypto | $50,000      | -        | -                          | -", out)
        self.assertIn("None (all assets within thresholds)", out)
        self.assertIn("None within 14d", out)

    def test_run_dashboard_watch_max_iterations_and_interrupt(self) -> None:
        buf = io.StringIO()
        counter = {"n": 0}

        def render_fn() -> str:
            counter["n"] += 1
            return f"FRAME {counter['n']}\n"

        with mock.patch("sys.stdout", new=buf):
            with mock.patch("engine.dashboard.time.sleep") as mock_sleep:
                rc = run_dashboard_watch(render_fn, interval_sec=15, max_iterations=2)

        self.assertEqual(rc, 0)
        self.assertEqual(counter["n"], 2)
        mock_sleep.assert_called_once_with(15)
        output = buf.getvalue()
        self.assertEqual(output.count("\033[2J\033[H"), 2)
        self.assertIn("FRAME 1", output)
        self.assertIn("FRAME 2", output)

        # KeyboardInterrupt exits cleanly with 0
        with mock.patch("sys.stdout", new=io.StringIO()):
            with mock.patch("engine.dashboard.time.sleep", side_effect=KeyboardInterrupt):
                rc_int = run_dashboard_watch(render_fn, interval_sec=15)
        self.assertEqual(rc_int, 0)


if __name__ == "__main__":
    unittest.main()
