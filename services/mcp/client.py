"""Official MCP initialize/list_tools/call flow with explicit recovery."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from services.mcp.errors import MCPCancelled, MCPDisconnected, MCPError, MCPProtocolError, MCPTimeout
from services.mcp.models import MCPCallResult, MCPClientConfig, MCPTool, ConnectionState, tools_fingerprint
from services.mcp.transports import StdioTransport, StreamableHTTPTransport


class MCPClient:
    """One MCP session. Failed side-effecting calls are never auto-replayed."""

    def __init__(self, config: MCPClientConfig, *, transport: Any | None = None):
        self.config = config
        self._transport = transport or self._make_transport(config)
        self._transport.on_disconnect = self._on_disconnect
        self.state = ConnectionState.NEW
        self.last_error: str | None = None
        self.last_outcome = "none"
        self.server_info: dict[str, Any] = {}
        self.capabilities: dict[str, Any] = {}
        self.protocol_version = config.protocol_version
        self._tools: tuple[MCPTool, ...] = ()
        self._fingerprint = ""
        self.schema_generation = 0
        self._next_id = 0

    @staticmethod
    def _make_transport(config: MCPClientConfig) -> Any:
        if config.transport == "stdio":
            return StdioTransport(config.command, cwd=config.cwd, env=config.env)
        assert config.url is not None
        return StreamableHTTPTransport(config.url, protocol_version=config.protocol_version,
                                       notify_timeout_ms=config.timeout_ms)

    @property
    def tools(self) -> tuple[MCPTool, ...]:
        return self._tools

    @property
    def schema_fingerprint(self) -> str:
        return self._fingerprint

    def _on_disconnect(self, reason: str) -> None:
        if self.state != ConnectionState.CLOSED:
            self.state = ConnectionState.DISCONNECTED
            self.last_outcome = "disconnected"
            self.last_error = reason

    async def _rpc(self, method: str, params: dict[str, Any], *, timeout_ms: int | None = None,
                   cancel_event: asyncio.Event | None = None) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        effective = min(timeout_ms or self.config.timeout_ms, self.config.maximum_timeout_ms)
        if effective < 1:
            raise MCPProtocolError("MCP timeout must be positive")
        response = await self._transport.request(payload, timeout_ms=effective, cancel_event=cancel_event)
        if (not isinstance(response, dict) or response.get("jsonrpc") != "2.0"
                or response.get("id") != request_id):
            raise MCPProtocolError("MCP response has an invalid JSON-RPC envelope")
        has_result, has_error = "result" in response, "error" in response
        if has_result == has_error:
            raise MCPProtocolError("MCP response must contain exactly one of result or error")
        if has_error:
            error = response["error"]
            if (not isinstance(error, dict) or not isinstance(error.get("code"), int)
                    or not isinstance(error.get("message"), str)):
                raise MCPProtocolError("MCP response contains a malformed JSON-RPC error")
            raise MCPError("MCP server returned a JSON-RPC error", rpc_code=error["code"])
        result = response["result"]
        if not isinstance(result, dict):
            raise MCPProtocolError("MCP result must be an object")
        return result

    async def connect(self) -> dict[str, Any]:
        if self.state == ConnectionState.CONNECTING:
            raise MCPProtocolError("MCP connection is already in progress")
        self.state = ConnectionState.CONNECTING
        self.last_error = None
        try:
            # Explicit reconnect creates a fresh session and never resends the
            # previous tools/call operation.
            await self._transport.close()
            await self._transport.start()
            result = await self._rpc("initialize", {
                "protocolVersion": self.config.protocol_version,
                "capabilities": {},
                "clientInfo": {"name": "atlas-ws3a", "version": "1.0.0"},
            })
            protocol = result.get("protocolVersion")
            server_info = result.get("serverInfo")
            capabilities = result.get("capabilities")
            if (not isinstance(protocol, str) or not isinstance(server_info, dict)
                    or not isinstance(server_info.get("name"), str)
                    or not isinstance(server_info.get("version"), str)
                    or not isinstance(capabilities, dict)):
                raise MCPProtocolError("initialize returned an invalid result")
            self.protocol_version = protocol
            if hasattr(self._transport, "protocol_version"):
                self._transport.protocol_version = protocol
            self.server_info = {"name": server_info["name"], "version": server_info["version"]}
            self.capabilities = capabilities
            await self._transport.notify("notifications/initialized", {})
            await self.list_tools()
            self.state = ConnectionState.READY
            self.last_outcome = "connected"
            return dict(self.server_info)
        except (MCPError, OSError) as exc:
            self.last_error = exc.message if isinstance(exc, MCPError) else "MCP connection failed"
            if self.state != ConnectionState.DISCONNECTED:
                self.state = ConnectionState.DISCONNECTED
            if isinstance(exc, MCPError):
                raise
            raise MCPDisconnected("MCP connection failed") from exc

    async def list_tools(self) -> tuple[MCPTool, ...]:
        if self.state not in {ConnectionState.CONNECTING, ConnectionState.READY}:
            raise MCPDisconnected("MCP client must complete initialize before schema discovery")
        collected: list[MCPTool] = []
        cursor: str | None = None
        for _ in range(100):
            params: dict[str, Any] = {} if cursor is None else {"cursor": cursor}
            result = await self._rpc("tools/list", params)
            raw_tools = result.get("tools")
            if not isinstance(raw_tools, list):
                raise MCPProtocolError("tools/list result has no tools array")
            collected.extend(MCPTool.from_wire(item) for item in raw_tools)
            next_cursor = result.get("nextCursor")
            if next_cursor is None:
                break
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
                raise MCPProtocolError("tools/list returned an invalid pagination cursor")
            cursor = next_cursor
        else:
            raise MCPProtocolError("tools/list exceeded the pagination limit")
        if len({tool.name for tool in collected}) != len(collected):
            raise MCPProtocolError("tools/list returned duplicate tool names")
        fingerprint = tools_fingerprint(collected)
        if fingerprint != self._fingerprint:
            self.schema_generation += 1
            self._fingerprint = fingerprint
            self._tools = tuple(collected)
        return self._tools

    async def call_tool(self, name: str, arguments: dict[str, Any], *, timeout_ms: int | None = None,
                        cancel_event: asyncio.Event | None = None) -> MCPCallResult:
        if self.state != ConnectionState.READY:
            raise MCPDisconnected("MCP client is not ready; reconnect explicitly before new calls")
        if not isinstance(arguments, dict):
            raise MCPProtocolError("tool arguments must be an object")
        prefix = f"{self.config.namespace}__"
        if name.startswith(prefix):
            matches = [tool for tool in self._tools if tool.qualified_name(self.config.namespace) == name]
        else:
            matches = [tool for tool in self._tools if tool.name == name]
        if len(matches) != 1:
            raise MCPProtocolError("requested MCP tool is not in the current discovered schema")
        local_name = matches[0].name
        try:
            result = await self._rpc("tools/call", {"name": local_name, "arguments": arguments},
                                     timeout_ms=timeout_ms, cancel_event=cancel_event)
            content = result.get("content")
            structured = result.get("structuredContent")
            is_error = result.get("isError", False)
            if not isinstance(content, list) or not isinstance(is_error, bool):
                raise MCPProtocolError("tools/call returned an invalid result shape")
            for item in content:
                if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                    raise MCPProtocolError("tools/call returned invalid content")
                if item["type"] == "text" and not isinstance(item.get("text"), str):
                    raise MCPProtocolError("tools/call returned invalid text content")
            self.last_outcome = "tool_error" if is_error else "succeeded"
            self.last_error = None
            return MCPCallResult(tuple(content), structured, is_error, result)
        except MCPTimeout as exc:
            self.last_outcome = "timed_out"
            self.last_error = exc.message
            raise
        except MCPCancelled as exc:
            self.last_outcome = "cancelled"
            self.last_error = exc.message
            raise
        except asyncio.CancelledError:
            self.last_outcome = "cancelled"
            self.last_error = "MCP request caller task was cancelled"
            raise
        except MCPDisconnected as exc:
            self._on_disconnect(exc.message)
            raise
        except MCPError as exc:
            self.last_outcome = "failed"
            self.last_error = exc.message
            raise

    async def reconnect(self) -> dict[str, Any]:
        """Create a new session and rediscover schemas; do not replay calls."""
        return await self.connect()

    @asynccontextmanager
    async def connected(self) -> AsyncIterator["MCPClient"]:
        """Connect-on-use / disconnect-after scope (spec §5.6 R13).

        Nothing connects at registration or startup; the owner opens this
        scope when a task needs the server and the session is always closed
        afterwards, including on failure. Failed calls are never replayed.
        """
        try:
            await self.connect()
        except BaseException:
            await self.close()
            raise
        try:
            yield self
        finally:
            await self.close()

    async def close(self) -> None:
        self.state = ConnectionState.CLOSED
        await self._transport.close()

    def health(self) -> dict[str, Any]:
        return {
            "namespace": self.config.namespace,
            "transport": self.config.transport,
            "state": self.state.value,
            "last_outcome": self.last_outcome,
            "last_error": self.last_error,
            "tool_count": len(self._tools),
            "schema_generation": self.schema_generation,
            "server": dict(self.server_info),
        }
