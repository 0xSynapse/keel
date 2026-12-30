"""Unit tests for Keel v3.1.0 domain service facade and tool schemas."""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

from engine import http_client  # noqa: E402
from server import AgentTaskStore, AuthContext, handle_a2a_jsonrpc  # noqa: E402
from service import (  # noqa: E402
    PRIVATE_TOOL_NAMES,
    PUBLIC_TOOL_NAMES,
    TOOL_SPECS,
    KeelService,
)


def _write_test_config(root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    assets_dir = root / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = root / "config.yaml"
    today = dt.datetime.now(dt.timezone.utc).date()
    ev_date = (today + dt.timedelta(days=10)).isoformat()
    unlock_date = (today + dt.timedelta(days=5)).isoformat()
    earn_date = (today + dt.timedelta(days=20)).isoformat()

    cfg_path.write_text(
        f"""
timezone: "UTC"
assets_dir: "assets"
security:
  enforce_allowlist: true
  custom_llm_hosts: []
data:
  allow_unofficial_sources: true
  fx_primary: "frankfurter"
portfolio:
  base_currency: "USD"
  default_book: "default"
compliance:
  dlp_enabled: true
  restricted_tickers: []
  block_patterns: []
database:
  url_env: "KEEL_DATABASE_URL"
  default_url: "postgresql:///keel"
risk:
  kelly_fraction: 0.25
  max_single_altcoin_pct: 25.0
  max_single_equity_pct: 20.0
  max_core_single_asset_pct: 100.0
  min_core_and_cash_pct: 30.0
  min_cash_pct: 0.0
  regime_multipliers:
    Tightening: 0.7
    Neutral: 0.9
    Easing: 1.0
macro:
  upcoming_events:
    - date: "{ev_date}"
      time_et: "08:30"
      name: "US CPI Release"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    (assets_dir / "btc.json").write_text(
        json.dumps(
            {
                "id": "btc",
                "symbol": "BTC",
                "name": "Bitcoin",
                "asset_class": "crypto",
                "enabled": True,
                "archetype": "monetary_scarcity",
                "spot": {"binance_symbol": "BTCUSDT"},
                "onchain": {"type": "none"},
                "thresholds": {"price_levels": {"support_1": 80000, "breakout_1": 110000}},
            }
        ),
        encoding="utf-8",
    )

    (assets_dir / "strk.json").write_text(
        json.dumps(
            {
                "id": "strk",
                "symbol": "STRK",
                "name": "Starknet",
                "asset_class": "crypto",
                "enabled": True,
                "archetype": "monetary_scarcity",
                "spot": {"binance_symbol": "STRKUSDT"},
                "onchain": {
                    "type": "evm_erc20",
                    "chain": "ethereum",
                    "contract": "0xCa14007Eff0dB1f8135f4C25B34De49AB0d42766",
                    "decimals": 18,
                    "watched_addresses": [
                        {
                            "address": "0x1521f00f0D805b4Aefc518D163F7ab84e4dfD68c",
                            "label": "Treasury Safe",
                            "category": "treasury",
                        }
                    ],
                },
                "unlock_schedule": {"amount": 1000000, "warn_days_before": 3, "dates": [unlock_date]},
                "thresholds": {"price_levels": {"support_1": 0.35}},
            }
        ),
        encoding="utf-8",
    )

    (assets_dir / "nvda.json").write_text(
        json.dumps(
            {
                "id": "nvda",
                "symbol": "NVDA",
                "name": "NVIDIA Corp",
                "asset_class": "equity",
                "enabled": True,
                "archetype": "equity_growth",
                "spot": {"yahoo_symbol": "NVDA", "currency": "USD"},
                "onchain": {"type": "none"},
                "earnings_schedule": {"warn_days_before": 5, "dates": [earn_date]},
                "thresholds": {"price_levels": {"support_1": 110.0, "breakout_1": 160.0}},
            }
        ),
        encoding="utf-8",
    )
    return cfg_path, assets_dir


class TestKeelServiceV31(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._tmpdir.name)
        self.cfg_path, self.assets_dir = _write_test_config(root)
        self.service = KeelService(
            config_path=self.cfg_path,
            assets_dir=self.assets_dir,
            db_url="postgresql:///keel_test_offline",
        )

    def tearDown(self) -> None:
        http_client.configure_network_policy()
        self._tmpdir.cleanup()

    def _assert_envelope(self, res: dict, expected_ok: bool = True) -> None:
        self.assertIsInstance(res, dict)
        self.assertEqual(res.get("ok"), expected_ok)
        self.assertIsInstance(res.get("summary"), str)
        self.assertTrue(res["summary"])
        self.assertIsInstance(res.get("data"), dict)
        meta = res.get("meta")
        self.assertIsInstance(meta, dict)
        self.assertIsInstance(meta.get("as_of_utc"), str)
        self.assertTrue(meta["as_of_utc"].endswith("Z"))
        self.assertIsInstance(meta.get("cached"), bool)
        self.assertIsInstance(meta.get("sources"), list)
        self.assertIsInstance(meta.get("latency_ms"), float)

    # 1. Tool specs & RBAC visibility
    def test_list_tools_for_role_and_schemas(self) -> None:
        self.assertEqual(len(TOOL_SPECS), 10)
        self.assertEqual(len(PUBLIC_TOOL_NAMES), 7)
        self.assertEqual(len(PRIVATE_TOOL_NAMES), 3)

        for spec in TOOL_SPECS:
            self.assertIn("name", spec)
            self.assertIn("description", spec)
            self.assertIn(spec["tier"], ("public", "private"))
            self.assertIn(spec["rest_method"], ("GET", "POST"))
            self.assertTrue(spec["rest_path"].startswith("/v1/"))
            schema = spec["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertIsInstance(schema["properties"], dict)
            self.assertIsInstance(schema["required"], list)

        research_tools = self.service.list_tools_for_role("research")
        self.assertEqual({t["name"] for t in research_tools}, PUBLIC_TOOL_NAMES)

        owner_no_priv = self.service.list_tools_for_role("owner", private_api_enabled=False)
        self.assertEqual({t["name"] for t in owner_no_priv}, PUBLIC_TOOL_NAMES)

        owner_priv = self.service.list_tools_for_role("owner", private_api_enabled=True)
        self.assertEqual(
            {t["name"] for t in owner_priv},
            PUBLIC_TOOL_NAMES | PRIVATE_TOOL_NAMES,
        )

    # 2. RBAC enforcement & argument validation on dispatch_tool
    def test_dispatch_tool_rbac_and_validation(self) -> None:
        for priv_tool in sorted(PRIVATE_TOOL_NAMES):
            with self.assertRaises(PermissionError):
                self.service.dispatch_tool("research", priv_tool, {})
            with self.assertRaises(PermissionError):
                self.service.dispatch_tool("owner", priv_tool, {}, private_api_enabled=False)

        with self.assertRaises(KeyError):
            self.service.dispatch_tool("owner", "does_not_exist", {}, private_api_enabled=True)

        with self.assertRaises(ValueError):
            self.service.dispatch_tool("research", "analyze_asset", {})

        with self.assertRaises(ValueError):
            self.service.dispatch_tool(
                "research",
                "analyze_asset",
                {"symbol_or_id": "btc", "unknown_param": 123},
            )

        with self.assertRaises(ValueError):
            self.service.dispatch_tool(
                "research",
                "evaluate_position_sizing",
                {"symbol_or_id": "strk", "win_prob": 0.0, "upside": 2.0, "downside": 0.4},
            )
        with self.assertRaises(ValueError):
            self.service.dispatch_tool(
                "research",
                "evaluate_position_sizing",
                {"symbol_or_id": "strk", "win_prob": 1.0, "upside": 2.0, "downside": 0.4},
            )
        with self.assertRaises(ValueError):
            self.service.dispatch_tool(
                "research",
                "evaluate_position_sizing",
                {"symbol_or_id": "strk", "win_prob": 0.55, "upside": 2.0, "downside": 1.5},
            )
        with self.assertRaises(ValueError):
            self.service.dispatch_tool(
                "research",
                "evaluate_position_sizing",
                {"symbol_or_id": "strk", "win_prob": float("nan"), "upside": 2.0, "downside": 0.4},
            )

    # 3. All 7 public tools return valid envelopes (and never touch private holdings)
    def test_public_tools_envelopes_and_privacy(self) -> None:
        with (
            mock.patch("engine.db.list_positions", side_effect=AssertionError("Must not read private positions")),
            mock.patch("engine.db.list_trades", side_effect=AssertionError("Must not read private trades")),
            mock.patch("engine.db.get_thesis_and_notes", side_effect=AssertionError("Must not read private theses")),
        ):
            # 1) analyze_asset (crypto + onchain)
            with (
                mock.patch(
                    "engine.adapters.fetch_spot_prices",
                    return_value={"strk": {"price": 0.45, "price_usd": 0.45, "change_24h_pct": 3.2, "source": "binance"}},
                ),
                mock.patch("engine.adapters.fetch_evm_chain_head", return_value=(21000000, 12.5)),
                mock.patch(
                    "engine.adapters.fetch_evm_erc20_state",
                    return_value=(10_000_000_000, [{"address": "0x1521", "balance": 1000.0}]),
                ),
            ):
                res_crypto = self.service.dispatch_tool("research", "analyze_asset", {"symbol_or_id": "strk"})
                self._assert_envelope(res_crypto, True)
                self.assertEqual(res_crypto["data"]["asset_id"], "strk")
                self.assertEqual(res_crypto["data"]["onchain"]["block_number"], 21000000)

            # 1b) analyze_asset (equity + Reverse DCF)
            with (
                mock.patch(
                    "engine.adapters.fetch_equity_quote",
                    return_value={"price": 135.0, "price_usd": 135.0, "currency": "USD", "source": "yahoo_finance"},
                ),
                mock.patch(
                    "engine.sec_edgar.fetch_sec_fundamentals",
                    return_value={
                        "revenue": 100_000_000_000,
                        "fcf": 40_000_000_000,
                        "net_debt": -20_000_000_000,
                        "shares_outstanding": 24_500_000_000,
                        "period_basis": "TTM",
                    },
                ),
            ):
                res_eq = self.service.dispatch_tool("research", "analyze_asset", {"symbol_or_id": "NVDA"})
                self._assert_envelope(res_eq, True)
                self.assertEqual(res_eq["data"]["valuation"]["model"], "reverse_dcf")
                self.assertEqual(res_eq["data"]["valuation"]["reverse_dcf"]["status"], "ok")

            # 2) get_macro_regime
            with (
                mock.patch(
                    "engine.macro.fetch_live_macro",
                    return_value={
                        "regime": "Easing",
                        "regime_multiplier": 1.0,
                        "regime_reasons": ["US 2Y yield 3.50% < 3.75%"],
                        "soma_usd": 6.8e12,
                        "tga_usd": 7.0e11,
                        "rrp_usd": 1.0e11,
                        "net_liquidity_usd": 6.0e12,
                        "us2y_pct": 3.5,
                    },
                ),
                mock.patch(
                    "engine.db.get_macro_history",
                    return_value=[{"snapshot_date": "2026-12-20", "net_liquidity_usd": 5.9e12, "regime": "Neutral"}],
                ),
            ):
                res_macro = self.service.dispatch_tool(
                    "research", "get_macro_regime", {"include_history_days": 30}
                )
                self._assert_envelope(res_macro, True)
                self.assertEqual(res_macro["data"]["regime"], "Easing")
                self.assertEqual(len(res_macro["data"]["history"]), 1)

            # 3) evaluate_position_sizing
            with mock.patch("engine.db.get_latest_macro", return_value={"regime": "Neutral"}):
                res_size = self.service.dispatch_tool(
                    "research",
                    "evaluate_position_sizing",
                    {
                        "symbol_or_id": "strk",
                        "win_prob": 0.55,
                        "upside": 3.0,
                        "downside": 0.5,
                        "current_weight_pct": 4.0,
                        "fdv": 4_500_000_000,
                        "annual_fees": 50_000_000,
                        "take_rate": 0.5,
                        "annual_emissions": 100_000_000,
                    },
                )
                self._assert_envelope(res_size, True)
                self.assertTrue(res_size["data"]["weights_only"])
                self.assertIn("tokenomics_daay", res_size["data"])

            # 4) compare_assets
            with mock.patch(
                "engine.adapters.fetch_spot_prices",
                side_effect=[
                    {"strk": {"price": 0.5, "price_usd": 0.5, "source": "binance"}},
                    {"btc": {"price": 100000.0, "price_usd": 100000.0, "source": "binance"}},
                ],
            ):
                res_cmp = self.service.dispatch_tool(
                    "research",
                    "compare_assets",
                    {"base": "strk", "quote": "btc", "low": 0.000001, "high": 0.00001},
                )
                self._assert_envelope(res_cmp, True)
                self.assertEqual(res_cmp["data"]["status"], "IN_RANGE")

            # 6) get_fx_rates (cache miss -> live fetch, then cached)
            with (
                mock.patch("engine.db.get_latest_fx_rates", return_value={}),
                mock.patch("engine.db.upsert_fx_rates", return_value=2),
                mock.patch(
                    "engine.fx.fetch_fx_rates",
                    return_value={
                        "ok": True,
                        "base_currency": "USD",
                        "quote_date": "2026-12-29",
                        "source": "frankfurter_ecb",
                        "rates": [
                            {"quote_currency": "EUR", "base_currency": "USD", "rate_to_base": 1.08, "source": "frankfurter_ecb"},
                            {"quote_currency": "USD", "base_currency": "USD", "rate_to_base": 1.0, "source": "identity"},
                        ],
                        "errors": [],
                    },
                ),
            ):
                res_fx = self.service.dispatch_tool(
                    "research", "get_fx_rates", {"base_currency": "USD", "currencies": ["EUR"]}
                )
                self._assert_envelope(res_fx, True)
                self.assertFalse(res_fx["meta"]["cached"])

            with mock.patch("engine.db.get_latest_fx_rates", return_value={}):
                res_fx_cached = self.service.dispatch_tool(
                    "research", "get_fx_rates", {"base_currency": "USD", "currencies": ["EUR"]}
                )
                self._assert_envelope(res_fx_cached, True)
                self.assertTrue(res_fx_cached["meta"]["cached"])

            # 7) get_watchlist_catalysts
            res_cat = self.service.dispatch_tool(
                "research", "get_watchlist_catalysts", {"days": 45}
            )
            self._assert_envelope(res_cat, True)
            types_found = {c["type"] for c in res_cat["data"]["catalysts"]}
            self.assertEqual(types_found, {"MACRO", "UNLOCK", "EARN"})

    # 4. red_team_thesis caching, DLP block, and eval telemetry
    def test_red_team_thesis_caching_and_eval_telemetry(self) -> None:
        milestones: list[str] = []

        def _cb(stage: str, _payload: dict) -> None:
            milestones.append(stage)

        llm_result = {
            "ok": True,
            "mode": "llm",
            "status": "completed",
            "provider": "openai",
            "model": "gpt-4o-mini",
            "context_hash": "hash1234",
            "bull_case": "Strong GPU moat",
            "bear_case": "Capex digestion risk",
            "verdict": "ACCUMULATE",
            "confidence_pct": 74,
            "dlp_status": "clear",
            "dlp_findings": [],
            "llm_audit": {
                "provider": "openai",
                "model": "gpt-4o-mini",
                "endpoint": "https://api.openai.com/v1/chat/completions",
                "prompt_sha256": "aaa",
                "response_sha256": "bbb",
                "dlp_status": "clear",
                "dlp_findings": [],
                "status": "completed",
            },
        }

        with (
            mock.patch(
                "engine.adapters.fetch_equity_quote",
                side_effect=[
                    {"price": 140.0, "price_usd": 140.0, "currency": "USD", "source": "yahoo_finance"},
                    {"price": 600.0, "price_usd": 600.0, "currency": "USD", "source": "yahoo_finance"},
                ],
            ),
            mock.patch("engine.sec_edgar.fetch_sec_fundamentals", return_value=None),
            mock.patch("engine.db.get_latest_macro", return_value={"regime": "Tightening"}),
            mock.patch("engine.debate.run_adversarial_debate", return_value=dict(llm_result)) as m_debate,
            mock.patch("engine.db.save_llm_audit_log", return_value=11) as m_audit,
            mock.patch("engine.db.save_debate", return_value={"id": 42}) as m_save_debate,
            mock.patch("engine.db.get_cached_research", return_value=None),
            mock.patch("engine.db.set_cached_research", return_value={"cache_key": "x"}) as m_set_cache,
        ):
            res1 = self.service.dispatch_tool(
                "research",
                "red_team_thesis",
                {
                    "symbol_or_id": "NVDA",
                    "thesis_summary": "AI inference demand keeps growing.",
                    "invalidation": "Gross margin < 65%",
                    "focus": "Margin sustainability",
                    "use_cache": True,
                },
                progress_cb=_cb,
            )
            self._assert_envelope(res1, True)
            self.assertFalse(res1["meta"]["cached"])
            self.assertEqual(milestones, ["context_ready", "debate_running", "completed"])
            self.assertEqual(m_debate.call_count, 1)
            self.assertFalse(m_debate.call_args.kwargs.get("allow_local_dlp_bypass", True))
            m_audit.assert_called_once()
            m_save_debate.assert_called_once()
            m_set_cache.assert_called_once()
            self.assertEqual(m_set_cache.call_args.kwargs["tool_name"], "red_team_thesis")
            self.assertEqual(m_set_cache.call_args.kwargs["ttl_seconds"], 21600)
            save_kwargs = m_save_debate.call_args.kwargs
            self.assertEqual(save_kwargs["benchmark_symbol"], "SPY")
            self.assertEqual(save_kwargs["entry_price"], 140.0)
            self.assertEqual(save_kwargs["entry_currency"], "USD")
            self.assertEqual(save_kwargs["benchmark_entry_price"], 600.0)
            self.assertEqual(save_kwargs["macro_regime"], "Tightening")

            # Second identical call hits cache without invoking run_adversarial_debate again
            with (
                mock.patch(
                    "engine.adapters.fetch_equity_quote",
                    return_value={"price": 140.0, "price_usd": 140.0, "currency": "USD", "source": "yahoo_finance"},
                ),
                mock.patch("engine.db.get_cached_research", return_value=None),
            ):
                res2 = self.service.dispatch_tool(
                    "research",
                    "red_team_thesis",
                    {
                        "symbol_or_id": "NVDA",
                        "thesis_summary": "AI inference demand keeps growing.",
                        "invalidation": "Gross margin < 65%",
                        "focus": "Margin sustainability",
                        "use_cache": True,
                    },
                )
                self._assert_envelope(res2, True)
                self.assertTrue(res2["meta"]["cached"])
                self.assertEqual(m_debate.call_count, 1)

        # Crypto benchmark selection -> BTC
        with (
            mock.patch(
                "engine.adapters.fetch_spot_prices",
                side_effect=[
                    {"strk": {"price": 0.48, "price_usd": 0.48, "source": "binance"}},
                    {"btc": {"price": 99500.0, "price_usd": 99500.0, "source": "binance"}},
                ],
            ),
            mock.patch("engine.db.get_latest_macro", return_value={"regime": "Easing"}),
            mock.patch("engine.debate.run_adversarial_debate", return_value=dict(llm_result)),
            mock.patch("engine.db.save_llm_audit_log", return_value=12),
            mock.patch("engine.db.save_debate", return_value={"id": 43}) as m_save_crypto,
        ):
            res_crypto = self.service.dispatch_tool(
                "research",
                "red_team_thesis",
                {"symbol_or_id": "strk", "thesis_summary": "ZK rollup adoption", "use_cache": False},
            )
            self._assert_envelope(res_crypto, True)
            self.assertEqual(m_save_crypto.call_args.kwargs["benchmark_symbol"], "BTC")
            self.assertEqual(m_save_crypto.call_args.kwargs["benchmark_entry_price"], 99500.0)

    def test_red_team_thesis_dlp_block(self) -> None:
        with (
            mock.patch(
                "engine.adapters.fetch_spot_prices",
                return_value={"btc": {"price": 99000.0, "price_usd": 99000.0, "source": "binance"}},
            ),
            mock.patch("engine.db.get_latest_macro", return_value={"regime": "Neutral"}),
            mock.patch(
                "engine.debate._resolve_llm_config",
                return_value={
                    "provider_info": {
                        "provider": "openai",
                        "model": "gpt-4o-mini",
                        "endpoint": "https://api.openai.com/v1/chat/completions",
                        "is_local": False,
                        "key_configured": True,
                    },
                    "endpoint": "https://api.openai.com/v1/chat/completions",
                    "api_key": "sk-test-123",
                    "extra_headers": {},
                },
            ),
            mock.patch("engine.db.save_llm_audit_log", return_value=99) as m_audit,
        ):
            res = self.service.dispatch_tool(
                "research",
                "red_team_thesis",
                {
                    "symbol_or_id": "btc",
                    "thesis_summary": "Leaked key sk-proj-supersecret1234567890 inside prompt",
                },
            )
            self._assert_envelope(res, expected_ok=False)
            self.assertEqual(res["data"]["status"], "dlp_blocked")
            self.assertTrue(len(res["data"]["dlp_findings"]) >= 1)
            m_audit.assert_called_once()

    def test_red_team_thesis_parse_error_is_not_saved(self) -> None:
        parse_result = {
            "ok": False,
            "mode": "llm",
            "status": "parse_error",
            "provider": "openai",
            "model": "gpt-4o-mini",
            "context_hash": "hash1234",
            "bull_case": "Bull",
            "bear_case": "Bear",
            "judge_raw": "no structured verdict",
            "verdict": None,
            "confidence_pct": None,
            "dlp_status": "clear",
            "dlp_findings": [],
            "error": "Judge output could not be parsed into a verdict",
            "llm_audit": {
                "provider": "openai",
                "model": "gpt-4o-mini",
                "endpoint": "https://api.openai.com/v1/chat/completions",
                "prompt_sha256": "aaa",
                "response_sha256": "bbb",
                "dlp_status": "clear",
                "dlp_findings": [],
                "status": "parse_error",
            },
        }
        with (
            mock.patch(
                "engine.adapters.fetch_equity_quote",
                return_value={"price": 140.0, "price_usd": 140.0, "currency": "USD", "source": "yahoo_finance"},
            ),
            mock.patch("engine.sec_edgar.fetch_sec_fundamentals", return_value=None),
            mock.patch("engine.db.get_latest_macro", return_value={"regime": "Neutral"}),
            mock.patch("engine.debate.run_adversarial_debate", return_value=dict(parse_result)),
            mock.patch("engine.db.save_llm_audit_log", return_value=11),
            mock.patch("engine.db.save_debate", return_value={"id": 42}) as m_save_debate,
            mock.patch("engine.db.get_cached_research", return_value=None),
            mock.patch("engine.db.set_cached_research", return_value={"cache_key": "x"}) as m_set_cache,
        ):
            res = self.service.dispatch_tool(
                "research",
                "red_team_thesis",
                {"symbol_or_id": "NVDA", "thesis_summary": "AI demand", "use_cache": True},
            )
            self._assert_envelope(res, expected_ok=False)
            self.assertEqual(res["data"]["status"], "parse_error")
            self.assertIsNone(res["data"]["verdict"])
            m_save_debate.assert_not_called()
            m_set_cache.assert_not_called()

    # 5. All 3 private tools for authorized owner
    def test_private_tools_for_owner(self) -> None:
        fake_positions = [
            {
                "asset_id": "btc",
                "qty": 1.5,
                "avg_cost": 60000.0,
                "currency": "USD",
                "tier": "core",
                "target_weight_pct": 60.0,
            },
            {
                "asset_id": "cash",
                "qty": 50000.0,
                "avg_cost": 1.0,
                "currency": "USD",
                "tier": "cash",
                "target_weight_pct": 40.0,
            },
        ]

        with (
            mock.patch("engine.db.list_positions", return_value=fake_positions),
            mock.patch(
                "engine.adapters.fetch_spot_prices",
                return_value={"btc": {"price": 100000.0, "price_usd": 100000.0, "source": "binance"}},
            ),
            mock.patch("engine.db.get_latest_fx_rates", return_value={}),
            mock.patch("engine.db.get_latest_macro", return_value={"regime": "Neutral"}),
        ):
            # Default weights_only=True
            res_wo = self.service.dispatch_tool(
                "owner",
                "get_portfolio_state",
                {},
                private_api_enabled=True,
            )
            self._assert_envelope(res_wo, True)
            self.assertTrue(res_wo["data"]["weights_only_mode"])
            self.assertNotIn("total_nav_usd", res_wo["data"])
            self.assertNotIn("positions", res_wo["data"])
            self.assertEqual(len(res_wo["data"]["weights_only"]), 2)

            # Explicit weights_only=False
            res_full = self.service.dispatch_tool(
                "owner",
                "get_portfolio_state",
                {"weights_only": False, "include_rebalance": True},
                private_api_enabled=True,
            )
            self._assert_envelope(res_full, True)
            self.assertFalse(res_full["data"]["weights_only_mode"])
            self.assertAlmostEqual(res_full["data"]["total_nav_usd"], 200000.0)

        # record_trade_execution
        with mock.patch(
            "engine.db.record_trade",
            return_value={
                "trade": {"id": 7, "asset_id": "btc", "side": "buy", "qty": 0.25, "price": 98000.0},
                "position": {"asset_id": "btc", "qty": 1.75, "avg_cost": 65428.57},
                "realized_pnl": 0.0,
            },
        ) as m_rec:
            res_tr = self.service.dispatch_tool(
                "owner",
                "record_trade_execution",
                {
                    "side": "buy",
                    "symbol_or_id": "btc",
                    "qty_or_amount": 0.25,
                    "price": 98000.0,
                    "fee": 10.0,
                    "note": "DCA add",
                },
                private_api_enabled=True,
            )
            self._assert_envelope(res_tr, True)
            self.assertEqual(res_tr["data"]["trade"]["id"], 7)
            m_rec.assert_called_once()

        # manage_research_thesis (show, set, invalidate, add_note)
        with (
            mock.patch("engine.db.get_thesis_and_notes", return_value={"asset_id": "btc", "active_thesis": None, "notes": []}),
            mock.patch("engine.db.set_thesis", return_value={"id": 1, "asset_id": "btc", "summary": "Sovereign SoV"}),
            mock.patch("engine.db.invalidate_thesis", return_value={"asset_id": "btc", "invalidated": [{"id": 1}]}),
            mock.patch("engine.db.add_note", return_value={"id": 2, "asset_id": "btc", "body": "ETF inflows strong"}),
        ):
            r_show = self.service.dispatch_tool(
                "owner",
                "manage_research_thesis",
                {"action": "show", "symbol_or_id": "btc"},
                private_api_enabled=True,
            )
            self._assert_envelope(r_show, True)

            r_set = self.service.dispatch_tool(
                "owner",
                "manage_research_thesis",
                {"action": "set", "symbol_or_id": "btc", "summary": "Sovereign SoV", "invalidation": "Protocol break"},
                private_api_enabled=True,
            )
            self._assert_envelope(r_set, True)
            self.assertEqual(r_set["data"]["summary"], "Sovereign SoV")

            r_inv = self.service.dispatch_tool(
                "owner",
                "manage_research_thesis",
                {"action": "invalidate", "symbol_or_id": "btc", "reason": "Thesis changed"},
                private_api_enabled=True,
            )
            self._assert_envelope(r_inv, True)

            r_note = self.service.dispatch_tool(
                "owner",
                "manage_research_thesis",
                {"action": "add_note", "symbol_or_id": "btc", "note_text": "ETF inflows strong"},
                private_api_enabled=True,
            )
            self._assert_envelope(r_note, True)

    # 6. Macro sizing fallback: macro:latest cache + live_macro + Neutral safety net
    def test_evaluate_position_sizing_macro_cache_and_live_fallback(self) -> None:
        tight_macro = {
            "regime": "Tightening",
            "regime_multiplier": 0.7,
            "regime_reasons": ["US 2Y yield 4.50% >= 4.25%"],
            "us2y_pct": 4.50,
        }
        sizing_args = {
            "symbol_or_id": "strk",
            "win_prob": 0.55,
            "upside": 3.0,
            "downside": 0.5,
            "current_weight_pct": 4.0,
        }

        # Case A: get_macro_regime caches Tightening into macro:latest; evaluate_position_sizing uses macro_cache
        with (
            mock.patch("engine.db.get_latest_macro", return_value=None),
            mock.patch("engine.db.get_macro_history", return_value=[]),
            mock.patch("engine.db.get_cached_research", return_value=None),
            mock.patch("engine.db.set_cached_research", return_value={"cache_key": "macro:latest"}) as m_set_cache,
            mock.patch("engine.macro.fetch_live_macro", return_value=dict(tight_macro)),
        ):
            res_macro = self.service.dispatch_tool("research", "get_macro_regime", {})
            self._assert_envelope(res_macro, True)
            self.assertEqual(res_macro["data"]["regime"], "Tightening")
            m_set_cache.assert_called_once()
            self.assertEqual(m_set_cache.call_args.kwargs["cache_key"], "macro:latest")
            self.assertEqual(m_set_cache.call_args.kwargs["ttl_seconds"], 900)
            self.assertEqual(m_set_cache.call_args.kwargs["tool_name"], "get_macro_regime")

        with (
            mock.patch("engine.db.get_latest_macro", return_value=None),
            mock.patch(
                "engine.macro.fetch_live_macro",
                side_effect=AssertionError("Should read cached macro:latest instead of calling fetch_live_macro"),
            ),
        ):
            res_cached_size = self.service.dispatch_tool("research", "evaluate_position_sizing", sizing_args)
            self._assert_envelope(res_cached_size, True)
            self.assertEqual(res_cached_size["data"]["regime"], "Tightening")
            self.assertAlmostEqual(res_cached_size["data"]["regime_multiplier"], 0.7)
            self.assertEqual(res_cached_size["meta"]["sources"], ["macro_cache"])

        # Case B: Fresh service with empty DB and empty cache fetches live macro seamlessly
        fresh_svc = KeelService(
            config_path=self.cfg_path,
            assets_dir=self.assets_dir,
            db_url="postgresql:///keel_test_offline",
        )
        with (
            mock.patch("engine.db.get_latest_macro", return_value=None),
            mock.patch("engine.db.get_cached_research", return_value=None),
            mock.patch("engine.db.set_cached_research", return_value={"cache_key": "macro:latest"}) as m_set_live,
            mock.patch("engine.macro.fetch_live_macro", return_value=dict(tight_macro)) as m_live,
        ):
            res_live_size = fresh_svc.dispatch_tool("research", "evaluate_position_sizing", sizing_args)
            self._assert_envelope(res_live_size, True)
            self.assertEqual(res_live_size["data"]["regime"], "Tightening")
            self.assertAlmostEqual(res_live_size["data"]["regime_multiplier"], 0.7)
            self.assertEqual(res_live_size["meta"]["sources"], ["live_macro"])
            m_live.assert_called_once()
            m_set_live.assert_called_once()

        # Case C: Empty DB + empty cache + failing/None live fetch refuses to assume Neutral
        offline_svc = KeelService(
            config_path=self.cfg_path,
            assets_dir=self.assets_dir,
            db_url="postgresql:///keel_test_offline",
        )
        with (
            mock.patch("engine.db.get_latest_macro", return_value=None),
            mock.patch("engine.db.get_cached_research", return_value=None),
            mock.patch("engine.macro.fetch_live_macro", return_value=None),
        ):
            with self.assertRaises(ValueError) as ctx:
                offline_svc.dispatch_tool("research", "evaluate_position_sizing", sizing_args)
            self.assertIn("refusing to assume Neutral", str(ctx.exception))

    # 7. Public evaluation scorecard envelope & strict privacy sanitization
    def test_get_public_eval_scorecard_envelope_and_privacy(self) -> None:
        forbidden_keys = {
            "positions",
            "holdings",
            "trades",
            "cash",
            "cash_balance",
            "total_nav_usd",
            "total_nav_base",
            "avg_cost",
            "realized_pnl",
            "weights_only",
        }

        def _assert_no_private_keys(obj: object) -> None:
            if isinstance(obj, dict):
                for k, v in obj.items():
                    self.assertNotIn(str(k).lower(), forbidden_keys)
                    _assert_no_private_keys(v)
            elif isinstance(obj, list):
                for item in obj:
                    _assert_no_private_keys(item)

        # Case 1: DB unconfigured / empty fallback without engine.evals
        with (
            mock.patch("engine.db.list_debate_outcomes", side_effect=RuntimeError("db offline"), create=True),
            mock.patch("engine.db.list_eval_runs", side_effect=RuntimeError("db offline"), create=True),
            mock.patch("service.facade._load_evals_module", return_value=None),
        ):
            res_empty = self.service.get_public_eval_scorecard()
            self._assert_envelope(res_empty, False)
            self.assertIn("db offline", res_empty["summary"])
            _assert_no_private_keys(res_empty["data"])

        # Case 2: Populated outcomes/eval_runs with engine.evals module and private key stripping
        fake_outcomes = [{"debate_id": 1, "asset_id": "btc", "verdict": "ACCUMULATE", "hit_30d": True}]
        fake_runs = [{"id": 9, "suite": "online", "passed": 4, "total": 4}]
        fake_evals_mod = types.SimpleNamespace(
            compute_online_scorecard=lambda outcomes, eval_runs=None: {
                "total_tracked_debates": len(outcomes),
                "scored_30d_count": 1,
                "hit_rate_30d": 1.0,
                "recent_eval_runs": list(eval_runs or []),
                # Simulate accidental private leak that facade must strip
                "positions": [{"asset_id": "btc", "qty": 10.0}],
                "total_nav_usd": 999999.0,
            }
        )
        with (
            mock.patch("engine.db.list_debate_outcomes", return_value=fake_outcomes, create=True),
            mock.patch("engine.db.list_eval_runs", return_value=fake_runs, create=True),
            mock.patch("service.facade._load_evals_module", return_value=fake_evals_mod),
        ):
            res_pop = self.service.get_public_eval_scorecard()
            self._assert_envelope(res_pop, True)
            self.assertEqual(res_pop["data"]["total_tracked_debates"], 1)
            self.assertEqual(res_pop["data"]["scored_30d_count"], 1)
            self.assertAlmostEqual(res_pop["data"]["hit_rate_30d"], 1.0)
            self.assertIn("postgres", res_pop["meta"]["sources"])
            _assert_no_private_keys(res_pop["data"])

    def test_dispatch_aliases_and_a2a_text_analyze_against_real_service(self) -> None:
        with mock.patch(
            "engine.adapters.fetch_spot_prices",
            return_value={"btc": {"price": 99000.0, "price_usd": 99000.0, "source": "binance"}},
        ):
            aliased = self.service.dispatch_tool("research", "analyze_asset", {"asset_id": "btc"})
            self._assert_envelope(aliased, True)
            self.assertEqual(aliased["data"]["asset_id"], "btc")

            store = AgentTaskStore()
            auth = AuthContext(role="research", key_id="pub123", private_api_enabled=False)
            resp, status = handle_a2a_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": "a2a-real-1",
                    "method": "tasks/send",
                    "params": {
                        "id": "t-real-analyze",
                        "message": {"role": "user", "parts": [{"type": "text", "text": "Analyze BTC"}]},
                    },
                },
                self.service,
                auth,
                store,
            )
            self.assertEqual(status, 200)
            self.assertEqual(resp["result"]["status"]["state"], "completed")
            artifact = resp["result"]["artifacts"][0]["parts"][1]["data"]
            self.assertTrue(artifact["ok"])
            self.assertEqual(artifact["data"]["asset_id"], "btc")

    def test_cross_currency_trade_and_portfolio_fail_closed_without_fx(self) -> None:
        with (
            mock.patch("engine.db.get_latest_fx_rates", return_value={}),
            mock.patch(
                "engine.fx.fetch_fx_rates",
                return_value={"ok": False, "rates": [], "errors": ["offline"]},
            ),
            mock.patch("engine.db.record_trade", side_effect=AssertionError("Must not book a trade without FX")),
        ):
            with self.assertRaises(ValueError) as ctx:
                self.service.dispatch_tool(
                    "owner",
                    "record_trade_execution",
                    {
                        "side": "buy",
                        "symbol_or_id": "0700.HK",
                        "qty_or_amount": 10,
                        "price": 400.0,
                        "currency": "HKD",
                    },
                    private_api_enabled=True,
                )
            self.assertIn("FX rate unavailable", str(ctx.exception))

        fake_positions = [
            {
                "asset_id": "0700_hk",
                "qty": 10.0,
                "avg_cost": 400.0,
                "currency": "HKD",
                "tier": "satellite",
            },
            {
                "asset_id": "cash",
                "qty": 1000.0,
                "avg_cost": 1.0,
                "currency": "USD",
                "tier": "cash",
            },
        ]
        with (
            mock.patch("engine.db.list_positions", return_value=fake_positions),
            mock.patch("engine.adapters.verify_crypto_binance", return_value=None),
            mock.patch(
                "engine.adapters.fetch_equity_quote",
                return_value={"price": 410.0, "price_usd": None, "currency": "HKD", "source": "yahoo_finance"},
            ),
            mock.patch("engine.db.get_latest_fx_rates", return_value={}),
            mock.patch("engine.db.get_latest_macro", return_value={"regime": "Neutral"}),
        ):
            res = self.service.dispatch_tool(
                "owner",
                "get_portfolio_state",
                {"weights_only": False},
                private_api_enabled=True,
            )
            self._assert_envelope(res, False)
            self.assertFalse(res["data"]["fx_complete"])
            self.assertIn("HKD", res["data"]["missing_fx_currencies"])
            by_id = {p["asset_id"]: p for p in res["data"]["positions"]}
            self.assertIsNone(by_id["0700_hk"]["market_value_base"])
            self.assertEqual(by_id["0700_hk"]["fx_source"], "unavailable")

    def test_macro_errors_not_duplicated_and_etf_skips_sec_edgar(self) -> None:
        # 1. get_macro_regime does not duplicate errors between db reads and live fetch
        def fake_live_macro(**kwargs):
            kwargs["errors"].append("yahoo temporarily limited")
            return {
                "regime": "Neutral",
                "regime_multiplier": 0.9,
                "errors": list(kwargs["errors"]),
            }

        with (
            mock.patch("engine.db.get_macro_history", side_effect=RuntimeError("db offline")),
            mock.patch("engine.macro.fetch_live_macro", side_effect=fake_live_macro),
        ):
            macro_res = self.service.get_macro_regime(include_history_days=7)
        self._assert_envelope(macro_res, True)
        errs = macro_res["data"]["errors"]
        self.assertEqual(errs.count("macro history read failed: db offline"), 1)
        self.assertEqual(errs.count("yahoo temporarily limited"), 1)

        # 2. Equity ETF profile (SPY) skips SEC EDGAR even without KEEL_SEC_USER_AGENT
        env_no_sec = {
            k: v
            for k, v in os.environ.items()
            if k not in ("KEEL_SEC_USER_AGENT", "PMON_SEC_USER_AGENT")
        }
        etf_svc = KeelService(
            config_path=self.cfg_path,
            assets_dir=_MONITOR_DIR / "assets",
            db_url="postgresql:///keel_missing",
        )
        with (
            mock.patch.dict(os.environ, env_no_sec, clear=True),
            mock.patch(
                "engine.adapters.fetch_equity_quote",
                return_value={"symbol": "SPY", "price": 590.0, "currency": "USD", "source": "yahoo_finance"},
            ),
            mock.patch("engine.sec_edgar.fetch_sec_fundamentals", side_effect=AssertionError("ETF should skip SEC")),
            mock.patch("engine.db.get_latest_macro", return_value={"regime": "Neutral"}),
        ):
            an_res = etf_svc.analyze_asset("SPY")
            self._assert_envelope(an_res, True)
            self.assertIsNone(an_res["data"]["valuation"])
            deb_etf = etf_svc.red_team_thesis("SPY", manual_fallback=True, use_cache=False)
            self._assert_envelope(deb_etf, True)

        # 3. Operating equity (NVDA) debate degrades cleanly if KEEL_SEC_USER_AGENT is unset
        with (
            mock.patch.dict(os.environ, env_no_sec, clear=True),
            mock.patch(
                "engine.adapters.fetch_equity_quote",
                return_value={"symbol": "NVDA", "price": 135.0, "currency": "USD", "source": "yahoo_finance"},
            ),
            mock.patch("engine.db.get_latest_macro", return_value={"regime": "Neutral"}),
        ):
            deb_nvda = etf_svc.red_team_thesis("NVDA", manual_fallback=True, use_cache=False)
            self._assert_envelope(deb_nvda, True)


if __name__ == "__main__":
    unittest.main()
