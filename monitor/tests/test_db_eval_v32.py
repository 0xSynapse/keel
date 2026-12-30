"""Tests for Keel v3.2.0 eval scorecard schema, debate outcomes, and eval_runs helpers."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import unittest

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

from engine import db  # noqa: E402

TEST_DB_NAME = f"keel_v32_eval_test_{os.getpid()}"
TEST_DB_URL = f"postgresql:///{TEST_DB_NAME}"


def _psql_bin() -> str | None:
    try:
        return db._resolve_psql()
    except RuntimeError:
        cand = shutil.which("psql")
        return cand if cand and os.path.isfile(cand) and os.access(cand, os.X_OK) else None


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


def _recreate_db(db_name: str) -> None:
    psql = _psql_bin()
    assert psql is not None
    subprocess.run(
        [psql, "postgresql:///postgres", "-X", "-v", "ON_ERROR_STOP=1", "-c", f"DROP DATABASE IF EXISTS {db_name};"],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [psql, "postgresql:///postgres", "-X", "-v", "ON_ERROR_STOP=1", "-c", f"CREATE DATABASE {db_name};"],
        check=True,
        capture_output=True,
        text=True,
    )


def _drop_db(db_name: str) -> None:
    psql = _psql_bin()
    if not psql or not _pg_ready():
        return
    dropdb = shutil.which("dropdb") or str(pathlib.Path(psql).with_name("dropdb"))
    if os.path.isfile(dropdb) and os.access(dropdb, os.X_OK):
        subprocess.run(
            [dropdb, "--if-exists", db_name],
            check=False,
            capture_output=True,
            text=True,
        )
        return
    subprocess.run(
        [psql, "postgresql:///postgres", "-X", "-c", f"DROP DATABASE IF EXISTS {db_name};"],
        check=False,
        capture_output=True,
        text=True,
    )


class TestDbEvalV32(unittest.TestCase):
    """Integration tests for v3.2.0 eval scorecard tables and helper functions."""

    @classmethod
    def setUpClass(cls) -> None:
        if not _pg_ready():
            raise unittest.SkipTest("PostgreSQL server or psql CLI not available")
        _recreate_db(TEST_DB_NAME)
        db.init_db(db_url=TEST_DB_URL)

    @classmethod
    def tearDownClass(cls) -> None:
        _drop_db(TEST_DB_NAME)

    def setUp(self) -> None:
        db._run_psql(
            """
            TRUNCATE TABLE debate_outcomes, eval_runs, debates
            RESTART IDENTITY CASCADE;
            """,
            db_url=TEST_DB_URL,
            script=True,
        )

    def test_004_migration_idempotency_and_db_status(self) -> None:
        # Verify initialized is False when eval tables are absent
        pre_db = f"{TEST_DB_NAME}_pre"
        try:
            _recreate_db(pre_db)
            pre_url = f"postgresql:///{pre_db}"
            db._run_psql(
                f"BEGIN;\n{db.MIGRATION_001_SQL}\n{db.MIGRATION_002_SQL}\n{db.MIGRATION_003_SQL}\nCOMMIT;",
                db_url=pre_url,
                script=True,
            )
            pre_status = db.db_status(db_url=pre_url)
            self.assertFalse(pre_status["initialized"])
            self.assertEqual(pre_status["eval_tables"], {})
        finally:
            _drop_db(pre_db)

        mig1 = db.migrate_db(db_url=TEST_DB_URL)
        self.assertEqual(
            mig1["applied"],
            [
                "001_initial_schema",
                "002_v3_foundation",
                "003_agent_server",
                "004_eval_scorecard",
            ],
        )
        self.assertEqual(mig1["newly_applied"], [])
        self.assertEqual(mig1["current_version"], "004_eval_scorecard")

        mig2 = db.migrate_db(db_url=TEST_DB_URL)
        self.assertEqual(mig2["newly_applied"], [])

        status = db.db_status(db_url=TEST_DB_URL)
        self.assertTrue(status["connected"])
        self.assertTrue(status["initialized"])
        self.assertEqual(status["schema_version"], "004_eval_scorecard")
        self.assertEqual(status["migrations"], 4)
        self.assertEqual(
            status["applied_migrations"],
            [
                "001_initial_schema",
                "002_v3_foundation",
                "003_agent_server",
                "004_eval_scorecard",
            ],
        )
        self.assertEqual(set(status["eval_tables"].keys()), {"debate_outcomes", "eval_runs"})
        self.assertEqual(status["eval_tables"]["debate_outcomes"], 0)
        self.assertEqual(status["eval_tables"]["eval_runs"], 0)
        for key in ("tables", "v3_tables", "server_tables", "books"):
            self.assertIn(key, status)

    def test_sync_debate_outcomes_and_list(self) -> None:
        # Excluded: no entry_price or non-positive entry_price
        db.save_debate("eth", "manual", verdict="Hold", db_url=TEST_DB_URL)
        db.save_debate("sol", "manual", verdict="Avoid", entry_price=0.0, db_url=TEST_DB_URL)

        # Included: equity inferred from benchmark_symbol='SPY'
        d_eq = db.save_debate(
            "nvda",
            "adversarial",
            verdict="Overweight",
            confidence_pct=78.0,
            entry_price=135.5,
            entry_currency="USD",
            benchmark_symbol="spy",
            benchmark_entry_price=590.2,
            macro_regime="Risk-On",
            db_url=TEST_DB_URL,
        )
        # Included: crypto inferred when benchmark_symbol='BTC'
        d_cr = db.save_debate(
            "btc",
            "adversarial",
            verdict="Accumulate",
            confidence_pct=65.0,
            entry_price=92000.0,
            entry_currency="USD",
            benchmark_symbol="BTC",
            benchmark_entry_price=92000.0,
            macro_regime="Neutral",
            db_url=TEST_DB_URL,
        )

        # Adjust entry dates via created_at so ordering by entry_date DESC, debate_id DESC is deterministic
        db._run_psql(
            f"""
            UPDATE debates SET created_at = '2026-01-10T23:30:00Z' WHERE id = {int(d_eq['id'])};
            UPDATE debates SET created_at = '2026-01-11T01:00:00Z' WHERE id = {int(d_cr['id'])};
            """,
            db_url=TEST_DB_URL,
            script=True,
        )

        inserted = db.sync_debate_outcomes_from_debates(db_url=TEST_DB_URL)
        self.assertEqual(inserted, 2)
        # Idempotent re-run
        self.assertEqual(db.sync_debate_outcomes_from_debates(db_url=TEST_DB_URL), 0)

        rows = db.list_debate_outcomes(db_url=TEST_DB_URL)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["debate_id"], d_cr["id"])
        self.assertEqual(rows[0]["asset_class"], "crypto")
        self.assertEqual(rows[0]["entry_date"], "2026-01-11")
        self.assertEqual(rows[1]["debate_id"], d_eq["id"])
        self.assertEqual(rows[1]["asset_class"], "equity")
        self.assertEqual(rows[1]["entry_date"], "2026-01-10")
        self.assertEqual(rows[1]["verdict"], "Overweight")
        self.assertEqual(rows[1]["macro_regime"], "Risk-On")

        nvda_only = db.list_debate_outcomes(asset_id="NVDA", db_url=TEST_DB_URL)
        self.assertEqual(len(nvda_only), 1)
        self.assertEqual(nvda_only[0]["debate_id"], d_eq["id"])

        limited = db.list_debate_outcomes(limit=1, db_url=TEST_DB_URL)
        self.assertEqual(len(limited), 1)
        self.assertEqual(limited[0]["debate_id"], d_cr["id"])

    def test_update_debate_outcome_horizon(self) -> None:
        debate = db.save_debate(
            "nvda",
            "adversarial",
            verdict="Overweight",
            confidence_pct=70.0,
            entry_price=100.0,
            benchmark_symbol="SPY",
            benchmark_entry_price=500.0,
            db_url=TEST_DB_URL,
        )
        did = int(debate["id"])
        self.assertEqual(db.sync_debate_outcomes_from_debates(db_url=TEST_DB_URL), 1)

        with self.assertRaises(ValueError):
            db.update_debate_outcome_horizon(did, 45, 110.0, 510.0, 10.0, 8.0, 0.09, db_url=TEST_DB_URL)
        with self.assertRaises(ValueError):
            db.update_debate_outcome_horizon(did, True, 110.0, 510.0, 10.0, 8.0, 0.09, db_url=TEST_DB_URL)  # type: ignore[arg-type]

        self.assertIsNone(
            db.update_debate_outcome_horizon(999999, 30, 110.0, 510.0, 10.0, 8.0, 0.09, db_url=TEST_DB_URL)
        )

        r30 = db.update_debate_outcome_horizon(
            did,
            30,
            price=112.0,
            bench_price=520.0,
            return_pct=12.0,
            excess_pct=8.0,
            brier_score=0.09,
            drawdown_avoided=True,
            db_url=TEST_DB_URL,
        )
        self.assertIsNotNone(r30)
        assert r30 is not None
        self.assertAlmostEqual(float(r30["price_30d"]), 112.0)
        self.assertAlmostEqual(float(r30["bench_30d"]), 520.0)
        self.assertAlmostEqual(float(r30["return_30d_pct"]), 12.0)
        self.assertAlmostEqual(float(r30["excess_30d_pct"]), 8.0)
        self.assertAlmostEqual(float(r30["brier_30d"]), 0.09)
        self.assertIs(r30["drawdown_avoided_30d"], True)

        r90 = db.update_debate_outcome_horizon(
            did,
            90,
            price=125.0,
            bench_price=540.0,
            return_pct=25.0,
            excess_pct=17.0,
            brier_score=0.04,
            drawdown_avoided=False,
            db_url=TEST_DB_URL,
        )
        self.assertIsNotNone(r90)
        assert r90 is not None
        self.assertAlmostEqual(float(r90["price_90d"]), 125.0)
        self.assertAlmostEqual(float(r90["return_90d_pct"]), 25.0)
        self.assertIs(r90["drawdown_avoided_90d"], False)

        r180 = db.update_debate_outcome_horizon(
            did,
            180,
            price=140.0,
            bench_price=None,
            return_pct=40.0,
            excess_pct=None,
            brier_score=0.01,
            drawdown_avoided=True,
            db_url=TEST_DB_URL,
        )
        self.assertIsNotNone(r180)
        assert r180 is not None
        self.assertAlmostEqual(float(r180["price_180d"]), 140.0)
        self.assertIsNone(r180["bench_180d"])
        self.assertAlmostEqual(float(r180["return_180d_pct"]), 40.0)
        self.assertIsNone(r180["excess_180d_pct"])
        self.assertAlmostEqual(float(r180["brier_180d"]), 0.01)

    def test_annotate_debate_outcome_bounds_and_autosync(self) -> None:
        # Missing debate raises ValueError
        with self.assertRaises(ValueError):
            db.annotate_debate_outcome(999999, 4, "not found", db_url=TEST_DB_URL)

        # Bounds validation 1..5
        with self.assertRaises(ValueError):
            db.annotate_debate_outcome(1, 0, "too low", db_url=TEST_DB_URL)
        with self.assertRaises(ValueError):
            db.annotate_debate_outcome(1, 6, "too high", db_url=TEST_DB_URL)
        with self.assertRaises(ValueError):
            db.annotate_debate_outcome(1, True, "bool", db_url=TEST_DB_URL)  # type: ignore[arg-type]

        # Debate without entry_price cannot be synced
        no_price = db.save_debate("eth", "manual", verdict="Hold", db_url=TEST_DB_URL)
        with self.assertRaises(ValueError):
            db.annotate_debate_outcome(int(no_price["id"]), 3, "no entry price", db_url=TEST_DB_URL)

        # Debate with entry_price auto-syncs on annotate even before explicit sync
        eligible = db.save_debate(
            "btc",
            "adversarial",
            verdict="Accumulate",
            entry_price=88000.0,
            benchmark_symbol="BTC",
            db_url=TEST_DB_URL,
        )
        annotated = db.annotate_debate_outcome(
            int(eligible["id"]),
            5,
            "Strong catalyst & risk framing",
            db_url=TEST_DB_URL,
        )
        self.assertEqual(annotated["debate_id"], eligible["id"])
        self.assertEqual(annotated["human_score"], 5)
        self.assertEqual(annotated["human_note"], "Strong catalyst & risk framing")
        self.assertIsNotNone(annotated["annotated_at"])
        self.assertIsNotNone(annotated["updated_at"])

        # Persisted in list_debate_outcomes
        rows = db.list_debate_outcomes(asset_id="btc", db_url=TEST_DB_URL)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["human_score"], 5)
        self.assertEqual(rows[0]["human_note"], "Strong catalyst & risk framing")

    def test_save_and_list_eval_runs(self) -> None:
        r1 = db.save_eval_run(
            suite="smoke",
            mode="replay",
            cases_total=10,
            cases_passed=9,
            faithfulness_pct=92.5,
            adherence_pct=95.0,
            privacy_pass_pct=100.0,
            ic_rubric_avg=4.2,
            ab_win_rate_pct=70.0,
            model="gemini-2.5-pro",
            summary_json={"failed_ids": ["case-7"], "latency_ms": 420},
            db_url=TEST_DB_URL,
        )
        self.assertEqual(r1["suite"], "smoke")
        self.assertEqual(r1["mode"], "replay")
        self.assertEqual(r1["model"], "gemini-2.5-pro")
        self.assertEqual(r1["cases_total"], 10)
        self.assertEqual(r1["cases_passed"], 9)
        self.assertAlmostEqual(float(r1["faithfulness_pct"]), 92.5)
        self.assertAlmostEqual(float(r1["adherence_pct"]), 95.0)
        self.assertAlmostEqual(float(r1["privacy_pass_pct"]), 100.0)
        self.assertAlmostEqual(float(r1["ic_rubric_avg"]), 4.2)
        self.assertAlmostEqual(float(r1["ab_win_rate_pct"]), 70.0)
        self.assertEqual(r1["summary_json"], {"failed_ids": ["case-7"], "latency_ms": 420})

        r2 = db.save_eval_run(
            suite="ic_full",
            mode="live",
            cases_total=25,
            cases_passed=24,
            db_url=TEST_DB_URL,
        )
        self.assertEqual(r2["suite"], "ic_full")
        self.assertEqual(r2["summary_json"], {})
        self.assertIsNone(r2["model"])

        all_runs = db.list_eval_runs(db_url=TEST_DB_URL)
        self.assertEqual(len(all_runs), 2)
        self.assertEqual(all_runs[0]["id"], r2["id"])
        self.assertEqual(all_runs[1]["id"], r1["id"])

        smoke_runs = db.list_eval_runs(suite="smoke", db_url=TEST_DB_URL)
        self.assertEqual(len(smoke_runs), 1)
        self.assertEqual(smoke_runs[0]["id"], r1["id"])

        limited = db.list_eval_runs(limit=1, db_url=TEST_DB_URL)
        self.assertEqual(len(limited), 1)
        self.assertEqual(limited[0]["id"], r2["id"])


if __name__ == "__main__":
    unittest.main()
