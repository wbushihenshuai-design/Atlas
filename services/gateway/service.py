"""Gateway service factory (same create_app paradigm as services/model/service.py).

Run: uvicorn services.gateway.service:create_app --factory --host 127.0.0.1 --port 8101

Middleware is pure ASGI (no body buffering) so SSE passthrough stays truly
incremental: request-id validation/generation, authentication, rate limiting,
and a last-resort 500 envelope for unexpected failures.
"""
from __future__ import annotations

import logging
from typing import Any, Mapping

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from services.gateway.auth import authenticate, client_host
from services.gateway.config import SERVICE_NAME, SERVICE_VERSION, GatewayConfig
from services.gateway.errors import (
    REQUEST_ID_RE,
    GatewayError,
    internal,
    new_request_id,
    rate_limited,
    validation_failed,
)
from services.gateway.health import check_upstreams, ready_payload
from services.gateway.idempotency import IdempotencyStore
from services.gateway.legacy import create_legacy_router
from services.gateway.ratelimit import RateLimiter
from services.gateway.state import GatewayState
from services.gateway.upstream import UpstreamClient
from services.gateway.v1 import create_v1_router

logger = logging.getLogger("atlas.gateway")

_EXEMPT_PATHS = {"/health/live", "/health/ready"}


class GatewayMiddleware:
    """Request-id, auth and rate-limit boundary (pure ASGI, stream-safe)."""

    def __init__(self, app: ASGIApp, state: GatewayState) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        config = self.state.config
        path = scope.get("path", "")
        method = scope.get("method", "GET")
        headers = Headers(scope=scope)

        provided_rid = headers.get("x-request-id")
        if provided_rid is not None and not REQUEST_ID_RE.fullmatch(provided_rid):
            response = validation_failed("X-Request-ID must match req_<uuid>").response(new_request_id())
            await response(scope, receive, send)
            return
        rid = provided_rid or new_request_id()
        scope.setdefault("state", {})["request_id"] = rid

        exempt = path in _EXEMPT_PATHS or (path == "/" and method in {"GET", "HEAD"}) \
            or path.startswith("/webhook/")
        if not exempt:
            failure: JSONResponse | None = None
            if self.state.config_error:
                failure = internal("gateway configuration is invalid; see /health/ready").response(rid)
            else:
                try:
                    host = client_host(scope, config.trust_proxy_headers)
                    principal = authenticate(
                        host=host, authorization=headers.get("authorization"), config=config,
                    )
                    scope["state"]["principal"] = principal
                    retry_after = self.state.limiter.check(principal.principal_id)
                    if retry_after > 0:
                        failure = rate_limited(retry_after).response(rid)
                except GatewayError as exc:
                    failure = exc.response(rid)
            if failure is not None:
                await failure(scope, receive, send)
                return

        response_started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                mutable = MutableHeaders(scope=message)
                mutable["X-Request-ID"] = rid
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            logger.exception("unhandled gateway error request_id=%s path=%s", rid, path)
            if not response_started:
                response = internal().response(rid)
                await response(scope, receive, send)
            else:
                raise


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", None) or new_request_id()


def create_app(
    *,
    config: GatewayConfig | None = None,
    env: Mapping[str, str] | None = None,
    transport_factory: Any = None,
) -> FastAPI:
    config_error: str | None = None
    if config is None:
        try:
            config = GatewayConfig.from_env(env)
        except ValueError as exc:
            config = GatewayConfig()
            config_error = str(exc)

    state = GatewayState(
        config=config,
        config_error=config_error,
        idempotency=IdempotencyStore(config.idempotency_ttl_sec),
        limiter=RateLimiter(config.rate_capacity, config.rate_refill_per_sec),
    )
    upstream = UpstreamClient(config, transport_factory=transport_factory)

    # Minimal external surface: no interactive docs/OpenAPI endpoints (G0 #14).
    app = FastAPI(
        title="atlas-gateway", version=SERVICE_VERSION,
        docs_url=None, redoc_url=None, openapi_url=None,
    )
    app.add_middleware(GatewayMiddleware, state=state)

    @app.exception_handler(GatewayError)
    async def _gateway_error(request: Request, exc: GatewayError) -> JSONResponse:
        return exc.response(_request_id(request))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        fields = [
            {"loc": list(err.get("loc", [])), "msg": err.get("msg", ""), "type": err.get("type", "")}
            for err in exc.errors()[:20]
        ]
        return validation_failed(
            "request failed contract validation", details={"fields": fields},
        ).response(_request_id(request))

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        rid = _request_id(request)
        if exc.status_code == 404:
            return GatewayError(404, "NOT_FOUND", "route not found").response(rid)
        if exc.status_code == 405:
            return GatewayError(405, "VALIDATION_FAILED", "method not allowed").response(rid)
        return GatewayError(exc.status_code, "INTERNAL", "request failed").response(rid)

    @app.get("/health/live")
    async def live() -> dict[str, Any]:
        # Never touches databases or downstreams.
        return {"status": "ok", "service": SERVICE_NAME, "version": SERVICE_VERSION}

    @app.get("/health/ready")
    async def ready() -> JSONResponse:
        if state.config_error:
            payload = ready_payload(config, {}, state.config_error)
            return JSONResponse(content=payload, status_code=503)
        checks = await check_upstreams(config, transport_factory=upstream.transport_factory)
        payload = ready_payload(config, checks, None)
        status_code = 503 if payload["status"] == "not_ready" else 200
        return JSONResponse(content=payload, status_code=status_code)

    app.include_router(create_legacy_router(state, upstream))
    app.include_router(create_v1_router(state, upstream))
    if config.wecom_configured:
        import json as _json

        from services.gateway.wecom import create_wecom_router

        async def _wecom_create_run(run_spec: dict) -> Any:
            base = config.run_url.rstrip("/")
            principal = run_spec["principal"]
            headers = {
                "Content-Type": "application/json",
                "X-Request-ID": run_spec["request_id"],
                "X-Workspace-ID": run_spec["workspace_id"],
                "X-Principal-ID": principal["principal_id"],
                "X-Principal-Kind": principal.get("kind", "channel"),
                "X-Scopes": ",".join(principal.get("scopes", [])),
                "X-Run-ID": run_spec["run_id"],
                "Idempotency-Key": run_spec["idempotency_key"],
            }
            response = await upstream.request(
                "POST", f"{base}/internal/v1/runs", headers=headers,
                content=_json.dumps(run_spec).encode("utf-8"))
            if response.status_code >= 400:
                raise RuntimeError(f"run owner returned HTTP {response.status_code}")
            return response.json()

        app.include_router(create_wecom_router(
            token=config.wecom_token, encoding_aes_key=config.wecom_encoding_aes_key,
            corp_id=config.wecom_corp_id, workspace_id=config.workspace_id,
            create_run=_wecom_create_run))
    from services.gateway.undo import create_undo_router
    from services.undo import UndoLog
    undo_log = UndoLog()
    app.state.undo_log = undo_log
    app.include_router(create_undo_router(state, undo_log))
    from services.gateway.skills import create_skills_router
    app.include_router(create_skills_router(state, upstream))
    from services.gateway.voice import create_voice_router
    app.include_router(create_voice_router(state, upstream))
    from services.gateway.employees import create_employees_router
    app.include_router(create_employees_router(state, upstream))
    from services.gateway.terminal import create_terminal_router
    app.include_router(create_terminal_router(state, upstream))
    from services.gateway.desktop import create_desktop_router
    app.include_router(create_desktop_router(state, upstream))
    from services.gateway.browser import create_browser_router
    app.include_router(create_browser_router(state, upstream))
    return app