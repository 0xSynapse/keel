"""Unit and regression tests for the generalized multi-asset portfolio monitor engine."""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

import fetch  # noqa: E402
from engine import (  # noqa: E402
    adapters,
    classify_transfer,
    compute_asset_diffs,
    compute_buyback_coverage,
    compute_unlock_countdown,
    discover_assets,
    evaluate_deterministic_alerts,
    extract_prev_asset,
    load_assets,
    load_global_config,
    update_etf_streak,
)
from engine.rules import _fmt_num  # noqa: E402


class TestClassifyTransfer(unittest.TestCase):
    def setUp(self) -> None:
        self.roles_new = {
            "0xtreasury1": "treasury",
            "0xtreasury2": "treasury",
            "0xroute1": "cex_route",
            "0xbridge": "bridge",
            "0xcex": "cex",
        }
        self.roles_legacy = {
            "0xtreasury1": "foundation_whale",
            "0xtreasury2": "foundation_whale",
            "0xroute1": "cex_route",
            "0xbridge": "bridge",
            "0xcex": "cex",
        }

    def test_all_seven_classification_paths(self) -> None:
        self.assertEqual(
            classify_transfer({"from": "0xtreasury1", "to": "0xroute1"}, self.roles_new),
            "P0_RED_CEX_ROUTE",
        )
        self.assertEqual(
            fetch.classify_transfer({"from": "0xtreasury1", "to": "0xcex"}, self.roles_legacy),
            "P0_RED_CEX_ROUTE",
        )
        self.assertEqual(
            classify_transfer({"from": "0xroute1", "to": "0xtreasury1"}, self.roles_new),
            "INFO_RETURN_FROM_MM",
        )
        self.assertEqual(
            classify_transfer({"from": "0xroute1", "to": "0xunknown"}, self.roles_new),
            "P0_RED_CEX_ROUTE_OUTFLOW",
        )
        self.assertEqual(
            classify_transfer({"from": "0xtreasury1", "to": "0xtreasury2"}, self.roles_new),
            "INFO_INTERNAL_REFILL",
        )
        self.assertEqual(
            classify_transfer({"from": "0xtreasury1", "to": "0xbridge"}, self.roles_legacy),
            "INFO_BRIDGE_TO_L2",
        )
        self.assertEqual(
            classify_transfer({"from": "0xunknown_a", "to": "0xunknown_b"}, self.roles_new),
            "WARN_UNLABELED_MOVE",
        )


class TestEtfAndTokenomicsRules(unittest.TestCase):
    def test_etf_streak_weekend_holiday_guard(self) -> None:
        prev = {"flow_date": "2026-12-24", "net_flow_usd": 36_410_000, "streak_days": 2}
        res_same = update_etf_streak(prev, "2026-12-24", 36_410_000)
        self.assertFalse(res_same["updated"])
        self.assertEqual(res_same["streak_days"], 2)

        res_up = update_etf_streak(prev, "2026-12-28", 10_000_000)
        self.assertTrue(res_up["updated"])
        self.assertEqual(res_up["streak_days"], 3)

        res_flip = update_etf_streak(prev, "2026-12-28", -9_680_000)
        self.assertEqual(res_flip["streak_days"], -1)

        res_zero = update_etf_streak(prev, "2026-12-28", 0.0)
        self.assertEqual(res_zero["streak_days"], 0)

    def test_buyback_coverage(self) -> None:
        res = compute_buyback_coverage(
            fees_30d_usd=10_600_000,
            take_rate_pct=19.0,
            mcap_usd=2_933_090_000,
            inflation_pct=2.5,
        )
        self.assertEqual(res["est_annual_buyback_usd"], 24_168_000.0)
        self.assertEqual(res["est_annual_inflation_usd"], 73_327_250.0)
        self.assertEqual(res["buyback_inflation_coverage_pct"], 33.0)

        bad = compute_buyback_coverage(None, 19.0, 0, 2.5)
        self.assertIsNone(bad["buyback_inflation_coverage_pct"])

    def test_unlock_countdown(self) -> None:
        sched = {"amount": 127_000_000, "warn_days_before": 3, "dates": ["2027-01-15", "2027-02-15"]}
        normal = compute_unlock_countdown(sched, today=dt.date(2026, 12, 29))
        self.assertEqual(normal["days_remaining"], 17)
        self.assertEqual(normal["remaining_unlocks"], 2)
        self.assertFalse(normal["warn_triggered"])

        imminent = compute_unlock_countdown(sched, today=dt.date(2027, 1, 13))
        self.assertEqual(imminent["days_remaining"], 2)
        self.assertTrue(imminent["warn_triggered"])


class TestReliabilityAndRegressionFixes(unittest.TestCase):
    def test_binance_batch_400_isolates_bad_symbol(self) -> None:
        assets = [
            {"id": "btc", "asset_class": "crypto", "spot": {"binance_symbol": "BTCUSDT"}},
            {"id": "bad", "asset_class": "crypto", "spot": {"binance_symbol": "FAKEBADUSDT"}},
        ]
        errs: list[str] = []

        def fake_verify(sym: str):
            if sym == "BTCUSDT":
                return {"price": 48000.0, "price_usd": 48000.0, "change_24h_pct": 1.2, "source": "binance"}
            return None

        with mock.patch.object(adapters, "http_get", return_value=(None, "HTTP 400 Invalid symbol")), \
             mock.patch.object(adapters, "verify_crypto_binance", side_effect=fake_verify):
            res = adapters.fetch_spot_prices(assets, errs)

        self.assertIn("btc", res)
        self.assertEqual(res["btc"]["price_usd"], 48000.0)
        self.assertNotIn("bad", res)

    def test_yahoo_prefers_regular_market_change_and_flags_gbp(self) -> None:
        sample = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "shortName": "AstraZeneca",
                            "regularMarketPrice": 13888.0,
                            "regularMarketChangePercent": 1.456,
                            "currency": "GBp",
                            "marketState": "CLOSED",
                            "regularMarketTime": 1798500000,
                        },
                        "indicators": {"quote": [{"close": [13500.0, None]}]},
                    }
                ]
            }
        }
        with mock.patch.object(adapters, "http_get", return_value=(sample, None)):
            errs: list[str] = []
            q = adapters.fetch_equity_quote("AZN.L", errs)
        assert q is not None
        self.assertEqual(q["change_24h_pct"], 1.456)
        self.assertEqual(q["currency_note"], "pence (0.01 GBP)")
        self.assertEqual(q["market_state"], "CLOSED")
        self.assertIsNone(q["price_usd"])

    def test_gateway_passthrough_alert_and_benign_suppression(self) -> None:
        asset_cfg = {
            "id": "strk",
            "symbol": "STRK",
            "thresholds": {"treasury_abs_delta": 1_000_000, "cex_route_abs_delta": 1_000_000},
        }
        diffs = {
            "recent_gateway_transfers": [
                {
                    "tx_hash": "0xabcdef123456",
                    "from": "0x575c0000",
                    "to": "0xbinance0",
                    "amount": 5_000_000.0,
                    "signal": "P0_RED_CEX_ROUTE_OUTFLOW",
                }
            ],
            "watched_address_changes": [
                {
                    "address": "0xA8a5000000000000000000000000000000000586",
                    "label": "Dispatch",
                    "category": "treasury",
                    "delta": -2_000_000.0,
                    "recent_transfers": [{"signal": "INFO_BRIDGE_TO_L2"}],
                },
                {
                    "address": "0x575c0000000000000000000000000000000012dc",
                    "label": "MM Route",
                    "category": "cex_route",
                    "delta": -2_000_000.0,
                    "recent_transfers": [{"signal": "INFO_RETURN_FROM_MM"}],
                },
            ],
        }
        alerts = evaluate_deterministic_alerts(asset_cfg, {}, diffs, today=dt.date(2026, 12, 29))
        by_id = {a["id"]: a for a in alerts}
        self.assertEqual(by_id["strk_gw_p0_red_cex_route_outflow_0xabcdef12"]["severity"], "RED")
        self.assertEqual(by_id["strk_treasury_0xa8a5_0586"]["severity"], "INFO")
        self.assertEqual(by_id["strk_cex_route_0x575c_12dc"]["severity"], "GREEN")

    def test_github_transient_none_no_false_alert_and_multi_source_diffs(self) -> None:
        asset_cfg = {
            "id": "demo",
            "symbol": "DEMO",
            "forums": [
                {"url": "https://forum.a/1.json", "keywords": ["hard cap"]},
                {"url": "https://forum.b/2.json", "keywords": ["tachyon"]},
            ],
        }
        prev = {
            "github_repos": [
                {
                    "repo": "org/repo1",
                    "latest_commit_sha": "c1",
                    "files": {"README.md": {"sha256": "abc", "status_rows": ["| A | Not started |"]}},
                },
                {
                    "repo": "org/repo2",
                    "latest_commit_sha": "d1",
                    "files": {"SPEC.md": {"sha256": "spec1", "status_rows": []}},
                },
            ],
            "forums": [
                {"url": "https://forum.a/1.json", "topics": [{"id": 1, "title": "Old", "posts_count": 1}]},
                {"url": "https://forum.b/2.json", "topics": [{"id": 2, "title": "Old2", "posts_count": 1}]},
            ],
        }
        # Simulate repo1 README fetch returning sha256=None (transient error) -> must NOT fire readme_changed
        cur = {
            "github_repos": [
                {
                    "repo": "org/repo1",
                    "latest_commit_sha": "c1",
                    "files": {"README.md": {"sha256": None, "status_rows": []}},
                },
                {
                    "repo": "org/repo2",
                    "latest_commit_sha": "d2",
                    "commits": [{"sha": "d2"}, {"sha": "d1"}],
                    "files": {"SPEC.md": {"sha256": "spec2", "status_rows": []}},
                },
            ],
            "forums": [
                {"url": "https://forum.a/1.json", "topics": [{"id": 1, "title": "Old", "posts_count": 1}]},
                {
                    "url": "https://forum.b/2.json",
                    "topics": [
                        {"id": 2, "title": "Old2", "posts_count": 1},
                        {"id": 3, "title": "Tachyon PQ Note", "posts_count": 2},
                    ],
                },
            ],
        }
        diffs = compute_asset_diffs(asset_cfg, cur, prev)
        self.assertFalse(diffs["readme_changed"])
        self.assertEqual(len(diffs["new_commits"]), 1)
        self.assertEqual(diffs["new_commits"][0]["repo"], "org/repo2")
        self.assertEqual(diffs["file_changes"][0]["path"], "SPEC.md")
        self.assertEqual(diffs["forum_keyword_hits"][0]["keywords"], ["tachyon"])

    def test_extract_prev_asset_reserved_keys_and_partial_merge(self) -> None:
        prev = {
            "spot": {"btc": {"price_usd": 48000}},
            "strk": {"watched_addresses": [{"address": "0x1", "balance_strk": 500}], "github": {"repo": "x"}},
            "assets": {"strk": {"block_number": 999}},
        }
        # Spotify ("spot") must NEVER collide with prev["spot"]
        self.assertIsNone(extract_prev_asset(prev, "spot"))
        merged = extract_prev_asset(prev, "strk")
        assert merged is not None
        self.assertEqual(merged["block_number"], 999)
        self.assertEqual(merged["watched_addresses"][0]["balance"], 500)

    def test_load_assets_isolated_fixture_and_corrupt_json_tolerance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = pathlib.Path(tmp)
            (tdir / "_template.json").write_text(json.dumps({"id": "tpl", "enabled": True}), encoding="utf-8")
            (tdir / "broken.json").write_text("{not valid json", encoding="utf-8")
            (tdir / "a.json").write_text(json.dumps({"id": "a", "enabled": True, "order": 2}), encoding="utf-8")
            (tdir / "b.json").write_text(json.dumps({"id": "b", "enabled": False, "order": 1}), encoding="utf-8")

            errs: list[str] = []
            disc = discover_assets(tdir, errors=errs)
            self.assertEqual([d["id"] for d in disc], ["b", "a"])
            self.assertEqual(len(errs), 1)
            self.assertEqual([x["id"] for x in load_assets(tdir)], ["a"])
            self.assertEqual([x["id"] for x in load_assets(tdir, asset_filter={"b"}, include_disabled_ids={"b"})], ["b"])

    def test_fmt_num_no_scientific_notation_and_non_eth_chain_guard(self) -> None:
        self.assertEqual(_fmt_num(48353.56), "48,353.56")
        self.assertEqual(_fmt_num(0.0539), "0.0539")

        with tempfile.TemporaryDirectory() as tmp:
            tdir = pathlib.Path(tmp)
            (tdir / "unknown.json").write_text(
                json.dumps(
                    {
                        "id": "ftm",
                        "symbol": "FTM",
                        "asset_class": "crypto",
                        "enabled": True,
                        "onchain": {"type": "evm_erc20", "chain": "unknownchain", "contract": "0x" + "1" * 40},
                        "spot": {},
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(fetch, "fetch_spot_prices", return_value={}):
                out = fetch.run_fetch(_MONITOR_DIR / "config.yaml", assets_dir_override=str(tdir))
            self.assertTrue(any("unsupported onchain chain 'unknownchain'" in e for e in out["errors"]))

    def test_global_config_loads_cleanly(self) -> None:
        cfg = load_global_config(_MONITOR_DIR / "config.yaml")
        self.assertEqual(cfg["timezone"], "Europe/Amsterdam")
        self.assertFalse(cfg["notifications"]["lark_im"]["enabled"])
        self.assertGreaterEqual(len(cfg["macro"]["upcoming_events"]), 1)
        # Validate every JSON file in real monitor/assets parses cleanly
        errs: list[str] = []
        discover_assets(_MONITOR_DIR / "assets", errors=errs)
        self.assertEqual(errs, [])


if __name__ == "__main__":
    unittest.main()
