"""Multi-chain RPC resolution, Solana balance/slot state, and Snapshot governance adapters."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

from .config import DEFAULT_ETH_RPC_URLS, DEFAULT_LOGS_RPC_URL
from .http_client import DEFAULT_USER_AGENT, SSL_CTX, rpc_post, to_float

SNAPSHOT_GRAPHQL_URL = "https://hub.snapshot.org/graphql"

SNAPSHOT_PROPOSALS_QUERY = """
query ($space: String!, $limit: Int!) {
  proposals(
    first: $limit
    where: { space_in: [$space] }
    orderBy: "created"
    orderDirection: desc
  ) {
    id
    title
    state
    scores
    scores_total
    choices
    votes
    start
    end
    link
  }
}
""".strip()

DEFAULT_CHAIN_RPCS: dict[str, list[str]] = {
    "ethereum": list(DEFAULT_ETH_RPC_URLS),
    "arbitrum": [
        "https://arb1.arbitrum.io/rpc",
        "https://arbitrum-one-rpc.publicnode.com",
    ],
    "base": [
        "https://mainnet.base.org",
        "https://base-rpc.publicnode.com",
    ],
    "solana": [
        "https://api.mainnet-beta.solana.com",
    ],
}

DEFAULT_CHAIN_LOGS_RPCS: dict[str, str] = {
    "ethereum": DEFAULT_LOGS_RPC_URL,
    "arbitrum": "https://arbitrum-one-rpc.publicnode.com",
    "base": "https://base-rpc.publicnode.com",
    "solana": "https://api.mainnet-beta.solana.com",
}


def fetch_snapshot_space(
    space: str,
    limit: int = 5,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    """Fetch recent Snapshot governance proposals for a space via GraphQL."""
    errs = errors if errors is not None else []
    empty_out: dict[str, Any] = {
        "space": space,
        "active_count": 0,
        "proposals": [],
        "latest_proposal": None,
    }
    if not space:
        errs.append("Snapshot space name is empty")
        return empty_out

    payload = json.dumps(
        {
            "query": SNAPSHOT_PROPOSALS_QUERY,
            "variables": {"space": space, "limit": int(limit)},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        SNAPSHOT_GRAPHQL_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": DEFAULT_USER_AGENT,
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=15, context=SSL_CTX) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        errs.append(f"{SNAPSHOT_GRAPHQL_URL} -> {exc}")
        return empty_out

    if not isinstance(raw, dict):
        errs.append(f"{SNAPSHOT_GRAPHQL_URL} -> unexpected response type")
        return empty_out

    if raw.get("errors"):
        errs.append(f"{SNAPSHOT_GRAPHQL_URL} -> GraphQL error {raw['errors']}")
        return empty_out

    proposals_raw = ((raw.get("data") or {}).get("proposals")) or []
    proposals: list[dict[str, Any]] = []
    for p in proposals_raw:
        if not isinstance(p, dict):
            continue
        proposals.append(
            {
                "id": p.get("id"),
                "title": p.get("title"),
                "state": p.get("state"),
                "scores": list(p.get("scores") or []),
                "scores_total": to_float(p.get("scores_total")),
                "choices": list(p.get("choices") or []),
                "votes": int(p["votes"]) if isinstance(p.get("votes"), (int, float)) else 0,
                "start": p.get("start"),
                "end": p.get("end"),
                "link": p.get("link"),
            }
        )

    active_count = sum(1 for p in proposals if str(p.get("state") or "").lower() == "active")
    return {
        "space": space,
        "active_count": active_count,
        "proposals": proposals,
        "latest_proposal": proposals[0] if proposals else None,
    }


def resolve_chain_rpc_urls(chain: str, cfg: dict[str, Any]) -> tuple[list[str], str]:
    """Resolve candidate RPC URLs and logs URL for ethereum/arbitrum/base/solana."""
    chain_key = (chain or "").strip().lower()
    cfg_dict = cfg or {}
    chains_cfg = cfg_dict.get("chains")
    if not isinstance(chains_cfg, dict):
        chains_cfg = (cfg_dict.get("raw") or {}).get("chains") or {}

    chain_cfg: dict[str, Any] = {}
    if isinstance(chains_cfg, dict):
        for k, v in chains_cfg.items():
            if str(k).strip().lower() == chain_key and isinstance(v, dict):
                chain_cfg = v
                break

    if chain_cfg.get("urls"):
        urls = [str(u).strip() for u in chain_cfg["urls"] if str(u).strip()]
    elif chain_cfg.get("url"):
        urls = [str(chain_cfg["url"]).strip()]
    elif chain_key == "ethereum" and cfg_dict.get("eth_rpc_urls"):
        urls = [str(u).strip() for u in cfg_dict["eth_rpc_urls"] if str(u).strip()]
    else:
        urls = list(DEFAULT_CHAIN_RPCS.get(chain_key, []))

    env_var = chain_cfg.get("env_url") or (f"{chain_key.upper()}_RPC_URL" if chain_key else None)
    env_val = os.environ.get(str(env_var), "").strip() if env_var else ""
    if env_val:
        urls = [env_val] + [u for u in urls if u != env_val]

    if chain_cfg.get("logs_url"):
        logs_url = str(chain_cfg["logs_url"]).strip()
    elif env_val:
        logs_url = env_val
    elif chain_key == "ethereum" and cfg_dict.get("eth_logs_rpc_url"):
        logs_url = str(cfg_dict["eth_logs_rpc_url"]).strip()
    else:
        logs_url = DEFAULT_CHAIN_LOGS_RPCS.get(chain_key) or (urls[0] if urls else "")

    return urls, logs_url


def _extract_spl_token_balance(res: Any) -> float | None:
    if not isinstance(res, dict) or "result" not in res:
        return None
    accounts = ((res.get("result") or {}).get("value")) or []
    if not isinstance(accounts, list):
        return None

    total = 0.0
    for acc in accounts:
        if not isinstance(acc, dict):
            continue
        token_amount = (
            (((acc.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
        ).get("tokenAmount") or {}
        ui_amt = to_float(token_amount.get("uiAmount"))
        if ui_amt is None:
            ui_amt = to_float(token_amount.get("uiAmountString"))
        if ui_amt is None:
            raw_amt = to_float(token_amount.get("amount"))
            decimals = token_amount.get("decimals")
            if raw_amt is not None and isinstance(decimals, int):
                ui_amt = raw_amt / (10**decimals)
        if ui_amt is not None:
            total += ui_amt
    return round(total, 6)


def fetch_solana_state(
    watched_addresses: list[dict[str, Any]],
    mint: str | None = None,
    rpc_urls: list[str] | None = None,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    """Fetch Solana slot head and native SOL or SPL token balances for watched addresses."""
    errs = errors if errors is not None else []
    urls = list(rpc_urls) if rpc_urls else list(DEFAULT_CHAIN_RPCS["solana"])

    slot_res = rpc_post(
        urls,
        {"jsonrpc": "2.0", "id": 1, "method": "getSlot"},
        errs,
    )
    raw_slot = slot_res.get("result") if isinstance(slot_res, dict) else None
    slot = int(raw_slot) if isinstance(raw_slot, int) else None

    unit = "SPL" if mint else "SOL"
    records: list[dict[str, Any]] = []
    for idx, entry in enumerate(watched_addresses or []):
        addr = str(entry.get("address") or "").strip()
        label = entry.get("label", addr)
        category = entry.get("category", "other")
        if not addr:
            errs.append("Empty Solana watched address skipped")
            records.append(
                {
                    "label": label,
                    "address": entry.get("address"),
                    "category": category,
                    "balance": None,
                    "unit": unit,
                    "source": "invalid_address",
                }
            )
            continue

        if mint:
            payload = {
                "jsonrpc": "2.0",
                "id": 100 + idx,
                "method": "getTokenAccountsByOwner",
                "params": [addr, {"mint": mint}, {"encoding": "jsonParsed"}],
            }
            res = rpc_post(urls, payload, errs)
            bal = _extract_spl_token_balance(res)
            source = "solana_rpc" if bal is not None else "error"
        else:
            payload = {
                "jsonrpc": "2.0",
                "id": 100 + idx,
                "method": "getBalance",
                "params": [addr],
            }
            res = rpc_post(urls, payload, errs)
            lamports = ((res or {}).get("result") or {}).get("value") if isinstance(res, dict) else None
            lamports_f = to_float(lamports)
            if lamports_f is not None:
                bal = round(lamports_f / 1e9, 9)
                source = "solana_rpc"
            else:
                bal = None
                source = "error"

        records.append(
            {
                "label": label,
                "address": addr,
                "category": category,
                "balance": bal,
                "unit": unit,
                "source": source,
            }
        )

    return {
        "slot": slot,
        "watched_addresses": records,
    }
