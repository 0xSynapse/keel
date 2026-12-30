"""HTTP and JSON-RPC client helpers using Python stdlib and verified TLS."""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_USER_AGENT = "keel-research-terminal/3.2.0"

LOCAL_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})

UNOFFICIAL_HOSTS: frozenset[str] = frozenset(
    {
        "query1.finance.yahoo.com",
        "query2.finance.yahoo.com",
    }
)

DEFAULT_ALLOWLISTED_HOSTS: frozenset[str] = frozenset(
    {
        "api.stlouisfed.org",
        "api.fiscaldata.treasury.gov",
        "markets.newyorkfed.org",
        "data.sec.gov",
        "www.sec.gov",
        "efts.sec.gov",
        "query1.finance.yahoo.com",
        "query2.finance.yahoo.com",
        "api.frankfurter.dev",
        "api.binance.com",
        "coins.llama.fi",
        "api.coingecko.com",
        "api.llama.fi",
        "stablecoins.llama.fi",
        "api.alternative.me",
        "api.github.com",
        "raw.githubusercontent.com",
        "community.starknet.io",
        "forum.zcashcommunity.com",
        "hub.snapshot.org",
        "generativelanguage.googleapis.com",
        "api.openai.com",
        "api.anthropic.com",
        "1rpc.io",
        "ethereum.drpc.org",
        "ethereum-rpc.publicnode.com",
        "arb1.arbitrum.io",
        "arbitrum-one-rpc.publicnode.com",
        "mainnet.base.org",
        "base-rpc.publicnode.com",
        "api.mainnet-beta.solana.com",
        "starknet-mainnet.public.blastapi.io",
        "eth-mainnet.public.blastapi.io",
        "cloudflare-eth.com",
        "rpc.flashbots.net",
        "localhost",
        "127.0.0.1",
        "::1",
    }
)

_POLICY_LOCK = threading.RLock()
_NETWORK_POLICY: dict[str, Any] = {
    "enforce_allowlist": True,
    "allowlisted_hosts": set(DEFAULT_ALLOWLISTED_HOSTS),
    "allow_unofficial_sources": True,
    "allow_custom_llm_hosts": set(),
}


def _normalize_host(host: str | None) -> str:
    if not host:
        return ""
    cleaned = host.strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    return cleaned


def _normalize_host_collection(hosts: list[str] | set[str] | frozenset[str] | None) -> set[str]:
    if not hosts:
        return set()
    out: set[str] = set()
    for item in hosts:
        norm = _normalize_host(str(item))
        if norm:
            out.add(norm)
    return out


def configure_network_policy(
    enforce_allowlist: bool = True,
    allowlisted_hosts: list[str] | set[str] | frozenset[str] | None = None,
    allow_unofficial_sources: bool = True,
    allow_custom_llm_hosts: list[str] | set[str] | frozenset[str] | None = None,
) -> None:
    """Configure runtime fail-closed network egress allowlist and data-source policy."""
    with _POLICY_LOCK:
        _NETWORK_POLICY["enforce_allowlist"] = bool(enforce_allowlist)
        _NETWORK_POLICY["allowlisted_hosts"] = (
            set(DEFAULT_ALLOWLISTED_HOSTS)
            if allowlisted_hosts is None
            else _normalize_host_collection(allowlisted_hosts)
        )
        _NETWORK_POLICY["allow_unofficial_sources"] = bool(allow_unofficial_sources)
        _NETWORK_POLICY["allow_custom_llm_hosts"] = _normalize_host_collection(allow_custom_llm_hosts)


def get_network_policy() -> dict[str, Any]:
    """Return a snapshot of the active network egress policy."""
    with _POLICY_LOCK:
        return {
            "enforce_allowlist": bool(_NETWORK_POLICY["enforce_allowlist"]),
            "allowlisted_hosts": sorted(_NETWORK_POLICY["allowlisted_hosts"]),
            "allow_unofficial_sources": bool(_NETWORK_POLICY["allow_unofficial_sources"]),
            "allow_custom_llm_hosts": sorted(_NETWORK_POLICY["allow_custom_llm_hosts"]),
        }


def _env_llm_base_host() -> str | None:
    raw = (os.environ.get("KEEL_LLM_BASE_URL") or "").strip()
    if not raw:
        return None
    parsed = urllib.parse.urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    host = _normalize_host(parsed.hostname)
    if not host:
        return None
    if scheme == "https" or (scheme == "http" and host in LOCAL_HOSTS):
        return host
    return None


def validate_url_egress(url: str) -> None:
    """Enforce fail-closed scheme, TLS, unofficial-source, and host allowlist policy."""
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = _normalize_host(parsed.hostname)
    if not host:
        raise PermissionError(f"Blocked egress URL with missing hostname: {url!r}")

    if scheme not in {"http", "https"}:
        raise PermissionError(f"Blocked egress URL scheme '{scheme}': only http/https allowed")

    if scheme == "http" and host not in LOCAL_HOSTS:
        raise PermissionError(
            f"Blocked insecure non-local HTTP egress to '{host}'; HTTPS is required for remote hosts"
        )

    with _POLICY_LOCK:
        enforce_allowlist = bool(_NETWORK_POLICY["enforce_allowlist"])
        allow_unofficial = bool(_NETWORK_POLICY["allow_unofficial_sources"])
        effective_hosts = set(_NETWORK_POLICY["allowlisted_hosts"]) | set(
            _NETWORK_POLICY["allow_custom_llm_hosts"]
        )

    if not allow_unofficial and host in UNOFFICIAL_HOSTS:
        raise PermissionError(
            f"Blocked egress to unofficial source host '{host}' (allow_unofficial_sources=False)"
        )

    env_llm_host = _env_llm_base_host()
    if env_llm_host:
        effective_hosts.add(env_llm_host)

    if enforce_allowlist and host not in effective_hosts:
        raise PermissionError(f"Blocked egress to non-allowlisted host '{host}'")


def build_ssl_context() -> ssl.SSLContext:
    """Build a verified SSL context, falling back to macOS system CA bundle if needed."""
    candidates = [
        os.environ.get("SSL_CERT_FILE"),
        "/etc/ssl/cert.pem",
        "/opt/homebrew/etc/ca-certificates/cert.pem",
    ]
    try:
        import certifi  # type: ignore

        candidates.insert(0, certifi.where())
    except ImportError:
        pass
    if ssl.get_default_verify_paths().cafile:
        return ssl.create_default_context()
    for path in candidates:
        if path and pathlib.Path(path).is_file():
            return ssl.create_default_context(cafile=path)
    return ssl.create_default_context()


SSL_CTX = build_ssl_context()


_SENSITIVE_REDIRECT_HEADERS: frozenset[str] = frozenset(
    {"authorization", "proxy-authorization", "x-api-key", "x-goog-api-key", "cookie"}
)


def _url_origin(url: str) -> tuple[str, str, int | None]:
    parsed = urllib.parse.urlparse(url)
    return (
        (parsed.scheme or "").lower(),
        _normalize_host(parsed.hostname),
        parsed.port,
    )


class _AllowlistRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate redirect targets and strip sensitive headers on cross-origin hops."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        validate_url_egress(newurl)
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None and _url_origin(req.full_url) != _url_origin(newurl):
            for hdr_map in (new_req.headers, getattr(new_req, "unredirected_hdrs", {})):
                for key in list(hdr_map.keys()):
                    if key.lower() in _SENSITIVE_REDIRECT_HEADERS:
                        del hdr_map[key]
        return new_req


_ALLOWLIST_OPENER = urllib.request.build_opener(
    _AllowlistRedirectHandler(),
    urllib.request.HTTPSHandler(context=SSL_CTX),
    urllib.request.HTTPHandler(),
)


def _urlopen(req: urllib.request.Request, timeout: int = 20, context: ssl.SSLContext | None = None):
    """Open a URL with redirect allowlist checks, respecting custom SSL contexts."""
    if context is None or context is SSL_CTX:
        return _ALLOWLIST_OPENER.open(req, timeout=timeout)
    opener = urllib.request.build_opener(
        _AllowlistRedirectHandler(),
        urllib.request.HTTPSHandler(context=context),
        urllib.request.HTTPHandler(),
    )
    return opener.open(req, timeout=timeout)


def _final_response_url(resp: Any, fallback: str) -> str:
    getter = getattr(resp, "geturl", None)
    if callable(getter):
        final_url = getter()
        if isinstance(final_url, str) and final_url.strip():
            return final_url
    return fallback


def to_float(val: Any) -> float | None:
    """Convert numeric string/value to float safely."""
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def parse_iso_ts(ts: str | None) -> dt.datetime | None:
    """Parse an ISO-8601 UTC/offset timestamp string."""
    if not ts:
        return None
    try:
        parsed = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def http_get(
    url: str,
    timeout: int = 20,
    as_json: bool = True,
    retries: int = 3,
    user_agent: str = DEFAULT_USER_AGENT,
) -> tuple[Any, str | None]:
    """Perform HTTP GET with egress allowlist check, verified TLS, optional GITHUB_TOKEN, and retries."""
    validate_url_egress(url)
    headers = {"User-Agent": user_agent, "Accept": "*/*"}
    host = _normalize_host(urllib.parse.urlparse(url).hostname)
    if host == "api.github.com":
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token.strip()}"

    req = urllib.request.Request(url, headers=headers)
    last_err: str | None = None
    for attempt in range(retries):
        try:
            with _urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
                validate_url_egress(_final_response_url(resp, url))
                body = resp.read().decode("utf-8", errors="replace")
                return (json.loads(body) if as_json else body), None
        except PermissionError:
            raise
        except urllib.error.HTTPError as exc:
            last_err = f"{url} -> {exc}"
            if exc.code != 429 and not (500 <= exc.code < 600):
                return None, last_err
        except (urllib.error.URLError, TimeoutError) as exc:
            last_err = f"{url} -> {exc}"
        except json.JSONDecodeError as exc:
            return None, f"{url} -> {exc}"
        if attempt < retries - 1:
            time.sleep(1.0 * (attempt + 1))
    return None, last_err


def http_post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    timeout: int = 30,
    retries: int = 3,
) -> tuple[dict[str, Any] | None, str | None]:
    """Perform HTTP POST with JSON payload, fail-closed egress validation, verified TLS, and retries."""
    validate_url_egress(url)
    req_headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": DEFAULT_USER_AGENT,
    }
    if headers:
        for k, v in headers.items():
            req_headers[str(k)] = str(v)

    raw_body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=raw_body, headers=req_headers, method="POST")
    last_err: str | None = None
    for attempt in range(max(1, int(retries))):
        try:
            with _urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
                validate_url_egress(_final_response_url(resp, url))
                text = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(text)
            if not isinstance(parsed, dict):
                return None, f"{url} -> Expected JSON object response"
            return parsed, None
        except PermissionError:
            raise
        except urllib.error.HTTPError as exc:
            last_err = f"{url} -> {exc}"
            if exc.code != 429 and not (500 <= exc.code < 600):
                return None, last_err
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            last_err = f"{url} -> {exc}"
            if isinstance(exc, json.JSONDecodeError):
                return None, last_err
        if attempt < retries - 1:
            time.sleep(1.0 * (attempt + 1))
    return None, last_err


def rpc_post(
    urls: list[str],
    payload: Any,
    errors: list[str],
    timeout: int = 15,
    retries: int = 3,
    fail_fast_403: bool = False,
    require_all_results: bool = True,
    user_agent: str = DEFAULT_USER_AGENT,
) -> Any:
    """POST JSON-RPC payload across candidate endpoints with egress validation and batch checks."""
    for url in urls:
        validate_url_egress(url)
    raw_body = json.dumps(payload).encode("utf-8")
    last_err: str | None = None
    for url in urls:
        for attempt in range(retries):
            req = urllib.request.Request(
                url,
                data=raw_body,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": user_agent,
                    "Accept": "application/json",
                },
            )
            try:
                with _urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
                    validate_url_egress(_final_response_url(resp, url))
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, dict) and data.get("error") is not None:
                    last_err = f"{url} -> RPC error {data['error']}"
                    break
                if isinstance(data, list):
                    valid_items = [x for x in data if isinstance(x, dict) and "result" in x]
                    if not valid_items:
                        last_err = f"{url} -> RPC batch error {str(data)[:180]}"
                        break
                    if require_all_results and isinstance(payload, list) and len(valid_items) < len(payload):
                        last_err = f"{url} -> partial RPC batch ({len(valid_items)}/{len(payload)})"
                        break
                return data
            except PermissionError:
                raise
            except urllib.error.HTTPError as exc:
                last_err = f"{url} -> {exc}"
                if exc.code == 403 and fail_fast_403:
                    break
                if exc.code not in (403, 429) and not (500 <= exc.code < 600):
                    break
            except (urllib.error.URLError, TimeoutError) as exc:
                last_err = f"{url} -> {exc}"
            except json.JSONDecodeError as exc:
                last_err = f"{url} -> {exc}"
                break
            if attempt < retries - 1:
                time.sleep(1.0 * (attempt + 1))
    if last_err:
        errors.append(last_err)
    return None
