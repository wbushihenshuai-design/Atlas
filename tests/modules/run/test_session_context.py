"""P01: opt-in session-history context reconstruction (additive, default off).

``context.session_history=true`` rebuilds the model context from the session
store so multi-turn continuity survives across runs/restarts; the caller sends
only the new turn (+ optional system). With the flag absent/false the frozen
behaviour (exactly RunSpec.messages) is preserved. Fake model records bodies.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.modules.run.support import (
    CHILD2,
    RUN,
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


class SessionContextTests(unittest.IsolatedAsyncioTestCase):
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

    async def _run(self, run_id, content, flag, system=None):
        messages = ([{"role": "system", "content": system}] if system else [])
        messages.append({"role": "user", "content": content})
        spec = valid_run_spec(run_id=run_id, idempotency_key=f"key-{run_id}",
                              messages=messages,
                              feature_flags={"context.session_history": flag})
        response = await acall(self.app, "POST", "/internal/v1/runs", json=spec,
                               headers=create_headers(spec))
        self.assertEqual(response.status_code, 202, response.text)
        snapshot = await wait_state(self.app, run_id, ("succeeded", "failed"))
        self.assertEqual(snapshot["state"], "succeeded", snapshot)

    def _model_bodies(self):
        return [json.loads(r["body"])
                for r in self.model.requests_to("POST", "/api/v1/chat/stream")]

    async def test_flag_on_rebuilds_cross_run_history(self):
        await self._run(RUN, "第一轮问题", True)
        await self._run(CHILD2, "第二轮问题", True)
        second = self._model_bodies()[1]["messages"]
        pairs = [(m["role"], m["content"]) for m in second]
        self.assertIn(("user", "第一轮问题"), pairs)
        self.assertIn(("assistant", "你好"), pairs)
        self.assertEqual(pairs[-1], ("user", "第二轮问题"))

    async def test_flag_off_keeps_frozen_spec_messages(self):
        await self._run(RUN, "第一轮问题", False)
        await self._run(CHILD2, "第二轮问题", False)
        second = self._model_bodies()[1]["messages"]
        self.assertEqual([(m["role"], m["content"]) for m in second],
                         [("user", "第二轮问题")])

    async def test_flag_on_prepends_system_prompt(self):
        await self._run(RUN, "第一轮问题", True)
        await self._run(CHILD2, "第二轮问题", True, system="你是助手")
        second = self._model_bodies()[1]["messages"]
        self.assertEqual(second[0]["role"], "system")
        self.assertEqual(second[0]["content"], "你是助手")
        self.assertEqual(second[-1]["content"], "第二轮问题")
        self.assertTrue(any(m["role"] == "assistant" for m in second))
