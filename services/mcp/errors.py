"""Structured MCP errors shared by both transports."""
from __future__ import annotations


class MCPError(Exception):
    code = "INTERNAL"
    retryable = False

    def __init__(self, message: str, *, rpc_code: int | None = None):
        super().__init__(message)
        self.message = message
        self.rpc_code = rpc_code

    def as_dict(self) -> dict[str, object]:
        return {"code": self.code, "message": self.message, "retryable": self.retryable}


class MCPProtocolError(MCPError):
    code = "VALIDATION_FAILED"


class MCPTimeout(MCPError):
    code = "UPSTREAM_TIMEOUT"
    retryable = True


class MCPDisconnected(MCPError):
    code = "UPSTREAM_UNAVAILABLE"
    retryable = True


class MCPCancelled(MCPError):
    code = "CANCELLED"


class MCPConflict(MCPError):
    code = "CONFLICT"
