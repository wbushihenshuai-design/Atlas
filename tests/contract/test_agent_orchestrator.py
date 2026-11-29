import asyncio
import unittest

from services.model.gateway import ModelGateway, ProviderConfig
from services.model.openai_stream import ModelGatewayError
from services.run.events import EventLog
from services.run.orchestrator import AgentOrchestrator, AgentTurnRequest
from services.run.registry import RunRegistry, RunState


class MemorySink:
    def __init__(self):
        self.assistant = []
        self.tools = []
        self.finished = []

    async def assistant_message(self, run_id, content, *, reasoning="", tool_calls=None):
        self.assistant.append({"run_id": run_id, "content": content,
                               "reasoning": reasoning, "tool_calls": tool_calls})

    async def tool_message(self, run_id, name, result, *, tool_call_id=""):
        self.tools.append({"run_id": run_id, "name": name, "result": result, "id": tool_call_id})

    async def finish_run(self, run_id, state, *, error=""):
        self.finished.append((run_id, state, error))


class FakeModel:
    def __init__(self, rounds):
        self.rounds = rounds
        self.calls = 0

    async def stream_with_failover(self, providers, messages, tools, *, temperature=0.3):
        index = min(self.calls, len(self.rounds) - 1)
        self.calls += 1
        for event in self.rounds[index]:
            if callable(event):
                await event()
            else:
                yield event


def provider():
    return ProviderConfig("fake", "http://fake/v1", "fake-model")


def request(model, **kwargs):
    return AgentTurnRequest(messages=[{"role": "user", "content": "go"}],
                            tools=[], providers=[provider()], **kwargs)


class AgentOrchestratorTests(unittest.TestCase):
    def test_text_turn_streams_and_finishes(self):
        model = FakeModel([[
            {"type": "role", "role": "assistant"},
            {"type": "reasoning", "text": "think"},
            {"type": "delta", "text": "hello"},
            {"type": "usage", "usage": {"total_tokens": 9}},
            {"type": "finish", "reason": "stop"},
            {"type": "provider_done"},
            {"type": "upstream_closed"},
        ]])
        registry, events, sink = RunRegistry(), EventLog(), MemorySink()
        orchestrator = AgentOrchestrator(model, events, registry, sink)
        result = asyncio.run(orchestrator.execute(request(model), self._never_tool))
        self.assertEqual(result.state, RunState.SUCCEEDED)
        self.assertEqual(result.text, "hello")
        self.assertEqual(result.reasoning, "think")
        self.assertEqual(result.usage["total_tokens"], 9)
        self.assertEqual(sink.finished[0][1], RunState.SUCCEEDED)
        kinds = [e["type"] for e in events.replay(result.run_id)]
        self.assertEqual(kinds, ["role", "reasoning", "delta", "usage", "finish", "provider_done", "upstream_closed"])

    async def _never_tool(self, name, args, *, run_id):
        raise AssertionError("tool must not be called")

    def test_tool_round_trip_and_second_model_turn(self):
        model = FakeModel([
            [
                {"type": "tool_call_start", "index": 0, "id": "call_1", "name": "list_dir"},
                {"type": "tool_call_delta", "index": 0, "arguments": '{"path":"."}'},
                {"type": "finish", "reason": "tool_calls"},
            ],
            [
                {"type": "delta", "text": "directory has one file"},
                {"type": "finish", "reason": "stop"},
            ],
        ])
        registry, events, sink = RunRegistry(), EventLog(), MemorySink()
        orchestrator = AgentOrchestrator(model, events, registry, sink)

        async def tool(name, args, *, run_id):
            self.assertEqual(name, "list_dir")
            self.assertEqual(args, {"path": "."})
            return "README.md"

        result = asyncio.run(orchestrator.execute(request(model), tool))
        self.assertEqual(result.state, RunState.SUCCEEDED)
        self.assertEqual(result.text, "directory has one file")
        self.assertEqual(model.calls, 2)
        self.assertEqual(sink.tools[0]["result"], "README.md")
        tool_messages = [m for m in result.messages if m["role"] == "tool"]
        self.assertEqual(tool_messages[0]["tool_call_id"], "call_1")
        kinds = [e["type"] for e in events.replay(result.run_id)]
        self.assertIn("tool_call", kinds)
        self.assertIn("tool_result", kinds)

    def test_failure_is_persisted_not_silent(self):
        async def fail():
            raise ModelGatewayError("upstream failed", status_code=500)

        model = FakeModel([[{"type": "delta", "text": "partial"}, fail]])
        registry, events, sink = RunRegistry(), EventLog(), MemorySink()
        orchestrator = AgentOrchestrator(model, events, registry, sink)
        result = asyncio.run(orchestrator.execute(request(model), self._never_tool))
        self.assertEqual(result.state, RunState.FAILED)
        self.assertIn("upstream failed", result.error)
        self.assertEqual(sink.finished[0][1], RunState.FAILED)
        self.assertIn("error", [e["type"] for e in events.replay(result.run_id)])

    def test_max_steps_fails_closed(self):
        model = FakeModel([[
            {"type": "tool_call_start", "index": 0, "id": "call_loop", "name": "list_dir"},
            {"type": "tool_call_delta", "index": 0, "arguments": "{}"},
            {"type": "finish", "reason": "tool_calls"},
        ]])
        registry, events, sink = RunRegistry(), EventLog(), MemorySink()
        orchestrator = AgentOrchestrator(model, events, registry, sink)

        async def tool(name, args, *, run_id):
            return "ok"

        result = asyncio.run(orchestrator.execute(request(model, max_steps=1), tool))
        self.assertEqual(result.state, RunState.FAILED)
        self.assertIn("max_steps", result.error)

    def test_cancel_persists_partial_and_terminal_state(self):
        registry = RunRegistry()

        async def cancel_run():
            run_id = next(iter(registry._runs))
            await registry.cancel(run_id)
            await asyncio.sleep(0)

        model = FakeModel([[
            {"type": "delta", "text": "part"},
            cancel_run,
            {"type": "delta", "text": "must-not-appear"},
        ]])
        events, sink = EventLog(), MemorySink()
        orchestrator = AgentOrchestrator(model, events, registry, sink)
        result = asyncio.run(orchestrator.execute(request(model), self._never_tool))
        self.assertEqual(result.state, RunState.CANCELLED)
        self.assertEqual(result.text, "part")
        self.assertEqual(sink.assistant[-1]["content"], "part")
        self.assertNotIn("must-not-appear", result.text)
        self.assertEqual(sink.finished[-1][1], RunState.CANCELLED)


if __name__ == "__main__":
    unittest.main()
