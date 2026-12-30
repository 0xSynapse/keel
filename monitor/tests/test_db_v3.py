"""Comprehensive tests for Keel v3.0.0 PostgreSQL migrations, double-entry ledger, and audit helpers."""

from __future__ import annotations

import datetime as dt
import os
import pathlib
import shutil
import subprocess
import sys
import types
import unittest
from unittest import mock

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

from engine import db  # noqa: E402

TEST_DB_NAME = f"keel_v3_db_test_{os.getpid()}"
TEST_DB_URL = f"postgresql:///{TEST_DB_NAME}"
LEGACY_DB_NAME = f"keel_v3_legacy_test_{os.getpid()}"
LEGACY_DB_URL = f"postgresql:///{LEGACY_DB_NAME}"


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
    if psql and _pg_ready():
        subprocess.run(
            [psql, "postgresql:///postgres", "-X", "-c", f"DROP DATABASE IF EXISTS {db_name};"],
            check=False,
            capture_output=True,
            text=True,
        )


class TestDbV3SecurityAndDriver(unittest.TestCase):
    """Unit tests for safe psql credential handling and optional psycopg dispatch."""

    def test_parse_db_url_keeps_triple_slash_for_local_socket(self) -> None:
        _env, redacted, _secrets = db._parse_db_url("postgresql:///keel")
        self.assertEqual(redacted, "postgresql:///keel")

    def test_psql_uses_pgpassword_env_and_redacts_errors(self) -> None:
        secret_url = "postgresql://keel_user:SuperSecret!123@db.internal:5433/keel_prod?sslmode=require"
        fake_ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="1\n", stderr="")

        with mock.patch.dict(os.environ, {"KEEL_PG_DRIVER": "psql"}, clear=False):
            with mock.patch.object(db, "_resolve_psql", return_value="/opt/homebrew/bin/psql"):
                with mock.patch.object(subprocess, "run", return_value=fake_ok) as run_mock:
                    out = db._run_psql("SELECT 1;", db_url=secret_url)

        self.assertEqual(out, "1")
        call_args, call_kwargs = run_mock.call_args
        argv = call_args[0]
        env = call_kwargs["env"]

        self.assertEqual(argv[:6], ["/opt/homebrew/bin/psql", "-X", "-A", "-t", "-q", "-v"])
        self.assertIn("ON_ERROR_STOP=1", argv)
        for token in argv:
            self.assertNotIn("SuperSecret!123", token)
            self.assertNotIn("postgresql://", token)

        self.assertEqual(env["PGHOST"], "db.internal")
        self.assertEqual(env["PGPORT"], "5433")
        self.assertEqual(env["PGDATABASE"], "keel_prod")
        self.assertEqual(env["PGUSER"], "keel_user")
        self.assertEqual(env["PGPASSWORD"], "SuperSecret!123")
        self.assertEqual(env["PGSSLMODE"], "require")

        fake_fail = subprocess.CompletedProcess(
            args=[],
            returncode=2,
            stdout="",
            stderr=f"FATAL: password authentication failed for {secret_url} (SuperSecret!123)",
        )
        with mock.patch.dict(os.environ, {"KEEL_PG_DRIVER": "psql"}, clear=False):
            with mock.patch.object(db, "_resolve_psql", return_value="/opt/homebrew/bin/psql"):
                with mock.patch.object(subprocess, "run", return_value=fake_fail):
                    with self.assertRaises(RuntimeError) as ctx:
                        db._run_psql("SELECT 1;", db_url=secret_url)

        msg = str(ctx.exception)
        self.assertNotIn("SuperSecret!123", msg)
        self.assertIn("***", msg)

    def test_optional_psycopg_driver_selection_and_tx_dispatch(self) -> None:
        with mock.patch.object(db, "psycopg", None):
            with mock.patch.dict(os.environ, {"KEEL_PG_DRIVER": ""}, clear=False):
                self.assertFalse(db._use_psycopg())
            with mock.patch.dict(os.environ, {"KEEL_PG_DRIVER": "psycopg"}, clear=False):
                with self.assertRaises(RuntimeError):
                    db._use_psycopg()

        fake_cur = mock.MagicMock()
        fake_cur.fetchone.return_value = ([{"id": 1}],)
        fake_conn = mock.MagicMock()
        fake_conn.__enter__.return_value = fake_conn
        fake_conn.__exit__.return_value = False
        fake_conn.transaction.return_value.__enter__.return_value = None
        fake_conn.transaction.return_value.__exit__.return_value = False
        fake_conn.execute.return_value = fake_cur

        fake_psycopg = types.SimpleNamespace(connect=mock.MagicMock(return_value=fake_conn))
        with mock.patch.object(db, "psycopg", fake_psycopg):
            with mock.patch.dict(os.environ, {"KEEL_PG_DRIVER": "psycopg"}, clear=False):
                rows = db.query_json(
                    "SELECT 1 AS id",
                    db_url="postgresql://alice:pw123@localhost:5432/keel",
                )
        self.assertEqual(rows, [{"id": 1}])
        fake_psycopg.connect.assert_called_once_with(
            host="localhost",
            port=5432,
            dbname="keel",
            user="alice",
            password="pw123",
        )


class TestDbV3Integration(unittest.TestCase):
    """Integration tests against disposable local PostgreSQL databases."""

    @classmethod
    def setUpClass(cls) -> None:
        if not _pg_ready():
            raise unittest.SkipTest("PostgreSQL server or psql CLI not available")
        _recreate_db(TEST_DB_NAME)
        db.init_db(db_url=TEST_DB_URL)

    @classmethod
    def tearDownClass(cls) -> None:
        _drop_db(TEST_DB_NAME)
        _drop_db(LEGACY_DB_NAME)

    def setUp(self) -> None:
        db._run_psql(
            """
            TRUNCATE TABLE positions, trades, thesis_notes, macro_snapshots,
                           metric_history, debates, fx_rates, audit_events, llm_audit_log
            RESTART IDENTITY CASCADE;
            DELETE FROM books WHERE book_id <> 'default';
            """,
            db_url=TEST_DB_URL,
            script=True,
        )

    def test_v2_to_v3_migration_preserves_rows_and_upgrades_pk_idempotently(self) -> None:
        _recreate_db(LEGACY_DB_NAME)
        # Seed legacy v2 schema without schema_migrations or v3 columns
        db._run_psql(f"BEGIN;\n{db.MIGRATION_001_SQL}\nCOMMIT;", db_url=LEGACY_DB_URL, script=True)
        db._run_psql(
            """
            BEGIN;
            INSERT INTO positions (asset_id, qty, avg_cost, currency, tier, target_weight_pct)
            VALUES ('btc', 0.5, 50000, 'USD', 'core', 40.0);
            INSERT INTO trades (asset_id, side, qty, price, currency, fee, note)
            VALUES ('btc', 'buy', 0.5, 50000, 'USD', 0, 'legacy trade');
            INSERT INTO thesis_notes (asset_id, kind, summary, invalidation, status)
            VALUES ('btc', 'thesis', 'Digital gold', 'Protocol failure', 'active');
            INSERT INTO debates (asset_id, mode, verdict)
            VALUES ('btc', 'manual', 'Accumulate');
            COMMIT;
            """,
            db_url=LEGACY_DB_URL,
            script=True,
        )

        # Confirm single-column PK before migration
        pk_before = db.query_json(
            """
            SELECT array_agg(a.attname::text ORDER BY k.ord) AS cols
            FROM pg_constraint c
            CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
            JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
            WHERE c.conrelid = 'positions'::regclass AND c.contype = 'p'
            GROUP BY c.conname
            """,
            db_url=LEGACY_DB_URL,
        )
        self.assertEqual(pk_before[0]["cols"], ["asset_id"])

        mig1 = db.migrate_db(db_url=LEGACY_DB_URL)
        self.assertIn("001_initial_schema", mig1["applied"])
        self.assertIn("002_v3_foundation", mig1["applied"])
        self.assertIn("001_initial_schema", mig1["newly_applied"])
        self.assertIn("002_v3_foundation", mig1["newly_applied"])
        self.assertEqual(mig1["pending"], 0)

        # Idempotent re-run
        mig2 = db.migrate_db(db_url=LEGACY_DB_URL)
        self.assertEqual(mig2["newly_applied"], [])
        self.assertEqual(mig2["applied"], mig1["applied"])

        # PK upgraded to (book_id, asset_id)
        pk_after = db.query_json(
            """
            SELECT array_agg(a.attname::text ORDER BY k.ord) AS cols
            FROM pg_constraint c
            CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
            JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
            WHERE c.conrelid = 'positions'::regclass AND c.contype = 'p'
            GROUP BY c.conname
            """,
            db_url=LEGACY_DB_URL,
        )
        self.assertEqual(pk_after[0]["cols"], ["book_id", "asset_id"])

        # Legacy data preserved under book_id='default'
        pos = db.list_positions(book_id="default", db_url=LEGACY_DB_URL)
        self.assertEqual(len(pos), 1)
        self.assertEqual(pos[0]["asset_id"], "btc")
        self.assertEqual(pos[0]["book_id"], "default")
        self.assertAlmostEqual(float(pos[0]["qty"]), 0.5)

        trades = db.list_trades(book_id="default", db_url=LEGACY_DB_URL)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["note"], "legacy trade")

        status = db.db_status(db_url=LEGACY_DB_URL)
        self.assertTrue(status["initialized"])
        self.assertIn(status["schema_version"], mig1["applied"])
        self.assertGreaterEqual(status["migrations"], 2)
        self.assertEqual(status["books"], 1)
        _drop_db(LEGACY_DB_NAME)

    def test_double_entry_usd_hkd_overdraft_strict_cash_and_no_settle(self) -> None:
        # 1. USD deposit & buy/sell double-entry
        dep_usd = db.record_trade(None, "deposit", 10000.0, actor_id="alice", db_url=TEST_DB_URL)
        self.assertEqual(dep_usd["position"]["asset_id"], "cash")
        self.assertAlmostEqual(dep_usd["cash_balance"], 10000.0)
        self.assertFalse(dep_usd["margin_warning"])

        b_nvda = db.record_trade(
            "NVDA",
            "buy",
            quantity=2.0,
            price=1000.0,
            fee=10.0,
            actor_id="alice",
            db_url=TEST_DB_URL,
        )
        # Cash = 10000 - (2 * 1000 + 10) = 7990
        self.assertAlmostEqual(float(b_nvda["position"]["qty"]), 2.0)
        self.assertAlmostEqual(float(b_nvda["position"]["avg_cost"]), 1005.0)
        self.assertAlmostEqual(b_nvda["cash_balance"], 7990.0)
        self.assertEqual(b_nvda["cash_position"]["asset_id"], "cash")
        self.assertFalse(b_nvda["margin_warning"])

        s_nvda = db.record_trade(
            "NVDA",
            "sell",
            1.0,
            price=1500.0,
            fee=5.0,
            fx_rate_to_base=1.0,
            actor_id="alice",
            db_url=TEST_DB_URL,
        )
        # Cash = 7990 + (1500 - 5) = 9485; realized = (1500 - 1005) - 5 = 490
        self.assertAlmostEqual(s_nvda["cash_balance"], 9485.0)
        self.assertAlmostEqual(s_nvda["realized_pnl_local"], 490.0)
        self.assertAlmostEqual(s_nvda["realized_pnl_base"], 490.0)

        # 2. strict_cash=True rolls back atomically on overdraft
        with self.assertRaises(ValueError) as strict_ctx:
            db.record_trade(
                "NVDA",
                "buy",
                10.0,
                price=2000.0,
                strict_cash=True,
                actor_id="alice",
                db_url=TEST_DB_URL,
            )
        self.assertIn("Insufficient cash", str(strict_ctx.exception))
        # Verify rollback left nvda=1, cash=9485, trades count=3
        pos_map = {p["asset_id"]: p for p in db.list_positions(db_url=TEST_DB_URL)}
        self.assertAlmostEqual(float(pos_map["nvda"]["qty"]), 1.0)
        self.assertAlmostEqual(float(pos_map["cash"]["qty"]), 9485.0)
        self.assertEqual(len(db.list_trades(db_url=TEST_DB_URL)), 3)

        # 3. settle_cash=False leaves cash untouched
        no_settle = db.record_trade(
            "NVDA",
            "buy",
            1.0,
            price=1200.0,
            settle_cash=False,
            actor_id="alice",
            db_url=TEST_DB_URL,
        )
        self.assertIsNone(no_settle["cash_position"])
        self.assertIsNone(no_settle["cash_balance"])
        self.assertFalse(no_settle["margin_warning"])
        pos_map = {p["asset_id"]: p for p in db.list_positions(db_url=TEST_DB_URL)}
        self.assertAlmostEqual(float(pos_map["nvda"]["qty"]), 2.0)
        self.assertAlmostEqual(float(pos_map["cash"]["qty"]), 9485.0)

        # 4. Non-USD (HKD) settles into cash:hkd and emits margin_warning on overdraft
        dep_hkd = db.record_trade(None, "deposit", 10000.0, currency="HKD", db_url=TEST_DB_URL)
        self.assertEqual(dep_hkd["position"]["asset_id"], "cash:hkd")
        self.assertEqual(dep_hkd["position"]["tier"], "cash")

        b_tencent = db.record_trade(
            "0700.hk",
            "buy",
            100.0,
            price=350.0,
            currency="HKD",
            fee=50.0,
            fx_rate_to_base=0.128,
            db_url=TEST_DB_URL,
        )
        self.assertEqual(b_tencent["cash_position"]["asset_id"], "cash:hkd")
        self.assertAlmostEqual(b_tencent["cash_balance"], -25050.0)
        self.assertTrue(b_tencent["margin_warning"])

        # Audit events logged inside transaction
        events = db.list_audit_events(action="record_trade", book_id="default", db_url=TEST_DB_URL)
        self.assertEqual(len(events), 6)

    def test_multibook_isolation(self) -> None:
        book = db.ensure_book("family", name="Family Office", base_currency="USD", db_url=TEST_DB_URL)
        self.assertEqual(book["book_id"], "family")
        self.assertEqual(book["name"], "Family Office")

        db.record_trade(None, "deposit", 5000.0, book_id="default", db_url=TEST_DB_URL)
        db.record_trade("BTC", "buy", 0.05, price=60000.0, book_id="default", db_url=TEST_DB_URL)

        db.record_trade(None, "deposit", 20000.0, book_id="family", db_url=TEST_DB_URL)
        db.record_trade("BTC", "buy", 0.2, price=55000.0, book_id="family", db_url=TEST_DB_URL)

        def_pos = {p["asset_id"]: p for p in db.list_positions(book_id="default", db_url=TEST_DB_URL)}
        fam_pos = {p["asset_id"]: p for p in db.list_positions(book_id="family", db_url=TEST_DB_URL)}
        self.assertAlmostEqual(float(def_pos["btc"]["qty"]), 0.05)
        self.assertAlmostEqual(float(def_pos["cash"]["qty"]), 2000.0)
        self.assertAlmostEqual(float(fam_pos["btc"]["qty"]), 0.2)
        self.assertAlmostEqual(float(fam_pos["cash"]["qty"]), 9000.0)

        db.set_thesis("btc", "Default thesis", "Drop", book_id="default", db_url=TEST_DB_URL)
        db.set_thesis("btc", "Family thesis", "Yield drop", book_id="family", db_url=TEST_DB_URL)
        self.assertEqual(
            db.get_thesis_and_notes("btc", book_id="default", db_url=TEST_DB_URL)["active_thesis"]["summary"],
            "Default thesis",
        )
        self.assertEqual(
            db.get_thesis_and_notes("btc", book_id="family", db_url=TEST_DB_URL)["active_thesis"]["summary"],
            "Family thesis",
        )

        d_fam = db.save_debate("btc", "adversarial", verdict="Family Hold", book_id="family", db_url=TEST_DB_URL)
        self.assertEqual(len(db.list_debates(book_id="default", db_url=TEST_DB_URL)), 0)
        self.assertEqual(len(db.list_debates(book_id="family", db_url=TEST_DB_URL)), 1)
        self.assertIsNone(db.get_debate(d_fam["id"], book_id="default", db_url=TEST_DB_URL))
        self.assertIsNotNone(db.get_debate(d_fam["id"], book_id="family", db_url=TEST_DB_URL))

    def test_rebuild_ledger_recomputes_balances_and_preserves_metadata(self) -> None:
        t0 = "2026-01-01T10:00:00+00:00"
        t1 = "2026-01-02T10:00:00+00:00"
        t2 = "2026-01-03T10:00:00+00:00"
        t3 = "2026-01-04T10:00:00+00:00"

        db.record_trade(None, "deposit", 10000.0, executed_at=t0, db_url=TEST_DB_URL)
        db.record_trade("NVDA", "buy", 10.0, price=100.0, fee=10.0, executed_at=t1, db_url=TEST_DB_URL)
        # avg_cost = 101.0, cash = 8990.0
        db.record_trade(
            "NVDA",
            "sell",
            4.0,
            price=150.0,
            fee=6.0,
            fx_rate_to_base=1.0,
            executed_at=t2,
            db_url=TEST_DB_URL,
        )
        # remaining qty = 6, avg_cost = 101.0, realized = (150-101)*4 - 6 = 190, cash = 8990 + 594 = 9584
        db.record_trade(
            "NVDA",
            "buy",
            2.0,
            price=200.0,
            fee=0.0,
            settle_cash=False,
            executed_at=t3,
            db_url=TEST_DB_URL,
        )
        # qty = 8, avg_cost = (6*101 + 2*200)/8 = 125.75, cash stays 9584

        db.set_position_meta(
            "nvda",
            tier="satellite",
            target_weight_pct=20.0,
            bucket="ai-compute",
            sector="Semiconductors",
            notes="Long GPU cycle",
            meta={"cik": "0001045810"},
            db_url=TEST_DB_URL,
        )
        db.set_position_meta(
            "eth",
            tier="core",
            target_weight_pct=15.0,
            sector="Crypto",
            db_url=TEST_DB_URL,
        )

        # Corrupt positions & trade realized PnL columns
        db._run_psql(
            """
            BEGIN;
            UPDATE positions SET qty = 999, avg_cost = 1 WHERE book_id = 'default' AND asset_id = 'nvda';
            DELETE FROM positions WHERE book_id = 'default' AND asset_id = 'cash';
            UPDATE trades SET realized_pnl_local = NULL, realized_pnl_base = NULL WHERE book_id = 'default';
            COMMIT;
            """,
            db_url=TEST_DB_URL,
            script=True,
        )

        replay = db.rebuild_ledger(book_id="default", actor_id="reconciler", db_url=TEST_DB_URL)
        self.assertEqual(replay["book_id"], "default")
        self.assertEqual(replay["trades_replayed"], 4)
        self.assertFalse(replay["margin_warning"])

        pos_map = {p["asset_id"]: p for p in db.list_positions(include_zero=True, book_id="default", db_url=TEST_DB_URL)}
        self.assertAlmostEqual(float(pos_map["nvda"]["qty"]), 8.0)
        self.assertAlmostEqual(float(pos_map["nvda"]["avg_cost"]), 125.75)
        self.assertAlmostEqual(float(pos_map["cash"]["qty"]), 9584.0)
        self.assertEqual(pos_map["nvda"]["bucket"], "ai-compute")
        self.assertEqual(pos_map["nvda"]["sector"], "Semiconductors")
        self.assertEqual(pos_map["nvda"]["notes"], "Long GPU cycle")
        self.assertEqual(pos_map["nvda"]["meta"], {"cik": "0001045810"})
        self.assertAlmostEqual(float(pos_map["nvda"]["target_weight_pct"]), 20.0)
        # 0-qty target position preserved
        self.assertIn("eth", pos_map)
        self.assertAlmostEqual(float(pos_map["eth"]["target_weight_pct"]), 15.0)

        sell_trades = [t for t in db.list_trades(asset_id="nvda", db_url=TEST_DB_URL) if t["side"] == "sell"]
        self.assertAlmostEqual(float(sell_trades[0]["realized_pnl_local"]), 190.0)
        self.assertAlmostEqual(float(sell_trades[0]["realized_pnl_base"]), 190.0)

        rebuilds = db.list_audit_events(action="rebuild_ledger", book_id="default", db_url=TEST_DB_URL)
        self.assertEqual(len(rebuilds), 1)
        self.assertEqual(rebuilds[0]["actor_id"], "reconciler")

        # strict_cash=True rollback on overdraft replay leaves positions untouched
        db.record_trade("NVDA", "buy", 100.0, price=200.0, settle_cash=True, db_url=TEST_DB_URL)
        with self.assertRaises(ValueError):
            db.rebuild_ledger(book_id="default", strict_cash=True, db_url=TEST_DB_URL)
        after_fail = {p["asset_id"]: p for p in db.list_positions(book_id="default", db_url=TEST_DB_URL)}
        self.assertAlmostEqual(float(after_fail["nvda"]["qty"]), 108.0)

    def test_fx_rates_and_audit_logs(self) -> None:
        n = db.upsert_fx_rates(
            [
                {
                    "quote_date": "2026-01-01",
                    "base_currency": "USD",
                    "quote_currency": "HKD",
                    "rate_to_base": 0.1280,
                    "source": "yahoo",
                },
                {
                    "quote_date": "2026-01-02",
                    "base_currency": "USD",
                    "quote_currency": "hkd",
                    "rate_to_base": 0.1285,
                    "source": "yahoo",
                },
                {
                    "quote_date": "2026-01-02",
                    "base_currency": "USD",
                    "quote_currency": "GBP",
                    "rate_to_base": 1.27,
                    "source": "ecb",
                },
            ],
            db_url=TEST_DB_URL,
        )
        self.assertEqual(n, 3)

        latest = db.get_latest_fx_rates("USD", db_url=TEST_DB_URL)
        self.assertEqual(set(latest.keys()), {"HKD", "GBP"})
        self.assertAlmostEqual(float(latest["HKD"]["rate_to_base"]), 0.1285)
        self.assertAlmostEqual(float(latest["GBP"]["rate_to_base"]), 1.27)

        ev_id = db.record_audit_event(
            action="manual_check",
            entity_type="portfolio",
            entity_id="default",
            payload={"ok": True},
            actor_id="auditor",
            db_url=TEST_DB_URL,
        )
        self.assertGreater(ev_id, 0)
        evs = db.list_audit_events(action="manual_check", book_id="default", db_url=TEST_DB_URL)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["actor_id"], "auditor")
        self.assertEqual(evs[0]["payload"], {"ok": True})

        llm_id = db.save_llm_audit_log(
            book_id="default",
            actor_id="alice",
            asset_id="BTC",
            provider="openai",
            model="gpt-5",
            endpoint="https://api.openai.com/v1/responses",
            prompt_sha256="aaa111",
            response_sha256="bbb222",
            dlp_status="redacted",
            dlp_findings=[{"rule": "qty_leak", "count": 1}],
            status="ok",
            meta={"latency_ms": 420},
            db_url=TEST_DB_URL,
        )
        self.assertGreater(llm_id, 0)
        logs = db.list_llm_audit_logs(asset_id="btc", dlp_status="redacted", db_url=TEST_DB_URL)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["provider"], "openai")
        self.assertEqual(logs[0]["dlp_findings"], [{"rule": "qty_leak", "count": 1}])


if __name__ == "__main__":
    unittest.main()
