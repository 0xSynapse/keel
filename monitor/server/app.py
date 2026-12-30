"""FastAPI HTTP server exposing REST, MCP Streamable HTTP, and A2A endpoints.

FastAPI and Uvicorn are imported lazily inside `create_app()` and `run_server()`
so that importing `server` or running the `keel` CLI requires zero third-party
dependencies.
"""


import inspect
import pathlib
import sys
from typing import Any

from .a2a_handler import (
    AgentTaskStore,
    build_agent_card,
    handle_a2a_jsonrpc,
    resolve_a2a_invocation,
    stream_a2a_send_subscribe,
)
from .auth import AuthConfig, AuthContext, RateLimiter, authenticate_headers
from .mcp_handler import handle_mcp_request

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

_INSTALL_HINT = (
    "FastAPI/Uvicorn not installed. Run: pip install -e '.[server]' (from source), "
    "pip install 'keel-terminal[server]', or use docker compose up"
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
    return "3.2.0"


def _build_default_service(config_path: str | None = None) -> Any:
    try:
        if __package__ and __package__.startswith("monitor."):
            from ..service.facade import KeelService  # type: ignore[no-redef]
        else:
            from service.facade import KeelService  # type: ignore[no-redef]
    except ImportError as exc:
        raise RuntimeError(f"KeelService unavailable: {exc}") from exc

    if config_path is not None:
        try:
            sig = inspect.signature(KeelService)
            if "config_path" in sig.parameters:
                return KeelService(config_path=config_path)
        except Exception:
            pass
    return KeelService()


def _parse_bool_query(val: str | bool | None) -> bool | None:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    return val.strip().lower() in ("1", "true", "yes")


def create_app(
    service: Any = None,
    auth_config: AuthConfig | None = None,
    task_store: AgentTaskStore | None = None,
    limiter: RateLimiter | None = None,
) -> Any:
    """Create the FastAPI ASGI application with REST, MCP, and A2A routes."""
    try:
        from fastapi import FastAPI, HTTPException, Request, Response
        from fastapi.responses import JSONResponse, StreamingResponse
    except ImportError as exc:
        raise RuntimeError(_INSTALL_HINT) from exc

    cfg = auth_config or AuthConfig.from_env()
    svc = service if service is not None else _build_default_service()
    store = task_store if task_store is not None else AgentTaskStore(db_url=cfg.db_url)
    rate_limiter = limiter if limiter is not None else RateLimiter(cfg)

    version = _resolve_keel_version()
    app = FastAPI(title="Keel Research & Portfolio Server", version=version)

    def _auth_required(request: Request) -> AuthContext:
        auth = authenticate_headers(request.headers, cfg)
        if auth.invalid or not auth.is_authenticated:
            raise HTTPException(status_code=401, detail="Unauthorized")
        if not rate_limiter.check_request_limit(auth.key_id, cfg.rate_limit_rpm):
            raise HTTPException(status_code=429, detail="Rate limit exceeded")
        return auth

    def _private_auth_required(request: Request) -> AuthContext:
        auth = authenticate_headers(request.headers, cfg)
        if auth.invalid:
            raise HTTPException(status_code=401, detail="Unauthorized")
        if not cfg.private_api_enabled:
            raise HTTPException(status_code=404, detail="Not Found")
        if not auth.is_authenticated:
            raise HTTPException(status_code=401, detail="Unauthorized")
        if not rate_limiter.check_request_limit(auth.key_id, cfg.rate_limit_rpm):
            raise HTTPException(status_code=429, detail="Rate limit exceeded")
        if auth.role != "owner":
            raise HTTPException(status_code=403, detail="Owner role required")
        return auth

    def _dispatch(
        auth: AuthContext,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            return svc.dispatch_tool(
                auth.role,
                tool_name,
                arguments or {},
                private_api_enabled=bool(auth.private_api_enabled and auth.role == "owner"),
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc) or "Forbidden") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc) or "Validation error") from exc

    async def _read_json_dict(request: Request) -> dict[str, Any]:
        raw = await request.body()
        if not raw:
            return {}
        try:
            parsed = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Invalid JSON body: {exc}") from exc
        if not isinstance(parsed, dict):
            raise HTTPException(status_code=422, detail="JSON body must be an object")
        return parsed

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": version,
        }

    @app.get("/v1/eval/scorecard")
    async def eval_scorecard(request: Request) -> dict[str, Any]:
        _auth_required(request)
        if hasattr(svc, "get_public_eval_scorecard"):
            return svc.get_public_eval_scorecard()
        return {
            "ok": True,
            "summary": "No evaluation runs recorded yet.",
            "data": {"total_tracked_debates": 0},
            "meta": {},
        }

    @app.get("/.well-known/agent.json")
    @app.get("/.well-known/agent-card.json")
    async def agent_card(request: Request) -> dict[str, Any]:
        return build_agent_card(str(request.base_url).rstrip("/"), svc)

    @app.post("/v1/research/analyze")
    async def research_analyze(request: Request) -> dict[str, Any]:
        auth = _auth_required(request)
        body = await _read_json_dict(request)
        return _dispatch(auth, "analyze_asset", body)

    @app.get("/v1/macro/regime")
    async def macro_regime(
        request: Request,
        include_history_days: int | None = None,
        days: int | None = None,
    ) -> dict[str, Any]:
        auth = _auth_required(request)
        args: dict[str, Any] = {}
        hist_days = include_history_days if include_history_days is not None else days
        if hist_days is not None:
            args["include_history_days"] = hist_days
        return _dispatch(auth, "get_macro_regime", args)

    @app.post("/v1/risk/sizing")
    async def risk_sizing(request: Request) -> dict[str, Any]:
        auth = _auth_required(request)
        body = await _read_json_dict(request)
        return _dispatch(auth, "evaluate_position_sizing", body)

    @app.get("/v1/research/ratio")
    async def research_ratio(
        request: Request,
        base: str,
        quote: str,
        low: float | None = None,
        high: float | None = None,
    ) -> dict[str, Any]:
        auth = _auth_required(request)
        args: dict[str, Any] = {"base": base, "quote": quote}
        if low is not None:
            args["low"] = low
        if high is not None:
            args["high"] = high
        return _dispatch(auth, "compare_assets", args)

    @app.post("/v1/research/debate")
    async def research_debate(request: Request) -> dict[str, Any]:
        auth = _auth_required(request)
        if not rate_limiter.check_debate_limit(
            auth.key_id, cfg.debate_rate_limit_rph, cfg.daily_debate_cap, db_url=cfg.db_url
        ):
            raise HTTPException(status_code=429, detail="Debate rate limit or daily cap exceeded")
        body = await _read_json_dict(request)
        return _dispatch(auth, "red_team_thesis", body)

    @app.get("/v1/fx/rates")
    async def fx_rates(
        request: Request,
        base_currency: str | None = None,
        currencies: str | None = None,
        refresh: str | None = None,
    ) -> dict[str, Any]:
        auth = _auth_required(request)
        args: dict[str, Any] = {}
        if base_currency:
            args["base_currency"] = base_currency
        if currencies:
            args["currencies"] = [c.strip() for c in currencies.split(",") if c.strip()]
        parsed_refresh = _parse_bool_query(refresh)
        if parsed_refresh is not None:
            args["refresh"] = parsed_refresh
        return _dispatch(auth, "get_fx_rates", args)

    @app.get("/v1/research/catalysts")
    async def research_catalysts(
        request: Request,
        days: int | None = None,
        asset_class: str | None = None,
    ) -> dict[str, Any]:
        auth = _auth_required(request)
        args: dict[str, Any] = {}
        if days is not None:
            args["days"] = days
        if asset_class:
            args["asset_class"] = asset_class
        return _dispatch(auth, "get_watchlist_catalysts", args)

    @app.get("/v1/portfolio")
    async def portfolio_state(
        request: Request,
        book_id: str | None = None,
        base_currency: str | None = None,
        weights_only: str | None = None,
        include_rebalance: str | None = None,
    ) -> dict[str, Any]:
        auth = _private_auth_required(request)
        args: dict[str, Any] = {}
        if book_id:
            args["book_id"] = book_id
        if base_currency:
            args["base_currency"] = base_currency
        parsed_wo = _parse_bool_query(weights_only)
        if parsed_wo is not None:
            args["weights_only"] = parsed_wo
        parsed_reb = _parse_bool_query(include_rebalance)
        if parsed_reb is not None:
            args["include_rebalance"] = parsed_reb
        return _dispatch(auth, "get_portfolio_state", args)

    @app.post("/v1/portfolio/trades")
    async def portfolio_trades(request: Request) -> dict[str, Any]:
        auth = _private_auth_required(request)
        body = await _read_json_dict(request)
        return _dispatch(auth, "record_trade_execution", body)

    @app.post("/v1/portfolio/thesis")
    async def portfolio_thesis(request: Request) -> dict[str, Any]:
        auth = _private_auth_required(request)
        body = await _read_json_dict(request)
        return _dispatch(auth, "manage_research_thesis", body)

    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> Response:
        auth = _auth_required(request)
        payload = await _read_json_dict(request)
        body, status = handle_mcp_request(payload, svc, auth, limiter=rate_limiter)
        if body is None:
            return Response(status_code=status)
        return JSONResponse(content=body, status_code=status)

    @app.post("/a2a")
    async def a2a_endpoint(request: Request) -> Response:
        auth = _auth_required(request)
        payload = await _read_json_dict(request)
        if payload.get("method") == "tasks/sendSubscribe":
            req_id = payload.get("id")
            params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
            message = params.get("message") if isinstance(params, dict) else None
            if not isinstance(message, dict):
                return JSONResponse(
                    content={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": "params.message must be an object"},
                    },
                    status_code=422,
                )
            try:
                resolve_a2a_invocation(message)
            except ValueError as exc:
                return JSONResponse(
                    content={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": str(exc) or "Validation error"},
                    },
                    status_code=422,
                )
            return StreamingResponse(
                stream_a2a_send_subscribe(payload, svc, auth, store, limiter=rate_limiter),
                media_type="text/event-stream",
            )
        body, status = handle_a2a_jsonrpc(payload, svc, auth, store, limiter=rate_limiter)
        return JSONResponse(content=body, status_code=status)

    return app


def run_server(
    host: str = "127.0.0.1",
    port: int = 8080,
    config_path: str | None = None,
    enable_private_api: bool = False,
    reload: bool = False,
) -> None:
    """Start the Uvicorn ASGI server for Keel."""
    try:
        import uvicorn
    except ImportError as exc:
        raise RuntimeError(_INSTALL_HINT) from exc

    import os

    if config_path:
        os.environ["KEEL_CONFIG"] = str(config_path)
    if enable_private_api:
        os.environ["KEEL_ENABLE_PRIVATE_API"] = "true"

    base_cfg = AuthConfig.from_env()
    if enable_private_api and not base_cfg.private_api_enabled:
        auth_cfg = AuthConfig(
            public_keys=base_cfg.public_keys,
            owner_keys=base_cfg.owner_keys,
            private_api_enabled=True,
            rate_limit_rpm=base_cfg.rate_limit_rpm,
            debate_rate_limit_rph=base_cfg.debate_rate_limit_rph,
            daily_debate_cap=base_cfg.daily_debate_cap,
            db_url=base_cfg.db_url,
        )
    else:
        auth_cfg = base_cfg

    if not auth_cfg.public_keys and not auth_cfg.owner_keys:
        raise RuntimeError(
            "KEEL_PUBLIC_API_KEYS is required to start keel serve. "
            "Set at least one public API key, for example: "
            "export KEEL_PUBLIC_API_KEYS='research-token-change-me'"
        )

    if reload:
        uvicorn.run("server.app:create_app", factory=True, host=host, port=port, reload=True)
        return

    svc = _build_default_service(config_path=config_path)
    app = create_app(service=svc, auth_config=auth_cfg)
    uvicorn.run(app, host=host, port=port)
