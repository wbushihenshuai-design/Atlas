"""Gateway undo routes (P11 integration).

Exposes the UndoLog core behind the gateway auth boundary. ``workspace_id`` is
bound from the authenticated tenant config, NEVER from the request body (contract
rule). UndoError codes map to HTTP: NOT_FOUND->404, CONFLICT->409, else 400. The
log is shared via ``app.state.undo_log`` so reversible-action owners can record
entries with inverse/forward callables (artifact-inverse wiring is a follow-up).
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool

from services.gateway.auth import require_scope
from services.gateway.errors import conflict, not_found, validation_failed
from services.undo import UndoError, UndoLog


def _map_error(exc: UndoError):
    if exc.code == "NOT_FOUND":
        return not_found(exc.message)
    if exc.code == "CONFLICT":
        return conflict(exc.message)
    return validation_failed(exc.message)


def create_undo_router(state, log: UndoLog) -> APIRouter:
    router = APIRouter()
    config = state.config

    @router.get("/api/undo")
    async def list_undo(request: Request):
        require_scope(request.state.principal, "run:write")
        return {"entries": log.list(config.workspace_id)}

    @router.post("/api/undo/{action_id}/undo")
    async def undo(action_id: str, request: Request):
        require_scope(request.state.principal, "run:write")
        try:
            # Off-loop: entry inverse callables may use the sync HttpArtifactStore
            # bridge, which refuses loop-thread dispatch.
            return await run_in_threadpool(log.undo, action_id, config.workspace_id)
        except UndoError as exc:
            raise _map_error(exc) from None

    @router.post("/api/undo/{action_id}/redo")
    async def redo(action_id: str, request: Request):
        require_scope(request.state.principal, "run:write")
        try:
            return await run_in_threadpool(log.redo, action_id, config.workspace_id)
        except UndoError as exc:
            raise _map_error(exc) from None

    return router
