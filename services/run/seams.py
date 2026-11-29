"""Public dependency seams for the employees dispatch integration.

G0 discipline: the run service never imports another workflow's internal
implementation. Employees integration happens through (a) these structural
protocols — the main agent injects the real employees public objects at
composition time — or (b) ``employees_http.EmployeesHttpSeam`` over the
employees owner's public HTTP router. Both paths are covered by tests.

Injection recipe (main agent, see README §employees 缝接线):
    dispatcher = EmployeeOrchestrator(repository, model, models, tool_executor)
    resolver   = lambda **kw: dispatch.resolve_dispatch_target(repository.list_employees(), **kw)
    timeouts   = services.employees.dispatch          # public pure-function module
    slots      = SlotPool(limit_for=lambda eid: cards.effective_parallel(repository.get_employee(eid)))
    flow       = LoopController(slot_pool=slots)
    check      = services.employees.testing.run_check
    build_copy = workspace.build_test_copy            # Workspace method
    planner    = services.employees.loop.plan_loop
Prerequisite: repository.seed_fixed_roster(default_model_ref=…) before any
reviewer dispatch (INTEGRATION-NOTES #10), otherwise the resolver refuses the
reviewer with 「模型没配好」 and nothing is dispatched.
"""
from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ChildDispatcher(Protocol):
    """EmployeeOrchestrator's public surface (provider.RunOrchestrator + batch).

    ``execute_children`` must create ALL child runs before starting any of them
    (spec §5.4 R1, locked by employees regressions).
    """

    def create_root(self, spec: Any) -> dict[str, Any]: ...
    def create_child(self, parent_run_id: str, spec: Any) -> dict[str, Any]: ...
    async def execute_children(self, parent_run_id: str, specs: list[Any], *,
                               batch_limit: int | None = None, quota: Any = None) -> dict[str, Any]: ...
    async def start(self, root_run_id: str) -> list[str]: ...
    async def wait(self, root_run_id: str, *, timeout: float | None = None) -> dict[str, Any]: ...
    async def cancel(self, run_id: str, reason: str = "requested") -> list[str]: ...
    def aggregate(self, root_run_id: str) -> dict[str, Any]: ...
    async def review(self, run_id: str, approved: bool, reviewer: str, note: str = "") -> dict[str, Any]: ...
    async def aclose(self) -> None: ...


@runtime_checkable
class DispatchResolver(Protocol):
    """One resolver for single/batch/foreground dispatch (spec R2).

    Returns {target, temporary, candidates, rejection_reason, timeout_seconds}.
    """

    def resolve(self, *, employee: str | None = None, role: str | None = None,
                role_prompt: str | None = None, timeout_seconds: Any = None) -> dict[str, Any]: ...


@runtime_checkable
class TimeoutPolicy(Protocol):
    """The public timeout matrix (services.employees.dispatch module shape)."""

    def resolve_timeout(self, card: dict[str, Any] | None, written: Any, *, role: str | None = None) -> int: ...
    def flow_total_cap(self, timeouts: list[Any]) -> int | None: ...
    def batch_item_timeouts(self, outer: dict[str, Any], item: dict[str, Any]) -> dict[str, int]: ...
    def loop_test_timeout(self, task_value: Any, config_value: Any, supervisor_timeout: Any) -> int: ...
    def review_timeout(self, supervisor_timeout: Any, reviewer_default: Any, *, research: bool = False) -> int: ...
    def wait_seconds(self, value: Any, *, no_wait_cap: bool = False) -> int: ...
    def normalize_timeout(self, value: Any) -> int: ...


@runtime_checkable
class SlotPoolSeam(Protocol):
    """Per-employee parallel tickets (spec B5); limit_for reads the card live."""

    async def acquire(self, employee_id: str, task_id: str) -> tuple[str, int | None]: ...
    def release(self, employee_id: str, task_id: str) -> None: ...
    def stop_waiting(self, task_id: str) -> bool: ...


@runtime_checkable
class FlowControllerSeam(Protocol):
    """LoopController joints (spec R9): submit→execute_task→test_step→release→take."""

    def submit(self, *, root_task_id: str, employee_id: str, plan: Any, workspace: Any = None) -> Any: ...
    async def execute_task(self, root_task_id: str, worker: Any) -> dict[str, Any]: ...
    async def test_step(self, root_task_id: str, *, test_command: Any, run_check: Any,
                        build_copy: Any, timeout_seconds: float = 300.0,
                        stop: Any = None) -> dict[str, Any] | None: ...
    def release_slot(self, root_task_id: str) -> None: ...
    async def take(self, root_task_id: str, *, reviewer: Any = None,
                   evidence: dict[str, Any] | None = None) -> str: ...
    def claim_finalize(self, root_task_id: str) -> bool: ...
    def interrupt(self, root_task_id: str | None = None, *, reason: str = "me",
                  actor: str | None = None) -> bool: ...
    def get(self, root_task_id: str) -> Any: ...


@runtime_checkable
class CheckRunner(Protocol):
    """testing.run_check: {state,returncode,output_tail,summary}, polls stop."""

    async def __call__(self, command: Any, *, cwd: Any, timeout_seconds: float,
                       stop: Any = None) -> dict[str, Any]: ...


@runtime_checkable
class TestCopyBuilder(Protocol):
    """workspace.build_test_copy(loop) → fresh test-copy directory per round."""

    def __call__(self, loop: Any) -> Any: ...


@runtime_checkable
class Planner(Protocol):
    """loop.plan_loop: decided at the dispatch moment (spec R8)."""

    def __call__(self, *, writes_code: bool = False, research: bool = False,
                 commands_enabled: bool = False, test_command: Any = None,
                 reviewer_available: bool = False, timeouts: tuple[Any, ...] = ()) -> Any: ...


@runtime_checkable
class PendingReportsSeam(Protocol):
    """R21/R22 gates: terminal-only, view before report, idempotent mark."""

    def view_pending(self) -> list[dict[str, Any]]: ...
    def report(self, task_ids: list[str]) -> list[dict[str, Any]]: ...
    def mark_reported(self, task_ids: list[str]) -> list[str]: ...
