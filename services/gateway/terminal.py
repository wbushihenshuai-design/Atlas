"""Terminal session proxy (P10): gateway face over the tools owner terminal routes.

Proxies /internal/v1/terminal/* to the tools owner (tools_url), forwarding the
request method, body and query (cursor). Context headers come from the
authenticated principal + server-bound tenant; client identity headers are never
forwarded. Scope: run:write (terminal sessions execute shell input). Empty
tools_url -> 503 fail-closed. No domain logic re-implemented here.
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response

from services.gateway.auth import Principal, require_scope
from services.gateway.errors import GatewayError, upstream_error
from services.gateway.state import GatewayState
from services.gateway.upstream import (
    UpstreamClient,
    context_headers,
    require_upstream,
    safe_response_headers,
)

WRITE_SCOPE = "run:write"


def _rid(request: Request) -> str:
    return request.state.request_id


def _principal(request: Request) -> Principal:
    return request.state.principal


def _safe_json(response: Any) -> Any:
    try:
        return response.json()
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return None


def _upstream_failure(response: Any, rid: str) -> GatewayError:
    error = upstream_error(response.status_code, _safe_json(response), rid)
    retry_after = response.headers.get("retry-after")
    if retry_after:
        error.headers["Retry-After"] = retry_after
    return error


def create_terminal_router(state: GatewayState, upstream: UpstreamClient) -> APIRouter:
    config = state.config
    router = APIRouter()

    async def _proxy(request: Request, path: str) -> Response:
        principal = _principal(request)
        require_scope(principal, WRITE_SCOPE)
        rid = _rid(request)
        base = require_upstream(config.tools_url, "tools")
        headers = context_headers(rid, principal, config.workspace_id)
        body = await request.body()
        if body:
            headers["Content-Type"] = request.headers.get("content-type", "application/json")
        params = dict(request.query_params)
        url = f"{base}/internal/v1/terminal/{path}"
        response = await upstream.request(
            request.method, url, headers=headers, content=body or None, params=params or None,
        )
        if response.status_code >= 400:
            raise _upstream_failure(response, rid)
        return Response(
            content=response.content, status_code=response.status_code,
            headers={**safe_response_headers(response.headers), "X-Request-ID": rid},
        )

    @router.api_route("/internal/v1/terminal/{path:path}", methods=["GET", "POST", "DELETE"])
    async def terminal_proxy(path: str, request: Request) -> Response:
        return await _proxy(request, path)

    return router
