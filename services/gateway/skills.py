"""Skills management proxy: gateway face over the skills owner's /internal/v1 routes.

``services/skills/router.py`` owns the skill inventory (list / detail / toggle /
confirm) and exposes it only on ``/internal/v1/skills`` behind the
gateway-injected caller context. This module is the external ``/api/v1/skills``
face: the gateway middleware has already authenticated the principal, so each
route only enforces its scope, injects the context headers and proxies the
owner's bytes/status through.

Scope policy: ``run:read`` for list/detail, ``run:write`` for toggle/confirm.

Deliberately no domain logic here (the gateway never re-implements an owner):
- the ``{name:path}`` converter keeps the R7 nested identifier
  ``<plugin>/<skill>`` intact and forwards it untouched;
- the JSON body is forwarded verbatim (the owner itself validates the strict
  ``{"enabled": bool}`` / ``{"approver": "usr_…"}`` shapes, principal kind and
  staged-byte revalidation);
- ``>= 400`` maps to the contract error envelope exactly like
  ``v1._documents_generate``;
- an empty ``skills_url`` answers 503 ``UPSTREAM_UNAVAILABLE`` through
  ``require_upstream`` (fail-closed instead of a misrouted proxy).

``services/gateway/service.py`` intentionally does NOT mount this router:
composition, the ``ATLAS_GATEWAY_SKILLS_URL`` wiring and any ``upstreams()``
health entry stay with the parent deployment (loopback / service networks only,
G0 #14).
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

# Owner-side management face root (it requires the injected context headers).
INTERNAL_SKILLS_PREFIX = "/internal/v1/skills"

# Scope per management operation: reads are run:read, side effects run:write.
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
    """Map an owner failure to a gateway envelope, preserving Retry-After.

    Same mapping as ``v1._upstream_failure``: a well-formed owner envelope is
    preserved, non-envelope failures normalize through ``errors.upstream_error``
    (>= 500 never relays the owner body), and Retry-After survives when sent.
    """
    error = upstream_error(response.status_code, _safe_json(response), rid)
    retry_after = response.headers.get("retry-after")
    if retry_after:
        error.headers["Retry-After"] = retry_after
    return error


def create_skills_router(state: GatewayState, upstream: UpstreamClient) -> APIRouter:
    """Gateway routes for the skills management face (additive, see module doc)."""
    config = state.config
    router = APIRouter()

    def _base() -> str:
        return require_upstream(config.skills_url, "skills")

    async def _proxy(request: Request, method: str, url: str, principal: Principal) -> Response:
        """Forward bytes/status through with the injected caller context."""
        rid = _rid(request)
        # X-Principal-ID / X-Workspace-ID / X-Request-ID come from the
        # authenticated principal and the server-bound tenant, never the client.
        headers = context_headers(rid, principal, config.workspace_id)
        body = None if method == "GET" else await request.body()
        if body:
            headers["Content-Type"] = "application/json"
        response = await upstream.request(method, url, headers=headers, content=body)
        if response.status_code >= 400:
            raise _upstream_failure(response, rid)
        return Response(
            content=response.content, status_code=response.status_code,
            headers={**safe_response_headers(response.headers), "X-Request-ID": rid},
        )

    # Registered before the detail route: both patterns are `{name:path}`, and
    # the nested-name suffix routes must claim their own paths first.
    @router.get("/api/v1/skills")
    async def list_skills(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, READ_SCOPE)
        return await _proxy(request, "GET", f"{_base()}{INTERNAL_SKILLS_PREFIX}", principal)

    @router.post("/api/v1/skills/{name:path}/toggle")
    async def toggle_skill(name: str, request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, WRITE_SCOPE)
        return await _proxy(request, "POST", f"{_base()}{INTERNAL_SKILLS_PREFIX}/{name}/toggle", principal)

    @router.post("/api/v1/skills/{name:path}/confirm")
    async def confirm_skill(name: str, request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, WRITE_SCOPE)
        return await _proxy(request, "POST", f"{_base()}{INTERNAL_SKILLS_PREFIX}/{name}/confirm", principal)

    @router.get("/api/v1/skills/{name:path}")
    async def get_skill(name: str, request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, READ_SCOPE)
        return await _proxy(request, "GET", f"{_base()}{INTERNAL_SKILLS_PREFIX}/{name}", principal)

    return router