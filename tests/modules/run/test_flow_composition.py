"""Seam composition proof against the REAL employees public surface.

Service code never imports employees internals (G0); this test composes the
documented injection recipe (README §employees 缝接线) with real employees
objects on synthetic in-memory/temp data, proving the run-side dispatch/flow
driver speaks their exact public interfaces:

- EmployeeOrchestrator.execute_children / create_root / create_child / start /
  wait / aggregate / cancel / review (provider.RunOrchestrator surface);
- dispatch.resolve_dispatch_target + the timeout matrix (B2);
- SlotPool(limit_for=cards.effective_parallel) per-employee slots (B5);
- LoopController joints on_submit→execute_task→test_step→release→take (R9);
- testing.run_check with a real synthetic subprocess (R11);
- workspace.build_test_copy fresh per round (R10/R15);
- seed_fixed_roster(default_model_ref=…) reviewer prerequisite (NOTES #10).
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from services.employees import dispatch as emp_dispatch
from services.employees.cards import effective_parallel
from services.employees.loop import LoopController, SlotPool, plan_loop
from services.employees.models import Budget, ChildSpec, EmployeeCard, GroupPolicy, RootSpec
from services.employees.orchestrator import EmployeeOrchestrator
from services.employees.provider import StaticModelProvider
from services.employees.repository import EmployeeRepository
from services.employees.testing import run_check
from services.employees.workspace import Workspace
from services.model.gateway import ProviderConfig

from services.run.config import RunConfig
from services.run.context import RequestContext
from services.run.dispatch import DispatchService
from services.run.ids import new_id

WS = "ws_019b0000-0000-7000-8000-000000000002"
USR = "usr_019b0000-0000-7000-8000-000000000005"
REQ = "req_019b0000-0000-7000-8000-000000000001"


class FakeModel:
    """employees helpers.FakeModel interface (stream_with_failover scripts)."""

    def __init__(self, scripts: dict[str, list[list[Any]]]):
        self.scripts = scripts
        self.calls: Counter = Counter()

    async def stream_with_failover(self, configs, messages, tools, *, temperature=0.3):
        configs = list(configs)
        model = configs[0].model
        rounds = self.scripts[model]
        index = min(self.calls[model], len(rounds) - 1)
        self.calls[model] += 1
        for event in rounds[index]:
            if callable(event):
                await event()
            elif isinstance(event, Exception):
                raise event
            else:
                yield dict(event)


def text_round(text: str) -> list[dict[str, Any]]:
    return [
        {"type": "delta", "text": text},
        {"type": "usage", "usage": {"prompt_tokens": 2, "completion_tokens": 2}},
        {"type": "finish", "reason": "stop"},
    ]


async def never_tool(name, args, *, run_id):
    raise AssertionError(f"unexpected tool call: {name}")


def root_spec_factory(d: dict[str, Any]) -> RootSpec:
    return RootSpec(
        workspace_id=d["workspace_id"], principal_id=d["principal_id"],
        scopes=frozenset(d["scopes"]), budget=Budget(**d["budget"]),
        policy=GroupPolicy(**d["policy"]), request_id=d["request_id"],
    )


def child_spec_factory(d: dict[str, Any]) -> ChildSpec:
    return ChildSpec(
        employee_id=d["employee_id"], messages=tuple(d["messages"]),
        scopes=frozenset(d["scopes"]), allowed_tools=frozenset(d["allowed_tools"]),
        budget=Budget(**d["budget"]), workspace_id=d.get("workspace_id"),
        approval_policy=d.get("approval_policy", "default"),
        requires_review=bool(d.get("requires_review", False)),
    )


class RecordingFlow(LoopController):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.joints: list[str] = []

    def submit(self, **kwargs):
        self.joints.append("submit")
        return super().submit(**kwargs)

    async def execute_task(self, *args, **kwargs):
        self.joints.append("execute_task")
        return await super().execute_task(*args, **kwargs)

    async def test_step(self, *args, **kwargs):
        self.joints.append("test_step")
        return await super().test_step(*args, **kwargs)

    def release_slot(self, *args, **kwargs):
        self.joints.append("release_slot")
        return super().release_slot(*args, **kwargs)

    async def take(self, *args, **kwargs):
        self.joints.append("take")
        return await super().take(*args, **kwargs)

    def claim_finalize(self, *args, **kwargs):
        self.joints.append("claim_finalize")
        return super().claim_finalize(*args, **kwargs)


class FlowCompositionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repository = EmployeeRepository()
        self.repository.seed_fixed_roster(default_model_ref="fake-model")
        self.model = FakeModel({"fake-model": [text_round("交回：改好了 files/a.py。\n结论：完成")]})
        self.orchestrator = EmployeeOrchestrator(
            self.repository, self.model,
            StaticModelProvider({"fake-model": [ProviderConfig("fake", "http://fake.invalid/v1", "fake-model")]}),
            never_tool,
        )
        self.slots = SlotPool(limit_for=lambda eid: effective_parallel(self.repository.get_employee(eid)))
        self.flow = RecordingFlow(slot_pool=self.slots)
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.home / "a.py").write_text("print('original')\n", encoding="utf-8")
        self.workspace = Workspace(self.home, self.tmp / "ws-root", "worker")
        self.copies = self.tmp / "copies"
        self.copies.mkdir()
        self.service = DispatchService(
            RunConfig(db_path=str(self.tmp / "run.db")),
            dispatcher=self.orchestrator,
            resolver=self._resolver,
            timeout_policy=emp_dispatch,
            slots=self.slots,
            flow=self.flow,
            check=run_check,
            build_copy=self._build_copy,
            planner=plan_loop,
            quota=emp_dispatch.DispatchQuota(batch_limit=10, turn_limit=20),
            cards=self._cards,
            root_spec_factory=root_spec_factory,
            child_spec_factory=child_spec_factory,
        )
        self.ctx = RequestContext(request_id=REQ, workspace_id=WS, principal_id=USR,
                                  scopes=["run:write", "run:read", "tools:execute"])

    def _resolver(self, **kwargs):
        # Mirrors employees router /dispatch/resolve: resolve_dispatch_target
        # does not take timeout_seconds; the matrix is applied separately.
        written = kwargs.pop("timeout_seconds", None)
        resolution = emp_dispatch.resolve_dispatch_target(
            self.repository.list_employees(), default_model_ref="fake-model", **kwargs)
        timeout = emp_dispatch.resolve_timeout(resolution.target, written, role=kwargs.get("role"))
        return {"target": resolution.target, "temporary": resolution.temporary,
                "candidates": resolution.candidates, "rejection_reason": resolution.rejection_reason,
                "timeout_seconds": timeout}

    def _build_copy(self, loop):
        return self.workspace.build_test_copy(self.copies / f"round-{loop.round_no}-{uuid.uuid4().hex[:6]}")

    def _cards(self, card: dict[str, Any]):
        return self.repository.create_employee(EmployeeCard(
            employee_id=new_id("emp"), name=card["name"], role=card["role"], skills=(),
            model_ref="fake-model", kind=card.get("kind", "work"), custom=True,
        ))

    async def asyncTearDown(self):
        await self.orchestrator.aclose()
        self._tmp.cleanup()

    async def test_joints_order_test_pass_review_pass(self):
        self.model.scripts["fake-model"] = [
            text_round("交回：改好了 files/a.py。\n结论：完成"),
            text_round("发现栏：\n  无问题。\n结论：通过"),
        ]
        result = await self.service.dispatch_flow({
            "message": "修改 a.py", "employee": "worker",
            "writes_code": True, "commands_enabled": True,
            "test_command": [sys.executable, "-c", "print('ok')"],
            "review": True, "changed_files": 1, "workspace": self.workspace,
        }, self.ctx)
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result["rounds"], 1)
        self.assertEqual(result["test_results"][0]["state"], "passed")
        self.assertIn("改好了", result["output"])
        # R9 joint order: submit → execute_task → test_step → release_slot → take → finalize.
        self.assertEqual(self.flow.joints[:6],
                         ["submit", "execute_task", "test_step", "release_slot", "take", "claim_finalize"])
        self.assertEqual(self.slots.held("worker"), 0)
        # The reviewer branch ran under the same dispatch root.
        root_id = result["root_run_id"]
        runs = self.repository.list_runs(root_id)
        self.assertGreaterEqual(len(runs), 3)  # root + worker + reviewer
        # A pending terminal report exists (R21) and the workspace was unlocked.
        pending = self.flow.pending.view_pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["state"], "succeeded")
        self.assertFalse(self.workspace.locked)

    async def test_failed_test_exhausts_fix_rounds_with_remainder(self):
        self.model.scripts["fake-model"] = [text_round("交回：改了，但测试还是不过。")]
        result = await self.service.dispatch_flow({
            "message": "修改 a.py", "employee": "worker",
            "writes_code": True, "commands_enabled": True,
            "test_command": [sys.executable, "-c", "import sys; sys.exit(1)"],
            "review": False, "changed_files": 1,
        }, self.ctx)
        self.assertEqual(result["state"], "failed")
        self.assertIn("改满2轮", result["remainder"])
        self.assertEqual(result["rounds"], 3)
        self.assertEqual([t["state"] for t in result["test_results"]], ["failed", "failed", "failed"])
        # Each round rebuilt a fresh test copy (R10).
        copies = list(self.copies.iterdir())
        self.assertEqual(len(copies), 3)
        self.assertEqual(self.slots.held("worker"), 0)

    async def test_reviewer_reject_then_fix_then_pass(self):
        self.model.scripts["fake-model"] = [
            text_round("交回：第一版改动。"),
            text_round("发现栏：\n  [严重] 边界没处理。\n结论：不过"),
            text_round("交回：第二版补齐了边界。"),
            text_round("发现栏：\n  无问题。\n结论：通过"),
        ]
        result = await self.service.dispatch_flow({
            "message": "修改 a.py", "employee": "worker",
            "writes_code": True, "commands_enabled": True,
            "test_command": [sys.executable, "-c", "print('ok')"],
            "review": True, "changed_files": 1,
        }, self.ctx)
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result["rounds"], 2)
        self.assertEqual(self.flow.joints.count("execute_task"), 2)
        self.assertEqual(self.flow.joints.count("test_step"), 2)
        self.assertEqual(self.flow.joints.count("release_slot"), 2)

    async def test_slot_cap_reads_card_live_effective_parallel(self):
        self.repository.update_card_fields("worker", {"parallel": 1})
        gate = asyncio.Event()

        async def hold():
            await gate.wait()

        self.model.scripts["fake-model"] = [
            [hold, *text_round("交回：完成。")],
        ]
        body = {"message": "修改 a.py", "employee": "worker", "writes_code": True,
                "commands_enabled": True, "test_command": [sys.executable, "-c", "print('ok')"],
                "review": False, "changed_files": 1}
        first = asyncio.create_task(self.service.dispatch_flow(dict(body), self.ctx))
        second = asyncio.create_task(self.service.dispatch_flow(dict(body), self.ctx))
        # While both flows are in flight, only ONE slot is held (card parallel=1,
        # read live via cards.effective_parallel); the second queues without a thread.
        await asyncio.sleep(0.3)
        self.assertEqual(self.slots.held("worker"), 1)
        gate.set()
        results = await asyncio.gather(first, second)
        self.assertEqual([r["state"] for r in results], ["succeeded", "succeeded"])
        self.assertEqual(self.slots.held("worker"), 0)

    async def test_reviewer_unavailable_when_model_not_configured(self):
        repository = EmployeeRepository()
        repository.seed_fixed_roster(default_model_ref="")  # reviewer model NOT configured
        model = FakeModel({"": [text_round("交回：完成。")]})
        orchestrator = EmployeeOrchestrator(
            repository, model, StaticModelProvider({"": [ProviderConfig("fake", "http://fake.invalid/v1", "")]}),
            never_tool,
        )
        flow = RecordingFlow(slot_pool=SlotPool(limit_for=lambda eid: effective_parallel(repository.get_employee(eid))))

        def resolver(**kwargs):
            written = kwargs.pop("timeout_seconds", None)
            resolution = emp_dispatch.resolve_dispatch_target(repository.list_employees(), default_model_ref="", **kwargs)
            timeout = emp_dispatch.resolve_timeout(resolution.target, written, role=kwargs.get("role"))
            return {"target": resolution.target, "temporary": resolution.temporary,
                    "candidates": resolution.candidates, "rejection_reason": resolution.rejection_reason,
                    "timeout_seconds": timeout}

        service = DispatchService(
            RunConfig(db_path=str(self.tmp / "run2.db")),
            dispatcher=orchestrator, resolver=resolver, timeout_policy=emp_dispatch,
            flow=flow, check=run_check, build_copy=self._build_copy, planner=plan_loop,
            root_spec_factory=root_spec_factory, child_spec_factory=child_spec_factory,
        )
        try:
            result = await service.dispatch_flow({
                "message": "修改 a.py", "employee": "worker",
                "writes_code": True, "commands_enabled": True,
                "test_command": [sys.executable, "-c", "print('ok')"],
                "review": True, "changed_files": 1,
            }, self.ctx)
            self.assertEqual(result["state"], "succeeded")
            loop = flow.get(result["task_id"])
            self.assertFalse(loop.plan.review_on)
            self.assertIn("模型没配好", loop.plan.review_off_reason)
            # No reviewer branch was created.
            runs = repository.list_runs(result["root_run_id"])
            self.assertEqual(len(runs), 2)  # root + worker only
        finally:
            await orchestrator.aclose()

    async def test_batch_dispatch_through_real_execute_children_semantics(self):
        self.model.scripts["fake-model"] = [text_round("完成")]
        started_rows: list[int] = []
        original_start = self.orchestrator.start

        async def recording_start(root_run_id):
            started_rows.append(len(self.repository.list_runs(root_run_id)))
            return await original_start(root_run_id)

        self.orchestrator.start = recording_start
        result = await self.service.dispatch_batch(
            {"items": [{"message": f"任务{i}", "employee": "worker"} for i in range(3)], "wait": True}, self.ctx)
        self.assertEqual(result["counts"], {"succeeded": 3})
        # ALL three children existed before the first start (R1: 一次一起派).
        self.assertEqual(started_rows[0], 4)
        self.assertEqual(len(result["dispatched"]), 3)

    async def test_timeout_matrix_fixed_roles_through_resolver(self):
        self.model.scripts["fake-model"] = [text_round("完成")]
        for role, expected in (("scout", 180), ("worker", 300), ("analyst", 240),
                               ("monitor", 600), ("reviewer", 240)):
            resolution = self._resolver(role=role)
            self.assertEqual(resolution["timeout_seconds"], expected, role)
        result = await self.service.dispatch_batch(
            {"items": [{"message": "查资料", "role": "scout"}]}, self.ctx)
        root_id = result["root_run_id"]
        child = next(r for r in self.repository.list_runs(root_id) if r["parent_run_id"] == root_id)
        self.assertEqual(child["budget"]["max_elapsed_ms"], 180_000)

    async def test_interrupt_stops_flow_and_reports_cancelled(self):
        gate = asyncio.Event()

        async def hold():
            await gate.wait()

        self.model.scripts["fake-model"] = [[hold, *text_round("交回")]]
        task = asyncio.create_task(self.service.dispatch_flow({
            "message": "修改 a.py", "employee": "worker", "writes_code": True,
            "commands_enabled": True, "test_command": [sys.executable, "-c", "print('ok')"],
            "review": False,
        }, self.ctx))
        await asyncio.sleep(0.2)
        root_id = None
        for run_id in self.service._dispatch_roots:
            root_id = run_id
        self.assertIsNotNone(root_id)
        interrupted = await self.service.interrupt(root_id, "owner", self.ctx)
        self.assertIn(root_id, interrupted["cancelled"])
        gate.set()
        result = await task
        loop = self.flow.get(result["task_id"])
        self.assertTrue(loop.stopped)
        self.assertEqual(loop.stop_reason, "owner")
        pending = self.flow.pending.view_pending()
        self.assertEqual(pending[0]["state"], "cancelled")
