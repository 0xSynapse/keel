"""Tests for PostgreSQL ledger (engine.db) and portfolio risk engine (engine.portfolio)."""

from __future__ import annotations

import datetime as dt
import os
import pathlib
import shutil
import subprocess
import sys
import unittest

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

from engine import db, portfolio  # noqa: E402

TEST_DB_NAME = f"keel_test_{os.getpid()}"
TEST_DB_URL = f"postgresql:///{TEST_DB_NAME}"


def _psql_bin() -> str | None:
    cand = shutil.which("psql") or "/opt/homebrew/bin/psql"
    return cand if os.path.isfile(cand) and os.access(cand, os.X_OK) else None


def _pg_ready() -> bool:
    psql = _psql_bin()
    if not psql:
        return False
    res = subprocess.run(
        [psql, "postgresql:///postgres", "-X", "-Atc", "SELECT 1;"],
        capture_output=True,
        text=True,
        check=False,
    )
    return res.returncode == 0


class TestDbLedger(unittest.TestCase):
    """Integration tests against an isolated temporary PostgreSQL database."""

    @classmethod
    def setUpClass(cls) -> None:
        if not _pg_ready():
            raise unittest.SkipTest("PostgreSQL server or psql CLI not available")
        psql = _psql_bin()
        assert psql is not None
        subprocess.run(
            [psql, "postgresql:///postgres", "-X", "-v", "ON_ERROR_STOP=1", "-c", f"DROP DATABASE IF EXISTS {TEST_DB_NAME};"],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [psql, "postgresql:///postgres", "-X", "-v", "ON_ERROR_STOP=1", "-c", f"CREATE DATABASE {TEST_DB_NAME};"],
            check=True,
            capture_output=True,
            text=True,
        )
        db.init_db(db_url=TEST_DB_URL)

    @classmethod
    def tearDownClass(cls) -> None:
        psql = _psql_bin()
        if psql and _pg_ready():
            subprocess.run(
                [psql, "postgresql:///postgres", "-X", "-c", f"DROP DATABASE IF EXISTS {TEST_DB_NAME};"],
                check=False,
                capture_output=True,
                text=True,
            )

    def setUp(self) -> None:
        db._run_psql(
            "TRUNCATE TABLE positions, trades, thesis_notes, macro_snapshots, metric_history, debates RESTART IDENTITY CASCADE;",
            db_url=TEST_DB_URL,
        )

    def test_init_db_idempotent_and_status(self) -> None:
        status1 = db.init_db(db_url=TEST_DB_URL)
        status2 = db.init_db(db_url=TEST_DB_URL)
        self.assertTrue(status1["connected"])
        self.assertTrue(status2["initialized"])
        self.assertEqual(
            set(status2["tables"].keys()),
            {"positions", "trades", "thesis_notes", "macro_snapshots", "metric_history", "debates"},
        )
        self.assertTrue(all(v == 0 for v in status2["tables"].values()))

    def test_record_trade_deposit_buy_sell_and_oversell(self) -> None:
        dep = db.record_trade(None, "deposit", 10000.0, note="Initial USD", db_url=TEST_DB_URL)
        self.assertEqual(dep["position"]["asset_id"], "cash")
        self.assertEqual(dep["position"]["tier"], "cash")
        self.assertAlmostEqual(float(dep["position"]["qty"]), 10000.0)
        self.assertAlmostEqual(float(dep["position"]["avg_cost"]), 1.0)

        wdraw = db.record_trade("cash", "withdraw", 2000.0, db_url=TEST_DB_URL)
        self.assertAlmostEqual(float(wdraw["position"]["qty"]), 8000.0)

        with self.assertRaises(ValueError):
            db.record_trade("cash", "withdraw", 9000.0, db_url=TEST_DB_URL)

        # Buy 1: 10 STRK @ 0.50 + 0.50 fee => total cost 5.50, avg_cost = 0.55
        b1 = db.record_trade("STRK", "buy", 10.0, price=0.50, fee=0.50, db_url=TEST_DB_URL)
        self.assertEqual(b1["position"]["asset_id"], "strk")
        self.assertEqual(b1["position"]["tier"], "satellite")
        self.assertAlmostEqual(float(b1["position"]["qty"]), 10.0)
        self.assertAlmostEqual(float(b1["position"]["avg_cost"]), 0.55)

        # Buy 2: 10 STRK @ 0.75 + 0.00 fee => total cost 5.50 + 7.50 = 13.00, avg_cost = 0.65
        b2 = db.record_trade("strk", "buy", 10.0, price=0.75, fee=0.0, db_url=TEST_DB_URL)
        self.assertAlmostEqual(float(b2["position"]["qty"]), 20.0)
        self.assertAlmostEqual(float(b2["position"]["avg_cost"]), 0.65)

        # Partial sell: 5 STRK @ 1.00 - 0.25 fee => realized PnL = (1.00 - 0.65)*5 - 0.25 = 1.50
        s1 = db.record_trade("strk", "sell", 5.0, price=1.00, fee=0.25, db_url=TEST_DB_URL)
        self.assertAlmostEqual(float(s1["position"]["qty"]), 15.0)
        self.assertAlmostEqual(float(s1["position"]["avg_cost"]), 0.65)
        self.assertAlmostEqual(float(s1["realized_pnl"]), 1.50)

        # Oversell fails cleanly
        with self.assertRaises(ValueError):
            db.record_trade("strk", "sell", 15.5, price=1.00, db_url=TEST_DB_URL)

        # Full sell resets qty and avg_cost to 0
        s2 = db.record_trade("strk", "sell", 15.0, price=0.80, fee=0.0, db_url=TEST_DB_URL)
        self.assertAlmostEqual(float(s2["position"]["qty"]), 0.0)
        self.assertAlmostEqual(float(s2["position"]["avg_cost"]), 0.0)
        self.assertEqual(len(db.list_positions(include_zero=False, db_url=TEST_DB_URL)), 1)
        self.assertEqual(len(db.list_positions(include_zero=True, db_url=TEST_DB_URL)), 2)
        self.assertEqual(len(db.list_trades(asset_id="strk", db_url=TEST_DB_URL)), 4)

    def test_sql_injection_and_unicode_safety(self) -> None:
        inj_note = "O'Reilly; DROP TABLE trades;--"
        unicode_note = "硬顶 110B; 'quoted' \n\\q line"
        res = db.record_trade("BTC", "buy", 0.5, price=60000.0, note=f"{inj_note} | {unicode_note}", db_url=TEST_DB_URL)
        self.assertEqual(res["position"]["tier"], "core")
        trades = db.list_trades(asset_id="btc", db_url=TEST_DB_URL)
        self.assertEqual(len(trades), 1)
        self.assertIn(inj_note, trades[0]["note"])
        self.assertIn("硬顶 110B", trades[0]["note"])

        meta = db.set_position_meta("btc", tier="core", target_weight_pct=35.0, db_url=TEST_DB_URL)
        self.assertAlmostEqual(float(meta["target_weight_pct"]), 35.0)

    def test_thesis_and_notes_lifecycle(self) -> None:
        t1 = db.set_thesis("strk", "ZK rollup scaling", "TVL < $50M for 60d", db_url=TEST_DB_URL)
        self.assertEqual(t1["status"], "active")
        t2 = db.set_thesis("strk", "BTCfi + Starknet staking", "Inflation > staking yield", db_url=TEST_DB_URL)
        self.assertEqual(t2["status"], "active")

        db.add_note("strk", "Gateway inflow observed; 硬顶 110B", db_url=TEST_DB_URL)
        res = db.get_thesis_and_notes("strk", db_url=TEST_DB_URL)
        self.assertEqual(res["active_thesis"]["id"], t2["id"])
        self.assertEqual(len(res["history"]), 2)
        statuses = {row["id"]: row["status"] for row in res["history"]}
        self.assertEqual(statuses[t1["id"]], "superseded")
        self.assertEqual(statuses[t2["id"]], "active")
        self.assertEqual(len(res["notes"]), 1)

        inv = db.invalidate_thesis("strk", reason="TVL dropped below threshold", db_url=TEST_DB_URL)
        self.assertEqual(len(inv["invalidated"]), 1)
        self.assertEqual(inv["invalidated"][0]["status"], "invalidated")
        after = db.get_thesis_and_notes("strk", db_url=TEST_DB_URL)
        self.assertIsNone(after["active_thesis"])
        self.assertEqual(len(after["notes"]), 2)

        all_tn = db.get_thesis_and_notes(db_url=TEST_DB_URL)
        self.assertEqual(all_tn["active_theses"], [])
        self.assertEqual(len(all_tn["notes"]), 2)

    def test_macro_metric_history_and_debates(self) -> None:
        today = dt.date.today()
        older = today - dt.timedelta(days=5)
        db.save_macro_snapshot(
            {
                "snapshot_date": older,
                "soma_usd": 6.8e12,
                "tga_usd": 7.5e11,
                "rrp_usd": 2.0e11,
                "net_liquidity_usd": 5.85e12,
                "us2y_pct": 4.35,
                "us10y_pct": 4.50,
                "move_index": 105.0,
                "dxy": 104.2,
                "regime": "Tightening",
                "regime_multiplier": 0.7,
            },
            db_url=TEST_DB_URL,
        )
        db.save_macro_snapshot(
            {
                "snapshot_date": today,
                "net_liquidity_usd": 6.05e12,
                "regime": "Neutral",
                "regime_multiplier": 0.9,
            },
            db_url=TEST_DB_URL,
        )
        latest = db.get_latest_macro(db_url=TEST_DB_URL)
        self.assertIsNotNone(latest)
        self.assertEqual(latest["regime"], "Neutral")
        hist = db.get_macro_history(days=30, db_url=TEST_DB_URL)
        self.assertEqual(len(hist), 2)

        db.save_metric_history(
            today,
            "near",
            price=4.25,
            currency="USD",
            change_24h_pct=3.5,
            metrics_json={"intents_30d_gross_fees_usd": 120000},
            db_url=TEST_DB_URL,
        )
        mhist = db.get_metric_history("near", days=7, db_url=TEST_DB_URL)
        self.assertEqual(len(mhist), 1)
        self.assertAlmostEqual(float(mhist[0]["price"]), 4.25)

        saved_deb = db.save_debate(
            "near",
            "adversarial",
            focus="Buyback sustainability",
            bull_case="Intents fee growth 3x YoY",
            bear_case="Token inflation still high",
            verdict="Hold / small overweight",
            confidence_pct=68.0,
            context_hash="abc123",
            raw_json={"rounds": 2},
            db_url=TEST_DB_URL,
        )
        deb = db.get_debate(saved_deb["id"], db_url=TEST_DB_URL)
        self.assertIsNotNone(deb)
        self.assertEqual(deb["verdict"], "Hold / small overweight")
        self.assertEqual(len(db.list_debates(asset_id="near", db_url=TEST_DB_URL)), 1)


class TestPortfolioEngine(unittest.TestCase):
    """Unit tests for valuation, guardrails, privacy projection, and Kelly sizing."""

    def test_valuation_privacy_and_guardrails(self) -> None:
        positions = [
            {"asset_id": "btc", "qty": 0.1, "avg_cost": 50000.0, "currency": "USD", "tier": "core", "target_weight_pct": 40.0},
            {"asset_id": "strk", "qty": 10000.0, "avg_cost": 0.50, "currency": "USD", "tier": "satellite", "target_weight_pct": 10.0},
            {"asset_id": "nvda", "qty": 25.0, "avg_cost": 100.0, "currency": "USD", "tier": "satellite", "target_weight_pct": 15.0},
            {"asset_id": "lseg", "qty": 10.0, "avg_cost": 9000.0, "currency": "GBp", "tier": "satellite", "target_weight_pct": None},
            {"asset_id": "cash", "qty": 500.0, "avg_cost": 1.0, "currency": "USD", "tier": "cash", "target_weight_pct": 20.0},
        ]
        spot = {
            "btc": {"price": 60000.0, "currency": "USD"},      # 6000
            "strk": {"price": 0.70, "currency": "USD"},        # 7000 (>25% altcoin cap!)
            "nvda": {"price": 200.0, "currency": "USD"},       # 5000 (>20% equity cap!)
            # lseg missing live spot -> avg_cost_fallback 9000 GBp -> 90.0 GBP => 900
            # cash -> 500
        }
        profiles = {
            "btc": {"id": "btc", "asset_class": "crypto"},
            "strk": {"id": "strk", "asset_class": "crypto"},
            "nvda": {"id": "nvda", "asset_class": "equity"},
            "lseg": {"id": "lseg", "asset_class": "equity", "spot": {"currency": "GBp"}},
        }
        val = portfolio.compute_portfolio_valuation(
            positions,
            spot_prices=spot,
            asset_profiles=profiles,
            macro_regime="Tightening",
            fx_rates={
                "GBP": {
                    "rate_to_base": 1.0,
                    "base_currency": "USD",
                    "quote_date": "2026-12-29",
                    "source": "fixture",
                }
            },
        )
        # Total = 6000 + 7000 + 5000 + 900 + 500 = 19400
        self.assertAlmostEqual(val["total_nav_usd"], 19400.0)
        self.assertEqual(val["macro_regime"], "Tightening")
        self.assertAlmostEqual(val["regime_multiplier"], 0.7)

        by_id = {p["asset_id"]: p for p in val["positions"]}
        self.assertEqual(by_id["lseg"]["price_source"], "avg_cost_fallback")
        self.assertAlmostEqual(by_id["lseg"]["price"], 90.0)
        self.assertEqual(by_id["strk"]["rebalance_action"], "SELL")
        self.assertEqual(by_id["cash"]["rebalance_action"], "BUY")

        near_target = portfolio.compute_portfolio_valuation(
            [
                {"asset_id": "btc", "qty": 1.0, "avg_cost": 100.0, "currency": "USD", "tier": "core", "target_weight_pct": 50.0},
                {"asset_id": "cash", "qty": 51.0, "avg_cost": 1.0, "currency": "USD", "tier": "cash", "target_weight_pct": 50.0},
            ],
            spot_prices={"btc": {"price": 100.0, "currency": "USD"}},
        )
        near_by_id = {p["asset_id"]: p for p in near_target["positions"]}
        # btc weight ~66.2% vs 50% is outside the 2% abs deadband; cash is the residual.
        self.assertEqual(near_by_id["btc"]["rebalance_action"], "SELL")

        tight = portfolio.compute_portfolio_valuation(
            [
                {"asset_id": "btc", "qty": 0.505, "avg_cost": 100.0, "currency": "USD", "tier": "core", "target_weight_pct": 50.0},
                {"asset_id": "cash", "qty": 49.5, "avg_cost": 1.0, "currency": "USD", "tier": "cash", "target_weight_pct": 50.0},
            ],
            spot_prices={"btc": {"price": 100.0, "currency": "USD"}},
        )
        tight_by_id = {p["asset_id"]: p for p in tight["positions"]}
        # abs drift ~0.5% < 2% and relative drift ~1% < 20% -> HOLD
        self.assertEqual(tight_by_id["btc"]["rebalance_action"], "HOLD")
        self.assertEqual(tight_by_id["cash"]["rebalance_action"], "HOLD")

        # Guardrails: strk ~36.08% > 25%, nvda ~25.77% > 20%; core+cash = 6500/19400 = 33.51% >= 30%
        rules = {b["rule"] for b in val["guardrail_breaches"]}
        self.assertEqual(rules, {"max_single_altcoin_pct", "max_single_equity_pct"})

        # Strict privacy check on weights_only
        forbidden_keys = {
            "qty",
            "avg_cost",
            "price",
            "market_value_usd",
            "cost_basis_usd",
            "unrealized_pnl_usd",
            "rebalance_delta_usd",
            "rebalance_delta_qty",
        }
        for row in val["weights_only"]:
            self.assertTrue(forbidden_keys.isdisjoint(row.keys()))
            self.assertEqual(
                set(row.keys()),
                {"asset_id", "tier", "weight_pct", "target_weight_pct", "drift_pct", "rebalance_action"},
            )

    def test_min_core_and_cash_breach(self) -> None:
        val = portfolio.compute_portfolio_valuation(
            [
                {"asset_id": "strk", "qty": 100.0, "avg_cost": 1.0, "tier": "satellite"},
                {"asset_id": "cash", "qty": 10.0, "avg_cost": 1.0, "tier": "cash"},
            ],
            spot_prices={"strk": {"price": 1.0, "currency": "USD"}},
        )
        rules = {b["rule"] for b in val["guardrail_breaches"]}
        self.assertIn("min_core_and_cash_pct", rules)

    def test_kelly_sizing_tightening_and_caps(self) -> None:
        # p=0.6, b=3.0, d=0.5 => full = (0.6/0.5) - (0.4/3.0) = 1.2 - 0.133333 = 1.066667 (106.6667%)
        # quarter = 26.6667%, Tightening (0.7) => 18.6667% (under 25% altcoin cap)
        k_tight = portfolio.compute_kelly_sizing(
            win_prob=0.6,
            upside_multiple=3.0,
            downside_loss_frac=0.5,
            asset_class="crypto",
            asset_id="strk",
            macro_regime="Tightening",
            current_weight_pct=10.0,
        )
        self.assertAlmostEqual(k_tight["regime_multiplier"], 0.7)
        self.assertAlmostEqual(k_tight["quarter_kelly_pct"], 26.6667, places=3)
        self.assertAlmostEqual(k_tight["regime_adjusted_pct"], 18.6667, places=3)
        self.assertAlmostEqual(k_tight["recommended_weight_pct"], 18.6667, places=3)
        self.assertFalse(k_tight["capped_by_guardrail"])
        self.assertAlmostEqual(k_tight["delta_weight_pct"], 8.6667, places=3)

        # Easing (1.0x) => 26.6667% capped at 25.0% for altcoin
        k_ease = portfolio.compute_kelly_sizing(
            win_prob=0.6,
            upside_multiple=3.0,
            downside_loss_frac=0.5,
            asset_class="crypto",
            asset_id="strk",
            macro_regime="Easing",
        )
        self.assertTrue(k_ease["capped_by_guardrail"])
        self.assertAlmostEqual(k_ease["cap_pct"], 25.0)
        self.assertAlmostEqual(k_ease["recommended_weight_pct"], 25.0)

        # BTC is core crypto => cap 100.0
        k_btc = portfolio.compute_kelly_sizing(
            win_prob=0.6,
            upside_multiple=3.0,
            downside_loss_frac=0.5,
            asset_class="crypto",
            asset_id="btc",
            macro_regime="Easing",
        )
        self.assertFalse(k_btc["capped_by_guardrail"])
        self.assertAlmostEqual(k_btc["cap_pct"], 100.0)

        # Equity capped at 20.0%
        k_eq = portfolio.compute_kelly_sizing(
            win_prob=0.6,
            upside_multiple=3.0,
            downside_loss_frac=0.5,
            asset_class="equity",
            asset_id="nvda",
            macro_regime="Easing",
        )
        self.assertTrue(k_eq["capped_by_guardrail"])
        self.assertAlmostEqual(k_eq["recommended_weight_pct"], 20.0)

        # Negative edge => 0%
        k_neg = portfolio.compute_kelly_sizing(
            win_prob=0.2,
            upside_multiple=1.0,
            downside_loss_frac=0.5,
        )
        self.assertEqual(k_neg["recommended_weight_pct"], 0.0)

        with self.assertRaises(ValueError):
            portfolio.compute_kelly_sizing(1.0, 2.0, 0.5)


if __name__ == "__main__":
    unittest.main()
