"""Executor-level approval ring regression (real RunRegistry terminal path).

Reproduces the live E2E probe (approval-ring-success-20261122-101351):
run_shell-style tool → approval_required → waiting_approval → :approve(usr_)
→ 10-key projection with approved_by/approved_at → automatic retry with the
ApprovalRef (same call_id / stable key) → model final answer → **succeeded**.

Bug pinned here: execution.py `_wait_approval` finally block called the async
RunRegistry.transition without await → registry stuck WAITING_APPROVAL →
orchestrator's WAITING_APPROVAL→SUCCEEDED raised ValueError → terminal failed
INTERNAL "run failed (ValueError)" although the tool retry and the final answer
had succeeded. The client-level poll/retry test (test_clients) never drove this
path; these tests do, against the real registry.
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import httpx

from services.run.registry import RunState
from tests.modules.run.support import (
    APR,
    RUN,
    USR,
    acall,
    ctx_headers,
    create_headers,
    fake_memory,
    fake_model,
    fake_tools,
    make_app,
    make_config,
    valid_run_spec,
    wait_event,
    wait_state,
)

TOOL_ROUND = [
    {"type": "tool_call_start", "index": 0, "id": "call_upstream_approval", "name": "read_file"},
    {"type": "tool_call_delta", "index": 0, "arguments": '{"path": "approval-ring-ok.txt"}'},
    {"type": "finish", "reason": "tool_calls"},
]
FINAL_ROUND = [
    {"type": "delta", "text": "审批通过，工具执行成功：approval-ring-ok"},
    {"type": "usage", "usage": {"prompt_tokens": 30, "completion_tokens": 9}},
    {"type": "finish", "reason": "stop"},
]


class ApprovalRingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.model = fake_model(rounds=[TOOL_ROUND, FINAL_ROUND])
        self.tools = fake_tools(approval=True)
        self.memory = fake_memory()
        self.config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            approval_poll_sec=0.02, cancel_grace_sec=0.3,
        )
        self.app = make_app(self.config)
        self.service = self.app.state.run_service

    async def asyncTearDown(self):
        await self.service.aclose()
        self._tmp.cleanup()

    async def create(self, **overrides):
        spec = valid_run_spec(**overrides)
        response = await acall(self.app, "POST", "/internal/v1/runs", json=spec,
                               headers=create_headers(spec))
        self.assertEqual(response.status_code, 202, response.text)
        return spec

    async def approve(self, approval_id=APR, principal=USR, target=None):
        transport = httpx.ASGITransport(app=(target or self.tools).asgi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://tools", trust_env=False) as client:
            return await client.post(f"/api/v1/tool-approvals/{approval_id}:approve",
                                     json={}, headers={"X-Principal-ID": principal, "X-Request-ID": "req_019b0000-0000-7000-8000-000000000001"})

    async def deny(self, approval_id=APR, target=None):
        transport = httpx.ASGITransport(app=(target or self.tools).asgi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://tools", trust_env=False) as client:
            return await client.post(f"/api/v1/tool-approvals/{approval_id}:deny", json={},
                                     headers={"X-Principal-ID": USR})

    async def test_approve_retry_succeeds_terminal_and_registry_not_stuck(self):
        await self.create()
        # The ring reaches waiting_approval on the REAL registry.
        await wait_event(self.app, RUN, "run.approval.required")
        await wait_state(self.app, RUN, ("waiting_approval",))
        record = self.service.registry.get(RUN)
        self.assertEqual(record.state, RunState.WAITING_APPROVAL)
        self.assertEqual(self.service.repository.get_run(RUN)["state"], "waiting_approval")
        events = self.service.outbox.replay(RUN)
        required = next(e for e in events if e["type"] == "run.approval.required")
        self.assertEqual(required["payload"]["approval_id"], APR)
        self.assertEqual(required["payload"]["name"], "read_file")

        # The user approves through the tools owner; projection carries 10 keys.
        response = await self.approve()
        self.assertEqual(response.status_code, 200)
        projection = response.json()
        self.assertEqual(projection["approved_by"], USR)
        status_transport = httpx.ASGITransport(app=self.tools.asgi_app)
        async with httpx.AsyncClient(transport=status_transport, base_url="http://tools", trust_env=False) as client:
            projection = (await client.get(f"/api/v1/tool-approvals/{APR}")).json()
        self.assertEqual(set(projection.keys()), {
            "approval_id", "workspace_id", "action_sha256", "tool", "arguments",
            "status", "created_at", "expires_at", "approved_by", "approved_at",
        })

        # Automatic retry → final answer → SUCCEEDED terminal (the bug turned
        # this into failed INTERNAL "run failed (ValueError)").
        snapshot = await wait_state(self.app, RUN, ("succeeded", "failed"))
        self.assertEqual(snapshot["state"], "succeeded", json.dumps(snapshot.get("error"), ensure_ascii=False))
        self.assertIsNone(snapshot["error"])
        self.assertEqual(snapshot["output"]["content"], "审批通过，工具执行成功：approval-ring-ok")
        self.assertEqual(snapshot["tool_calls"], 1)
        # The real registry reached the terminal too (not stuck WAITING_APPROVAL).
        self.assertEqual(self.service.registry.get(RUN).state, RunState.SUCCEEDED)
        self.assertEqual(self.service.repository.get_run(RUN)["state"], "succeeded")

        # Exactly two executes: approval_required probe + one retry with the ref
        # (same call_id, stable run_id:call_id key) — single consumption.
        executes = self.tools.requests_to("POST", "/internal/v1/tools:execute")
        self.assertEqual(len(executes), 2)
        first, second = json.loads(executes[0]["body"]), json.loads(executes[1]["body"])
        self.assertIsNone(first["approval_ref"])
        self.assertEqual(second["call_id"], first["call_id"])
        self.assertEqual(second["idempotency_key"], first["idempotency_key"])
        ref = second["approval_ref"]
        self.assertEqual(ref["approved_by"], USR)
        self.assertIsNotNone(ref["approved_at"])
        self.assertEqual(ref["approval_id"], APR)
        # The tool result event is succeeded and the terminal is the last event.
        events = self.service.outbox.replay(RUN)
        tool_result = next(e for e in events if e["type"] == "run.tool.result")
        self.assertEqual(tool_result["payload"]["status"], "succeeded")
        self.assertEqual(events[-1]["type"], "run.succeeded")
        # The approval was consumed once: a replay with the same ref is invalid.
        self.assertEqual(self.tools.approvals[APR]["status"], "consumed")

    async def test_denied_approval_fails_with_approval_invalid(self):
        await self.create()
        await wait_state(self.app, RUN, ("waiting_approval",))
        await self.deny()
        snapshot = await wait_state(self.app, RUN, ("failed",))
        self.assertEqual(snapshot["error"]["code"], "APPROVAL_INVALID")
        self.assertIn("denied", snapshot["error"]["message"])
        self.assertEqual(self.service.registry.get(RUN).state, RunState.FAILED)
        # No retry execute happened after the denial.
        self.assertEqual(len(self.tools.requests_to("POST", "/internal/v1/tools:execute")), 1)

    async def test_reject_required_policy_fails_without_waiting(self):
        spec = valid_run_spec()
        spec["tool_policy"]["approval_policy"] = "reject_required"
        response = await acall(self.app, "POST", "/internal/v1/runs", json=spec,
                               headers=create_headers(spec))
        self.assertEqual(response.status_code, 202)
        snapshot = await wait_state(self.app, RUN, ("failed",))
        self.assertEqual(snapshot["error"]["code"], "APPROVAL_INVALID")
        self.assertIn("reject_required", snapshot["error"]["message"])
        self.assertNotEqual(self.service.repository.get_run(RUN)["state"], "waiting_approval")
        self.assertEqual(len(self.tools.requests_to("POST", "/internal/v1/tools:execute")), 1)

    async def test_cancel_while_waiting_approval_is_legal(self):
        await self.create()
        await wait_state(self.app, RUN, ("waiting_approval",))
        response = await acall(self.app, "POST", f"/internal/v1/runs/{RUN}/cancel",
                               json={"reason": "不等审批了"}, headers=ctx_headers())
        self.assertEqual(response.status_code, 200)
        snapshot = await wait_state(self.app, RUN, ("cancelled",))
        self.assertEqual(snapshot["state"], "cancelled")
        self.assertEqual(self.service.registry.get(RUN).state, RunState.CANCELLED)

    async def test_projection_without_approver_never_forges_ref(self):
        # Pre-c23d10b projection shape: approved but no approved_by/approved_at.
        await self.service.aclose()  # stop the first app's polling worker cleanly
        tools = fake_tools(approval=True, full_projection=False)
        self.app = make_app(make_config(
            self.tmp, model_url=self.model.url, tools_url=tools.url, memory_url=self.memory.url,
            approval_poll_sec=0.02, cancel_grace_sec=0.3, db_path=str(self.tmp / "run2.db"),
        ))
        self.service = self.app.state.run_service
        await self.create()
        await wait_state(self.app, RUN, ("waiting_approval",))
        transport = httpx.ASGITransport(app=tools.asgi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://tools", trust_env=False) as client:
            await client.post(f"/api/v1/tool-approvals/{APR}:approve", json={},
                              headers={"X-Principal-ID": USR})
        # The executor keeps waiting (no forged ApprovalRef, no retry execute).
        await asyncio.sleep(0.2)
        self.assertEqual(self.service.repository.get_run(RUN)["state"], "waiting_approval")
        self.assertEqual(len(tools.requests_to("POST", "/internal/v1/tools:execute")), 1)
        # Cancel ends the run cleanly from waiting_approval.
        response = await acall(self.app, "POST", f"/internal/v1/runs/{RUN}/cancel",
                               json={"reason": "投影缺审批人"}, headers=ctx_headers())
        self.assertEqual(response.status_code, 200)
        await wait_state(self.app, RUN, ("cancelled",))

    async def test_second_run_tool_round_after_approval_ring(self):
        # Two sequential approval-gated tool calls in one run: the registry must
        # return to RUNNING after each ring so the next WAITING_APPROVAL and the
        # final SUCCEEDED transitions stay legal.
        model = fake_model(rounds=[TOOL_ROUND, TOOL_ROUND, FINAL_ROUND])
        tools = fake_tools(approval=True)
        self.app = make_app(make_config(
            self.tmp, model_url=model.url, tools_url=tools.url, memory_url=self.memory.url,
            approval_poll_sec=0.02,
        ))
        self.service = self.app.state.run_service
        spec = valid_run_spec()
        spec["budget"]["max_tool_calls"] = 4
        await acall(self.app, "POST", "/internal/v1/runs", json=spec, headers=create_headers(spec))
        await wait_state(self.app, RUN, ("waiting_approval",))
        await self.approve(target=tools)
        # Wait until the SECOND approval.required is issued (ring 2), then approve.
        deadline = asyncio.get_event_loop().time() + 15
        while asyncio.get_event_loop().time() < deadline:
            required = [e for e in self.service.outbox.replay(RUN) if e["type"] == "run.approval.required"]
            if len(required) >= 2:
                break
            await asyncio.sleep(0.02)
        self.assertGreaterEqual(len(required), 2)
        await wait_state(self.app, RUN, ("waiting_approval",))
        self.assertEqual(self.service.registry.get(RUN).state, RunState.WAITING_APPROVAL)
        await self.approve(target=tools)
        snapshot = await wait_state(self.app, RUN, ("succeeded", "failed"))
        self.assertEqual(snapshot["state"], "succeeded", json.dumps(snapshot.get("error"), ensure_ascii=False))
        self.assertEqual(snapshot["tool_calls"], 2)
        self.assertEqual(self.service.registry.get(RUN).state, RunState.SUCCEEDED)
