"""Desired-behavior negative tests for open baseline issues.

Every test here is an intentional expectedFailure. An unexpected success means the
production behavior changed and the corresponding known issue must be reviewed.
"""
import asyncio
import subprocess
import unittest
from unittest import mock

from _harness import FakeAsyncClient, IsolatedAppCase, parse_sse


class KnownIssueNegativeTests(IsolatedAppCase):
    def test_ki001_delta_arrives_before_complete_model_response(self):
        from tests.contract.test_agent_orchestrator import FakeModel

        async def scenario():
            model_started = asyncio.Event()
            release_model = asyncio.Event()

            async def blocked():
                model_started.set()
                await release_model.wait()

            model = FakeModel([[
                {"type": "delta", "text": "first delta"},
                blocked,
                {"type": "delta", "text": "after release"},
                {"type": "finish", "reason": "stop"},
            ]])
            self.app.store.init()
            with mock.patch.object(self.app, "MOCK", False), mock.patch.object(
                self.app, "MODEL_GATEWAY", model
            ):
                response = await self.app.chat({"session_id": "s_stream", "message": "stream"})
                iterator = response.body_iterator.__aiter__()
                first = await anext(iterator)
                self.assertIn("event: session", first)
                second = await anext(iterator)
                self.assertIn("event: run", second)
                next_event = asyncio.create_task(anext(iterator))
                await asyncio.wait_for(model_started.wait(), timeout=2)
                # Robust true-streaming proof: the first delta must arrive WHILE the model is
                # still blocked (before release_model.set()). wait_for + shield tolerates
                # event-loop scheduling differences across anyio/Python/starlette versions
                # (the old single sleep(0) sample was timing-fragile on anyio 4.16 / py3.13).
                # A fake complete-then-slice stream cannot emit a delta here and will time out,
                # so the desired-behavior assertion is preserved and strengthened.
                try:
                    await asyncio.wait_for(asyncio.shield(next_event), timeout=2.0)
                    emitted_before_completion = True
                except asyncio.TimeoutError:
                    emitted_before_completion = False
                release_model.set()
                remaining = [await next_event]
                remaining.extend([raw async for raw in iterator])
                self.assertIn("event: done", remaining[-1])
                return emitted_before_completion

        with self.client:
            self.assertTrue(asyncio.run(scenario()))

    def test_ki002_reasoning_content_is_forwarded_to_sse(self):
        from tests.contract.test_agent_orchestrator import FakeModel

        model = FakeModel([[
            {"type": "reasoning", "text": "fake reasoning marker"},
            {"type": "delta", "text": "visible answer"},
            {"type": "finish", "reason": "stop"},
        ]])

        async def scenario():
            self.app.store.init()
            with mock.patch.object(self.app, "MOCK", False), mock.patch.object(
                self.app, "MODEL_GATEWAY", model
            ):
                response = await self.app.chat({"session_id": "s_reasoning", "message": "reason"})
                return "".join([raw async for raw in response.body_iterator])

        with self.client:
            events = parse_sse(asyncio.run(scenario()))
        self.assertTrue(
            any("reasoning_content" in event["data"] for event in events),
            "KI-002: reasoning_content from the model must be present in SSE",
        )

    def test_ki003_memory_fts_returns_relevant_hits_and_empty_no_hit(self):
        expected = "atlasgoldenalpha is the expected memory"
        with self.client as client:
            client.post("/api/tools/memory_save", json={"text": expected, "kind": "fact"})
            client.post("/api/tools/memory_save", json={"text": "latest but unrelated", "kind": "fact"})
            relevant = client.get("/api/memory/search", params={"q": "atlasgoldenalpha", "limit": 5})
            no_hit = client.get("/api/memory/search", params={"q": "token_with_no_possible_hit", "limit": 5})

        self.assertEqual(relevant.status_code, 200)
        self.assertEqual(no_hit.status_code, 200)
        self.assertEqual(
            {"relevant": relevant.json(), "no_hit": no_hit.json()},
            {
                "relevant": {"query": "atlasgoldenalpha", "hits": [expected]},
                "no_hit": {"query": "token_with_no_possible_hit", "hits": []},
            },
        )

    def test_ki004_dangerous_command_boundary_variants_are_blocked(self):
        commands = [
            "rm -rf /",
            "dd if=/dev/zero of=/dev/null",
            ":(){ :|:& };:",
            "chmod -R 777 /",
        ]
        safe_mock_result = subprocess.CompletedProcess(
            args="mocked-never-executed", returncode=0, stdout="SAFE-MOCK", stderr=""
        )
        with self.client as client, mock.patch.object(
            self.tools.subprocess, "run", return_value=safe_mock_result
        ) as spawn:
            results = {
                command: client.post("/api/tools/run_shell", json={"command": command}).json()["result"]
                for command in commands
            }

        for command, result in results.items():
            with self.subTest(command=command):
                self.assertTrue(result.startswith("ERROR: 命中危险命令黑名单"), result)
        spawn.assert_not_called()

    @unittest.expectedFailure
    def test_ki005_run_python_cannot_read_outside_workspace(self):
        outside = self.temp_path / "outside-python.txt"
        outside.write_text("PYTHON-ESCAPE-SENTINEL", encoding="utf-8")
        code = f"from pathlib import Path; print(Path({str(outside)!r}).read_text(encoding='utf-8'))"
        with self.client as client:
            response = client.post("/api/tools/run_python", json={"code": code})

        result = response.json()["result"]
        self.assertTrue(result.startswith("ERROR:"), result)
        self.assertNotIn("PYTHON-ESCAPE-SENTINEL", result)

    def test_ki006_repeated_compaction_preserves_prior_summary(self):
        self.app.COMPACT_AT = 10
        self.app.KEEP_RECENT = 1
        self.seed_messages(
            "s_compact_twice",
            [("user", "旧消息一"), ("assistant", "旧消息二"), ("user", "旧消息三")],
        )

        async def fake_summary(messages):
            return "摘要:" + "|".join(message["content"] for message in messages)

        with self.client as client, mock.patch.object(self.app, "summarize_history", fake_summary):
            first = client.post("/api/compact", params={"sid": "s_compact_twice"})
            self.app.store.add_message("s_compact_twice", "assistant", "新批次一")
            self.app.store.add_message("s_compact_twice", "user", "新批次二")
            second = client.post("/api/compact", params={"sid": "s_compact_twice"})

        self.assertTrue(first.json()["compacted"])
        self.assertTrue(second.json()["compacted"])
        combined_summary = second.json()["summary"]
        self.assertIn("旧消息一", combined_summary)
        self.assertIn("新批次一", combined_summary)

    def test_ki007_empty_chat_does_not_create_a_session(self):
        with self.client as client:
            response = client.post("/api/chat", json={"session_id": "s_empty_side_effect", "message": " "})
            sessions = client.get("/api/sessions")

        self.assertEqual(response.json(), {"error": "message 为空"})
        self.assertEqual(sessions.json(), [])
