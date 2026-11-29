"""Flow (Loop/LoopController) semantics from spec §5.4 R8/R9/R26 + B5/B7/B8.

Flows live ONLY in memory: a restart never resumes them. The root_task_id stays the
same across fix rounds and so does the workspace. Joints: on_submit (code flow locks
the workspace) → execute_task → test_step (before the slot is released, in a fresh test
copy) → release → take (reviewer / fix / finalize) → on_interrupt. claim_finalize runs
the completion exactly once (one pending report, one notification).
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from services.employees.dispatch import flow_total_cap
from services.employees.models import DEFAULT_PARALLEL, EmployeeError, TERMINAL_STATES
from services.employees.review import parse_verdict

FLOW_CODE = "code"
FLOW_RESEARCH = "research"
STAGES = ("test", "review", "fix", "wait")
MAX_ROUND = 9
MAX_FIX_ROUNDS = 2


@dataclass(frozen=True)
class LoopPlan:
    flow: str
    test_on: bool
    test_off_reason: str
    review_on: bool
    review_off_reason: str
    total_cap_seconds: int | None


def plan_loop(
    *,
    writes_code: bool = False,
    research: bool = False,
    commands_enabled: bool = False,
    test_command: Any = None,
    reviewer_available: bool = False,
    timeouts: tuple[Any, ...] = (),
) -> LoopPlan:
    """spec §5.4 R8 (0x24dfa862): decided at the dispatch moment, not later."""
    flow = FLOW_CODE if writes_code else (FLOW_RESEARCH if research else "")
    test_on = False
    test_off_reason = ""
    if flow != FLOW_CODE:
        test_off_reason = "不走代码流程，不跑测试。"
    elif not commands_enabled:
        test_off_reason = "没开「能跑命令」，跑不了测试。"
    elif not test_command:
        test_off_reason = "没有测试命令（系统不猜），不跑测试。"
    else:
        test_on = True
    review_on = False
    review_off_reason = ""
    if not flow:
        review_off_reason = "不走流程，不派核对。"
    elif not reviewer_available:
        review_off_reason = "核对员不可用（模型没配好）。"
    else:
        review_on = True
    cap = flow_total_cap(list(timeouts)) if flow else None
    return LoopPlan(flow, test_on, test_off_reason, review_on, review_off_reason, cap)


def worth_checking(*, changed_files: int = 0, test_passed: bool | None = None, open_findings: int = 0) -> bool:
    """spec §5.4 R8: after round 1, is the evidence worth a reviewer pass?

    Documented heuristic: nothing changed and nothing open → not worth checking;
    a failed test or any change/open finding → worth checking.
    """
    if test_passed is False:
        return True
    return changed_files > 0 or open_findings > 0


class TaskStopped(EmployeeError):
    def __init__(self, task_id: str):
        super().__init__("TASK_STOPPED", f"排着的活被停下：{task_id}")
        self.task_id = task_id


class SlotPool:
    """spec §5.4 B5: per-employee parallel cap (card value read live, default 5).

    Tickets are ('reserved', limit) / ('bypass', None); waiting tasks hold no thread;
    a stopped queued task goes back to the front of the total queue (ends promptly).
    """

    def __init__(self, limit_for: Callable[[str], int | None] | None = None, *, default_limit: int = DEFAULT_PARALLEL):
        self._limit_for = limit_for
        self._default_limit = default_limit
        self._held: dict[str, int] = {}
        self._waiters: dict[str, deque] = {}
        self._stopped: set[str] = set()
        self._stopped_front: deque[str] = deque()

    def _limit(self, employee_id: str) -> int | None:
        if self._limit_for is not None:
            return self._limit_for(employee_id)
        return self._default_limit

    def held(self, employee_id: str) -> int:
        return self._held.get(employee_id, 0)

    async def acquire(self, employee_id: str, task_id: str) -> tuple[str, int | None]:
        limit = self._limit(employee_id)
        if limit is None:
            return ("bypass", None)
        if task_id in self._stopped:
            self._stopped.discard(task_id)
            if task_id in self._stopped_front:
                self._stopped_front.remove(task_id)
            raise TaskStopped(task_id)
        if self._held.get(employee_id, 0) < limit and not self._waiters.get(employee_id):
            self._held[employee_id] = self._held.get(employee_id, 0) + 1
            return ("reserved", limit)
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._waiters.setdefault(employee_id, deque()).append((task_id, future))
        try:
            outcome = await future
        except asyncio.CancelledError:
            self._remove_waiter(employee_id, task_id)
            raise
        if outcome == "stopped":
            raise TaskStopped(task_id)
        # spec B5: the card cap is read live (outside the lock) when the slot is handed over.
        return ("reserved", self._limit(employee_id))

    def _remove_waiter(self, employee_id: str, task_id: str) -> None:
        waiters = self._waiters.get(employee_id)
        if waiters:
            for entry in list(waiters):
                if entry[0] == task_id:
                    waiters.remove(entry)

    def release(self, employee_id: str, task_id: str) -> None:
        if self._held.get(employee_id, 0) > 0:
            self._held[employee_id] -= 1
        waiters = self._waiters.get(employee_id)
        while waiters:
            next_task, future = waiters.popleft()
            if future.done():
                continue
            if next_task in self._stopped:
                self._stopped.discard(next_task)
                future.set_result("stopped")
                continue
            self._held[employee_id] = self._held.get(employee_id, 0) + 1
            future.set_result("reserved")
            break

    def stop_waiting(self, task_id: str) -> bool:
        """Stop request written; the queued task goes to the front of the total queue."""
        self._stopped.add(task_id)
        self._stopped_front.appendleft(task_id)
        for employee_id, waiters in self._waiters.items():
            for entry in list(waiters):
                if entry[0] == task_id and not entry[1].done():
                    waiters.remove(entry)
                    entry[1].set_result("stopped")
                    return True
        return False


@dataclass
class Loop:
    root_task_id: str
    employee_id: str
    plan: LoopPlan
    workspace: Any = None
    stage: str = "wait"
    round_no: int = 1
    fix_rounds: int = 0
    stopped: bool = False
    stop_reason: str | None = None
    stop_detail: str | None = None
    finalized: bool = False
    review_interrupted: bool = False
    handback: str = ""
    remainder: str = ""
    test_results: list[dict[str, Any]] = field(default_factory=list)
    slot_ticket: tuple[str, int | None] | None = None


def classify_stop_reason(reason: str) -> str:
    """spec §5.4 R26 (0x24dfb756): owner / all / me / other."""
    return reason if reason in ("owner", "all", "me") else "other"


def _stop_detail(loop: Loop) -> str:
    if loop.stage == "review":
        return f"核对员看第{loop.round_no}轮"
    if loop.stage == "test":
        return f"第{loop.round_no}轮测试"
    if loop.stage == "fix":
        return f"阿工改第{loop.round_no}轮"
    return "核对员还在排队"


class PendingReports:
    """spec §5.4 R21/R22: terminal-state-only, view before report, mark_reported idempotent."""

    def __init__(self) -> None:
        self._reports: dict[str, dict[str, Any]] = {}
        self._viewed: set[str] = set()
        self._reported: set[str] = set()

    def add(self, report: dict[str, Any]) -> bool:
        if report.get("state") not in TERMINAL_STATES:
            raise EmployeeError("REPORT_NOT_TERMINAL", "只认终态；status 瞥一眼不算汇报。")
        task_id = report["root_task_id"]
        if task_id in self._reports or task_id in self._reported:
            return False
        self._reports[task_id] = report
        return True

    def view_pending(self) -> list[dict[str, Any]]:
        self._viewed.update(self._reports)
        return list(self._reports.values())

    def report(self, task_ids: list[str]) -> list[dict[str, Any]]:
        unviewed = [task_id for task_id in task_ids if task_id not in self._viewed]
        if unviewed:
            raise EmployeeError("REPORT_WITHOUT_VIEW", "禁止跳过 view_pending 直接汇报。")
        unknown = [task_id for task_id in task_ids if task_id not in self._reports]
        if unknown:
            raise EmployeeError("REPORT_UNKNOWN", f"凭空标记未查看/不存在的任务：{unknown}")
        return [self._reports[task_id] for task_id in task_ids]

    def mark_reported(self, task_ids: list[str]) -> list[str]:
        unviewed = [task_id for task_id in task_ids if task_id not in self._viewed]
        if unviewed:
            raise EmployeeError("REPORT_WITHOUT_VIEW", "禁止跳过 mark_reported 查看前提：先 view_pending。")
        cleared = []
        for task_id in task_ids:
            if task_id in self._reports:
                del self._reports[task_id]
                self._reported.add(task_id)
                cleared.append(task_id)
        return cleared


class LoopController:
    """Memory-only flow owner; a fresh instance after restart has no flows (R8)."""

    def __init__(self, *, slot_pool: SlotPool | None = None):
        self._loops: dict[str, Loop] = {}
        self.slots = slot_pool or SlotPool()
        self.pending = PendingReports()
        self.notifications: list[dict[str, Any]] = []

    def get(self, root_task_id: str) -> Loop | None:
        return self._loops.get(root_task_id)

    def active_loops(self) -> list[Loop]:
        return [loop for loop in self._loops.values() if not loop.stopped and not loop.finalized]

    # -- on_submit -----------------------------------------------------------------
    def submit(self, *, root_task_id: str, employee_id: str, plan: LoopPlan, workspace: Any = None) -> Loop:
        if root_task_id in self._loops:
            raise EmployeeError("LOOP_EXISTS", f"flow already running for {root_task_id}")
        stage = "test" if plan.test_on else ("review" if plan.review_on else "wait")
        loop = Loop(root_task_id=root_task_id, employee_id=employee_id, plan=plan, workspace=workspace, stage=stage)
        if plan.flow == FLOW_CODE and workspace is not None:
            workspace.lock()
        self._loops[root_task_id] = loop
        return loop

    def _active(self, root_task_id: str) -> Loop:
        loop = self._loops.get(root_task_id)
        if loop is None:
            raise EmployeeError("LOOP_NOT_FOUND", f"no in-memory flow for {root_task_id}（重启不续跑）")
        if loop.stopped or loop.finalized:
            raise EmployeeError("LOOP_NOT_ACTIVE", f"flow is {'stopped' if loop.stopped else 'finalized'}")
        return loop

    # -- execute_task (slot held through test_step) ----------------------------------
    async def execute_task(self, root_task_id: str, worker: Callable[[Loop], Any]) -> dict[str, Any]:
        loop = self._active(root_task_id)
        ticket = await self.slots.acquire(loop.employee_id, root_task_id)
        loop.slot_ticket = ticket
        loop = self._active(root_task_id)  # re-check the stop flag before committing the step
        result = await worker(loop)
        if not isinstance(result, dict):
            result = {"handback": str(result)}
        loop.handback = result.get("handback", "")
        return result

    # -- test_step: BEFORE the slot is released, fresh copy each round ----------------
    async def test_step(
        self,
        root_task_id: str,
        *,
        test_command: Any,
        run_check: Callable[..., Any],
        build_copy: Callable[[Loop], Any],
        timeout_seconds: float = 300.0,
        stop: asyncio.Event | None = None,
    ) -> dict[str, Any] | None:
        loop = self._active(root_task_id)
        if not loop.plan.test_on:
            return None
        if not test_command:
            loop.remainder = "没有测试命令（系统不猜），测试没跑。"
            return None
        copy = build_copy(loop)
        result = await run_check(test_command, cwd=copy, timeout_seconds=timeout_seconds, stop=stop)
        loop.test_results.append(result)
        loop.stage = "test"
        return result

    def release_slot(self, root_task_id: str) -> None:
        loop = self._loops.get(root_task_id)
        if loop is not None and loop.slot_ticket is not None:
            if loop.slot_ticket[0] == "reserved":
                self.slots.release(loop.employee_id, root_task_id)
            loop.slot_ticket = None

    # -- take: AFTER the slot is released ----------------------------------------------
    async def take(
        self,
        root_task_id: str,
        *,
        reviewer: Callable[[Loop], Any] | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> str:
        loop = self._active(root_task_id)
        last_test = loop.test_results[-1] if loop.test_results else None
        if loop.plan.test_on and last_test is not None and last_test["state"] != "passed":
            if loop.fix_rounds < MAX_FIX_ROUNDS and loop.round_no < MAX_ROUND:
                loop.fix_rounds += 1
                loop.round_no += 1
                loop.stage = "fix"
                return "fix"
            loop.remainder = f"改满{MAX_FIX_ROUNDS}轮测试还没全过，还剩：{last_test['summary']}"
            self.claim_finalize(root_task_id)
            return "finalize"
        if loop.plan.review_on and not loop.review_interrupted:
            if loop.round_no == 1 and evidence is not None and not worth_checking(**evidence):
                self.claim_finalize(root_task_id)
                return "finalize"
            if reviewer is None:
                loop.stage = "wait"
                return "wait"
            loop.stage = "review"
            reply = await reviewer(loop)
            verdict = parse_verdict(reply if isinstance(reply, str) else str(reply))
            if verdict["passed"]:
                self.claim_finalize(root_task_id)
                return "finalize"
            if loop.round_no < MAX_ROUND:
                loop.round_no += 1
                loop.stage = "fix"
                return "fix"
            loop.remainder = f"核对{MAX_ROUND}轮还没过，还剩：{verdict['reason']}"
            self.claim_finalize(root_task_id)
            return "finalize"
        if loop.review_interrupted:
            loop.remainder = "核对那件被单独停下，整条流程收尾。"
        self.claim_finalize(root_task_id)
        return "finalize"

    # -- on_interrupt --------------------------------------------------------------------
    def interrupt(self, root_task_id: str | None = None, *, reason: str = "me", actor: str | None = None) -> bool:
        classified = classify_stop_reason(reason)
        targets = self.active_loops() if root_task_id is None else [self._loops.get(root_task_id)]
        changed = False
        for loop in targets:
            if loop is None or loop.stopped or loop.finalized:
                continue
            loop.stopped = True
            loop.stop_reason = classified
            loop.stop_detail = _stop_detail(loop)
            if actor:
                loop.stop_detail += f"（{actor}）"
            self.release_slot(loop.root_task_id)
            self.pending.add({
                "root_task_id": loop.root_task_id, "employee_id": loop.employee_id, "state": "cancelled",
                "output": loop.handback, "remainder": loop.stop_detail, "rounds": loop.round_no,
            })
            self.notifications.append({"root_task_id": loop.root_task_id, "kind": "flow_stopped",
                                       "reason": classified, "detail": loop.stop_detail})
            changed = True
        return changed

    def interrupt_review(self, root_task_id: str) -> bool:
        """spec §5.4 R26: stopping only the review task does not stop the whole flow."""
        loop = self._loops.get(root_task_id)
        if loop is None or loop.finalized or loop.review_interrupted:
            return False
        loop.review_interrupted = True
        return True

    # -- claim_finalize: exactly once ------------------------------------------------------
    def claim_finalize(self, root_task_id: str) -> bool:
        loop = self._loops.get(root_task_id)
        if loop is None or loop.finalized or loop.stopped:
            return False
        loop.finalized = True
        if loop.workspace is not None:
            loop.workspace.unlock()
        report = {
            "root_task_id": root_task_id,
            "employee_id": loop.employee_id,
            "state": "succeeded" if not loop.remainder else "failed",
            "output": loop.handback,
            "remainder": loop.remainder,
            "rounds": loop.round_no,
        }
        self.pending.add(report)
        self.notifications.append({"root_task_id": root_task_id, "kind": "flow_finished", "report": report})
        return True