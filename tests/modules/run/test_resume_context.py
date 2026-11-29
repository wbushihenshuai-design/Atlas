"""P01 checkpoint fidelity: resume re-prepends the system prompt in session-history
mode (the checkpoint stores session history without system). Default mode is
unchanged. Direct _resume_messages unit test; no model/network.
"""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from services.run.context import RequestContext
from services.run.execution import RunExecution
from tests.modules.run.support import (
    REQ,
    RUN,
    SESSION,
    USR,
    WS,
    make_app,
    make_config,
    valid_run_spec,
)


class ResumeContextTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.app = make_app(make_config(self.tmp))
        self.service = self.app.state.run_service

    async def asyncTearDown(self):
        await self.service.aclose()
        self._tmp.cleanup()

    def _execution(self, spec):
        repo = self.service.repository
        repo.store.ensure_session(SESSION)
        repo.store.add_message(SESSION, "user", "问题")
        repo.save_checkpoint(RUN, 1, 1, repo.store.history(SESSION), None)
        ctx = RequestContext(request_id=REQ, workspace_id=WS, principal_id=USR,
                             scopes=["run:write", "run:read"])
        return RunExecution(spec=spec, ctx=ctx, attempt=1,
                            deadline_at="2030-01-01T00:00:00Z", created_ts=time.time())

    async def test_resume_prepends_system_in_session_history_mode(self):
        spec = valid_run_spec(feature_flags={"context.session_history": True},
                              messages=[{"role": "system", "content": "你是助手"},
                                        {"role": "user", "content": "问题"}])
        messages = await self.service._resume_messages(self._execution(spec), 2)
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[0]["content"], "你是助手")
        self.assertEqual(messages[-1]["content"], "问题")

    async def test_resume_default_mode_unchanged(self):
        spec = valid_run_spec(messages=[{"role": "system", "content": "你是助手"},
                                        {"role": "user", "content": "问题"}])
        messages = await self.service._resume_messages(self._execution(spec), 2)
        # Default (frozen) mode: checkpoint messages only, no system re-prepend.
        self.assertEqual(messages[0]["role"], "user")
        self.assertEqual(messages[-1]["content"], "问题")
