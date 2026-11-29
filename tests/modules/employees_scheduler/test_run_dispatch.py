"""P12: production run-dispatch scheduler handler. Injectable create_run; no network."""
from __future__ import annotations

import unittest

from deploy.compose.scheduler_handlers import run_dispatch_handler
from services.scheduler.models import ScheduleSpec
from services.scheduler.provider import JobContext


def make_context(payload):
    spec = ScheduleSpec(name="job", handler="run_dispatch", kind="once", timezone_name="UTC",
                        payload=payload, once_at="2030-01-01T00:00:00Z",
                        workspace_id="ws_x", principal_id="usr_x")
    return JobContext(occurrence_id="occ_1", schedule_id="sch_1",
                      scheduled_at="2030-01-01T00:00:00Z", attempt=1, spec=spec)


class RecordingCreator:
    def __init__(self, error=None):
        self.specs = []
        self.error = error

    async def __call__(self, run_spec):
        self.specs.append(run_spec)
        if self.error:
            raise self.error
        return {"run_id": run_spec["run_id"]}


class RunDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_dispatch_builds_run_and_waits(self):
        creator = RecordingCreator()
        outcome = await run_dispatch_handler(creator)(make_context({"message": "每日简报"}))
        self.assertEqual(outcome.state, "waiting")
        self.assertTrue(outcome.output.startswith("run_"))
        spec = creator.specs[0]
        self.assertEqual(spec["messages"], [{"role": "user", "content": "每日简报"}])
        self.assertEqual(spec["workspace_id"], "ws_x")
        self.assertEqual(spec["principal"]["principal_id"], "usr_x")
        self.assertEqual(spec["idempotency_key"], "sched-occ_1")

    async def test_missing_message_fails(self):
        outcome = await run_dispatch_handler(RecordingCreator())(make_context({}))
        self.assertEqual(outcome.state, "failed")
        self.assertTrue(outcome.error)

    async def test_blank_message_fails(self):
        outcome = await run_dispatch_handler(RecordingCreator())(make_context({"message": "   "}))
        self.assertEqual(outcome.state, "failed")

    async def test_create_run_error_fails(self):
        creator = RecordingCreator(error=RuntimeError("down"))
        outcome = await run_dispatch_handler(creator)(make_context({"message": "x"}))
        self.assertEqual(outcome.state, "failed")
        self.assertIn("RuntimeError", outcome.error)

    async def test_payload_model_override(self):
        creator = RecordingCreator()
        await run_dispatch_handler(creator)(make_context({"message": "x", "model": "kimi-k3", "reasoning": "high"}))
        self.assertEqual(creator.specs[0]["model"]["name"], "kimi-k3")
        self.assertEqual(creator.specs[0]["model"]["reasoning_effort"], "high")

    async def test_idempotency_stable_per_occurrence(self):
        creator = RecordingCreator()
        handler = run_dispatch_handler(creator)
        await handler(make_context({"message": "x"}))
        await handler(make_context({"message": "x"}))
        self.assertEqual(creator.specs[0]["idempotency_key"], creator.specs[1]["idempotency_key"])
