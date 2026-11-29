"""Legacy adapter: frozen M1 surface, strangler-pattern reverse proxy (Wave 1).

Every legacy route keeps its exact path, query, status, headers and response
shape by proxying to the configurable M1 upstream (default
``http://127.0.0.1:8100``). ``POST /api/chat`` is a true byte-level SSE
passthrough: chunks are forwarded as they arrive, never buffered and never
re-sliced into fake streaming.

The gateway adds the security boundary M1 lacks: authentication (loopback
default), scope checks, rate limiting, optional Idempotency-Key handling and
an audit log line with a synthetic run id for direct tool invocations
(compatibility.md: authenticated, bound to the default workspace; full
ToolCall/ToolResult wrapping belongs to the v1-backed switch, see README).

The run.* -> legacy SSE projection lives in ``legacy_sse.py`` (implemented and
unit-tested); wiring it into a v1-backed legacy mode is deferred until the run
owner exposes session/stats internal APIs (proposed in README.md).
"""
from __future__ import annotations

import hashlib
import json
import logging
import uuid
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

from services.gateway.auth import Principal, require_scope
from services.gateway.errors import (
    IDEMPOTENCY_KEY_RE,
    conflict,
    feature_disabled,
    not_found,
    validation_failed,
)
from services.gateway.idempotency import fingerprint_payload, in_flight_response, replay_response
from services.gateway.state import GatewayState
from services.gateway.upstream import (
    UpstreamClient,
    forwarded_request_headers,
    require_upstream,
    safe_response_headers,
)

logger = logging.getLogger("atlas.gateway")


def _legacy_url(state: GatewayState, request: Request, path: str) -> str:
    base = require_upstream(state.config.legacy_url, "legacy (M1)")
    url = base + path
    if request.url.query:
        url += "?" + request.url.query
    return url


def _sessions_url(state: GatewayState, request: Request, internal_path: str) -> str | None:
    """P01 opt-in: target the run v1 session store; None keeps the M1 default."""
    if not state.config.legacy_sessions_v1:
        return None
    base = require_upstream(state.config.run_url, "run")
    url = base + internal_path
    if request.url.query:
        url += "?" + request.url.query
    return url


async def _proxy_bytes(
    state: GatewayState, upstream: UpstreamClient, request: Request, path: str,
    *, url: str | None = None,
) -> Response:
    """Verbatim non-streaming proxy: status, body and safe headers unchanged."""
    rid = request.state.request_id
    body = await request.body()
    headers = forwarded_request_headers(request.headers, {"X-Request-ID": rid})
    if body and "content-type" not in headers:
        headers["Content-Type"] = request.headers.get("content-type", "application/json")
    target = url if url is not None else _legacy_url(state, request, path)
    response = await upstream.request(
        request.method, target, headers=headers, content=body or None,
    )
    return Response(
        content=response.content,
        status_code=response.status_code,
        headers={**safe_response_headers(response.headers), "X-Request-ID": rid},
    )


async def _proxy_sse(
    state: GatewayState, upstream: UpstreamClient, request: Request, path: str,
) -> Response:
    """True SSE passthrough: yield upstream chunks as they arrive."""
    rid = request.state.request_id
    body = await request.body()
    headers = forwarded_request_headers(request.headers, {"X-Request-ID": rid})
    if body and "content-type" not in headers:
        headers["Content-Type"] = request.headers.get("content-type", "application/json")
    client, response = await upstream.begin_stream(
        "POST", _legacy_url(state, request, path), headers=headers, content=body or None,
    )
    if response.status_code != 200:
        content = await response.aread()
        passthrough_headers = safe_response_headers(response.headers)
        await upstream.end_stream(client, response)
        return Response(
            content=content, status_code=response.status_code,
            headers={**passthrough_headers, "X-Request-ID": rid},
        )

    media_type = response.headers.get("content-type", "text/event-stream")

    async def chunks():
        try:
            async for chunk in response.aiter_bytes():
                yield chunk
        finally:
            await upstream.end_stream(client, response)

    return StreamingResponse(
        chunks(), status_code=200, media_type=media_type,
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-Request-ID": rid},
    )


def _audit_tool_invoke(rid: str, principal: Principal, workspace_id: str, name: str, body: bytes) -> str:
    """Audit direct tool invocation with a synthetic run id; never log arguments."""
    synthetic_run_id = f"run_{uuid.uuid4()}"
    args_fingerprint = hashlib.sha256(body or b"").hexdigest()
    logger.info(
        "legacy tool invoke audit request_id=%s principal=%s workspace=%s synthetic_run_id=%s tool=%s args_sha256=%s",
        rid, principal.principal_id, workspace_id, synthetic_run_id, name, args_fingerprint,
    )
    return synthetic_run_id


def create_legacy_router(state: GatewayState, upstream: UpstreamClient) -> APIRouter:
    config = state.config
    router = APIRouter()

    @router.get("/status")
    async def status(request: Request):
        require_scope(request.state.principal, "run:read")
        return await _proxy_bytes(state, upstream, request, "/status")

    @router.get("/api/config")
    async def api_config(request: Request):
        require_scope(request.state.principal, "run:read")
        return await _proxy_bytes(state, upstream, request, "/api/config")

    @router.post("/api/chat")
    async def chat(request: Request):
        require_scope(request.state.principal, "run:write")
        return await _proxy_sse(state, upstream, request, "/api/chat")

    @router.get("/api/sessions")
    async def sessions(request: Request):
        require_scope(request.state.principal, "run:read")
        return await _proxy_bytes(state, upstream, request, "/api/sessions",
                                  url=_sessions_url(state, request, "/internal/v1/sessions"))

    @router.get("/api/sessions/{sid}/messages")
    async def session_messages(sid: str, request: Request):
        require_scope(request.state.principal, "run:read")
        return await _proxy_bytes(state, upstream, request, f"/api/sessions/{sid}/messages",
                                  url=_sessions_url(state, request, f"/internal/v1/sessions/{sid}/messages"))

    @router.get("/api/memory/search")
    async def memory_search(request: Request):
        require_scope(request.state.principal, "memory:read")
        return await _proxy_bytes(state, upstream, request, "/api/memory/search")

    @router.post("/api/compact")
    async def compact(request: Request):
        require_scope(request.state.principal, "run:write")
        return await _proxy_bytes(state, upstream, request, "/api/compact")

    @router.get("/api/tools")
    async def tools_list(request: Request):
        require_scope(request.state.principal, "tools:execute")
        return await _proxy_bytes(state, upstream, request, "/api/tools")

    @router.post("/api/tools/{name}")
    async def tools_invoke(name: str, request: Request):
        if not config.legacy_tools_enabled:
            raise feature_disabled("direct legacy tool invocation is disabled on this gateway")
        principal: Principal = request.state.principal
        require_scope(principal, "tools:execute")
        rid = request.state.request_id
        body = await request.body()
        url = _legacy_url(state, request, f"/api/tools/{name}")
        headers = forwarded_request_headers(request.headers, {"X-Request-ID": rid})
        if body and "content-type" not in headers:
            headers["Content-Type"] = request.headers.get("content-type", "application/json")
        _audit_tool_invoke(rid, principal, config.workspace_id, name, body)

        key = request.headers.get("idempotency-key")
        if key is None:
            response = await upstream.request("POST", url, headers=headers, content=body or None)
            return Response(
                content=response.content, status_code=response.status_code,
                headers={**safe_response_headers(response.headers), "X-Request-ID": rid},
            )
        if not IDEMPOTENCY_KEY_RE.fullmatch(key):
            raise validation_failed("Idempotency-Key must be 8-128 chars of [A-Za-z0-9._:-]")
        try:
            parsed_body = json.loads(body) if body else {}
        except json.JSONDecodeError:
            parsed_body = body.decode("utf-8", "replace")
        scope = (principal.principal_id, "POST", "/api/tools/{name}", key)
        fingerprint = fingerprint_payload("POST", "/api/tools/{name}", query={"name": name}, body=parsed_body)
        outcome, record = state.idempotency.begin(scope, fingerprint)
        if outcome == "reused":
            raise conflict("Idempotency-Key reused with a different request", code="IDEMPOTENCY_KEY_REUSED")
        if outcome == "in_flight":
            return in_flight_response(None, rid)
        if outcome == "replay" and record is not None:
            return replay_response(record, rid)
        response = await upstream.request("POST", url, headers=headers, content=body or None)
        if response.status_code >= 400:
            state.idempotency.abort(scope)
            return Response(
                content=response.content, status_code=response.status_code,
                headers={**safe_response_headers(response.headers), "X-Request-ID": rid},
            )
        try:
            result_body = response.json()
        except (json.JSONDecodeError, ValueError):
            state.idempotency.abort(scope)
            return Response(
                content=response.content, status_code=response.status_code,
                headers={**safe_response_headers(response.headers), "X-Request-ID": rid},
            )
        state.idempotency.complete(scope, response.status_code, result_body)
        return JSONResponse(
            content=result_body, status_code=response.status_code, headers={"X-Request-ID": rid},
        )

    @router.get("/", response_class=HTMLResponse)
    async def index():
        # Static legacy UI shell, hosted by the gateway itself (compatibility.md).
        # Auth-exempt in middleware: the shell carries no data; every data API
        # it calls remains authenticated.
        try:
            content = Path(config.ui_path).read_text(encoding="utf-8")
        except OSError:
            raise not_found("legacy UI is not available") from None
        return HTMLResponse(content=content)

    return router