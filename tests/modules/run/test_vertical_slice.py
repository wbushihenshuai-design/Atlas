"""Single-machine vertical slice (Wave 1): task -> run -> model -> REAL web tool
-> durable persistence -> restart readback.

The tools owner is the REAL deploy/compose tools+artifacts+web app served
in-process through the run harness's virtual-port ASGI routing; only the model
and the outbound web HTTP are faked. Proves the new SSRF-safe web owner works
through the full run->tools path and that the result survives a simulated
restart (fresh repository on the same SQLite file). No real sockets/network.
"""
from __future__ import annotations

import os
import tempfile
import types
import unittest
from pathlib import Path

import httpx

from tests.modules.run.support import (
    CALL,
    FAKE_REGISTRY,
    RUN,
    SESSION,
    acall,
    create_headers,
    ctx_headers,
    fake_memory,
    fake_model,
    make_app,
    make_config,
    next_virtual_port,
    valid_run_spec,
    wait_event,
    wait_state,
)

_PAGE = ("<html><head><title>Example Domain</title></head>"
         "<body><p>Example body content.</p></body></html>")


class VerticalSliceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        # Composition secrets (synthetic, test-only) + isolated artifact root.
        os.environ["ATLAS_ARTIFACTS_PREVIEW_SECRET"] = "0" * 64
        os.environ["ATLAS_ARTIFACTS_DOWNLOAD_SECRET"] = "1" * 64
        os.environ["ATLAS_ARTIFACTS_STORAGE_ROOT"] = str(self.tmp / "artifacts")

        from deploy.compose.tools_artifacts_app import create_apps
        self.tools_app, self.artifacts_app = create_apps()
        # Deterministic outbound web: pin DNS + MockTransport on the real owner.
        web = self.tools_app.state.web_service
        web._resolver = lambda host: ["93.184.216.34"]
        web._client = httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, html=_PAGE)),
            follow_redirects=False, trust_env=False)

        # Route the run's tools_url to the REAL tools app via a virtual port.
        port = next_virtual_port()
        FAKE_REGISTRY[port] = types.SimpleNamespace(asgi_app=self.tools_app)
        tools_url = f"http://127.0.0.1:{port}"

        self.model = fake_model(rounds=[
            [{"type": "tool_call_start", "index": 0, "id": CALL, "name": "fetch_url"},
             {"type": "tool_call_delta", "index": 0, "arguments": '{"url":"https://example.com/"}'},
             {"type": "finish", "reason": "tool_calls"}],
            [{"type": "delta", "text": "已抓取，标题是 Example Domain。"},
             {"type": "finish", "reason": "stop"}],
        ])
        self.memory = fake_memory()
        self.config = make_config(self.tmp, model_url=self.model.url, tools_url=tools_url,
                                  memory_url=self.memory.url, cancel_grace_sec=0.3,
                                  approval_poll_sec=0.02)
        self.app = make_app(self.config)

    async def asyncTearDown(self):
        await self.app.state.run_service.aclose()
        self._tmp.cleanup()

    async def test_slice_fetch_persist_and_restart_readback(self):
        spec = valid_run_spec(
            messages=[{"role": "user", "content": "抓取 example.com 并告诉我标题"}],
            tool_policy={"allowed_tools": ["fetch_url"], "approval_policy": "default"},
            principal={"principal_id": "usr_019b0000-0000-7000-8000-000000000005",
                       "kind": "user",
                       "scopes": ["run:write", "run:read", "tools:execute", "web:read"]},
        )
        created = await acall(self.app, "POST", "/internal/v1/runs", json=spec,
                              headers=create_headers(spec, **{
                                  "X-Scopes": "run:write,run:read,tools:execute,web:read"}))
        self.assertEqual(created.status_code, 202, created.text)

        snapshot = await wait_state(self.app, RUN, ("succeeded", "failed"))
        self.assertEqual(snapshot["state"], "succeeded", snapshot)
        self.assertIn("Example Domain", snapshot["output"]["content"])

        # The real web tool actually executed through run->tools (durable events).
        events = await wait_event(self.app, RUN, "run.tool.result")
        kinds = [e["type"] for e in events]
        self.assertIn("run.tool.call", kinds)
        self.assertIn("run.succeeded", kinds)

        # Session projection holds user + tool + assistant turns.
        messages = (await acall(self.app, "GET", f"/internal/v1/sessions/{SESSION}/messages",
                                headers=ctx_headers())).json()
        roles = [m["role"] for m in messages]
        self.assertIn("user", roles)
        self.assertIn("tool", roles)
        self.assertIn("assistant", roles)
        tool_text = " ".join(m.get("content") or "" for m in messages if m["role"] == "tool")
        self.assertIn("Example body content.", tool_text)

        # Simulated restart: a fresh repository on the same SQLite file reads back.
        from services.run.repository import RunRepository
        reopened = RunRepository(self.config.db_path)
        persisted = reopened.get_run(RUN)
        self.assertIsNotNone(persisted)
        self.assertEqual(persisted["state"], "succeeded")
        history = reopened.store.history(SESSION)
        self.assertTrue(any(m["role"] == "tool" and "Example body content." in (m.get("content") or "")
                            for m in history))
        self.assertTrue(any(m["role"] == "assistant" for m in history))
