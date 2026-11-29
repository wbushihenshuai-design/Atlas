"""Cancellation: registry-mediated, event order, idempotency, cascade, grace."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from tests.modules.run.support import (
    CHILD,
    PARENT,
    RUN,
    ThreadGate,
    acall,
    ctx_headers,
    create_headers,
    fake_memory,
    fake_model,
    fake_tools,
    make_app,
    make_config,
    parse_sse,
    valid_run_spec,
    wait_state,
)


class CancelTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.gate = ThreadGate()
        # Real TCP model fake: ASGI transport buffers whole bodies, so mid-stream
        # partial-output cancellation needs true incremental delivery.
        self.model = fake_model(gate=self.gate).start_real()
        self.tools = fake_tools()
        self.memory = fake_memory()
        self.config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            cancel_grace_sec=0.2, max_concurrent_runs=4,
        )
        self.app = make_app(self.config)

    async def asyncTearDown(self):
        self.gate.set()
        await self.app.state.run_service.aclose()
        self.model.stop_real()
        self._tmp.cleanup()

    async def create(self, run_id=RUN, parent=None, key=None, **overrides):
        if parent is not None and "budget" not in overrides:
            from datetime import datetime, timedelta, timezone

            deadline = (datetime.now(timezone.utc) + timedelta(seconds=300)).isoformat(
                timespec="milliseconds").replace("+00:00", "Z")
            overrides["budget"] = {**valid_run_spec()["budget"], "deadline_at": deadline,
                                   "max_elapsed_ms": 300000}
        spec = valid_run_spec(run_id=run_id, parent_run_id=parent,
                              idempotency_key=key or f"key-{run_id[-4:]}", **overrides)
        path = "/internal/v1/runs" if parent is None else f"/internal/v1/runs/{parent}/children"
        response = await acall(self.app, "POST", path, json=spec, headers=create_headers(spec))
        self.assertEqual(response.status_code, 202, response.text)
        return spec

    async def cancel(self, run_id=RUN, reason="用户要求停下", headers=None):
        return await acall(self.app, "POST", f"/internal/v1/runs/{run_id}/cancel",
                           json={"reason": reason}, headers=headers or ctx_headers())

    async def events(self, run_id=RUN):
        response = await acall(self.app, "GET", f"/internal/v1/runs/{run_id}/events", headers=ctx_headers())
        return parse_sse(response.text)


class CancelTests(CancelTestBase):
    async def test_cancel_running_run_event_order_and_partial(self):
        from tests.modules.run.support import wait_event

        await self.create()
        # Wait until the first delta is actually processed (real streaming),
        # so the cancelled run has a partial answer to persist.
        await wait_event(self.app, RUN, "run.output.delta")
        response = await self.cancel()
        self.assertEqual(response.status_code, 200)
        self.assertIn(response.json()["state"], ("cancelling", "cancelled"))
        snapshot = await wait_state(self.app, RUN, ("cancelled",))
        # The first delta arrived before the gate; partial output is persisted.
        self.assertEqual(snapshot["output"]["content"], "你好")
        events = await self.events()
        kinds = [e["event"] for e in events]
        self.assertIn("run.cancel_requested", kinds)
        self.assertEqual(kinds[-1], "run.cancelled")
        self.assertLess(kinds.index("run.cancel_requested"), kinds.index("run.cancelled"))
        requested = next(e["data"]["payload"] for e in events if e["event"] == "run.cancel_requested")
        self.assertEqual(requested["reason"], "用户要求停下")
        self.assertEqual(requested["requested_by"], "usr_019b0000-0000-7000-8000-000000000005")
        terminal = events[-1]["data"]["payload"]
        self.assertEqual(terminal["state"], "cancelled")
        self.assertIsNone(terminal["error"])

    async def test_cancel_is_idempotent_no_duplicate_events(self):
        await self.create()
        await wait_state(self.app, RUN, ("running",))
        first = await self.cancel()
        self.assertEqual(first.status_code, 200)
        await wait_state(self.app, RUN, ("cancelled",))
        second = await self.cancel()
        # Terminal now: 409 RUN_NOT_CANCELLABLE (cannot override the result).
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.json()["error"]["code"], "RUN_NOT_CANCELLABLE")
        events = await self.events()
        self.assertEqual(sum(1 for e in events if e["event"] == "run.cancel_requested"), 1)
        self.assertEqual(sum(1 for e in events if e["event"] == "run.cancelled"), 1)

    async def test_cancel_during_cancelling_is_idempotent(self):
        config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            cancel_grace_sec=5.0,
        )
        self.app = make_app(config)
        await self.create()
        await wait_state(self.app, RUN, ("running",))
        # First cancel transitions to cancelling; the worker finishes quickly,
        # so a concurrent second cancel while still cancelling returns 200.
        first, second = await asyncio.gather(self.cancel(), self.cancel())
        self.assertIn(first.status_code, (200, 409))
        self.assertIn(second.status_code, (200, 409))
        await wait_state(self.app, RUN, ("cancelled",))
        events = await self.events()
        self.assertEqual(sum(1 for e in events if e["event"] == "run.cancel_requested"), 1)

    async def test_cancel_terminal_succeeded_409(self):
        self.gate.set()
        await self.create()
        await wait_state(self.app, RUN, ("succeeded",))
        response = await self.cancel()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "RUN_NOT_CANCELLABLE")

    async def test_cancel_unknown_run_404(self):
        response = await self.cancel(run_id=CHILD)
        self.assertEqual(response.status_code, 404)

    async def test_cancel_queued_run_never_starts(self):
        config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            cancel_grace_sec=0.2, max_concurrent_runs=1,
        )
        self.app = make_app(config)
        await self.create(run_id=RUN)
        await wait_state(self.app, RUN, ("running",))
        await self.create(run_id=CHILD, key="key-child-q")
        await asyncio.sleep(0.1)
        queued = (await acall(self.app, "GET", f"/internal/v1/runs/{CHILD}", headers=ctx_headers())).json()
        self.assertEqual(queued["state"], "queued")
        response = await self.cancel(run_id=CHILD)
        self.assertEqual(response.status_code, 200)
        snapshot = await wait_state(self.app, CHILD, ("cancelled",))
        self.assertIsNone(snapshot["started_at"])
        events = await self.events(run_id=CHILD)
        kinds = [e["event"] for e in events]
        self.assertNotIn("run.started", kinds)
        self.assertEqual(kinds[-1], "run.cancelled")

    async def test_grace_expiry_lists_incomplete_and_never_stuck(self):
        config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            cancel_grace_sec=0.1, max_concurrent_runs=1,
        )
        self.app = make_app(config)
        await self.create(run_id=RUN)
        await wait_state(self.app, RUN, ("running",))
        await self.create(run_id=CHILD, key="key-child-g")
        service = self.app.state.run_service
        execution = service._executions[CHILD]
        execution.in_flight_calls.add("call_019b0000-0000-7000-8000-000000000006")
        response = await self.cancel(run_id=CHILD)
        self.assertEqual(response.status_code, 200)
        snapshot = await wait_state(self.app, CHILD, ("cancelled",))
        self.assertEqual(snapshot["error"]["code"], "CANCELLED")
        self.assertIn("call_019b0000-0000-7000-8000-000000000006",
                      snapshot["error"]["details"]["incomplete"])
        # The in-flight tool call received a cancel request at the tools owner.
        self.assertIn("call_019b0000-0000-7000-8000-000000000006", self.tools.cancelled)

    async def test_parent_cancel_cascades_to_children(self):
        await self.create(run_id=PARENT, key="key-parent-c")
        await wait_state(self.app, PARENT, ("running",))
        await self.create(run_id=CHILD, parent=PARENT, key="key-child-c")
        await wait_state(self.app, CHILD, ("running",))
        response = await self.cancel(run_id=PARENT)
        self.assertEqual(response.status_code, 200)
        await wait_state(self.app, PARENT, ("cancelled",))
        await wait_state(self.app, CHILD, ("cancelled",))
        parent_events = await self.events(run_id=PARENT)
        child_events = await self.events(run_id=CHILD)
        cascade = [e["data"]["payload"] for e in parent_events
                   if e["event"] == "run.child.cancel_requested"]
        self.assertEqual(len(cascade), 1)
        self.assertEqual(cascade[0]["child_run_id"], CHILD)
        self.assertIn("run.cancel_requested", [e["event"] for e in child_events])
        self.assertEqual(child_events[-1]["event"], "run.cancelled")

    async def test_cancel_flows_through_registry_not_upstream(self):
        await self.create()
        await wait_state(self.app, RUN, ("running",))
        await self.cancel()
        await wait_state(self.app, RUN, ("cancelled",))
        # No direct cancel was sent to the model upstream (it has no cancel API;
        # cancellation is cooperative via the registry token / task cancel).
        self.assertEqual(self.model.requests_to("POST", "/api/v1/chat/stream/cancel"), [])
        record = self.app.state.run_service.registry.get(RUN)
        self.assertTrue(record.cancellation.is_set())

    async def test_cancel_body_validation(self):
        await self.create()
        response = await acall(self.app, "POST", f"/internal/v1/runs/{RUN}/cancel",
                               json={"reason": "x" * 2000}, headers=ctx_headers())
        self.assertEqual(response.status_code, 400)
        response = await acall(self.app, "POST", f"/internal/v1/runs/{RUN}/cancel",
                               json={"unknown": True}, headers=ctx_headers())
        self.assertEqual(response.status_code, 400)
