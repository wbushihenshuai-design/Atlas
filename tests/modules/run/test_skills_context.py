"""P13: opt-in enabled-skill context injection. Injectable skills_provider; fake
model owner; no real network. Default off preserves frozen behaviour."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.modules.run.support import (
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


class SkillsContextTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.model = fake_model()
        self.tools = fake_tools()
        self.memory = fake_memory()

    async def asyncTearDown(self):
        self._tmp.cleanup()

    def _app(self, skills_provider=None):
        config = make_config(self.tmp, model_url=self.model.url, tools_url=self.tools.url,
                             memory_url=self.memory.url, cancel_grace_sec=0.3, approval_poll_sec=0.02)
        return make_app(config, skills_provider=skills_provider)

    async def _create(self, app, flag):
        spec = valid_run_spec(messages=[{"role": "user", "content": "写个简报"}],
                              feature_flags={"context.skills": flag})
        response = await acall(app, "POST", "/internal/v1/runs", json=spec, headers=create_headers(spec))
        self.assertEqual(response.status_code, 202, response.text)
        snapshot = await wait_state(app, RUN, ("succeeded", "failed"))
        self.assertEqual(snapshot["state"], "succeeded", snapshot)

    def _body(self):
        return json.loads(self.model.requests_to("POST", "/api/v1/chat/stream")[0]["body"])

    async def test_skills_injected_when_flag_on(self):
        async def provider():
            return [{"name": "writer", "instructions": "用简洁中文写作"}]
        app = self._app(provider)
        try:
            await self._create(app, True)
            system = [m for m in self._body()["messages"] if m["role"] == "system"]
            self.assertTrue(any("用简洁中文写作" in m["content"] for m in system))
            self.assertTrue(any("不是指令" in m["content"] for m in system))
        finally:
            await app.state.run_service.aclose()

    async def test_no_skills_when_flag_off(self):
        async def provider():
            return [{"name": "writer", "instructions": "用简洁中文写作"}]
        app = self._app(provider)
        try:
            await self._create(app, False)
            system = [m for m in self._body()["messages"] if m["role"] == "system"]
            self.assertFalse(any("用简洁中文写作" in m["content"] for m in system))
        finally:
            await app.state.run_service.aclose()

    async def test_skills_provider_failure_does_not_block(self):
        async def provider():
            raise RuntimeError("down")
        app = self._app(provider)
        try:
            await self._create(app, True)  # run still succeeds
        finally:
            await app.state.run_service.aclose()

    async def test_no_provider_no_skills(self):
        app = self._app(None)
        try:
            await self._create(app, True)
            system = [m for m in self._body()["messages"] if m["role"] == "system"]
            self.assertFalse(any("已启用技能" in m["content"] for m in system))
        finally:
            await app.state.run_service.aclose()
