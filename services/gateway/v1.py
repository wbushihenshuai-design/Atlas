"""External /api/v1 routes: runs, model catalog, tools, memory, artifacts.

The gateway authenticates, binds the tenant workspace/principal server-side,
validates frozen contract DTOs (unknown JSON fields rejected), enforces
Idempotency-Key on creations/side effects, propagates X-Request-ID/deadlines,
and proxies to the owning service. It never re-implements domain logic and
never rebuilds the model protocol.

Raw ``reasoning_content`` is internal-only (open question #3): snapshots and
event deltas are stripped unless the server flag ``reasoning.raw_internal``
is enabled AND the principal holds ``reasoning:read``.

The ``/internal/v1/models|tools|memories:search|embedding-profiles`` aliases
are gateway-local compatibility routes for the web workbench (which currently
addresses those paths in mock mode). They apply the same authentication and
rate limiting; the real internal services remain loopback-only (G0 #14).
"""
from __future__ import annotations

import json
import logging
from typing import Any, TypeVar

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ValidationError

from services.gateway.auth import Principal, require_scope
from services.gateway.config import GatewayConfig
from services.gateway.dto import (
    CancelBodyModel,
    CandidateApproveModel,
    CandidateCorrectModel,
    CandidateCreateModel,
    EmptyBodyModel,
    MemoryCreateModel,
    MemoryPatchModel,
    MemorySearchModel,
    RunSpecModel,
    ToolCallModel,
)
from services.gateway.errors import (
    ARTIFACT_ID_RE,
    APPROVAL_ID_RE,
    CALL_ID_RE,
    CANDIDATE_ID_RE,
    EVENT_ID_RE,
    IDEMPOTENCY_KEY_RE,
    MEMORY_ID_RE,
    RUN_ID_RE,
    GatewayError,
    conflict,
    forbidden,
    internal,
    upstream_error,
    validation_failed,
)
from services.gateway.health import check_upstreams, status_payload
from services.gateway.idempotency import fingerprint_payload, in_flight_response, replay_response
from services.gateway.sse import SseParser, serialize
from services.gateway.state import GatewayState
from services.gateway.upstream import (
    UpstreamClient,
    context_headers,
    parse_deadline,
    require_upstream,
    safe_response_headers,
)

logger = logging.getLogger("atlas.gateway")

ModelT = TypeVar("ModelT", bound=BaseModel)


def _rid(request: Request) -> str:
    return request.state.request_id


def _principal(request: Request) -> Principal:
    return request.state.principal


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
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        fields = [
            {"loc": list(err["loc"]), "msg": err["msg"], "type": err["type"]}
            for err in exc.errors()[:20]
        ]
        raise validation_failed("request failed contract validation", details={"fields": fields}) from None


def _safe_json(response: Any) -> Any:
    try:
        return response.json()
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return None


def _upstream_failure(response: Any, rid: str) -> GatewayError:
    """Map an upstream failure, preserving Retry-After when the owner sent one."""
    error = upstream_error(response.status_code, _safe_json(response), rid)
    retry_after = response.headers.get("retry-after")
    if retry_after:
        error.headers["Retry-After"] = retry_after
    return error


def _client_deadline(request: Request) -> str | None:
    value = request.headers.get("x-deadline-at")
    if value is None:
        return None
    if parse_deadline(value) is None:
        raise validation_failed("X-Deadline-At must be an RFC 3339 date-time")
    return value


def _require_idempotency_key(request: Request) -> str:
    key = request.headers.get("idempotency-key")
    if key is None:
        raise validation_failed("Idempotency-Key header is required for this operation")
    if not IDEMPOTENCY_KEY_RE.fullmatch(key):
        raise validation_failed("Idempotency-Key must be 8-128 chars of [A-Za-z0-9._:-]")
    return key


def _require_revision(request: Request) -> str:
    """If-Match: "<revision>" conditional header required by candidate mutations."""
    value = request.headers.get("if-match")
    if not value:
        raise validation_failed('If-Match: "<revision>" is required for this operation')
    stripped = value.strip().strip('"')
    if not stripped.isdigit() or int(stripped) < 1:
        raise validation_failed("If-Match must contain a positive integer revision")
    return value


def _reasoning_authorized(principal: Principal, config: GatewayConfig) -> bool:
    return bool(config.feature_flags.get("reasoning.raw_internal", False)) and principal.has_scope("reasoning:read")


def _check_workspace(workspace_id: str, config: GatewayConfig) -> None:
    if workspace_id != config.workspace_id:
        raise forbidden("workspace_id is not bound to this gateway tenant")


def _json(data: Any, status_code: int, rid: str, extra_headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(content=data, status_code=status_code, headers={"X-Request-ID": rid, **(extra_headers or {})})


def _undo_bridge() -> Any | None:
    """Import the additive undo bridge on demand; None when it is unavailable.

    Lazy on purpose: workspace writes are a frozen contract and undo bookkeeping is
    strictly advisory, so a missing/broken undo substrate must disable recording
    rather than fail (or even import-fail) the write route.
    """
    try:
        from services.gateway import undo_record
    except Exception:  # pragma: no cover - defensive: undo is additive only
        logger.warning("undo recording bridge unavailable; workspace writes proceed unrecorded",
                       exc_info=True)
        return None
    return undo_record


def _undo_applicable(request: Request, write_run_id: str | None) -> tuple[Any | None, Any | None]:
    """(undo bridge, app.state.undo_log) when this request is a recordable PUT write.

    Recording requires all three: a PUT (the only reversible write path here), a
    caller-supplied ``X-Run-ID`` (the write-audit run context the entry is anchored
    to), and the gateway's undo log on ``app.state`` (absent -> recording skipped).
    """
    if request.method != "PUT" or not write_run_id:
        return None, None
    undo_log = getattr(request.app.state, "undo_log", None)
    if undo_log is None:
        return None, None
    return _undo_bridge(), undo_log


async def _proxy_json(
    upstream: UpstreamClient,
    request: Request,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    json_body: Any = None,
    content: bytes | None = None,
    params: dict[str, Any] | None = None,
    deadline_at: str | None = None,
) -> Response:
    """Forward and pass the owner's JSON response through; map failures to envelopes."""
    rid = _rid(request)
    deadline = deadline_at if deadline_at is not None else _client_deadline(request)
    if deadline:
        headers = {**headers, "X-Deadline-At": deadline}
    if content is not None and json_body is None:
        headers = {"Content-Type": "application/json", **headers}
    response = await upstream.request(
        method, url, headers=headers, json_body=json_body, content=content, params=params,
        deadline_at=deadline,
    )
    if response.status_code >= 400:
        raise _upstream_failure(response, rid)
    if response.status_code == 204 or not response.content:
        return Response(status_code=response.status_code, headers={"X-Request-ID": rid})
    data = _safe_json(response)
    if data is None:
        return Response(
            content=response.content, status_code=response.status_code,
            headers={**safe_response_headers(response.headers), "X-Request-ID": rid},
        )
    return _json(data, response.status_code, rid, safe_response_headers(response.headers))


def create_v1_router(state: GatewayState, upstream: UpstreamClient) -> APIRouter:
    config = state.config
    router = APIRouter()

    # ------------------------------------------------------------------ status
    @router.get("/api/v1/status")
    async def v1_status(request: Request):
        checks = await check_upstreams(config, transport_factory=upstream.transport_factory)
        return _json(status_payload(config, checks), 200, _rid(request))

    # -------------------------------------------------------------------- runs
    async def _create_run(request: Request, parent_run_id: str | None) -> Response:
        principal = _principal(request)
        require_scope(principal, "run:write")
        rid = _rid(request)
        body = await _read_json(request)
        if not isinstance(body, dict):
            raise validation_failed("RunSpec must be a JSON object")
        spec = _validate(RunSpecModel, body)
        _check_workspace(spec.workspace_id, config)
        if parent_run_id is not None:
            if not RUN_ID_RE.fullmatch(parent_run_id):
                raise validation_failed("parent run id must match run_<uuid>")
            if spec.parent_run_id != parent_run_id:
                raise validation_failed("RunSpec.parent_run_id must equal the path parent run id")
        key = _require_idempotency_key(request)
        if spec.idempotency_key != key:
            raise validation_failed("Idempotency-Key header must equal RunSpec.idempotency_key")
        deadline = _client_deadline(request)

        if parent_run_id is None:
            base = require_upstream(config.run_url, "run")
            url = f"{base}/internal/v1/runs"
            canonical = "/api/v1/runs"
        else:
            base = require_upstream(config.run_url, "run")
            url = f"{base}/internal/v1/runs/{parent_run_id}/children"
            canonical = "/api/v1/runs/{parent_run_id}/children"

        # Server-side binding: the authenticated principal and request id win
        # over any client claim (contracts/README.md identifiers & context).
        payload = {**body, "principal": principal.to_dict(), "request_id": rid}
        scope = (principal.principal_id, "POST", canonical, key)
        fingerprint = fingerprint_payload("POST", canonical, body=payload)
        outcome, record = state.idempotency.begin(scope, fingerprint, operation_id=spec.run_id)
        if outcome == "reused":
            raise conflict("Idempotency-Key reused with a different request", code="IDEMPOTENCY_KEY_REUSED")
        if outcome == "in_flight":
            return in_flight_response(spec.run_id, rid)
        if outcome == "replay" and record is not None:
            return replay_response(record, rid)

        headers = context_headers(
            rid, principal, config.workspace_id,
            run_id=spec.run_id, parent_run_id=spec.parent_run_id,
            deadline_at=deadline, idempotency_key=key,
        )
        try:
            response = await upstream.request("POST", url, headers=headers, json_body=payload, deadline_at=deadline)
        except GatewayError:
            state.idempotency.abort(scope)
            raise
        if response.status_code >= 400:
            state.idempotency.abort(scope)
            raise _upstream_failure(response, rid)
        result = _safe_json(response)
        if result is None:
            state.idempotency.abort(scope)
            raise internal("run upstream returned a non-JSON response")
        state.idempotency.complete(scope, response.status_code, result)
        return _json(result, response.status_code, rid)

    @router.post("/api/v1/runs")
    async def create_run(request: Request):
        return await _create_run(request, None)

    @router.post("/api/v1/runs/{parent_run_id}/children")
    async def create_child_run(parent_run_id: str, request: Request):
        return await _create_run(request, parent_run_id)

    @router.get("/api/v1/runs/{run_id}")
    async def get_run(run_id: str, request: Request):
        principal = _principal(request)
        require_scope(principal, "run:read")
        if not RUN_ID_RE.fullmatch(run_id):
            raise validation_failed("run id must match run_<uuid>")
        rid = _rid(request)
        base = require_upstream(config.run_url, "run")
        headers = context_headers(
            rid, principal, config.workspace_id, run_id=run_id,
            deadline_at=_client_deadline(request),
        )
        response = await upstream.request(
            "GET", f"{base}/internal/v1/runs/{run_id}", headers=headers,
            deadline_at=_client_deadline(request),
        )
        if response.status_code >= 400:
            raise _upstream_failure(response, rid)
        data = _safe_json(response)
        if not isinstance(data, dict):
            raise internal("run upstream returned an invalid snapshot")
        if not _reasoning_authorized(principal, config):
            output = data.get("output")
            if isinstance(output, dict):
                output.pop("reasoning_content", None)
        return _json(data, response.status_code, rid)

    @router.get("/api/v1/runs/{run_id}/events")
    async def run_events(run_id: str, request: Request):
        principal = _principal(request)
        require_scope(principal, "run:read")
        if not RUN_ID_RE.fullmatch(run_id):
            raise validation_failed("run id must match run_<uuid>")
        rid = _rid(request)
        params: dict[str, Any] = {}
        after_seq = request.query_params.get("after_seq")
        if after_seq is not None:
            if not after_seq.isdigit():
                raise validation_failed("after_seq must be a non-negative integer")
            params["after_seq"] = int(after_seq)
        last_event_id = request.headers.get("last-event-id")
        if last_event_id is not None and not EVENT_ID_RE.fullmatch(last_event_id):
            raise validation_failed("Last-Event-ID must match evt_<uuid>")
        base = require_upstream(config.run_url, "run")
        headers = context_headers(
            rid, principal, config.workspace_id, run_id=run_id,
            deadline_at=_client_deadline(request),
        )
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        authorized = _reasoning_authorized(principal, config)

        client, response = await upstream.begin_stream(
            "GET", f"{base}/internal/v1/runs/{run_id}/events", headers=headers, params=params or None,
        )
        if response.status_code != 200:
            body = await response.aread()
            await upstream.end_stream(client, response)
            try:
                parsed: Any = json.loads(body)
            except (json.JSONDecodeError, UnicodeDecodeError):
                parsed = None
            if response.status_code == 410 and isinstance(parsed, dict) and "oldest_available_seq" in parsed:
                # events.md: the 410 replay window response carries run_id /
                # oldest_available_seq / latest_seq for snapshot recovery.
                return _json(parsed, 410, rid)
            error = upstream_error(response.status_code, parsed, rid)
            retry_after = response.headers.get("retry-after")
            if retry_after:
                error.headers["Retry-After"] = retry_after
            raise error

        parser = SseParser()

        async def events():
            try:
                async for chunk in response.aiter_bytes():
                    for event in parser.feed(chunk):
                        if not event.data:
                            yield serialize(event)
                            continue
                        try:
                            envelope = json.loads(event.data)
                        except json.JSONDecodeError:
                            yield serialize(event)
                            continue
                        if not isinstance(envelope, dict):
                            yield serialize(event)
                            continue
                        if envelope.get("run_id") != run_id or envelope.get("workspace_id") != config.workspace_id:
                            logger.error(
                                "run event binding mismatch request_id=%s run_id=%s; closing stream", rid, run_id,
                            )
                            return
                        payload = envelope.get("payload")
                        if not authorized and isinstance(payload, dict):
                            if "reasoning_content_delta" in payload:
                                payload["reasoning_content_delta"] = ""
                            payload.pop("reasoning_content", None)
                            event.data = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
                        yield serialize(event)
            finally:
                await upstream.end_stream(client, response)

        return StreamingResponse(
            events(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-Request-ID": rid},
        )

    @router.post("/api/v1/runs/{run_id}/cancel")
    async def cancel_run(run_id: str, request: Request):
        principal = _principal(request)
        require_scope(principal, "run:write")
        if not RUN_ID_RE.fullmatch(run_id):
            raise validation_failed("run id must match run_<uuid>")
        rid = _rid(request)
        parsed_body = await _read_json_or_empty(request)
        _validate(CancelBodyModel, parsed_body)
        base = require_upstream(config.run_url, "run")
        headers = context_headers(rid, principal, config.workspace_id, run_id=run_id)
        return await _proxy_json(
            upstream, request, "POST", f"{base}/internal/v1/runs/{run_id}/cancel",
            headers=headers, content=json.dumps(parsed_body).encode("utf-8"),
            deadline_at=_client_deadline(request),
        )

    @router.post("/api/v1/runs/{run_id}/recover")
    async def recover_run(run_id: str, request: Request):
        principal = _principal(request)
        require_scope(principal, "run:write")
        if not RUN_ID_RE.fullmatch(run_id):
            raise validation_failed("run id must match run_<uuid>")
        rid = _rid(request)
        if_match = request.headers.get("if-match")
        if not if_match or not if_match.strip().strip('"').isdigit():
            raise validation_failed('recover requires If-Match: "<last_seq>"')
        parsed_body = await _read_json_or_empty(request)
        _validate(EmptyBodyModel, parsed_body)
        base = require_upstream(config.run_url, "run")
        headers = context_headers(rid, principal, config.workspace_id, run_id=run_id)
        headers["If-Match"] = if_match
        return await _proxy_json(
            upstream, request, "POST", f"{base}/internal/v1/runs/{run_id}/recover",
            headers=headers, content=b"{}",
        )

    # ----------------------------------------------------------- model catalog
    async def _models(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, "run:read")
        rid = _rid(request)
        base = require_upstream(config.model_url, "model")
        headers = context_headers(rid, principal, config.workspace_id)
        return await _proxy_json(
            upstream, request, "GET", base + config.model_catalog_path, headers=headers,
        )

    router.add_api_route("/api/v1/models", _models, methods=["GET"])
    router.add_api_route("/internal/v1/models", _models, methods=["GET"])

    # "接入大脑" onboarding: probe chat + tool-calling (owner always answers 200).
    async def _test_connection(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, "run:read")
        rid = _rid(request)
        base = require_upstream(config.model_url, "model")
        headers = context_headers(rid, principal, config.workspace_id)
        body = await request.body()
        return await _proxy_json(
            upstream, request, "POST", base + "/internal/v1/model/test-connection",
            headers=headers, content=body or b"{}",
        )

    router.add_api_route("/api/v1/model/test-connection", _test_connection, methods=["POST"])
    router.add_api_route("/internal/v1/model/test-connection", _test_connection, methods=["POST"])

    # ------------------------------------------------------------------- tools
    async def _tools_list(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, "tools:execute")
        rid = _rid(request)
        base = require_upstream(config.tools_url, "tools")
        headers = context_headers(rid, principal, config.workspace_id)
        params = {k: request.query_params[k] for k in ("name", "version") if k in request.query_params}
        return await _proxy_json(
            upstream, request, "GET", f"{base}/internal/v1/tools", headers=headers, params=params or None,
        )

    router.add_api_route("/api/v1/tools", _tools_list, methods=["GET"])
    router.add_api_route("/internal/v1/tools", _tools_list, methods=["GET"])

    @router.post("/api/v1/tools:execute")
    async def tools_execute(request: Request):
        principal = _principal(request)
        require_scope(principal, "tools:execute")
        rid = _rid(request)
        body = await _read_json(request)
        if not isinstance(body, dict):
            raise validation_failed("ToolCall must be a JSON object")
        call = _validate(ToolCallModel, body)
        _check_workspace(call.workspace_id, config)
        key = _require_idempotency_key(request)
        if call.idempotency_key != key:
            raise validation_failed("Idempotency-Key header must equal ToolCall.idempotency_key")
        deadline = _client_deadline(request)
        base = require_upstream(config.tools_url, "tools")
        payload = {**body, "principal": principal.to_dict(), "request_id": rid}
        canonical = "/api/v1/tools:execute"
        scope = (principal.principal_id, "POST", canonical, key)
        fingerprint = fingerprint_payload("POST", canonical, body=payload)
        outcome, record = state.idempotency.begin(scope, fingerprint, operation_id=call.call_id)
        if outcome == "reused":
            raise conflict("Idempotency-Key reused with a different request", code="IDEMPOTENCY_KEY_REUSED")
        if outcome == "in_flight":
            return in_flight_response(call.call_id, rid, id_field="call_id")
        if outcome == "replay" and record is not None:
            return replay_response(record, rid)
        headers = context_headers(
            rid, principal, config.workspace_id,
            run_id=call.run_id, deadline_at=deadline, idempotency_key=key,
        )
        try:
            response = await upstream.request(
                "POST", f"{base}/internal/v1/tools:execute", headers=headers, json_body=payload,
                deadline_at=deadline,
            )
        except GatewayError:
            state.idempotency.abort(scope)
            raise
        if response.status_code >= 400:
            state.idempotency.abort(scope)
            raise _upstream_failure(response, rid)
        result = _safe_json(response)
        if result is None:
            state.idempotency.abort(scope)
            raise internal("tools upstream returned a non-JSON response")
        state.idempotency.complete(scope, response.status_code, result)
        return _json(result, response.status_code, rid)

    @router.get("/api/v1/tool-calls/{call_id}")
    async def get_tool_call(call_id: str, request: Request):
        principal = _principal(request)
        require_scope(principal, "tools:execute")
        if not CALL_ID_RE.fullmatch(call_id):
            raise validation_failed("call id must match call_<uuid>")
        rid = _rid(request)
        base = require_upstream(config.tools_url, "tools")
        headers = context_headers(rid, principal, config.workspace_id)
        return await _proxy_json(
            upstream, request, "GET", f"{base}/internal/v1/tool-calls/{call_id}", headers=headers,
        )

    @router.post("/api/v1/tool-calls/{call_id}/cancel")
    async def cancel_tool_call(call_id: str, request: Request):
        principal = _principal(request)
        require_scope(principal, "tools:execute")
        if not CALL_ID_RE.fullmatch(call_id):
            raise validation_failed("call id must match call_<uuid>")
        rid = _rid(request)
        base = require_upstream(config.tools_url, "tools")
        headers = context_headers(rid, principal, config.workspace_id)
        body = await request.body()
        return await _proxy_json(
            upstream, request, "POST", f"{base}/internal/v1/tool-calls/{call_id}/cancel",
            headers=headers, content=body or None,
        )

    async def _approval_action(request: Request, approval_id: str, action: str) -> Response:
        principal = _principal(request)
        require_scope(principal, "approval:write")
        if not APPROVAL_ID_RE.fullmatch(approval_id):
            raise validation_failed("approval id must match apr_<uuid>")
        rid = _rid(request)
        parsed_body = await _read_json_or_empty(request)
        _validate(EmptyBodyModel, parsed_body)
        base = require_upstream(config.tools_url, "tools")
        headers = context_headers(rid, principal, config.workspace_id)
        return await _proxy_json(
            upstream, request, "POST", f"{base}/api/v1/tool-approvals/{approval_id}:{action}",
            headers=headers, content=b"{}",
        )

    @router.post("/api/v1/tool-approvals/{approval_id}:approve")
    async def approve(approval_id: str, request: Request):
        return await _approval_action(request, approval_id, "approve")

    @router.post("/api/v1/tool-approvals/{approval_id}:deny")
    async def deny(approval_id: str, request: Request):
        return await _approval_action(request, approval_id, "deny")

    # ------------------------------------------------------------------ memory
    async def _memory_search(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, "memory:read")
        rid = _rid(request)
        body = await _read_json(request)
        if not isinstance(body, dict):
            raise validation_failed("MemorySearchRequest must be a JSON object")
        search = _validate(MemorySearchModel, body)
        _check_workspace(search.workspace_id, config)
        base = require_upstream(config.memory_url, "memory")
        headers = context_headers(rid, principal, config.workspace_id)
        return await _proxy_json(
            upstream, request, "POST", f"{base}/internal/v1/memories:search",
            headers=headers, json_body=body,
        )

    router.add_api_route("/api/v1/memories:search", _memory_search, methods=["POST"])
    router.add_api_route("/internal/v1/memories:search", _memory_search, methods=["POST"])

    @router.post("/api/v1/memories")
    async def create_memory(request: Request):
        principal = _principal(request)
        require_scope(principal, "memory:write")
        rid = _rid(request)
        body = await _read_json(request)
        if not isinstance(body, dict):
            raise validation_failed("memory create body must be a JSON object")
        create = _validate(MemoryCreateModel, body)
        _check_workspace(create.workspace_id, config)
        key = _require_idempotency_key(request)
        base = require_upstream(config.memory_url, "memory")
        # Single-tenant binding: the owner is the authenticated principal.
        payload = {**body, "owner_principal_id": principal.principal_id}
        canonical = "/api/v1/memories"
        scope = (principal.principal_id, "POST", canonical, key)
        fingerprint = fingerprint_payload("POST", canonical, body=payload)
        outcome, record = state.idempotency.begin(scope, fingerprint)
        if outcome == "reused":
            raise conflict("Idempotency-Key reused with a different request", code="IDEMPOTENCY_KEY_REUSED")
        if outcome == "in_flight":
            return in_flight_response(None, rid)
        if outcome == "replay" and record is not None:
            return replay_response(record, rid)
        headers = context_headers(
            rid, principal, config.workspace_id, idempotency_key=key,
            deadline_at=_client_deadline(request),
        )
        try:
            response = await upstream.request(
                "POST", f"{base}/internal/v1/memories", headers=headers, json_body=payload,
            )
        except GatewayError:
            state.idempotency.abort(scope)
            raise
        if response.status_code >= 400:
            state.idempotency.abort(scope)
            raise _upstream_failure(response, rid)
        result = _safe_json(response)
        if result is None:
            state.idempotency.abort(scope)
            raise internal("memory upstream returned a non-JSON response")
        state.idempotency.complete(scope, response.status_code, result)
        return _json(result, response.status_code, rid)

    @router.get("/api/v1/memories/{memory_id}")
    async def get_memory(memory_id: str, request: Request):
        principal = _principal(request)
        require_scope(principal, "memory:read")
        if not MEMORY_ID_RE.fullmatch(memory_id):
            raise validation_failed("memory id must match mem_<uuid>")
        rid = _rid(request)
        base = require_upstream(config.memory_url, "memory")
        headers = context_headers(rid, principal, config.workspace_id)
        return await _proxy_json(
            upstream, request, "GET", f"{base}/internal/v1/memories/{memory_id}", headers=headers,
        )

    @router.patch("/api/v1/memories/{memory_id}")
    async def patch_memory(memory_id: str, request: Request):
        principal = _principal(request)
        require_scope(principal, "memory:write")
        if not MEMORY_ID_RE.fullmatch(memory_id):
            raise validation_failed("memory id must match mem_<uuid>")
        rid = _rid(request)
        body = await _read_json(request)
        if not isinstance(body, dict):
            raise validation_failed("memory patch body must be a JSON object")
        _validate(MemoryPatchModel, body)
        base = require_upstream(config.memory_url, "memory")
        headers = context_headers(rid, principal, config.workspace_id)
        if_match = request.headers.get("if-match")
        if if_match:
            headers["If-Match"] = if_match
        return await _proxy_json(
            upstream, request, "PATCH", f"{base}/internal/v1/memories/{memory_id}",
            headers=headers, json_body=body,
        )

    @router.delete("/api/v1/memories/{memory_id}")
    async def delete_memory(memory_id: str, request: Request):
        principal = _principal(request)
        require_scope(principal, "memory:write")
        if not MEMORY_ID_RE.fullmatch(memory_id):
            raise validation_failed("memory id must match mem_<uuid>")
        rid = _rid(request)
        base = require_upstream(config.memory_url, "memory")
        headers = context_headers(rid, principal, config.workspace_id)
        if_match = request.headers.get("if-match")
        if if_match:
            headers["If-Match"] = if_match
        return await _proxy_json(
            upstream, request, "DELETE", f"{base}/internal/v1/memories/{memory_id}", headers=headers,
        )

    @router.post("/api/v1/memories/{memory_id}:forget")
    async def forget_memory(memory_id: str, request: Request):
        principal = _principal(request)
        require_scope(principal, "memory:write")
        if not MEMORY_ID_RE.fullmatch(memory_id):
            raise validation_failed("memory id must match mem_<uuid>")
        rid = _rid(request)
        base = require_upstream(config.memory_url, "memory")
        headers = context_headers(rid, principal, config.workspace_id)
        return await _proxy_json(
            upstream, request, "POST", f"{base}/internal/v1/memories/{memory_id}:forget",
            headers=headers, content=b"{}",
        )

    async def _embedding_profiles(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, "memory:read")
        rid = _rid(request)
        base = require_upstream(config.memory_url, "memory")
        headers = context_headers(rid, principal, config.workspace_id)
        return await _proxy_json(
            upstream, request, "GET", f"{base}/internal/v1/embedding-profiles",
            headers=headers, params={"workspace_id": config.workspace_id},
        )

    router.add_api_route("/api/v1/memory/embedding-profiles", _embedding_profiles, methods=["GET"])
    router.add_api_route("/internal/v1/embedding-profiles", _embedding_profiles, methods=["GET"])

    # ------------------------------------------------- memory candidates (M2)
    # Additive surface owned by memory (G0: 自动记忆先入候选，支持查看、更正、遗忘).
    # The gateway checks scope + workspace binding; the memory owner re-checks
    # principal/workspace ACL from the injected context (double ACL per contract).
    async def _propose_candidate(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, "memory:write")
        rid = _rid(request)
        body = await _read_json(request)
        if not isinstance(body, dict):
            raise validation_failed("candidate create body must be a JSON object")
        create = _validate(CandidateCreateModel, body)
        _check_workspace(create.workspace_id, config)
        key = _require_idempotency_key(request)
        base = require_upstream(config.memory_url, "memory")
        canonical = "/api/v1/memory-candidates"
        scope = (principal.principal_id, "POST", canonical, key)
        fingerprint = fingerprint_payload("POST", canonical, body=body)
        outcome, record = state.idempotency.begin(scope, fingerprint)
        if outcome == "reused":
            raise conflict("Idempotency-Key reused with a different request", code="IDEMPOTENCY_KEY_REUSED")
        if outcome == "in_flight":
            return in_flight_response(None, rid)
        if outcome == "replay" and record is not None:
            return replay_response(record, rid)
        headers = context_headers(
            rid, principal, config.workspace_id, idempotency_key=key,
            deadline_at=_client_deadline(request),
        )
        try:
            response = await upstream.request(
                "POST", f"{base}/internal/v1/memory-candidates", headers=headers, json_body=body,
            )
        except GatewayError:
            state.idempotency.abort(scope)
            raise
        if response.status_code >= 400:
            state.idempotency.abort(scope)
            raise _upstream_failure(response, rid)
        result = _safe_json(response)
        if result is None:
            state.idempotency.abort(scope)
            raise internal("memory upstream returned a non-JSON response")
        state.idempotency.complete(scope, response.status_code, result)
        return _json(result, response.status_code, rid)

    router.add_api_route("/api/v1/memory-candidates", _propose_candidate, methods=["POST"])
    router.add_api_route("/internal/v1/memory-candidates", _propose_candidate, methods=["POST"])

    async def _list_candidates(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, "memory:read")
        rid = _rid(request)
        requested_ws = request.query_params.get("workspace_id", config.workspace_id)
        _check_workspace(requested_ws, config)
        base = require_upstream(config.memory_url, "memory")
        headers = context_headers(rid, principal, config.workspace_id)
        return await _proxy_json(
            upstream, request, "GET", f"{base}/internal/v1/memory-candidates",
            headers=headers, params={"workspace_id": config.workspace_id},
        )

    router.add_api_route("/api/v1/memory-candidates", _list_candidates, methods=["GET"])
    router.add_api_route("/internal/v1/memory-candidates", _list_candidates, methods=["GET"])

    def _check_candidate_id(candidate_id: str) -> None:
        if not CANDIDATE_ID_RE.fullmatch(candidate_id):
            raise validation_failed("candidate id must match cand_<uuid>")

    async def _correct_candidate(candidate_id: str, request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, "memory:write")
        _check_candidate_id(candidate_id)
        revision = _require_revision(request)
        rid = _rid(request)
        body = await _read_json(request)
        if not isinstance(body, dict):
            raise validation_failed("candidate correct body must be a JSON object")
        _validate(CandidateCorrectModel, body)
        base = require_upstream(config.memory_url, "memory")
        headers = context_headers(rid, principal, config.workspace_id)
        headers["If-Match"] = revision
        return await _proxy_json(
            upstream, request, "PATCH", f"{base}/internal/v1/memory-candidates/{candidate_id}",
            headers=headers, json_body=body,
        )

    router.add_api_route("/api/v1/memory-candidates/{candidate_id}", _correct_candidate, methods=["PATCH"])
    router.add_api_route("/internal/v1/memory-candidates/{candidate_id}", _correct_candidate, methods=["PATCH"])

    async def _approve_candidate(candidate_id: str, request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, "memory:write")
        _check_candidate_id(candidate_id)
        revision = _require_revision(request)
        rid = _rid(request)
        body = await _read_json_or_empty(request)
        if not isinstance(body, dict):
            raise validation_failed("candidate approve body must be a JSON object")
        _validate(CandidateApproveModel, body)
        base = require_upstream(config.memory_url, "memory")
        headers = context_headers(rid, principal, config.workspace_id)
        headers["If-Match"] = revision
        return await _proxy_json(
            upstream, request, "POST", f"{base}/internal/v1/memory-candidates/{candidate_id}:approve",
            headers=headers, json_body=body,
        )

    router.add_api_route("/api/v1/memory-candidates/{candidate_id}:approve", _approve_candidate, methods=["POST"])
    router.add_api_route("/internal/v1/memory-candidates/{candidate_id}:approve", _approve_candidate, methods=["POST"])

    async def _reject_candidate(candidate_id: str, request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, "memory:write")
        _check_candidate_id(candidate_id)
        revision = _require_revision(request)
        rid = _rid(request)
        base = require_upstream(config.memory_url, "memory")
        headers = context_headers(rid, principal, config.workspace_id)
        headers["If-Match"] = revision
        return await _proxy_json(
            upstream, request, "POST", f"{base}/internal/v1/memory-candidates/{candidate_id}:reject",
            headers=headers, content=b"{}",
        )

    router.add_api_route("/api/v1/memory-candidates/{candidate_id}:reject", _reject_candidate, methods=["POST"])
    router.add_api_route("/internal/v1/memory-candidates/{candidate_id}:reject", _reject_candidate, methods=["POST"])

    async def _forget_candidate(candidate_id: str, request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, "memory:write")
        _check_candidate_id(candidate_id)
        rid = _rid(request)
        base = require_upstream(config.memory_url, "memory")
        headers = context_headers(rid, principal, config.workspace_id)
        return await _proxy_json(
            upstream, request, "DELETE", f"{base}/internal/v1/memory-candidates/{candidate_id}",
            headers=headers,
        )

    router.add_api_route("/api/v1/memory-candidates/{candidate_id}", _forget_candidate, methods=["DELETE"])
    router.add_api_route("/internal/v1/memory-candidates/{candidate_id}", _forget_candidate, methods=["DELETE"])

    # --------------------------------------------------------------- artifacts
    async def _artifact_grant(request: Request, artifact_id: str, action: str) -> Response:
        principal = _principal(request)
        require_scope(principal, "artifacts:read")
        if not ARTIFACT_ID_RE.fullmatch(artifact_id):
            raise validation_failed("artifact id must match art_<uuid>")
        rid = _rid(request)
        parsed_body = await _read_json_or_empty(request)
        _validate(EmptyBodyModel, parsed_body)
        base = require_upstream(config.artifacts_url, "artifacts")
        headers = context_headers(rid, principal, config.workspace_id)
        return await _proxy_json(
            upstream, request, "POST", f"{base}/api/v1/artifacts/{artifact_id}/{action}",
            headers=headers, content=b"{}",
        )

    @router.post("/api/v1/artifacts/{artifact_id}/preview")
    async def artifact_preview(artifact_id: str, request: Request):
        return await _artifact_grant(request, artifact_id, "preview")

    @router.post("/api/v1/artifacts/{artifact_id}/download")
    async def artifact_download(artifact_id: str, request: Request):
        return await _artifact_grant(request, artifact_id, "download")

    async def _documents_generate(request: Request) -> Response:
        # P15: proxy document generation to the artifacts owner's documents face.
        principal = _principal(request)
        require_scope(principal, "artifacts:write")
        rid = _rid(request)
        base = require_upstream(config.artifacts_url, "artifacts")
        headers = context_headers(rid, principal, config.workspace_id,
                                  run_id=request.headers.get("x-run-id"))
        headers["Content-Type"] = "application/json"
        body = await request.body()
        response = await upstream.request(
            "POST", f"{base}/internal/v1/documents/generate", headers=headers, content=body or None,
        )
        if response.status_code >= 400:
            raise _upstream_failure(response, rid)
        return Response(
            content=response.content, status_code=response.status_code,
            headers={**safe_response_headers(response.headers), "X-Request-ID": rid},
        )

    @router.post("/api/v1/documents/generate")
    async def documents_generate(request: Request):
        return await _documents_generate(request)

    @router.post("/internal/v1/documents/generate")
    async def documents_generate_internal(request: Request):
        return await _documents_generate(request)

    async def _workspace_files(workspace_id: str, file_path: str, request: Request) -> Response:
        principal = _principal(request)
        scope = "artifacts:read" if request.method == "GET" else "artifacts:write"
        require_scope(principal, scope)
        _check_workspace(workspace_id, config)
        if not file_path or any(segment in ("..", "") for segment in file_path.split("/")):
            raise validation_failed("file path must be a normalized relative workspace path")
        rid = _rid(request)
        base = require_upstream(config.artifacts_url, "artifacts")
        # Forward the caller's write-audit run context (P10): artifacts requires
        # X-Run-ID for writes. Absent -> unchanged (read paths need no run id).
        headers = context_headers(rid, principal, config.workspace_id,
                                  run_id=request.headers.get("x-run-id"))
        for name in ("if-match", "if-none-match", "content-type"):
            value = request.headers.get(name)
            if value:
                headers[name] = value
        deadline = _client_deadline(request)
        if deadline:
            headers["X-Deadline-At"] = deadline
        url = f"{base}/internal/v1/workspaces/{workspace_id}/files/{file_path}"
        if request.url.query:
            url += "?" + request.url.query
        body = await request.body()
        # Undo recording (additive, best-effort): only a PUT write with a run context
        # is reversible. The before-state must be captured BEFORE the write lands
        # (see services/gateway/undo_record.py: a later read would anchor the undo on
        # the new bytes). Nothing here may alter the proxied write or its response.
        write_run_id = request.headers.get("x-run-id")
        undo, undo_log = _undo_applicable(request, write_run_id)
        undo_headers = context_headers(rid, principal, config.workspace_id) if undo is not None else None
        snapshot = None
        if undo is not None:
            try:
                snapshot = await undo.async_capture_before(
                    upstream.request, base_url=base, workspace_id=workspace_id,
                    path=file_path, headers=undo_headers,
                )
            except Exception:
                logger.warning("undo before-snapshot failed for workspace %s path %s "
                               "(write proceeds unrecorded)", workspace_id, file_path, exc_info=True)
                snapshot = None
        response = await upstream.request(
            request.method, url, headers=headers, content=body or None,
        )
        if response.status_code >= 400:
            raise _upstream_failure(response, rid)
        if undo is not None and snapshot is not None \
                and getattr(snapshot, "captured", False) and 200 <= response.status_code < 300:
            try:
                await undo.async_record_write(
                    undo_log, upstream.request, base_url=base, workspace_id=workspace_id,
                    run_id=write_run_id, path=file_path, before_bytes=snapshot.content,
                    after_bytes=body, headers=undo_headers,
                )
            except Exception:
                logger.warning("undo recording failed for workspace %s path %s (write unaffected)",
                               workspace_id, file_path, exc_info=True)
        return Response(
            content=response.content, status_code=response.status_code,
            headers={**safe_response_headers(response.headers), "X-Request-ID": rid},
        )

    @router.get("/internal/v1/workspaces/{workspace_id}/files/{file_path:path}")
    async def workspace_files_get(workspace_id: str, file_path: str, request: Request):
        return await _workspace_files(workspace_id, file_path, request)

    @router.put("/internal/v1/workspaces/{workspace_id}/files/{file_path:path}")
    async def workspace_files_put(workspace_id: str, file_path: str, request: Request):
        return await _workspace_files(workspace_id, file_path, request)

    @router.patch("/internal/v1/workspaces/{workspace_id}/files/{file_path:path}")
    async def workspace_files_patch(workspace_id: str, file_path: str, request: Request):
        return await _workspace_files(workspace_id, file_path, request)

    @router.delete("/internal/v1/workspaces/{workspace_id}/files/{file_path:path}")
    async def workspace_files_delete(workspace_id: str, file_path: str, request: Request):
        return await _workspace_files(workspace_id, file_path, request)

    return router