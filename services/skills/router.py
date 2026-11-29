"""FastAPI routes for the skills owner — SAFE local management face only.

Exposes list/status/toggle/confirm over the real SkillManager + SkillStateStore.
Install/upgrade/rollback need the local-Git lifecycle (remote sources are
disabled by policy), so they are DEFERRED on this face: the routes answer
FEATURE_DISABLED and the manager library remains the only lifecycle path.

The gateway is the authentication boundary: it injects X-Workspace-ID /
X-Principal-ID / X-Request-ID context headers; /internal/v1 never serves an
anonymous caller (README: no anonymous management API). The skill inventory
is host-global — X-Workspace-ID is required caller context (audited on
writes) but does not scope the inventory.

Toggle uses SkillManager.set_enabled(), the trusted management-plane
primitive (contracts/modules-migrations.md). Confirm exposes
SkillManager.confirm() for user-facing first-use enablement (G0 #13):
only a usr_ user principal may approve (no service self-approval), and
the manager revalidates the staged bytes before enabling. This router
never grants declared permissions and never executes skill code. No new
tables; the store is injected by the caller. Deploy only on loopback /
service networks (G0 #14).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import time
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from services.skills.errors import SkillError
from services.skills.manager import SkillManager
from services.skills.store import SkillState, SkillVersion

_ERROR_STATUS = {
    "VALIDATION_FAILED": 400, "INVALID_MANIFEST": 400,
    "UNAUTHENTICATED": 401,
    "FORBIDDEN": 403, "FEATURE_DISABLED": 403,
    "NOT_FOUND": 404,
    "CONFLICT": 409,
    "APPROVAL_INVALID": 422,
    "UPSTREAM_UNAVAILABLE": 503,
    "INTERNAL": 500,
}

_DEFAULT_REQUEST_ID = "req_00000000-0000-7000-8000-000000000000"

# G0 #13: first-use enablement binds a user principal; mirrors manager._USER_ID.
_USER_ID = re.compile(r"^usr_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _request_id(request: Request) -> str:
    return request.headers.get("x-request-id") or _DEFAULT_REQUEST_ID


def _error_response(exc: Exception, request_id: str) -> JSONResponse:
    if isinstance(exc, SkillError):
        content = exc.as_dict()
        code = exc.code
    else:
        content = {"code": "INTERNAL", "message": "skill request failed", "retryable": False}
        code = "INTERNAL"
    content["request_id"] = request_id
    return JSONResponse(status_code=_ERROR_STATUS.get(code, 500), content={"error": content})


def _context(request: Request) -> tuple[str, str]:
    """Require the gateway-injected caller context; skills stay host-global."""
    principal_id = request.headers.get("x-principal-id")
    if not principal_id:
        raise SkillError("UNAUTHENTICATED", "authenticated principal context is required")
    workspace_id = request.headers.get("x-workspace-id")
    if not workspace_id:
        raise SkillError("VALIDATION_FAILED", "X-Workspace-ID context header is required")
    return workspace_id, principal_id


def _summary(state: SkillState) -> dict[str, Any]:
    return {"name": state.name, "version": state.current_version, "enabled": state.enabled,
            "description": state.description, "permissions": list(state.permissions),
            "installed_at": state.installed_at, "updated_at": state.updated_at}


def _detail(state: SkillState, version: SkillVersion | None) -> dict[str, Any]:
    # No host paths in payloads: the immutable version directory stays internal.
    return {**_summary(state), "status": "installed",
            "commit": version.commit if version is not None else None}


def _deferred(operation: str) -> SkillError:
    return SkillError("FEATURE_DISABLED",
                      f"skill {operation} is deferred on the HTTP face; the local-Git manager "
                      "library remains the only lifecycle path")


def create_router(manager: SkillManager) -> APIRouter:
    router = APIRouter()

    @router.get("/health/live")
    def live() -> dict[str, Any]:
        return {"ok": True, "service": "skills"}

    @router.get("/health/ready")
    def ready() -> Any:
        started = time.perf_counter()
        try:
            manager.store.list_skills()
            checks = {"store": {"status": "pass", "latency_ms": int((time.perf_counter() - started) * 1000)}}
            return {"status": "ready", "service": "skills", "version": "1.0.0",
                    "schema_version": 1, "time": _now(), "checks": checks}
        except Exception:
            return JSONResponse(status_code=503, content={
                "status": "not_ready", "service": "skills", "version": "1.0.0",
                "schema_version": 1, "time": _now(),
                "checks": {"store": {"status": "fail", "latency_ms": 0, "error": "store unavailable"}}})

    @router.get("/internal/v1/skills")
    def list_skills(request: Request) -> Any:
        rid = _request_id(request)
        try:
            _context(request)
            states = manager.store.list_skills()
            payload = {"skills": [_summary(state) for state in states],
                       "installed": len(states), "enabled": sum(state.enabled for state in states)}
            return JSONResponse(content=payload, headers={"X-Request-ID": rid})
        except SkillError as exc:
            return _error_response(exc, rid)

    @router.get("/internal/v1/skills/{name:path}")
    def get_skill(name: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            _context(request)
            state = manager.store.get_skill(name)
            if state is None:
                raise SkillError("NOT_FOUND", "skill is not installed")
            version = manager.store.get_version(name, state.current_version)
            return JSONResponse(content=_detail(state, version), headers={"X-Request-ID": rid})
        except SkillError as exc:
            return _error_response(exc, rid)

    @router.post("/internal/v1/skills/{name:path}/toggle")
    async def toggle(name: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            workspace_id, principal_id = _context(request)
            try:
                body = json.loads(await request.body() or b"{}")
            except ValueError:
                raise SkillError("VALIDATION_FAILED", "toggle body must be JSON") from None
            if not isinstance(body, dict) or set(body) != {"enabled"}:
                raise SkillError("VALIDATION_FAILED", "toggle body must be a JSON object with exactly the enabled field")
            enabled = body["enabled"]
            if not isinstance(enabled, bool):
                raise SkillError("VALIDATION_FAILED", "enabled must be a boolean")
            if manager.store.get_skill(name) is None:
                raise SkillError("NOT_FOUND", "skill is not installed")
            # Management-plane primitive (audited by the manager). First-use
            # user confirmation stays confirm(), routed by the gateway/tools owner.
            state = manager.set_enabled(name, enabled)
            manager.store.audit("http_toggle", name,
                                {"enabled": enabled, "principal_id": principal_id,
                                 "workspace_id": workspace_id, "request_id": rid})
            version = manager.store.get_version(name, state.current_version)
            return JSONResponse(content=_detail(state, version), headers={"X-Request-ID": rid})
        except SkillError as exc:
            return _error_response(exc, rid)

    @router.post("/internal/v1/skills/{name:path}/confirm")
    async def confirm(name: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            workspace_id, principal_id = _context(request)
            try:
                body = json.loads(await request.body() or b"{}")
            except ValueError:
                raise SkillError("VALIDATION_FAILED", "confirm body must be JSON") from None
            if not isinstance(body, dict) or set(body) != {"approver"}:
                raise SkillError("VALIDATION_FAILED", "confirm body must be a JSON object with exactly the approver field")
            approver = body["approver"]
            # G0 #13: only a user principal may grant first-use enablement; a
            # service/channel principal cannot self-approve. manager.confirm
            # re-checks the approver and revalidates the staged bytes.
            if not isinstance(approver, str) or not _USER_ID.fullmatch(approver):
                raise SkillError("VALIDATION_FAILED", "approver must be a usr_ user principal")
            if manager.store.get_skill(name) is None:
                raise SkillError("NOT_FOUND", "skill is not installed")
            state = manager.confirm(name, approver=approver)
            manager.store.audit("http_confirm", name,
                                {"approver": approver, "principal_id": principal_id,
                                 "workspace_id": workspace_id, "request_id": rid})
            version = manager.store.get_version(name, state.current_version)
            return JSONResponse(content=_detail(state, version), headers={"X-Request-ID": rid})
        except SkillError as exc:
            return _error_response(exc, rid)

    @router.post("/internal/v1/skills/install")
    def install(request: Request) -> Any:
        rid = _request_id(request)
        try:
            _context(request)
            raise _deferred("install")
        except SkillError as exc:
            return _error_response(exc, rid)

    @router.post("/internal/v1/skills/{name:path}/upgrade")
    def upgrade(name: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            _context(request)
            raise _deferred("upgrade")
        except SkillError as exc:
            return _error_response(exc, rid)

    @router.post("/internal/v1/skills/{name:path}/rollback")
    def rollback(name: str, request: Request) -> Any:
        rid = _request_id(request)
        try:
            _context(request)
            raise _deferred("rollback")
        except SkillError as exc:
            return _error_response(exc, rid)

    return router


def create_skills_app(manager: SkillManager) -> FastAPI:
    """Isolated ASGI app for module tests; production composition remains external."""
    app = FastAPI(title="atlas-skills-module")
    app.include_router(create_router(manager))
    return app
