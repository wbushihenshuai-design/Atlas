"""mcp service composition (loopback 8108).

Wave 1 posture (INTEGRATION-NOTES #8): remote MCP/marketplace installs stay
DISABLED pending the signing/trust policy decision, so this service starts
with ZERO registered servers. The MCPRouter/MCPHealth public surface is
mounted verbatim; with zero providers the app-level ready is vacuously ready
(valid config, nothing to probe) and says so explicitly. Once servers are
registered, MCPHealth.ready() governs readiness unchanged.

uvicorn --factory deploy.compose.mcp_app:create_app
"""
from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from deploy.compose.common import env, iso_now

from services.mcp.client import MCPClient
from services.mcp.errors import MCPError
from services.mcp.models import MCPClientConfig
from services.mcp.router import MCPHealth, MCPRouter

_ERROR_STATUS = {"VALIDATION_FAILED": 400, "CONFLICT": 409, "CANCELLED": 409,
                 "UPSTREAM_TIMEOUT": 504, "UPSTREAM_UNAVAILABLE": 503, "INTERNAL": 500}

_ZERO_SERVERS_NOTE = "no MCP servers configured (Wave 1: installs disabled pending signing policy)"


def _register_configured_servers(router: MCPRouter) -> int:
    """Register operator-configured LOCAL MCP servers (P14).

    Reads ``ATLAS_MCP_SERVERS`` (JSON array). stdio commands are trusted operator
    config; streamable-http URLs must be loopback (remote stays disabled by the
    existing guard). Marketplace/remote installs remain disabled pending the
    signing policy — this is explicit local configuration, not an install.
    Registration performs no I/O (connect-on-use); invalid config fails closed.
    """
    raw = env("ATLAS_MCP_SERVERS", "")
    if not raw.strip():
        return 0
    import json
    try:
        servers = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ATLAS_MCP_SERVERS must be valid JSON: {exc}") from None
    if not isinstance(servers, list):
        raise RuntimeError("ATLAS_MCP_SERVERS must be a JSON array of server configs")
    count = 0
    for entry in servers:
        if not isinstance(entry, dict):
            raise RuntimeError("each MCP server config must be an object")
        namespace = entry.get("namespace", "")
        transport = entry.get("transport", "stdio")
        kwargs: dict[str, Any] = {}
        if entry.get("cwd"):
            kwargs["cwd"] = entry["cwd"]
        if isinstance(entry.get("env"), dict):
            kwargs["env"] = entry["env"]
        if entry.get("timeout_ms"):
            kwargs["timeout_ms"] = int(entry["timeout_ms"])
        if transport == "stdio":
            command = entry.get("command")
            if not isinstance(command, list) or not command:
                raise RuntimeError(f"MCP stdio server {namespace!r} needs a non-empty command array")
            config = MCPClientConfig.stdio(namespace, command, **kwargs)
        elif transport == "streamable-http":
            config = MCPClientConfig.http(namespace, entry.get("url", ""), **kwargs)
        else:
            raise RuntimeError(f"MCP server {namespace!r} has unknown transport {transport!r}")
        router.register(MCPClient(config))
        count += 1
    return count


def create_app() -> FastAPI:
    router = MCPRouter()
    _register_configured_servers(router)
    mcp_health = MCPHealth(router, service="mcp", version="1.0.0")
    app = FastAPI(title="atlas-mcp-service", version="1.0.0",
                  docs_url=None, redoc_url=None, openapi_url=None)

    def _error(exc: MCPError, request: Request) -> JSONResponse:
        rid = request.headers.get("x-request-id") or "req_00000000-0000-7000-8000-000000000000"
        content = {"code": exc.code, "message": exc.message, "retryable": exc.retryable, "request_id": rid}
        return JSONResponse(status_code=_ERROR_STATUS.get(exc.code, 500), content={"error": content})

    @app.get("/health/live")
    def live() -> dict[str, Any]:
        return mcp_health.live()

    @app.get("/health/ready")
    async def ready() -> Any:
        if not router._providers:
            return {"status": "ready", "service": "mcp", "version": "1.0.0",
                    "schema_version": 1, "time": iso_now(), "checks": {}, "note": _ZERO_SERVERS_NOTE}
        payload = await mcp_health.ready()
        code = 200 if payload.get("status") == "ready" else 503
        return JSONResponse(content=payload, status_code=code)

    @app.get("/api/v1/status")
    def status() -> dict[str, Any]:
        return {"service": "mcp", "version": "1.0.0", "time": iso_now(),
                "tools": len(router.list_tools()),
                "servers": [provider.health() for provider in router._providers.values()]}

    @app.get("/internal/v1/mcp/tools")
    def list_tools() -> dict[str, Any]:
        return {"tools": router.list_tools()}

    @app.post("/internal/v1/mcp/discover")
    async def discover(request: Request) -> Any:
        try:
            return {"tools": await router.discover()}
        except MCPError as exc:
            return _error(exc, request)

    @app.post("/internal/v1/mcp/call")
    async def call(request: Request) -> Any:
        try:
            body = await request.json()
            name = body.get("name", "")
            arguments = body.get("arguments") or {}
            result = await router.call(name, arguments, timeout_ms=body.get("timeout_ms"))
            return {"content": list(result.content), "structured_content": result.structured_content,
                    "is_error": result.is_error, "text": result.text}
        except MCPError as exc:
            return _error(exc, request)

    app.state.mcp_router = router
    return app