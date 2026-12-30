"""MCP Streamable HTTP JSON-RPC 2.0 protocol handler (pure Python stdlib)."""

from __future__ import annotations

import json
from typing import Any

from .auth import AuthContext, RateLimiter

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
PRIVATE_TOOL_NAMES = frozenset(
    {
        "get_portfolio_state",
        "record_trade_execution",
        "manage_research_thesis",
    }
)

MCP_RESOURCES: tuple[dict[str, str], ...] = (
    {
        "uri": "keel://macro/latest",
        "name": "Latest Macro Regime",
        "description": "Latest Keel macro liquidity and regime snapshot.",
        "mimeType": "application/json",
    },
    {
        "uri": "keel://watchlist/catalysts",
        "name": "Watchlist Catalysts",
        "description": "Upcoming watchlist catalysts, earnings/protocol events, and alerts.",
        "mimeType": "application/json",
    },
    {
        "uri": "keel://eval/scorecard",
        "name": "Online Evaluation Scorecard",
        "description": "Public online evaluation scorecard for tracked debates and eval runs.",
        "mimeType": "application/json",
    },
)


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


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _allow_private(auth: AuthContext) -> bool:
    return bool(auth.role == "owner" and auth.private_api_enabled)


def _visible_tools(service: Any, auth: AuthContext) -> list[dict[str, Any]]:
    allow_priv = _allow_private(auth)
    raw = service.list_tools_for_role(auth.role, private_api_enabled=allow_priv) or []
    visible: list[dict[str, Any]] = []
    for tool in raw:
        name = str(tool.get("name") or "")
        if not name:
            continue
        if not allow_priv and (name in PRIVATE_TOOL_NAMES or tool.get("private") or tool.get("visibility") == "private"):
            continue
        visible.append(tool)
    return visible


def _to_mcp_tool(tool: dict[str, Any]) -> dict[str, Any]:
    schema = (
        tool.get("inputSchema")
        or tool.get("input_schema")
        or tool.get("parameters")
        or {"type": "object", "properties": {}}
    )
    return {
        "name": tool["name"],
        "description": str(tool.get("description") or ""),
        "inputSchema": schema,
    }


def handle_mcp_request(
    payload: dict[str, Any],
    service: Any,
    auth: AuthContext,
    limiter: RateLimiter | None = None,
) -> tuple[dict[str, Any] | None, int]:
    """Process one MCP JSON-RPC 2.0 request and return `(response_body, http_status)`."""
    if not isinstance(payload, dict):
        return _jsonrpc_error(None, -32600, "Invalid Request"), 400

    if auth.invalid:
        return _jsonrpc_error(payload.get("id"), -32001, "Unauthorized"), 401

    method = payload.get("method")
    req_id = payload.get("id")
    params = payload.get("params")

    if not isinstance(method, str) or not method:
        return _jsonrpc_error(req_id, -32600, "Invalid Request"), 400

    if method == "notifications/initialized" or (method.startswith("notifications/") and req_id is None):
        return None, 202

    if params is None:
        params = {}
    elif not isinstance(params, dict):
        return _jsonrpc_error(req_id, -32602, "Invalid params: expected object"), 200

    if method == "initialize":
        requested_ver = params.get("protocolVersion")
        proto_ver = requested_ver if requested_ver in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
        return (
            _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": proto_ver,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False},
                    },
                    "serverInfo": {"name": "keel", "version": _resolve_keel_version()},
                },
            ),
            200,
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {}), 200

    if method == "tools/list":
        tools = [_to_mcp_tool(t) for t in _visible_tools(service, auth)]
        return _jsonrpc_result(req_id, {"tools": tools}), 200

    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(tool_name, str) or not tool_name or not isinstance(arguments, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: name and dict arguments required"), 200

        visible_names = {t["name"] for t in _visible_tools(service, auth)}
        if tool_name not in visible_names:
            # Uniform -32601 avoids leaking existence of private tools to unauthorized callers.
            return _jsonrpc_error(req_id, -32601, "Tool not found or unauthorized"), 200

        if tool_name == "red_team_thesis" and limiter is not None:
            if not limiter.check_debate_limit(auth.key_id):
                return _jsonrpc_error(req_id, -32029, "Rate limit or daily debate cap exceeded"), 429

        try:
            res = service.dispatch_tool(
                auth.role,
                tool_name,
                arguments,
                private_api_enabled=_allow_private(auth),
            )
        except PermissionError:
            return _jsonrpc_error(req_id, -32601, "Tool not found or unauthorized"), 200
        except ValueError as exc:
            return _jsonrpc_error(req_id, -32602, str(exc)), 200
        except Exception as exc:
            return _jsonrpc_error(req_id, -32603, f"Internal error: {exc}"), 500

        summary = str(res.get("summary") or "")
        is_error = not bool(res.get("ok", True))
        return (
            _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": summary}],
                    "structuredContent": res,
                    "isError": is_error,
                },
            ),
            200,
        )

    if method == "resources/list":
        return _jsonrpc_result(req_id, {"resources": list(MCP_RESOURCES)}), 200

    if method == "resources/read":
        uri = params.get("uri")
        if uri == "keel://macro/latest":
            tool_name = "get_macro_regime"
        elif uri == "keel://watchlist/catalysts":
            tool_name = "get_watchlist_catalysts"
        elif uri == "keel://eval/scorecard":
            try:
                if hasattr(service, "get_public_eval_scorecard"):
                    res = service.get_public_eval_scorecard()
                else:
                    res = {
                        "ok": True,
                        "summary": "No evaluation runs recorded yet.",
                        "data": {"total_tracked_debates": 0},
                        "meta": {},
                    }
            except Exception as exc:
                return _jsonrpc_error(req_id, -32603, f"Internal error: {exc}"), 500
            payload_data = res.get("data", res) if isinstance(res, dict) else res
            return (
                _jsonrpc_result(
                    req_id,
                    {
                        "contents": [
                            {
                                "uri": uri,
                                "mimeType": "application/json",
                                "text": json.dumps(payload_data, default=str),
                            }
                        ]
                    },
                ),
                200,
            )
        else:
            return _jsonrpc_error(req_id, -32002, f"Resource not found: {uri}"), 200

        try:
            res = service.dispatch_tool(
                auth.role,
                tool_name,
                {},
                private_api_enabled=_allow_private(auth),
            )
        except PermissionError:
            return _jsonrpc_error(req_id, -32601, "Resource unauthorized"), 200
        except Exception as exc:
            return _jsonrpc_error(req_id, -32603, f"Internal error: {exc}"), 500

        payload_data = res.get("data", res) if isinstance(res, dict) else res
        return (
            _jsonrpc_result(
                req_id,
                {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": "application/json",
                            "text": json.dumps(payload_data, default=str),
                        }
                    ]
                },
            ),
            200,
        )

    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}"), 200
