"""Legacy surface golden tests: shapes verbatim + true SSE passthrough."""
from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path

import httpx

from tests.modules.gateway.support import (
    GOLDEN_CONFIG,
    GOLDEN_MESSAGES,
    GOLDEN_SESSIONS,
    GOLDEN_STATUS,
    GOLDEN_TOOLS,
    LEGACY_SESSION,
    REQ,
    LiveGateway,
    call,
    closed_port_url,
    fake_m1,
    make_app,
    parse_sse,
)


class LegacyProxyGoldenTests(unittest.TestCase):
    def setUp(self):
        self.m1 = fake_m1()
        self.app = make_app(legacy_url=self.m1.url)

    def get(self, path, **kwargs):
        return call(self.app, "GET", path, **kwargs)

    def post(self, path, **kwargs):
        return call(self.app, "POST", path, **kwargs)

    def test_status_shape_is_verbatim(self):
        response = self.get("/status")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        self.assertEqual(response.json(), GOLDEN_STATUS)
        self.assertEqual(
            set(response.json()),
            {"ok", "service", "version", "uptime_sec", "model", "mock", "tools",
             "ctx_window", "compact_at", "workspace", "sessions", "messages", "memories"},
        )

    def test_config_shape_is_verbatim_and_has_no_secret(self):
        response = self.get("/api/config")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), GOLDEN_CONFIG)
        self.assertIsInstance(response.json()["has_key"], bool)
        self.assertNotIn("api_key", response.json())

    def test_sessions_shape_keeps_epoch_seconds(self):
        response = self.get("/api/sessions")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), GOLDEN_SESSIONS)
        row = response.json()[0]
        self.assertEqual(set(row), {"id", "title", "updated_at", "has_summary", "compacted_upto"})
        self.assertIsInstance(row["updated_at"], float)

    def test_messages_shape_has_no_reasoning_field(self):
        response = self.get(f"/api/sessions/{LEGACY_SESSION}/messages")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), GOLDEN_MESSAGES)
        for row in response.json():
            self.assertEqual(set(row), {"id", "role", "content", "created_at"})
        self.assertEqual(
            self.m1.requests_to("GET", f"/api/sessions/{LEGACY_SESSION}/messages")[0]["path"],
            f"/api/sessions/{LEGACY_SESSION}/messages",
        )

    def test_memory_search_shape_and_query_forwarding(self):
        response = self.get("/api/memory/search", params={"q": "风格", "limit": 3})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(set(body), {"query", "hits"})
        self.assertEqual(body["query"], "风格")
        self.assertEqual(body["hits"], ["用户喜欢简洁的回答"])
        recorded = self.m1.requests_to("GET", "/api/memory/search")[0]
        self.assertEqual(recorded["query"], {"q": ["风格"], "limit": ["3"]})

    def test_compact_shape_and_query_forwarding(self):
        response = self.post("/api/compact", params={"sid": LEGACY_SESSION})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"compacted": False, "summary": None, "compact_at": 700})
        recorded = self.m1.requests_to("POST", "/api/compact")[0]
        self.assertEqual(recorded["query"], {"sid": [LEGACY_SESSION]})

    def test_tools_projection_is_name_description_only(self):
        response = self.get("/api/tools")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), GOLDEN_TOOLS)
        self.assertEqual(len(response.json()), 17)
        for row in response.json():
            self.assertEqual(set(row), {"name", "description"})

    def test_tool_invoke_shape_and_body_forwarding(self):
        response = self.post("/api/tools/list_dir", json={"path": "."})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"name": "list_dir", "result": "(空目录)"})
        recorded = self.m1.requests_to("POST", "/api/tools/list_dir")[0]
        self.assertEqual(json.loads(recorded["body"]), {"path": "."})

    def test_tool_invoke_can_be_disabled_by_flag(self):
        app = make_app(legacy_url=self.m1.url, legacy_tools_enabled=False)
        response = call(app, "POST", "/api/tools/list_dir", json={})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "FEATURE_DISABLED")
        self.assertEqual(self.m1.requests_to("POST", "/api/tools/list_dir"), [])

    def test_chat_sse_golden_event_shapes(self):
        response = self.post("/api/chat", json={"session_id": LEGACY_SESSION, "message": "hello"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        events = parse_sse(response.text)
        self.assertEqual(events[0]["event"], "session")
        self.assertEqual(events[0]["data"], {"session_id": LEGACY_SESSION})
        self.assertEqual(events[-1]["event"], "done")
        self.assertEqual(
            set(events[-1]["data"]), {"session_id", "sessions", "messages", "memories"},
        )
        delta = next(e for e in events if e["event"] == "delta")
        self.assertEqual(set(delta["data"]), {"text"})
        self.assertIn("hello", delta["data"]["text"])

    def test_chat_empty_message_keeps_legacy_200_error_shape(self):
        self.m1.route("POST", "/api/chat", json={"error": "message 为空"})
        response = self.post("/api/chat", json={"message": ""})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"error": "message 为空"})

    def test_chat_tool_events_and_error_stage_pass_through(self):
        long_result = "x" * 3000

        def sse(write, record):
            write("session", {"session_id": LEGACY_SESSION})
            write("tool_call", {"name": "list_dir", "args": {"path": "."}, "id": "call_mock"})
            write("tool_result", {"name": "list_dir", "result": long_result, "id": "call_mock"})
            write("error", {"stage": "llm", "message": "provider error"})
            write("done", {"session_id": LEGACY_SESSION, "sessions": 1, "messages": 3, "memories": 0})

        self.m1.route("POST", "/api/chat", sse=sse)
        response = self.post("/api/chat", json={"message": "读目录"})
        events = parse_sse(response.text)
        kinds = [e["event"] for e in events]
        self.assertEqual(kinds, ["session", "tool_call", "tool_result", "error", "done"])
        self.assertEqual(events[1]["data"], {"name": "list_dir", "args": {"path": "."}, "id": "call_mock"})
        self.assertEqual(events[2]["data"]["result"], long_result)
        self.assertEqual(len(events[2]["data"]["result"]), 3000)
        self.assertEqual(events[3]["data"], {"stage": "llm", "message": "provider error"})

    def test_request_id_is_propagated_to_upstream_and_back(self):
        response = self.get("/status", headers={"X-Request-ID": REQ})
        self.assertEqual(response.headers["x-request-id"], REQ)
        recorded = self.m1.requests_to("GET", "/status")[0]
        self.assertEqual(recorded["headers"]["x-request-id"], REQ)

    def test_upstream_error_body_passes_through_verbatim(self):
        self.m1.route("GET", "/status", status=500, json={"error": "legacy boom"})
        response = self.get("/status")
        self.assertEqual(response.status_code, 500, response.text)
        self.assertEqual(response.json(), {"error": "legacy boom"})

    def test_upstream_down_maps_to_contract_envelope(self):
        app = make_app(legacy_url=closed_port_url(), upstream_timeout_ms=1000)
        response = call(app, "GET", "/status")
        # Refused connections map to 503; silently dropped SYNs (Windows
        # firewall on unbound ports) map to 504. Both are retryable contract
        # transport errors.
        self.assertIn(response.status_code, (503, 504))
        error = response.json()["error"]
        self.assertIn(error["code"], ("UPSTREAM_UNAVAILABLE", "UPSTREAM_TIMEOUT"))
        self.assertTrue(error["retryable"])
        self.assertIn("request_id", error)

    def test_static_ui_is_hosted_by_gateway_without_upstream(self):
        with tempfile.TemporaryDirectory(prefix="atlas-gateway-ui-") as tmp:
            ui = Path(tmp) / "ui.html"
            ui.write_text("<html><body>golden-ui</body></html>", encoding="utf-8")
            app = make_app(legacy_url=self.m1.url, ui_path=str(ui))
            response = call(app, "GET", "/")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.headers["content-type"].startswith("text/html"))
            self.assertIn("golden-ui", response.text)
            self.assertEqual(self.m1.requests, [])

    def test_static_ui_missing_is_not_found_envelope(self):
        app = make_app(legacy_url=self.m1.url, ui_path="Z:/definitely/missing/ui.html")
        response = call(app, "GET", "/")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "NOT_FOUND")


class LegacySseTrueStreamingTests(unittest.TestCase):
    """Deterministic handshake: the fake only continues after the client has
    actually received the first chunk. A buffering (fake-streaming) gateway
    deadlocks until the gate timeout and fails the incremental assertion."""

    def setUp(self):
        self.m1 = fake_m1().start_real()
        self.addCleanup(self.m1.stop_real)
        self.app = make_app(legacy_url=self.m1.url)

    def test_chat_chunks_arrive_incrementally(self):
        app = make_app(legacy_url=self.m1.url, upstream_timeout_ms=3000)

        for attempt in range(2):
            gate = threading.Event()
            observed = {}

            def sse(write, record):
                write("session", {"session_id": LEGACY_SESSION})
                write("delta", {"text": "first"})
                observed["incremental"] = gate.wait(5.0)
                write("delta", {"text": "second"})
                write("done", {"session_id": LEGACY_SESSION, "sessions": 1, "messages": 2, "memories": 0})

            self.m1.route("POST", "/api/chat", sse=sse)

            async def scenario():
                with LiveGateway(app) as live:
                    chunks = []
                    async with httpx.AsyncClient(base_url=live.url, timeout=20, trust_env=False) as client:
                        async with client.stream("POST", "/api/chat", json={"message": "hi"}) as response:
                            status = response.status_code
                            if status == 200:
                                self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
                            async for chunk in response.aiter_bytes():
                                chunks.append(chunk)
                                if b"first" in chunk:
                                    gate.set()
                    return status, b"".join(chunks)

            status, body = asyncio.run(scenario())
            if status in (503, 504) and attempt == 0:
                # Transient Windows loopback connect flake under socket churn;
                # retry once. The incrementality assertion below is the real test.
                continue
            break

        self.assertEqual(status, 200)
        self.assertTrue(observed.get("incremental"), "gateway buffered the SSE stream instead of passing chunks through")
        events = parse_sse(body.decode("utf-8"))
        self.assertEqual([e["event"] for e in events], ["session", "delta", "delta", "done"])
        self.assertEqual([e["data"]["text"] for e in events if e["event"] == "delta"], ["first", "second"])


if __name__ == "__main__":
    unittest.main()