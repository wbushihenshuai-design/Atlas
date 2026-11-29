"""Browser proxy: gateway face over the browser owner's /internal/v1 routes.

``services/browser/router.py`` owns the single visible controlled window (launch /
bind / actions / observe / screenshot / mirror) and exposes it only on
``/internal/v1/browser`` behind the gateway-injected caller context. This module is
the external ``/api/v1/browser`` face.

Scope policy: ``run:read`` for capabilities/observe/screenshot, ``run:write`` for
launch/close/bind/actions — they mutate the process the owner is responsible for.

Deliberately no domain logic here (the gateway never re-implements an owner):
- JSON bodies, PNG bytes, status and safe headers are relayed verbatim;
- client-supplied ``X-Principal-ID`` / ``X-Workspace-ID`` / ``X-Request-ID`` are
  never forwarded — context comes from the authenticated principal;
- an empty ``browser_url`` answers 503 ``UPSTREAM_UNAVAILABLE`` (fail-closed).

The ``/internal/v1/browser/mirror`` WebSocket is NOT proxied here: the workbench
connects to the owner's WS edge directly (the gateway is a JSON/bytes face and does
not terminate owner sockets — same boundary as the voice media channel).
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

# Owner-side browser face root (it requires the injected context headers).
INTERNAL_BROWSER_PREFIX = "/internal/v1/browser"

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


def create_browser_router(state: GatewayState, upstream: UpstreamClient) -> APIRouter:
    """Gateway routes for the browser face (additive, see module doc)."""
    config = state.config
    router = APIRouter()

    def _base() -> str:
        return require_upstream(config.browser_url, "browser")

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

    @router.get("/api/v1/browser/capabilities")
    async def browser_capabilities(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, READ_SCOPE)
        return await _proxy(request, f"{_base()}{INTERNAL_BROWSER_PREFIX}/capabilities", principal)

    @router.get("/api/v1/browser/observe")
    async def browser_observe(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, READ_SCOPE)
        return await _proxy(request, f"{_base()}{INTERNAL_BROWSER_PREFIX}/observe", principal)

    @router.get("/api/v1/browser/screenshot")
    async def browser_screenshot(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, READ_SCOPE)
        return await _proxy(request, f"{_base()}{INTERNAL_BROWSER_PREFIX}/screenshot", principal)

    @router.post("/api/v1/browser/launch")
    async def browser_launch(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, WRITE_SCOPE)
        return await _proxy(request, f"{_base()}{INTERNAL_BROWSER_PREFIX}/launch", principal,
                            method="POST", body=await request.body())

    @router.post("/api/v1/browser/bind")
    async def browser_bind(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, WRITE_SCOPE)
        return await _proxy(request, f"{_base()}{INTERNAL_BROWSER_PREFIX}/bind", principal,
                            method="POST", body=await request.body())

    @router.post("/api/v1/browser/actions")
    async def browser_actions(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, WRITE_SCOPE)
        return await _proxy(request, f"{_base()}{INTERNAL_BROWSER_PREFIX}/actions", principal,
                            method="POST", body=await request.body())

    @router.post("/api/v1/browser/close")
    async def browser_close(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, WRITE_SCOPE)
        return await _proxy(request, f"{_base()}{INTERNAL_BROWSER_PREFIX}/close", principal,
                            method="POST", body=await request.body())

    # Web workbench aliases (same precedent as models/tools/memory/voice /internal/v1).
    @router.get("/internal/v1/browser/capabilities")
    async def browser_capabilities_internal(request: Request) -> Response:
        return await browser_capabilities(request)

    @router.get("/internal/v1/browser/observe")
    async def browser_observe_internal(request: Request) -> Response:
        return await browser_observe(request)

    @router.get("/internal/v1/browser/screenshot")
    async def browser_screenshot_internal(request: Request) -> Response:
        return await browser_screenshot(request)

    @router.post("/internal/v1/browser/launch")
    async def browser_launch_internal(request: Request) -> Response:
        return await browser_launch(request)

    @router.post("/internal/v1/browser/bind")
    async def browser_bind_internal(request: Request) -> Response:
        return await browser_bind(request)

    @router.post("/internal/v1/browser/actions")
    async def browser_actions_internal(request: Request) -> Response:
        return await browser_actions(request)

    @router.post("/internal/v1/browser/close")
    async def browser_close_internal(request: Request) -> Response:
        return await browser_close(request)

    return router