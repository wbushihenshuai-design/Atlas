"""Legacy aggregation quartet: sessions/messages/compact/stats (compatibility.md).

Shapes are asserted verbatim against the legacy golden projections (epoch
seconds, has_summary 0/1, no reasoning_content in messages, compact triplet).
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.modules.run.support import (
    LEGACY_SESSION,
    RUN,
    SESSION,
    acall,
    ctx_headers,
    create_headers,
    fake_memory,
    fake_model,
    fake_tools,
    make_app,
    make_config,
    valid_run_spec,
    wait_state,
)

GOLDEN_SESSION_KEYS = {"id", "title", "updated_at", "has_summary", "compacted_upto"}
GOLDEN_MESSAGE_KEYS = {"id", "role", "content", "created_at"}


class LegacyTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.model = fake_model()
        self.tools = fake_tools()
        self.memory = fake_memory(total=7)
        self.config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
        )
        self.app = make_app(self.config)
        self.store = self.app.state.run_service.repository.store

    async def asyncTearDown(self):
        await self.app.state.run_service.aclose()
        self._tmp.cleanup()


class SessionsMessagesTests(LegacyTestBase):
    async def test_sessions_array_verbatim_legacy_shape(self):
        self.store.ensure_session(LEGACY_SESSION)
        response = await acall(self.app, "GET", "/internal/v1/sessions", headers=ctx_headers())
        self.assertEqual(response.status_code, 200)
        sessions = response.json()
        self.assertIsInstance(sessions, list)
        self.assertEqual(len(sessions), 1)
        session = sessions[0]
        self.assertEqual(set(session.keys()), GOLDEN_SESSION_KEYS)
        self.assertEqual(session["id"], LEGACY_SESSION)
        self.assertEqual(session["title"], "新会话")
        self.assertIsInstance(session["updated_at"], float)  # epoch seconds, not RFC3339
        self.assertIn(session["has_summary"], (0, 1))
        self.assertEqual(session["compacted_upto"], 0)

    async def test_messages_array_verbatim_no_reasoning(self):
        self.store.ensure_session(LEGACY_SESSION)
        self.store.add_message(LEGACY_SESSION, "user", "读目录")
        self.store.add_message(LEGACY_SESSION, "assistant", "好的", reasoning_content="内部推理")
        response = await acall(self.app, "GET", f"/internal/v1/sessions/{LEGACY_SESSION}/messages",
                               headers=ctx_headers())
        self.assertEqual(response.status_code, 200)
        messages = response.json()
        self.assertEqual(len(messages), 2)
        for message in messages:
            self.assertEqual(set(message.keys()), GOLDEN_MESSAGE_KEYS)
            self.assertNotIn("reasoning_content", message)
        self.assertEqual(messages[0]["content"], "读目录")
        self.assertIsInstance(messages[0]["created_at"], float)

    async def test_unknown_session_messages_empty_array_legacy_parity(self):
        response = await acall(self.app, "GET", f"/internal/v1/sessions/{LEGACY_SESSION}/messages",
                               headers=ctx_headers())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    async def test_invalid_session_id_400(self):
        response = await acall(self.app, "GET", "/internal/v1/sessions/bad-id/messages",
                               headers=ctx_headers())
        self.assertEqual(response.status_code, 400)

    async def test_v1_session_id_accepted(self):
        spec = valid_run_spec()
        await acall(self.app, "POST", "/internal/v1/runs", json=spec, headers=create_headers(spec))
        await wait_state(self.app, RUN, ("succeeded",))
        response = await acall(self.app, "GET", f"/internal/v1/sessions/{SESSION}/messages",
                               headers=ctx_headers())
        self.assertEqual(response.status_code, 200)
        roles = [m["role"] for m in response.json()]
        self.assertEqual(roles, ["user", "assistant"])

    async def test_sessions_workspace_guard_403(self):
        response = await acall(self.app, "GET", "/internal/v1/sessions",
                               headers=ctx_headers(), params={"workspace_id": "ws_019b0000-0000-7000-8000-0000000000ff"})
        self.assertEqual(response.status_code, 403)


class CompactTests(LegacyTestBase):
    async def test_compact_below_threshold_returns_triplet(self):
        self.store.ensure_session(LEGACY_SESSION)
        self.store.add_message(LEGACY_SESSION, "user", "短消息")
        response = await acall(self.app, "POST", f"/internal/v1/sessions/{LEGACY_SESSION}/compact",
                               json={}, headers=ctx_headers())
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(set(body.keys()), {"compacted", "summary", "compact_at"})
        self.assertFalse(body["compacted"])
        self.assertIsNone(body["summary"])
        self.assertEqual(body["compact_at"], self.config.compact_at)

    async def test_compact_above_threshold_summarizes_via_model_owner(self):
        model = fake_model(rounds=[[
            {"type": "delta", "text": "[摘要] 用户的目标与约束已保留。"},
            {"type": "finish", "reason": "stop"},
        ]])
        config = make_config(
            self.tmp, model_url=model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            compact_at=10, keep_recent=2,
        )
        self.app = make_app(config)
        store = self.app.state.run_service.repository.store
        store.ensure_session(LEGACY_SESSION)
        for i in range(8):
            store.add_message(LEGACY_SESSION, "user", f"第{i}条足够长的消息内容用来超过压缩阈值")
        response = await acall(self.app, "POST", f"/internal/v1/sessions/{LEGACY_SESSION}/compact",
                               json={}, headers=ctx_headers())
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["compacted"])
        self.assertEqual(body["summary"], "[摘要] 用户的目标与约束已保留。")
        self.assertEqual(body["compact_at"], 10)
        # The summary went through the model owner (contract surface), not a direct upstream.
        self.assertEqual(len(model.requests_to("POST", "/api/v1/chat/stream")), 1)
        meta = store.session_meta(LEGACY_SESSION)
        self.assertEqual(meta["summary"], body["summary"])
        self.assertGreater(meta["compacted_upto"], 0)
        sessions = (await acall(self.app, "GET", "/internal/v1/sessions", headers=ctx_headers())).json()
        self.assertEqual(sessions[0]["has_summary"], 1)
        # History after compaction excludes the summarized prefix.
        history = store.history(LEGACY_SESSION)
        self.assertLessEqual(len(history), 2)

    async def test_second_compact_feeds_previous_summary_forward(self):
        model = fake_model(rounds=[[
            {"type": "delta", "text": "摘要一"}, {"type": "finish", "reason": "stop"},
        ], [
            {"type": "delta", "text": "摘要二"}, {"type": "finish", "reason": "stop"},
        ]])
        config = make_config(
            self.tmp, model_url=model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            compact_at=10, keep_recent=1,
        )
        self.app = make_app(config)
        store = self.app.state.run_service.repository.store
        store.ensure_session(LEGACY_SESSION)
        for i in range(6):
            store.add_message(LEGACY_SESSION, "user", f"第一轮消息{i}，内容足够长超过阈值")
        await acall(self.app, "POST", f"/internal/v1/sessions/{LEGACY_SESSION}/compact",
                    json={}, headers=ctx_headers())
        for i in range(6):
            store.add_message(LEGACY_SESSION, "user", f"第二轮消息{i}，内容足够长超过阈值")
        await acall(self.app, "POST", f"/internal/v1/sessions/{LEGACY_SESSION}/compact",
                    json={}, headers=ctx_headers())
        import json as jsonlib

        second_call = model.requests_to("POST", "/api/v1/chat/stream")[1]
        body = jsonlib.loads(second_call["body"])
        prompt = body["messages"][0]["content"]
        self.assertIn("上一轮摘要", prompt)
        self.assertIn("摘要一", prompt)

    async def test_compact_model_failure_structured_stage(self):
        async def failing(record):
            if record["path"] == "/api/v1/chat/stream":
                return {"status": 502, "body": b"boom"}
            return {"status": 404, "json": {}}

        self.model.handler(failing)
        config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            compact_at=10, keep_recent=1,
        )
        self.app = make_app(config)
        store = self.app.state.run_service.repository.store
        store.ensure_session(LEGACY_SESSION)
        for i in range(6):
            store.add_message(LEGACY_SESSION, "user", f"消息{i}足够长超过压缩阈值内容")
        response = await acall(self.app, "POST", f"/internal/v1/sessions/{LEGACY_SESSION}/compact",
                               json={}, headers=ctx_headers())
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"]["details"]["stage"], "compact")


class StatsTests(LegacyTestBase):
    async def test_stats_triplet_from_owners(self):
        self.store.ensure_session(LEGACY_SESSION)
        self.store.add_message(LEGACY_SESSION, "user", "你好")
        response = await acall(self.app, "GET", "/internal/v1/stats", headers=ctx_headers())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"sessions": 1, "messages": 1, "memories": 7})
        # memories came from the memory owner's frozen embedding-profiles projection.
        self.assertEqual(len(self.memory.requests_to("GET", "/internal/v1/embedding-profiles")), 1)

    async def test_stats_dedicated_path_override(self):
        config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            memory_stats_path="/internal/v1/stats",
        )
        self.app = make_app(config)
        response = await acall(self.app, "GET", "/internal/v1/stats", headers=ctx_headers())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["memories"], 7)
        self.assertEqual(len(self.memory.requests_to("GET", "/internal/v1/stats")), 1)

    async def test_stats_memory_unavailable_503_not_faked(self):
        from tests.modules.run.support import closed_port_url

        config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=closed_port_url(),
        )
        self.app = make_app(config)
        response = await acall(self.app, "GET", "/internal/v1/stats", headers=ctx_headers())
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"]["code"], "UPSTREAM_UNAVAILABLE")

    async def test_stats_workspace_guard_403(self):
        response = await acall(self.app, "GET", "/internal/v1/stats", headers=ctx_headers(),
                               params={"workspace_id": "ws_019b0000-0000-7000-8000-0000000000ff"})
        self.assertEqual(response.status_code, 403)
