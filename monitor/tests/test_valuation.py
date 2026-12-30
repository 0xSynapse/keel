"""Unit tests for SEC EDGAR fundamentals extraction and valuation workbench."""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

from engine import sec_edgar, valuation  # noqa: E402


def _fact(
    val: float,
    end: str,
    form: str,
    filed: str,
    start: str | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {"val": val, "end": end, "form": form, "filed": filed}
    if start is not None:
        row["start"] = start
    return row


class TestSecEdgar(unittest.TestCase):
    def setUp(self) -> None:
        self._ua_patch = mock.patch.dict(
            os.environ,
            {"KEEL_SEC_USER_AGENT": "Keel Test keel-test@example.com"},
            clear=False,
        )
        self._ua_patch.start()
        self.addCleanup(self._ua_patch.stop)

    def test_missing_sec_user_agent_raises_readable_error(self) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("KEEL_SEC_USER_AGENT", "PMON_SEC_USER_AGENT")
        }
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(ValueError) as ctx:
                sec_edgar.resolve_sec_user_agent()
        self.assertIn("KEEL_SEC_USER_AGENT", str(ctx.exception))

        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(ValueError) as fetch_ctx:
                sec_edgar.fetch_sec_fundamentals("NVDA")
        self.assertIn("KEEL_SEC_USER_AGENT", str(fetch_ctx.exception))

    def test_resolve_ticker_cache_and_variants(self) -> None:
        sample_tickers = {
            "0": {"cik_str": 1045810, "ticker": "NVDA", "title": "NVIDIA CORP"},
            "1": {"cik_str": 1067983, "ticker": "BRK-B", "title": "BERKSHIRE HATHAWAY INC"},
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_file = pathlib.Path(tmpdir) / "sec_tickers.json"
            errors: list[str] = []

            with mock.patch.object(
                sec_edgar, "http_get", return_value=(sample_tickers, None)
            ) as mock_get:
                res_nvda = sec_edgar.resolve_ticker_to_cik(
                    "nvda", errors=errors, cache_path=cache_file, max_age_days=7
                )
                self.assertEqual(
                    res_nvda,
                    {"cik": "0001045810", "ticker": "NVDA", "title": "NVIDIA CORP"},
                )
                self.assertEqual(mock_get.call_count, 1)
                self.assertEqual(
                    mock_get.call_args.kwargs.get("user_agent"),
                    "Keel Test keel-test@example.com",
                )
                self.assertTrue(cache_file.is_file())

                # Fresh cache hit: no HTTP call, and dot variant matches hyphenated SEC ticker.
                res_brk = sec_edgar.resolve_ticker_to_cik(
                    "brk.b", errors=errors, cache_path=cache_file, max_age_days=7
                )
                self.assertEqual(
                    res_brk,
                    {
                        "cik": "0001067983",
                        "ticker": "BRK-B",
                        "title": "BERKSHIRE HATHAWAY INC",
                    },
                )
                self.assertEqual(mock_get.call_count, 1)

                # Expired cache triggers refresh.
                stale_ts = time.time() - (8 * 86400)
                os.utime(cache_file, (stale_ts, stale_ts))
                res_stale = sec_edgar.resolve_ticker_to_cik(
                    "NVDA", errors=errors, cache_path=cache_file, max_age_days=7
                )
                self.assertIsNotNone(res_stale)
                self.assertEqual(mock_get.call_count, 2)

            self.assertEqual(errors, [])

    def test_fetch_fundamentals_fy_fallback_debt_and_capex_sign(self) -> None:
        companyfacts = {
            "entityName": "ACME CORP",
            "facts": {
                "dei": {
                    "EntityCommonStockSharesOutstanding": {
                        "units": {
                            "shares": [
                                _fact(1_000_000_000, "2025-12-31", "10-K", "2026-02-15")
                            ]
                        }
                    }
                },
                "us-gaap": {
                    # Legacy tag ends in 2018; newer ASC 606 tag ends in 2025 and must win.
                    "SalesRevenueNet": {
                        "units": {
                            "USD": [
                                _fact(500.0, "2018-12-31", "10-K", "2019-02-15", "2018-01-01")
                            ]
                        }
                    },
                    "RevenueFromContractWithCustomerExcludingAssessedTax": {
                        "units": {
                            "USD": [
                                _fact(950.0, "2025-12-31", "10-K", "2026-02-01", "2025-01-01"),
                                # Later restatement/filing for same span must win.
                                _fact(1_000.0, "2025-12-31", "10-K/A", "2026-02-20", "2025-01-01"),
                            ]
                        }
                    },
                    "OperatingIncomeLoss": {
                        "units": {
                            "USD": [
                                _fact(300.0, "2025-12-31", "10-K", "2026-02-15", "2025-01-01")
                            ]
                        }
                    },
                    "NetCashProvidedByUsedInOperatingActivities": {
                        "units": {
                            "USD": [
                                _fact(350.0, "2025-12-31", "10-K", "2026-02-15", "2025-01-01")
                            ]
                        }
                    },
                    # Negative sign reported defensively -> abs(capex) == 100.0, FCF == 250.0.
                    "PaymentsToAcquirePropertyPlantAndEquipment": {
                        "units": {
                            "USD": [
                                _fact(-100.0, "2025-12-31", "10-K", "2026-02-15", "2025-01-01")
                            ]
                        }
                    },
                    "CashCashEquivalentsAndShortTermInvestments": {
                        "units": {
                            "USD": [_fact(200.0, "2025-12-31", "10-K", "2026-02-15")]
                        }
                    },
                    # Granular debt = 80 + 10 = 90; stale ShortTermBorrowings from 2023 excluded.
                    # Summary tags (LongTermDebt=90, DebtCurrent=10) at same date must NOT double count.
                    "LongTermDebtNoncurrent": {
                        "units": {
                            "USD": [_fact(80.0, "2025-12-31", "10-K", "2026-02-15")]
                        }
                    },
                    "LongTermDebtCurrent": {
                        "units": {
                            "USD": [_fact(10.0, "2025-12-31", "10-K", "2026-02-15")]
                        }
                    },
                    "ShortTermBorrowings": {
                        "units": {
                            "USD": [_fact(50.0, "2023-12-31", "10-K", "2024-02-15")]
                        }
                    },
                    "LongTermDebt": {
                        "units": {
                            "USD": [_fact(90.0, "2025-12-31", "10-K", "2026-02-15")]
                        }
                    },
                    "DebtCurrent": {
                        "units": {
                            "USD": [_fact(10.0, "2025-12-31", "10-K", "2026-02-15")]
                        }
                    },
                },
            },
        }
        errors: list[str] = []
        with (
            mock.patch.object(
                sec_edgar,
                "resolve_ticker_to_cik",
                return_value={"cik": "0000123456", "ticker": "ACME", "title": "ACME CORP"},
            ),
            mock.patch.object(sec_edgar, "http_get", return_value=(companyfacts, None)),
        ):
            res = sec_edgar.fetch_sec_fundamentals("ACME", errors=errors)

        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["period_basis"], "FY")
        self.assertEqual(res["fiscal_end"], "2025-12-31")
        self.assertEqual(res["revenue"], 1_000.0)
        self.assertEqual(res["operating_income"], 300.0)
        self.assertEqual(res["ocf"], 350.0)
        self.assertEqual(res["capex"], 100.0)
        self.assertEqual(res["fcf"], 250.0)
        self.assertEqual(res["cash"], 200.0)
        self.assertEqual(res["total_debt"], 90.0)
        self.assertEqual(res["net_debt"], -110.0)
        self.assertEqual(res["shares_outstanding"], 1_000_000_000.0)
        self.assertEqual(res["op_margin_pct"], 30.0)
        self.assertEqual(res["fcf_margin_pct"], 25.0)
        self.assertEqual(errors, [])

    def test_fetch_fundamentals_ttm_and_summary_debt_fallback(self) -> None:
        # FY2025 = 1000, YTD Q2 2026 (6m) = 620, YTD Q2 2025 (6m) = 480 => TTM = 1000 + 620 - 480 = 1140.
        # Include standalone 3m Q2 2026 slice (310) at same end date to confirm YTD is chosen over 3m.
        companyfacts = {
            "entityName": "BETA INC",
            "facts": {
                "dei": {},
                "us-gaap": {
                    "Revenues": {
                        "units": {
                            "USD": [
                                _fact(1_000.0, "2025-12-31", "10-K", "2026-02-10", "2025-01-01"),
                                _fact(480.0, "2025-06-30", "10-Q", "2026-08-01", "2025-01-01"),
                                _fact(240.0, "2025-06-30", "10-Q", "2026-08-01", "2025-04-01"),
                                _fact(620.0, "2026-06-30", "10-Q", "2026-08-01", "2026-01-01"),
                                _fact(310.0, "2026-06-30", "10-Q", "2026-08-01", "2026-04-01"),
                            ]
                        }
                    },
                    "OperatingIncomeLoss": {
                        "units": {
                            "USD": [
                                _fact(200.0, "2025-12-31", "10-K", "2026-02-10", "2025-01-01"),
                                _fact(90.0, "2025-06-30", "10-Q", "2026-08-01", "2025-01-01"),
                                _fact(120.0, "2026-06-30", "10-Q", "2026-08-01", "2026-01-01"),
                            ]
                        }
                    },
                    "NetCashProvidedByUsedInOperatingActivities": {
                        "units": {
                            "USD": [
                                _fact(250.0, "2025-12-31", "10-K", "2026-02-10", "2025-01-01"),
                                _fact(110.0, "2025-06-30", "10-Q", "2026-08-01", "2025-01-01"),
                                _fact(140.0, "2026-06-30", "10-Q", "2026-08-01", "2026-01-01"),
                            ]
                        }
                    },
                    "PaymentsToAcquirePropertyPlantAndEquipment": {
                        "units": {
                            "USD": [
                                _fact(50.0, "2025-12-31", "10-K", "2026-02-10", "2025-01-01"),
                                _fact(20.0, "2025-06-30", "10-Q", "2026-08-01", "2025-01-01"),
                                _fact(30.0, "2026-06-30", "10-Q", "2026-08-01", "2026-01-01"),
                            ]
                        }
                    },
                    "CashAndCashEquivalentsAtCarryingValue": {
                        "units": {
                            "USD": [_fact(75.0, "2026-06-30", "10-Q", "2026-08-01")]
                        }
                    },
                    "LongTermDebt": {
                        "units": {
                            "USD": [_fact(300.0, "2026-06-30", "10-Q", "2026-08-01")]
                        }
                    },
                    "DebtCurrent": {
                        "units": {
                            "USD": [_fact(25.0, "2026-06-30", "10-Q", "2026-08-01")]
                        }
                    },
                    "CommonStockSharesOutstanding": {
                        "units": {
                            "shares": [_fact(500.0, "2026-06-30", "10-Q", "2026-08-01")]
                        }
                    },
                },
            },
        }
        with (
            mock.patch.object(
                sec_edgar,
                "resolve_ticker_to_cik",
                return_value={"cik": "0000654321", "ticker": "BETA", "title": "BETA INC"},
            ),
            mock.patch.object(sec_edgar, "http_get", return_value=(companyfacts, None)),
        ):
            res = sec_edgar.fetch_sec_fundamentals("BETA")

        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["period_basis"], "TTM")
        self.assertEqual(res["fiscal_end"], "2026-06-30")
        self.assertEqual(res["revenue"], 1_140.0)
        self.assertEqual(res["operating_income"], 230.0)
        self.assertEqual(res["ocf"], 280.0)
        self.assertEqual(res["capex"], 60.0)
        self.assertEqual(res["fcf"], 220.0)
        self.assertEqual(res["total_debt"], 325.0)
        self.assertEqual(res["net_debt"], 250.0)
        self.assertEqual(res["shares_outstanding"], 500.0)


class TestValuation(unittest.TestCase):
    def test_reverse_dcf_round_trip_and_wacc_monotonicity(self) -> None:
        fcf_0 = 100.0
        true_growth = 0.18
        net_debt = 200.0
        target_ev, _ = valuation.compute_dcf_ev(
            fcf_0=fcf_0, growth_5y=true_growth, wacc=0.10, terminal_growth=0.03, years=5
        )
        market_cap = target_ev - net_debt

        res = valuation.compute_reverse_dcf(
            market_cap=market_cap,
            fcf_ttm=fcf_0,
            net_debt=net_debt,
            wacc=0.10,
            terminal_growth=0.03,
            years=5,
            wacc_sensitivity=(0.08, 0.10, 0.12),
        )
        self.assertEqual(res["status"], "ok")
        self.assertIsNone(res["bounded_flag"])
        self.assertAlmostEqual(res["implied_growth_5y"], true_growth, places=6)

        recomputed_ev, _ = valuation.compute_dcf_ev(
            fcf_0=fcf_0,
            growth_5y=res["implied_growth_5y"],
            wacc=0.10,
            terminal_growth=0.03,
            years=5,
        )
        rel_err = abs(recomputed_ev - target_ev) / target_ev
        self.assertLess(rel_err, 0.0001)  # < 0.01%

        # Higher WACC must imply higher growth to justify the same EV.
        sens = res["sensitivity"]
        self.assertEqual(len(sens), 3)
        g_08, g_10, g_12 = [row["implied_growth_5y"] for row in sens]
        self.assertLess(g_08, g_10)
        self.assertLess(g_10, g_12)

    def test_reverse_dcf_diagnostics_and_bounds(self) -> None:
        neg_fcf = valuation.compute_reverse_dcf(market_cap=1_000.0, fcf_ttm=-50.0)
        self.assertEqual(neg_fcf["status"], "not_applicable")
        self.assertIn("FCF", neg_fcf["reason"])

        bad_wacc = valuation.compute_reverse_dcf(
            market_cap=1_000.0, fcf_ttm=50.0, wacc=0.03, terminal_growth=0.03
        )
        self.assertEqual(bad_wacc["status"], "not_applicable")

        upper_bound = valuation.compute_reverse_dcf(market_cap=1_000_000.0, fcf_ttm=1.0)
        self.assertEqual(upper_bound["status"], "ok")
        self.assertEqual(upper_bound["bounded_flag"], "above_upper_bound")

        lower_bound = valuation.compute_reverse_dcf(market_cap=1.0, fcf_ttm=1_000.0)
        self.assertEqual(lower_bound["status"], "ok")
        self.assertEqual(lower_bound["bounded_flag"], "below_lower_bound")

    def test_daay_verdicts_and_validation(self) -> None:
        accretive = valuation.compute_daay(
            fdv_usd=1_000_000_000,
            annual_fees_usd=100_000_000,
            take_rate=0.5,
            annual_emissions_usd=20_000_000,
        )
        self.assertAlmostEqual(accretive["gross_yield_pct"], 5.0)
        self.assertAlmostEqual(accretive["dilution_rate_pct"], 2.0)
        self.assertAlmostEqual(accretive["net_daay_pct"], 3.0)
        self.assertEqual(accretive["verdict"], "Net Accretive")

        near_be = valuation.compute_daay(
            fdv_usd=1_000_000_000,
            annual_fees_usd=15_000_000,
            take_rate=1.0,
            annual_emissions_usd=20_000_000,
        )
        self.assertAlmostEqual(near_be["net_daay_pct"], -0.5)
        self.assertEqual(near_be["verdict"], "Near Break-Even")

        scarcity = valuation.compute_daay(
            fdv_usd=2_000_000_000_000,
            annual_fees_usd=0.0,
            annual_emissions_usd=17_000_000_000,
        )
        self.assertEqual(scarcity["verdict"], "Scarcity / Non-Cashflow")

        dilutive = valuation.compute_daay(
            fdv_usd=1_000_000_000,
            annual_fees_usd=10_000_000,
            take_rate=0.5,
            annual_emissions_usd=50_000_000,
            annual_unlocks_usd=50_000_000,
        )
        self.assertAlmostEqual(dilutive["net_daay_pct"], -9.5)
        self.assertEqual(dilutive["verdict"], "Net Dilutive")

        with self.assertRaises(ValueError):
            valuation.compute_daay(fdv_usd=0)
        with self.assertRaises(ValueError):
            valuation.compute_daay(fdv_usd=100, take_rate=1.5)

    def test_buyback_sensitivity(self) -> None:
        res = valuation.compute_buyback_sensitivity(
            daily_fee_scenarios=[500_000, 1_000_000, 2_000_000],
            take_rate=0.5,
            daily_emissions_usd=500_000,
            circ_mcap_usd=1_000_000_000,
        )
        self.assertEqual(res["breakeven_daily_fee_usd"], 1_000_000.0)
        s0, s1, s2 = res["scenarios"]
        self.assertEqual(s0["coverage_pct"], 50.0)
        self.assertEqual(s0["net_daily_usd"], -250_000.0)
        self.assertEqual(s1["coverage_pct"], 100.0)
        self.assertEqual(s1["net_daily_usd"], 0.0)
        self.assertEqual(s1["annualized_net_yield_pct"], 0.0)
        self.assertEqual(s2["coverage_pct"], 200.0)
        self.assertEqual(s2["net_daily_usd"], 500_000.0)
        self.assertAlmostEqual(s2["annualized_net_yield_pct"], 18.25, places=4)

        zero_tr = valuation.compute_buyback_sensitivity([100.0], take_rate=0.0, daily_emissions_usd=50.0)
        self.assertIsNone(zero_tr["breakeven_daily_fee_usd"])
        self.assertIsNone(zero_tr["scenarios"][0]["annualized_net_yield_pct"])

    def test_asset_ratio(self) -> None:
        below = valuation.compute_asset_ratio(
            "ETH", 2000.0, "BTC", 100_000.0, threshold_low=0.03, threshold_high=0.06
        )
        self.assertAlmostEqual(below["ratio"], 0.02)
        self.assertEqual(below["status"], "BELOW_LOW")
        self.assertAlmostEqual(below["distance_to_low_pct"], -33.3333, places=3)

        in_range = valuation.compute_asset_ratio(
            "ETH", 4000.0, "BTC", 100_000.0, threshold_low=0.03, threshold_high=0.06
        )
        self.assertEqual(in_range["status"], "IN_RANGE")

        above = valuation.compute_asset_ratio(
            "ETH", 7500.0, "BTC", 100_000.0, threshold_low=0.03, threshold_high=0.06
        )
        self.assertEqual(above["status"], "ABOVE_HIGH")
        self.assertAlmostEqual(above["distance_to_high_pct"], 25.0)

        neutral = valuation.compute_asset_ratio("SOL", 200.0, "ETH", 4000.0)
        self.assertEqual(neutral["status"], "NEUTRAL")
        self.assertIsNone(neutral["distance_to_low_pct"])
        self.assertIsNone(neutral["distance_to_high_pct"])


if __name__ == "__main__":
    unittest.main()
