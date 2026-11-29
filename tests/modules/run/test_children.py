"""Parent/child runs: scope narrowing, budget reservation, cascade, settlement."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.modules.run.support import (
    CHILD,
    CHILD2,
    PARENT,
    RUN,
    USR,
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


def soon(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


def child_budget(**overrides):
    budget = {**valid_run_spec()["budget"], "deadline_at": soon(300), "max_elapsed_ms": 300000}
    budget.update(overrides)
    return budget


class ChildrenTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.gate = ThreadGate()
        self.model = fake_model(gate=self.gate)
        self.tools = fake_tools()
        self.memory = fake_memory()
        self.config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            cancel_grace_sec=0.2,
        )
        self.app = make_app(self.config)

    async def asyncTearDown(self):
        self.gate.set()
        await self.app.state.run_service.aclose()
        self._tmp.cleanup()

    async def create_parent(self, **overrides):
        spec = valid_run_spec(run_id=PARENT, idempotency_key="key-parent", **overrides)
        response = await acall(self.app, "POST", "/internal/v1/runs", json=spec,
                               headers=create_headers(spec))
        self.assertEqual(response.status_code, 202, response.text)
        return spec

    async def create_child(self, run_id=CHILD, parent=PARENT, key=None, **overrides):
        overrides.setdefault("budget", child_budget())
        spec = valid_run_spec(run_id=run_id, parent_run_id=parent,
                              idempotency_key=key or f"key-{run_id[-4:]}", **overrides)
        response = await acall(self.app, "POST", f"/internal/v1/runs/{parent}/children",
                               json=spec, headers=create_headers(spec))
        return response, spec


class ChildrenTests(ChildrenTestBase):
    async def test_child_creation_202_and_parent_linkage(self):
        await self.create_parent()
        response, spec = await self.create_child()
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["run_id"], CHILD)
        self.assertEqual(response.json()["events_url"], f"/api/v1/runs/{CHILD}/events")
        snapshot = await wait_state(self.app, CHILD, ("running", "succeeded"))
        self.assertEqual(snapshot["parent_run_id"], PARENT)
        # Read the durable outbox directly: the HTTP events endpoint is a live
        # stream for non-terminal runs (buffering transports would hang).
        events = self.app.state.run_service.outbox.replay(CHILD)
        self.assertTrue(events)
        for event in events:
            self.assertEqual(event["parent_run_id"], PARENT)

    async def test_child_scopes_narrow_to_intersection(self):
        await self.create_parent()
        response, spec = await self.create_child(
            principal={"principal_id": USR, "kind": "user",
                       "scopes": ["run:write", "memory:write", "tools:execute"]},
        )
        self.assertEqual(response.status_code, 202)
        row = self.app.state.run_service.repository.get_run(CHILD)
        # parent scopes: run:write, run:read, tools:execute → intersection drops memory:write
        self.assertEqual(row["spec"]["principal"]["scopes"], ["run:write", "tools:execute"])

    async def test_child_budget_exceeding_parent_remaining_422(self):
        await self.create_parent(budget={**valid_run_spec()["budget"], "max_steps": 2})
        response, _ = await self.create_child(budget=child_budget(max_steps=3))
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "BUDGET_EXCEEDED")

    async def test_child_deadline_beyond_parent_422(self):
        await self.create_parent()
        response, _ = await self.create_child(budget=child_budget(deadline_at="2031-01-01T00:00:00Z"))
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "BUDGET_EXCEEDED")

    async def test_parallel_children_reserve_not_post_hoc(self):
        await self.create_parent(budget={**valid_run_spec()["budget"], "max_tool_calls": 4})
        first, _ = await self.create_child(run_id=CHILD, budget=child_budget(max_tool_calls=3))
        self.assertEqual(first.status_code, 202)
        second, _ = await self.create_child(run_id=CHILD2, key="key-child2-r",
                                            budget=child_budget(max_tool_calls=3))
        self.assertEqual(second.status_code, 422)
        self.assertEqual(second.json()["error"]["code"], "BUDGET_EXCEEDED")

    async def test_terminal_parent_cannot_create_children(self):
        self.gate.set()
        await self.create_parent()
        await wait_state(self.app, PARENT, ("succeeded",))
        response, _ = await self.create_child()
        self.assertEqual(response.status_code, 409)

    async def test_unknown_parent_404(self):
        response, _ = await self.create_child(parent=RUN)
        self.assertEqual(response.status_code, 404)

    async def test_parent_path_mismatch_400(self):
        await self.create_parent()
        spec = valid_run_spec(run_id=CHILD, parent_run_id=RUN, idempotency_key="key-mismatch",
                              budget=child_budget())
        response = await acall(self.app, "POST", f"/internal/v1/runs/{PARENT}/children",
                               json=spec, headers=create_headers(spec))
        self.assertEqual(response.status_code, 400)

    async def test_child_failure_does_not_cancel_sibling(self):
        # Call 1 = parent (gated, stays running); call 2 = child A (502 fail);
        # call 3 = child B (success). Default policy: no sibling auto-cancel.
        parent_gate = ThreadGate()
        model = fake_model()
        original = model._handler
        calls = {"n": 0}

        async def handler(record):
            if record["path"] == "/api/v1/chat/stream":
                calls["n"] += 1
                if calls["n"] == 1:
                    return {"sse_gated": (
                        [b'event: delta\ndata: {"type":"delta","text":"hi"}\n\n'],
                        parent_gate,
                        [b'event: finish\ndata: {"type":"finish","reason":"stop"}\n\n'],
                    )}
                if calls["n"] == 2:
                    return {"status": 502, "body": b"upstream boom"}
            return await original(record)

        model.handler(handler)
        self.app = make_app(make_config(
            self.tmp, model_url=model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            cancel_grace_sec=0.2,
        ))
        await self.create_parent(budget={**valid_run_spec()["budget"], "max_steps": 20,
                                         "max_tool_calls": 20, "max_output_tokens": 10000})
        await wait_state(self.app, PARENT, ("running",))
        first, _ = await self.create_child(run_id=CHILD)
        second, _ = await self.create_child(run_id=CHILD2, key="key-child2-f")
        self.assertEqual(first.status_code, 202)
        self.assertEqual(second.status_code, 202)
        snap_a = await wait_state(self.app, CHILD, ("failed",))
        snap_b = await wait_state(self.app, CHILD2, ("succeeded",))
        self.assertEqual(snap_a["state"], "failed")
        self.assertEqual(snap_b["state"], "succeeded")
        # The parent is NOT auto-finalized by child terminals.
        parent = (await acall(self.app, "GET", f"/internal/v1/runs/{PARENT}", headers=ctx_headers())).json()
        self.assertEqual(parent["state"], "running")
        parent_gate.set()
        await wait_state(self.app, PARENT, ("succeeded",))

    async def test_child_usage_settles_into_parent_budget(self):
        gate = ThreadGate()
        gate.set()
        model = fake_model(gate=gate)
        self.app = make_app(make_config(
            self.tmp, model_url=model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            cancel_grace_sec=0.2,
        ))
        # Parent stays running (its own gate held); child completes.
        parent_gate = ThreadGate()
        parent_model_calls = {"n": 0}
        original = model._handler

        async def handler(record):
            if record["path"] == "/api/v1/chat/stream":
                parent_model_calls["n"] += 1
                if parent_model_calls["n"] == 1:
                    # parent: gated stream (first delta then hold)
                    return {"sse_gated": (
                        [b'event: delta\ndata: {"type":"delta","text":"hi"}\n\n'],
                        parent_gate,
                        [b'event: finish\ndata: {"type":"finish","reason":"stop"}\n\n'],
                    )}
            return await original(record)

        model.handler(handler)
        await self.create_parent()
        await wait_state(self.app, PARENT, ("running",))
        response, _ = await self.create_child()
        self.assertEqual(response.status_code, 202)
        await wait_state(self.app, CHILD, ("succeeded",))
        parent_row = self.app.state.run_service.repository.get_run(PARENT)
        # Child's actual spend (1 step, 8 input / 3 output tokens) counted into parent.
        self.assertGreaterEqual(parent_row["steps"], 1)
        self.assertGreaterEqual(parent_row["input_tokens"], 8)
        self.assertGreaterEqual(parent_row["output_tokens"], 3)
        # Reservation released.
        self.assertEqual(parent_row["reserved"].get("max_steps", 0), 0)
        parent_gate.set()
        await wait_state(self.app, PARENT, ("succeeded",))

    async def test_child_snapshot_and_events_via_same_api(self):
        await self.create_parent()
        await self.create_child()
        self.gate.set()
        await wait_state(self.app, CHILD, ("succeeded",))
        response = await acall(self.app, "GET", f"/internal/v1/runs/{CHILD}", headers=ctx_headers())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["run_id"], CHILD)
        response = await acall(self.app, "GET", f"/internal/v1/runs/{CHILD}/events", headers=ctx_headers())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(parse_sse(response.text)[-1]["event"], "run.succeeded")
