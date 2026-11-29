"""Voice management proxy: gateway face over the voice owner's /internal/v1 routes.

``services/voice/router.py`` owns the read-only voice projection (pipeline status
and the rights-clean model manifest) and exposes it only on
``/internal/v1/voice`` behind the gateway-injected caller context. This module is
the external ``/api/v1/voice`` face: the gateway middleware has already
authenticated the principal, so each route only enforces its scope, injects the
context headers and proxies the owner's bytes/status through.

Scope policy: ``run:read`` for both reads (status and models).

Deliberately no domain logic here (the gateway never re-implements an owner):
- nothing is parsed or re-shaped: the owner's JSON body, status code and safe
  response headers are relayed verbatim;
- the client-supplied ``X-Principal-ID`` / ``X-Workspace-ID`` / ``X-Request-ID``
  are never forwarded — the context comes from the authenticated principal and
  the server-bound tenant only;
- ``>= 400`` maps to the contract error envelope exactly like
  ``v1._documents_generate`` (a well-formed owner envelope is preserved);
- an empty ``voice_url`` answers 503 ``UPSTREAM_UNAVAILABLE`` through
  ``require_upstream`` (fail-closed instead of a misrouted proxy), after the
  scope check.

``services/gateway/service.py`` intentionally does NOT mount this router:
composition, the ``ATLAS_GATEWAY_VOICE_URL`` wiring and any ``upstreams()``
health entry stay with the parent deployment (loopback / service networks only,
G0 #14). ``GatewayConfig.upstreams()`` is deliberately untouched so the frozen
ready/status health contract keeps its exact upstream set.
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

# Owner-side voice face root (it requires the injected context headers).
INTERNAL_VOICE_PREFIX = "/internal/v1/voice"

# Both voice reads are projections: run:read covers status and the model manifest.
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
    """Map an owner failure to a gateway envelope, preserving Retry-After.

    Local copy of the ``v1``/``skills`` helper: a well-formed owner envelope is
    preserved, non-envelope failures normalize through ``errors.upstream_error``
    (>= 500 never relays the owner body), and Retry-After survives when sent.
    """
    error = upstream_error(response.status_code, _safe_json(response), rid)
    retry_after = response.headers.get("retry-after")
    if retry_after:
        error.headers["Retry-After"] = retry_after
    return error


def create_voice_router(state: GatewayState, upstream: UpstreamClient) -> APIRouter:
    """Gateway routes for the voice read face (additive, see module doc)."""
    config = state.config
    router = APIRouter()

    def _base() -> str:
        return require_upstream(config.voice_url, "voice")

    async def _proxy(request: Request, url: str, principal: Principal) -> Response:
        """Forward bytes/status through with the injected caller context."""
        rid = _rid(request)
        # X-Principal-ID / X-Workspace-ID / X-Request-ID come from the
        # authenticated principal and the server-bound tenant, never the client.
        headers = context_headers(rid, principal, config.workspace_id)
        response = await upstream.request("GET", url, headers=headers)
        if response.status_code >= 400:
            raise _upstream_failure(response, rid)
        return Response(
            content=response.content, status_code=response.status_code,
            headers={**safe_response_headers(response.headers), "X-Request-ID": rid},
        )

    @router.get("/api/v1/voice/status")
    async def voice_status(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, READ_SCOPE)
        return await _proxy(request, f"{_base()}{INTERNAL_VOICE_PREFIX}/status", principal)

    @router.get("/api/v1/voice/models")
    async def voice_models(request: Request) -> Response:
        principal = _principal(request)
        require_scope(principal, READ_SCOPE)
        return await _proxy(request, f"{_base()}{INTERNAL_VOICE_PREFIX}/models", principal)

    # Web workbench aliases (same precedent as models/tools/memory /internal/v1).
    @router.get("/internal/v1/voice/status")
    async def voice_status_internal(request: Request) -> Response:
        return await voice_status(request)

    @router.get("/internal/v1/voice/models")
    async def voice_models_internal(request: Request) -> Response:
        return await voice_models(request)

    return router