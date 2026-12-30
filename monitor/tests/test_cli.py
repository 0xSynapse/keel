"""Unit and integration tests for terminal CLI (`keel`) and equity adapters/rules."""

from __future__ import annotations

import datetime as dt
import io
import json
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

import cli  # noqa: E402
from engine import adapters  # noqa: E402
from engine.rules import compute_earnings_countdown, evaluate_deterministic_alerts  # noqa: E402


class TestCliAndEquities(unittest.TestCase):
    def test_sanitize_asset_id(self) -> None:
        self.assertEqual(cli.sanitize_asset_id("0700.HK"), "0700_hk")
        self.assertEqual(cli.sanitize_asset_id("BRK-B"), "brk_b")
        self.assertEqual(cli.sanitize_asset_id("NVDA"), "nvda")
        self.assertEqual(cli.sanitize_asset_id("  ^GSPC "), "gspc")

    def test_compute_earnings_countdown(self) -> None:
        sched = {"warn_days_before": 5, "dates": ["2027-02-26", "2027-05-27"]}
        normal = compute_earnings_countdown(sched, today=dt.date(2027, 2, 1))
        self.assertEqual(normal["days_remaining"], 25)
        self.assertFalse(normal["warn_triggered"])

        imminent = compute_earnings_countdown(sched, today=dt.date(2027, 2, 23))
        self.assertEqual(imminent["days_remaining"], 3)
        self.assertTrue(imminent["warn_triggered"])

        expired = compute_earnings_countdown(sched, today=dt.date(2027, 6, 1))
        self.assertEqual(expired["remaining_events"], 0)
        self.assertFalse(expired["warn_triggered"])

    def test_non_usd_equity_alerts(self) -> None:
        asset_cfg = {
            "id": "0700_hk",
            "symbol": "0700.HK",
            "asset_class": "equity",
            "earnings_schedule": {"warn_days_before": 5, "dates": ["2026-12-31"]},
            "thresholds": {
                "price_levels": {"support_1": 330.0, "breakout_1": 400.0},
                "near_52w_low_pct": 5.0,
            },
        }
        cur = {
            "spot": {
                "price": 325.0,
                "price_usd": None,
                "currency": "HKD",
                "fifty_two_week_low": 315.0,
            }
        }
        alerts = evaluate_deterministic_alerts(asset_cfg, cur, {}, today=dt.date(2026, 12, 29))
        ids = {a["id"]: a for a in alerts}
        self.assertEqual(ids["0700_hk_price_support_1"]["severity"], "GREEN")
        self.assertEqual(ids["0700_hk_near_52w_low"]["severity"], "GREEN")
        self.assertEqual(ids["0700_hk_earnings_imminent"]["severity"], "RED")

    def test_yahoo_chart_fallback_1d_change_uses_prev_close(self) -> None:
        sample_chart = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "shortName": "NVIDIA Corporation",
                            "regularMarketPrice": 141.85,
                            "chartPreviousClose": 141.22,
                            "currency": "USD",
                            "regularMarketVolume": 139791083,
                            "fiftyTwoWeekLow": 118.25,
                            "fiftyTwoWeekHigh": 243.37,
                            "exchangeName": "NMS",
                        },
                        "indicators": {"quote": [{"close": [141.44, 134.93, 140.81, 141.83, 141.85]}]},
                    }
                ]
            }
        }
        with mock.patch.object(adapters, "http_get", return_value=(sample_chart, None)):
            errs: list[str] = []
            q = adapters.fetch_equity_quote("NVDA", errs)
        self.assertEqual(errs, [])
        assert q is not None
        expected_pct = round((141.85 / 141.83 - 1.0) * 100.0, 3)
        self.assertEqual(q["change_24h_pct"], expected_pct)

    def test_cli_lifecycle_removals_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = pathlib.Path(tmp)
            contract = "0x" + "a" * 40
            wallet = "0x" + "1" * 40
            buf = io.StringIO()
            with redirect_stdout(buf), redirect_stderr(io.StringIO()):
                self.assertEqual(
                    cli.main(
                        [
                            "--assets-dir",
                            str(tdir),
                            "add",
                            "crypto",
                            "SOL",
                            "--archetype",
                            "platform_ecosystem",
                            "--erc20",
                            contract,
                            "--support",
                            "90",
                            "--no-verify",
                        ]
                    ),
                    0,
                )
                self.assertEqual(
                    cli.main(
                        [
                            "--assets-dir",
                            str(tdir),
                            "add",
                            "equity",
                            "0700.HK",
                            "--archetype",
                            "equity_value_dividend",
                            "--support",
                            "320",
                            "--earnings",
                            "2027-03-20",
                            "--no-verify",
                        ]
                    ),
                    0,
                )
                self.assertEqual(
                    cli.main(
                        [
                            "--assets-dir",
                            str(tdir),
                            "set",
                            "0700_hk",
                            "--breakout",
                            "410",
                            "--earnings",
                            "2027-05-15",
                            "--rm-earnings",
                            "2027-03-20",
                        ]
                    ),
                    0,
                )
                self.assertEqual(
                    cli.main(
                        [
                            "--assets-dir",
                            str(tdir),
                            "set",
                            "sol",
                            "--add-github",
                            "solana-labs/solana",
                            "--add-wallet",
                            f"{wallet}:MainSafe:treasury",
                        ]
                    ),
                    0,
                )
                self.assertEqual(
                    cli.main(
                        [
                            "--assets-dir",
                            str(tdir),
                            "set",
                            "sol",
                            "--rm-github",
                            "solana-labs/solana",
                            "--rm-wallet",
                            wallet,
                        ]
                    ),
                    0,
                )
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "disable", "sol"]), 0)
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "enable", "sol"]), 0)
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "show", "0700_hk"]), 0)
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "list"]), 0)

                # Duplicate ID collision across *.example.json
                (tdir / "zec.example.json").write_text(
                    json.dumps({"id": "zec", "symbol": "ZEC", "enabled": False}), encoding="utf-8"
                )
                self.assertEqual(
                    cli.main(["--assets-dir", str(tdir), "add", "crypto", "ZEC", "--no-verify"]),
                    2,
                )
                # Invalid date & mismatched class/archetype must return 2 cleanly (no crash)
                self.assertEqual(
                    cli.main(["--assets-dir", str(tdir), "set", "0700_hk", "--earnings", "bad-date"]),
                    2,
                )
                self.assertEqual(
                    cli.main(["--assets-dir", str(tdir), "set", "0700_hk", "--archetype", "monetary_scarcity"]),
                    2,
                )

            hk = json.loads((tdir / "0700_hk.json").read_text(encoding="utf-8"))
            self.assertEqual(hk["earnings_schedule"]["dates"], ["2027-05-15"])
            sol = json.loads((tdir / "sol.json").read_text(encoding="utf-8"))
            self.assertEqual(sol["github_repos"], [])
            self.assertEqual(sol["onchain"]["watched_addresses"], [])

            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "remove", "sol", "--force"]), 0)
            self.assertFalse((tdir / "sol.json").exists())

    def test_read_commands_macro_cal_report_alerts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            assets_dir = root / "assets"
            snaps_dir = root / "snapshots"
            reps_dir = root / "reports"
            assets_dir.mkdir(parents=True)
            snaps_dir.mkdir(parents=True)
            reps_dir.mkdir(parents=True)
            cfg_path = root / "config.yaml"
            cfg_path.write_text(
                'timezone: "UTC"\n'
                'assets_dir: "assets"\n'
                "macro:\n"
                "  upcoming_events:\n"
                '    - date: "2027-01-08"\n'
                '      time_et: "08:30"\n'
                '      name: "US NFP"\n',
                encoding="utf-8",
            )
            (assets_dir / "btc.json").write_text(
                json.dumps(
                    {
                        "id": "btc",
                        "symbol": "BTC",
                        "enabled": True,
                        "asset_class": "crypto",
                        "unlock_schedule": {"warn_days_before": 3, "dates": ["2027-01-15"]},
                    }
                ),
                encoding="utf-8",
            )
            (snaps_dir / "latest.json").write_text(
                json.dumps(
                    {
                        "snapshot_date": "2026-12-29",
                        "macro": {"us2y_yield_pct": 4.82, "core_pce_yoy_pct": 2.6},
                        "active_alerts": ["btc_test_alert"],
                    }
                ),
                encoding="utf-8",
            )
            (reps_dir / "2026-12-29.md").write_text("# Sample Report\n", encoding="utf-8")

            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli.main(["--config", str(cfg_path), "macro"]), 0)
                self.assertEqual(cli.main(["--config", str(cfg_path), "cal", "--days", "365"]), 0)
                self.assertEqual(cli.main(["--config", str(cfg_path), "alerts", "--no-color"]), 0)
                self.assertEqual(cli.main(["--config", str(cfg_path), "report", "--list"]), 0)
            out = buf.getvalue()
            self.assertIn("Macro Liquidity Baseline", out)
            self.assertIn("n/a (not in live feed)", out)
            self.assertIn("Catalyst Calendar", out)
            self.assertIn("Saved Active Alerts", out)
            self.assertIn("2026-12-29", out)

    def test_db_status_missing_database_is_readable(self) -> None:
        import os

        err = io.StringIO()
        out = io.StringIO()
        missing = f"postgresql:///keel_missing_cli_{os.getpid()}"
        with mock.patch.dict(os.environ, {"KEEL_DATABASE_URL": missing, "PMON_DATABASE_URL": missing}, clear=False):
            with redirect_stderr(err), redirect_stdout(out):
                code = cli.main(["db", "status"])
        self.assertEqual(code, 1)
        err_text = err.getvalue()
        self.assertIn("Error:", err_text)
        self.assertNotIn("Traceback", err_text)
        self.assertNotIn("Traceback", out.getvalue())
    @classmethod
    def setUpClass(cls) -> None:
        import os
        import shutil
        import subprocess

        cls.psql = shutil.which("psql") or "/opt/homebrew/bin/psql"
        cls.db_name = f"pmon_cli_test_{os.getpid()}"
        cls.db_url = f"postgresql:///{cls.db_name}"
        if not (os.path.isfile(cls.psql) and os.access(cls.psql, os.X_OK)):
            raise unittest.SkipTest("psql CLI not available")
        res = subprocess.run(
            [cls.psql, "postgresql:///postgres", "-X", "-Atc", "SELECT 1;"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise unittest.SkipTest("PostgreSQL not running")
        subprocess.run(
            [cls.psql, "postgresql:///postgres", "-X", "-c", f"DROP DATABASE IF EXISTS {cls.db_name};"],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [cls.psql, "postgresql:///postgres", "-X", "-c", f"CREATE DATABASE {cls.db_name};"],
            check=True,
            capture_output=True,
            text=True,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        import subprocess

        if hasattr(cls, "psql"):
            subprocess.run(
                [cls.psql, "postgresql:///postgres", "-X", "-c", f"DROP DATABASE IF EXISTS {cls.db_name};"],
                check=False,
                capture_output=True,
                text=True,
            )

    def test_v2_ledger_calc_ratio_brief_debate_dash(self) -> None:
        import os

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"PMON_DATABASE_URL": self.db_url}, clear=False),
        ):
            tdir = pathlib.Path(tmp)
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "add", "crypto", "STRK", "--support", "0.03", "--no-verify"]), 0)
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "db", "init"]), 0)
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "trade", "deposit", "10000", "--note", "Init"]), 0)
                self.assertEqual(
                    cli.main(["--assets-dir", str(tdir), "trade", "buy", "strk", "--qty", "2000", "--price", "0.5", "--target-weight", "10"]),
                    0,
                )
                self.assertEqual(
                    cli.main(["--assets-dir", str(tdir), "thesis", "set", "strk", "--summary", "Hard cap", "--invalidation", "Cap>150B"]),
                    0,
                )
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "note", "strk", "L1", "progress", "verified"]), 0)
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "thesis", "show", "strk"]), 0)

                fake_spots = {"strk": {"price": 0.6, "price_usd": 0.6, "currency": "USD", "change_24h_pct": 5.0}}
                with mock.patch.object(cli.fetch, "fetch_spot_prices", return_value=fake_spots):
                    wbuf = io.StringIO()
                    with redirect_stdout(wbuf):
                        self.assertEqual(cli.main(["--assets-dir", str(tdir), "portfolio", "--weights-only"]), 0)
                    wout = wbuf.getvalue()
                    self.assertIn("WEIGHT", wout)
                    self.assertNotIn("10,000", wout)
                    self.assertNotIn("2,000", wout)

                    self.assertEqual(cli.main(["--assets-dir", str(tdir), "portfolio", "--rebalance"]), 0)
                    self.assertEqual(
                        cli.main(["--assets-dir", str(tdir), "calc", "kelly", "strk", "--win-prob", "0.6", "--upside", "3.0", "--downside", "0.5", "--regime", "Neutral"]),
                        0,
                    )

                self.assertEqual(
                    cli.main(["calc", "rdcf", "NVDA", "--market-cap", "3000000000000", "--fcf", "60000000000", "--net-debt", "-20000000000"]),
                    0,
                )
                self.assertEqual(
                    cli.main(["calc", "daay", "strk", "--fdv", "400000000", "--annual-fees", "2000000", "--take-rate", "0.5", "--annual-emissions", "20000000"]),
                    0,
                )
                self.assertEqual(
                    cli.main(["calc", "buyback", "near", "--daily-fees", "50000,100000", "--take-rate", "0.5", "--daily-emissions", "50000"]),
                    0,
                )

                with mock.patch.object(
                    cli,
                    "_fetch_any_quote",
                    side_effect=[
                        ("ETH", "crypto", {"price": 3000.0, "price_usd": 3000.0}),
                        ("BTC", "crypto", {"price": 100000.0, "price_usd": 100000.0}),
                    ],
                ):
                    self.assertEqual(cli.main(["ratio", "eth/btc", "--low", "0.025", "--high", "0.05"]), 0)

                mock_run_fetch = {
                    "fetched_at_utc": "2026-12-29T12:00:00Z",
                    "spot": fake_spots,
                    "assets": {
                        "strk": {
                            "id": "strk",
                            "symbol": "STRK",
                            "asset_class": "crypto",
                            "spot": fake_spots["strk"],
                            "alerts": [],
                        }
                    },
                }
                with mock.patch.object(cli.fetch, "run_fetch", return_value=mock_run_fetch):
                    self.assertEqual(cli.main(["--assets-dir", str(tdir), "brief", "strk"]), 0)
                    self.assertEqual(cli.main(["--assets-dir", str(tdir), "debate", "strk", "--manual"]), 0)
                    self.assertEqual(cli.main(["--assets-dir", str(tdir), "dash", "--no-color"]), 0)

                self.assertEqual(
                    cli.main(["--assets-dir", str(tdir), "debate", "save", "strk", "--verdict", "HOLD_NEUTRAL", "--confidence", "65"]),
                    0,
                )
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "debate", "list", "strk"]), 0)
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "debate", "show", "1"]), 0)
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "history", "macro"]), 0)

                # v3 CLI additions: fx set/list, db migrate, ledger rebuild, multi-book trade, audit list, DLP block
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "db", "migrate"]), 0)
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "fx", "set", "HKD", "0.1282"]), 0)
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "fx", "list"]), 0)
                self.assertEqual(
                    cli.main(["--assets-dir", str(tdir), "trade", "buy", "0700_hk", "--qty", "10", "--price", "400", "--currency", "HKD", "--book", "family"]),
                    0,
                )
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "ledger", "rebuild", "--book", "family"]), 0)
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "audit", "list", "--limit", "10"]), 0)

                # v3.2 eval CLI commands: run benchmark, backfill, scorecard
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "eval", "run", "--mode", "deterministic", "--save", "--json"]), 0)
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "eval", "backfill", "--json"]), 0)
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "eval", "scorecard", "--json"]), 0)

                # Strict cash rejects overdraft cleanly via exit code 2
                errbuf = io.StringIO()
                with redirect_stderr(errbuf):
                    self.assertEqual(
                        cli.main(["--assets-dir", str(tdir), "trade", "buy", "strk", "--qty", "100000", "--price", "1.0", "--strict-cash"]),
                        2,
                    )
                self.assertIn("Insufficient cash", errbuf.getvalue())

    def test_multi_book_thesis_kelly_and_debate_show(self) -> None:
        import os

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"PMON_DATABASE_URL": self.db_url}, clear=False),
        ):
            tdir = pathlib.Path(tmp)
            self.assertEqual(cli.main(["--assets-dir", str(tdir), "add", "crypto", "STRK", "--support", "0.03", "--no-verify"]), 0)
            self.assertEqual(cli.main(["--assets-dir", str(tdir), "db", "init"]), 0)
            self.assertEqual(cli.main(["--assets-dir", str(tdir), "trade", "deposit", "10000"]), 0)
            self.assertEqual(
                cli.main(["--assets-dir", str(tdir), "trade", "buy", "strk", "--qty", "2000", "--price", "0.5", "--target-weight", "10"]),
                0,
            )
            self.assertEqual(cli.main(["--assets-dir", str(tdir), "trade", "deposit", "10000", "--book", "family"]), 0)
            self.assertEqual(
                cli.main(
                    [
                        "--assets-dir",
                        str(tdir),
                        "trade",
                        "buy",
                        "strk",
                        "--qty",
                        "500",
                        "--price",
                        "0.5",
                        "--target-weight",
                        "10",
                        "--book",
                        "family",
                    ]
                ),
                0,
            )
            self.assertEqual(
                cli.main(
                    [
                        "--assets-dir",
                        str(tdir),
                        "thesis",
                        "set",
                        "strk",
                        "--summary",
                        "Family hard cap",
                        "--invalidation",
                        "Cap>150B",
                        "--book",
                        "family",
                    ]
                ),
                0,
            )

            fam_buf = io.StringIO()
            with redirect_stdout(fam_buf):
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "thesis", "show", "strk", "--book", "family", "--json"]), 0)
            fam_thesis = json.loads(fam_buf.getvalue())
            self.assertEqual((fam_thesis.get("active_thesis") or {}).get("summary"), "Family hard cap")

            def_buf = io.StringIO()
            with redirect_stdout(def_buf):
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "thesis", "show", "strk", "--json"]), 0)
            def_thesis = json.loads(def_buf.getvalue())
            self.assertIsNone(def_thesis.get("active_thesis"))

            self.assertEqual(
                cli.main(["--assets-dir", str(tdir), "debate", "save", "strk", "--verdict", "HOLD_NEUTRAL", "--confidence", "60"]),
                0,
            )
            show_err = io.StringIO()
            with redirect_stderr(show_err):
                self.assertEqual(
                    cli.main(["--assets-dir", str(tdir), "debate", "show", "1", "--book", "family"]),
                    2,
                )
            self.assertIn("not found in book family", show_err.getvalue())

            fake_spots = {"strk": {"price": 0.6, "price_usd": 0.6, "currency": "USD", "change_24h_pct": 5.0}}
            with mock.patch.object(cli.fetch, "fetch_spot_prices", return_value=fake_spots):
                k_def = io.StringIO()
                k_fam = io.StringIO()
                with redirect_stdout(k_def):
                    self.assertEqual(
                        cli.main(
                            [
                                "--assets-dir",
                                str(tdir),
                                "calc",
                                "kelly",
                                "strk",
                                "--win-prob",
                                "0.6",
                                "--upside",
                                "3.0",
                                "--downside",
                                "0.5",
                                "--regime",
                                "Neutral",
                                "--json",
                            ]
                        ),
                        0,
                    )
                with redirect_stdout(k_fam):
                    self.assertEqual(
                        cli.main(
                            [
                                "--assets-dir",
                                str(tdir),
                                "calc",
                                "kelly",
                                "strk",
                                "--win-prob",
                                "0.6",
                                "--upside",
                                "3.0",
                                "--downside",
                                "0.5",
                                "--regime",
                                "Neutral",
                                "--book",
                                "family",
                                "--json",
                            ]
                        ),
                        0,
                    )
            def_kelly = json.loads(k_def.getvalue())
            fam_kelly = json.loads(k_fam.getvalue())
            self.assertNotAlmostEqual(def_kelly["current_weight_pct"], fam_kelly["current_weight_pct"])

            # Multi-currency FX fail-closed check in calc kelly
            self.assertEqual(
                cli.main(["--assets-dir", str(tdir), "add", "equity", "0700.HK", "--no-verify"]),
                0,
            )
            self.assertEqual(
                cli.main(["--assets-dir", str(tdir), "trade", "deposit", "10000", "--book", "fxbook"]),
                0,
            )
            with mock.patch("engine.fx.resolve_fx_rate", return_value={"rate_to_base": 0.125}):
                self.assertEqual(
                    cli.main(
                        [
                            "--assets-dir",
                            str(tdir),
                            "trade",
                            "buy",
                            "0700_hk",
                            "--qty",
                            "100",
                            "--price",
                            "400",
                            "--currency",
                            "HKD",
                            "--book",
                            "fxbook",
                        ]
                    ),
                    0,
                )
            with mock.patch.object(
                cli.fetch,
                "fetch_spot_prices",
                return_value={"0700_hk": {"price": 420.0, "currency": "HKD", "price_usd": None}},
            ):
                fx_err = io.StringIO()
                with redirect_stderr(fx_err):
                    self.assertEqual(
                        cli.main(
                            [
                                "--assets-dir",
                                str(tdir),
                                "calc",
                                "kelly",
                                "0700_hk",
                                "--win-prob",
                                "0.6",
                                "--upside",
                                "2.0",
                                "--downside",
                                "0.4",
                                "--regime",
                                "Neutral",
                                "--book",
                                "fxbook",
                            ]
                        ),
                        1,
                    )
                self.assertIn("FX rates missing for HKD", fx_err.getvalue())

                with mock.patch(
                    "cli.get_latest_fx_rates",
                    return_value={"HKD": {"quote_currency": "HKD", "rate_to_base": 0.128}},
                ):
                    fx_ok = io.StringIO()
                    with redirect_stdout(fx_ok):
                        self.assertEqual(
                            cli.main(
                                [
                                    "--assets-dir",
                                    str(tdir),
                                    "calc",
                                    "kelly",
                                    "0700_hk",
                                    "--win-prob",
                                    "0.6",
                                    "--upside",
                                    "2.0",
                                    "--downside",
                                    "0.4",
                                    "--regime",
                                    "Neutral",
                                    "--book",
                                    "fxbook",
                                    "--json",
                                ]
                            ),
                            0,
                        )
                    self.assertGreater(json.loads(fx_ok.getvalue())["current_weight_pct"], 0.0)

            eval_err = io.StringIO()
            with mock.patch.dict(os.environ, {"PMON_DATABASE_URL": self.db_url}, clear=False):
                with mock.patch("cli.detect_llm_provider_info", return_value=None):
                    with redirect_stderr(eval_err):
                        self.assertEqual(
                            cli.main(["--assets-dir", str(tdir), "eval", "run", "--mode", "llm"]),
                            2,
                        )
            self.assertIn("requires a configured LLM provider", eval_err.getvalue())

    def test_debate_save_refuses_unparsed_judge(self) -> None:
        import os

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"PMON_DATABASE_URL": self.db_url}, clear=False),
        ):
            tdir = pathlib.Path(tmp)
            self.assertEqual(cli.main(["--assets-dir", str(tdir), "db", "init"]), 0)
            parse_res = {
                "ok": False,
                "mode": "llm",
                "status": "parse_error",
                "provider": "openai",
                "model": "gpt-4o-mini",
                "bull_case": "Bull",
                "bear_case": "Bear",
                "verdict": None,
                "confidence_pct": None,
                "context_hash": "abc123",
                "dlp_status": "clear",
                "error": "Judge output could not be parsed into a verdict",
            }
            errbuf = io.StringIO()
            outbuf = io.StringIO()
            with (
                mock.patch.object(cli, "_assemble_vault", return_value={"context_hash": "abc123", "asset": {"id": "strk"}}),
                mock.patch.object(cli, "run_adversarial_debate", return_value=parse_res),
                redirect_stderr(errbuf),
                redirect_stdout(outbuf),
            ):
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "debate", "strk", "--save"]), 1)
            self.assertIn("PARSE_ERROR", errbuf.getvalue())
            self.assertIn("--save requires a successfully parsed LLM verdict", errbuf.getvalue())

            listbuf = io.StringIO()
            with redirect_stdout(listbuf):
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "debate", "list", "strk", "--json"]), 0)
            self.assertEqual(json.loads(listbuf.getvalue()), [])

    def test_homebrew_relocation_version_and_bootstrap(self) -> None:
        import os
        from engine.config import KEEL_VERSION, bootstrap_user_home, resolve_default_config_path

        # 1. --version flag exits 0 cleanly and reports KEEL_VERSION
        vbuf = io.StringIO()
        with redirect_stdout(vbuf):
            with self.assertRaises(SystemExit) as cm:
                cli.main(["--version"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn(f"keel {KEEL_VERSION}", vbuf.getvalue())

        # 2. Path resolution priority: KEEL_CONFIG > KEEL_HOME > local checkout > ~/.config/keel
        with mock.patch.dict(os.environ, {"KEEL_CONFIG": "/tmp/custom_keel.yaml"}, clear=False):
            self.assertEqual(resolve_default_config_path(_MONITOR_DIR), pathlib.Path("/tmp/custom_keel.yaml"))

        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items() if k not in ("KEEL_CONFIG", "PMON_CONFIG")}
            env["KEEL_HOME"] = tmp
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(
                    resolve_default_config_path(_MONITOR_DIR),
                    pathlib.Path(tmp) / "config.yaml",
                )

            # Cellar path falls back to ~/.config/keel/config.yaml when no env var is set
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("KEEL_CONFIG", "PMON_CONFIG", "KEEL_HOME", "PMON_HOME")
            }
            fake_home = pathlib.Path(tmp) / "fakehome"
            with (
                mock.patch.dict(os.environ, clean_env, clear=True),
                mock.patch("engine.config.pathlib.Path.home", return_value=fake_home),
            ):
                cellar_dir = pathlib.Path("/opt/homebrew/Cellar/keel/2.0.0/libexec")
                self.assertEqual(
                    resolve_default_config_path(cellar_dir),
                    fake_home / ".config" / "keel" / "config.yaml",
                )

            # Legacy PMON_HOME still supported cleanly
            pmon_env = {k: v for k, v in os.environ.items() if k not in ("KEEL_CONFIG", "PMON_CONFIG", "KEEL_HOME")}
            pmon_env["PMON_HOME"] = tmp
            with mock.patch.dict(os.environ, pmon_env, clear=True):
                self.assertEqual(
                    resolve_default_config_path(_MONITOR_DIR),
                    pathlib.Path(tmp) / "config.yaml",
                )

            # 3. bootstrap_user_home copies seed config & assets idempotently into isolated user dir
            seed = pathlib.Path(tmp) / "seed"
            (seed / "assets").mkdir(parents=True)
            (seed / "config.yaml").write_text("timezone: \"UTC\"\nassets_dir: \"assets\"\n", encoding="utf-8")
            (seed / "assets" / "strk.json").write_text(json.dumps({"id": "strk", "symbol": "STRK", "enabled": True}), encoding="utf-8")

            user_home = pathlib.Path(tmp) / "user_home"
            user_cfg = user_home / "config.yaml"
            self.assertTrue(bootstrap_user_home(user_cfg, seed_dir=seed))
            self.assertTrue(user_cfg.is_file())
            self.assertTrue((user_home / "assets" / "strk.json").is_file())
            self.assertTrue((user_home / "snapshots").is_dir())
            self.assertTrue((user_home / "reports").is_dir())
            # Second call is a no-op
            self.assertFalse(bootstrap_user_home(user_cfg, seed_dir=seed))

            # CLI run with KEEL_HOME against fresh dir auto-bootstraps via KEEL_SHARE_DIR
            auto_home = pathlib.Path(tmp) / "auto_home"
            env_boot = {k: v for k, v in os.environ.items() if k not in ("KEEL_CONFIG", "PMON_CONFIG")}
            env_boot["KEEL_HOME"] = str(auto_home)
            env_boot["KEEL_SHARE_DIR"] = str(seed)
            with mock.patch.dict(os.environ, env_boot, clear=True):
                lbuf = io.StringIO()
                with redirect_stdout(lbuf):
                    self.assertEqual(cli.main(["list"]), 0)
                self.assertIn("strk", lbuf.getvalue())
                self.assertTrue((auto_home / "config.yaml").is_file())

    def test_default_equity_list_is_not_empty_and_warns_stale_levels(self) -> None:
        assets = _MONITOR_DIR / "assets"
        eq_buf = io.StringIO()
        with redirect_stdout(eq_buf):
            self.assertEqual(
                cli.main(["--assets-dir", str(assets), "list", "--class", "equity"]),
                0,
            )
        eq_out = eq_buf.getvalue()
        self.assertIn("spy", eq_out)
        self.assertIn("qqq", eq_out)
        self.assertIn("nvda", eq_out)
        self.assertNotIn("No matching asset profiles", eq_out)

        list_buf = io.StringIO()
        with redirect_stdout(list_buf):
            self.assertEqual(cli.main(["--assets-dir", str(assets), "list"]), 0)
        list_out = list_buf.getvalue()
        self.assertIn("STALE LEVELS", list_out)
        self.assertIn("btc", list_out)

    def test_rdcf_missing_sec_user_agent_is_readable(self) -> None:
        import os

        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("KEEL_SEC_USER_AGENT", "PMON_SEC_USER_AGENT")
        }
        err = io.StringIO()
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with redirect_stderr(err), redirect_stdout(out):
                code = cli.main(["calc", "rdcf", "NVDA"])
        self.assertEqual(code, 2)
        err_text = err.getvalue()
        self.assertIn("Error:", err_text)
        self.assertIn("KEEL_SEC_USER_AGENT", err_text)
        self.assertNotIn("Traceback", err_text)
        self.assertNotIn("Traceback", out.getvalue())

    def test_serve_missing_api_keys_is_readable(self) -> None:
        import os

        try:
            import uvicorn  # noqa: F401
        except ImportError:
            self.skipTest("uvicorn optional server extra not installed")

        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("KEEL_PUBLIC_API_KEYS", "KEEL_OWNER_API_KEYS")
        }
        err = io.StringIO()
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with redirect_stderr(err), redirect_stdout(out):
                code = cli.main(["serve"])
        self.assertEqual(code, 2)
        err_text = err.getvalue()
        self.assertIn("Error:", err_text)
        self.assertIn("KEEL_PUBLIC_API_KEYS", err_text)
        self.assertNotIn("Traceback", err_text)

    def test_fetch_record_db_failure_returns_nonzero(self) -> None:
        import fetch

        result = {"assets": {"btc": {"spot": {"price_usd": 100.0}}}, "errors": []}
        cfg = {"database": {"default_url": "postgresql:///keel"}}
        with mock.patch.object(fetch, "save_metric_history", side_effect=RuntimeError("db down")):
            ok = fetch._persist_fetch_to_db(result, cfg)
        self.assertFalse(ok)
        self.assertTrue(any("record-db failed" in str(e) for e in result["errors"]))

    def test_dash_degrades_gracefully_when_postgres_unavailable(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            tdir = pathlib.Path(tmp)
            fake_res = {
                "fetched_at_utc": "2026-12-30T00:00:00Z",
                "spot": {"btc": {"price_usd": 48700.0, "change_24h_pct": 1.2}},
                "assets": {
                    "btc": {
                        "id": "btc",
                        "symbol": "BTC",
                        "asset_class": "crypto",
                        "enabled": True,
                        "spot": {"price_usd": 48700.0, "change_24h_pct": 1.2},
                        "alerts": [],
                    }
                },
            }
            missing = f"postgresql:///keel_missing_dash_{os.getpid()}"
            err = io.StringIO()
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"KEEL_DATABASE_URL": missing, "PMON_DATABASE_URL": missing}, clear=False):
                with mock.patch.object(cli.fetch, "run_fetch", return_value=fake_res):
                    with redirect_stderr(err), redirect_stdout(out):
                        code = cli.main(["--assets-dir", str(tdir), "dash", "--no-color"])
            self.assertEqual(code, 0)
            self.assertIn("WARNING: dashboard portfolio read failed", err.getvalue())
            self.assertNotIn("Traceback", err.getvalue())
            self.assertIn("BTC", out.getvalue())

    def test_add_and_set_price_levels_update_timestamp_clears_stale_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = pathlib.Path(tmp)
            self.assertEqual(
                cli.main(["--assets-dir", str(tdir), "add", "crypto", "BTC", "--support", "40000", "--no-verify"]),
                0,
            )
            list1 = io.StringIO()
            with redirect_stdout(list1):
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "list"]), 0)
            self.assertNotIn("STALE LEVELS", list1.getvalue())

            prof = json.loads((tdir / "btc.json").read_text(encoding="utf-8"))
            prof["thresholds"].pop("price_levels_updated", None)
            (tdir / "btc.json").write_text(json.dumps(prof, indent=2), encoding="utf-8")

            self.assertEqual(
                cli.main(["--assets-dir", str(tdir), "set", "btc", "--support", "45000", "--breakout", "55000"]),
                0,
            )
            prof_updated = json.loads((tdir / "btc.json").read_text(encoding="utf-8"))
            self.assertIn("price_levels_updated", prof_updated["thresholds"])
            list2 = io.StringIO()
            with redirect_stdout(list2):
                self.assertEqual(cli.main(["--assets-dir", str(tdir), "list"]), 0)
            self.assertNotIn("STALE LEVELS", list2.getvalue())

            self.assertEqual(cli.main(["--assets-dir", str(tdir), "set", "btc", "--clear-levels"]), 0)
            prof_cleared = json.loads((tdir / "btc.json").read_text(encoding="utf-8"))
            self.assertNotIn("price_levels_updated", prof_cleared["thresholds"])


if __name__ == "__main__":
    unittest.main()
