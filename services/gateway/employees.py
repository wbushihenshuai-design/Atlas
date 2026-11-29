"""Employees roster + memory emotion-state proxy (additive gateway face).

Proxies the web workbench's employees/memory panel reads to the owners:
- GET /api/v1/employees/cards -> employees owner /api/v1/employees/cards
- GET /internal/v1/emotion-state -> memory owner /internal/v1/emotion-state

Same boundary as the voice/skills proxies: scope check first, context headers
from the authenticated principal + server-bound tenant (never the client),
owner bytes/status relayed verbatim, >=400 mapped to the contract envelope,
empty upstream -> 503 fail-closed. No domain logic re-implemented here.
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

READ_SCOPE = "run:read"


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


def create_employees_router(state: GatewayState, upstream: UpstreamClient) -> APIRouter:
    config = state.config
    router = APIRouter()

    async def _proxy(request: Request, url: str, principal: Principal) -> Response:
        rid = _rid(request)
        headers = context_headers(rid, principal, config.workspace_id)
        response = await upstream.request("GET", url, headers=headers)
        if response.status_code >= 400:
            raise _upstream_failure(response, rid)
        return Response(
            content=response.content, status_code=response.status_code,
            headers={**safe_response_headers(response.headers), "X-Request-ID": rid},
        )

    @router.get("/api/v1/employees/cards")
    async def employee_cards(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, READ_SCOPE)
        base = require_upstream(config.employees_url, "employees")
        return await _proxy(request, f"{base}/api/v1/employees/cards", principal)

    @router.get("/internal/v1/emotion-state")
    async def emotion_state(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, READ_SCOPE)
        base = require_upstream(config.memory_url, "memory")
        return await _proxy(request, f"{base}/internal/v1/emotion-state", principal)

    return router
