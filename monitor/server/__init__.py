"""Keel Agent Server protocols, authentication, and lazy HTTP app factory.

Zero third-party imports at module import time so the core `keel` CLI remains
100% zero-dependency. FastAPI and Uvicorn are imported lazily inside
`server.app.create_app()` and `server.app.run_server()`.
"""

from __future__ import annotations

from .a2a_handler import (
    AgentTaskStore,
    build_agent_card,
    handle_a2a_jsonrpc,
    resolve_a2a_invocation,
    stream_a2a_send_subscribe,
)
from .app import create_app, run_server
from .auth import (
    AuthConfig,
    AuthContext,
    DailyBudgetTracker,
    RateLimitExceeded,
    RateLimiter,
    SlidingWindowRateLimiter,
    authenticate_headers,
    authenticate_token,
    extract_token,
)
from .mcp_handler import handle_mcp_request

__all__ = [
    "AgentTaskStore",
    "AuthConfig",
    "AuthContext",
    "DailyBudgetTracker",
    "RateLimitExceeded",
    "RateLimiter",
    "SlidingWindowRateLimiter",
    "authenticate_headers",
    "authenticate_token",
    "build_agent_card",
    "create_app",
    "extract_token",
    "handle_a2a_jsonrpc",
    "handle_mcp_request",
    "resolve_a2a_invocation",
    "run_server",
    "stream_a2a_send_subscribe",
]
