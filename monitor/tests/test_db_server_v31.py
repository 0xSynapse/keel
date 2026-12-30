"""Tests for Keel v3.1.0 server tables, research cache, A2A tasks, and eval telemetry."""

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

TEST_DB_NAME = f"keel_v31_db_test_{os.getpid()}"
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


class TestDbServerV31(unittest.TestCase):
    """Integration tests for v3.1.0 server schema and telemetry helpers."""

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
            TRUNCATE TABLE research_cache, agent_tasks, debates, llm_audit_log
            RESTART IDENTITY;
            """,
            db_url=TEST_DB_URL,
            script=True,
        )

    def test_003_migration_idempotency_and_db_status(self) -> None:
        # Verify initialized is False when server tables are absent
        pre_db = f"{TEST_DB_NAME}_pre"
        try:
            _recreate_db(pre_db)
            pre_url = f"postgresql:///{pre_db}"
            db._run_psql(
                f"BEGIN;\n{db.MIGRATION_001_SQL}\n{db.MIGRATION_002_SQL}\nCOMMIT;",
                db_url=pre_url,
                script=True,
            )
            pre_status = db.db_status(db_url=pre_url)
            self.assertFalse(pre_status["initialized"])
            self.assertEqual(pre_status["server_tables"], {})
        finally:
            _drop_db(pre_db)

        mig1 = db.migrate_db(db_url=TEST_DB_URL)
        self.assertEqual(
            mig1["applied"],
            ["001_initial_schema", "002_v3_foundation", "003_agent_server"],
        )
        self.assertEqual(mig1["newly_applied"], [])
        self.assertEqual(mig1["current_version"], "003_agent_server")

        mig2 = db.migrate_db(db_url=TEST_DB_URL)
        self.assertEqual(mig2["newly_applied"], [])

        status = db.db_status(db_url=TEST_DB_URL)
        self.assertTrue(status["connected"])
        self.assertTrue(status["initialized"])
        self.assertEqual(status["schema_version"], "003_agent_server")
        self.assertEqual(status["migrations"], 3)
        self.assertEqual(
            status["applied_migrations"],
            ["001_initial_schema", "002_v3_foundation", "003_agent_server"],
        )
        self.assertEqual(set(status["server_tables"].keys()), {"research_cache", "agent_tasks"})
        self.assertEqual(status["server_tables"]["research_cache"], 0)
        self.assertEqual(status["server_tables"]["agent_tasks"], 0)
        self.assertIn("books", status)
        self.assertIn("tables", status)
        self.assertIn("v3_tables", status)

    def test_research_cache_ttl_and_purge(self) -> None:
        self.assertIsNone(db.get_cached_research("spot:btc", db_url=TEST_DB_URL))

        payload = {"price": 95000.5, "currency": "USD", "sources": ["coingecko"]}
        saved = db.set_cached_research(
            "spot:btc",
            "fetch_spot",
            payload,
            ttl_seconds=300,
            db_url=TEST_DB_URL,
        )
        self.assertEqual(saved["cache_key"], "spot:btc")
        self.assertEqual(saved["tool_name"], "fetch_spot")
        self.assertEqual(saved["payload"], payload)

        hit = db.get_cached_research("spot:btc", db_url=TEST_DB_URL)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit["tool_name"], "fetch_spot")
        self.assertEqual(hit["payload"], payload)
        self.assertIn("created_at", hit)
        self.assertIn("expires_at", hit)

        # Upsert updates payload and TTL
        updated_payload = [{"price": 96000.0}]
        db.set_cached_research("spot:btc", "fetch_spot_v2", updated_payload, ttl_seconds=60, db_url=TEST_DB_URL)
        hit2 = db.get_cached_research("spot:btc", db_url=TEST_DB_URL)
        self.assertIsNotNone(hit2)
        assert hit2 is not None
        self.assertEqual(hit2["tool_name"], "fetch_spot_v2")
        self.assertEqual(hit2["payload"], updated_payload)

        # Expired entry misses get_cached_research and is deleted by purge_expired_cache
        db.set_cached_research("spot:expired", "fetch_spot", {"price": 1.0}, ttl_seconds=-5, db_url=TEST_DB_URL)
        self.assertIsNone(db.get_cached_research("spot:expired", db_url=TEST_DB_URL))

        deleted = db.purge_expired_cache(db_url=TEST_DB_URL)
        self.assertEqual(deleted, 1)
        self.assertEqual(db.purge_expired_cache(db_url=TEST_DB_URL), 0)
        # Non-expired entry remains intact
        self.assertIsNotNone(db.get_cached_research("spot:btc", db_url=TEST_DB_URL))

    def test_agent_task_lifecycle_and_json_roundtrip(self) -> None:
        self.assertIsNone(db.get_agent_task("missing-task", db_url=TEST_DB_URL))
        self.assertIsNone(db.update_agent_task("missing-task", "working", db_url=TEST_DB_URL))

        req = {"asset_id": "nvda", "focus": "datacenter margins", "depth": 2}
        created = db.create_agent_task(
            "task-001",
            "adversarial_debate",
            "analyst",
            req,
            db_url=TEST_DB_URL,
        )
        self.assertEqual(created["task_id"], "task-001")
        self.assertEqual(created["skill"], "adversarial_debate")
        self.assertEqual(created["actor_role"], "analyst")
        self.assertEqual(created["status"], "submitted")
        self.assertEqual(created["request_json"], req)
        self.assertIsNone(created["result_json"])
        self.assertIsNone(created["error"])

        working = db.update_agent_task("task-001", "working", db_url=TEST_DB_URL)
        self.assertIsNotNone(working)
        assert working is not None
        self.assertEqual(working["status"], "working")

        res_payload = {"verdict": "Hold", "confidence_pct": 64, "tags": ["ai", "semis"]}
        completed = db.update_agent_task(
            "task-001",
            "completed",
            result_json=res_payload,
            db_url=TEST_DB_URL,
        )
        self.assertIsNotNone(completed)
        assert completed is not None
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["result_json"], res_payload)
        self.assertIsNone(completed["error"])

        fetched = db.get_agent_task("task-001", db_url=TEST_DB_URL)
        self.assertIsNotNone(fetched)
        assert fetched is not None
        self.assertEqual(fetched["status"], "completed")
        self.assertEqual(fetched["request_json"], req)
        self.assertEqual(fetched["result_json"], res_payload)

        failed = db.update_agent_task(
            "task-001",
            "failed",
            result_json=None,
            error="upstream timeout",
            db_url=TEST_DB_URL,
        )
        self.assertIsNotNone(failed)
        assert failed is not None
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"], "upstream timeout")
        self.assertIsNone(failed["result_json"])

    def test_save_debate_with_eval_telemetry(self) -> None:
        # Backwards-compatible call without telemetry args
        legacy = db.save_debate("btc", "manual", verdict="Accumulate", db_url=TEST_DB_URL)
        self.assertIsNone(legacy["entry_price"])
        self.assertIsNone(legacy["entry_currency"])
        self.assertIsNone(legacy["benchmark_symbol"])
        self.assertIsNone(legacy["benchmark_entry_price"])
        self.assertIsNone(legacy["macro_regime"])

        # Full eval telemetry call
        saved = db.save_debate(
            "nvda",
            "adversarial",
            focus="Blackwell ramp",
            bull_case="Hyperscaler capex expanding",
            bear_case="Export controls & margin compression",
            verdict="Overweight",
            confidence_pct=72.5,
            context_hash="ctx-hash-1",
            raw_json={"rounds": 3},
            actor_id="agent-server",
            compliance_status="clean",
            entry_price=135.42,
            entry_currency="usd",
            benchmark_symbol="SPY",
            benchmark_entry_price=590.15,
            macro_regime="Neutral",
            db_url=TEST_DB_URL,
        )
        self.assertAlmostEqual(float(saved["entry_price"]), 135.42)
        self.assertEqual(saved["entry_currency"], "USD")
        self.assertEqual(saved["benchmark_symbol"], "SPY")
        self.assertAlmostEqual(float(saved["benchmark_entry_price"]), 590.15)
        self.assertEqual(saved["macro_regime"], "Neutral")

        fetched = db.get_debate(saved["id"], db_url=TEST_DB_URL)
        self.assertIsNotNone(fetched)
        assert fetched is not None
        self.assertAlmostEqual(float(fetched["entry_price"]), 135.42)
        self.assertEqual(fetched["entry_currency"], "USD")
        self.assertEqual(fetched["benchmark_symbol"], "SPY")
        self.assertAlmostEqual(float(fetched["benchmark_entry_price"]), 590.15)
        self.assertEqual(fetched["macro_regime"], "Neutral")

    def test_count_daily_debates(self) -> None:
        self.assertEqual(db.count_daily_debates(db_url=TEST_DB_URL), 0)

        # Counted: clean and redacted server calls today
        db.save_llm_audit_log(dlp_status="clean", status="ok", asset_id="btc", db_url=TEST_DB_URL)
        db.save_llm_audit_log(dlp_status="redacted", status="ok", asset_id="nvda", db_url=TEST_DB_URL)

        # Excluded: dlp_blocked status
        db.save_llm_audit_log(dlp_status="blocked", status="dlp_blocked", asset_id="eth", db_url=TEST_DB_URL)

        # Excluded: manual dlp_status
        db.save_llm_audit_log(dlp_status="manual", status="ok", asset_id="spy", db_url=TEST_DB_URL)

        # Excluded: prior UTC day row
        db._run_psql(
            """
            INSERT INTO llm_audit_log (created_at, dlp_status, status, asset_id)
            VALUES ((NOW() AT TIME ZONE 'UTC' - INTERVAL '1 day') AT TIME ZONE 'UTC', 'clean', 'ok', 'qqq');
            """,
            db_url=TEST_DB_URL,
        )

        self.assertEqual(db.count_daily_debates(db_url=TEST_DB_URL), 2)


if __name__ == "__main__":
    unittest.main()
