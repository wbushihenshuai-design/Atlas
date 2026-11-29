"""Terminal session HTTP face (P10 integration).

Maps the web workbench terminal contract onto TerminalSessionManager:
- POST /internal/v1/terminal/sessions {shell?} -> create (workspace/run from context headers)
- POST /internal/v1/terminal/sessions/{id}/write {data}
- GET  /internal/v1/terminal/sessions/{id}/read?cursor=N
- DELETE /internal/v1/terminal/sessions/{id} -> 204

workspace_id is bound from X-Workspace-ID (server-bound tenant), run_id from
X-Run-ID; never the body. ToolError codes map to HTTP. The manager owns all
session logic; this is a thin adapter.
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from services.tools.models import ToolError
from services.tools.terminal import TerminalSessionManager

_STATUS = {
    "SESSION_NOT_FOUND": 404,
    "SESSION_CLOSED": 409,
    "VALIDATION_FAILED": 400,
    "SESSION_START_FAILED": 503,
    "FORBIDDEN": 403,
}


def _error(exc: ToolError, rid: str) -> JSONResponse:
    return JSONResponse(
        status_code=_STATUS.get(exc.code, 500),
        content={"error": {"code": exc.code, "message": exc.message,
                           "details": getattr(exc, "details", {}) or {}, "request_id": rid}},
    )


def create_terminal_router(manager: TerminalSessionManager) -> APIRouter:
    router = APIRouter()

    def _ctx(request: Request) -> tuple[str, str, str]:
        rid = request.headers.get("x-request-id") or "req_00000000-0000-7000-8000-000000000000"
        workspace_id = request.headers.get("x-workspace-id") or ""
        run_id = request.headers.get("x-run-id") or "run_00000000-0000-7000-8000-000000000000"
        return rid, workspace_id, run_id

    @router.post("/internal/v1/terminal/sessions")
    async def create(request: Request):
        rid, workspace_id, run_id = _ctx(request)
        if not workspace_id:
            return _error(ToolError("VALIDATION_FAILED", "X-Workspace-ID is required"), rid)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        shell = body.get("shell") if isinstance(body, dict) else None
        try:
            session_id = manager.create_session(workspace_id, run_id, shell=shell)
            projection = manager.read(session_id, workspace_id=workspace_id)
        except ToolError as exc:
            return _error(exc, rid)
        return JSONResponse(content=projection, headers={"X-Request-ID": rid})

    @router.post("/internal/v1/terminal/sessions/{session_id}/write")
    async def write(session_id: str, request: Request):
        rid, workspace_id, _ = _ctx(request)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _error(ToolError("VALIDATION_FAILED", "body must be JSON"), rid)
        data = body.get("data") if isinstance(body, dict) else None
        try:
            result = manager.write(session_id, data, workspace_id=workspace_id or None)
        except ToolError as exc:
            return _error(exc, rid)
        return JSONResponse(content=result, headers={"X-Request-ID": rid})

    @router.get("/internal/v1/terminal/sessions/{session_id}/read")
    async def read(session_id: str, request: Request):
        rid, workspace_id, _ = _ctx(request)
        cursor_raw = request.query_params.get("cursor")
        cursor = None
        if cursor_raw is not None:
            try:
                cursor = int(cursor_raw)
            except ValueError:
                return _error(ToolError("VALIDATION_FAILED", "cursor must be an integer"), rid)
        try:
            projection = manager.read(session_id, cursor=cursor, workspace_id=workspace_id or None)
        except ToolError as exc:
            return _error(exc, rid)
        return JSONResponse(content=projection, headers={"X-Request-ID": rid})

    @router.delete("/internal/v1/terminal/sessions/{session_id}")
    async def close(session_id: str, request: Request):
        rid, workspace_id, _ = _ctx(request)
        try:
            manager.close(session_id, workspace_id=workspace_id or None)
        except ToolError as exc:
            return _error(exc, rid)
        return Response(status_code=204, headers={"X-Request-ID": rid})

    return router
