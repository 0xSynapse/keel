"""Tests for Keel v3.0.0 multi-currency FX engine and portfolio risk updates."""

from __future__ import annotations

import datetime as dt
import pathlib
import sys
import unittest
from unittest import mock

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

from engine import fx, portfolio  # noqa: E402


class TestFxEngine(unittest.TestCase):
    """Unit tests for currency normalization, FX fetching, and FX resolution."""

    def test_normalize_quote_currency(self) -> None:
        self.assertEqual(fx.normalize_quote_currency("GBp", 9000), ("GBP", 90.0))
        self.assertEqual(fx.normalize_quote_currency("GBX", 9000.0), ("GBP", 90.0))
        self.assertEqual(fx.normalize_quote_currency("GBP", 90.0), ("GBP", 90.0))
        self.assertEqual(fx.normalize_quote_currency("ZAc", 15000), ("ZAR", 150.0))
        self.assertEqual(fx.normalize_quote_currency("ZAC", 15000), ("ZAR", 150.0))
        self.assertEqual(fx.normalize_quote_currency("ILa", 5000), ("ILS", 50.0))
        self.assertEqual(fx.normalize_quote_currency("ILX", 5000), ("ILS", 50.0))
        self.assertEqual(fx.normalize_quote_currency("hkd", 75.5), ("HKD", 75.5))
        self.assertEqual(fx.normalize_quote_currency("USD", 100), ("USD", 100.0))
        self.assertEqual(fx.normalize_quote_currency("GBp", None), ("GBP", None))
        self.assertEqual(fx.normalize_quote_currency("usd", None), ("USD", None))

    def test_fetch_fx_rates_frankfurter_and_yahoo_fallback(self) -> None:
        frankfurter_payload = {
            "amount": 1.0,
            "base": "USD",
            "date": "2026-12-28",
            "rates": {
                "HKD": 7.80,
                "EUR": 0.90,
                "GBP": 0.80,
            },
        }
        yahoo_twd_payload = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "regularMarketPrice": 0.03125,
                            "regularMarketTime": 1798416000,
                        }
                    }
                ]
            }
        }

        calls: list[str] = []

        def fake_http_get(url: str, **kwargs):
            calls.append(url)
            if "api.frankfurter.dev" in url:
                return frankfurter_payload, None
            if "TWDUSD=X" in url:
                return yahoo_twd_payload, None
            return None, f"unexpected url: {url}"

        with mock.patch("engine.fx.http_get", side_effect=fake_http_get):
            res = fx.fetch_fx_rates(
                base_currency="USD",
                currencies=["HKD", "TWD", "GBp"],
                allow_unofficial=True,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["base_currency"], "USD")
        self.assertEqual(res["quote_date"], "2026-12-28")
        self.assertEqual(res["source"], "frankfurter_ecb+yahoo_finance_fx")
        self.assertEqual(res["errors"], [])

        by_ccy = {row["quote_currency"]: row for row in res["rates"]}
        self.assertAlmostEqual(by_ccy["USD"]["rate_to_base"], 1.0)
        self.assertAlmostEqual(by_ccy["HKD"]["rate_to_base"], 1.0 / 7.80, places=8)
        self.assertAlmostEqual(by_ccy["GBP"]["rate_to_base"], 1.0 / 0.80, places=8)
        self.assertAlmostEqual(by_ccy["TWD"]["rate_to_base"], 0.03125, places=8)
        self.assertEqual(by_ccy["HKD"]["source"], "frankfurter_ecb")
        self.assertEqual(by_ccy["TWD"]["source"], "yahoo_finance_fx")
        self.assertEqual(len(calls), 2)

    def test_fetch_fx_rates_allow_unofficial_false_skips_yahoo(self) -> None:
        frankfurter_payload = {
            "amount": 1.0,
            "base": "USD",
            "date": "2026-12-28",
            "rates": {"HKD": 7.80},
        }
        calls: list[str] = []

        def fake_http_get(url: str, **kwargs):
            calls.append(url)
            if "api.frankfurter.dev" in url:
                return frankfurter_payload, None
            raise AssertionError(f"Yahoo fallback should not be called when allow_unofficial=False: {url}")

        with mock.patch("engine.fx.http_get", side_effect=fake_http_get):
            res = fx.fetch_fx_rates(
                base_currency="USD",
                currencies=["HKD", "TWD"],
                allow_unofficial=False,
            )

        self.assertFalse(res["ok"])
        self.assertEqual(len(calls), 1)
        by_ccy = {row["quote_currency"]: row for row in res["rates"]}
        self.assertIn("HKD", by_ccy)
        self.assertIn("USD", by_ccy)
        self.assertNotIn("TWD", by_ccy)

    def test_resolve_fx_rate_cache_invert_triangulate_and_staleness(self) -> None:
        today = dt.date(2026, 12, 29)
        ident = fx.resolve_fx_rate("USD", "USD")
        self.assertEqual(ident["rate_to_base"], 1.0)
        self.assertEqual(ident["source"], "identity")
        self.assertFalse(ident["stale"])

        cached = {
            "HKD": {"rate_to_base": 1.0 / 7.8, "base_currency": "USD", "quote_date": "2026-12-28", "source": "frankfurter_ecb"},
            "EUR": {"rate_to_base": 1.10, "base_currency": "USD", "quote_date": "2026-12-24", "source": "frankfurter_ecb"},
        }
        # Fresh direct hit (1 day old <= 3)
        hkd = fx.resolve_fx_rate("HKD", "USD", cached_rates=cached, as_of_date=today)
        self.assertAlmostEqual(hkd["rate_to_base"], 1.0 / 7.8)
        self.assertFalse(hkd["stale"])

        # Inverse lookup: USD -> EUR using EUR -> USD (5 days old > 3 -> stale)
        usd_to_eur = fx.resolve_fx_rate("USD", "EUR", cached_rates=cached, as_of_date=today)
        self.assertAlmostEqual(usd_to_eur["rate_to_base"], 1.0 / 1.10)
        self.assertTrue(usd_to_eur["stale"])

        # Triangulation via USD: HKD -> EUR = (HKD -> USD) / (EUR -> USD)
        hkd_to_eur = fx.resolve_fx_rate("HKD", "EUR", cached_rates=cached, as_of_date=today)
        self.assertAlmostEqual(hkd_to_eur["rate_to_base"], (1.0 / 7.8) / 1.10)
        self.assertEqual(hkd_to_eur["source"], "triangulated_usd")
        self.assertTrue(hkd_to_eur["stale"])


class TestPortfolioV3(unittest.TestCase):
    """Unit tests for multi-currency valuation, FX PnL split, core equity guardrail, deadband, and privacy."""

    def test_multicurrency_usd_and_eur_with_margin_overdraft_and_pnl_split(self) -> None:
        positions = [
            {
                "asset_id": "hsbc",
                "qty": 100.0,
                "avg_cost": 60.0,
                "currency": "HKD",
                "tier": "satellite",
                "entry_fx_rate": 0.125,  # bought at 0.125 USD/HKD => cost_basis_usd = 750.0
            },
            {
                "asset_id": "spy",
                "qty": 10.0,
                "avg_cost": 500.0,
                "currency": "USD",
                "tier": "core",
            },
            {
                "asset_id": "cash:hkd",
                "qty": -7800.0,
            },
        ]
        spot = {
            "hsbc": {"price": 78.0, "currency": "HKD"},  # MV local = 7800 HKD
            "spy": {"price": 500.0, "currency": "USD"},   # MV = 5000 USD
        }
        profiles = {
            "hsbc": {"id": "hsbc", "asset_class": "equity"},
            "spy": {"id": "spy", "asset_class": "equity"},
        }
        fx_usd = {
            "HKD": {"rate_to_base": 1.0 / 7.8, "base_currency": "USD", "quote_date": "2026-12-29", "source": "frankfurter_ecb"},
            "EUR": {"rate_to_base": 1.10, "base_currency": "USD", "quote_date": "2026-12-29", "source": "frankfurter_ecb"},
        }

        val_usd = portfolio.compute_portfolio_valuation(
            positions,
            spot_prices=spot,
            asset_profiles=profiles,
            base_currency="USD",
            fx_rates=fx_usd,
        )
        # hsbc MV = 7800 * (1/7.8) = 1000.0 USD; spy MV = 5000.0 USD; cash:hkd MV = -7800 * (1/7.8) = -1000.0 USD
        # Total NAV USD = 1000 + 5000 - 1000 = 5000.0
        self.assertEqual(val_usd["base_currency"], "USD")
        self.assertAlmostEqual(val_usd["total_nav_base"], 5000.0)
        self.assertAlmostEqual(val_usd["total_nav_usd"], 5000.0)
        self.assertTrue(val_usd["margin_warning"])
        self.assertEqual(val_usd["margin_currencies"], ["HKD"])

        by_id = {p["asset_id"]: p for p in val_usd["positions"]}
        hsbc = by_id["hsbc"]
        self.assertAlmostEqual(hsbc["market_value_local"], 7800.0)
        self.assertAlmostEqual(hsbc["market_value_base"], 1000.0)
        # price_pnl_local = (78 - 60) * 100 = 1800 HKD => * (1/7.8) = 230.769231 USD
        expected_price_pnl = 1800.0 / 7.8
        # cost_basis_base = 6000 * 0.125 = 750.0 => total_pnl = 1000 - 750 = 250.0
        # fx_pnl = 250.0 - 230.769231 = 19.230769 USD (= 6000 * (1/7.8 - 0.125))
        expected_fx_pnl = 250.0 - expected_price_pnl
        self.assertAlmostEqual(hsbc["price_pnl_base"], expected_price_pnl, places=6)
        self.assertAlmostEqual(hsbc["fx_pnl_base"], expected_fx_pnl, places=6)
        self.assertAlmostEqual(val_usd["total_price_pnl"], expected_price_pnl, places=6)
        self.assertAlmostEqual(val_usd["total_fx_pnl"], expected_fx_pnl, places=6)

        # Evaluate in EUR base currency via triangulation (USD -> EUR = 1/1.10)
        val_eur = portfolio.compute_portfolio_valuation(
            positions,
            spot_prices=spot,
            asset_profiles=profiles,
            base_currency="EUR",
            fx_rates=fx_usd,
        )
        self.assertEqual(val_eur["base_currency"], "EUR")
        self.assertAlmostEqual(val_eur["total_nav_base"], 5000.0 / 1.10, places=6)
        self.assertTrue(val_eur["margin_warning"])
        self.assertEqual(val_eur["margin_currencies"], ["HKD"])

    def test_core_equity_guardrail_exempts_spy_qqq_flags_nvda(self) -> None:
        positions = [
            {"asset_id": "spy", "qty": 50.0, "avg_cost": 100.0, "currency": "USD", "tier": "core"},  # 5000 = 50%
            {"asset_id": "qqq", "qty": 25.0, "avg_cost": 100.0, "currency": "USD", "tier": "core"},  # 2500 = 25%
            {"asset_id": "nvda", "qty": 20.0, "avg_cost": 100.0, "currency": "USD", "tier": "satellite"},  # 2000 = 20% (> 15%)
            {"asset_id": "cash", "qty": 500.0, "avg_cost": 1.0, "currency": "USD", "tier": "cash"},  # 500 = 5%
        ]
        spot = {
            "spy": {"price": 100.0, "currency": "USD"},
            "qqq": {"price": 100.0, "currency": "USD"},
            "nvda": {"price": 100.0, "currency": "USD"},
        }
        profiles = {
            "spy": {"id": "spy", "asset_class": "equity"},
            "qqq": {"id": "qqq", "asset_class": "equity"},
            "nvda": {"id": "nvda", "asset_class": "equity"},
        }
        val = portfolio.compute_portfolio_valuation(
            positions,
            spot_prices=spot,
            asset_profiles=profiles,
            risk_cfg={"max_single_equity_pct": 15.0},
        )
        eq_breaches = [b for b in val["guardrail_breaches"] if b["rule"] == "max_single_equity_pct"]
        self.assertEqual([b["asset_id"] for b in eq_breaches], ["nvda"])

        # Kelly sizing also allows spy up to max_core_single_asset_pct (100%) while capping nvda at 15%
        k_spy = portfolio.compute_kelly_sizing(
            win_prob=0.6,
            upside_multiple=3.0,
            downside_loss_frac=0.5,
            asset_class="equity",
            asset_id="spy",
            macro_regime="Easing",
            risk_config={"max_single_equity_pct": 15.0},
        )
        self.assertFalse(k_spy["capped_by_guardrail"])
        self.assertAlmostEqual(k_spy["cap_pct"], 100.0)

        k_nvda = portfolio.compute_kelly_sizing(
            win_prob=0.6,
            upside_multiple=3.0,
            downside_loss_frac=0.5,
            asset_class="equity",
            asset_id="nvda",
            macro_regime="Easing",
            risk_config={"max_single_equity_pct": 15.0},
        )
        self.assertTrue(k_nvda["capped_by_guardrail"])
        self.assertAlmostEqual(k_nvda["recommended_weight_pct"], 15.0)

    def test_kelly_rebalance_deadband_and_weights_only_privacy(self) -> None:
        # Tightening: 1/4 Kelly * 0.7 = 18.6667% (under 25% alt cap).
        # With current_weight_pct=18.0 -> abs_diff=0.6667 < 2.0 AND rel_diff=3.57% < 20% -> HOLD (deadband)
        k_hold = portfolio.compute_kelly_sizing(
            win_prob=0.6,
            upside_multiple=3.0,
            downside_loss_frac=0.5,
            asset_class="crypto",
            asset_id="strk",
            macro_regime="Tightening",
            current_weight_pct=18.0,
            risk_config={"rebalance_abs_deadband_pct": 2.0, "rebalance_rel_deadband_pct": 20.0},
            total_value_usd=100000.0,
            weights_only=True,
        )
        self.assertEqual(k_hold["action"], "HOLD (deadband)")
        self.assertTrue(k_hold["in_deadband"])
        # Zero-dollar invariant when weights_only=True
        for forbidden in ("suggested_usd", "delta_usd", "total_value_usd"):
            self.assertNotIn(forbidden, k_hold)

        # Outside abs deadband (18.6667 vs 10.0) -> BUY, and weights_only=False exposes dollar amounts
        k_buy = portfolio.compute_kelly_sizing(
            win_prob=0.6,
            upside_multiple=3.0,
            downside_loss_frac=0.5,
            asset_class="crypto",
            asset_id="strk",
            macro_regime="Tightening",
            current_weight_pct=10.0,
            total_value_usd=100000.0,
            weights_only=False,
        )
        self.assertEqual(k_buy["action"], "BUY")
        self.assertIn("suggested_usd", k_buy)
        self.assertIn("delta_usd", k_buy)
        self.assertIn("total_value_usd", k_buy)

        # Small position where abs_diff < 2.0 but rel_diff >= 20% -> TRIM (not deadband!)
        # p=0.52, b=1.5, d=0.8 => full = 0.65 - 0.32 = 0.33 (33%), 1/4 = 8.25%, Neutral(0.9) = 7.425%
        # With cur_w=9.2%: abs_diff=1.775 < 2.0, rel_diff = 1.775 / 7.425 * 100 = 23.9% >= 20% -> TRIM
        k_trim = portfolio.compute_kelly_sizing(
            win_prob=0.52,
            upside_multiple=1.5,
            downside_loss_frac=0.8,
            asset_class="crypto",
            asset_id="strk",
            macro_regime="Neutral",
            current_weight_pct=9.2,
            risk_config={"rebalance_abs_deadband_pct": 2.0, "rebalance_rel_deadband_pct": 20.0},
        )
        self.assertEqual(k_trim["action"], "TRIM")
        self.assertFalse(k_trim["in_deadband"])

        # Negative edge (recommended=0.0) with current_weight_pct=1.0 -> TRIM (exit cleanly)
        k_exit = portfolio.compute_kelly_sizing(
            win_prob=0.2,
            upside_multiple=1.0,
            downside_loss_frac=0.5,
            asset_class="crypto",
            asset_id="strk",
            current_weight_pct=1.0,
        )
        self.assertEqual(k_exit["recommended_weight_pct"], 0.0)
        self.assertEqual(k_exit["action"], "TRIM")

    def test_missing_fx_marks_position_unavailable_and_incomplete(self) -> None:
        positions = [
            {
                "asset_id": "hsbc",
                "qty": 100.0,
                "avg_cost": 60.0,
                "currency": "HKD",
                "tier": "satellite",
            },
            {
                "asset_id": "spy",
                "qty": 10.0,
                "avg_cost": 500.0,
                "currency": "USD",
                "tier": "core",
            },
        ]
        val = portfolio.compute_portfolio_valuation(
            positions,
            spot_prices={
                "hsbc": {"price": 78.0, "currency": "HKD"},
                "spy": {"price": 500.0, "currency": "USD"},
            },
            asset_profiles={
                "hsbc": {"id": "hsbc", "asset_class": "equity"},
                "spy": {"id": "spy", "asset_class": "equity"},
            },
            base_currency="USD",
            fx_rates={},
        )
        self.assertFalse(val["fx_complete"])
        self.assertEqual(val["missing_fx_currencies"], ["HKD"])
        self.assertAlmostEqual(val["total_nav_base"], 5000.0)
        by_id = {p["asset_id"]: p for p in val["positions"]}
        self.assertIsNone(by_id["hsbc"]["market_value_base"])
        self.assertEqual(by_id["hsbc"]["fx_source"], "unavailable")
        self.assertIsNone(by_id["hsbc"]["weight_pct"])
        self.assertAlmostEqual(by_id["spy"]["market_value_base"], 5000.0)

    def test_require_fx_rate_to_base_raises_when_unavailable(self) -> None:
        with mock.patch(
            "engine.fx.fetch_fx_rates",
            return_value={"ok": False, "rates": [], "errors": ["offline"]},
        ):
            with self.assertRaises(ValueError) as ctx:
                fx.require_fx_rate_to_base("HKD", "USD", cached_rates={}, allow_live=True)
        self.assertIn("FX rate unavailable", str(ctx.exception))
        self.assertEqual(fx.require_fx_rate_to_base("USD", "USD"), 1.0)


if __name__ == "__main__":
    unittest.main()
