"""HTTP and JSON-RPC client helpers using Python stdlib and verified TLS."""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_USER_AGENT = "crypto-portfolio-monitor/2.0"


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
    """Perform HTTP GET with verified TLS, optional GITHUB_TOKEN, and retries."""
    headers = {"User-Agent": user_agent, "Accept": "*/*"}
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host == "api.github.com":
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token.strip()}"

    req = urllib.request.Request(url, headers=headers)
    last_err: str | None = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                return (json.loads(body) if as_json else body), None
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
    """POST JSON-RPC payload across candidate endpoints with batch completeness checks."""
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
                with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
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
