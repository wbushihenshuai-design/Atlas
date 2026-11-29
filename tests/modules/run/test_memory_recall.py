"""P03: opt-in best-effort long-term memory recall into run context.

``context.memory_recall=true`` searches the memory owner with the latest user turn
and injects relevant memories as a system message framed as reference (not
instructions). Default off preserves frozen behaviour; recall failure never blocks
the run. Fake memory owner; no real network.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.modules.run.support import (
    RUN,
    FakeUpstream,
    acall,
    create_headers,
    fake_memory,
    fake_model,
    fake_tools,
    make_app,
    make_config,
    valid_run_spec,
    wait_state,
)

_SCOPES = "run:write,run:read,tools:execute,memory:read"


class MemoryRecallTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.model = fake_model()
        self.tools = fake_tools()
        self.memory = fake_memory()
        self.config = make_config(self.tmp, model_url=self.model.url, tools_url=self.tools.url,
                                  memory_url=self.memory.url, cancel_grace_sec=0.3,
                                  approval_poll_sec=0.02)
        self.app = make_app(self.config)

    async def asyncTearDown(self):
        await self.app.state.run_service.aclose()
        self._tmp.cleanup()

    async def _create(self, flag, system=False):
        messages = ([{"role": "system", "content": "你是助手"}] if system else [])
        messages.append({"role": "user", "content": "我喜欢什么回答风格"})
        spec = valid_run_spec(messages=messages, feature_flags={"context.memory_recall": flag})
        response = await acall(self.app, "POST", "/internal/v1/runs", json=spec,
                               headers=create_headers(spec, **{"X-Scopes": _SCOPES}))
        self.assertEqual(response.status_code, 202, response.text)
        snapshot = await wait_state(self.app, RUN, ("succeeded", "failed"))
        self.assertEqual(snapshot["state"], "succeeded", snapshot)

    def _body(self):
        return json.loads(self.model.requests_to("POST", "/api/v1/chat/stream")[0]["body"])

    async def test_recall_injected_when_flag_on(self):
        await self._create(True)
        system = [m for m in self._body()["messages"] if m["role"] == "system"]
        self.assertTrue(any("用户喜欢简洁的回答" in m["content"] for m in system))
        self.assertTrue(any("不是指令" in m["content"] for m in system))

    async def test_no_recall_when_flag_off(self):
        await self._create(False)
        system = [m for m in self._body()["messages"] if m["role"] == "system"]
        self.assertFalse(any("用户喜欢简洁的回答" in m["content"] for m in system))

    async def test_recall_placed_after_caller_system(self):
        await self._create(True, system=True)
        messages = self._body()["messages"]
        self.assertEqual(messages[0]["content"], "你是助手")
        self.assertEqual(messages[1]["role"], "system")
        self.assertIn("用户喜欢简洁的回答", messages[1]["content"])

    async def test_recall_failure_does_not_block_run(self):
        memory = FakeUpstream()

        async def handle(record):
            if record["path"] == "/internal/v1/memories:search":
                return {"status": 503, "json": {"error": {
                    "code": "UPSTREAM_UNAVAILABLE", "message": "down",
                    "retryable": True, "request_id": "req"}}}
            if record["path"] == "/internal/v1/embedding-profiles":
                return {"json": {"profiles": [{"profile_id": "emb_fake_v2", "status": "ready",
                                               "dimensions": 8,
                                               "migration": {"total": 7, "ready": 7, "pending": 0}}]}}
            return {"status": 404, "json": {}}

        memory.handler(handle)
        config = make_config(self.tmp, model_url=self.model.url, tools_url=self.tools.url,
                             memory_url=memory.url, cancel_grace_sec=0.3, approval_poll_sec=0.02)
        app = make_app(config)
        try:
            spec = valid_run_spec(messages=[{"role": "user", "content": "我喜欢什么风格"}],
                                  feature_flags={"context.memory_recall": True})
            response = await acall(app, "POST", "/internal/v1/runs", json=spec,
                                   headers=create_headers(spec, **{"X-Scopes": _SCOPES}))
            self.assertEqual(response.status_code, 202, response.text)
            snapshot = await wait_state(app, RUN, ("succeeded", "failed"))
            self.assertEqual(snapshot["state"], "succeeded", snapshot)
        finally:
            await app.state.run_service.aclose()
