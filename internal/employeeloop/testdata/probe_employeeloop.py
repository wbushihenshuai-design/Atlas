"""Cross-language probe for internal/employeeloop (employees loop pure logic port).

Run from the repo root:
    python internal/employeeloop/testdata/probe_employeeloop.py

Executes the REAL owner code with no source modification:
  - loop.py: plan_loop (all flow/test/review gate branches + total cap),
    worth_checking, classify_stop_reason, _stop_detail.
  - loop.PendingReports: the R21/R22 gate machine driven through the public
    methods only (add / view_pending / report / mark_reported), including the
    terminal-state gate, duplicate dedupe, view gate for both report and
    mark_reported, REPORT_UNKNOWN after a cleared report, insertion ordering of
    view_pending, and caller ordering of report/mark_reported.
  - loop.LoopController: the pure state decisions of submit / get / active_loops /
    _active / interrupt / interrupt_review / claim_finalize. workspace=None so no
    lock/unlock happens; SlotPool is only constructed, never waited on (no
    asyncio is entered). Notifications and pending reports are the owner's own.

Each case prints one JSON line {"case","out"}; the outputs are hardcoded as Go
pins by gen_test_pins.py. Double-run byte identical (no clock, no uuid, no RNG).
"""
from __future__ import annotations

import dataclasses
import json
import os
import platform
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from services.employees import loop as L  # noqa: E402
from services.employees.models import EmployeeError  # noqa: E402


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def capture(fn):
    try:
        return {"ok": True, "value": fn()}
    except EmployeeError as exc:
        return {"ok": False, "code": exc.code, "message": str(exc)}


def loop_state(loop):
    if loop is None:
        return None
    return {
        "root_task_id": loop.root_task_id,
        "employee_id": loop.employee_id,
        "stage": loop.stage,
        "round_no": loop.round_no,
        "fix_rounds": loop.fix_rounds,
        "stopped": loop.stopped,
        "stop_reason": loop.stop_reason,
        "stop_detail": loop.stop_detail,
        "finalized": loop.finalized,
        "review_interrupted": loop.review_interrupted,
        "handback": loop.handback,
        "remainder": loop.remainder,
        "plan": dataclasses.asdict(loop.plan),
    }


def report_dicts(pending):
    return [dict(report) for report in pending]


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform, "os_name": os.name})

    emit("constants", {
        "FLOW_CODE": L.FLOW_CODE, "FLOW_RESEARCH": L.FLOW_RESEARCH,
        "STAGES": list(L.STAGES), "MAX_ROUND": L.MAX_ROUND, "MAX_FIX_ROUNDS": L.MAX_FIX_ROUNDS,
    })

    # ---- plan_loop ----
    plans = [
        ("none", {}),
        ("code-no-commands", {"writes_code": True}),
        ("code-commands-no-test", {"writes_code": True, "commands_enabled": True}),
        ("code-full", {"writes_code": True, "commands_enabled": True,
                       "test_command": "pytest -q", "reviewer_available": True}),
        ("code-blank-test", {"writes_code": True, "commands_enabled": True, "test_command": "  "}),
        ("code-empty-list-test", {"writes_code": True, "commands_enabled": True, "test_command": []}),
        ("code-list-test", {"writes_code": True, "commands_enabled": True, "test_command": ["pytest", "-q"]}),
        ("research", {"research": True}),
        ("research-review", {"research": True, "reviewer_available": True}),
        ("both", {"writes_code": True, "research": True}),
        ("cap-none-timeout", {"writes_code": True, "reviewer_available": True, "timeouts": (None,)}),
        ("cap-positive", {"writes_code": True, "reviewer_available": True, "timeouts": (300,)}),
        ("cap-zero-str", {"writes_code": True, "timeouts": (0, "abc")}),
        ("cap-zero-float", {"writes_code": True, "timeouts": (0.0, 0)}),
        ("cap-no-flow", {"timeouts": (300,)}),
    ]
    for label, kwargs in plans:
        emit(f"plan[{label}]", dataclasses.asdict(L.plan_loop(**kwargs)))

    # ---- worth_checking ----
    worth = [
        ("nothing", {}),
        ("changed", {"changed_files": 1}),
        ("changed3", {"changed_files": 3}),
        ("open", {"open_findings": 1}),
        ("failed-test", {"test_passed": False}),
        ("failed-test-no-change", {"test_passed": False}),
        ("passed-test", {"test_passed": True}),
        ("passed-no-change", {"test_passed": True}),
        ("passed-changed", {"test_passed": True, "changed_files": 2}),
    ]
    for label, kwargs in worth:
        emit(f"worth[{label}]", L.worth_checking(**kwargs))

    # ---- classify_stop_reason / _stop_detail ----
    for reason in ["owner", "all", "me", "other", "被停下", ""]:
        emit(f"stop_reason[{reason}]", L.classify_stop_reason(reason))

    class _DetailLoop:
        def __init__(self, stage, round_no):
            self.stage = stage
            self.round_no = round_no

    for stage in L.STAGES + ("unknown",):
        for round_no in (1, 2, 9):
            emit(f"stop_detail[{stage},{round_no}]", L._stop_detail(_DetailLoop(stage, round_no)))

    # ---- PendingReports transcript ----
    pending = L.PendingReports()
    steps = []

    def step(name, fn):
        entry = capture(fn)
        entry["op"] = name
        steps.append(entry)

    step("add t1 running", lambda: pending.add({"root_task_id": "t1", "state": "running"}))
    step("add t2 succeeded", lambda: pending.add({"root_task_id": "t2", "state": "succeeded", "output": "done"}))
    step("add t4 failed", lambda: pending.add({"root_task_id": "t4", "state": "failed", "remainder": "x"}))
    step("add t2 duplicate", lambda: pending.add({"root_task_id": "t2", "state": "succeeded"}))
    step("add t2 dup non-terminal", lambda: pending.add({"root_task_id": "t2", "state": "running"}))
    step("view_pending", lambda: report_dicts(pending.view_pending()))
    step("report caller order", lambda: [r["root_task_id"] for r in pending.report(["t4", "t2"])])
    step("add t5 stopped", lambda: pending.add({"root_task_id": "t5", "state": "stopped"}))
    step("add t10 no state", lambda: pending.add({"root_task_id": "t10"}))
    step("mark t4", lambda: pending.mark_reported(["t4"]))
    step("mark t4 again", lambda: pending.mark_reported(["t4"]))
    step("add t4 duplicate", lambda: pending.add({"root_task_id": "t4", "state": "succeeded"}))
    step("view_pending after clear", lambda: report_dicts(pending.view_pending()))
    step("report cleared t4", lambda: [r["root_task_id"] for r in pending.report(["t4"])])
    step("add t6", lambda: pending.add({"root_task_id": "t6", "state": "succeeded"}))
    step("add t7", lambda: pending.add({"root_task_id": "t7", "state": "succeeded"}))
    step("view_pending t2,t6,t7", lambda: [r["root_task_id"] for r in pending.view_pending()])
    step("mark t6,t7", lambda: pending.mark_reported(["t6", "t7"]))
    step("mark t2", lambda: pending.mark_reported(["t2"]))
    step("view_pending empty", lambda: report_dicts(pending.view_pending()))
    step("report t6 after mark", lambda: [r["root_task_id"] for r in pending.report(["t6"])])
    step("add t8", lambda: pending.add({"root_task_id": "t8", "state": "succeeded"}))
    step("mark t8 unviewed", lambda: pending.mark_reported(["t8"]))
    step("view t8", lambda: [r["root_task_id"] for r in pending.view_pending()])
    step("report t8 viewed", lambda: [r["root_task_id"] for r in pending.report(["t8"])])
    step("add t9", lambda: pending.add({"root_task_id": "t9", "state": "succeeded"}))
    step("report t9 unviewed", lambda: [r["root_task_id"] for r in pending.report(["t9"])])
    step("report unknown unviewed", lambda: [r["root_task_id"] for r in pending.report(["nope"])])
    step("mark unknown unviewed", lambda: pending.mark_reported(["nope"]))
    step("report empty", lambda: pending.report([]))
    step("mark empty", lambda: pending.mark_reported([]))
    emit("pending_transcript", steps)

    # ---- LoopController transcript ----
    controller = L.LoopController()
    full = L.plan_loop(writes_code=True, commands_enabled=True, test_command="pytest -q",
                       reviewer_available=True, timeouts=(None,))
    bare = L.plan_loop()
    csteps = []

    def cstep(name, fn):
        entry = capture(fn)
        entry["op"] = name
        csteps.append(entry)

    cstep("submit t1", lambda: loop_state(controller.submit(root_task_id="t1", employee_id="worker", plan=full)))
    cstep("submit t1 duplicate", lambda: loop_state(controller.submit(
        root_task_id="t1", employee_id="worker", plan=full)))
    cstep("submit t2", lambda: loop_state(controller.submit(root_task_id="t2", employee_id="worker", plan=bare)))
    cstep("active ids", lambda: [loop.root_task_id for loop in controller.active_loops()])
    cstep("get missing", lambda: loop_state(controller.get("nope")))
    cstep("active t1", lambda: loop_state(controller._active("t1")))
    cstep("active missing", lambda: loop_state(controller._active("nope")))
    cstep("claim t2", lambda: controller.claim_finalize("t2"))
    cstep("pending after claim", lambda: report_dicts(controller.pending.view_pending()))
    cstep("claim t2 again", lambda: controller.claim_finalize("t2"))
    cstep("active t2 finalized", lambda: loop_state(controller._active("t2")))
    cstep("interrupt t2 finalized", lambda: controller.interrupt("t2"))
    cstep("submit t3", lambda: loop_state(controller.submit(root_task_id="t3", employee_id="worker", plan=full)))
    cstep("t3 handback", lambda: setattr(controller.get("t3"), "handback", "hb") or controller.get("t3").handback)
    cstep("interrupt t3 owner actor", lambda: controller.interrupt("t3", reason="owner", actor="老板"))
    cstep("t3 state", lambda: loop_state(controller.get("t3")))
    cstep("active t3 stopped", lambda: loop_state(controller._active("t3")))
    cstep("pending ids after t3", lambda: [r["root_task_id"] for r in controller.pending.view_pending()])
    cstep("notifications after t3", lambda: list(controller.notifications))
    cstep("interrupt t3 again", lambda: controller.interrupt("t3"))
    cstep("submit t4", lambda: loop_state(controller.submit(root_task_id="t4", employee_id="worker", plan=bare)))
    cstep("submit t5", lambda: loop_state(controller.submit(root_task_id="t5", employee_id="worker", plan=bare)))
    cstep("interrupt all", lambda: controller.interrupt(reason="all"))
    cstep("active ids after all", lambda: [loop.root_task_id for loop in controller.active_loops()])
    cstep("notifications after all", lambda: list(controller.notifications))
    cstep("interrupt all again", lambda: controller.interrupt(reason="all"))
    cstep("interrupt_review t1", lambda: controller.interrupt_review("t1"))
    cstep("interrupt_review t1 again", lambda: controller.interrupt_review("t1"))
    cstep("interrupt_review missing", lambda: controller.interrupt_review("nope"))
    cstep("submit t6", lambda: loop_state(controller.submit(root_task_id="t6", employee_id="worker", plan=bare)))
    cstep("interrupt_review t6", lambda: controller.interrupt_review("t6"))
    cstep("claim t6", lambda: controller.claim_finalize("t6"))
    cstep("interrupt_review t6 finalized", lambda: controller.interrupt_review("t6"))
    cstep("t6 state", lambda: loop_state(controller.get("t6")))

    def stage_set(root_task_id, stage, round_no):
        loop = controller.get(root_task_id)
        loop.stage = stage
        loop.round_no = round_no
        return stage

    cstep("submit t7", lambda: loop_state(controller.submit(root_task_id="t7", employee_id="worker", plan=full)))
    cstep("set t7 review 2", lambda: stage_set("t7", "review", 2))
    cstep("interrupt t7", lambda: controller.interrupt("t7", reason="me"))
    cstep("t7 state", lambda: loop_state(controller.get("t7")))
    cstep("submit t8", lambda: loop_state(controller.submit(root_task_id="t8", employee_id="worker", plan=full)))
    cstep("set t8 fix 9", lambda: stage_set("t8", "fix", 9))
    cstep("interrupt t8 no reason", lambda: controller.interrupt("t8"))
    cstep("t8 state", lambda: loop_state(controller.get("t8")))
    cstep("submit t9", lambda: loop_state(controller.submit(root_task_id="t9", employee_id="worker", plan=full)))
    cstep("set t9 wait 1", lambda: stage_set("t9", "wait", 1))
    cstep("interrupt t9 actor empty", lambda: controller.interrupt("t9", actor=""))
    cstep("t9 state", lambda: loop_state(controller.get("t9")))
    cstep("submit t10", lambda: loop_state(controller.submit(root_task_id="t10", employee_id="worker", plan=full)))
    cstep("set t10 test 3", lambda: stage_set("t10", "test", 3))
    cstep("interrupt t10 weird", lambda: controller.interrupt("t10", reason="weird"))
    cstep("t10 state", lambda: loop_state(controller.get("t10")))
    cstep("submit t11", lambda: loop_state(controller.submit(root_task_id="t11", employee_id="worker", plan=full)))
    cstep("t11 remainder", lambda: setattr(controller.get("t11"), "remainder", "改满2轮测试还没全过，还剩：x")
          or controller.get("t11").remainder)
    cstep("claim t11 failed", lambda: controller.claim_finalize("t11"))
    cstep("pending t11 report", lambda: [r for r in report_dicts(controller.pending.view_pending())
                                        if r["root_task_id"] == "t11"])
    cstep("final active ids", lambda: [loop.root_task_id for loop in controller.active_loops()])
    cstep("final pending ids", lambda: [r["root_task_id"] for r in controller.pending.view_pending()])
    cstep("final notifications", lambda: controller.notifications)
    emit("controller_transcript", csteps)


if __name__ == "__main__":
    main()
