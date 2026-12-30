"""Comprehensive tests for Keel v3.1.0 Agent Server protocols (REST, MCP, A2A, Auth, Rate Limiting)."""

from __future__ import annotations

import builtins
import datetime as dt
import hashlib
import json
import os
import pathlib
import sys
import types
import unittest
from unittest import mock

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

from server import (  # noqa: E402
    AgentTaskStore,
    AuthConfig,
    AuthContext,
    DailyBudgetTracker,
    RateLimiter,
    SlidingWindowRateLimiter,
    authenticate_headers,
    build_agent_card,
    create_app,
    handle_a2a_jsonrpc,
    handle_mcp_request,
    resolve_a2a_invocation,
    run_server,
    stream_a2a_send_subscribe,
)
from service import TOOL_SPECS, TOOL_SPECS_BY_NAME  # noqa: E402
from service.facade import _validate_tool_arguments  # noqa: E402

try:
    from engine.config import KEEL_VERSION as _EXPECTED_VERSION  # noqa: E402
except Exception:
    _EXPECTED_VERSION = "3.2.0"

try:
    from fastapi.testclient import TestClient  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional [server] extra
    TestClient = None  # type: ignore[assignment]


class FakeKeelService:
    """In-memory service implementing the exact KeelService contract for protocol tests."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict, bool]] = []

    def list_tools_for_role(self, role: str, private_api_enabled: bool = False) -> list[dict]:
        allow_private = role == "owner" and private_api_enabled
        return [
            dict(spec)
            for spec in TOOL_SPECS
            if spec["tier"] == "public" or allow_private
        ]

    def dispatch_tool(
        self,
        role: str,
        tool_name: str,
        arguments: dict | None = None,
        *,
        private_api_enabled: bool = False,
        progress_cb=None,
    ) -> dict:
        spec = TOOL_SPECS_BY_NAME.get(tool_name)
        if spec is None:
            raise ValueError(f"Unknown tool: {tool_name}")
        if spec["tier"] == "private" and not (role == "owner" and private_api_enabled):
            raise PermissionError(f"Tool {tool_name} requires owner role with private API enabled")

        args = _validate_tool_arguments(spec, arguments)
        self.calls.append((role, tool_name, args, private_api_enabled))

        if progress_cb is not None and tool_name == "red_team_thesis":
            progress_cb({"stage": "bull_case", "message": "Drafting bull case"})
            progress_cb({"stage": "bear_case", "message": "Drafting bear case"})

        return {
            "ok": True,
            "summary": f"{tool_name} completed for {args or 'default'}",
            "data": {"tool": tool_name, "arguments": args, "role": role},
            "meta": {"version": "3.1.0"},
        }


class TestAuthAndRateLimits(unittest.TestCase):
    """Part A: Pure stdlib auth, constant-time checks, key redaction, and rate limiting."""

    def test_auth_config_from_env_and_roles(self) -> None:
        env = {
            "KEEL_PUBLIC_API_KEYS": " pub-1 , pub-2 , ",
            "KEEL_OWNER_API_KEYS": "own-secret-1",
            "KEEL_ENABLE_PRIVATE_API": "false",
            "KEEL_RATE_LIMIT_RPM": "30",
            "KEEL_DEBATE_RATE_LIMIT_RPH": "5",
            "KEEL_DAILY_DEBATE_CAP": "25",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            cfg = AuthConfig.from_env()

        self.assertEqual(cfg.public_keys, ("pub-1", "pub-2"))
        self.assertEqual(cfg.owner_keys, ("own-secret-1",))
        self.assertFalse(cfg.private_api_enabled)
        self.assertEqual(cfg.rate_limit_rpm, 30)
        self.assertEqual(cfg.debate_rate_limit_rph, 5)
        self.assertEqual(cfg.daily_debate_cap, 25)

        anon = authenticate_headers({}, cfg)
        self.assertEqual(anon.role, "anonymous")
        self.assertEqual(anon.key_id, "anon")
        self.assertFalse(anon.invalid)
        self.assertFalse(anon.is_authenticated)

        res_ctx = authenticate_headers({"Authorization": "Bearer pub-2"}, cfg)
        self.assertEqual(res_ctx.role, "research")
        self.assertEqual(res_ctx.key_id, hashlib.sha256(b"pub-2").hexdigest()[:12])
        self.assertFalse(res_ctx.private_api_enabled)
        self.assertFalse(res_ctx.invalid)
        self.assertNotIn("pub-2", repr(res_ctx))

        own_ctx = authenticate_headers({"X-API-Key": "own-secret-1"}, cfg)
        self.assertEqual(own_ctx.role, "owner")
        self.assertEqual(own_ctx.key_id, hashlib.sha256(b"own-secret-1").hexdigest()[:12])
        self.assertFalse(own_ctx.private_api_enabled)
        self.assertFalse(own_ctx.invalid)
        self.assertNotIn("own-secret-1", repr(own_ctx))

        bad_ctx = authenticate_headers({"Authorization": "Bearer wrong-key"}, cfg)
        self.assertEqual(bad_ctx.role, "anonymous")
        self.assertTrue(bad_ctx.invalid)

        bad_scheme = authenticate_headers({"Authorization": "Basic dXNlcjpwYXNz"}, cfg)
        self.assertTrue(bad_scheme.invalid)

    def test_private_api_enabled_flag_parsing(self) -> None:
        for raw, expected in [("1", True), ("true", True), ("YES", True), ("0", False), ("false", False), ("", False)]:
            with mock.patch.dict(os.environ, {"KEEL_ENABLE_PRIVATE_API": raw}, clear=False):
                self.assertEqual(AuthConfig.from_env().private_api_enabled, expected)

    def test_sliding_window_and_daily_debate_cap(self) -> None:
        cfg = AuthConfig(rate_limit_rpm=2, debate_rate_limit_rph=2, daily_debate_cap=3)
        limiter = RateLimiter(cfg)

        self.assertTrue(limiter.check_request_limit("k1", now=100.0))
        self.assertTrue(limiter.check_request_limit("k1", now=110.0))
        self.assertFalse(limiter.check_request_limit("k1", now=120.0))
        # Outside 60s window
        self.assertTrue(limiter.check_request_limit("k1", now=161.0))

        # Per-key RPH limit = 2, global daily cap = 3 across keys
        day = dt.datetime(2026, 12, 29, 12, 0, tzinfo=dt.timezone.utc)
        fake_db = types.SimpleNamespace(count_daily_debates=mock.MagicMock(return_value=0))
        with mock.patch("server.auth._load_db_module", return_value=fake_db):
            self.assertTrue(limiter.check_debate_limit("k1", now=1000.0, utc_now=day))
            self.assertTrue(limiter.check_debate_limit("k1", now=1010.0, utc_now=day))
            self.assertFalse(limiter.check_debate_limit("k1", now=1020.0, utc_now=day))
            # Different key uses 3rd daily slot, 4th rejected by daily cap
            self.assertTrue(limiter.check_debate_limit("k2", now=1030.0, utc_now=day))
            self.assertFalse(limiter.check_debate_limit("k2", now=1040.0, utc_now=day))

    def test_daily_budget_tracker_consults_db_count(self) -> None:
        tracker = DailyBudgetTracker()
        fake_db = types.SimpleNamespace(count_daily_debates=mock.MagicMock(return_value=5))
        with mock.patch("server.auth._load_db_module", return_value=fake_db):
            allowed = tracker.check_and_increment(daily_cap=5, db_url="postgresql:///keel")
        self.assertFalse(allowed)
        fake_db.count_daily_debates.assert_called_once()

    def test_daily_budget_db_failure_rejects(self) -> None:
        tracker = DailyBudgetTracker()
        fake_db = types.SimpleNamespace(count_daily_debates=mock.MagicMock(side_effect=RuntimeError("db offline")))
        with mock.patch("server.auth._load_db_module", return_value=fake_db):
            allowed = tracker.check_and_increment(daily_cap=5, db_url="postgresql:///keel")
        self.assertFalse(allowed)


class TestMcpHandler(unittest.TestCase):
    """Part A: Pure stdlib MCP Streamable HTTP JSON-RPC 2.0 tests."""

    def setUp(self) -> None:
        self.svc = FakeKeelService()
        self.research_auth = AuthContext(role="research", key_id="pub123", private_api_enabled=False)
        self.owner_disabled = AuthContext(role="owner", key_id="own123", private_api_enabled=False)
        self.owner_enabled = AuthContext(role="owner", key_id="own123", private_api_enabled=True)

    def test_initialize_ping_and_notification(self) -> None:
        resp, status = handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, self.svc, self.research_auth)
        self.assertEqual(status, 200)
        assert resp is not None
        self.assertEqual(resp["result"]["serverInfo"], {"name": "keel", "version": _EXPECTED_VERSION})
        self.assertIn("tools", resp["result"]["capabilities"])

        resp_n, status_n = handle_mcp_request(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}, self.svc, self.research_auth
        )
        self.assertIsNone(resp_n)
        self.assertEqual(status_n, 202)

        resp_p, status_p = handle_mcp_request({"jsonrpc": "2.0", "id": 2, "method": "ping"}, self.svc, self.research_auth)
        self.assertEqual(status_p, 200)
        assert resp_p is not None
        self.assertEqual(resp_p["result"], {})

    def test_tools_list_dynamic_hiding(self) -> None:
        resp_pub, _ = handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self.svc, self.research_auth)
        assert resp_pub is not None
        pub_names = [t["name"] for t in resp_pub["result"]["tools"]]
        self.assertEqual(len(pub_names), 7)
        self.assertNotIn("get_portfolio_state", pub_names)

        resp_own_off, _ = handle_mcp_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, self.svc, self.owner_disabled)
        assert resp_own_off is not None
        self.assertEqual(len(resp_own_off["result"]["tools"]), 7)

        resp_own_on, _ = handle_mcp_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, self.svc, self.owner_enabled)
        assert resp_own_on is not None
        own_names = [t["name"] for t in resp_own_on["result"]["tools"]]
        self.assertEqual(len(own_names), 10)
        self.assertIn("get_portfolio_state", own_names)

    def test_tools_call_authorization_and_debate_rate_limit(self) -> None:
        # Research calling private tool gets uniform -32601
        resp_priv, status = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "get_portfolio_state", "arguments": {}},
            },
            self.svc,
            self.research_auth,
        )
        self.assertEqual(status, 200)
        assert resp_priv is not None
        self.assertEqual(resp_priv["error"]["code"], -32601)
        self.assertIn("not found or unauthorized", resp_priv["error"]["message"].lower())

        # Owner with private_api_enabled=True succeeds
        resp_ok, status_ok = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "get_portfolio_state", "arguments": {"book_id": "main"}},
            },
            self.svc,
            self.owner_enabled,
        )
        self.assertEqual(status_ok, 200)
        assert resp_ok is not None
        self.assertFalse(resp_ok["result"]["isError"])
        self.assertTrue(resp_ok["result"]["structuredContent"]["ok"])

        # Debate rate limit returns 429
        limiter = RateLimiter(AuthConfig(debate_rate_limit_rph=1, daily_debate_cap=10))
        fake_db = types.SimpleNamespace(count_daily_debates=mock.MagicMock(return_value=0))
        db_patch = mock.patch("server.auth._load_db_module", return_value=fake_db)
        db_patch.start()
        self.addCleanup(db_patch.stop)
        _, s1 = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "red_team_thesis",
                    "arguments": {"symbol_or_id": "BTC", "thesis_summary": "Up"},
                },
            },
            self.svc,
            self.research_auth,
            limiter=limiter,
        )
        resp_429, s2 = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "red_team_thesis",
                    "arguments": {"symbol_or_id": "BTC", "thesis_summary": "Up"},
                },
            },
            self.svc,
            self.research_auth,
            limiter=limiter,
        )
        self.assertEqual(s1, 200)
        self.assertEqual(s2, 429)
        assert resp_429 is not None
        self.assertEqual(resp_429["error"]["code"], -32029)

    def test_resources_list_and_read(self) -> None:
        resp_list, status = handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "resources/list"}, self.svc, self.research_auth)
        self.assertEqual(status, 200)
        assert resp_list is not None
        uris = [r["uri"] for r in resp_list["result"]["resources"]]
        self.assertEqual(
            uris,
            ["keel://macro/latest", "keel://watchlist/catalysts", "keel://eval/scorecard"],
        )

        for uri in ("keel://macro/latest", "keel://watchlist/catalysts"):
            resp_read, r_status = handle_mcp_request(
                {"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": uri}},
                self.svc,
                self.research_auth,
            )
            self.assertEqual(r_status, 200)
            assert resp_read is not None
            contents = resp_read["result"]["contents"]
            self.assertEqual(contents[0]["uri"], uri)
            parsed = json.loads(contents[0]["text"])
            self.assertIn("tool", parsed)

        # Fallback when service lacks get_public_eval_scorecard
        resp_sc_fb, sc_status = handle_mcp_request(
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "keel://eval/scorecard"}},
            self.svc,
            self.research_auth,
        )
        self.assertEqual(sc_status, 200)
        assert resp_sc_fb is not None
        fb_parsed = json.loads(resp_sc_fb["result"]["contents"][0]["text"])
        self.assertEqual(fb_parsed["total_tracked_debates"], 0)

        # Delegates to service.get_public_eval_scorecard() when present
        svc_with_scorecard = FakeKeelService()
        svc_with_scorecard.get_public_eval_scorecard = lambda: {  # type: ignore[attr-defined]
            "ok": True,
            "summary": "Public eval scorecard: 3 tracked debate(s)",
            "data": {"total_tracked_debates": 3, "scored_30d_count": 2, "hit_rate_30d": 0.5},
            "meta": {"cached": False, "sources": ["postgres"]},
        }
        resp_sc, sc_status2 = handle_mcp_request(
            {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "keel://eval/scorecard"}},
            svc_with_scorecard,
            self.research_auth,
        )
        self.assertEqual(sc_status2, 200)
        assert resp_sc is not None
        sc_parsed = json.loads(resp_sc["result"]["contents"][0]["text"])
        self.assertEqual(sc_parsed["total_tracked_debates"], 3)
        self.assertEqual(sc_parsed["hit_rate_30d"], 0.5)


class TestA2aHandler(unittest.TestCase):
    """Part A: Pure stdlib A2A Agent Card, routing, task store, and SSE streaming tests."""

    def setUp(self) -> None:
        self.svc = FakeKeelService()
        self.store = AgentTaskStore()
        self.research_auth = AuthContext(role="research", key_id="pub123", private_api_enabled=False)

    def test_agent_card_public_skills_only(self) -> None:
        card = build_agent_card("https://keel.example.com/", self.svc)
        self.assertEqual(card["name"], "Keel Research Agent")
        self.assertEqual(card["url"], "https://keel.example.com")
        self.assertTrue(card["capabilities"]["streaming"])
        skill_ids = [s["id"] for s in card["skills"]]
        self.assertEqual(len(skill_ids), 7)
        self.assertNotIn("get_portfolio_state", skill_ids)

    def test_intent_routing_text_and_data(self) -> None:
        self.assertEqual(
            resolve_a2a_invocation({"parts": [{"type": "text", "text": "What is the macro liquidity regime?"}]}),
            ("get_macro_regime", {}),
        )
        skill, args = resolve_a2a_invocation({"parts": [{"type": "text", "text": "Red team my NVDA thesis"}]})
        self.assertEqual(skill, "red_team_thesis")
        self.assertEqual(args["symbol_or_id"], "NVDA")
        self.assertEqual(args["thesis_summary"], "Red team my NVDA thesis")

        skill, args = resolve_a2a_invocation({"parts": [{"type": "text", "text": "Check FX exchange rates for EUR JPY"}]})
        self.assertEqual(skill, "get_fx_rates")
        self.assertEqual(args["currencies"], ["EUR", "JPY"])

        skill, args = resolve_a2a_invocation({"parts": [{"type": "text", "text": "Plot ETH/BTC ratio"}]})
        self.assertEqual(skill, "compare_assets")
        self.assertEqual(args, {"base": "ETH", "quote": "BTC"})

        skill, args = resolve_a2a_invocation({"parts": [{"type": "text", "text": "Show upcoming catalyst calendar"}]})
        self.assertEqual(skill, "get_watchlist_catalysts")

        skill, args = resolve_a2a_invocation({"parts": [{"type": "text", "text": "Analyze AAPL valuation"}]})
        self.assertEqual(skill, "analyze_asset")
        self.assertEqual(args, {"symbol_or_id": "AAPL"})

        skill, args = resolve_a2a_invocation(
            {"parts": [{"type": "data", "data": {"skill": "compare_assets", "arguments": {"base": "SOL", "quote": "ETH"}}}]}
        )
        self.assertEqual((skill, args), ("compare_assets", {"base": "SOL", "quote": "ETH"}))

        with self.assertRaises(ValueError):
            resolve_a2a_invocation({"parts": [{"type": "text", "text": "Compute Kelly sizing"}]})
        with self.assertRaises(ValueError):
            resolve_a2a_invocation({"parts": [{"type": "text", "text": "Analyze valuation"}]})
        with self.assertRaises(ValueError):
            resolve_a2a_invocation({"parts": [{"type": "text", "text": "Red team this thesis"}]})

    def test_tasks_send_get_and_private_blocking(self) -> None:
        # DataPart attempting to invoke private tool as research role is rejected
        resp_denied, _ = handle_a2a_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": "r1",
                "method": "tasks/send",
                "params": {
                    "message": {
                        "role": "user",
                        "parts": [{"type": "data", "data": {"skill": "get_portfolio_state", "arguments": {}}}],
                    }
                },
            },
            self.svc,
            self.research_auth,
            self.store,
        )
        self.assertEqual(resp_denied["error"]["code"], -32601)

        resp_send, status = handle_a2a_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": "r2",
                "method": "tasks/send",
                "params": {
                    "id": "t-100",
                    "message": {
                        "role": "user",
                        "parts": [{"type": "data", "data": {"skill": "analyze_asset", "arguments": {"symbol_or_id": "BTC"}}}],
                    },
                },
            },
            self.svc,
            self.research_auth,
            self.store,
        )
        self.assertEqual(status, 200)
        self.assertEqual(resp_send["result"]["id"], "t-100")
        self.assertEqual(resp_send["result"]["status"]["state"], "completed")

        resp_get, _ = handle_a2a_jsonrpc(
            {"jsonrpc": "2.0", "id": "r3", "method": "tasks/get", "params": {"id": "t-100"}},
            self.svc,
            self.research_auth,
            self.store,
        )
        self.assertEqual(resp_get["result"]["status"]["state"], "completed")

    def test_task_ownership_hides_foreign_and_legacy_tasks(self) -> None:
        other_research = AuthContext(role="research", key_id="pub999", private_api_enabled=False)
        owner_auth = AuthContext(role="owner", key_id="own123", private_api_enabled=True)

        resp_send, status = handle_a2a_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": "own-1",
                "method": "tasks/send",
                "params": {
                    "id": "t-owned",
                    "message": {
                        "role": "user",
                        "parts": [{"type": "text", "text": "Analyze BTC"}],
                    },
                },
            },
            self.svc,
            self.research_auth,
            self.store,
        )
        self.assertEqual(status, 200)
        self.assertEqual(resp_send["result"]["id"], "t-owned")

        resp_foreign_get, _ = handle_a2a_jsonrpc(
            {"jsonrpc": "2.0", "id": "own-2", "method": "tasks/get", "params": {"id": "t-owned"}},
            self.svc,
            other_research,
            self.store,
        )
        self.assertEqual(resp_foreign_get["error"]["code"], -32001)
        self.assertIn("not found", resp_foreign_get["error"]["message"].lower())

        resp_foreign_cancel, _ = handle_a2a_jsonrpc(
            {"jsonrpc": "2.0", "id": "own-3", "method": "tasks/cancel", "params": {"id": "t-owned"}},
            self.svc,
            other_research,
            self.store,
        )
        self.assertEqual(resp_foreign_cancel["error"]["code"], -32001)

        resp_owner_get, _ = handle_a2a_jsonrpc(
            {"jsonrpc": "2.0", "id": "own-4", "method": "tasks/get", "params": {"id": "t-owned"}},
            self.svc,
            self.research_auth,
            self.store,
        )
        self.assertEqual(resp_owner_get["result"]["status"]["state"], "completed")

        self.store.create_task("t-legacy", metadata={"skill": "analyze_asset", "actor_role": "research"})
        resp_legacy_research, _ = handle_a2a_jsonrpc(
            {"jsonrpc": "2.0", "id": "own-5", "method": "tasks/get", "params": {"id": "t-legacy"}},
            self.svc,
            self.research_auth,
            self.store,
        )
        self.assertEqual(resp_legacy_research["error"]["code"], -32001)

        resp_legacy_owner, _ = handle_a2a_jsonrpc(
            {"jsonrpc": "2.0", "id": "own-6", "method": "tasks/get", "params": {"id": "t-legacy"}},
            self.svc,
            owner_auth,
            self.store,
        )
        self.assertEqual(resp_legacy_owner["result"]["id"], "t-legacy")

    def test_text_routing_errors_are_invalid_params(self) -> None:
        resp_kelly, status_kelly = handle_a2a_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": "err-1",
                "method": "tasks/send",
                "params": {"message": {"role": "user", "parts": [{"type": "text", "text": "Compute Kelly sizing"}]}},
            },
            self.svc,
            self.research_auth,
            self.store,
        )
        self.assertEqual(status_kelly, 422)
        self.assertEqual(resp_kelly["error"]["code"], -32602)

        resp_missing, status_missing = handle_a2a_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": "err-2",
                "method": "tasks/send",
                "params": {"message": {"role": "user", "parts": [{"type": "text", "text": "Analyze valuation"}]}},
            },
            self.svc,
            self.research_auth,
            self.store,
        )
        self.assertEqual(status_missing, 422)
        self.assertEqual(resp_missing["error"]["code"], -32602)

    def test_task_store_persists_to_db_with_fallback(self) -> None:
        from engine import db as real_db

        calls: list[tuple[str, tuple, dict]] = []

        def fake_create(task_id, skill, actor_role, request_json, status="submitted", db_url=None):
            calls.append(("create", (task_id, skill, actor_role, status, db_url), request_json))
            return {"task_id": task_id, "status": status}

        def fake_update(task_id, status, result_json=None, error=None, db_url=None):
            calls.append(("update", (task_id, status, error, db_url), result_json or {}))
            return {"task_id": task_id, "status": status, "result_json": result_json}

        def fake_get(task_id, db_url=None):
            calls.append(("get", (task_id, db_url), {}))
            return {
                "task_id": task_id,
                "skill": "analyze_asset",
                "status": "completed",
                "result_json": {"id": task_id, "status": {"state": "completed", "timestamp": "2026-12-29T00:00:00Z"}},
            }

        fake_db = types.SimpleNamespace(
            create_agent_task=fake_create,
            update_agent_task=fake_update,
            get_agent_task=fake_get,
        )
        # Signatures match real_db if present
        self.assertTrue(hasattr(real_db, "create_agent_task"))
        store = AgentTaskStore(db_url="postgresql:///keel")
        with mock.patch("server.a2a_handler._load_db_module", return_value=fake_db):
            store.create_task("t-db-1", metadata={"skill": "analyze_asset", "actor_role": "research"})
            store.update_task("t-db-1", state="completed", message={"role": "agent", "parts": [{"type": "text", "text": "done"}]})
            # Fresh store reads back from DB
            cold_store = AgentTaskStore(db_url="postgresql:///keel")
            loaded = cold_store.get_task("t-db-1")

        self.assertEqual(calls[0][0], "create")
        self.assertEqual(calls[0][1][:4], ("t-db-1", "analyze_asset", "research", "submitted"))
        self.assertEqual(calls[1][0], "update")
        self.assertEqual(calls[1][1][:2], ("t-db-1", "completed"))
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded["status"]["state"], "completed")

    def test_stream_a2a_send_subscribe_progression(self) -> None:
        frames = list(
            stream_a2a_send_subscribe(
                {
                    "jsonrpc": "2.0",
                    "id": "s1",
                    "method": "tasks/sendSubscribe",
                    "params": {
                        "id": "t-sse-1",
                        "message": {
                            "role": "user",
                            "parts": [
                                {
                                    "type": "data",
                                    "data": {
                                        "skill": "red_team_thesis",
                                        "arguments": {"symbol_or_id": "BTC", "thesis_summary": "Bull"},
                                    },
                                }
                            ],
                        },
                    },
                },
                self.svc,
                self.research_auth,
                self.store,
            )
        )
        self.assertGreaterEqual(len(frames), 4)
        events = []
        for frame in frames:
            self.assertTrue(frame.startswith("data: "))
            self.assertTrue(frame.endswith("\n\n"))
            events.append(json.loads(frame[len("data: "):].strip()))

        states = [ev["result"]["status"]["state"] for ev in events]
        self.assertEqual(states[0], "submitted")
        self.assertEqual(states[1], "working")
        self.assertEqual(states[-1], "completed")
        self.assertTrue(events[-1]["result"]["final"])
        self.assertTrue(any("progress" in ev["result"] for ev in events))


class TestLazyServerImports(unittest.TestCase):
    """Part A: Ensure FastAPI/Uvicorn are imported lazily and raise clean error when missing."""

    def test_missing_fastapi_raises_clean_runtime_error(self) -> None:
        real_import = builtins.__import__

        def _blocked_import(name, *args, **kwargs):
            if name == "fastapi" or name.startswith("fastapi.") or name == "uvicorn":
                raise ImportError(f"No module named {name!r}")
            return real_import(name, *args, **kwargs)

        with mock.patch("builtins.__import__", side_effect=_blocked_import):
            with self.assertRaises(RuntimeError) as ctx1:
                create_app(service=FakeKeelService(), auth_config=AuthConfig())
            with self.assertRaises(RuntimeError) as ctx2:
                run_server()

        self.assertIn("keel-terminal[server]", str(ctx1.exception))
        self.assertIn("keel-terminal[server]", str(ctx2.exception))

    def test_run_server_requires_api_keys(self) -> None:
        try:
            import uvicorn  # noqa: F401
        except ImportError:
            self.skipTest("uvicorn optional server extra not installed")

        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("KEEL_PUBLIC_API_KEYS", "KEEL_OWNER_API_KEYS")
        }
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                run_server()
        self.assertIn("KEEL_PUBLIC_API_KEYS", str(ctx.exception))


@unittest.skipIf(TestClient is None, "fastapi/httpx optional [server] extras not installed")
class TestFastApiEndpoints(unittest.TestCase):
    """Part B: Full ASGI TestClient integration tests across REST, MCP, and A2A."""

    def setUp(self) -> None:
        fake_db = types.SimpleNamespace(count_daily_debates=mock.MagicMock(return_value=0))
        self._db_patch = mock.patch("server.auth._load_db_module", return_value=fake_db)
        self._db_patch.start()

    def tearDown(self) -> None:
        self._db_patch.stop()

    def _make_client(self, *, private_api_enabled: bool = False, debate_rph: int = 10) -> TestClient:
        svc = FakeKeelService()
        cfg = AuthConfig(
            public_keys=("pub-token",),
            owner_keys=("owner-token",),
            private_api_enabled=private_api_enabled,
            rate_limit_rpm=60,
            debate_rate_limit_rph=debate_rph,
            daily_debate_cap=100,
        )
        app = create_app(service=svc, auth_config=cfg)
        return TestClient(app)

    def test_health_and_agent_card_anonymous(self) -> None:
        client = self._make_client(private_api_enabled=False)
        r_health = client.get("/health")
        self.assertEqual(r_health.status_code, 200)
        self.assertEqual(r_health.json()["status"], "ok")
        self.assertEqual(r_health.json()["version"], _EXPECTED_VERSION)
        self.assertEqual(set(r_health.json()), {"status", "version"})

        for path in ("/.well-known/agent.json", "/.well-known/agent-card.json"):
            r_card = client.get(path)
            self.assertEqual(r_card.status_code, 200)
            skills = [s["id"] for s in r_card.json()["skills"]]
            self.assertEqual(len(skills), 7)
            self.assertNotIn("get_portfolio_state", skills)

    def test_eval_scorecard_requires_public_key(self) -> None:
        client = self._make_client(private_api_enabled=False)
        self.assertEqual(client.get("/v1/eval/scorecard").status_code, 401)
        r_fb = client.get("/v1/eval/scorecard", headers={"Authorization": "Bearer pub-token"})
        self.assertEqual(r_fb.status_code, 200)
        self.assertTrue(r_fb.json()["ok"])
        self.assertEqual(r_fb.json()["data"]["total_tracked_debates"], 0)

        svc = FakeKeelService()
        svc.get_public_eval_scorecard = lambda: {  # type: ignore[attr-defined]
            "ok": True,
            "summary": "Public eval scorecard: 2 tracked debate(s)",
            "data": {"total_tracked_debates": 2, "scored_30d_count": 1},
            "meta": {"cached": False, "sources": ["postgres"]},
        }
        app = create_app(
            service=svc,
            auth_config=AuthConfig(public_keys=("pub-token",), owner_keys=("owner-token",)),
        )
        live = TestClient(app)
        self.assertEqual(live.get("/v1/eval/scorecard").status_code, 401)
        r_live = live.get("/v1/eval/scorecard", headers={"Authorization": "Bearer pub-token"})
        self.assertEqual(r_live.status_code, 200)
        self.assertTrue(r_live.json()["ok"])
        self.assertEqual(r_live.json()["data"]["total_tracked_debates"], 2)

    def test_auth_and_public_rest_routes(self) -> None:
        client = self._make_client()
        self.assertEqual(client.post("/v1/research/analyze", json={"symbol_or_id": "BTC"}).status_code, 401)
        self.assertEqual(
            client.post(
                "/v1/research/analyze",
                headers={"Authorization": "Bearer bad"},
                json={"symbol_or_id": "BTC"},
            ).status_code,
            401,
        )

        headers = {"Authorization": "Bearer pub-token"}
        r_analyze = client.post("/v1/research/analyze", headers=headers, json={"symbol_or_id": "BTC"})
        self.assertEqual(r_analyze.status_code, 200)
        self.assertTrue(r_analyze.json()["ok"])

        self.assertEqual(client.get("/v1/macro/regime", headers=headers).status_code, 200)
        self.assertEqual(
            client.post(
                "/v1/risk/sizing",
                headers=headers,
                json={"symbol_or_id": "BTC", "win_prob": 0.55, "upside": 2.5, "downside": 0.4},
            ).status_code,
            200,
        )
        self.assertEqual(client.get("/v1/research/ratio?base=ETH&quote=BTC", headers=headers).status_code, 200)
        self.assertEqual(client.get("/v1/fx/rates?base_currency=USD&currencies=EUR,JPY", headers=headers).status_code, 200)
        self.assertEqual(client.get("/v1/research/catalysts?days=14", headers=headers).status_code, 200)

    def test_private_routes_role_and_flag_enforcement(self) -> None:
        client_off = self._make_client(private_api_enabled=False)
        self.assertEqual(
            client_off.get("/v1/portfolio", headers={"Authorization": "Bearer pub-token"}).status_code,
            404,
        )
        self.assertEqual(
            client_off.get("/v1/portfolio", headers={"Authorization": "Bearer owner-token"}).status_code,
            404,
        )

        client_on = self._make_client(private_api_enabled=True)
        self.assertEqual(
            client_on.get("/v1/portfolio", headers={"Authorization": "Bearer pub-token"}).status_code,
            403,
        )
        r_own = client_on.get("/v1/portfolio", headers={"Authorization": "Bearer owner-token"})
        self.assertEqual(r_own.status_code, 200)
        self.assertTrue(r_own.json()["ok"])

        r_trade = client_on.post(
            "/v1/portfolio/trades",
            headers={"X-API-Key": "owner-token"},
            json={"symbol_or_id": "BTC", "side": "buy", "qty_or_amount": 0.5, "price": 100000.0},
        )
        self.assertEqual(r_trade.status_code, 200)

    def test_mcp_a2a_and_debate_rate_limit(self) -> None:
        client = self._make_client(debate_rph=1)
        headers = {"Authorization": "Bearer pub-token"}

        r_mcp = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        self.assertEqual(r_mcp.status_code, 200)
        self.assertEqual(len(r_mcp.json()["result"]["tools"]), 7)

        r_a2a = client.post(
            "/a2a",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tasks/send",
                "params": {"message": {"role": "user", "parts": [{"type": "text", "text": "Analyze BTC"}]}},
            },
        )
        self.assertEqual(r_a2a.status_code, 200)
        self.assertEqual(r_a2a.json()["result"]["status"]["state"], "completed")

        # SSE streaming via tasks/sendSubscribe
        r_sse = client.post(
            "/a2a",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tasks/sendSubscribe",
                "params": {"message": {"role": "user", "parts": [{"type": "text", "text": "Red team BTC thesis"}]}},
            },
        )
        self.assertEqual(r_sse.status_code, 200)
        self.assertIn("text/event-stream", r_sse.headers["content-type"])
        self.assertIn('"state": "completed"', r_sse.text)

        # SSE debate consumes the hourly slot; the next REST debate hits 429
        r_429 = client.post(
            "/v1/research/debate",
            headers=headers,
            json={"symbol_or_id": "BTC", "thesis_summary": "Bullish"},
        )
        self.assertEqual(r_429.status_code, 429)

        # Invalid tasks/sendSubscribe routing returns 422 JSON-RPC 2.0 error body
        r_sse_err = client.post(
            "/a2a",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tasks/sendSubscribe",
                "params": {"message": {"role": "user", "parts": [{"type": "text", "text": "Analyze valuation"}]}},
            },
        )
        self.assertEqual(r_sse_err.status_code, 422)
        err_body = r_sse_err.json()
        self.assertEqual(err_body.get("jsonrpc"), "2.0")
        self.assertEqual(err_body.get("id"), 99)
        self.assertEqual((err_body.get("error") or {}).get("code"), -32602)


if __name__ == "__main__":
    unittest.main()
