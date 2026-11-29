"""FastAPI routes for the run owner; the main agent owns composition (loopback :8102).

Surface = gateway README §6 proposal (1:1 with the frozen external face under
/internal/v1) + the legacy aggregation quartet (sessions/messages/compact/stats,
shapes verbatim per contracts/compatibility.md) + additive dispatch/relay faces
(unfrozen; documented in README.md).

The gateway is the authentication boundary: it injects X-Principal-*/X-Workspace-ID/
X-Scopes/X-Run-ID context headers and overwrites RunSpec principal/request_id.
This router cross-checks headers against the body (mismatch → 400), re-checks
scopes (double ACL) and never accepts an external client identity directly.
Deploy only on loopback/service networks (G0 #14).
"""
from __future__ import annotations

import json
from typing import Any, TypeVar

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ValidationError

from services.run.context import (
    RequestContext,
    bind_context,
    cross_check_body,
    require_loopback,
    require_scope,
    workspace_guard,
)
from services.run.dto import (
    CancelBodyModel,
    EmptyBodyModel,
    RunSpecModel,
)
from services.run.errors import not_found, validation_failed
from services.run.ids import (
    EVENT_ID_RE,
    IDEMPOTENCY_KEY_RE,
    RUN_ID_RE,
    SESSION_ID_RE,
)

ModelT = TypeVar("ModelT", bound=BaseModel)


def _rid(request: Request) -> str:
    return getattr(request.state, "request_id", "") or ""


async def _read_json(request: Request) -> Any:
    body = await request.body()
    if not body:
        raise validation_failed("request body must be a JSON object")
    try:
        return json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise validation_failed("request body must be valid JSON") from None


async def _read_json_or_empty(request: Request) -> Any:
    body = await request.body()
    if not body:
        return {}
    try:
        return json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise validation_failed("request body must be valid JSON") from None


def _validate(model: type[ModelT], data: Any) -> ModelT:
    if not isinstance(data, dict):
        raise validation_failed("request body must be a JSON object")
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        fields = [{"loc": list(err["loc"]), "msg": err["msg"], "type": err["type"]}
                  for err in exc.errors()[:20]]
        raise validation_failed("request failed contract validation", details={"fields": fields}) from None


def _check_run_id(run_id: str) -> None:
    if not RUN_ID_RE.fullmatch(run_id):
        raise validation_failed("run id must match run_<uuid>")


def _reasoning_authorized(ctx: RequestContext, service: Any) -> bool:
    return bool(service.config.feature_flags.get("reasoning.raw_internal", False)) and ctx.has_scope("reasoning:read")


def create_router(service: Any) -> APIRouter:
    router = APIRouter()
    config = service.config

    # ------------------------------------------------------------------ health
    @router.get("/health/live")
    async def live() -> dict[str, Any]:
        # Zero downstream access (contracts/README.md health table).
        from services.run.config import SERVICE_VERSION

        return {"status": "ok", "service": "run", "version": SERVICE_VERSION}

    @router.get("/health/ready")
    async def ready(request: Request) -> JSONResponse:
        # Self configuration + own schema only; never recursive downstream ready.
        config_error = getattr(request.app.state, "config_error", None)
        status_code, payload = service.ready_payload()
        if config_error:
            payload["status"] = "not_ready"
            payload["checks"]["config"] = {"status": "fail", "latency_ms": 0, "error": "invalid configuration"}
            status_code = 503
        return JSONResponse(content=payload, status_code=status_code)

    @router.get("/api/v1/status")
    async def status(request: Request) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        return JSONResponse(content=service.status_payload(), headers={"X-Request-ID": ctx.request_id})

    # -------------------------------------------------------------------- runs
    async def _create(request: Request, parent_run_id: str | None) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:write")
        body = await _read_json(request)
        spec = _validate(RunSpecModel, body)
        workspace_guard(ctx, config, None)
        cross_check_body(ctx, body)
        key = request.headers.get("idempotency-key")
        if key is None:
            raise validation_failed("Idempotency-Key header is required for run creation")
        if not IDEMPOTENCY_KEY_RE.fullmatch(key):
            raise validation_failed("Idempotency-Key must be 8-128 chars of [A-Za-z0-9._:-]")
        if spec.idempotency_key != key:
            raise validation_failed("Idempotency-Key header must equal RunSpec.idempotency_key")
        if parent_run_id is None:
            if spec.parent_run_id is not None:
                raise validation_failed("root creation must carry parent_run_id=null; use the children route")
            canonical = "/internal/v1/runs"
        else:
            _check_run_id(parent_run_id)
            if spec.parent_run_id != parent_run_id:
                raise validation_failed("RunSpec.parent_run_id must equal the path parent run id")
            canonical = f"/internal/v1/runs/{parent_run_id}/children"
        status_code, payload, headers = await service.create_run(
            spec.model_dump(), ctx, canonical_route=canonical, parent_run_id=parent_run_id,
        )
        return JSONResponse(content=payload, status_code=status_code,
                            headers={"X-Request-ID": ctx.request_id, **headers})

    @router.post("/internal/v1/runs", status_code=202)
    async def create_run(request: Request) -> JSONResponse:
        return await _create(request, None)

    @router.post("/internal/v1/runs/{parent_run_id}/children", status_code=202)
    async def create_child_run(parent_run_id: str, request: Request) -> JSONResponse:
        return await _create(request, parent_run_id)

    @router.get("/internal/v1/runs/{run_id}")
    async def get_run(run_id: str, request: Request) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:read")
        _check_run_id(run_id)
        snapshot = service.snapshot(run_id, ctx)
        if not _reasoning_authorized(ctx, service):
            snapshot["output"].pop("reasoning_content", None)
        return JSONResponse(content=snapshot, headers={"X-Request-ID": ctx.request_id})

    @router.get("/internal/v1/runs/{run_id}/events")
    async def run_events(run_id: str, request: Request) -> Any:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:read")
        _check_run_id(run_id)
        row = service.repository.get_run(run_id)
        if row is None or row["workspace_id"] != ctx.workspace_id:
            raise not_found("run not found")
        after_seq: int | None = None
        raw_after = request.query_params.get("after_seq")
        if raw_after is not None:
            if not raw_after.isdigit():
                raise validation_failed("after_seq must be a non-negative integer")
            after_seq = int(raw_after)
        last_event_id = request.headers.get("last-event-id")
        if last_event_id is not None and not EVENT_ID_RE.fullmatch(last_event_id):
            raise validation_failed("Last-Event-ID must match evt_<uuid>")
        cursor = service.outbox.resolve_cursor(run_id, last_event_id=last_event_id, after_seq=after_seq)
        authorized = _reasoning_authorized(ctx, service)
        return StreamingResponse(
            service.sse_stream(run_id, ctx, cursor=cursor, authorized_reasoning=authorized),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-Request-ID": ctx.request_id},
        )

    @router.post("/internal/v1/runs/{run_id}/cancel")
    async def cancel_run(run_id: str, request: Request) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:write")
        _check_run_id(run_id)
        body = _validate(CancelBodyModel, await _read_json_or_empty(request))
        payload = await service.cancel(run_id, ctx, reason=body.reason, deadline_at=body.deadline_at)
        return JSONResponse(content=payload, headers={"X-Request-ID": ctx.request_id})

    @router.post("/internal/v1/runs/{run_id}/recover")
    async def recover_run(run_id: str, request: Request) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:write")
        _check_run_id(run_id)
        if_match = request.headers.get("if-match")
        if not if_match or not if_match.strip().strip('"').isdigit():
            raise validation_failed('recover requires If-Match: "<last_seq>"')
        _validate(EmptyBodyModel, await _read_json_or_empty(request))
        snapshot = await service.recover(run_id, ctx, if_match=int(if_match.strip().strip('"')))
        if not _reasoning_authorized(ctx, service):
            snapshot["output"].pop("reasoning_content", None)
        return JSONResponse(content=snapshot, headers={"X-Request-ID": ctx.request_id})

    # ------------------------------------------------- legacy aggregation (§6)
    @router.get("/internal/v1/sessions")
    async def sessions(request: Request) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:read")
        workspace_guard(ctx, config, request.query_params.get("workspace_id"))
        return JSONResponse(content=service.sessions(ctx), headers={"X-Request-ID": ctx.request_id})

    @router.get("/internal/v1/sessions/{sid}/messages")
    async def session_messages(sid: str, request: Request) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:read")
        if not SESSION_ID_RE.fullmatch(sid):
            raise validation_failed("session id must match ses_<uuid> or legacy s_<12hex>")
        return JSONResponse(content=service.messages(sid, ctx), headers={"X-Request-ID": ctx.request_id})

    @router.post("/internal/v1/sessions/{sid}/compact")
    async def session_compact(sid: str, request: Request) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:write")
        if not SESSION_ID_RE.fullmatch(sid):
            raise validation_failed("session id must match ses_<uuid> or legacy s_<12hex>")
        await _read_json_or_empty(request)
        payload = await service.compact(sid, ctx)
        return JSONResponse(content=payload, headers={"X-Request-ID": ctx.request_id})

    @router.get("/internal/v1/stats")
    async def stats(request: Request) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:read")
        workspace_guard(ctx, config, request.query_params.get("workspace_id"))
        payload = await service.stats(ctx)
        return JSONResponse(content=payload, headers={"X-Request-ID": ctx.request_id})

    # ------------------------------------------- additive dispatch operation face
    def _dispatch_body(body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise validation_failed("dispatch body must be a JSON object")
        items = body.get("items")
        if not isinstance(items, list) or not items:
            raise validation_failed("dispatch requires a non-empty items array")
        for item in items:
            if not isinstance(item, dict) or not (item.get("message") or item.get("messages")):
                raise validation_failed("each dispatch item needs message or messages")
        return body

    @router.post("/internal/v1/dispatch")
    async def dispatch_batch(request: Request) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:write")
        raw = await _read_json(request)
        workspace_guard(ctx, config, raw.get("workspace_id") if isinstance(raw, dict) else None)
        body = _dispatch_body(raw)
        payload = await service.dispatch.dispatch_batch(body, ctx)
        return JSONResponse(content=payload, headers={"X-Request-ID": ctx.request_id})

    @router.post("/internal/v1/dispatch/flow")
    async def dispatch_flow(request: Request) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:write")
        body = await _read_json(request)
        if not isinstance(body, dict) or not (body.get("message") or body.get("messages")):
            raise validation_failed("flow dispatch needs message or messages")
        payload = await service.dispatch.dispatch_flow(body, ctx)
        return JSONResponse(content=payload, headers={"X-Request-ID": ctx.request_id})

    @router.get("/internal/v1/dispatch/reports/pending")
    async def reports_pending(request: Request) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:read")
        return JSONResponse(content=service.dispatch.reports_pending(), headers={"X-Request-ID": ctx.request_id})

    @router.post("/internal/v1/dispatch/reports/mark-reported")
    async def reports_mark(request: Request) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:write")
        body = await _read_json(request)
        task_ids = body.get("task_ids") if isinstance(body, dict) else None
        if not isinstance(task_ids, list) or not all(isinstance(t, str) for t in task_ids):
            raise validation_failed("task_ids must be an array of strings")
        cleared = service.dispatch.reports_mark(task_ids)
        return JSONResponse(content={"cleared": cleared}, headers={"X-Request-ID": ctx.request_id})

    @router.get("/internal/v1/dispatch/{root_run_id}")
    async def dispatch_status(root_run_id: str, request: Request) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:read")
        _check_run_id(root_run_id)
        payload = await service.dispatch.batch_status(root_run_id, ctx)
        return JSONResponse(content=payload, headers={"X-Request-ID": ctx.request_id})

    @router.post("/internal/v1/dispatch/{root_run_id}/interrupt")
    async def dispatch_interrupt(root_run_id: str, request: Request) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:write")
        _check_run_id(root_run_id)
        body = await _read_json_or_empty(request)
        reason = body.get("reason", "me") if isinstance(body, dict) else "me"
        payload = await service.dispatch.interrupt(root_run_id, str(reason), ctx)
        return JSONResponse(content=payload, headers={"X-Request-ID": ctx.request_id})

    @router.post("/internal/v1/dispatch/runs/{run_id}/review")
    async def dispatch_review(run_id: str, request: Request) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:write")
        _check_run_id(run_id)
        body = await _read_json(request)
        if not isinstance(body, dict) or "approved" not in body or not body.get("reviewer"):
            raise validation_failed("review requires approved (bool) and reviewer")
        payload = await service.dispatch.review(
            run_id, bool(body["approved"]), str(body["reviewer"]), str(body.get("note", "")), ctx,
        )
        return JSONResponse(content=payload, headers={"X-Request-ID": ctx.request_id})

    # ------------------------------------------------ additive outbox relay face
    @router.get("/internal/v1/events/pending")
    async def events_pending(request: Request, limit: int = 1000) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:read")
        return JSONResponse(content=service.repository.pending_events(limit),
                            headers={"X-Request-ID": ctx.request_id})

    @router.post("/internal/v1/events/mark-published")
    async def events_mark_published(request: Request) -> JSONResponse:
        require_loopback(request)
        ctx = bind_context(request, config)
        require_scope(ctx, "run:write")
        body = await _read_json(request)
        event_ids = body.get("event_ids") if isinstance(body, dict) else None
        if not isinstance(event_ids, list) or not all(isinstance(e, str) for e in event_ids):
            raise validation_failed("event_ids must be an array of strings")
        marked = service.repository.mark_events_published(event_ids)
        return JSONResponse(content={"marked": marked}, headers={"X-Request-ID": ctx.request_id})

    return router
