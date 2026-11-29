"""Employee/child-run HTTP adapter; mount behind the authenticated gateway."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException

from services.employees.health import health
from services.employees.models import Budget, ChildSpec, EmployeeCard, EmployeeError, GroupPolicy, RootSpec
from services.employees.orchestrator import EmployeeOrchestrator


def _http_error(exc: Exception) -> None:
    if isinstance(exc, EmployeeError):
        status = 404 if exc.code.endswith("NOT_FOUND") else 409
        if exc.code == "PERMISSION_DENIED":
            status = 403
        if exc.code == "BUDGET_EXCEEDED":
            status = 422
        if exc.code == "VALIDATION_FAILED":
            status = 400
        raise HTTPException(status, {"code": exc.code, "message": str(exc)}) from exc
    if isinstance(exc, ValueError):
        raise HTTPException(422, {"code": "INVALID_REQUEST", "message": str(exc)}) from exc
    raise exc


def _public_run(run: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in run.items()
            if key not in {"reasoning", "messages", "initial_messages", "pending_tool"}}


def create_router(service: EmployeeOrchestrator, *, prefix: str = "/api/v1/employees",
                  chat: Any = None, workspace_root: str | None = None, default_model_ref: str = "") -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["employees"])

    @router.get("/health")
    def get_health() -> dict[str, Any]:
        return health(service)

    @router.post("/cards", status_code=201)
    def create_card(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            from services.employees.cards import normalize_mcp_names

            card = EmployeeCard(
                employee_id=payload.get("employee_id") or __import__("services.employees.models", fromlist=["new_id"]).new_id("emp"),
                name=payload["name"], role=payload["role"], skills=tuple(payload.get("skills", [])),
                model_ref=payload["model_ref"], status=payload.get("status", "active"),
                experience_summary=payload.get("experience_summary", ""),
                kind=payload.get("kind", "work"), avatar=payload.get("avatar"),
                parallel=payload.get("parallel"), commands_enabled=bool(payload.get("commands", False)),
                check_enabled=bool(payload.get("check", False)), custom=bool(payload.get("custom", True)),
                mcp=normalize_mcp_names(payload.get("mcp")),
            )
            return service.repository.create_employee(card)
        except (ValueError, KeyError, EmployeeError) as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.get("/cards")
    def cards() -> list[dict[str, Any]]:
        return service.repository.list_employees()

    @router.get("/cards/{employee_id}")
    def get_card(employee_id: str) -> dict[str, Any]:
        try:
            return service.repository.get_employee(employee_id)
        except EmployeeError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.patch("/cards/{employee_id}")
    def set_card_status(employee_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return service.repository.set_employee_status(employee_id, payload["status"])
        except (ValueError, KeyError, EmployeeError) as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.patch("/cards/{employee_id}/fields")
    def set_card_fields(employee_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """spec §5.4 R4: the card API is the only path that writes avatar/parallel/commands/check."""
        try:
            return service.repository.update_card_fields(employee_id, payload)
        except (ValueError, KeyError, EmployeeError) as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.delete("/cards/{employee_id}")
    def remove_card(employee_id: str) -> dict[str, Any]:
        """spec §5.4 R5: custom-only removal; folder moves to employees/.removed/<编号>-<时间>."""
        from services.employees.cards import remove_employee_folder

        try:
            # Soft-delete first (validates custom-only); then move the recoverable folder.
            service.repository.remove_employee(employee_id)
            destination = remove_employee_folder(workspace_root, employee_id) if workspace_root else None
            return {"ok": True, "employee_id": employee_id,
                    "removed_folder": str(destination) if destination else None}
        except (ValueError, KeyError, EmployeeError) as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.post("/cards/{employee_id}/chat")
    async def card_chat(employee_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """spec §5.4 R6/R7: conversation-only employee card chat."""
        if chat is None:
            raise HTTPException(403, {"code": "FEATURE_DISABLED", "message": "employee card chat is not wired"})
        try:
            return await chat.send(employee_id, payload.get("message", ""), session=payload.get("session"))
        except EmployeeError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.post("/dispatch/resolve")
    def dispatch_resolve(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """spec §5.4 R2: one resolver for single/batch/foreground dispatch."""
        from services.employees.dispatch import resolve_dispatch_target, resolve_timeout

        try:
            resolution = resolve_dispatch_target(
                service.repository.list_employees(),
                employee=payload.get("employee"), role=payload.get("role"),
                role_prompt=payload.get("role_prompt"), default_model_ref=default_model_ref,
            )
            timeout = resolve_timeout(resolution.target, payload.get("timeout_seconds"), role=payload.get("role"))
            return {
                "target": resolution.target, "temporary": resolution.temporary,
                "candidates": resolution.candidates, "rejection_reason": resolution.rejection_reason,
                "timeout_seconds": timeout,
            }
        except EmployeeError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.get("/restart-reminders")
    def restart_reminders() -> list[dict[str, Any]]:
        return service.repository.restart_reminders()

    @router.get("/events/pending")
    def events_pending(limit: int = 1000) -> list[dict[str, Any]]:
        return service.repository.pending_events(limit)

    @router.post("/events/mark-published")
    def events_mark_published(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return {"marked": service.repository.mark_events_published(list(payload.get("event_ids", [])))}

    @router.post("/runs", status_code=201)
    def create_root(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            policy = GroupPolicy(**payload.get("policy", {}))
            spec = RootSpec(
                workspace_id=payload["workspace_id"], principal_id=payload["principal_id"],
                scopes=frozenset(payload.get("scopes", [])), budget=Budget(**payload["budget"]), policy=policy,
                request_id=payload.get("request_id") or __import__("services.employees.models", fromlist=["new_id"]).new_id("req"),
            )
            return _public_run(service.create_root(spec))
        except (ValueError, TypeError, KeyError, EmployeeError) as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.post("/runs/{parent_run_id}/children", status_code=201)
    def create_child(parent_run_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            spec = ChildSpec(
                employee_id=payload["employee_id"], messages=tuple(payload["messages"]),
                scopes=frozenset(payload.get("scopes", [])), allowed_tools=frozenset(payload.get("allowed_tools", [])),
                budget=Budget(**payload["budget"]), workspace_id=payload.get("workspace_id"),
                approval_policy=payload.get("approval_policy", "default"),
                requires_review=bool(payload.get("requires_review", False)),
            )
            return _public_run(service.create_child(parent_run_id, spec))
        except (ValueError, TypeError, KeyError, EmployeeError) as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.get("/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        try:
            return _public_run(service.repository.get_run(run_id))
        except EmployeeError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.get("/runs/{root_run_id}/aggregate")
    def aggregate(root_run_id: str) -> dict[str, Any]:
        try:
            return service.aggregate(root_run_id)
        except EmployeeError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.get("/runs/{run_id}/events")
    def events(run_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
        return [event for event in service.repository.events(run_id, after_seq)
                if event["type"] != "run.reasoning.delta"]

    @router.post("/runs/{root_run_id}/start")
    async def start(root_run_id: str) -> dict[str, Any]:
        try:
            return {"started": await service.start(root_run_id)}
        except EmployeeError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.post("/runs/{root_run_id}/wait")
    async def wait(root_run_id: str) -> dict[str, Any]:
        try:
            return await service.wait(root_run_id)
        except EmployeeError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.post("/runs/{run_id}/cancel")
    async def cancel(run_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        try:
            return {"cancelled": await service.cancel(run_id, payload.get("reason", "requested"))}
        except EmployeeError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.post("/runs/{run_id}/retry")
    def retry(run_id: str) -> dict[str, Any]:
        try:
            return _public_run(service.retry(run_id))
        except EmployeeError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.post("/runs/{run_id}/continue")
    def continue_run(run_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """spec §5.4 B7: continue in place, this boot only, positive integer timeout required."""
        try:
            return _public_run(service.continue_run(run_id, payload.get("timeout_seconds")))
        except EmployeeError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.post("/runs/{run_id}/review")
    async def review(run_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            result = await service.review(run_id, bool(payload["approved"]), payload["reviewer"], payload.get("note", ""))
            return {"reviewed_run": _public_run(result["reviewed_run"]),
                    "replacement_run_id": result["replacement_run_id"]}
        except (KeyError, EmployeeError) as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.post("/recover")
    async def recover() -> dict[str, Any]:
        try:
            return {"interrupted": await service.recover()}
        except EmployeeError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    return router
