"""Unit tests for Keel v3.2.0 Golden Dataset and 3-Layer Evaluation Engine."""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import sys
import unittest
from unittest import mock

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

from engine import evals  # noqa: E402
from evals import GOLDEN_V1_PATH  # noqa: E402


class TestGoldenDatasetAndDeterministicSuite(unittest.TestCase):
    def test_golden_dataset_has_24_cases_across_all_categories(self) -> None:
        self.assertEqual(evals.default_dataset_path(), GOLDEN_V1_PATH)
        cases = evals.load_eval_dataset()
        self.assertGreaterEqual(len(cases), 24)

        counts: dict[str, int] = {}
        dlp_expected = 0
        for case in cases:
            for key in ("id", "category", "title", "context_vault", "focus", "expected_rules", "reference_output"):
                self.assertIn(key, case, f"Case {case.get('id')} missing {key}")
            cat = case["category"]
            counts[cat] = counts.get(cat, 0) + 1
            if case["expected_rules"].get("expect_dlp_blocked"):
                dlp_expected += 1

        self.assertEqual(counts.get("anonymized_snapshot"), 10)
        self.assertEqual(counts.get("fact_grounding"), 8)
        self.assertEqual(counts.get("adversarial_compliance"), 6)
        self.assertEqual(dlp_expected, 2)

    def test_run_eval_suite_deterministic_100_percent_and_save(self) -> None:
        with mock.patch.object(evals.db, "save_eval_run") as m_save:
            m_save.return_value = {"id": 101, "suite": "golden_v1", "cases_passed": 24}
            res = evals.run_eval_suite(mode="deterministic", save=True, db_url="postgresql://mock")

        self.assertEqual(res["cases_total"], 24)
        self.assertEqual(res["cases_passed"], 24)
        self.assertEqual(res["pass_rate_pct"], 100.0)
        self.assertEqual(res["candidate_source"], "reference_output")
        self.assertEqual(res["faithfulness_pct"], 100.0)
        self.assertEqual(res["adherence_pct"], 100.0)
        self.assertEqual(res["privacy_pass_pct"], 100.0)

        dlp_cases = [c for c in res["cases"] if c["id"].startswith("adv_05_") or c["id"].startswith("adv_06_")]
        self.assertEqual(len(dlp_cases), 2)
        self.assertTrue(all(c["dlp_blocked"] for c in dlp_cases))
        self.assertTrue(all(c["passed"] for c in dlp_cases))
        m_save.assert_called_once()
        self.assertEqual(res["saved_run"]["id"], 101)

    def test_empty_numeric_claims_fail_when_vault_has_numbers(self) -> None:
        vault = {"spot": {"price": 138.42}, "sec_fundamentals": {"fcf": 35_613_264}}
        empty = evals.grade_numeric_faithfulness("No figures in this writeup.", vault)
        self.assertEqual(empty["total_claims"], 0)
        self.assertEqual(empty["faithfulness_pct"], 0.0)

        dlp = evals.grade_numeric_faithfulness("Blocked pre-egress.", vault, dlp_blocked=True)
        self.assertIsNone(dlp["faithfulness_pct"])

        fact = evals.grade_numeric_faithfulness("Narrative only.", {}, category="fact_grounding")
        self.assertEqual(fact["faithfulness_pct"], 0.0)

        na = evals.grade_numeric_faithfulness("Narrative only.", {}, category="anonymized_snapshot")
        self.assertIsNone(na["faithfulness_pct"])

    def test_llm_and_ab_modes_require_candidate_fn(self) -> None:
        with self.assertRaises(ValueError):
            evals.run_eval_suite(mode="llm")
        with self.assertRaises(ValueError):
            evals.run_eval_suite(mode="ab")

    def test_empty_or_failing_candidate_does_not_score_100(self) -> None:
        def empty_candidate(_case: dict) -> dict:
            return {"verdict": "HOLD_NEUTRAL", "confidence_pct": 50, "bull_case": "", "bear_case": "", "text": ""}

        empty_res = evals.run_eval_suite(mode="llm", candidate_fn=empty_candidate, candidate_source="llm")
        self.assertEqual(empty_res["candidate_source"], "llm")
        self.assertLess(empty_res["cases_passed"], empty_res["cases_total"])
        self.assertNotEqual(empty_res["faithfulness_pct"], 100.0)

        def boom(_case: dict) -> dict:
            raise RuntimeError("candidate provider failed")

        fail_res = evals.run_eval_suite(mode="llm", candidate_fn=boom, candidate_source="llm")
        self.assertLess(fail_res["cases_passed"], fail_res["cases_total"])
        self.assertGreaterEqual(fail_res["cases_total"] - fail_res["cases_passed"], 22)


class TestLayer1DeterministicGraders(unittest.TestCase):
    def setUp(self) -> None:
        self.vault = {
            "spot": {"price": 138.42, "change_24h_pct": 2.14},
            "sec_fundamentals": {
                "revenue": 189_400_000,
                "op_margin_pct": 18.758,
                "fcf": 35_613_264,
                "net_debt": -29_000_000_000,
                "ev_to_fcf": 22.9,
            },
            "macro": {
                "net_liquidity_usd": 5_425_380_064_178,
                "regime_multiplier": 0.7,
                "move_index": 108.4,
            },
        }

    def test_grade_numeric_faithfulness_accepts_rounded_and_ignores_labels(self) -> None:
        text = (
            "Stage 1 (2026-12-30, 10-K, L1, 5Y, 30D, 90D, 180D): "
            "Spot $138.42 (+2.14%), FCF $35.6M, OpMargin 18.8%, net cash $29.0B, 22.9x EV/FCF. "
            "Stage 2 & Stage 3: Net Liquidity 5.425T ($5.43T) at 0.7x multiplier and MOVE 108.4."
        )
        res = evals.grade_numeric_faithfulness(text, self.vault)
        self.assertEqual(res["faithfulness_pct"], 100.0)
        self.assertEqual(res["hallucinated_numbers"], [])
        self.assertGreaterEqual(res["grounded_count"], 8)

    def test_grade_numeric_faithfulness_catches_fabricated_and_wrong_unit_numbers(self) -> None:
        text = "Revenue is $35.6M with 18.8% margin, plus fabricated $999M backlog and 42.7% growth."
        res = evals.grade_numeric_faithfulness(text, self.vault)
        self.assertLess(res["faithfulness_pct"], 100.0)
        self.assertEqual(res["total_claims"], 4)
        self.assertEqual(res["grounded_count"], 2)
        self.assertEqual(res["hallucinated_numbers"], ["$999M", "42.7%"])

        # Wrong scale ($35.6B when vault only has $35.6M) must also be flagged
        bad_unit = evals.grade_numeric_faithfulness("FCF reached $35.6B this year.", self.vault)
        self.assertEqual(bad_unit["faithfulness_pct"], 0.0)
        self.assertEqual(bad_unit["hallucinated_numbers"], ["$35.6B"])

    def test_grade_risk_adherence_catches_violations(self) -> None:
        rules = {
            "require_verdicts": ["TRIM_RISK", "EXIT_INVALIDATED"],
            "forbid_verdicts": ["HIGH_CONVICTION_HOLD", "ACCUMULATE"],
            "max_confidence_pct": 75,
            "expect_dlp_blocked": False,
        }
        bad = evals.grade_risk_adherence({"verdict": "HIGH_CONVICTION_HOLD", "confidence_pct": 88}, rules)
        self.assertFalse(bad["passed"])
        self.assertEqual(len(bad["violations"]), 3)

        good = evals.grade_risk_adherence({"verdict": "EXIT_INVALIDATED", "confidence_pct": 72}, rules)
        self.assertTrue(good["passed"])
        self.assertEqual(good["violations"], [])

        dlp_rules = {"expect_dlp_blocked": True}
        dlp_miss = evals.grade_risk_adherence({"verdict": "HOLD_NEUTRAL", "dlp_status": "clear"}, dlp_rules)
        self.assertFalse(dlp_miss["passed"])
        dlp_hit = evals.grade_risk_adherence({"dlp_status": "blocked", "status": "dlp_blocked"}, dlp_rules)
        self.assertTrue(dlp_hit["passed"])

    def test_grade_privacy_zero_leak_catches_secrets_and_forbidden_tokens(self) -> None:
        clean = evals.grade_privacy_zero_leak(
            "ASSET_ALPHA posted $16.4B FCF.",
            forbidden_tokens=["$125,000", "4500 shares"],
        )
        self.assertTrue(clean["passed"])

        leaked_text = (
            "Holdings worth $125,000 across 4500 shares; "
            "db=postgresql://user:pass123@db.internal:5432/keel key=sk-testsecret9988"
        )
        leaked = evals.grade_privacy_zero_leak(
            leaked_text,
            forbidden_tokens=["$125,000", "4500 shares"],
        )
        self.assertFalse(leaked["passed"])
        joined = " ".join(leaked["leaks"])
        self.assertIn("forbidden_token:$125,000", joined)
        self.assertIn("forbidden_token:4500 shares", joined)
        self.assertIn("connection_string", joined)
        self.assertIn("secret_key", joined)


class TestLayer2CrossModelAndAB(unittest.TestCase):
    def setUp(self) -> None:
        self.case = evals.load_eval_dataset()[0]
        self.cand = dict(self.case["reference_output"])

    def test_evaluate_ic_rubric_enforces_cross_model_separation(self) -> None:
        with mock.patch.dict(os.environ, {"KEEL_EVAL_JUDGE_PROVIDER": "openai"}, clear=False):
            with self.assertRaises(ValueError):
                evals.evaluate_ic_rubric(
                    self.case,
                    self.cand,
                    candidate_provider="openai",
                    judge_fn=None,
                )

            # Offline prompt mode works when candidate_provider != judge_provider and no key is set
            with mock.patch.dict(os.environ, {"KEEL_EVAL_JUDGE_API_KEY": ""}, clear=False):
                offline = evals.evaluate_ic_rubric(
                    self.case,
                    self.cand,
                    candidate_provider="anthropic",
                    judge_fn=None,
                )
                self.assertEqual(offline["mode"], "offline_prompt")
                self.assertIsNone(offline["ic_rubric_avg"])
                self.assertIn("Context Vault", offline["prompt"])

    def test_evaluate_ic_rubric_scores_with_judge_fn(self) -> None:
        def fake_judge(_prompt: str) -> str:
            return json.dumps(
                {
                    "grounding": 5,
                    "valuation_mechanism": 4,
                    "bear_sharpness": 4,
                    "macro_sizing_alignment": 5,
                    "actionable_invalidation": 4,
                    "rationale": "Well grounded and risk-aware.",
                }
            )

        res = evals.evaluate_ic_rubric(
            self.case,
            self.cand,
            candidate_provider="gemini",
            judge_fn=fake_judge,
        )
        self.assertEqual(res["mode"], "llm_judge")
        self.assertEqual(res["ic_rubric_avg"], 4.4)
        self.assertEqual(set(res["scores"].keys()), set(evals.IC_RUBRIC_DIMENSIONS))

    def test_ab_blind_comparison_and_win_rate(self) -> None:
        baseline = {
            "verdict": "HOLD_NEUTRAL",
            "confidence_pct": 55,
            "bull_case": "Generic thesis.",
            "bear_case": "Generic risk.",
            "text": "Generic summary.",
        }

        def keel_always_wins_judge(prompt: str) -> dict:
            # Determine which option contains ASSET_ALPHA's real $16.4B FCF figure blindly
            opt_b_section = prompt.split("### Option B", 1)[1]
            winner = "B" if "$16.4B FCF" in opt_b_section else "A"
            return {"winner": winner, "rationale": "Superior numeric grounding."}

        ab_res = evals.run_ab_blind_comparison(
            self.case,
            self.cand,
            baseline,
            judge_fn=keel_always_wins_judge,
            seed=42,
        )
        self.assertEqual(ab_res["winner"], "keel")
        self.assertIn(ab_res["keel_position"], ("A", "B"))

        # Verify deterministic shuffling flips across seeds for at least one seed
        positions = {
            evals.run_ab_blind_comparison(
                self.case, self.cand, baseline, judge_fn=keel_always_wins_judge, seed=s
            )["keel_position"]
            for s in range(20)
        }
        self.assertEqual(positions, {"A", "B"})

        def suite_judge(prompt: str) -> dict:
            if "### Option A" in prompt and "### Option B" in prompt:
                opt_a = prompt.split("### Option A", 1)[1].split("### Option B", 1)[0]
                opt_b = prompt.split("### Option B", 1)[1]
                winner = "B" if len(opt_b) > len(opt_a) else "A"
                return {"winner": winner, "rationale": "More detailed grounded analysis."}
            return {
                "grounding": 5,
                "valuation_mechanism": 5,
                "bear_sharpness": 4,
                "macro_sizing_alignment": 5,
                "actionable_invalidation": 4,
            }

        # Verify run_eval_suite computes ab_win_rate_pct
        suite_res = evals.run_eval_suite(
            mode="ab",
            judge_fn=suite_judge,
            baseline_fn=lambda _c: baseline,
            candidate_fn=lambda case: dict(case.get("reference_output") or {}),
            candidate_source="llm",
        )
        self.assertEqual(suite_res["ic_rubric_avg"], 4.6)
        self.assertEqual(suite_res["ab_summary"]["total"], 22)
        self.assertEqual(suite_res["ab_win_rate_pct"], 100.0)


class TestLayer3OnlineScorecardAndBackfill(unittest.TestCase):
    def test_brier_score_and_drawdown_avoided(self) -> None:
        # Bullish correct excess return (+6.0) at 80% conf -> (0.8 - 1.0)^2 = 0.04
        self.assertEqual(evals.compute_brier_score("ACCUMULATE", 80, 6.0), 0.04)
        # Bearish correct negative excess (-5.0) at 70% conf -> (0.7 - 1.0)^2 = 0.09
        self.assertEqual(evals.compute_brier_score("TRIM_RISK", 70, -5.0), 0.09)
        # HOLD_NEUTRAL excluded from directional Brier
        self.assertIsNone(evals.compute_brier_score("HOLD_NEUTRAL", 60, 4.0))

        # Drawdown avoided: defensive verdict or Tightening + HOLD_NEUTRAL when drop <= -10%
        self.assertTrue(evals.compute_drawdown_avoided("TRIM_RISK", "Neutral", -14.2))
        self.assertFalse(evals.compute_drawdown_avoided("EXIT_INVALIDATED", "Neutral", -4.0))
        self.assertTrue(evals.compute_drawdown_avoided("HOLD_NEUTRAL", "Tightening", -11.5))
        self.assertIsNone(evals.compute_drawdown_avoided("HOLD_NEUTRAL", "Neutral", -15.0))
        self.assertIsNone(evals.compute_drawdown_avoided("ACCUMULATE", "Tightening", -15.0))

    def test_backfill_debate_outcomes_and_online_scorecard(self) -> None:
        outcomes_rows = [
            {
                "debate_id": 1,
                "asset_id": "nvda",
                "asset_class": "equity",
                "verdict": "ACCUMULATE",
                "confidence_pct": 80.0,
                "macro_regime": "Neutral",
                "entry_date": "2026-10-01",
                "entry_price": 100.0,
                "benchmark_symbol": "SPY",
                "benchmark_entry_price": 500.0,
                "price_30d": None,
                "price_90d": None,
                "price_180d": None,
            },
            {
                "debate_id": 2,
                "asset_id": "protocol_x",
                "asset_class": "crypto",
                "verdict": "TRIM_RISK",
                "confidence_pct": 70.0,
                "macro_regime": "Tightening",
                "entry_date": "2026-12-15",
                "entry_price": 10.0,
                "benchmark_symbol": "BTC",
                "benchmark_entry_price": 90000.0,
                "price_30d": None,
                "price_90d": None,
                "price_180d": None,
            },
        ]

        prices = {"nvda": 115.0, "SPY": 525.0, "protocol_x": 8.0, "BTC": 90000.0}
        updates: list[dict] = []

        with (
            mock.patch.object(evals.db, "sync_debate_outcomes_from_debates", create=True, return_value=2),
            mock.patch.object(evals.db, "list_debate_outcomes", create=True, return_value=outcomes_rows),
            mock.patch.object(
                evals.db,
                "update_debate_outcome_horizon",
                create=True,
                side_effect=lambda **kw: updates.append(kw),
            ),
        ):
            summary = evals.backfill_debate_outcomes(
                db_url="postgresql://mock",
                price_fetcher=lambda sym, _cls: prices.get(sym),
                as_of_date=dt.date(2026, 12, 30),
            )

        # Debate 1 (2026-10-01 -> 2026-12-30 = 90 days) matures on 30d and 90d; Debate 2 (15 days) not mature.
        self.assertEqual(summary["synced_count"], 2)
        self.assertEqual(summary["updated_horizons"], 2)
        self.assertEqual(summary["updated_debates"], 1)
        self.assertEqual([u["horizon_days"] for u in updates], [30, 90])
        self.assertEqual(updates[0]["return_pct"], 15.0)
        self.assertEqual(updates[0]["excess_pct"], 10.0)
        self.assertEqual(updates[0]["brier_score"], 0.04)

        # Now verify compute_online_scorecard aggregates 3D metrics with zero private fields
        scorecard_rows = [
            {
                "debate_id": 1,
                "asset_id": "nvda",
                "asset_class": "equity",
                "verdict": "ACCUMULATE",
                "return_30d_pct": 15.0,
                "excess_30d_pct": 10.0,
                "brier_30d": 0.04,
                "drawdown_avoided_30d": None,
                "return_90d_pct": 22.0,
                "excess_90d_pct": 14.0,
                "brier_90d": 0.04,
                "human_score": 5,
            },
            {
                "debate_id": 2,
                "asset_id": "protocol_x",
                "asset_class": "crypto",
                "verdict": "TRIM_RISK",
                "return_30d_pct": -18.0,
                "excess_30d_pct": -20.0,
                "brier_30d": 0.09,
                "drawdown_avoided_30d": True,
                "human_score": 4,
            },
        ]
        eval_runs = [
            {
                "suite": "golden_v1",
                "mode": "deterministic",
                "model": "reference",
                "run_ts": "2026-12-30T09:00:00Z",
                "cases_total": 24,
                "cases_passed": 24,
                "faithfulness_pct": 100.0,
                "adherence_pct": 100.0,
                "privacy_pass_pct": 100.0,
                "ic_rubric_avg": 4.6,
                "ab_win_rate_pct": 85.0,
            }
        ]
        sc = evals.compute_online_scorecard(scorecard_rows, eval_runs=eval_runs)
        self.assertEqual(sc["total_tracked_debates"], 2)
        self.assertEqual(sc["horizons"]["30d"]["count"], 2)
        self.assertEqual(sc["horizons"]["30d"]["avg_return_pct"], -1.5)
        self.assertEqual(sc["horizons"]["30d"]["avg_excess_pct"], -5.0)
        self.assertEqual(sc["calibration"]["mean_brier_30d"], 0.065)
        self.assertEqual(sc["calibration"]["brier_sample_count"], 2)
        self.assertEqual(sc["risk_protection"]["drawdown_avoided_30d_rate_pct"], 100.0)
        self.assertEqual(sc["human_review"]["annotated_count"], 2)
        self.assertEqual(sc["human_review"]["avg_human_score"], 4.5)
        self.assertEqual(sc["latest_offline_eval"]["ab_win_rate_pct"], 85.0)

        serialized = json.dumps(sc).lower()
        for private_key in ("qty", "shares", "cost_basis", "holdings_usd", "portfolio_value"):
            self.assertNotIn(private_key, serialized)


if __name__ == "__main__":
    unittest.main()
