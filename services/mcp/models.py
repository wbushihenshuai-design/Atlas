"""Transport-neutral MCP configuration and result models."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
import re
from typing import Any

from services.mcp.errors import MCPProtocolError
from services.mcp.transports import validate_loopback_url

_NAMESPACE = re.compile(r"^[a-z][a-z0-9_]*$")


class ConnectionState(str, Enum):
    NEW = "new"
    CONNECTING = "connecting"
    READY = "ready"
    DISCONNECTED = "disconnected"
    CLOSED = "closed"


@dataclass(frozen=True)
class MCPClientConfig:
    namespace: str
    transport: str
    command: tuple[str, ...] = ()
    url: str | None = None
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    timeout_ms: int = 5000
    maximum_timeout_ms: int = 30000
    protocol_version: str = "2025-03-26"

    def __post_init__(self) -> None:
        if not _NAMESPACE.fullmatch(self.namespace):
            raise ValueError("namespace must match ^[a-z][a-z0-9_]*$")
        if self.transport not in {"stdio", "streamable-http"}:
            raise ValueError("transport must be stdio or streamable-http")
        if self.transport == "stdio" and not self.command:
            raise ValueError("stdio command is required")
        if self.transport == "streamable-http" and not self.url:
            raise ValueError("streamable-http URL is required")
        if self.transport == "streamable-http":
            # Same guard as the transport itself: a bad URL fails at config
            # construction, before any client or connection exists.
            validate_loopback_url(self.url)
        if not 1 <= self.timeout_ms <= self.maximum_timeout_ms:
            raise ValueError("timeout_ms must be between 1 and maximum_timeout_ms")

    @classmethod
    def stdio(cls, namespace: str, command: list[str] | tuple[str, ...], **kwargs: Any) -> "MCPClientConfig":
        return cls(namespace=namespace, transport="stdio", command=tuple(command), **kwargs)

    @classmethod
    def http(cls, namespace: str, url: str, **kwargs: Any) -> "MCPClientConfig":
        return cls(namespace=namespace, transport="streamable-http", url=url, **kwargs)


@dataclass(frozen=True)
class MCPTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    raw: dict[str, Any]

    @classmethod
    def from_wire(cls, value: Any) -> "MCPTool":
        if not isinstance(value, dict) or not isinstance(value.get("name"), str) or not value["name"]:
            raise MCPProtocolError("tools/list returned an invalid tool name")
        description = value.get("description", "")
        input_schema = value.get("inputSchema")
        output_schema = value.get("outputSchema")
        if not isinstance(description, str) or not isinstance(input_schema, dict):
            raise MCPProtocolError("tools/list returned an invalid tool schema")
        if output_schema is not None and not isinstance(output_schema, dict):
            raise MCPProtocolError("tools/list returned an invalid output schema")
        return cls(value["name"], description, input_schema, output_schema, dict(value))

    def qualified_name(self, namespace: str) -> str:
        # MCP names may contain '-' and '.'; normalize explicitly and detect
        # collisions in the router rather than silently overwriting a tool.
        normalized = re.sub(r"[^a-z0-9_]", "_", self.name.lower())
        if not normalized or normalized[0].isdigit():
            normalized = f"tool_{normalized}"
        return f"{namespace}__{normalized}"


@dataclass(frozen=True)
class MCPCallResult:
    content: tuple[dict[str, Any], ...]
    structured_content: Any
    is_error: bool
    raw: dict[str, Any]

    @property
    def text(self) -> str:
        return "\n".join(str(item.get("text", "")) for item in self.content
                         if item.get("type") == "text" and isinstance(item.get("text"), str))


def tools_fingerprint(tools: list[MCPTool] | tuple[MCPTool, ...]) -> str:
    canonical = json.dumps([tool.raw for tool in tools], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
