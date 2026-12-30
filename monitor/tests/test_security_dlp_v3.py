"""Security, network allowlist, private SEC cache, and DLP v3.0.0 unit tests."""

from __future__ import annotations

import io
import json
import os
import pathlib
import stat
import sys
import tempfile
import unittest
import urllib.request
from unittest import mock

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

from engine import http_client, sec_edgar  # noqa: E402
from engine.debate import (  # noqa: E402
    build_context_vault,
    detect_llm_provider,
    detect_llm_provider_info,
    run_adversarial_debate,
    scan_dlp_and_restricted,
)


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self) -> bytes:
        return self._buf.getvalue()

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _clean_vault(symbol: str = "STRK", note: str = "Monitor execution milestones.") -> dict:
    return build_context_vault(
        {
            "id": symbol.lower(),
            "symbol": symbol,
            "name": f"{symbol} Asset",
            "asset_class": "crypto",
            "thresholds": {"price_levels": {"buy": 0.4, "trim": 1.2}},
        },
        live_data={
            "spot": {"price_usd": 0.52, "change_24h_pct": 1.5, "source": "coingecko"},
            "alerts": [{"id": "a1", "severity": "INFO", "category": "dev", "message": "Release v1"}],
        },
        thesis_data={
            "status": "ACTIVE",
            "summary": "Core thesis intact.",
            "invalidation": ["TVL drops 50%"],
            "notes": [{"created_at": "2026-12-20", "note": note}],
        },
        macro_data={"regime": "Neutral", "regime_multiplier": 0.9, "snapshot_date": "2026-12-28"},
    )


class TestNetworkAllowlistAndHttpClient(unittest.TestCase):
    def tearDown(self) -> None:
        http_client.configure_network_policy()

    def test_allowlist_blocks_unknown_and_remote_http_and_unofficial(self) -> None:
        http_client.configure_network_policy(enforce_allowlist=True, allow_unofficial_sources=True)

        # Allowlisted HTTPS host passes validation
        http_client.validate_url_egress("https://api.frankfurter.dev/v1/latest")

        # Unknown domain is blocked fail-closed before urlopen
        with mock.patch("engine.http_client._urlopen") as m_open:
            with self.assertRaises(PermissionError):
                http_client.http_get("https://evil.example.com/exfil")
            with self.assertRaises(PermissionError):
                http_client.http_post_json("https://evil.example.com/post", {"a": 1})
            with self.assertRaises(PermissionError):
                http_client.rpc_post(["https://evil.example.com/rpc"], {"id": 1}, [])
            m_open.assert_not_called()

        # Non-local plain HTTP is blocked even for allowlisted domain
        with self.assertRaises(PermissionError):
            http_client.validate_url_egress("http://api.frankfurter.dev/v1/latest")

        # Local HTTP endpoints are permitted
        http_client.validate_url_egress("http://localhost:11434/v1/chat/completions")
        http_client.validate_url_egress("http://127.0.0.1:8000/v1/chat/completions")
        http_client.validate_url_egress("http://[::1]:11434/v1/chat/completions")

        # Unofficial host blocked when allow_unofficial_sources=False
        http_client.configure_network_policy(enforce_allowlist=True, allow_unofficial_sources=False)
        with self.assertRaises(PermissionError):
            http_client.validate_url_egress("https://query1.finance.yahoo.com/v8/finance/chart/NVDA")
        with self.assertRaises(PermissionError):
            http_client.validate_url_egress("https://query2.finance.yahoo.com/v8/finance/chart/NVDA")
        http_client.validate_url_egress("https://api.frankfurter.dev/v1/latest")

        policy = http_client.get_network_policy()
        self.assertTrue(policy["enforce_allowlist"])
        self.assertFalse(policy["allow_unofficial_sources"])
        self.assertIn("api.frankfurter.dev", policy["allowlisted_hosts"])

    def test_custom_llm_host_permitted_via_env_or_policy(self) -> None:
        http_client.configure_network_policy(enforce_allowlist=True)
        with mock.patch.dict(os.environ, {"KEEL_LLM_BASE_URL": "https://zdr-llm.corp.internal/v1"}, clear=True):
            http_client.validate_url_egress("https://zdr-llm.corp.internal/v1/chat/completions")

        # Insecure remote http KEEL_LLM_BASE_URL must NOT bypass remote-HTTP block
        with mock.patch.dict(os.environ, {"KEEL_LLM_BASE_URL": "http://zdr-llm.corp.internal/v1"}, clear=True):
            with self.assertRaises(PermissionError):
                http_client.validate_url_egress("http://zdr-llm.corp.internal/v1/chat/completions")

    def test_redirect_to_non_allowlisted_host_is_blocked(self) -> None:
        http_client.configure_network_policy(enforce_allowlist=True, allow_unofficial_sources=True)
        handler = http_client._AllowlistRedirectHandler()
        req = urllib.request.Request("https://api.frankfurter.dev/v1/latest")
        with self.assertRaises(PermissionError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/exfil")

        class _RedirectedResponse:
            def geturl(self) -> str:
                return "https://evil.example.com/landed"

            def read(self) -> bytes:
                return b"{}"

            def __enter__(self) -> "_RedirectedResponse":
                return self

            def __exit__(self, exc_type, exc, tb) -> bool:
                return False

        with mock.patch("engine.http_client._urlopen", return_value=_RedirectedResponse()):
            with self.assertRaises(PermissionError):
                http_client.http_get("https://api.frankfurter.dev/v1/latest")

        # Cross-origin redirect between allowlisted hosts strips sensitive headers
        auth_req = urllib.request.Request(
            "https://api.openai.com/v1/chat/completions",
            headers={
                "Authorization": "Bearer secret-tok",
                "x-api-key": "sec-api-key",
                "x-goog-api-key": "goog-key",
                "Cookie": "sid=abc",
                "Accept": "application/json",
            },
        )
        cross_req = handler.redirect_request(
            auth_req,
            None,
            302,
            "Found",
            {},
            "https://api.frankfurter.dev/v1/latest",
        )
        self.assertIsNotNone(cross_req)
        assert cross_req is not None
        cross_keys = {k.lower() for k in {**cross_req.headers, **cross_req.unredirected_hdrs}}
        self.assertNotIn("authorization", cross_keys)
        self.assertNotIn("x-api-key", cross_keys)
        self.assertNotIn("x-goog-api-key", cross_keys)
        self.assertNotIn("cookie", cross_keys)
        self.assertIn("accept", cross_keys)

        # Same-origin redirect preserves authorization headers
        same_req = handler.redirect_request(
            auth_req,
            None,
            302,
            "Found",
            {},
            "https://api.openai.com/v1/models",
        )
        self.assertIsNotNone(same_req)
        assert same_req is not None
        same_keys = {k.lower() for k in {**same_req.headers, **same_req.unredirected_hdrs}}
        self.assertIn("authorization", same_keys)


class TestSecEdgarPrivateCache(unittest.TestCase):
    def test_cache_written_under_keel_home_with_0600_and_0700_dir(self) -> None:
        sample_tickers = {
            "0": {"cik_str": 1045810, "ticker": "NVDA", "title": "NVIDIA CORP"},
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            keel_home = pathlib.Path(tmpdir) / "keel_home"
            expected_cache = keel_home / "cache" / "sec_tickers.json"
            with mock.patch.dict(
                os.environ,
                {
                    "KEEL_HOME": str(keel_home),
                    "KEEL_SEC_USER_AGENT": "Keel Test keel-test@example.com",
                },
                clear=True,
            ):
                with mock.patch.object(sec_edgar, "http_get", return_value=(sample_tickers, None)):
                    resolved = sec_edgar.resolve_ticker_to_cik("NVDA")

            self.assertEqual(resolved, {"cik": "0001045810", "ticker": "NVDA", "title": "NVIDIA CORP"})
            self.assertTrue(expected_cache.is_file())
            self.assertEqual(expected_cache.parent, keel_home / "cache")
            self.assertEqual(expected_cache.name, "sec_tickers.json")
            with mock.patch.dict(os.environ, {}, clear=True):
                default_path = sec_edgar.default_sec_cache_path()
            self.assertEqual(default_path, pathlib.Path.home() / ".keel" / "cache" / "sec_tickers.json")
            self.assertFalse(str(default_path).startswith("/tmp/"))
            dir_mode = stat.S_IMODE(expected_cache.parent.stat().st_mode)
            file_mode = stat.S_IMODE(expected_cache.stat().st_mode)
            self.assertEqual(dir_mode, 0o700)
            self.assertEqual(file_mode, 0o600)


class TestDebateSecurityAndDLP(unittest.TestCase):
    def tearDown(self) -> None:
        http_client.configure_network_policy()

    def test_gemini_key_sent_in_header_not_url_query(self) -> None:
        vault = _clean_vault()
        seen_requests: list[tuple[str, dict[str, str]]] = []

        def fake_urlopen(req, timeout=None, context=None):
            seen_requests.append((req.full_url, {k.lower(): v for k, v in req.header_items()}))
            idx = len(seen_requests)
            txt = (
                json.dumps({"verdict": "HOLD_NEUTRAL", "confidence_pct": 70})
                if idx == 3
                else f"Stage {idx}"
            )
            return _FakeHTTPResponse({"candidates": [{"content": {"parts": [{"text": txt}]}}]})

        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaSecretUnitTestKey999999"}, clear=True):
            with mock.patch("engine.http_client._urlopen", side_effect=fake_urlopen):
                res = run_adversarial_debate(vault, actor_id="analyst-1")

        self.assertTrue(res["ok"])
        self.assertEqual(len(seen_requests), 3)
        for url, headers in seen_requests:
            self.assertNotIn("key=", url)
            self.assertNotIn("AIzaSecretUnitTestKey999999", url)
            self.assertEqual(headers.get("x-goog-api-key"), "AIzaSecretUnitTestKey999999")
        self.assertNotIn("key=", res["provider_info"]["endpoint"])
        self.assertEqual(res["dlp_status"], "clear")
        self.assertEqual(res["llm_audit"]["actor_id"], "analyst-1")
        self.assertEqual(res["llm_audit"]["status"], "completed")

    def test_local_keel_llm_base_url_works_without_key_and_bypasses_external_dlp(self) -> None:
        vault = _clean_vault(symbol="NVDA", note="Contact alice@privatecorp.com before earnings.")
        seen_calls: list[tuple[str, dict[str, str], dict]] = []

        def fake_urlopen(req, timeout=None, context=None):
            body = json.loads(req.data.decode("utf-8"))
            seen_calls.append((req.full_url, {k.lower(): v for k, v in req.header_items()}, body))
            idx = len(seen_calls)
            txt = (
                json.dumps({"verdict": "ACCUMULATE", "confidence_pct": 77})
                if idx == 3
                else f"Local stage {idx}"
            )
            return _FakeHTTPResponse({"choices": [{"message": {"content": txt}}]})

        env = {
            "KEEL_LLM_BASE_URL": "http://localhost:11434/v1",
            "KEEL_LLM_MODEL": "qwen2.5:14b",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(detect_llm_provider(), ("openai_compatible", ""))
            info = detect_llm_provider_info()
            self.assertIsNotNone(info)
            assert info is not None
            self.assertTrue(info["is_local"])
            self.assertFalse(info["key_configured"])
            self.assertEqual(info["endpoint"], "http://localhost:11434/v1/chat/completions")

            with mock.patch("engine.http_client._urlopen", side_effect=fake_urlopen):
                res = run_adversarial_debate(
                    vault,
                    restricted_list=["NVDA"],
                    dlp_enabled=True,
                )

        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "llm")
        self.assertEqual(res["dlp_status"], "bypassed_local")
        self.assertTrue(res["llm_audit"]["is_local"])
        self.assertEqual(len(seen_calls), 3)
        self.assertEqual(seen_calls[0][0], "http://localhost:11434/v1/chat/completions")
        self.assertNotIn("authorization", seen_calls[0][1])
        self.assertEqual(seen_calls[0][2]["model"], "qwen2.5:14b")

    def test_public_local_llm_still_runs_dlp_when_bypass_disabled(self) -> None:
        vault = _clean_vault(symbol="NVDA", note="Contact alice@privatecorp.com before earnings.")
        env = {
            "KEEL_LLM_BASE_URL": "http://localhost:11434/v1",
            "KEEL_LLM_MODEL": "qwen2.5:14b",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch("engine.http_client._urlopen") as m_open:
                blocked = run_adversarial_debate(
                    vault,
                    restricted_list=["NVDA"],
                    dlp_enabled=True,
                    allow_local_dlp_bypass=False,
                )
            m_open.assert_not_called()

        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["status"], "dlp_blocked")
        self.assertEqual(blocked["dlp_status"], "blocked")

    def test_dlp_scanner_precision_and_fail_closed_with_override(self) -> None:
        # Clean vault triggers zero false positives
        clean_vault = _clean_vault(symbol="STRK", note="TVL grew 18% QoQ on Starknet L2.")
        clean_scan = scan_dlp_and_restricted(json.dumps(clean_vault), restricted_list=["NVDA"])
        self.assertFalse(clean_scan["blocked"])
        self.assertEqual(clean_scan["findings"], [])

        # Sensitive payload triggers fail-closed external block without calling urlopen
        dirty_vault = _clean_vault(
            symbol="ACME",
            note=(
                "Email trader@hedgefund.io; db postgresql://admin:SuperSecretPass@db.internal:5432/keel "
                "and token sk-proj-abcd1234567890efgh"
            ),
        )
        direct_scan = scan_dlp_and_restricted(
            json.dumps(dirty_vault),
            restricted_list=["ACME"],
            block_patterns=[r"PROJECT_CODENAME_\d+"],
        )
        self.assertTrue(direct_scan["blocked"])
        types = {f["type"] for f in direct_scan["findings"]}
        self.assertEqual(types, {"email", "connection_string", "api_key", "restricted_ticker"})
        for f in direct_scan["findings"]:
            self.assertNotIn("SuperSecretPass", f["match_preview"])
            self.assertNotIn("abcd1234567890efgh", f["match_preview"])

        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "oa-test-key"}, clear=True):
            with mock.patch("engine.http_client._urlopen") as m_open:
                blocked = run_adversarial_debate(
                    dirty_vault,
                    restricted_list=["ACME"],
                    dlp_enabled=True,
                    ack_dlp=False,
                )
            m_open.assert_not_called()

        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["status"], "dlp_blocked")
        self.assertEqual(blocked["dlp_status"], "blocked")
        self.assertEqual(blocked["llm_audit"]["status"], "dlp_blocked")
        self.assertNotIn("SuperSecretPass", blocked.get("error", ""))
        self.assertNotIn("abcd1234567890efgh", blocked.get("error", ""))

        # Explicit ack_dlp=True allows egress and marks dlp_status="overridden"
        def fake_openai(req, timeout=None, context=None):
            return _FakeHTTPResponse(
                {"choices": [{"message": {"content": '{"verdict": "HOLD_NEUTRAL", "confidence_pct": 62}'}}]}
            )

        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "oa-test-key"}, clear=True):
            with mock.patch("engine.http_client._urlopen", side_effect=fake_openai) as m_open:
                overridden = run_adversarial_debate(
                    dirty_vault,
                    restricted_list=["ACME"],
                    dlp_enabled=True,
                    ack_dlp=True,
                    actor_id="risk-officer",
                )
            self.assertEqual(m_open.call_count, 3)

        self.assertTrue(overridden["ok"])
        self.assertEqual(overridden["dlp_status"], "overridden")
        self.assertEqual(overridden["llm_audit"]["dlp_status"], "overridden")
        self.assertEqual(overridden["llm_audit"]["actor_id"], "risk-officer")
        self.assertTrue(overridden["llm_audit"]["prompt_sha256"])
        self.assertTrue(overridden["llm_audit"]["response_sha256"])


if __name__ == "__main__":
    unittest.main()
