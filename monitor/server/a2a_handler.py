"""Google A2A (Agent-to-Agent) JSON-RPC & SSE streaming handler (pure Python stdlib)."""

from __future__ import annotations

import datetime as dt
import inspect
import json
import pathlib
import queue
import re
import sys
import threading
import uuid
from typing import Any, Iterator

from .auth import AuthContext, RateLimiter

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

PUBLIC_SKILL_NAMES = frozenset(
    {
        "analyze_asset",
        "get_macro_regime",
        "evaluate_position_sizing",
        "compare_assets",
        "red_team_thesis",
        "get_fx_rates",
        "get_watchlist_catalysts",
    }
)

PRIVATE_TOOL_NAMES = frozenset(
    {
        "get_portfolio_state",
        "record_trade_execution",
        "manage_research_thesis",
    }
)

_SKILL_DEFAULTS: dict[str, tuple[list[str], list[str]]] = {
    "analyze_asset": (
        ["research", "valuation", "fundamentals"],
        ["Analyze BTC fundamentals and valuation", "What is NVDA's reverse DCF?"],
    ),
    "get_macro_regime": (
        ["macro", "liquidity", "regime"],
        ["What is the current macro liquidity regime?"],
    ),
    "evaluate_position_sizing": (
        ["risk", "sizing", "kelly"],
        ["Compute Kelly sizing for BTC with 25% weight cap"],
    ),
    "compare_assets": (
        ["ratio", "relative-value", "spread"],
        ["Compare ETH/BTC ratio against historical bands"],
    ),
    "red_team_thesis": (
        ["debate", "red-team", "adversarial"],
        ["Red team my bullish thesis on NVDA"],
    ),
    "get_fx_rates": (
        ["fx", "currencies", "rates"],
        ["Show USD exchange rates for EUR, JPY, and CHF"],
    ),
    "get_watchlist_catalysts": (
        ["catalysts", "calendar", "alerts"],
        ["List upcoming watchlist catalysts in the next 14 days"],
    ),
}

_STOPWORDS = frozenset(
    {
        "A",
        "AN",
        "AND",
        "ARE",
        "AS",
        "AT",
        "BE",
        "BY",
        "FOR",
        "FROM",
        "GET",
        "HOW",
        "I",
        "IN",
        "IS",
        "IT",
        "ME",
        "MY",
        "OF",
        "ON",
        "OR",
        "SHOW",
        "TELL",
        "THE",
        "THIS",
        "TO",
        "WHAT",
        "WITH",
        "ANALYZE",
        "CHECK",
        "DEBATE",
        "RED",
        "TEAM",
        "THESIS",
        "MACRO",
        "FX",
        "USD",
        "RATE",
        "RATES",
        "RATIO",
        "ASSET",
        "STOCK",
        "TOKEN",
        "COIN",
        "PRICE",
        "PLEASE",
        "KELLY",
        "SIZING",
        "SIZE",
    }
)

_CURRENCY_CODES = frozenset({"USD", "EUR", "JPY", "GBP", "CHF", "CNY", "CAD", "AUD", "SGD", "HKD", "KRW"})


def _utc_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _load_db_module() -> Any | None:
    try:
        if __package__ and __package__.startswith("monitor."):
            from ..engine import db  # type: ignore[no-redef]
            return db
        from engine import db  # type: ignore[no-redef]
        return db
    except Exception:
        return None


def _resolve_keel_version() -> str:
    try:
        if __package__ and __package__.startswith("monitor."):
            from ..engine.config import KEEL_VERSION  # type: ignore[no-redef]
        else:
            from engine.config import KEEL_VERSION  # type: ignore[no-redef]
        if isinstance(KEEL_VERSION, str) and KEEL_VERSION.strip():
            return KEEL_VERSION.strip()
    except Exception:
        pass
    return "3.3.0"


def _allow_private(auth: AuthContext) -> bool:
    return bool(auth.role == "owner" and auth.private_api_enabled)


def build_agent_card(base_url: str, service: Any) -> dict[str, Any]:
    """Build A2A Agent Card exposing ONLY public research skills."""
    raw_tools = service.list_tools_for_role("research", private_api_enabled=False) or []
    skills: list[dict[str, Any]] = []
    for tool in raw_tools:
        name = str(tool.get("name") or "")
        if not name or name in PRIVATE_TOOL_NAMES or tool.get("private") or tool.get("visibility") == "private":
            continue
        default_tags, default_examples = _SKILL_DEFAULTS.get(name, (["research"], []))
        skills.append(
            {
                "id": name,
                "name": str(tool.get("title") or name.replace("_", " ").title()),
                "description": str(tool.get("description") or ""),
                "tags": list(tool.get("tags") or default_tags),
                "examples": list(tool.get("examples") or default_examples),
            }
        )

    return {
        "name": "Keel Research Agent",
        "description": (
            "Institutional-grade multi-asset research, macro liquidity regime, "
            "valuation, FX, and adversarial red-team analysis agent."
        ),
        "url": base_url.rstrip("/"),
        "version": _resolve_keel_version(),
        "capabilities": {
            "streaming": True,
            "pushNotifications": False,
        },
        "authentication": {
            "schemes": ["Bearer"],
        },
        "defaultInputModes": ["application/json", "text/plain"],
        "defaultOutputModes": ["application/json", "text/plain"],
        "skills": skills,
    }


class AgentTaskStore:
    """Thread-safe A2A task store backed by Postgres when available with in-memory fallback."""

    def __init__(self, db_url: str | None = None) -> None:
        self._lock = threading.RLock()
        self._tasks: dict[str, dict[str, Any]] = {}
        self._db_url = db_url

    @staticmethod
    def _call_db(fn_name: str, **kwargs: Any) -> Any | None:
        db = _load_db_module()
        if db is None or not hasattr(db, fn_name):
            return None
        fn = getattr(db, fn_name)
        try:
            sig = inspect.signature(fn)
            accepted = {k: v for k, v in kwargs.items() if k in sig.parameters}
            return fn(**accepted)
        except Exception:
            return None

    def create_task(
        self,
        task_id: str | None = None,
        *,
        session_id: str | None = None,
        message: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        tid = task_id or f"task-{uuid.uuid4().hex[:16]}"
        now = _utc_iso()
        history = [dict(message)] if isinstance(message, dict) else []
        meta = dict(metadata or {})
        task: dict[str, Any] = {
            "id": tid,
            "sessionId": session_id or f"sess-{uuid.uuid4().hex[:12]}",
            "status": {
                "state": "submitted",
                "timestamp": now,
            },
            "artifacts": [],
            "history": history,
            "metadata": meta,
        }
        with self._lock:
            self._tasks[tid] = task
        self._call_db(
            "create_agent_task",
            task_id=tid,
            skill=str(meta.get("skill") or "unknown"),
            actor_role=str(meta.get("actor_role") or "research"),
            request_json={"sessionId": task["sessionId"], "message": message, "metadata": meta},
            status="submitted",
            db_url=self._db_url,
        )
        return json.loads(json.dumps(task))

    def update_task(
        self,
        task_id: str,
        *,
        state: str,
        message: dict[str, Any] | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return None
            now = _utc_iso()
            status: dict[str, Any] = {"state": state, "timestamp": now}
            if message is not None:
                status["message"] = message
                task["history"].append(message)
            task["status"] = status
            if artifacts is not None:
                task["artifacts"] = artifacts
            if metadata:
                task["metadata"].update(metadata)
            snapshot = json.loads(json.dumps(task))
        error_msg: str | None = None
        if state == "failed" and isinstance(message, dict):
            parts = message.get("parts") or []
            if parts and isinstance(parts[0], dict):
                error_msg = str(parts[0].get("text") or "") or None
        self._call_db(
            "update_agent_task",
            task_id=task_id,
            status=state,
            result_json=snapshot,
            error=error_msg,
            db_url=self._db_url,
        )
        return snapshot

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is not None:
                return json.loads(json.dumps(task))
        db_row = self._call_db("get_agent_task", task_id=task_id, db_url=self._db_url)
        if not isinstance(db_row, dict):
            return None
        result_json = db_row.get("result_json")
        if isinstance(result_json, dict) and "id" in result_json and "status" in result_json:
            loaded = result_json
        else:
            req_json = db_row.get("request_json") if isinstance(db_row.get("request_json"), dict) else {}
            loaded = {
                "id": str(db_row.get("task_id") or task_id),
                "sessionId": str(req_json.get("sessionId") or ""),
                "status": {
                    "state": str(db_row.get("status") or "submitted"),
                    "timestamp": str(db_row.get("updated_at") or db_row.get("created_at") or _utc_iso()),
                },
                "artifacts": [],
                "history": [req_json["message"]] if isinstance(req_json.get("message"), dict) else [],
                "metadata": dict(req_json.get("metadata") or {"skill": db_row.get("skill")}),
            }
        with self._lock:
            self._tasks[str(loaded.get("id") or task_id)] = json.loads(json.dumps(loaded))
        return json.loads(json.dumps(loaded))

    def cancel_task(self, task_id: str) -> dict[str, Any] | None:
        if self.get_task(task_id) is None:
            return None
        return self.update_task(
            task_id,
            state="canceled",
            message={"role": "agent", "parts": [{"type": "text", "text": "Task canceled."}]},
        )


def _extract_ticker(text: str) -> str | None:
    for match in re.finditer(r"\$?([A-Za-z][A-Za-z0-9._-]{0,11})\b", text):
        raw = match.group(1)
        upper = raw.upper()
        if raw.isupper() and upper not in _STOPWORDS:
            return upper
    return None


def resolve_a2a_invocation(message: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Route an A2A Message (`DataPart` or `TextPart`) to `(skill_name, arguments)`."""
    parts = message.get("parts") if isinstance(message, dict) else None
    if not isinstance(parts, list):
        parts = []

    text_chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        part_type = str(part.get("type") or part.get("kind") or "").lower()
        data_obj = part.get("data")
        if isinstance(data_obj, dict) and (part_type in ("data", "")):
            skill = data_obj.get("skill") or data_obj.get("tool")
            if isinstance(skill, str) and skill.strip():
                args = data_obj.get("arguments")
                if not isinstance(args, dict):
                    args = data_obj.get("args")
                if not isinstance(args, dict):
                    args = {
                        k: v
                        for k, v in data_obj.items()
                        if k not in ("skill", "tool", "arguments", "args")
                    }
                return skill.strip(), dict(args)
        if isinstance(part.get("text"), str):
            text_chunks.append(part["text"])

    if isinstance(message, dict) and isinstance(message.get("text"), str) and not text_chunks:
        text_chunks.append(message["text"])

    text = " ".join(text_chunks).strip()
    lower = text.lower()

    if any(kw in lower for kw in ("macro", "liquidity", "regime")):
        return "get_macro_regime", {}

    if any(kw in lower for kw in ("debate", "red team", "red-team", "red_team")):
        ticker = _extract_ticker(text)
        if not ticker:
            raise ValueError(
                "red_team_thesis requires a ticker in the message, or a DataPart with symbol_or_id"
            )
        args = {"symbol_or_id": ticker}
        if text:
            args["thesis_summary"] = text
        return "red_team_thesis", args

    if any(kw in lower for kw in ("fx", "exchange rate", "currency")):
        found_ccys = [
            tok.upper()
            for tok in re.findall(r"\b[A-Za-z]{3}\b", text)
            if tok.upper() in _CURRENCY_CODES
        ]
        fx_args: dict[str, Any] = {}
        if found_ccys:
            fx_args["currencies"] = list(dict.fromkeys(found_ccys))
        return "get_fx_rates", fx_args

    ratio_match = re.search(r"\b([A-Za-z0-9._-]{2,10})/([A-Za-z0-9._-]{2,10})\b", text)
    if "ratio" in lower or ratio_match:
        if ratio_match:
            return "compare_assets", {
                "base": ratio_match.group(1).upper(),
                "quote": ratio_match.group(2).upper(),
            }
        return "compare_assets", {}

    if any(kw in lower for kw in ("catalyst", "calendar", "alert")):
        return "get_watchlist_catalysts", {}

    if any(kw in lower for kw in ("sizing", "kelly", "position size")):
        raise ValueError(
            "evaluate_position_sizing requires a DataPart with symbol_or_id, win_prob, upside, and downside"
        )

    ticker = _extract_ticker(text)
    if ticker:
        return "analyze_asset", {"symbol_or_id": ticker}
    raise ValueError("analyze_asset requires a ticker in the message, or a DataPart with symbol_or_id")


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _task_owned_by(task: dict[str, Any], auth: AuthContext) -> bool:
    """Return True when the authenticated caller may read or cancel this task."""
    meta = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
    owner_key = str(meta.get("actor_key_id") or "").strip()
    if owner_key:
        return owner_key == str(auth.key_id or "")
    return auth.role == "owner"


def _is_tool_visible(service: Any, auth: AuthContext, skill: str) -> bool:
    allow_priv = _allow_private(auth)
    visible = service.list_tools_for_role(auth.role, private_api_enabled=allow_priv) or []
    for tool in visible:
        name = str(tool.get("name") or "")
        if name != skill:
            continue
        if not allow_priv and (
            name in PRIVATE_TOOL_NAMES or tool.get("private") or tool.get("visibility") == "private"
        ):
            return False
        return True
    return False


def _build_artifacts(res: dict[str, Any]) -> list[dict[str, Any]]:
    summary = str(res.get("summary") or "")
    return [
        {
            "name": "research-result",
            "parts": [
                {"type": "text", "text": summary},
                {"type": "data", "data": res},
            ],
        }
    ]


def handle_a2a_jsonrpc(
    payload: dict[str, Any],
    service: Any,
    auth: AuthContext,
    task_store: AgentTaskStore,
    limiter: RateLimiter | None = None,
) -> tuple[dict[str, Any], int]:
    """Handle A2A JSON-RPC requests (`tasks/send`, `tasks/get`, `tasks/cancel`)."""
    if not isinstance(payload, dict):
        return _jsonrpc_error(None, -32600, "Invalid Request"), 400

    if auth.invalid:
        return _jsonrpc_error(payload.get("id"), -32001, "Unauthorized"), 401

    req_id = payload.get("id")
    method = payload.get("method")
    params = payload.get("params") or {}

    if not isinstance(method, str) or not isinstance(params, dict):
        return _jsonrpc_error(req_id, -32600, "Invalid Request"), 400

    if method == "tasks/get":
        task_id = params.get("id")
        if not isinstance(task_id, str) or not task_id:
            return _jsonrpc_error(req_id, -32602, "Task id is required"), 200
        task = task_store.get_task(task_id)
        if task is None or not _task_owned_by(task, auth):
            return _jsonrpc_error(req_id, -32001, "Task not found"), 200
        return _jsonrpc_result(req_id, task), 200

    if method == "tasks/cancel":
        task_id = params.get("id")
        if not isinstance(task_id, str) or not task_id:
            return _jsonrpc_error(req_id, -32602, "Task id is required"), 200
        existing = task_store.get_task(task_id)
        if existing is None or not _task_owned_by(existing, auth):
            return _jsonrpc_error(req_id, -32001, "Task not found"), 200
        task = task_store.cancel_task(task_id)
        if task is None:
            return _jsonrpc_error(req_id, -32001, "Task not found"), 200
        return _jsonrpc_result(req_id, task), 200

    if method == "tasks/send":
        message = params.get("message")
        if not isinstance(message, dict):
            return _jsonrpc_error(req_id, -32602, "params.message must be an object"), 200

        try:
            skill, arguments = resolve_a2a_invocation(message)
        except ValueError as exc:
            return _jsonrpc_error(req_id, -32602, str(exc)), 422
        if not _is_tool_visible(service, auth, skill):
            return _jsonrpc_error(req_id, -32601, "Tool not found or unauthorized"), 200

        if skill == "red_team_thesis" and limiter is not None:
            if not limiter.check_debate_limit(auth.key_id):
                return _jsonrpc_error(req_id, -32029, "Rate limit or daily debate cap exceeded"), 429

        task = task_store.create_task(
            params.get("id"),
            session_id=params.get("sessionId"),
            message=message,
            metadata={"skill": skill, "actor_key_id": auth.key_id, "actor_role": auth.role},
        )
        task_id = task["id"]
        task_store.update_task(task_id, state="working")

        try:
            res = service.dispatch_tool(
                auth.role,
                skill,
                arguments,
                private_api_enabled=_allow_private(auth),
            )
        except PermissionError:
            task_store.update_task(
                task_id,
                state="failed",
                message={"role": "agent", "parts": [{"type": "text", "text": "Unauthorized"}]},
            )
            return _jsonrpc_error(req_id, -32003, "Unauthorized"), 403
        except ValueError as exc:
            task_store.update_task(
                task_id,
                state="failed",
                message={"role": "agent", "parts": [{"type": "text", "text": str(exc)}]},
            )
            return _jsonrpc_error(req_id, -32602, str(exc)), 422
        except Exception as exc:
            task_store.update_task(
                task_id,
                state="failed",
                message={"role": "agent", "parts": [{"type": "text", "text": str(exc)}]},
            )
            return _jsonrpc_error(req_id, -32603, f"Internal error: {exc}"), 500

        ok = bool(res.get("ok", True))
        summary = str(res.get("summary") or "")
        final_state = "completed" if ok else "failed"
        updated = task_store.update_task(
            task_id,
            state=final_state,
            message={"role": "agent", "parts": [{"type": "text", "text": summary}]},
            artifacts=_build_artifacts(res),
        )
        return _jsonrpc_result(req_id, updated or task), 200

    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}"), 200


def _sse_frame(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, default=str)}\n\n"


def stream_a2a_send_subscribe(
    payload: dict[str, Any],
    service: Any,
    auth: AuthContext,
    task_store: AgentTaskStore,
    limiter: RateLimiter | None = None,
) -> Iterator[str]:
    """Yield SSE `data: {...}\\n\\n` frames for A2A `tasks/sendSubscribe`."""
    req_id = payload.get("id") if isinstance(payload, dict) else None
    params = (payload.get("params") or {}) if isinstance(payload, dict) else {}
    message = params.get("message") if isinstance(params, dict) else None

    if auth.invalid:
        yield _sse_frame(_jsonrpc_error(req_id, -32001, "Unauthorized"))
        return

    if not isinstance(message, dict):
        yield _sse_frame(_jsonrpc_error(req_id, -32602, "params.message must be an object"))
        return

    try:
        skill, arguments = resolve_a2a_invocation(message)
    except ValueError as exc:
        yield _sse_frame(_jsonrpc_error(req_id, -32602, str(exc)))
        return
    if not _is_tool_visible(service, auth, skill):
        yield _sse_frame(_jsonrpc_error(req_id, -32601, "Tool not found or unauthorized"))
        return

    if skill == "red_team_thesis" and limiter is not None:
        if not limiter.check_debate_limit(auth.key_id):
            yield _sse_frame(_jsonrpc_error(req_id, -32029, "Rate limit or daily debate cap exceeded"))
            return

    task = task_store.create_task(
        params.get("id"),
        session_id=params.get("sessionId"),
        message=message,
        metadata={"skill": skill, "actor_key_id": auth.key_id},
    )
    task_id = task["id"]

    yield _sse_frame(
        _jsonrpc_result(
            req_id,
            {
                "id": task_id,
                "status": task["status"],
                "final": False,
            },
        )
    )

    working = task_store.update_task(task_id, state="working") or task
    yield _sse_frame(
        _jsonrpc_result(
            req_id,
            {
                "id": task_id,
                "status": working["status"],
                "final": False,
            },
        )
    )

    events_q: queue.Queue[tuple[str, Any]] = queue.Queue()

    def _progress_cb(event: Any) -> None:
        events_q.put(("progress", event))

    def _worker() -> None:
        try:
            res = service.dispatch_tool(
                auth.role,
                skill,
                arguments,
                private_api_enabled=_allow_private(auth),
                progress_cb=_progress_cb,
            )
            events_q.put(("result", res))
        except Exception as exc:
            events_q.put(("error", exc))
        finally:
            events_q.put(("done", None))

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()

    while True:
        kind, item = events_q.get()
        if kind == "done":
            break
        if kind == "progress":
            msg_text = item if isinstance(item, str) else json.dumps(item, default=str)
            yield _sse_frame(
                _jsonrpc_result(
                    req_id,
                    {
                        "id": task_id,
                        "status": {
                            "state": "working",
                            "timestamp": _utc_iso(),
                            "message": {"role": "agent", "parts": [{"type": "text", "text": msg_text}]},
                        },
                        "progress": item,
                        "final": False,
                    },
                )
            )
        elif kind == "error":
            err_text = str(item)
            failed = task_store.update_task(
                task_id,
                state="failed",
                message={"role": "agent", "parts": [{"type": "text", "text": err_text}]},
            )
            yield _sse_frame(
                _jsonrpc_result(
                    req_id,
                    {
                        "id": task_id,
                        "status": (failed or {}).get("status", {"state": "failed", "timestamp": _utc_iso()}),
                        "final": True,
                    },
                )
            )
        elif kind == "result":
            res = item if isinstance(item, dict) else {"ok": True, "summary": str(item), "data": {}, "meta": {}}
            ok = bool(res.get("ok", True))
            summary = str(res.get("summary") or "")
            final_state = "completed" if ok else "failed"
            artifacts = _build_artifacts(res)
            updated = task_store.update_task(
                task_id,
                state=final_state,
                message={"role": "agent", "parts": [{"type": "text", "text": summary}]},
                artifacts=artifacts,
            )
            yield _sse_frame(
                _jsonrpc_result(
                    req_id,
                    {
                        "id": task_id,
                        "artifact": artifacts[0],
                        "artifacts": artifacts,
                        "status": (updated or {}).get(
                            "status", {"state": final_state, "timestamp": _utc_iso()}
                        ),
                        "final": True,
                    },
                )
            )

    thread.join(timeout=1.0)
