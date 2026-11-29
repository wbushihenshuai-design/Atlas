"""Outbound client discipline: trust_env=False, shared SSL ctx, deadlines, errors.

INTEGRATION-NOTES #15: Windows system proxies (Clash) must never reroute
loopback service calls; per-client default SSL init costs ~1.1s on Windows.
"""
from __future__ import annotations

import os
import ssl
import unittest
from datetime import datetime, timedelta, timezone

import httpx

from services.run.clients import (
    SSL_CONTEXT,
    MemoryClient,
    ModelClient,
    ToolsClient,
    TransportFailure,
    build_transport,
    effective_deadline,
    parse_deadline,
    remaining_seconds,
    transport_failure_error,
)
from services.run.errors import RunError
from tests.modules.run.support import (
    REQ,
    RUN,
    WS,
    closed_port_url,
    fake_memory,
    fake_model,
    fake_tools,
)


class TransportDisciplineTests(unittest.TestCase):
    def test_shared_ssl_context_is_default_context(self):
        self.assertIsInstance(SSL_CONTEXT, ssl.SSLContext)
        transport = build_transport(None, "http://127.0.0.1:18799")
        # httpx 0.28 keeps the context on the underlying httpcore pool.
        pool_ssl = getattr(getattr(transport, "_pool", None), "_ssl_context", None)
        self.assertIs(pool_ssl, SSL_CONTEXT)

    def test_transport_factory_hook_wins(self):
        sentinel = httpx.ASGITransport(app=None)
        self.assertIs(build_transport(lambda url: sentinel, "http://x"), sentinel)
        self.assertIsInstance(build_transport(lambda url: None, "http://x"), httpx.AsyncHTTPTransport)

    def test_effective_deadline_takes_earlier_of_caller_and_configured(self):
        soon = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat().replace("+00:00", "Z")
        result = effective_deadline(soon, 30_000)
        # Wire format truncates to milliseconds; compare within that precision.
        self.assertLess(abs((parse_deadline(result) - parse_deadline(soon)).total_seconds()), 0.001)
        far = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        result = effective_deadline(far, 1000)
        remaining = remaining_seconds(result)
        self.assertLessEqual(remaining, 1.5)
        self.assertGreater(remaining, 0)

    def test_effective_deadline_without_caller(self):
        result = effective_deadline(None, 5000)
        remaining = remaining_seconds(result)
        self.assertGreater(remaining, 4)
        self.assertLessEqual(remaining, 5.5)

    def test_transport_failure_mapping(self):
        self.assertEqual(transport_failure_error(TransportFailure("timeout", "x")).code, "UPSTREAM_TIMEOUT")
        self.assertEqual(transport_failure_error(TransportFailure("unavailable", "x")).code, "UPSTREAM_UNAVAILABLE")


class TrustEnvTests(unittest.IsolatedAsyncioTestCase):
    async def test_system_proxy_env_is_ignored_real_tcp(self):
        # A bogus system proxy would black-hole loopback calls if trust_env
        # were True (the Windows Clash pathology). Real TCP fake proves it.
        tools = fake_tools().start_real()
        old = {k: os.environ.get(k) for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy")}
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"
        os.environ["HTTPS_PROXY"] = "http://127.0.0.1:1"
        os.environ["ALL_PROXY"] = "http://127.0.0.1:1"
        try:
            client = ToolsClient(tools.url, timeout_ms=5000)
            specs = await client.list_tools({"X-Request-ID": REQ}, request_id=REQ)
            self.assertEqual(specs[0]["name"], "read_file")
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            tools.stop_real()

    async def test_unreachable_upstream_maps_to_retryable_envelope(self):
        client = ToolsClient(closed_port_url(), timeout_ms=1500)
        with self.assertRaises(TransportFailure) as caught:
            await client.list_tools({"X-Request-ID": REQ})
        # Windows may surface an unbound loopback port as a connect timeout
        # rather than an instant refusal; both are retryable upstream failures.
        self.assertIn(caught.exception.kind, ("unavailable", "timeout"))
        error = transport_failure_error(caught.exception)
        self.assertIn(error.status_code, (503, 504))
        self.assertTrue(error.retryable)


class ToolsClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tools_fake = fake_tools()
        self.client = ToolsClient(self.tools_fake.url, timeout_ms=5000,
                                  transport_factory=lambda url: httpx.ASGITransport(app=self.tools_fake.asgi_app))

    async def test_execute_success_and_context_headers(self):
        from tests.modules.run.support import CALL, USR

        call = {
            "call_id": CALL, "request_id": REQ, "run_id": RUN, "workspace_id": WS,
            "principal": {"principal_id": USR, "kind": "user", "scopes": ["tools:execute"]},
            "tool": {"name": "read_file", "version": "1.0.0"}, "arguments": {"path": "a.txt"},
            "idempotency_key": f"{RUN}:{CALL}", "deadline_at": "2030-01-01T00:00:00Z",
            "timeout_ms": 10000, "attempt": 1, "approval_ref": None,
        }
        headers = {"X-Request-ID": REQ, "X-Workspace-ID": WS, "X-Principal-ID": USR, "X-Run-ID": RUN}
        result = await self.client.execute(call, headers, request_id=REQ)
        self.assertEqual(result["status"], "succeeded")
        recorded = self.tools_fake.requests_to("POST", "/internal/v1/tools:execute")[0]
        self.assertEqual(recorded["headers"]["x-run-id"], RUN)
        self.assertEqual(recorded["headers"]["x-workspace-id"], WS)

    async def test_upstream_error_envelope_preserved(self):
        async def failing(record):
            return {"status": 422, "json": {"error": {
                "code": "APPROVAL_INVALID", "message": "approval is expired, reused, or bound to a different action",
                "retryable": False, "request_id": REQ}}}

        self.tools_fake.handler(failing)
        with self.assertRaises(RunError) as caught:
            await self.client.execute({"call_id": "call_x"}, {}, request_id=REQ)
        self.assertEqual(caught.exception.code, "APPROVAL_INVALID")
        self.assertEqual(caught.exception.status_code, 422)
        self.assertFalse(caught.exception.retryable)

    async def test_non_envelope_5xx_normalizes_to_503(self):
        async def failing(record):
            return {"status": 500, "body": b"internal stack trace /secret/path"}

        self.tools_fake.handler(failing)
        with self.assertRaises(RunError) as caught:
            await self.client.list_tools({}, request_id=REQ)
        self.assertEqual(caught.exception.status_code, 503)
        self.assertEqual(caught.exception.code, "UPSTREAM_UNAVAILABLE")
        self.assertNotIn("secret", caught.exception.message)

    async def test_approval_lifecycle_poll_and_retry(self):
        from tests.modules.run.support import APR, CALL, USR

        tools = fake_tools(approval=True)
        client = ToolsClient(tools.url, timeout_ms=5000,
                             transport_factory=lambda url: httpx.ASGITransport(app=tools.asgi_app))
        call = {
            "call_id": CALL, "request_id": REQ, "run_id": RUN, "workspace_id": WS,
            "principal": {"principal_id": USR, "kind": "user", "scopes": ["tools:execute"]},
            "tool": {"name": "read_file", "version": "1.0.0"}, "arguments": {},
            "idempotency_key": f"{RUN}:{CALL}", "deadline_at": "2030-01-01T00:00:00Z",
            "timeout_ms": 10000, "attempt": 1, "approval_ref": None,
        }
        headers = {"X-Request-ID": REQ, "X-Principal-ID": USR}
        pending = await client.execute(call, headers, request_id=REQ)
        self.assertEqual(pending["status"], "approval_required")
        approval_id = pending["error"]["details"]["approval_id"]
        status = await client.approval_status(approval_id, headers, request_id=REQ)
        self.assertEqual(status["status"], "pending")
        # The user approves through the tools owner (gateway path).
        approve = await client.json_request(
            "POST", f"/api/v1/tool-approvals/{approval_id}:approve",
            headers={**headers, "X-Principal-ID": USR}, json_body={}, request_id=REQ,
        )
        self.assertEqual(approve["approved_by"], USR)
        status = await client.approval_status(approval_id, headers, request_id=REQ)
        self.assertEqual(status["status"], "approved")
        self.assertEqual(status["approved_by"], USR)
        self.assertIsNotNone(status["approved_at"])
        ref = {k: status[k] for k in ("approval_id", "workspace_id", "action_sha256",
                                      "approved_by", "approved_at", "expires_at")}
        result = await client.execute({**call, "approval_ref": ref}, headers, request_id=REQ)
        self.assertEqual(result["status"], "succeeded")


class ModelClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_catalog_both_shapes(self):
        model = fake_model()
        client = ModelClient(model.url, transport_factory=lambda url: httpx.ASGITransport(app=model.asgi_app))
        m1 = await client.catalog({}, request_id=REQ)
        self.assertEqual(m1, [{"name": "fake-chat"}])
        contract_client = ModelClient(model.url, catalog_path="/internal/v1/models",
                                      transport_factory=lambda url: httpx.ASGITransport(app=model.asgi_app))
        contract = await contract_client.catalog({}, request_id=REQ)
        self.assertEqual(contract[0]["name"], "fake-chat")

    async def test_contract_mode_normalizes_tool_call_deltas(self):
        model = fake_model(contract=True, rounds=[[
            {"type": "tool_call_start", "index": 0, "id": "call_1", "name": "read_file"},
            {"type": "tool_call_delta", "index": 0, "arguments": '{"path":'},
            {"type": "tool_call_delta", "index": 0, "arguments": '"a.txt"}'},
            {"type": "finish", "reason": "tool_calls"},
        ]])
        client = ModelClient(model.url, generate_path="/internal/v1/model:generate",
                             transport_factory=lambda url: httpx.ASGITransport(app=model.asgi_app))
        from services.run.clients import ModelProviderConfig

        events = []
        async for event in client.stream_with_failover(
            [ModelProviderConfig("p", model.url, "fake-chat")],
            [{"role": "user", "content": "读"}], [],
            headers={}, attempt=1, deadline_at="2030-01-01T00:00:00Z", request_id=REQ, run_id=RUN,
        ):
            events.append(event)
        kinds = [e["type"] for e in events]
        self.assertEqual(kinds, ["tool_call_start", "tool_call_delta", "tool_call_delta", "finish"])
        self.assertEqual(events[1]["arguments"] + events[2]["arguments"], '{"path":"a.txt"}')

    async def test_m1_mode_contracts_messages_to_openai_shape(self):
        model = fake_model()
        client = ModelClient(model.url, transport_factory=lambda url: httpx.ASGITransport(app=model.asgi_app))
        from services.run.clients import ModelProviderConfig

        messages = [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call_1", "name": "read_file", "arguments_json": "{}"}]},
            {"role": "tool", "tool_call_id": "call_1", "name": "read_file", "content": "ok"},
        ]
        async for _ in client.stream_with_failover(
            [ModelProviderConfig("p", model.url, "fake-chat")], messages,
            [{"name": "read_file", "description": "d", "input_schema": {"type": "object"}}],
            headers={}, attempt=1, deadline_at="2030-01-01T00:00:00Z", request_id=REQ, run_id=RUN,
        ):
            pass
        import json

        body = json.loads(model.requests_to("POST", "/api/v1/chat/stream")[0]["body"])
        self.assertEqual(body["messages"][0]["tool_calls"][0]["function"]["arguments"], "{}")
        self.assertEqual(body["messages"][0]["tool_calls"][0]["type"], "function")
        self.assertNotIn("reasoning_content", body["messages"][0])
        self.assertEqual(body["tools"][0]["function"]["parameters"], {"type": "object"})


class MemoryClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_count_from_profiles_projection(self):
        memory = fake_memory(total=11)
        client = MemoryClient(memory.url, transport_factory=lambda url: httpx.ASGITransport(app=memory.asgi_app))
        count = await client.count_memories(WS, {}, request_id=REQ)
        self.assertEqual(count, 11)

    async def test_count_empty_profiles_zero(self):
        memory = fake_memory(profiles=False)
        client = MemoryClient(memory.url, transport_factory=lambda url: httpx.ASGITransport(app=memory.asgi_app))
        count = await client.count_memories(WS, {}, request_id=REQ)
        self.assertEqual(count, 0)

    async def test_search_contract_shape(self):
        memory = fake_memory()
        client = MemoryClient(memory.url, transport_factory=lambda url: httpx.ASGITransport(app=memory.asgi_app))
        response = await client.search({
            "workspace_id": WS, "query": "风格", "mode": "keyword", "limit": 5,
            "filters": {"kinds": [], "session_id": None, "include_expired": False},
        }, {}, request_id=REQ)
        self.assertEqual(response["mode"], "keyword")
        self.assertEqual(response["hits"][0]["text"], "用户喜欢简洁的回答")
