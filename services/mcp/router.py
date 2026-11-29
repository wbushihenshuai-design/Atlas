"""ToolProvider adapter and collision-safe namespaced MCP router."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import time
from typing import Any, Protocol

from services.mcp.client import MCPClient
from services.mcp.errors import MCPConflict, MCPProtocolError
from services.mcp.models import MCPCallResult, MCPTool, ConnectionState


class ToolProvider(Protocol):
    async def list_tools(self, *, rediscover: bool = False) -> list[dict[str, Any]]: ...
    async def call_tool(self, name: str, arguments: dict[str, Any], **kwargs: Any) -> MCPCallResult: ...
    def health(self) -> dict[str, Any]: ...


class MCPToolProvider:
    """Project MCP schemas into the repository's ToolSpec field names.

    This is an adapter only: the tools owner remains responsible for principal
    ACL, approval enforcement, idempotency records and ToolResult persistence.
    """

    def __init__(self, client: MCPClient, *, risk: str = "privileged", approval: str = "always",
                 idempotency: str = "non_idempotent", workspace: str = "write"):
        if risk not in {"read", "write", "destructive", "privileged"}:
            raise ValueError("invalid ToolSpec risk")
        if approval not in {"never", "policy", "always"}:
            raise ValueError("invalid ToolSpec approval")
        if idempotency not in {"idempotent", "conditional", "non_idempotent"}:
            raise ValueError("invalid ToolSpec idempotency")
        self.client = client
        self.risk = risk
        self.approval = approval
        self.idempotency = idempotency
        self.workspace = workspace

    @property
    def namespace(self) -> str:
        return self.client.config.namespace

    def _spec(self, tool: MCPTool) -> dict[str, Any]:
        return {
            "name": tool.qualified_name(self.namespace),
            "version": "1.0.0",
            "owner": "tools",
            "description": tool.description or f"MCP tool {tool.name}",
            "input_schema": tool.input_schema,
            "output_schema": tool.output_schema or {"type": "object"},
            "risk": self.risk,
            "idempotency": self.idempotency,
            "timeout_ms": {"default": self.client.config.timeout_ms,
                           "maximum": self.client.config.maximum_timeout_ms},
            "permissions": {"required_scopes": ["tools:execute"], "workspace": self.workspace},
            "approval": self.approval,
            "legacy": None,
        }

    async def list_tools(self, *, rediscover: bool = False) -> list[dict[str, Any]]:
        tools = await self.client.list_tools() if rediscover else self.client.tools
        return [self._spec(tool) for tool in tools]

    async def call_tool(self, name: str, arguments: dict[str, Any], **kwargs: Any) -> MCPCallResult:
        return await self.client.call_tool(name, arguments, **kwargs)

    def health(self) -> dict[str, Any]:
        return self.client.health()


class MCPRouter:
    def __init__(self):
        self._providers: dict[str, MCPToolProvider] = {}
        self._routes: dict[str, tuple[MCPToolProvider, str]] = {}
        self._specs: dict[str, dict[str, Any]] = {}

    def register(self, provider: MCPToolProvider | MCPClient, **policy: Any) -> MCPToolProvider:
        if isinstance(provider, MCPClient):
            provider = MCPToolProvider(provider, **policy)
        if provider.namespace in self._providers:
            raise MCPConflict("MCP namespace is already registered")
        self._providers[provider.namespace] = provider
        return provider

    def _rebuild(self, specs: dict[str, list[dict[str, Any]]]) -> None:
        routes: dict[str, tuple[MCPToolProvider, str]] = {}
        flattened: dict[str, dict[str, Any]] = {}
        for namespace, items in specs.items():
            provider = self._providers[namespace]
            by_qualified = {tool.qualified_name(namespace): tool for tool in provider.client.tools}
            for spec in items:
                name = spec["name"]
                if name in routes or name not in by_qualified:
                    raise MCPConflict("duplicate or invalid namespaced MCP tool")
                routes[name] = (provider, by_qualified[name].name)
                flattened[name] = spec
        self._routes = routes
        self._specs = flattened

    async def discover(self) -> list[dict[str, Any]]:
        """Rediscover every server and atomically replace the routing table."""
        discovered: dict[str, list[dict[str, Any]]] = {}
        for namespace, provider in self._providers.items():
            discovered[namespace] = await provider.list_tools(rediscover=True)
        self._rebuild(discovered)
        return self.list_tools()

    async def refresh(self, namespace: str) -> list[dict[str, Any]]:
        if namespace not in self._providers:
            raise MCPConflict("MCP namespace is not registered")
        specs = {name: [dict(item) for key, item in self._specs.items()
                        if self._routes[key][0].namespace == name] for name in self._providers}
        specs[namespace] = await self._providers[namespace].list_tools(rediscover=True)
        self._rebuild(specs)
        return self.list_tools()

    def list_tools(self) -> list[dict[str, Any]]:
        return [self._specs[name] for name in sorted(self._specs)]

    async def call(self, name: str, arguments: dict[str, Any], *, timeout_ms: int | None = None,
                   cancel_event: asyncio.Event | None = None,
                   expected_schema_generation: int | None = None) -> MCPCallResult:
        if name not in self._routes:
            raise MCPProtocolError("tool name is not registered by the MCP router")
        provider, original_name = self._routes[name]
        if (expected_schema_generation is not None
                and provider.client.schema_generation != expected_schema_generation):
            raise MCPConflict("tool schema changed; rediscover and validate before execution")
        return await provider.call_tool(original_name, arguments, timeout_ms=timeout_ms, cancel_event=cancel_event)

    def health(self) -> dict[str, Any]:
        servers = [provider.health() for provider in self._providers.values()]
        return {"status": "ready" if servers and all(item["state"] == "ready" for item in servers) else "not_ready",
                "tools": len(self._specs), "servers": servers}


class MCPHealth:
    """Small health surface that a main service can mount on its own routes."""

    def __init__(self, router: MCPRouter, *, service: str = "tools", version: str = "1.0.0"):
        self.router = router
        self.service = service
        self.version = version

    def live(self) -> dict[str, Any]:
        return {"status": "ok", "service": self.service, "version": self.version}

    async def ready(self, *, probe: bool = False) -> dict[str, Any]:
        checks: dict[str, dict[str, Any]] = {}
        for namespace, provider in self.router._providers.items():
            started = time.monotonic()
            error = None
            try:
                if probe:
                    if provider.client.state != ConnectionState.READY:
                        raise MCPProtocolError("MCP client is not connected")
                    await asyncio.wait_for(provider.client.list_tools(), timeout=0.5)
                status = "ok" if provider.client.state == ConnectionState.READY else "error"
            except Exception as exc:
                status = "error"
                error = exc.message if hasattr(exc, "message") else "MCP readiness probe failed"
            checks[namespace] = {"status": status, "latency_ms": round((time.monotonic() - started) * 1000, 3)}
            if error:
                checks[namespace]["error"] = error
        ready = bool(checks) and all(item["status"] == "ok" for item in checks.values())
        return {"status": "ready" if ready else "not_ready", "service": self.service,
                "version": self.version, "schema_version": 1,
                "time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), "checks": checks}
