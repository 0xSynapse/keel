"""Pluggable asset profile loader and data-source adapters (Crypto & Equities)."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import pathlib
import re
import time
import urllib.parse
from typing import Any

from .http_client import http_get, rpc_post, to_float

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
EQUITY_USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"
EVM_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
USD_QUOTE_SUFFIXES = ("USDT", "USDC", "FDUSD", "TUSD", "BUSD", "USD")


def is_valid_evm_address(addr: str | None) -> bool:
    """Return True if addr is a valid 20-byte hex EVM address."""
    return bool(addr and EVM_ADDR_RE.match(addr.strip()))


def _asset_sort_key(profile: dict[str, Any]) -> tuple[int, str]:
    aid = str(profile.get("id") or "").lower()
    raw_order = profile.get("order")
    order = int(raw_order) if isinstance(raw_order, (int, float)) else 99
    return (order, aid)


def discover_assets(
    assets_dir: pathlib.Path, errors: list[str] | None = None
) -> list[dict[str, Any]]:
    """Return all valid non-template asset profiles found in assets_dir."""
    if not assets_dir.is_dir():
        return []
    profiles: list[dict[str, Any]] = []
    for path in sorted(assets_dir.glob("*.json")):
        if path.name.startswith("_"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            if errors is not None:
                errors.append(f"{path.name} -> invalid JSON ({exc})")
            continue
        if not isinstance(data, dict) or not data.get("id"):
            if errors is not None:
                errors.append(f"{path.name} -> missing required 'id' field")
            continue
        profile = dict(data)
        profile["_source_file"] = path.name
        profiles.append(profile)
    profiles.sort(key=_asset_sort_key)
    return profiles


def load_assets(
    assets_dir: pathlib.Path,
    asset_filter: set[str] | None = None,
    include_disabled_ids: set[str] | None = None,
    errors: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Load enabled asset profiles (plus explicitly requested disabled IDs when allowed)."""
    out: list[dict[str, Any]] = []
    norm_filter = {x.lower() for x in asset_filter} if asset_filter else None
    allow_disabled = {x.lower() for x in include_disabled_ids} if include_disabled_ids else set()
    for profile in discover_assets(assets_dir, errors=errors):
        aid = str(profile["id"]).lower()
        if norm_filter is not None and aid not in norm_filter:
            continue
        if profile.get("enabled") is not True and aid not in allow_disabled:
            continue
        out.append(profile)
    return out


def fetch_equity_quote(
    yahoo_symbol: str, errors: list[str]
) -> dict[str, Any] | None:
    """Fetch equity/ETF quote from Yahoo Finance v8 chart API (query1 with query2 fallback)."""
    qsym = urllib.parse.quote(yahoo_symbol.strip())
    data = None
    last_err: str | None = None
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = f"https://{host}/v8/finance/chart/{qsym}?interval=1d&range=5d"
        raw, err = http_get(url, timeout=12, user_agent=EQUITY_USER_AGENT)
        if err:
            last_err = err
            continue
        if isinstance(raw, dict) and ((raw.get("chart") or {}).get("result") or []):
            data = raw
            break
        last_err = f"{url} -> empty chart result"
    if not data:
        if last_err:
            errors.append(last_err)
        return None

    res0 = data["chart"]["result"][0]
    meta = res0.get("meta") or {}
    quotes = ((res0.get("indicators") or {}).get("quote") or [{}])[0]
    closes = [float(c) for c in (quotes.get("close") or []) if c is not None]

    price = to_float(meta.get("regularMarketPrice"))
    if price is None and closes:
        price = closes[-1]

    # Prefer Yahoo's native regularMarketChangePercent to avoid multi-day holiday/halt drift.
    raw_chg = to_float(meta.get("regularMarketChangePercent"))
    if raw_chg is not None:
        change_1d_pct: float | None = round(raw_chg, 3)
    else:
        prev_close = (
            closes[-2]
            if len(closes) >= 2
            else (to_float(meta.get("previousClose")) or to_float(meta.get("chartPreviousClose")))
        )
        change_1d_pct = (
            round((price / prev_close - 1.0) * 100.0, 3)
            if (price is not None and prev_close is not None and prev_close > 0)
            else None
        )

    mkt_ts_raw = meta.get("regularMarketTime")
    regular_market_time = (
        dt.datetime.fromtimestamp(int(mkt_ts_raw), tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if isinstance(mkt_ts_raw, (int, float))
        else None
    )
    currency = meta.get("currency") or "USD"
    out: dict[str, Any] = {
        "price": price,
        "price_usd": price if currency == "USD" else None,
        "currency": currency,
        "change_24h_pct": change_1d_pct,
        "volume": to_float(meta.get("regularMarketVolume")),
        "fifty_two_week_low": to_float(meta.get("fiftyTwoWeekLow")),
        "fifty_two_week_high": to_float(meta.get("fiftyTwoWeekHigh")),
        "exchange": meta.get("exchangeName"),
        "short_name": meta.get("shortName") or meta.get("longName"),
        "market_state": meta.get("marketState"),
        "regular_market_time": regular_market_time,
        "post_market_price": to_float(meta.get("postMarketPrice")) or to_float(meta.get("fulldayPrice")),
        "source": "yahoo_finance",
    }
    if currency == "GBp":
        out["currency_note"] = "pence (0.01 GBP)"
    return out


def fetch_equity_prices(
    assets: list[dict[str, Any]], errors: list[str]
) -> dict[str, dict[str, Any]]:
    """Fetch quotes for all equity assets in the list."""
    out: dict[str, dict[str, Any]] = {}
    for asset in assets:
        if (asset.get("asset_class") or "crypto").lower() != "equity":
            continue
        aid = str(asset["id"]).lower()
        spot_cfg = asset.get("spot") or {}
        ysym = (spot_cfg.get("yahoo_symbol") or asset.get("symbol") or "").strip()
        if not ysym:
            continue
        quote = fetch_equity_quote(ysym, errors)
        if quote:
            out[aid] = quote
    return out


def _is_usd_pair(binance_symbol: str) -> bool:
    up = binance_symbol.upper()
    return any(up.endswith(s) for s in USD_QUOTE_SUFFIXES)


def verify_crypto_binance(binance_symbol: str) -> dict[str, Any] | None:
    """Verify a single Binance spot ticker and return basic price stats."""
    sym = binance_symbol.strip().upper()
    url = f"https://api.binance.com/api/v3/ticker/24hr?symbol={urllib.parse.quote(sym)}"
    data, _err = http_get(url, timeout=10, retries=2)
    if not isinstance(data, dict) or "lastPrice" not in data:
        return None
    price = to_float(data.get("lastPrice"))
    is_usd = _is_usd_pair(sym)
    out: dict[str, Any] = {
        "symbol": data.get("symbol"),
        "price": price,
        "price_usd": price if is_usd else None,
        "change_24h_pct": to_float(data.get("priceChangePercent")),
        "source": "binance",
    }
    vol = to_float(data.get("quoteVolume"))
    if is_usd:
        out["volume_24h_usd"] = vol
    else:
        out["volume_24h"] = vol
    return out


def fetch_spot_prices(
    assets: list[dict[str, Any]], errors: list[str]
) -> dict[str, dict[str, Any]]:
    """Fetch spot prices with batch-poison isolation for Binance + DeFiLlama + Yahoo."""
    out: dict[str, dict[str, Any]] = {}
    crypto_assets = [a for a in assets if (a.get("asset_class") or "crypto").lower() != "equity"]
    equity_assets = [a for a in assets if (a.get("asset_class") or "crypto").lower() == "equity"]

    sym_to_ids: dict[str, list[str]] = {}
    for asset in crypto_assets:
        aid = str(asset["id"]).lower()
        bsym = ((asset.get("spot") or {}).get("binance_symbol") or "").strip().upper()
        if bsym:
            sym_to_ids.setdefault(bsym, []).append(aid)

    if sym_to_ids:
        encoded = urllib.parse.quote(json.dumps(sorted(sym_to_ids.keys()), separators=(",", ":")))
        bin_url = f"https://api.binance.com/api/v3/ticker/24hr?symbols={encoded}"
        b_data, b_err = http_get(bin_url, timeout=12)
        if b_err or not isinstance(b_data, list):
            if b_err:
                errors.append(b_err)
            # Single bad symbol rejects entire Binance batch; isolate per-symbol fallback.
            for bsym, aids in sym_to_ids.items():
                single = verify_crypto_binance(bsym)
                if single:
                    for aid in aids:
                        out[aid] = dict(single)
        else:
            for row in b_data:
                bsym = (row.get("symbol") or "").upper()
                aids = sym_to_ids.get(bsym) or []
                if not aids:
                    continue
                price = to_float(row.get("lastPrice"))
                vol = to_float(row.get("quoteVolume"))
                is_usd = _is_usd_pair(bsym)
                payload: dict[str, Any] = {
                    "price": price,
                    "price_usd": price if is_usd else None,
                    "change_24h_pct": to_float(row.get("priceChangePercent")),
                    "source": "binance",
                }
                if is_usd:
                    payload["volume_24h_usd"] = vol
                else:
                    payload["volume_24h"] = vol
                for aid in aids:
                    out[aid] = dict(payload)

    llama_to_ids: dict[str, list[str]] = {}
    for asset in crypto_assets:
        aid = str(asset["id"]).lower()
        if aid in out:
            continue
        dl_id = ((asset.get("spot") or {}).get("defillama_id") or "").strip()
        if dl_id:
            llama_to_ids.setdefault(dl_id, []).append(aid)

    if llama_to_ids:
        l_url = "https://coins.llama.fi/prices/current/" + ",".join(llama_to_ids.keys())
        l_data, l_err = http_get(l_url, timeout=12)
        if l_err:
            errors.append(l_err)
        else:
            coins = (l_data or {}).get("coins") or {}
            for ck, aids in llama_to_ids.items():
                if ck in coins:
                    p = to_float(coins[ck].get("price"))
                    for aid in aids:
                        out[aid] = {
                            "price": p,
                            "price_usd": p,
                            "change_24h_pct": None,
                            "volume_24h_usd": None,
                            "source": "defillama",
                        }

    if equity_assets:
        out.update(fetch_equity_prices(equity_assets, errors))
    return out


def fetch_evm_chain_head(
    rpc_urls: list[str], errors: list[str]
) -> tuple[int | None, float | None]:
    """Fetch EVM block number and gas price (gwei) in one JSON-RPC batch."""
    batch = [
        {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []},
        {"jsonrpc": "2.0", "id": 2, "method": "eth_gasPrice", "params": []},
    ]
    res = rpc_post(rpc_urls, batch, errors)
    by_id = {x.get("id"): x for x in (res if isinstance(res, list) else []) if isinstance(x, dict)}
    r_blk = (by_id.get(1) or {}).get("result")
    r_gas = (by_id.get(2) or {}).get("result")
    block_number = int(r_blk, 16) if isinstance(r_blk, str) and r_blk != "0x" else None
    gas_gwei = round(int(r_gas, 16) / 1e9, 3) if isinstance(r_gas, str) and r_gas != "0x" else None
    return block_number, gas_gwei


def fetch_evm_erc20_state(
    contract: str,
    decimals: int,
    watched: list[dict[str, Any]],
    rpc_urls: list[str],
    errors: list[str],
) -> tuple[int | None, list[dict[str, Any]]]:
    """Fetch ERC-20 totalSupply and watched address head balances via JSON-RPC."""
    if not is_valid_evm_address(contract):
        errors.append(f"Invalid ERC-20 contract address: {contract}")
        return None, []

    scale = 10**decimals
    batch: list[dict[str, Any]] = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_call",
            "params": [{"to": contract, "data": "0x18160ddd"}, "latest"],
        }
    ]
    valid_indices: dict[int, int] = {}
    for i, entry in enumerate(watched):
        addr = entry.get("address")
        if not is_valid_evm_address(addr):
            errors.append(f"Invalid watched EVM address skipped: {addr}")
            continue
        call_data = "0x70a08231" + addr.strip()[2:].lower().rjust(64, "0")
        req_id = 100 + i
        valid_indices[i] = req_id
        batch.append(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "eth_call",
                "params": [{"to": contract, "data": call_data}, "latest"],
            }
        )

    res = rpc_post(rpc_urls, batch, errors, require_all_results=True)
    by_id = {x.get("id"): x for x in (res if isinstance(res, list) else []) if isinstance(x, dict)}

    r_sup = (by_id.get(1) or {}).get("result")
    total_supply = round(int(r_sup, 16) / scale) if isinstance(r_sup, str) and r_sup != "0x" else None

    results: list[dict[str, Any]] = []
    for i, entry in enumerate(watched):
        req_id = valid_indices.get(i)
        if req_id is None:
            results.append(
                {
                    "address": entry.get("address"),
                    "label": entry.get("label", entry.get("address")),
                    "category": entry.get("category", "other"),
                    "balance": None,
                    "source": "invalid_address",
                }
            )
            continue
        item = by_id.get(req_id) or {}
        raw_hex = item.get("result")
        if isinstance(raw_hex, str) and raw_hex != "0x":
            bal: float | None = round(int(raw_hex, 16) / scale, 2)
            source = "eth_rpc"
        else:
            bal = None
            source = "error"
            if item.get("error"):
                errors.append(f"balanceOf({entry['address']}) -> {item['error']}")
        results.append(
            {
                "address": entry["address"],
                "label": entry.get("label", entry["address"]),
                "category": entry.get("category", "other"),
                "balance": bal,
                "source": source,
            }
        )
    return total_supply, results


def fetch_evm_erc20_transfers(
    addr: str,
    contract: str,
    decimals: int,
    from_block: int | None,
    to_block: int | None,
    logs_rpc_url: str,
    max_span: int,
    max_chunks: int,
    errors: list[str],
    min_amount: float = 1.0,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Fetch recent non-dust ERC-20 Transfer logs via chunked eth_getLogs."""
    if to_block is None or to_block <= 0:
        return []
    if not is_valid_evm_address(addr) or not is_valid_evm_address(contract):
        return []

    scale = 10**decimals
    pad_addr = "0x" + addr.strip()[2:].lower().rjust(64, "0")
    floor_block = max(0, to_block - max_span * max_chunks + 1, from_block or 0)
    if floor_block > to_block:
        return []

    events: list[dict[str, Any]] = []
    seen_keys: set[tuple[Any, ...]] = set()
    cur_to = to_block
    while cur_to >= floor_block:
        cur_from = max(floor_block, cur_to - max_span + 1)
        chunk_failed = False
        for topics in ([TRANSFER_TOPIC, pad_addr], [TRANSFER_TOPIC, None, pad_addr]):
            req_body = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_getLogs",
                "params": [
                    {
                        "address": contract,
                        "fromBlock": hex(cur_from),
                        "toBlock": hex(cur_to),
                        "topics": topics,
                    }
                ],
            }
            res = rpc_post(
                [logs_rpc_url],
                req_body,
                errors,
                timeout=20,
                retries=1,
                fail_fast_403=True,
                require_all_results=False,
            )
            time.sleep(0.2)
            if not isinstance(res, dict):
                chunk_failed = True
                break
            for log in res.get("result") or []:
                topics_out = log.get("topics") or []
                if len(topics_out) < 3:
                    continue
                amt = round(int(log.get("data") or "0x0", 16) / scale, 2)
                if amt < min_amount:
                    continue
                tx_hash = log.get("transactionHash")
                fr = "0x" + topics_out[1][-40:]
                to = "0x" + topics_out[2][-40:]
                bn = int(log["blockNumber"], 16)
                log_idx = int(log.get("logIndex") or "0x0", 16)
                key = (tx_hash, log_idx)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                events.append(
                    {
                        "tx_hash": tx_hash,
                        "block_number": bn,
                        "log_index": log_idx,
                        "from": fr,
                        "to": to,
                        "amount": amt,
                    }
                )
        if chunk_failed:
            break
        cur_to = cur_from - 1

    # Keep highest-amount / newest transfers within the window after full chunk scan.
    events.sort(key=lambda x: (x["block_number"], x["log_index"]), reverse=True)
    top = events[:limit]
    if not top:
        return []

    unique_bns = sorted({e["block_number"] for e in top})
    blk_batch = [
        {"jsonrpc": "2.0", "id": idx, "method": "eth_getBlockByNumber", "params": [hex(bn), False]}
        for idx, bn in enumerate(unique_bns)
    ]
    blk_res = rpc_post([logs_rpc_url], blk_batch, errors, timeout=15, require_all_results=False)
    bn_ts: dict[int, str] = {}
    if isinstance(blk_res, list):
        blk_by_id = {x.get("id"): x for x in blk_res if isinstance(x, dict)}
        for idx, bn in enumerate(unique_bns):
            ts_hex = ((blk_by_id.get(idx) or {}).get("result") or {}).get("timestamp")
            if isinstance(ts_hex, str) and ts_hex != "0x":
                bn_ts[bn] = dt.datetime.fromtimestamp(int(ts_hex, 16), tz=dt.timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )

    return [
        {
            "tx_hash": e["tx_hash"],
            "timestamp": bn_ts.get(e["block_number"]),
            "block_number": e["block_number"],
            "log_index": e["log_index"],
            "from": e["from"],
            "to": e["to"],
            "amount": e["amount"],
        }
        for e in top
    ]


def extract_status_table_rows(markdown_text: str) -> list[str]:
    """Extract markdown table data rows from ## Status or status-like lines."""
    lines = markdown_text.splitlines()
    in_status = False
    section_rows: list[str] = []
    for line in lines:
        s = line.strip()
        if s.startswith("#"):
            if in_status:
                break
            if re.match(r"^#{1,6}\s+.*status\b", s, re.IGNORECASE):
                in_status = True
            continue
        if in_status and s.startswith("|") and not re.match(r"^\|[\s:\-|]+\|$", s):
            section_rows.append(s)
    if section_rows:
        return section_rows
    pat = re.compile(r"\b(Working|Partial|Not yet|Not started|Planned|Done)\b", re.IGNORECASE)
    return [
        line.strip()
        for line in lines
        if line.strip().startswith("|")
        and not re.match(r"^\|[\s:\-|]+\|$", line.strip())
        and pat.search(line)
    ]


def fetch_github_repo(repo_cfg: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    """Fetch GitHub repo metadata, recent commits, and watched file hashes/status rows."""
    repo = repo_cfg["repo"]
    commits_limit = int(repo_cfg.get("commits_limit", 10))
    watch_files = list(repo_cfg.get("watch_files") or ["README.md"])
    extract_table = bool(repo_cfg.get("extract_status_table", True))

    gh_repo, err = http_get(f"https://api.github.com/repos/{repo}")
    if err:
        errors.append(err)
    branch = (gh_repo or {}).get("default_branch") or "main"

    gh_commits, err = http_get(
        f"https://api.github.com/repos/{repo}/commits?per_page={commits_limit}"
    )
    if err:
        errors.append(err)
    commits = [
        {
            "sha": c.get("sha"),
            "short_sha": (c.get("sha") or "")[:7],
            "date": ((c.get("commit") or {}).get("author") or {}).get("date"),
            "author": ((c.get("commit") or {}).get("author") or {}).get("name")
            or (c.get("author") or {}).get("login"),
            "message": (((c.get("commit") or {}).get("message") or "").splitlines() or [""])[0],
        }
        for c in (gh_commits if isinstance(gh_commits, list) else [])
    ]

    files_out: dict[str, dict[str, Any]] = {}
    readme_sha256: str | None = None
    readme_rows: list[str] = []
    for rel_path in watch_files:
        text, f_err = http_get(
            f"https://raw.githubusercontent.com/{repo}/{branch}/{rel_path}", as_json=False
        )
        if f_err:
            errors.append(f_err)
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest() if text is not None else None
        rows = extract_status_table_rows(text) if (text is not None and extract_table) else []
        files_out[rel_path] = {"sha256": sha, "status_rows": rows}
        if rel_path.upper() == "README.MD":
            readme_sha256 = sha
            readme_rows = rows

    return {
        "repo": repo,
        "default_branch": branch,
        "pushed_at": (gh_repo or {}).get("pushed_at"),
        "size_kb": (gh_repo or {}).get("size"),
        "stars": (gh_repo or {}).get("stargazers_count"),
        "forks": (gh_repo or {}).get("forks_count"),
        "latest_commit_sha": commits[0]["sha"] if commits else None,
        "commits": commits,
        "files": files_out,
        "readme_sha256": readme_sha256,
        "readme_status_rows": readme_rows,
    }


def fetch_discourse_forum(forum_cfg: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    """Fetch Discourse category/latest topics JSON."""
    url = forum_cfg["url"]
    forum_raw, err = http_get(url)
    if err:
        errors.append(err)
    topics = [
        {
            "id": t.get("id"),
            "title": t.get("title"),
            "slug": t.get("slug"),
            "posts_count": t.get("posts_count"),
            "highest_post_number": t.get("highest_post_number"),
            "bumped_at": t.get("bumped_at"),
            "created_at": t.get("created_at"),
            "pinned": bool(t.get("pinned")),
        }
        for t in (((forum_raw or {}).get("topic_list") or {}).get("topics") or [])[:20]
    ]
    return {"url": url, "topics": topics}
