"""FastAPI routes for the tools owner; the main agent owns composition (loopback :8103).

The gateway is the authentication boundary: it injects X-Principal-* / X-Workspace-ID /
X-Run-ID context headers and overwrites the ToolCall principal/request_id. This router
cross-checks those headers against the body (contract: mismatch => 400) and never
accepts an external client identity directly. Deploy only on loopback/service networks
(G0 #14).
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from services.tools.models import ToolCall, ToolError, new_id, utc_now
from services.tools.service import ToolService

_ERROR_STATUS = {
    "VALIDATION_FAILED": 400, "SCHEMA_VERSION_UNSUPPORTED": 400,
    "UNAUTHENTICATED": 401, "FORBIDDEN": 403, "FEATURE_DISABLED": 403, "DANGEROUS_COMMAND": 403,
    "NOT_FOUND": 404, "CONFLICT": 409, "REVISION_CONFLICT": 409, "IDEMPOTENCY_KEY_REUSED": 409,
    "APPROVAL_INVALID": 422, "TOOL_OUTCOME_UNKNOWN": 422,
    "DEADLINE_EXCEEDED": 504, "UPSTREAM_TIMEOUT": 504,
    "INTERNAL": 500, "SANDBOX_UNAVAILABLE": 503, "SANDBOX_START_FAILED": 503,
    "NOT_IMPLEMENTED": 503, "UPSTREAM_UNAVAILABLE": 503, "UPSTREAM_INVALID_RESPONSE": 502,
}


def _request_id(request: Request) -> str:
    value = request.headers.get("x-request-id")
    return value if value else new_id("req")


def _error_response(exc: ToolError, request_id: str) -> JSONResponse:
    content: dict[str, Any] = {"code": exc.code, "message": exc.message,
                               "retryable": exc.retryable, "request_id": request_id}
    if exc.details:
        content["details"] = exc.details
    return JSONResponse(status_code=_ERROR_STATUS.get(exc.code, 500), content={"error": content})


def _cross_check_headers(request: Request, call: ToolCall) -> None:
    headers = request.headers
    principal_id = headers.get("x-principal-id")
    if principal_id and principal_id != call.principal["principal_id"]:
        raise ToolError("VALIDATION_FAILED", "X-Principal-ID does not match the ToolCall principal")
    workspace_id = headers.get("x-workspace-id")
    if workspace_id and workspace_id != call.workspace_id:
        raise ToolError("VALIDATION_FAILED", "X-Workspace-ID does not match the ToolCall workspace")
    run_id = headers.get("x-run-id")
    if run_id and run_id != call.run_id:
        raise ToolError("VALIDATION_FAILED", "X-Run-ID does not match the ToolCall run")


async def _empty_object_body(request: Request) -> None:
    raw = await request.body()
    if not raw:
        return
    import json
    try:
        value = json.loads(raw)
    except ValueError:
        raise ToolError("VALIDATION_FAILED", "request body must be a JSON object") from None
    if value != {}:
        raise ToolError("VALIDATION_FAILED", "request body must be an empty object")


def create_router(service: ToolService) -> APIRouter:
    router = APIRouter()

    @router.get("/health/live")
    def live() -> dict[str, Any]:
        return {"ok": True, "service": "tools"}

    @router.get("/health/ready")
    def ready() -> Any:
        checks = {"registry": {"status": "pass", "latency_ms": 0}}
        backend = service.adapter.sandbox.status()
        checks["sandbox"] = {"status": "pass" if backend["backend"] != "UNAVAILABLE" else "warn",
                             "latency_ms": 0, "backend": backend["backend"]}
        payload = {"status": "ready", "service": "tools", "version": "1.0.0",
                   "schema_version": 1, "time": utc_now(), "checks": checks}
        return payload

    @router.get("/api/v1/status")
    def status() -> dict[str, Any]:
        return {"service": "tools", "version": "1.0.0", "tools": len(service.registry.list()),
                "sandbox": service.adapter.sandbox.status()["backend"],
                "approval_ttl_seconds": service.approval_ttl_seconds}

    @router.get("/internal/v1/tools")
    def list_tools(request: Request, name: str | None = None, version: str | None = None) -> Any:
        rid = _request_id(request)
        try:
            if name:
                spec = service.registry.get(name, version or "1.0.0")
                return {"tools": [spec.to_dict()]}
            specs = service.registry.list()
            if version:
                specs = [spec for spec in specs if spec["version"] == version]
            return {"tools": specs}
        except ToolError as exc:
            return _error_response(exc, rid)

    @router.post("/internal/v1/tools:execute")
    async def execute(request: Request) -> Any:
        rid = _request_id(request)
        try:
            body = await request.json()
            call = ToolCall.from_dict(body)
            _cross_check_headers(request, call)
            result = await service.execute(call)
            return JSONResponse(content=result.to_dict(), headers={"X-Request-ID": rid})
        except ToolError as exc:
            return _error_response(exc, rid)
        except ValueError:
            return _error_response(ToolError("VALIDATION_FAILED", "ToolCall body must be JSON"), rid)

    @router.get("/internal/v1/tool-calls/{call_id}")
    def get_call(call_id: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            return service.get(call_id)
        except ToolError as exc:
            return _error_response(exc, rid)

    @router.post("/internal/v1/tool-calls/{call_id}/cancel")
    async def cancel_call(call_id: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            return await service.cancel(call_id)
        except ToolError as exc:
            return _error_response(exc, rid)

    @router.get("/api/v1/tool-approvals/{approval_id}")
    def approval_status(approval_id: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            return service.approval_status(approval_id)
        except ToolError as exc:
            return _error_response(exc, rid)

    @router.post("/api/v1/tool-approvals/{approval_id}:approve")
    async def approve(approval_id: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            await _empty_object_body(request)
            approved_by = request.headers.get("x-principal-id")
            if not approved_by:
                raise ToolError("UNAUTHENTICATED", "authenticated principal context is required")
            return await service.approve(approval_id, approved_by=approved_by)
        except ToolError as exc:
            return _error_response(exc, rid)

    @router.post("/api/v1/tool-approvals/{approval_id}:deny")
    async def deny(approval_id: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            await _empty_object_body(request)
            return await service.deny(approval_id)
        except ToolError as exc:
            return _error_response(exc, rid)

    return router
