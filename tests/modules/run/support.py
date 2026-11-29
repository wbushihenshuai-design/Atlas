"""Fake upstream owners and helpers for run module tests.

Determinism strategy (gateway parity): fakes own *virtual* ports in the run
reserved segment (18700+) served in-process through httpx ASGI transports
injected via ``transport_factory`` — no real sockets, no Windows loopback
churn. Tests needing real TCP timing (incremental SSE, backpressure) use
``LiveServer`` (uvicorn, ephemeral port 0). All data is synthetic.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import socket
import threading
import time
from typing import Any, Callable

import httpx
import uvicorn

from services.run.config import RunConfig
from services.run.service import create_app

WS = "ws_019b0000-0000-7000-8000-000000000002"
OTHER_WS = "ws_019b0000-0000-7000-8000-0000000000ff"
USR = "usr_019b0000-0000-7000-8000-000000000005"
SVC = "svc_019b0000-0000-7000-8000-000000000006"
RUN = "run_019b0000-0000-7000-8000-000000000003"
PARENT = "run_019b0000-0000-7000-8000-00000000000a"
CHILD = "run_019b0000-0000-7000-8000-00000000000b"
CHILD2 = "run_019b0000-0000-7000-8000-00000000000c"
SESSION = "ses_019b0000-0000-7000-8000-000000000010"
LEGACY_SESSION = "s_aaaaaaaaaaaa"
REQ = "req_019b0000-0000-7000-8000-000000000001"
CALL = "call_019b0000-0000-7000-8000-000000000006"
APR = "apr_019b0000-0000-7000-8000-000000000008"
MEM = "mem_019b0000-0000-7000-8000-000000000007"
SHA = "0" * 64

LOOPBACK_CLIENT = ("127.0.0.1", 40001)
REMOTE_CLIENT = ("203.0.113.7", 40002)

_VIRTUAL_PORTS = itertools.count(18700)
FAKE_REGISTRY: dict[int, "FakeUpstream"] = {}


def next_virtual_port() -> int:
    return next(_VIRTUAL_PORTS)


def closed_port_url() -> str:
    return f"http://127.0.0.1:{next_virtual_port()}"


class FakeUpstream:
    """Programmable fake owner: virtual ASGI port by default, real TCP on demand.

    httpx ASGITransport buffers whole response bodies; incremental SSE fakes
    (gated model streams) must use start_real() so chunks reach the caller
    before the response completes (gateway support.py parity).

    Virtual ports are RESERVED with a bound (never listening) socket: this
    machine's TCP dynamic range starts at 1024, so OS-assigned ephemeral ports
    (LiveServer / start_real) could otherwise collide with the 18700+ virtual
    segment and transport_factory would misroute a real URL to an unrelated
    in-process fake (intermittent 404s / gated-stream stalls in full runs).
    """

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self._reservation = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        while True:
            self.virtual_port = next_virtual_port()
            try:
                self._reservation.bind(("127.0.0.1", self.virtual_port))
                break
            except OSError:
                continue  # port taken by another process: try the next one
        FAKE_REGISTRY[self.virtual_port] = self
        self._handler: Callable[[dict[str, Any]], Any] | None = None
        self._real: Any = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        if self._real is not None:
            return f"http://127.0.0.1:{self._real.server_address[1]}"
        return f"http://127.0.0.1:{self.virtual_port}"

    def handler(self, fn: Callable[[dict[str, Any]], Any]) -> None:
        self._handler = fn

    def requests_to(self, method: str, path: str) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["method"] == method.upper() and r["path"] == path]

    def start_real(self) -> "FakeUpstream":
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import urlparse

        fixture = self

        class Server(ThreadingHTTPServer):
            allow_reuse_address = False
            daemon_threads = True

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = self.rfile.read(length) if length else b""
                parsed = urlparse(self.path)
                record = {
                    "method": self.command, "path": parsed.path, "query": parsed.query,
                    "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body,
                }
                fixture.requests.append(record)
                result = fixture._handler(record) if fixture._handler else {
                    "status": 404, "json": {"error": {"code": "NOT_FOUND", "message": "no fake route",
                                                      "retryable": False, "request_id": REQ}}}
                if asyncio.iscoroutine(result):
                    result = asyncio.run(result)
                status = result.get("status", 200)
                try:
                    if "sse_gated" in result:
                        first, gate, rest = result["sse_gated"]
                        self.send_response(status)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-cache")
                        self.end_headers()
                        for chunk in first:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        gate.wait_sync(timeout=30)
                        for chunk in rest:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        return
                    if "sse" in result:
                        self.send_response(status)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-cache")
                        self.end_headers()
                        for chunk in result["sse"]:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        return
                    if "json" in result:
                        data = json.dumps(result["json"], ensure_ascii=False).encode("utf-8")
                        content_type = "application/json"
                    else:
                        data = result.get("body", b"")
                        content_type = result.get("headers", {}).get("Content-Type", "application/octet-stream")
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(data)))
                    for k, v in result.get("extra_headers", {}).items():
                        self.send_header(k, str(v))
                    self.end_headers()
                    if data:
                        self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

            do_GET = _handle
            do_POST = _handle

        self._real = Server(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._real.serve_forever,
                                        kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()
        return self

    def stop_real(self) -> None:
        if self._real is not None:
            self._real.shutdown()
            self._real.server_close()
            if self._thread is not None:
                self._thread.join(timeout=5)
            self._real = None
            self._thread = None

    async def asgi_app(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            return
        body = b""
        more = True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        record = {
            "method": scope["method"], "path": scope["path"],
            "query": scope.get("query_string", b"").decode("latin-1"),
            "headers": headers, "body": body,
        }
        self.requests.append(record)
        result = self._handler(record) if self._handler else {"status": 404, "json": {"error": {
            "code": "NOT_FOUND", "message": "no fake route", "retryable": False,
            "request_id": headers.get("x-request-id", REQ)}}}
        if asyncio.iscoroutine(result):
            result = await result
        status = result.get("status", 200)
        if "sse_gated" in result:
            first, gate, rest = result["sse_gated"]
            resp_headers = [(b"content-type", b"text/event-stream"), (b"cache-control", b"no-cache")]
            await send({"type": "http.response.start", "status": status, "headers": resp_headers})
            for chunk in first:
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await gate.wait()
            for chunk in rest:
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        if "sse" in result:
            resp_headers = [(b"content-type", b"text/event-stream"), (b"cache-control", b"no-cache")]
            await send({"type": "http.response.start", "status": status, "headers": resp_headers})
            for chunk in result["sse"]:
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        if "json" in result:
            data = json.dumps(result["json"], ensure_ascii=False).encode("utf-8")
            resp_headers = [(b"content-type", b"application/json")]
        else:
            data = result.get("body", b"")
            resp_headers = [(k.lower().encode("latin-1"), str(v).encode("latin-1"))
                            for k, v in result.get("headers", {}).items()]
        for k, v in result.get("extra_headers", {}).items():
            resp_headers.append((k.lower().encode("latin-1"), str(v).encode("latin-1")))
        await send({"type": "http.response.start", "status": status, "headers": resp_headers})
        await send({"type": "http.response.body", "body": data})


def transport_factory(url: str) -> httpx.AsyncBaseTransport | None:
    port = httpx.URL(url).port
    fake = FAKE_REGISTRY.get(port)
    if fake is None:
        return None
    return httpx.ASGITransport(app=fake.asgi_app)


def sse_block(kind: str, data: Any, event_id: str | None = None) -> bytes:
    lines = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {kind}")
    lines.append("data: " + json.dumps(data, ensure_ascii=False))
    return ("\n".join(lines) + "\n\n").encode("utf-8")


class ThreadGate:
    """Loop-independent gate: safe to set() from the test thread/loop while the
    fake upstream waits on the uvicorn loop (LiveServer tests)."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def set(self) -> None:
        self._event.set()

    def is_set(self) -> bool:
        return self._event.is_set()

    async def wait(self) -> None:
        while not self._event.is_set():
            await asyncio.sleep(0.02)

    def wait_sync(self, timeout: float | None = None) -> bool:
        return self._event.wait(timeout)


# --------------------------------------------------------------------- fakes
def fake_model(*, rounds: list[list[dict[str, Any]]] | None = None,
               gate: asyncio.Event | None = None,
               contract: bool = False) -> FakeUpstream:
    """M1 /api/v1/chat/stream (default) or contract /internal/v1/model:generate.

    ``rounds`` is a list of model responses; each response is a list of internal
    events (delta/reasoning/usage/tool_call_start/tool_call_delta/finish). The
    n-th generate call consumes rounds[min(n, len-1)]. ``gate`` pauses the stream
    after the first delta until set (for cancellation tests).
    """
    fake = FakeUpstream()
    state = {"calls": 0}
    script = rounds if rounds is not None else [[
        {"type": "delta", "text": "你好"},
        {"type": "usage", "usage": {"prompt_tokens": 8, "completion_tokens": 3}},
        {"type": "finish", "reason": "stop"},
    ]]

    async def handle(record: dict[str, Any]) -> dict[str, Any]:
        path = record["path"]
        if path in ("/api/v1/models", "/internal/v1/models"):
            if path == "/api/v1/models":
                return {"json": {"data": [{"id": "fake-chat"}]}}
            return {"json": [{"name": "fake-chat", "provider": "fake", "available": True}]}
        if path not in ("/api/v1/chat/stream", "/internal/v1/model:generate"):
            return {"status": 404, "json": {"error": {"code": "NOT_FOUND", "message": "no route",
                                                      "retryable": False, "request_id": REQ}}}
        index = min(state["calls"], len(script) - 1)
        state["calls"] += 1
        events = script[index]
        chunks: list[bytes] = []
        if contract:
            chunks.append(sse_block("model.started", {"type": "model.started", "model": "fake-chat"}))
            tool_started: set[int] = set()
            for event in events:
                kind = event.get("type")
                if kind == "delta":
                    chunks.append(sse_block("model.output.delta", {
                        "type": "model.output.delta", "content_delta": event.get("text", "")}))
                elif kind == "reasoning":
                    chunks.append(sse_block("model.output.delta", {
                        "type": "model.output.delta", "reasoning_content_delta": event.get("text", "")}))
                elif kind == "usage":
                    chunks.append(sse_block("model.usage", {"type": "model.usage", "usage": event.get("usage", {})}))
                elif kind == "tool_call_start":
                    idx = event.get("index", 0)
                    tool_started.add(idx)
                    chunks.append(sse_block("model.tool_call.delta", {
                        "type": "model.tool_call.delta", "index": idx,
                        "id": event.get("id"), "name": event.get("name", "")}))
                elif kind == "tool_call_delta":
                    chunks.append(sse_block("model.tool_call.delta", {
                        "type": "model.tool_call.delta", "index": event.get("index", 0),
                        "arguments_delta": event.get("arguments", "")}))
                elif kind == "finish":
                    chunks.append(sse_block("model.completed", {
                        "type": "model.completed", "finish_reason": event.get("reason", "stop")}))
        else:
            for event in events:
                chunks.append(sse_block(event.get("type", "delta"), event))

        async def gated() -> dict[str, Any]:
            if gate is not None and len(chunks) > 1:
                return {"sse_gated": (chunks[:1], gate, chunks[1:])}
            return {"sse": chunks}

        return await gated()

    fake.handler(handle)
    fake.state = state  # type: ignore[attr-defined]
    return fake


def tool_result(call_id: str = CALL, run_id: str = RUN, **overrides: Any) -> dict[str, Any]:
    result = {
        "call_id": call_id, "run_id": run_id, "status": "succeeded",
        "output": {"content": "    1| hello"}, "text": "    1| hello",
        "artifacts": [], "error": None,
        "started_at": "2026-11-20T12:00:01Z", "finished_at": "2026-11-20T12:00:01Z",
        "attempt": 1, "replayed": False,
        "effect": {"outcome": "none", "retry_safe": True}, "truncation": None,
    }
    result.update(overrides)
    return result


def fake_tools(*, specs: list[dict[str, Any]] | None = None,
               results: dict[str, dict[str, Any]] | None = None,
               approval: bool = False, full_projection: bool = True) -> FakeUpstream:
    """Tools owner fake with the server-side approval lifecycle (c23d10b shape).

    approval=True: first execute of a tool returns approval_required; after
    :approve the GET projection carries the full 10 keys incl. approved_by/
    approved_at (full_projection=False reproduces the pre-fix projection that
    omits them); the retry with approval_ref executes and consumes the approval
    once (a second retry with the same ref → APPROVAL_INVALID).
    """
    fake = FakeUpstream()
    registry = specs if specs is not None else [{
        "name": "read_file", "version": "1.0.0", "description": "读取文件",
        "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
        "timeout_ms": {"default": 10000, "maximum": 30000},
    }]
    calls: dict[str, dict[str, Any]] = {}
    approvals: dict[str, dict[str, Any]] = {}
    fake.calls = calls  # type: ignore[attr-defined]
    fake.approvals = approvals  # type: ignore[attr-defined]
    fake.cancelled = []  # type: ignore[attr-defined]

    async def handle(record: dict[str, Any]) -> dict[str, Any]:
        path, method = record["path"], record["method"]
        if method == "GET" and path == "/internal/v1/tools":
            return {"json": {"tools": registry}}
        if method == "POST" and path == "/internal/v1/tools:execute":
            call = json.loads(record["body"])
            call_id = call["call_id"]
            name = call["tool"]["name"]
            existing = calls.get(call_id)
            if existing is not None and existing.get("result") is not None:
                replay = {**existing["result"], "replayed": True}
                return {"json": replay}
            if approval and call.get("approval_ref") is None:
                approval_id = APR
                approvals[approval_id] = {
                    "approval_id": approval_id, "workspace_id": call["workspace_id"],
                    "action_sha256": SHA, "tool": dict(call["tool"]),
                    "arguments": dict(call["arguments"]), "status": "pending",
                    "created_at": "2026-11-20T12:00:00Z", "expires_at": "2030-01-01T00:05:00Z",
                }
                result = tool_result(call_id, call["run_id"], status="approval_required",
                                     text="ERROR: 该工具调用需要真人审批", output=None,
                                     error={"code": "APPROVAL_REQUIRED",
                                            "message": "a single-action human approval is required",
                                            "retryable": False, "request_id": call["request_id"],
                                            "details": {"approval_id": approval_id, "action_sha256": SHA,
                                                        "workspace_id": call["workspace_id"],
                                                        "expires_at": "2030-01-01T00:05:00Z"}})
                calls[call_id] = {"call": call, "result": None}
                return {"json": result}
            if approval and call.get("approval_ref") is not None:
                ref = call["approval_ref"]
                record_approval = approvals.get(ref["approval_id"])
                if record_approval is None or record_approval["status"] != "approved":
                    return {"json": tool_result(call_id, call["run_id"], status="failed",
                                                error={"code": "APPROVAL_INVALID",
                                                       "message": "approval is expired, reused, or bound to a different action",
                                                       "retryable": False, "request_id": call["request_id"]})}
            result = (results or {}).get(name) or tool_result(call_id, call["run_id"])
            result = {**result, "call_id": call_id, "run_id": call["run_id"]}
            calls[call_id] = {"call": call, "result": result}
            if approval and call.get("approval_ref") is not None:
                # Single consumption (G0 #6): the approval cannot be reused.
                approvals[call["approval_ref"]["approval_id"]]["status"] = "consumed"
            return {"json": result}
        if method == "GET" and path.startswith("/internal/v1/tool-calls/"):
            call_id = path.rsplit("/", 1)[-1]
            entry = calls.get(call_id)
            if entry is None:
                return {"status": 404, "json": {"error": {"code": "NOT_FOUND", "message": "tool call does not exist",
                                                          "retryable": False, "request_id": REQ}}}
            if entry["result"] is None:
                return {"json": {"call_id": call_id, "status": "running",
                                 "started_at": "2026-11-20T12:00:01Z", "attempt": 1}}
            return {"json": entry["result"]}
        if method == "POST" and path.startswith("/internal/v1/tool-calls/") and path.endswith("/cancel"):
            call_id = path.split("/")[-2]
            fake.cancelled.append(call_id)  # type: ignore[attr-defined]
            return {"json": {"call_id": call_id, "cancel_requested": True, "finished": False, "repeated": False}}
        if method == "GET" and path.startswith("/api/v1/tool-approvals/"):
            approval_id = path.rsplit("/", 1)[-1]
            record_approval = approvals.get(approval_id)
            if record_approval is None:
                return {"status": 404, "json": {"error": {"code": "NOT_FOUND", "message": "approval does not exist",
                                                          "retryable": False, "request_id": REQ}}}
            if full_projection:
                return {"json": record_approval}
            return {"json": {k: v for k, v in record_approval.items()
                             if k not in ("approved_by", "approved_at")}}
        if method == "POST" and path.startswith("/api/v1/tool-approvals/") and path.endswith(":approve"):
            approval_id = path.split("/")[-1].split(":")[0]
            record_approval = approvals.get(approval_id)
            if record_approval is None:
                return {"status": 404, "json": {"error": {"code": "NOT_FOUND", "message": "approval does not exist",
                                                          "retryable": False, "request_id": REQ}}}
            approver = record["headers"].get("x-principal-id", USR)
            record_approval.update({
                "status": "approved", "approved_by": approver,
                "approved_at": "2026-11-20T12:00:02Z",
            })
            return {"json": {"approval_id": approval_id, "workspace_id": record_approval["workspace_id"],
                             "action_sha256": SHA, "approved_by": approver,
                             "approved_at": record_approval["approved_at"],
                             "expires_at": record_approval["expires_at"]}}
        if method == "POST" and path.startswith("/api/v1/tool-approvals/") and path.endswith(":deny"):
            approval_id = path.split("/")[-1].split(":")[0]
            if approval_id in approvals:
                approvals[approval_id]["status"] = "denied"
            return {"json": {"approval_id": approval_id, "status": "denied"}}
        return {"status": 404, "json": {"error": {"code": "NOT_FOUND", "message": "no fake route",
                                                  "retryable": False, "request_id": REQ}}}

    fake.handler(handle)
    return fake


def fake_memory(*, total: int = 7, profiles: bool = True) -> FakeUpstream:
    fake = FakeUpstream()

    async def handle(record: dict[str, Any]) -> dict[str, Any]:
        path = record["path"]
        if path == "/internal/v1/embedding-profiles":
            if not profiles:
                return {"json": {"profiles": []}}
            return {"json": {"profiles": [{
                "profile_id": "emb_fake_v2", "status": "ready", "dimensions": 8,
                "migration": {"total": total, "ready": total, "pending": 0},
            }]}}
        if path == "/internal/v1/memories:search":
            body = json.loads(record["body"])
            return {"json": {"query": body["query"], "mode": body["mode"], "embedding_profile_id": None,
                             "hits": [{"memory_id": MEM, "text": "用户喜欢简洁的回答", "kind": "preference",
                                       "score": 1.0, "revision": 1}]}}
        if path == "/internal/v1/stats":
            return {"json": {"memories": total}}
        return {"status": 404, "json": {"error": {"code": "NOT_FOUND", "message": "no fake route",
                                                  "retryable": False, "request_id": REQ}}}

    fake.handler(handle)
    return fake


# ------------------------------------------------------------------ app/calls
def make_config(tmp_path: Any = None, **overrides: Any) -> RunConfig:
    base: dict[str, Any] = {
        "db_path": str(tmp_path / "run.db") if tmp_path is not None else ":memory:",
        "model_url": "", "tools_url": "", "memory_url": "", "employees_url": "",
    }
    base.update(overrides)
    return RunConfig(**base)


def make_app(config: RunConfig, **seams: Any):
    return create_app(config=config, transport_factory=transport_factory, **seams)


async def acall(app: Any, method: str, path: str, *, headers: dict[str, str] | None = None,
                json: Any = None, content: bytes | None = None, params: dict[str, Any] | None = None,
                client: tuple[str, int] = LOOPBACK_CLIENT) -> httpx.Response:
    transport = httpx.ASGITransport(app=app, client=client, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://run", trust_env=False) as http:
        return await http.request(method, path, headers=headers, json=json, content=content, params=params)


def call(app: Any, method: str, path: str, **kwargs: Any) -> httpx.Response:
    return asyncio.run(acall(app, method, path, **kwargs))


def ctx_headers(**overrides: Any) -> dict[str, str]:
    headers = {
        "X-Request-ID": REQ, "X-Workspace-ID": WS, "X-Principal-ID": USR,
        "X-Principal-Kind": "user", "X-Scopes": "run:write,run:read,tools:execute,memory:read,memory:write",
    }
    headers.update(overrides)
    return headers


def valid_run_spec(**overrides: Any) -> dict[str, Any]:
    spec = {
        "spec_version": "1.0", "request_id": REQ, "workspace_id": WS,
        "principal": {"principal_id": USR, "kind": "user",
                      "scopes": ["run:write", "run:read", "tools:execute"]},
        "run_id": RUN, "parent_run_id": None, "session_id": SESSION,
        "messages": [{"role": "user", "content": "用中文问候我"}],
        "model": {"name": "fake-chat", "reasoning_effort": "low", "temperature": 0.3},
        "tool_policy": {"allowed_tools": ["read_file"], "approval_policy": "default"},
        "budget": {"deadline_at": "2030-01-01T00:00:00Z", "max_elapsed_ms": 600000,
                   "max_steps": 6, "max_tool_calls": 4, "max_output_tokens": 1024},
        "idempotency_key": "test-run-key-0001",
        "feature_flags": {"reasoning.raw_internal": False},
        "client": {"name": "run-test", "version": "1.0.0", "channel": "test"},
    }
    spec.update(overrides)
    return spec


def create_headers(spec: dict[str, Any], **overrides: Any) -> dict[str, str]:
    headers = ctx_headers(**overrides)
    headers["Idempotency-Key"] = spec["idempotency_key"]
    headers["X-Run-ID"] = spec["run_id"]
    if spec.get("parent_run_id"):
        headers["X-Parent-Run-ID"] = spec["parent_run_id"]
    return headers


async def wait_state(app: Any, run_id: str, states: tuple[str, ...], *, timeout: float = 15.0,
                     headers: dict[str, str] | None = None) -> dict[str, Any]:
    """Poll the snapshot until the run reaches one of ``states``.

    One reused AsyncClient for the whole poll loop: per-call client construction
    is amplified by Defender under load (INTEGRATION-NOTES #11) and is a known
    Windows stall trigger. The generous timeout absorbs rare OS-level
    loopback/proactor scheduling stalls; assertions are not relaxed.
    """
    deadline = time.monotonic() + timeout
    snapshot: dict[str, Any] = {}
    transport = httpx.ASGITransport(app=app, client=LOOPBACK_CLIENT, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://run", trust_env=False) as http:
        while time.monotonic() < deadline:
            response = await http.get(f"/internal/v1/runs/{run_id}", headers=headers or ctx_headers())
            if response.status_code == 200:
                snapshot = response.json()
                if snapshot.get("state") in states:
                    return snapshot
            await asyncio.sleep(0.03)
    raise AssertionError(f"run {run_id} did not reach {states}; last={snapshot}")


async def wait_event(app: Any, run_id: str, kind: str, *, timeout: float = 15.0) -> list[dict[str, Any]]:
    """Poll the durable outbox until an event of ``kind`` exists.

    Reads the outbox directly: the HTTP events endpoint is a live stream for
    non-terminal runs and would never complete under a buffering transport.
    """
    deadline = time.monotonic() + timeout
    events: list[dict[str, Any]] = []
    service = app.state.run_service
    while time.monotonic() < deadline:
        events = service.outbox.replay(run_id)
        if any(e["type"] == kind for e in events):
            return events
        await asyncio.sleep(0.03)
    raise AssertionError(f"run {run_id} never emitted {kind}; last={[e['type'] for e in events]}")


def parse_sse(text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in text.replace("\r\n", "\n").strip().split("\n\n"):
        if not block.strip():
            continue
        kind = None
        data: list[str] = []
        event_id = None
        for line in block.split("\n"):
            if line.startswith("event:"):
                kind = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].lstrip())
            elif line.startswith("id:"):
                event_id = line[3:].strip()
        if kind is not None or data:
            events.append({"event": kind, "data": json.loads("\n".join(data)) if data else None,
                           "id": event_id})
    return events


class LiveServer:
    """Real uvicorn loopback server (ephemeral port 0) for TCP-timing assertions."""

    def __init__(self, app: Any) -> None:
        self.config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning",
                                     lifespan="off", timeout_graceful_shutdown=3)
        self.server = uvicorn.Server(self.config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.url = ""

    def __enter__(self) -> "LiveServer":
        self.thread.start()
        deadline = time.time() + 15
        while not self.server.started and time.time() < deadline:
            time.sleep(0.02)
        if not self.server.started:
            raise RuntimeError("live run server did not start")
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        return self

    def __exit__(self, *_args: Any) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=15)
