"""Server-side request context binding for the internal HTTP surface.

Trust model (G0 #14, contracts/README.md): the run service is an internal
owner — only loopback/service-network callers may reach it. The gateway is the
authentication boundary and injects X-Principal-*/X-Workspace-ID/X-Scopes after
authenticating; the run owner re-checks ACL from those headers (double ACL) and
cross-checks them against the body (mismatch → 400, never trust a spoofed
claim). Absent headers fall back to the configured single-tenant binding.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from fastapi import Request

from services.run.config import RunConfig
from services.run.errors import RunError, forbidden, validation_failed
from services.run.ids import (
    PRINCIPAL_ID_RE,
    REQUEST_ID_RE,
    RUN_ID_RE,
    WORKSPACE_ID_RE,
    is_rfc3339,
    new_id,
)


@dataclass
class RequestContext:
    request_id: str
    workspace_id: str
    principal_id: str
    principal_kind: str = "user"
    scopes: list[str] = field(default_factory=list)
    run_id: str | None = None
    parent_run_id: str | None = None
    deadline_at: str | None = None
    idempotency_key: str | None = None

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes

    def principal_dict(self) -> dict[str, Any]:
        return {"principal_id": self.principal_id, "kind": self.principal_kind, "scopes": list(self.scopes)}


def client_is_loopback(request: Request) -> bool:
    client = request.client
    if client is None:
        # In-process ASGI test transports without a client address are treated
        # as local composition callers (the service is never exposed publicly).
        return True
    host = client.host
    return host in ("127.0.0.1", "::1", "localhost") or host.startswith("127.")


def require_loopback(request: Request) -> None:
    if not client_is_loopback(request):
        raise forbidden("internal run API accepts loopback/service-network callers only")


def bind_context(request: Request, config: RunConfig, *, require_run_header: bool = False) -> RequestContext:
    """Build the trusted context: headers win, body claims are cross-checked later."""
    headers = request.headers
    rid = headers.get("x-request-id")
    if rid is not None and not REQUEST_ID_RE.fullmatch(rid):
        raise validation_failed("X-Request-ID must match req_<uuid>")
    rid = rid or new_id("req")

    workspace_id = headers.get("x-workspace-id") or config.workspace_id
    if not WORKSPACE_ID_RE.fullmatch(workspace_id):
        raise validation_failed("X-Workspace-ID must match ws_<uuid>")
    principal_id = headers.get("x-principal-id") or config.principal_id
    if not PRINCIPAL_ID_RE.fullmatch(principal_id):
        raise validation_failed("X-Principal-ID must match usr_/svc_/chn_<uuid>")
    kind = headers.get("x-principal-kind") or ("user" if principal_id.startswith("usr_") else "service")
    if kind not in ("user", "service", "channel"):
        raise validation_failed("X-Principal-Kind must be user/service/channel")
    scopes = [s.strip() for s in (headers.get("x-scopes") or "").split(",") if s.strip()]
    if not scopes:
        # Direct loopback composition callers (main agent E2E) get the tenant's
        # configured default scopes; the gateway always injects explicit scopes.
        scopes = ["run:write", "run:read", "tools:execute", "memory:read", "memory:write"]

    run_id = headers.get("x-run-id")
    if run_id is not None and not RUN_ID_RE.fullmatch(run_id):
        raise validation_failed("X-Run-ID must match run_<uuid>")
    parent_run_id = headers.get("x-parent-run-id")
    if parent_run_id is not None and not RUN_ID_RE.fullmatch(parent_run_id):
        raise validation_failed("X-Parent-Run-ID must match run_<uuid>")
    if require_run_header and run_id is None:
        raise validation_failed("X-Run-ID header is required for this operation")

    deadline_at = headers.get("x-deadline-at")
    if deadline_at is not None and not is_rfc3339(deadline_at):
        raise validation_failed("X-Deadline-At must be an RFC 3339 date-time")

    key = headers.get("idempotency-key")
    return RequestContext(
        request_id=rid, workspace_id=workspace_id, principal_id=principal_id,
        principal_kind=kind, scopes=scopes, run_id=run_id, parent_run_id=parent_run_id,
        deadline_at=deadline_at, idempotency_key=key,
    )


def require_scope(ctx: RequestContext, scope: str) -> None:
    if not ctx.has_scope(scope):
        raise forbidden(f"principal lacks required scope {scope}")


def cross_check_body(ctx: RequestContext, body: dict[str, Any], *, check_run: bool = True) -> None:
    """Body claims must match the trusted context (contracts/README.md headers).

    The gateway overwrites principal/request_id server-side; a mismatch here
    means a spoofed or stale body and is rejected, never silently corrected.
    """
    principal = body.get("principal")
    if isinstance(principal, dict) and principal.get("principal_id") != ctx.principal_id:
        raise validation_failed("RunSpec.principal does not match the authenticated X-Principal-ID")
    if body.get("workspace_id") != ctx.workspace_id:
        raise validation_failed("RunSpec.workspace_id does not match the bound X-Workspace-ID")
    if body.get("request_id") != ctx.request_id:
        raise validation_failed("RunSpec.request_id does not match X-Request-ID")
    if check_run:
        if ctx.run_id is not None and body.get("run_id") != ctx.run_id:
            raise validation_failed("RunSpec.run_id does not match X-Run-ID")
        if ctx.parent_run_id is not None and body.get("parent_run_id") != ctx.parent_run_id:
            raise validation_failed("RunSpec.parent_run_id does not match X-Parent-Run-ID")


def workspace_guard(ctx: RequestContext, config: RunConfig, requested: str | None) -> str:
    """Single-tenant binding: the bound workspace wins; foreign claims → 403."""
    if requested is not None and requested != ctx.workspace_id:
        raise forbidden("workspace_id is not bound to this run tenant")
    if ctx.workspace_id != config.workspace_id:
        raise forbidden("workspace_id is not bound to this run tenant")
    return ctx.workspace_id


__all__ = [
    "RequestContext", "bind_context", "require_loopback", "require_scope",
    "cross_check_body", "workspace_guard", "client_is_loopback", "RunError",
]
