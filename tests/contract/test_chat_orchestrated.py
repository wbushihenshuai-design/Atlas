import asyncio
import unittest
from unittest import mock

from tests.baseline._harness import IsolatedAppCase, parse_sse
from tests.contract.test_agent_orchestrator import FakeModel


class OrchestratedChatContractTests(IsolatedAppCase):
    def test_legacy_sse_contains_reasoning_tools_and_run_identity(self):
        model = FakeModel([
            [
                {"type": "reasoning", "text": "reason-1"},
                {"type": "tool_call_start", "index": 0, "id": "call_1", "name": "list_dir"},
                {"type": "tool_call_delta", "index": 0, "arguments": '{"path":"."}'},
                {"type": "finish", "reason": "tool_calls"},
            ],
            [
                {"type": "delta", "text": "visible answer"},
                {"type": "finish", "reason": "stop"},
            ],
        ])
        with self.client as client, mock.patch.object(self.app, "MOCK", False), \
                mock.patch.object(self.app, "MODEL_GATEWAY", model):
            response = client.post("/api/chat", json={"session_id": "s_orch", "message": "go"})

        events = parse_sse(response.text)
        kinds = [event["event"] for event in events]
        self.assertEqual(kinds[0], "session")
        self.assertIn("reasoning", kinds)
        self.assertIn("tool_call", kinds)
        self.assertIn("tool_result", kinds)
        self.assertIn("delta", kinds)
        self.assertEqual(kinds[-1], "done")
        done = events[-1]["data"]
        self.assertEqual(done["state"], "succeeded")
        self.assertTrue(done["run_id"].startswith("run_"))
        reasoning = next(event for event in events if event["event"] == "reasoning")
        self.assertEqual(reasoning["data"]["reasoning_content"], "reason-1")

        with self.client as client:
            run_events = client.get(f"/api/v1/runs/{done['run_id']}/events")
            detail = client.get(f"/api/v1/runs/{done['run_id']}")
        self.assertEqual(run_events.status_code, 200)
        self.assertGreaterEqual(len(run_events.json()), 4)
        self.assertEqual(detail.json()["state"], "succeeded")

    def test_cancel_endpoint_is_idempotent(self):
        async def create_running():
            record = await self.app.RUN_REGISTRY.create()
            await self.app.RUN_REGISTRY.transition(record.run_id, self.app.RunState.RUNNING)
            return record.run_id

        run_id = asyncio.run(create_running())
        with self.client as client:
            first = client.post(f"/api/v1/runs/{run_id}/cancel")
            second = client.post(f"/api/v1/runs/{run_id}/cancel")
        self.assertEqual(first.json()["state"], "cancelling")
        self.assertEqual(second.json()["state"], "cancelling")
        self.assertTrue(second.json()["cancelling"])


if __name__ == "__main__":
    unittest.main()
