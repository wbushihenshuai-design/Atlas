"""Recovery: If-Match, terminal guards, unknown outcomes, restart, checkpoints."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.modules.run.support import (
    CALL,
    CHILD,
    REQ,
    RUN,
    USR,
    WS,
    ThreadGate,
    acall,
    ctx_headers,
    create_headers,
    fake_memory,
    fake_model,
    fake_tools,
    make_app,
    make_config,
    tool_result,
    valid_run_spec,
    wait_state,
)


def soon(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


class RecoverTestBase(unittest.IsolatedAsyncioTestCase):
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

    async def create(self, run_id=RUN, **overrides):
        spec = valid_run_spec(run_id=run_id, idempotency_key=f"key-{run_id[-4:]}", **overrides)
        response = await acall(self.app, "POST", "/internal/v1/runs", json=spec,
                               headers=create_headers(spec))
        self.assertEqual(response.status_code, 202, response.text)
        return spec

    async def recover(self, run_id=RUN, if_match=None, headers=None):
        headers = dict(headers or ctx_headers())
        if if_match is not None:
            headers["If-Match"] = if_match
        return await acall(self.app, "POST", f"/internal/v1/runs/{run_id}/recover",
                           json={}, headers=headers)

    def latest(self, run_id=RUN):
        return self.app.state.run_service.outbox.latest_seq(run_id)


class RecoverTests(RecoverTestBase):
    async def test_if_match_required_400(self):
        await self.create()
        response = await self.recover()
        self.assertEqual(response.status_code, 400)
        response = await self.recover(if_match='"abc"')
        self.assertEqual(response.status_code, 400)

    async def test_if_match_mismatch_409_revision_conflict(self):
        await self.create()
        response = await self.recover(if_match='"999"')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "REVISION_CONFLICT")
        self.assertEqual(response.json()["error"]["details"]["latest_seq"], self.latest())

    async def test_terminal_succeeded_not_recoverable_409(self):
        self.gate.set()
        await self.create()
        await wait_state(self.app, RUN, ("succeeded",))
        response = await self.recover(if_match=f'"{self.latest()}"')
        self.assertEqual(response.status_code, 409)
        self.assertIn("new RunSpec", response.json()["error"]["message"])

    async def test_failed_non_resumable_409(self):
        async def failing(record):
            if record["path"] == "/api/v1/chat/stream":
                return {"status": 502, "body": b"boom"}
            return {"status": 404, "json": {}}

        self.model.handler(failing)
        await self.create()
        await wait_state(self.app, RUN, ("failed",))
        response = await self.recover(if_match=f'"{self.latest()}"')
        self.assertEqual(response.status_code, 409)

    async def test_unknown_tool_outcome_422_and_no_auto_replay(self):
        model = fake_model(rounds=[[
            {"type": "tool_call_start", "index": 0, "id": "call_x", "name": "read_file"},
            {"type": "tool_call_delta", "index": 0, "arguments": "{}"},
            {"type": "finish", "reason": "tool_calls"},
        ]])
        tools = fake_tools(results={"read_file": tool_result(
            status="indeterminate", text="ERROR: 工具内部失败，副作用结果未知", output=None,
            error={"code": "INTERNAL", "message": "tool executor failed without a reliable outcome",
                   "retryable": False, "request_id": REQ},
            effect={"outcome": "unknown", "retry_safe": False},
        )})
        self.app = make_app(make_config(
            self.tmp, model_url=model.url, tools_url=tools.url, memory_url=self.memory.url,
        ))
        await self.create()
        snapshot = await wait_state(self.app, RUN, ("failed",))
        self.assertEqual(snapshot["error"]["code"], "TOOL_OUTCOME_UNKNOWN")
        self.assertFalse(snapshot["recovery"]["resumable"])
        self.assertEqual(snapshot["recovery"]["reason"], "tool_outcome_unknown")
        response = await self.recover(if_match=f'"{self.latest()}"')
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "TOOL_OUTCOME_UNKNOWN")
        # Exactly one execute attempt — never a blind replay.
        self.assertEqual(len(tools.requests_to("POST", "/internal/v1/tools:execute")), 1)

    async def test_expired_deadline_requires_new_runspec_409(self):
        # Real TCP model fake: the silent gated stream must hit the transport
        # read timeout shrunk to the remaining deadline (ASGI transports do not
        # enforce network timeouts).
        model = fake_model(gate=self.gate).start_real()
        self.app = make_app(make_config(
            self.tmp, model_url=model.url, tools_url=self.tools.url, memory_url=self.memory.url,
        ))
        try:
            spec = valid_run_spec()
            spec["budget"]["deadline_at"] = soon(1)
            spec["budget"]["max_elapsed_ms"] = 1000
            await self.create(**{"budget": spec["budget"]})
            await wait_state(self.app, RUN, ("failed",), timeout=15)
            response = await self.recover(if_match=f'"{self.latest()}"')
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["error"]["details"]["reason"], "deadline_expired")
        finally:
            model.stop_real()

    async def test_queued_run_recover_increments_attempt_without_budget_reset(self):
        config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            cancel_grace_sec=0.2, max_concurrent_runs=1,
        )
        self.app = make_app(config)
        await self.create(run_id=RUN)
        await wait_state(self.app, RUN, ("running",))
        await self.create(run_id=CHILD)
        service = self.app.state.run_service
        before = service.repository.get_run(CHILD)
        self.assertEqual(before["state"], "queued")
        response = await self.recover(run_id=CHILD, if_match=f'"{self.latest(CHILD)}"')
        self.assertEqual(response.status_code, 200)
        snapshot = response.json()
        self.assertEqual(snapshot["attempt"], 2)
        self.assertEqual(snapshot["run_id"], CHILD)
        after = service.repository.get_run(CHILD)
        self.assertEqual(after["spec"]["budget"], before["spec"]["budget"])
        self.assertEqual(after["spec"]["feature_flags"], before["spec"]["feature_flags"])
        events = service.outbox.replay(CHILD)
        self.assertIn("run.recovered", [e["type"] for e in events])
        self.gate.set()
        await wait_state(self.app, RUN, ("succeeded",))
        final = await wait_state(self.app, CHILD, ("succeeded",))
        self.assertEqual(final["attempt"], 2)

    async def test_restart_interrupted_run_is_resumable(self):
        await self.create()
        await wait_state(self.app, RUN, ("running",))
        service1 = self.app.state.run_service
        # Simulate a crash: stop the first process' workers, then rewind the
        # durable row to a non-terminal state (a real crash leaves it running).
        await service1.aclose()
        service1.repository.set_state(RUN, "running", expected=("cancelled",))
        # A fresh process on the same database marks it interrupted+resumable.
        model2 = fake_model()
        app2 = make_app(make_config(
            self.tmp, model_url=model2.url, tools_url=self.tools.url, memory_url=self.memory.url,
        ))
        try:
            self.assertIn(RUN, app2.state.run_service.interrupted_runs)
            row = app2.state.run_service.repository.get_run(RUN)
            self.assertEqual(row["state"], "failed")
            self.assertTrue(row["recovery"]["resumable"])
            self.assertEqual(row["recovery"]["reason"], "interrupted_by_restart")
            latest = app2.state.run_service.outbox.latest_seq(RUN)
            headers = ctx_headers()
            headers["If-Match"] = f'"{latest}"'
            response = await acall(app2, "POST", f"/internal/v1/runs/{RUN}/recover",
                                   json={}, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["attempt"], 2)
            final = await wait_state(app2, RUN, ("succeeded",))
            self.assertEqual(final["output"]["content"], "你好")
            events = app2.state.run_service.outbox.replay(RUN)
            self.assertIn("run.recovered", [e["type"] for e in events])
        finally:
            await app2.state.run_service.aclose()

    async def test_recover_body_must_be_empty_object(self):
        await self.create()
        headers = ctx_headers()
        headers["If-Match"] = f'"{self.latest()}"'
        response = await acall(self.app, "POST", f"/internal/v1/runs/{RUN}/recover",
                               json={"extra": 1}, headers=headers)
        self.assertEqual(response.status_code, 400)


class CheckpointResumeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.model = fake_model()
        self.tools = fake_tools()
        self.memory = fake_memory()
        self.config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
        )
        self.app = make_app(self.config)
        self.service = self.app.state.run_service

    async def asyncTearDown(self):
        await self.service.aclose()
        self._tmp.cleanup()

    def _execution(self, attempt=2):
        from services.run.context import RequestContext
        from services.run.execution import RunExecution

        spec = valid_run_spec()
        self.service.repository.create_run(spec)
        ctx = RequestContext(request_id=REQ, workspace_id=WS, principal_id=USR,
                             scopes=["run:write", "run:read", "tools:execute"])
        execution = RunExecution(spec=spec, ctx=ctx, attempt=attempt,
                                 deadline_at="2030-01-01T00:00:00Z", created_ts=0.0)
        self.service._executions[RUN] = execution
        return execution

    async def test_committed_pending_tool_resumes_without_reexecution(self):
        execution = self._execution()
        messages = [
            {"role": "user", "content": "读文件"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": CALL, "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
        ]
        pending = {"call_id": CALL, "name": "read_file", "arguments": {},
                   "idempotency_key": f"{RUN}:{CALL}"}
        self.service.repository.save_checkpoint(RUN, 3, 1, messages, pending)
        # The tools owner has the committed result for the SAME call_id.
        self.tools.calls[CALL] = {"call": {}, "result": tool_result(CALL, RUN, text="    1| hello")}
        resumed = await self.service._resume_messages(execution, 2)
        self.assertIsNotNone(resumed)
        self.assertEqual(resumed[-1]["role"], "tool")
        self.assertEqual(resumed[-1]["tool_call_id"], CALL)
        self.assertEqual(resumed[-1]["content"], "    1| hello")
        # No re-execution happened.
        self.assertEqual(self.tools.requests_to("POST", "/internal/v1/tools:execute"), [])
        row = self.service.repository.get_run(RUN)
        self.assertEqual(row["state"], "queued")

    async def test_unknown_pending_tool_blocks_resume(self):
        execution = self._execution()
        messages = [{"role": "user", "content": "读文件"}]
        pending = {"call_id": CALL, "name": "read_file", "arguments": {},
                   "idempotency_key": f"{RUN}:{CALL}"}
        self.service.repository.save_checkpoint(RUN, 3, 1, messages, pending)
        # tools owner has no record (404): outcome unknown → no blind replay.
        resumed = await self.service._resume_messages(execution, 2)
        self.assertIsNone(resumed)
        row = self.service.repository.get_run(RUN)
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["recovery"]["reason"], "tool_outcome_unknown")
        self.assertFalse(row["recovery"]["resumable"])
        events = self.service.outbox.replay(RUN)
        self.assertEqual(events[-1]["type"], "run.failed")
        self.assertEqual(events[-1]["payload"]["error"]["code"], "TOOL_OUTCOME_UNKNOWN")

    async def test_checkpoint_without_pending_resumes_messages(self):
        execution = self._execution()
        messages = [{"role": "user", "content": "你好"}, {"role": "assistant", "content": "嗨"}]
        self.service.repository.save_checkpoint(RUN, 5, 1, messages, None)
        resumed = await self.service._resume_messages(execution, 2)
        self.assertEqual(resumed, messages)
