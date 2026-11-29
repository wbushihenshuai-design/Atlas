"""Dispatch operation face: batch semantics via seams and via the HTTP adapter.

Covers create-all-before-start, all-or-nothing quotas (verbatim spec text),
resolver refusals, timeout matrix passthrough, foreground→background switch,
interrupt/review, report gates, and the employees HTTP adapter error mapping.
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from tests.modules.run.support import (
    WS,
    acall,
    ctx_headers,
    fake_memory,
    fake_model,
    fake_tools,
    make_app,
    make_config,
    FakeUpstream,
)
from services.run.employees_http import EmployeesHttpSeam
from services.run.ids import new_id


class FakeDispatcher:
    """Records the exact call order; structural ChildDispatcher implementation."""

    def __init__(self, *, wait_state: str = "succeeded"):
        self.order: list[tuple] = []
        self.wait_state = wait_state
        self.roots: dict[str, dict] = {}
        self.children: dict[str, list[dict]] = {}

    def create_root(self, spec):
        run_id = new_id("run")
        self.order.append(("create_root", run_id))
        self.roots[run_id] = {"run_id": run_id, "root_id": run_id, "state": "queued"}
        self.children[run_id] = []
        return dict(self.roots[run_id])

    def create_child(self, parent_run_id, spec):
        run_id = new_id("run")
        self.order.append(("create_child", parent_run_id, run_id))
        self.children.setdefault(parent_run_id, []).append({"run_id": run_id, "spec": spec})
        return {"run_id": run_id, "root_id": parent_run_id, "parent_run_id": parent_run_id,
                "state": "queued", "employee_id": spec["employee_id"]}

    async def execute_children(self, parent_run_id, specs, *, batch_limit=None, quota=None):
        for spec in specs:
            self.create_child(parent_run_id, spec)
        await self.start(parent_run_id)
        return await self.wait(parent_run_id)

    async def start(self, root_run_id):
        self.order.append(("start", root_run_id))
        return [c["run_id"] for c in self.children.get(root_run_id, [])]

    async def wait(self, root_run_id, *, timeout=None):
        self.order.append(("wait", root_run_id, timeout))
        return self.aggregate(root_run_id)

    def aggregate(self, root_run_id):
        children = self.children.get(root_run_id, [])
        return {"run_id": root_run_id, "state": self.wait_state,
                "counts": {self.wait_state: len(children)},
                "results": [{"run_id": c["run_id"], "state": self.wait_state, "output": "done"}
                            for c in children],
                "output": "done"}

    async def cancel(self, run_id, reason="requested"):
        self.order.append(("cancel", run_id, reason))
        return [run_id]

    async def review(self, run_id, approved, reviewer, note=""):
        self.order.append(("review", run_id, approved, reviewer, note))
        return {"reviewed_run": {"run_id": run_id}, "replacement_run_id": None}

    async def aclose(self):
        pass


class FakeResolver:
    def __init__(self, *, rejection: str | None = None, timeout: int = 300):
        self.rejection = rejection
        self.timeout = timeout
        self.calls: list[dict] = []

    def resolve(self, *, employee=None, role=None, role_prompt=None, timeout_seconds=None):
        self.calls.append({"employee": employee, "role": role, "timeout_seconds": timeout_seconds})
        if self.rejection:
            return {"target": None, "temporary": None, "candidates": [],
                    "rejection_reason": self.rejection, "timeout_seconds": self.timeout}
        return {"target": {"employee_id": "emp_a", "name": "阿工", "role": "worker", "custom": False},
                "temporary": None, "candidates": [], "rejection_reason": None,
                "timeout_seconds": self.timeout}


class FakePending:
    def __init__(self):
        self.viewed = False
        self.reports = [{"root_task_id": "task_1", "state": "succeeded", "output": "done"}]

    def view_pending(self):
        self.viewed = True
        return list(self.reports)

    def mark_reported(self, task_ids):
        if not self.viewed:
            raise _SeamError("REPORT_WITHOUT_VIEW", "禁止跳过 mark_reported 查看前提：先 view_pending。")
        self.reports = [r for r in self.reports if r["root_task_id"] not in task_ids]
        return list(task_ids)


class _SeamError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class FakeFlow:
    def __init__(self):
        self.pending = FakePending()

    def interrupt(self, root_task_id=None, *, reason="me", actor=None):
        return True


class DispatchTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.model = fake_model()
        self.tools = fake_tools()
        self.memory = fake_memory()
        self.dispatcher = FakeDispatcher()
        self.resolver = FakeResolver()

    def build(self, **seams):
        config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
        )
        base = {"dispatcher": self.dispatcher, "resolver": self.resolver}
        base.update(seams)
        self.app = make_app(config, **base)
        return self.app

    async def asyncTearDown(self):
        if getattr(self, "app", None) is not None:
            await self.app.state.run_service.aclose()
        self._tmp.cleanup()

    async def dispatch(self, body):
        return await acall(self.app, "POST", "/internal/v1/dispatch", json=body, headers=ctx_headers())


class BatchDispatchTests(DispatchTestBase):
    async def test_all_children_created_before_concurrent_start(self):
        self.build()
        response = await self.dispatch({"items": [{"message": f"任务{i}"} for i in range(3)]})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(len(body["dispatched"]), 3)
        kinds = [entry[0] for entry in self.dispatcher.order]
        self.assertEqual(kinds[0], "create_root")
        self.assertEqual(kinds[1:4], ["create_child"] * 3)
        self.assertEqual(kinds[4], "start")
        root_id = body["root_run_id"]
        self.assertTrue(all(entry[1] == root_id for entry in self.dispatcher.order[1:4]))

    async def test_resolver_refusal_dispatches_nothing(self):
        self.resolver = FakeResolver(rejection="核对员的模型没配好（默认模型）。没有换成别的模型，这件活没派。")
        self.build()
        response = await self.dispatch({"items": [{"message": "核对", "role": "reviewer"}]})
        self.assertEqual(response.status_code, 409)
        details = response.json()["error"]["details"]
        self.assertIn("模型没配好", details["rejections"][0]["reason"])
        self.assertEqual(self.dispatcher.order, [])

    async def test_batch_limit_all_or_nothing_verbatim(self):
        self.build()
        self.app.state.run_service.config.dispatch_batch_limit = 2
        response = await self.dispatch({"items": [{"message": f"任务{i}"} for i in range(3)]})
        self.assertEqual(response.status_code, 409)
        self.assertIn("错误: 一批最多 2 件，一件都没派。", response.json()["error"]["message"])
        self.assertEqual(self.dispatcher.order, [])

    async def test_injected_quota_errors_map_to_envelope(self):
        class Quota:
            def check_batch(self, count):
                pass

            def consume(self, count):
                raise _SeamError("TURN_LIMIT", "错误: 这一轮已经派了 20 件，再派 1 件超过一轮上限 20 件，一件都没派。")

        self.build(quota=Quota())
        response = await self.dispatch({"items": [{"message": "任务"}]})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["details"]["employee_code"], "TURN_LIMIT")
        self.assertIn("一件都没派", response.json()["error"]["message"])
        self.assertEqual(self.dispatcher.order, [])

    async def test_timeout_matrix_passthrough_to_child_budget(self):
        self.resolver = FakeResolver(timeout=180)  # scout matrix value
        self.build()
        response = await self.dispatch({"items": [{"message": "查资料", "role": "scout"}]})
        self.assertEqual(response.status_code, 200)
        root_id = response.json()["root_run_id"]
        child_spec = self.dispatcher.children[root_id][0]["spec"]
        self.assertEqual(child_spec["budget"]["max_elapsed_ms"], 180000)
        self.assertEqual(response.json()["dispatched"][0]["timeout_seconds"], 180)

    async def test_foreground_wait_timeout_switches_to_background(self):
        self.dispatcher.wait_state = "running"
        self.build()
        response = await self.dispatch({"items": [{"message": "任务"}], "wait_seconds": 1})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["background"])
        wait_calls = [e for e in self.dispatcher.order if e[0] == "wait"]
        self.assertEqual(wait_calls[0][2], 1.0)

    async def test_background_dispatch_starts_without_waiting(self):
        self.build()
        response = await self.dispatch({"items": [{"message": "任务"}]})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["background"])
        self.assertNotIn("wait", [e[0] for e in self.dispatcher.order][:5])

    async def test_interrupt_and_review_operation_face(self):
        self.build()
        response = await self.dispatch({"items": [{"message": "任务"}]})
        root_id = response.json()["root_run_id"]
        interrupt = await acall(self.app, "POST", f"/internal/v1/dispatch/{root_id}/interrupt",
                                json={"reason": "owner"}, headers=ctx_headers())
        self.assertEqual(interrupt.status_code, 200)
        self.assertIn(("cancel", root_id, "owner"), self.dispatcher.order)
        child_id = response.json()["dispatched"][0]["run_id"]
        review = await acall(self.app, "POST", f"/internal/v1/dispatch/runs/{child_id}/review",
                             json={"approved": False, "reviewer": "usr_x", "note": "重做"},
                             headers=ctx_headers())
        self.assertEqual(review.status_code, 200)
        self.assertIn(("review", child_id, False, "usr_x", "重做"), self.dispatcher.order)

    async def test_report_gates_view_before_mark(self):
        self.build(flow=FakeFlow())
        pending = await acall(self.app, "GET", "/internal/v1/dispatch/reports/pending", headers=ctx_headers())
        self.assertEqual(pending.status_code, 200)
        self.assertEqual(len(pending.json()), 1)
        mark = await acall(self.app, "POST", "/internal/v1/dispatch/reports/mark-reported",
                           json={"task_ids": ["task_1"]}, headers=ctx_headers())
        self.assertEqual(mark.status_code, 200)
        self.assertEqual(mark.json()["cleared"], ["task_1"])

    async def test_report_mark_without_view_rejected(self):
        flow = FakeFlow()
        self.build(flow=flow)
        mark = await acall(self.app, "POST", "/internal/v1/dispatch/reports/mark-reported",
                           json={"task_ids": ["task_1"]}, headers=ctx_headers())
        self.assertEqual(mark.status_code, 409)
        self.assertIn("view_pending", mark.json()["error"]["message"])

    async def test_not_wired_503(self):
        config = make_config(self.tmp, model_url=self.model.url, tools_url=self.tools.url,
                             memory_url=self.memory.url)
        self.app = make_app(config)
        response = await self.dispatch({"items": [{"message": "任务"}]})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"]["code"], "UPSTREAM_UNAVAILABLE")

    async def test_dispatch_body_validation(self):
        self.build()
        response = await self.dispatch({"items": []})
        self.assertEqual(response.status_code, 400)
        response = await self.dispatch({"items": [{"no_message": True}]})
        self.assertEqual(response.status_code, 400)


def fake_employees(*, wait_delay: float = 0.0, rejection: str | None = None) -> FakeUpstream:
    fake = FakeUpstream()
    state = {"roots": {}, "children": {}, "order": []}
    fake.state = state  # type: ignore[attr-defined]

    async def handle(record: dict[str, Any]) -> dict[str, Any]:
        path, method = record["path"], record["method"]
        prefix = "/api/v1/employees"
        if not path.startswith(prefix):
            return {"status": 404, "json": {"detail": {"code": "NOT_FOUND", "message": "no route"}}}
        sub = path[len(prefix):]
        body = json.loads(record["body"]) if record["body"] else {}
        if method == "POST" and sub == "/dispatch/resolve":
            state["order"].append(("resolve", body))
            if rejection:
                return {"json": {"target": None, "temporary": None, "candidates": [],
                                 "rejection_reason": rejection, "timeout_seconds": 240}}
            return {"json": {"target": {"employee_id": "emp_a", "name": "阿工", "role": "worker"},
                             "temporary": None, "candidates": [], "rejection_reason": None,
                             "timeout_seconds": 300}}
        if method == "POST" and sub == "/runs":
            root_id = new_id("run")
            state["order"].append(("create_root", root_id))
            state["roots"][root_id] = body
            state["children"][root_id] = []
            return {"status": 201, "json": {"run_id": root_id, "root_id": root_id, "state": "queued"}}
        if method == "POST" and sub.startswith("/runs/") and sub.endswith("/children"):
            parent = sub.split("/")[2]
            child_id = new_id("run")
            state["order"].append(("create_child", parent, child_id))
            state["children"].setdefault(parent, []).append(child_id)
            return {"status": 201, "json": {"run_id": child_id, "root_id": parent, "state": "queued"}}
        if method == "GET" and sub.startswith("/runs/") and sub.endswith("/aggregate"):
            root = sub.split("/")[2]
            children = state["children"].get(root, [])
            return {"json": {"run_id": root, "state": "running", "counts": {"running": len(children)},
                             "results": [{"run_id": c, "state": "running", "output": ""} for c in children],
                             "output": ""}}
        if method == "GET" and sub.startswith("/runs/"):
            run_id = sub.split("/")[2]
            return {"json": {"run_id": run_id, "root_id": run_id, "state": "queued"}}
        if method == "POST" and sub.endswith("/start"):
            root = sub.split("/")[2]
            state["order"].append(("start", root))
            return {"json": {"started": state["children"].get(root, [])}}
        if method == "POST" and sub.endswith("/wait"):
            root = sub.split("/")[2]
            state["order"].append(("wait", root))
            if wait_delay:
                await asyncio.sleep(wait_delay)
            children = state["children"].get(root, [])
            return {"json": {"run_id": root, "state": "succeeded", "counts": {"succeeded": len(children)},
                             "results": [{"run_id": c, "state": "succeeded", "output": "完成"} for c in children],
                             "output": "完成"}}
        if method == "POST" and sub.endswith("/cancel"):
            run_id = sub.split("/")[2]
            state["order"].append(("cancel", run_id))
            return {"json": {"cancelled": [run_id]}}
        if method == "POST" and sub.endswith("/review"):
            run_id = sub.split("/")[2]
            state["order"].append(("review", run_id))
            return {"json": {"reviewed_run": {"run_id": run_id}, "replacement_run_id": None}}
        if method == "POST" and sub == "/cards":
            employee_id = new_id("emp")
            state["order"].append(("create_card", employee_id))
            return {"status": 201, "json": {"employee_id": employee_id, **body}}
        return {"status": 404, "json": {"detail": {"code": "NOT_FOUND", "message": "no route"}}}

    fake.handler(handle)
    return fake


class HttpAdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.model = fake_model()
        self.tools = fake_tools()
        self.memory = fake_memory()
        self.employees = fake_employees()

    def build(self, employees=None):
        config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            employees_url=(employees or self.employees).url,
        )
        self.app = make_app(config)
        return self.app

    async def asyncTearDown(self):
        if getattr(self, "app", None) is not None:
            await self.app.state.run_service.aclose()
        self._tmp.cleanup()

    async def test_http_batch_create_all_before_start(self):
        self.build()
        response = await acall(self.app, "POST", "/internal/v1/dispatch",
                               json={"items": [{"message": f"任务{i}"} for i in range(3)]},
                               headers=ctx_headers())
        self.assertEqual(response.status_code, 200, response.text)
        order = self.employees.state["order"]
        kinds = [e[0] for e in order]
        self.assertEqual(kinds[0], "resolve")
        self.assertIn("create_root", kinds)
        root_index = kinds.index("create_root")
        child_indexes = [i for i, k in enumerate(kinds) if k == "create_child"]
        start_index = kinds.index("start")
        self.assertEqual(len(child_indexes), 3)
        self.assertTrue(all(root_index < i < start_index for i in child_indexes))

    async def test_http_wait_timeout_background_switch(self):
        employees = fake_employees(wait_delay=1.5)
        self.build(employees)
        response = await acall(self.app, "POST", "/internal/v1/dispatch",
                               json={"items": [{"message": "任务"}], "wait_seconds": 1},
                               headers=ctx_headers())
        self.assertEqual(response.status_code, 200, response.text)
        # The foreground window (1s) expired before the server-side wait (1.5s):
        # branches keep running, aggregate is returned, background=True.
        self.assertTrue(response.json()["background"])
        self.assertEqual(response.json()["state"], "running")

    async def test_http_refusal_maps_to_envelope(self):
        employees = fake_employees(rejection="核对员的模型没配好（默认模型）。没有换成别的模型，这件活没派。")
        self.build(employees)
        response = await acall(self.app, "POST", "/internal/v1/dispatch",
                               json={"items": [{"message": "核对", "role": "reviewer"}]},
                               headers=ctx_headers())
        self.assertEqual(response.status_code, 409)
        self.assertIn("模型没配好", response.json()["error"]["details"]["rejections"][0]["reason"])

    async def test_http_employee_error_envelope_mapping(self):
        async def failing(record):
            return {"status": 409, "json": {"detail": {
                "code": "BATCH_LIMIT",
                "message": "错误: 一批最多 2 件，一件都没派。分两批派，或者把相近的几件合成一件。"}}}

        self.employees.handler(failing)
        self.build()
        response = await acall(self.app, "POST", "/internal/v1/dispatch",
                               json={"items": [{"message": "任务"}]}, headers=ctx_headers())
        self.assertEqual(response.status_code, 409)
        error = response.json()["error"]
        self.assertEqual(error["details"]["employee_code"], "BATCH_LIMIT")
        self.assertIn("一件都没派", error["message"])

    async def test_seam_execute_children_batch_limit_verbatim(self):
        seam = EmployeesHttpSeam(self.employees.url, transport_factory=None, batch_limit=2)
        from services.run.context import RequestContext
        from services.run.errors import RunError
        from tests.modules.run.support import REQ, USR

        ctx = RequestContext(request_id=REQ, workspace_id=WS, principal_id=USR)
        with self.assertRaises(RunError) as caught:
            await seam.execute_children_async(new_id("run"), [{"employee_id": "emp_a"}] * 3, ctx)
        self.assertIn("错误: 一批最多 2 件，一件都没派。", str(caught.exception))
        self.assertEqual(self.employees.state["order"], [])
