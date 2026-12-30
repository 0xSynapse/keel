"""Unit tests for monitor/engine/macro.py and monitor/engine/multichain.py."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import pathlib
import sys
import unittest
from unittest import mock

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

from engine.macro import (  # noqa: E402
    classify_macro_regime,
    fetch_live_macro,
    fetch_nyfed_rrp,
    fetch_nyfed_soma,
    fetch_treasury_tga,
)
from engine.multichain import (  # noqa: E402
    DEFAULT_CHAIN_RPCS,
    fetch_snapshot_space,
    fetch_solana_state,
    resolve_chain_rpc_urls,
)


class _FakeHttpResponse:
    def __init__(self, payload: dict) -> None:
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class TestMacroFetchersAndRegime(unittest.TestCase):
    def test_fetch_treasury_tga_closing_null_uses_open_today_bal(self) -> None:
        """Modern DTS returns close_today_bal='null' and puts closing balance in open_today_bal."""
        sample = {
            "data": [
                {
                    "record_date": "2026-12-24",
                    "account_type": "Treasury General Account (TGA) Opening Balance",
                    "close_today_bal": "null",
                    "open_today_bal": "872525",
                },
                {
                    "record_date": "2026-12-24",
                    "account_type": "Treasury General Account (TGA) Closing Balance",
                    "close_today_bal": "null",
                    "open_today_bal": "877329",
                },
            ]
        }
        errs: list[str] = []
        with mock.patch("engine.macro.http_get", return_value=(sample, None)):
            tga_usd, tga_date = fetch_treasury_tga(errs)

        self.assertEqual(errs, [])
        self.assertEqual(tga_usd, 877_329_000_000.0)
        self.assertEqual(tga_date, "2026-12-24")

    def test_fetch_treasury_tga_prefers_close_today_bal_and_falls_back_to_opening(self) -> None:
        sample_close = {
            "data": [
                {
                    "record_date": "2026-12-20",
                    "account_type": "Treasury General Account (TGA) Closing Balance",
                    "close_today_bal": "812345.5",
                    "open_today_bal": "800000",
                }
            ]
        }
        errs: list[str] = []
        with mock.patch("engine.macro.http_get", return_value=(sample_close, None)):
            tga_usd, tga_date = fetch_treasury_tga(errs)
        self.assertEqual(tga_usd, 812_345_500_000.0)
        self.assertEqual(tga_date, "2026-12-20")

        sample_open_only = {
            "data": [
                {
                    "record_date": "2026-12-19",
                    "account_type": "Treasury General Account (TGA) Opening Balance",
                    "close_today_bal": "null",
                    "open_today_bal": "750000",
                }
            ]
        }
        with mock.patch("engine.macro.http_get", return_value=(sample_open_only, None)):
            tga_usd2, tga_date2 = fetch_treasury_tga(errs)
        self.assertEqual(tga_usd2, 750_000_000_000.0)
        self.assertEqual(tga_date2, "2026-12-19")
        self.assertEqual(errs, [])

    def test_fetch_nyfed_rrp_parses_reverse_repo(self) -> None:
        sample = {
            "repo": {
                "operations": [
                    {
                        "operationDate": "2026-12-28",
                        "operationType": "Repo",
                        "totalAmtAccepted": 123456,
                    },
                    {
                        "operationDate": "2026-12-28",
                        "operationType": "Reverse Repo",
                        "totalAmtAccepted": 850000000,
                    },
                ]
            }
        }
        errs: list[str] = []
        with mock.patch("engine.macro.http_get", return_value=(sample, None)) as m_get:
            rrp_usd, rrp_date = fetch_nyfed_rrp(errs, today=dt.date(2026, 12, 29))

        self.assertEqual(errs, [])
        self.assertEqual(rrp_usd, 850_000_000.0)
        self.assertEqual(rrp_date, "2026-12-28")
        called_url = m_get.call_args[0][0]
        self.assertIn("startDate=2026-12-08", called_url)

    def test_fetch_nyfed_soma_total_and_component_fallback(self) -> None:
        sample = {
            "soma": {
                "summary": [
                    {"asOfDate": "2026-12-16", "total": "6369048339049.60"},
                    {
                        "asOfDate": "2026-12-23",
                        "bills": "605904926700",
                        "notesbonds": "3595906194600",
                        "mbs": "1859728376650.20",
                        "total": "6373666064178.30",
                    },
                ]
            }
        }
        errs: list[str] = []
        with mock.patch("engine.macro.http_get", return_value=(sample, None)):
            soma_usd, soma_date = fetch_nyfed_soma(errs)

        self.assertEqual(errs, [])
        self.assertEqual(soma_usd, 6_373_666_064_178.30)
        self.assertEqual(soma_date, "2026-12-23")

        sample_no_total = {
            "soma": {
                "summary": [
                    {
                        "asOfDate": "2026-12-23",
                        "bills": "1000",
                        "notesbonds": "2000",
                        "mbs": "3000.5",
                    }
                ]
            }
        }
        with mock.patch("engine.macro.http_get", return_value=(sample_no_total, None)):
            soma_usd2, soma_date2 = fetch_nyfed_soma(errs)
        self.assertEqual(soma_usd2, 6000.5)
        self.assertEqual(soma_date2, "2026-12-23")

    def test_classify_macro_regime_all_three(self) -> None:
        # Tightening via US2Y >= 4.25
        reg, mult, reasons = classify_macro_regime(4.50, 85.0, 1e9)
        self.assertEqual(reg, "Tightening")
        self.assertEqual(mult, 0.7)
        self.assertTrue(reasons)

        # Tightening via MOVE >= 100 and negative 30d net liquidity delta
        reg2, mult2, _ = classify_macro_regime(3.90, 102.5, -50_000_000_000.0)
        self.assertEqual(reg2, "Tightening")
        self.assertEqual(mult2, 0.7)

        # Easing
        reg3, mult3, _ = classify_macro_regime(3.50, 82.0, 25_000_000_000.0)
        self.assertEqual(reg3, "Easing")
        self.assertEqual(mult3, 1.0)

        # Neutral (mid-band US2Y, or low US2Y blocked by high MOVE)
        reg4, mult4, _ = classify_macro_regime(4.00, 85.0, 10_000_000_000.0)
        self.assertEqual(reg4, "Neutral")
        self.assertEqual(mult4, 0.9)

        reg5, mult5, _ = classify_macro_regime(3.40, 95.0, 10_000_000_000.0)
        self.assertEqual(reg5, "Neutral")
        self.assertEqual(mult5, 0.9)

        # Custom risk_cfg multiplier override
        reg6, mult6, _ = classify_macro_regime(
            3.50, 80.0, None, risk_cfg={"regime_multipliers": {"Easing": 1.15}}
        )
        self.assertEqual(reg6, "Easing")
        self.assertEqual(mult6, 1.15)

        # Configured low band widens easing without changing default unit-test numbers
        reg7, _, reasons7 = classify_macro_regime(
            3.90,
            85.0,
            10_000_000_000.0,
            macro_cfg={"thresholds": {"us2y_yield_low_pct": 4.0}},
        )
        self.assertEqual(reg7, "Easing")
        self.assertTrue(any("4.00%" in r for r in reasons7))

    def test_fetch_live_macro_net_liquidity_and_us2y_fallback(self) -> None:
        prev_snapshot = {"macro": {"us2y_yield_pct": 4.86}}
        with (
            mock.patch("engine.macro.fetch_treasury_tga", return_value=(800e9, "2026-12-24")),
            mock.patch("engine.macro.fetch_nyfed_rrp", return_value=(100e9, "2026-12-28")),
            mock.patch("engine.macro.fetch_nyfed_soma", return_value=(6400e9, "2026-12-23")),
            mock.patch(
                "engine.macro.fetch_yahoo_macro_rates",
                return_value={
                    "move_index": 88.5,
                    "dxy": 106.2,
                    "us10y_pct": 5.05,
                    "us2y_pct": None,
                    "timestamps": {},
                },
            ),
        ):
            res = fetch_live_macro(
                prev_snapshot=prev_snapshot,
                prev_30d_net_liq=5450e9,
            )

        self.assertEqual(res["net_liquidity_usd"], 5500e9)
        self.assertEqual(res["net_liquidity_delta_30d"], 50e9)
        self.assertEqual(res["us2y_pct"], 4.86)
        self.assertEqual(res["us2y_source"], "prev_snapshot")
        self.assertEqual(res["regime"], "Tightening")
        self.assertEqual(res["regime_multiplier"], 0.7)
        self.assertEqual(res["errors"], [])


class TestMultichainAndSnapshot(unittest.TestCase):
    def test_fetch_snapshot_space_parses_proposals(self) -> None:
        gql_resp = {
            "data": {
                "proposals": [
                    {
                        "id": "0xabc",
                        "title": "Active Proposal",
                        "state": "active",
                        "scores": [100.0, 10.0],
                        "scores_total": 110.0,
                        "choices": ["For", "Against"],
                        "votes": 42,
                        "start": 1700000000,
                        "end": 1700500000,
                        "link": "https://snapshot.box/#/s:starknet.eth/proposal/0xabc",
                    },
                    {
                        "id": "0xdef",
                        "title": "Closed Proposal",
                        "state": "closed",
                        "scores": [200.0, 50.0],
                        "scores_total": 250.0,
                        "choices": ["For", "Against"],
                        "votes": 99,
                        "start": 1690000000,
                        "end": 1690500000,
                        "link": "https://snapshot.box/#/s:starknet.eth/proposal/0xdef",
                    },
                ]
            }
        }
        errs: list[str] = []
        with mock.patch(
            "engine.multichain.urllib.request.urlopen",
            return_value=_FakeHttpResponse(gql_resp),
        ):
            res = fetch_snapshot_space("starknet.eth", limit=2, errors=errs)

        self.assertEqual(errs, [])
        self.assertEqual(res["space"], "starknet.eth")
        self.assertEqual(res["active_count"], 1)
        self.assertEqual(len(res["proposals"]), 2)
        self.assertEqual(res["latest_proposal"]["id"], "0xabc")

    def test_resolve_chain_rpc_urls_defaults_and_env_override(self) -> None:
        cfg = {
            "eth_rpc_urls": ["https://eth-custom.example"],
            "eth_logs_rpc_url": "https://eth-logs.example",
            "chains": {
                "arbitrum": {
                    "env_url": "CUSTOM_ARB_RPC",
                }
            },
        }
        eth_urls, eth_logs = resolve_chain_rpc_urls("ethereum", cfg)
        self.assertEqual(eth_urls, ["https://eth-custom.example"])
        self.assertEqual(eth_logs, "https://eth-logs.example")

        base_urls, base_logs = resolve_chain_rpc_urls("base", cfg)
        self.assertEqual(base_urls, DEFAULT_CHAIN_RPCS["base"])
        self.assertTrue(base_logs)

        sol_urls, sol_logs = resolve_chain_rpc_urls("solana", cfg)
        self.assertEqual(sol_urls, DEFAULT_CHAIN_RPCS["solana"])
        self.assertEqual(sol_logs, "https://api.mainnet-beta.solana.com")

        with mock.patch.dict(os.environ, {"CUSTOM_ARB_RPC": "https://arb-override.example"}):
            arb_urls, arb_logs = resolve_chain_rpc_urls("arbitrum", cfg)
        self.assertEqual(arb_urls[0], "https://arb-override.example")
        self.assertEqual(arb_urls[1:], DEFAULT_CHAIN_RPCS["arbitrum"])
        self.assertEqual(arb_logs, "https://arb-override.example")

    def test_fetch_solana_state_native_and_spl(self) -> None:
        watched = [
            {"label": "Sol Treasury", "address": "SolAddr11111111111111111111111111111111111", "category": "treasury"},
            {"label": "Sol Hot", "address": "SolAddr22222222222222222222222222222222222", "category": "cex"},
        ]

        # Native SOL mode
        def fake_rpc_native(urls, payload, errors, **kwargs):
            method = payload["method"]
            if method == "getSlot":
                return {"jsonrpc": "2.0", "id": 1, "result": 487423412}
            if method == "getBalance":
                addr = payload["params"][0]
                lamports = 2_500_000_000 if addr.startswith("SolAddr1") else 500_000_000
                return {"jsonrpc": "2.0", "id": 1, "result": {"context": {"slot": 487423412}, "value": lamports}}
            return None

        errs: list[str] = []
        with mock.patch("engine.multichain.rpc_post", side_effect=fake_rpc_native):
            sol_res = fetch_solana_state(watched, mint=None, errors=errs)

        self.assertEqual(errs, [])
        self.assertEqual(sol_res["slot"], 487423412)
        self.assertEqual(sol_res["watched_addresses"][0]["balance"], 2.5)
        self.assertEqual(sol_res["watched_addresses"][0]["unit"], "SOL")
        self.assertEqual(sol_res["watched_addresses"][1]["balance"], 0.5)

        # SPL token mode
        def fake_rpc_spl(urls, payload, errors, **kwargs):
            method = payload["method"]
            if method == "getSlot":
                return {"jsonrpc": "2.0", "id": 1, "result": 487423500}
            if method == "getTokenAccountsByOwner":
                addr = payload["params"][0]
                if addr.startswith("SolAddr1"):
                    return {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "value": [
                                {"account": {"data": {"parsed": {"info": {"tokenAmount": {"uiAmount": 120.25}}}}}},
                                {"account": {"data": {"parsed": {"info": {"tokenAmount": {"uiAmount": 79.75}}}}}},
                            ]
                        },
                    }
                return {"jsonrpc": "2.0", "id": 1, "result": {"value": []}}
            return None

        errs_spl: list[str] = []
        with mock.patch("engine.multichain.rpc_post", side_effect=fake_rpc_spl):
            spl_res = fetch_solana_state(
                watched,
                mint="EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                errors=errs_spl,
            )

        self.assertEqual(errs_spl, [])
        self.assertEqual(spl_res["slot"], 487423500)
        self.assertEqual(spl_res["watched_addresses"][0]["balance"], 200.0)
        self.assertEqual(spl_res["watched_addresses"][0]["unit"], "SPL")
        self.assertEqual(spl_res["watched_addresses"][1]["balance"], 0.0)
        self.assertEqual(spl_res["watched_addresses"][1]["unit"], "SPL")


if __name__ == "__main__":
    unittest.main()
