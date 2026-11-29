"""Desktop proxy: gateway face over the desktop owner's /internal/v1 routes.

``services/desktop/router.py`` owns the capability gate, the action-hash binding
and the execute path (``DesktopService``), and exposes them only on
``/internal/v1/desktop`` behind the gateway-injected caller context. This module
is the external ``/api/v1/desktop`` face.

Scope policy: ``run:read`` for capabilities/observe/screenshot, ``run:write`` for
actions (a desktop action is a run side effect; the *approval* itself is bound
inside the action's ``approval_ref`` and re-verified by the owner).

Deliberately no domain logic here (the gateway never re-implements an owner):
- bodies/status/safe headers are relayed verbatim (the owner already emits the
  contract DesktopResult and the ``{error:{code,message,retryable}}`` envelope);
- client-supplied ``X-Principal-ID`` / ``X-Workspace-ID`` / ``X-Request-ID`` are
  never forwarded — context comes from the authenticated principal;
- an empty ``desktop_url`` answers 503 ``UPSTREAM_UNAVAILABLE`` (fail-closed).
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

# Owner-side desktop face root (it requires the injected context headers).
INTERNAL_DESKTOP_PREFIX = "/internal/v1/desktop"

READ_SCOPE = "run:read"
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
    """Map an owner failure to a gateway envelope, preserving Retry-After."""
    error = upstream_error(response.status_code, _safe_json(response), rid)
    retry_after = response.headers.get("retry-after")
    if retry_after:
        error.headers["Retry-After"] = retry_after
    return error


def create_desktop_router(state: GatewayState, upstream: UpstreamClient) -> APIRouter:
    """Gateway routes for the desktop face (additive, see module doc)."""
    config = state.config
    router = APIRouter()

    def _base() -> str:
        return require_upstream(config.desktop_url, "desktop")

    async def _proxy(request: Request, url: str, principal: Principal,
                     *, method: str = "GET", body: bytes | None = None) -> Response:
        rid = _rid(request)
        headers = context_headers(rid, principal, config.workspace_id)
        if body is not None:
            headers["Content-Type"] = "application/json"
        response = await upstream.request(method, url, headers=headers, content=body)
        if response.status_code >= 400:
            raise _upstream_failure(response, rid)
        return Response(
            content=response.content, status_code=response.status_code,
            headers={**safe_response_headers(response.headers), "X-Request-ID": rid},
        )

    @router.get("/api/v1/desktop/capabilities")
    async def desktop_capabilities(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, READ_SCOPE)
        return await _proxy(request, f"{_base()}{INTERNAL_DESKTOP_PREFIX}/capabilities", principal)

    @router.get("/api/v1/desktop/observe")
    async def desktop_observe(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, READ_SCOPE)
        return await _proxy(request, f"{_base()}{INTERNAL_DESKTOP_PREFIX}/observe", principal)

    @router.get("/api/v1/desktop/screenshot")
    async def desktop_screenshot(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, READ_SCOPE)
        return await _proxy(request, f"{_base()}{INTERNAL_DESKTOP_PREFIX}/screenshot", principal)

    @router.post("/api/v1/desktop/actions")
    async def desktop_actions(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, WRITE_SCOPE)
        return await _proxy(
            request, f"{_base()}{INTERNAL_DESKTOP_PREFIX}/actions", principal,
            method="POST", body=await request.body(),
        )

    # Web workbench aliases (same precedent as models/tools/memory/voice /internal/v1).
    @router.get("/internal/v1/desktop/capabilities")
    async def desktop_capabilities_internal(request: Request) -> Response:
        return await desktop_capabilities(request)

    @router.get("/internal/v1/desktop/observe")
    async def desktop_observe_internal(request: Request) -> Response:
        return await desktop_observe(request)

    @router.get("/internal/v1/desktop/screenshot")
    async def desktop_screenshot_internal(request: Request) -> Response:
        return await desktop_screenshot(request)

    @router.post("/internal/v1/desktop/actions")
    async def desktop_actions_internal(request: Request) -> Response:
        return await desktop_actions(request)

    return router