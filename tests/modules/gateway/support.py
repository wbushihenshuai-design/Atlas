"""Fake upstream owners and helpers for gateway module tests.

Determinism strategy: fakes are hybrid. By default each fake owns a *virtual*
port in the gateway reserved segment (18100+) and is served in-process through
an httpx ASGI transport injected into the gateway via ``transport_factory`` —
no real sockets, no Windows loopback churn, no port races. Tests that must
observe real TCP timing (incremental SSE, probe timeouts) call ``start_real()``
to bind an ephemeral port 0 stdlib server instead; virtual ports are never
bound, so a "closed" virtual port is deterministically refused.

All data is synthetic; no real services, credentials or user data.
"""
from __future__ import annotations

import asyncio
import inspect
import itertools
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import httpx
import uvicorn

from services.gateway.config import GatewayConfig
from services.gateway.service import create_app

WORKSPACE = "ws_019b0000-0000-7000-8000-000000000002"
OTHER_WORKSPACE = "ws_019b0000-0000-7000-8000-0000000000ff"
PRINCIPAL = "usr_019b0000-0000-7000-8000-000000000005"
RUN = "run_019b0000-0000-7000-8000-000000000003"
PARENT_RUN = "run_019b0000-0000-7000-8000-00000000000a"
SESSION = "ses_019b0000-0000-7000-8000-000000000010"
LEGACY_SESSION = "s_aaaaaaaaaaaa"
CALL = "call_019b0000-0000-7000-8000-000000000006"
MEM = "mem_019b0000-0000-7000-8000-000000000007"
CAND = "cand_019b0000-0000-7000-8000-00000000000c"
APR = "apr_019b0000-0000-7000-8000-000000000008"
ART = "art_019b0000-0000-7000-8000-000000000009"
REQ = "req_019b0000-0000-7000-8000-000000000001"
EVT1 = "evt_019b0000-0000-7000-8000-000000000001"
EVT2 = "evt_019b0000-0000-7000-8000-000000000002"
EVT3 = "evt_019b0000-0000-7000-8000-000000000003"

LOOPBACK_CLIENT = ("127.0.0.1", 40001)
REMOTE_CLIENT = ("203.0.113.7", 40002)

LEGACY_TOOL_NAMES = [
    "read_file", "write_file", "edit_file", "list_dir", "make_dir", "delete_path",
    "move_path", "copy_path", "search_files", "run_shell", "run_python", "fetch_url",
    "web_search", "read_document", "system_info", "memory_save", "memory_search",
]

GOLDEN_STATUS = {
    "ok": True, "service": "atlas", "version": "0.2.0", "uptime_sec": 123,
    "model": "golden-fake-model", "mock": True, "tools": 17, "ctx_window": 1000,
    "compact_at": 700, "workspace": "/tmp/golden-workspace",
    "sessions": 2, "messages": 6, "memories": 1,
}
GOLDEN_CONFIG = {
    "base_url": "http://127.0.0.1:9/v1", "model": "golden-fake-model", "has_key": False,
    "mock": True, "reasoning_effort": None, "ctx_window": 1000, "reserved_output": 100,
    "headroom": 50, "compact_at": 700, "tools": LEGACY_TOOL_NAMES,
}
GOLDEN_SESSIONS = [
    {"id": LEGACY_SESSION, "title": "新会话", "updated_at": 1763600000.5,
     "has_summary": 0, "compacted_upto": 0},
]
GOLDEN_MESSAGES = [
    {"id": 1, "role": "user", "content": "读目录", "created_at": 1763600000.0},
    {"id": 2, "role": "assistant", "content": "", "created_at": 1763600001.0},
    {"id": 3, "role": "tool", "content": "(空目录)", "created_at": 1763600002.0},
    {"id": 4, "role": "assistant", "content": "[mock] 工具返回：(空目录)", "created_at": 1763600003.0},
]
GOLDEN_TOOLS = [{"name": name, "description": f"legacy {name}"} for name in LEGACY_TOOL_NAMES]

_VIRTUAL_PORTS = itertools.count(18100)
FAKE_REGISTRY: dict[int, "FakeUpstream"] = {}


def _sse_block(kind: str, data: Any, event_id: str | None = None) -> bytes:
    lines = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {kind}")
    lines.append(f"data: {json.dumps(data, ensure_ascii=False)}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


class _FakeServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


class FakeUpstream:
    """Programmable fake owner: virtual ASGI port by default, real port on demand."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self._routes: dict[tuple[str, str], dict[str, Any]] = {}
        self._lock = threading.Lock()
        self.virtual_port = next(_VIRTUAL_PORTS)
        FAKE_REGISTRY[self.virtual_port] = self
        self._real: _FakeServer | None = None
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------- routing
    def route(
        self,
        method: str,
        path: str,
        *,
        status: int = 200,
        json: Any = None,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        sse: Any = None,
        respond: Callable[[dict[str, Any]], Any] | None = None,
        handler: Callable[[Any, dict[str, Any]], None] | None = None,
    ) -> None:
        self._routes[(method.upper(), path)] = {
            "status": status, "json": json, "body": body, "headers": headers or {},
            "sse": sse, "respond": respond, "handler": handler,
        }

    def _match(self, method: str, path: str) -> dict[str, Any] | None:
        route = self._routes.get((method.upper(), path))
        if route is not None:
            return route
        for (route_method, route_path), candidate in self._routes.items():
            if route_method == method.upper() and route_path.endswith("/*"):
                if path.startswith(route_path[:-1]):
                    return candidate
        return None

    def requests_to(self, method: str, path: str) -> list[dict[str, Any]]:
        with self._lock:
            return [r for r in self.requests if r["method"] == method.upper() and r["path"] == path]

    def _record(self, method: str, path: str, query_string: str,
                headers: dict[str, str], body: bytes) -> dict[str, Any]:
        record = {
            "method": method.upper(), "path": path,
            "query": parse_qs(query_string), "headers": headers, "body": body,
        }
        with self._lock:
            self.requests.append(record)
        return record

    @staticmethod
    def _not_found(record: dict[str, Any]) -> dict[str, Any]:
        return {"error": {
            "code": "NOT_FOUND", "message": "no fake route", "retryable": False,
            "request_id": record["headers"].get("x-request-id", REQ),
        }}

    def _resolve_static(self, route: dict[str, Any], record: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
        if route.get("respond") is not None:
            result = route["respond"](record)
            if inspect.isawaitable(result):
                raise TypeError("async respond requires the ASGI path")
            status = result.get("status", 200)
            if "json" in result:
                return status, {"Content-Type": "application/json", **result.get("headers", {})}, \
                    json.dumps(result["json"], ensure_ascii=False).encode("utf-8")
            return status, result.get("headers", {}), result.get("body", b"")
        status = route.get("status", 200)
        if route.get("json") is not None:
            return status, {"Content-Type": "application/json", **route.get("headers", {})}, \
                json.dumps(route["json"], ensure_ascii=False).encode("utf-8")
        return status, route.get("headers", {}), route.get("body") or b""

    @staticmethod
    def _collect_sse(sse: Any, record: dict[str, Any]) -> bytes:
        blocks: list[bytes] = []

        def write(kind: str, data: Any, *, id: str | None = None) -> None:  # noqa: A002
            blocks.append(_sse_block(kind, data, id))

        if callable(sse):
            sse(write, record)
        else:
            for kind, data in sse:
                write(kind, data)
        return b"".join(blocks)

    # ----------------------------------------------------------------- ASGI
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
        record = self._record(
            scope["method"], scope["path"], scope.get("query_string", b"").decode("latin-1"),
            headers, body,
        )
        route = self._match(scope["method"], scope["path"])
        if route is None:
            status, resp_headers, data = 404, {"Content-Type": "application/json"}, \
                json.dumps(self._not_found(record)).encode("utf-8")
        elif route.get("handler") is not None:
            status, resp_headers, data = 500, {"Content-Type": "application/json"}, \
                b'{"error":"handler routes require start_real()"}'
        elif route.get("respond") is not None:
            result = route["respond"](record)
            if inspect.isawaitable(result):
                result = await result
            status = result.get("status", 200)
            if "json" in result:
                resp_headers = {"Content-Type": "application/json", **result.get("headers", {})}
                data = json.dumps(result["json"], ensure_ascii=False).encode("utf-8")
            else:
                resp_headers = result.get("headers", {})
                data = result.get("body", b"")
        elif route.get("sse") is not None:
            status = 200
            resp_headers = {"Content-Type": "text/event-stream", "Cache-Control": "no-cache"}
            data = self._collect_sse(route["sse"], record)
        else:
            status, resp_headers, data = self._resolve_static(route, record)
        await send({
            "type": "http.response.start", "status": status,
            "headers": [(k.lower().encode("latin-1"), str(v).encode("latin-1")) for k, v in resp_headers.items()],
        })
        await send({"type": "http.response.body", "body": data})

    # ----------------------------------------------------------- real server
    def start_real(self) -> "FakeUpstream":
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = self.rfile.read(length) if length else b""
                parsed = urlparse(self.path)
                record = fixture._record(
                    self.command, parsed.path, parsed.query,
                    {k.lower(): v for k, v in self.headers.items()}, body,
                )
                route = fixture._match(self.command, parsed.path)
                if route is None:
                    self._send_json(404, fixture._not_found(record))
                    return
                if route.get("handler") is not None:
                    route["handler"](self, record)
                    return
                if route.get("respond") is not None:
                    result = route["respond"](record)
                    status = result.get("status", 200)
                    if "json" in result:
                        self._send_json(status, result["json"], result.get("headers", {}))
                    else:
                        self._send_raw(status, result.get("body", b""), result.get("headers", {}))
                    return
                if route.get("sse") is not None:
                    self._stream_sse(route["sse"], record)
                    return
                status, headers, data = fixture._resolve_static(route, record)
                self._send_raw(status, data, headers)

            def _send_json(self, status: int, payload: Any, headers: dict[str, str] | None = None) -> None:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send_raw(status, data, {"Content-Type": "application/json", **(headers or {})})

            def _send_raw(self, status: int, data: bytes, headers: dict[str, str] | None = None) -> None:
                self.send_response(status)
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if data:
                    self.wfile.write(data)

            def _stream_sse(self, sse: Any, record: dict[str, Any]) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()

                def write(kind: str, data: Any, *, id: str | None = None) -> None:  # noqa: A002
                    self.wfile.write(_sse_block(kind, data, id))
                    self.wfile.flush()

                try:
                    if callable(sse):
                        sse(write, record)
                    else:
                        for kind, data in sse:
                            write(kind, data)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

            do_GET = _handle
            do_POST = _handle
            do_PUT = _handle
            do_PATCH = _handle
            do_DELETE = _handle

        self._real = _FakeServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._real.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        )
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

    @property
    def url(self) -> str:
        if self._real is not None:
            return f"http://127.0.0.1:{self._real.server_address[1]}"
        return f"http://127.0.0.1:{self.virtual_port}"

    def __enter__(self) -> "FakeUpstream":
        return self.start_real()

    def __exit__(self, *_args: Any) -> None:
        self.stop_real()


def closed_port_url() -> str:
    """A virtual port that no fake owns: real connects are deterministically refused."""
    return f"http://127.0.0.1:{next(_VIRTUAL_PORTS)}"


def _transport_factory(url: str) -> httpx.AsyncBaseTransport | None:
    port = httpx.URL(url).port
    fake = FAKE_REGISTRY.get(port)
    if fake is None:
        return None
    return httpx.ASGITransport(app=fake.asgi_app)


def make_config(**overrides: Any) -> GatewayConfig:
    base: dict[str, Any] = {
        "legacy_url": "", "run_url": "", "model_url": "", "tools_url": "",
        "memory_url": "", "artifacts_url": "", "token": "",
    }
    base.update(overrides)
    return GatewayConfig(**base)


def make_app(config: GatewayConfig | None = None, **overrides: Any):
    return create_app(
        config=config if config is not None else make_config(**overrides),
        transport_factory=_transport_factory,
    )


async def acall(
    app: Any,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    json: Any = None,
    content: bytes | None = None,
    params: dict[str, Any] | None = None,
    client: tuple[str, int] = LOOPBACK_CLIENT,
) -> httpx.Response:
    transport = httpx.ASGITransport(app=app, client=client, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://gateway", trust_env=False) as httpClient:
        return await httpClient.request(method, path, headers=headers, json=json, content=content, params=params)


def call(app: Any, method: str, path: str, **kwargs: Any) -> httpx.Response:
    return asyncio.run(acall(app, method, path, **kwargs))


class LiveGateway:
    """Run the gateway on a real uvicorn loopback server (ephemeral port).

    httpx ASGITransport buffers whole response bodies, so true incremental SSE
    assertions must go over real TCP against this live server.
    """

    def __init__(self, app: Any) -> None:
        # Bounded graceful shutdown: never leave an abandoned uvicorn loop with
        # pending proactor I/O behind on Windows (rare GC-time stall source).
        self.config = uvicorn.Config(
            app, host="127.0.0.1", port=0, log_level="warning", lifespan="off",
            timeout_graceful_shutdown=3,
        )
        self.server = uvicorn.Server(self.config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.url = ""

    def __enter__(self) -> "LiveGateway":
        self.thread.start()
        deadline = time.time() + 15
        while not self.server.started and time.time() < deadline:
            time.sleep(0.02)
        if not self.server.started:
            raise RuntimeError("live gateway server did not start")
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        return self

    def __exit__(self, *_args: Any) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=15)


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
            events.append({
                "event": kind,
                "data": json.loads("\n".join(data)) if data else None,
                "id": event_id,
            })
    return events


# --------------------------------------------------------------------- fakes
def _m1_chat_sse(write: Callable, record: dict[str, Any]) -> None:
    body = json.loads(record["body"] or b"{}")
    sid = body.get("session_id") or "s_bbbbbbbbbbbb"
    write("session", {"session_id": sid})
    write("delta", {"text": f"[mock] 收到：{body.get('message', '')}（LLM_MOCK=1）"})
    write("done", {"session_id": sid, "sessions": 1, "messages": 2, "memories": 0})


def fake_m1() -> FakeUpstream:
    fake = FakeUpstream()
    fake.route("GET", "/health/live", json={"status": "ok", "service": "atlas"})
    fake.route("GET", "/status", json=GOLDEN_STATUS)
    fake.route("GET", "/api/config", json=GOLDEN_CONFIG)
    fake.route("GET", "/api/sessions", json=GOLDEN_SESSIONS)
    fake.route("GET", f"/api/sessions/{LEGACY_SESSION}/messages", json=GOLDEN_MESSAGES)
    fake.route("GET", "/api/memory/search", respond=lambda rec: {
        "json": {"query": rec["query"].get("q", [""])[0], "hits": ["用户喜欢简洁的回答"]},
    })
    fake.route("POST", "/api/compact", json={"compacted": False, "summary": None, "compact_at": 700})
    fake.route("GET", "/api/tools", json=GOLDEN_TOOLS)
    fake.route("POST", "/api/tools/list_dir", json={"name": "list_dir", "result": "(空目录)"})
    fake.route("POST", "/api/chat", sse=_m1_chat_sse)
    return fake


def run_snapshot(**overrides: Any) -> dict[str, Any]:
    snapshot = {
        "spec_version": "1.0",
        "run_id": RUN,
        "parent_run_id": None,
        "session_id": SESSION,
        "workspace_id": WORKSPACE,
        "state": "succeeded",
        "output": {
            "content": "你好！",
            "reasoning_content": "内部推理：确定使用中文回应。",
            "reasoning_summary": "已生成简短中文问候。",
            "artifacts": [],
        },
        "usage": {"input_tokens": 8, "output_tokens": 3, "reasoning_tokens": 4, "cost_microusd": 0},
        "steps": 1, "tool_calls": 0, "attempt": 1, "last_seq": 3,
        "created_at": "2026-11-20T12:00:00Z",
        "started_at": "2026-11-20T12:00:00Z",
        "finished_at": "2026-11-20T12:00:02Z",
        "error": None,
        "recovery": {"resumable": False, "checkpoint_seq": 3, "reason": None},
        "feature_flags": {"reasoning.raw_internal": False},
    }
    snapshot.update(overrides)
    return snapshot


def run_event(seq: int, event_id: str, kind: str, payload: dict[str, Any], *,
              persistence: str = "durable") -> dict[str, Any]:
    return {
        "event_id": event_id, "request_id": REQ, "workspace_id": WORKSPACE,
        "principal_id": PRINCIPAL, "run_id": RUN, "parent_run_id": None,
        "seq": seq, "type": kind, "schema_version": 1,
        "occurred_at": "2026-11-20T12:00:01Z", "producer": "run",
        "persistence": persistence, "payload": payload,
    }


def default_run_events() -> list[dict[str, Any]]:
    return [
        run_event(1, EVT1, "run.queued", {}),
        run_event(2, EVT2, "run.output.delta", {
            "message_id": "message_fake_1", "content_delta": "你好",
            "reasoning_content_delta": "内部推理增量", "attempt": 1,
        }),
        run_event(3, EVT3, "run.succeeded", {"state": "succeeded", "last_seq": 3, "error": None}),
    ]


def _run_events_sse(envelopes: list[dict[str, Any]]) -> Callable:
    def sse(write: Callable, record: dict[str, Any]) -> None:
        after_seq = int(record["query"].get("after_seq", ["0"])[0])
        last_event_id = record["headers"].get("last-event-id")
        if last_event_id:
            match = next((e for e in envelopes if e["event_id"] == last_event_id), None)
            if match is None:
                return
            after_seq = max(after_seq, match["seq"])
        for envelope in envelopes:
            if envelope["seq"] > after_seq:
                if envelope["persistence"] == "durable":
                    write(envelope["type"], envelope, id=envelope["event_id"])
                else:
                    write(envelope["type"], envelope)

    return sse


def fake_run(*, snapshot: dict[str, Any] | None = None,
             events: list[dict[str, Any]] | None = None,
             create_status: int = 202) -> FakeUpstream:
    fake = FakeUpstream()
    snapshot = snapshot if snapshot is not None else run_snapshot()
    envelopes = events if events is not None else default_run_events()
    fake.route("GET", "/health/live", json={"status": "ok", "service": "run"})

    def create(rec: dict[str, Any]) -> dict[str, Any]:
        body = json.loads(rec["body"])
        return {"status": create_status, "json": {
            "run_id": body["run_id"], "events_url": f"/api/v1/runs/{body['run_id']}/events",
        }}

    fake.route("POST", "/internal/v1/runs", respond=create)
    fake.route("POST", f"/internal/v1/runs/{PARENT_RUN}/children", respond=create)
    fake.route("GET", f"/internal/v1/runs/{RUN}", json=snapshot)
    fake.route("GET", f"/internal/v1/runs/{RUN}/events", sse=_run_events_sse(envelopes))
    fake.route("POST", f"/internal/v1/runs/{RUN}/cancel",
               json={"run_id": RUN, "state": "cancelling", "cancelling": True})
    fake.route("POST", f"/internal/v1/runs/{RUN}/recover", json=snapshot)
    return fake


def fake_model() -> FakeUpstream:
    fake = FakeUpstream()
    fake.route("GET", "/health/live", json={"status": "ok", "service": "model"})
    entries = [{
        "name": "fake-chat", "provider": "dumate", "display_name": "Fake Chat",
        "context_window": 1000000, "max_output_tokens": 8192,
        "reasoning_efforts": ["minimal", "low", "medium", "high"],
        "capabilities": ["text", "tools", "reasoning"], "available": True,
    }]
    fake.route("GET", "/internal/v1/models", json=entries)
    fake.route("GET", "/api/v1/models", json={"data": [{"id": "fake-chat"}]})
    return fake


def tool_result(**overrides: Any) -> dict[str, Any]:
    result = {
        "call_id": CALL, "run_id": RUN, "status": "succeeded",
        "output": {"content": "    1| hello", "revision": 1},
        "text": "    1| hello", "artifacts": [], "error": None,
        "started_at": "2026-11-20T12:00:01Z", "finished_at": "2026-11-20T12:00:01Z",
        "attempt": 1, "replayed": False,
        "effect": {"outcome": "none", "retry_safe": True}, "truncation": None,
    }
    result.update(overrides)
    return result


def fake_tools() -> FakeUpstream:
    fake = FakeUpstream()
    fake.route("GET", "/health/live", json={"status": "ok", "service": "tools"})
    spec = {
        "name": "read_file", "version": "1.0.0", "owner": "artifacts",
        "description": "读取 workspace 内文本文件",
        "input_schema": {"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}}},
        "output_schema": {"type": "object"},
        "risk": "read", "idempotency": "idempotent",
        "timeout_ms": {"default": 10000, "maximum": 30000},
        "permissions": {"required_scopes": ["artifacts:read"], "workspace": "read"},
        "approval": "never", "legacy": {"name": "read_file", "string_result": True},
    }
    fake.route("GET", "/internal/v1/tools", json=[spec])
    fake.route("POST", "/internal/v1/tools:execute", respond=lambda rec: {
        "json": tool_result(call_id=json.loads(rec["body"])["call_id"]),
    })
    fake.route("GET", f"/internal/v1/tool-calls/{CALL}", json=tool_result())
    fake.route("POST", f"/internal/v1/tool-calls/{CALL}/cancel",
               json=tool_result(status="cancelled"))
    fake.route("POST", f"/api/v1/tool-approvals/{APR}:approve", json={})
    fake.route("POST", f"/api/v1/tool-approvals/{APR}:deny", json={})
    return fake


def fake_memory() -> FakeUpstream:
    fake = FakeUpstream()
    fake.route("GET", "/health/live", json={"status": "ok", "service": "memory"})
    fake.route("POST", "/internal/v1/memories:search", respond=lambda rec: {
        "json": {
            "query": json.loads(rec["body"])["query"], "mode": "keyword",
            "embedding_profile_id": None,
            "hits": [{"memory_id": MEM, "text": "用户喜欢简洁的回答", "kind": "preference",
                      "score": 1.0, "revision": 1}],
        },
    })
    fake.route("POST", "/internal/v1/memories", status=201, respond=lambda rec: {
        "status": 201,
        "json": {"memory_id": MEM, "workspace_id": WORKSPACE,
                 "owner_principal_id": json.loads(rec["body"])["owner_principal_id"],
                 "kind": "fact", "text": json.loads(rec["body"])["text"], "revision": 1},
    })
    fake.route("GET", f"/internal/v1/memories/{MEM}",
               json={"memory_id": MEM, "text": "用户喜欢简洁的回答", "revision": 1})
    fake.route("PATCH", f"/internal/v1/memories/{MEM}",
               json={"memory_id": MEM, "text": "新的正文", "revision": 2})
    fake.route("DELETE", f"/internal/v1/memories/{MEM}", status=204)
    fake.route("POST", f"/internal/v1/memories/{MEM}:forget", status=204)
    fake.route("GET", "/internal/v1/embedding-profiles",
               json={"profiles": [{"profile_id": "emb_fake_v1", "status": "ready", "dimensions": 8}]})
    candidate = {
        "candidate_id": CAND, "workspace_id": WORKSPACE, "owner_principal_id": PRINCIPAL,
        "session_id": SESSION, "source_run_id": RUN, "kind": "fact",
        "text": "用户提到喜欢攀岩", "status": "proposed", "revision": 1,
        "created_at": "2026-11-20T12:00:00Z", "updated_at": "2026-11-20T12:00:00Z",
    }
    fake.route("POST", "/internal/v1/memory-candidates", status=201, respond=lambda rec: {
        "status": 201, "json": {**candidate, "text": json.loads(rec["body"])["text"]},
    })
    fake.route("GET", "/internal/v1/memory-candidates", json={"candidates": [candidate]})
    fake.route("PATCH", f"/internal/v1/memory-candidates/{CAND}",
               json={**candidate, "text": "用户喜欢攀岩", "revision": 2})
    fake.route("POST", f"/internal/v1/memory-candidates/{CAND}:approve", status=201,
               json={"memory_id": MEM, "workspace_id": WORKSPACE, "owner_principal_id": PRINCIPAL,
                     "kind": "fact", "text": "用户喜欢攀岩", "visibility": "principal", "revision": 1})
    fake.route("POST", f"/internal/v1/memory-candidates/{CAND}:reject", status=204)
    fake.route("DELETE", f"/internal/v1/memory-candidates/{CAND}", status=204)
    return fake


def fake_artifacts() -> FakeUpstream:
    fake = FakeUpstream()
    fake.route("GET", "/health/live", json={"status": "ok", "service": "artifacts"})
    grant = {"url": "http://127.0.0.1:9/grant", "expires_at": "2026-11-20T12:05:00Z",
             "media_type": "text/plain"}
    fake.route("POST", f"/api/v1/artifacts/{ART}/preview", json=grant)
    fake.route("POST", f"/api/v1/artifacts/{ART}/download", json=grant)
    fake.route("GET", f"/internal/v1/workspaces/{WORKSPACE}/files/hello.txt",
               body=b"hello", headers={"Content-Type": "text/plain", "ETag": '"1-abc"'})
    fake.route("PUT", f"/internal/v1/workspaces/{WORKSPACE}/files/hello.txt",
               json={"workspace_id": WORKSPACE, "path": "hello.txt", "revision": 2,
                     "etag": '"2-def"', "sha256": "0" * 64, "size_bytes": 5,
                     "media_type": "text/plain", "updated_by_run_id": RUN,
                     "updated_at": "2026-11-20T12:00:00Z"},
               headers={"ETag": '"2-def"'})
    return fake


# ------------------------------------------------------------ request bodies
def valid_run_spec(**overrides: Any) -> dict[str, Any]:
    spec = {
        "spec_version": "1.0",
        "request_id": REQ,
        "workspace_id": WORKSPACE,
        "principal": {"principal_id": PRINCIPAL, "kind": "user",
                      "scopes": ["run:write", "run:read", "tools:execute"]},
        "run_id": RUN,
        "parent_run_id": None,
        "session_id": SESSION,
        "messages": [{"role": "user", "content": "用中文问候我"}],
        "model": {"name": "fake-chat", "reasoning_effort": "low", "temperature": 0.3},
        "tool_policy": {"allowed_tools": ["read_file"], "approval_policy": "default"},
        "budget": {
            "deadline_at": "2026-11-20T12:10:00Z", "max_elapsed_ms": 600000,
            "max_steps": 6, "max_tool_calls": 4, "max_output_tokens": 1024,
        },
        "idempotency_key": "test-run-key-0001",
        "feature_flags": {"reasoning.raw_internal": False},
        "client": {"name": "gateway-test", "version": "1.0.0", "channel": "test"},
    }
    spec.update(overrides)
    return spec


def valid_tool_call(**overrides: Any) -> dict[str, Any]:
    body = {
        "call_id": CALL,
        "request_id": REQ,
        "run_id": RUN,
        "workspace_id": WORKSPACE,
        "principal": {"principal_id": PRINCIPAL, "kind": "user",
                      "scopes": ["tools:execute", "artifacts:read"]},
        "tool": {"name": "read_file", "version": "1.0.0"},
        "arguments": {"path": "hello.txt"},
        "idempotency_key": f"{RUN}:{CALL}",
        "deadline_at": "2026-11-20T12:10:00Z",
        "timeout_ms": 10000,
        "attempt": 1,
        "approval_ref": None,
    }
    body.update(overrides)
    return body


def memory_search_body(**overrides: Any) -> dict[str, Any]:
    body = {
        "workspace_id": WORKSPACE,
        "query": "回答风格",
        "mode": "keyword",
        "limit": 5,
        "filters": {"kinds": [], "session_id": None, "include_expired": False},
    }
    body.update(overrides)
    return body


def memory_create_body(**overrides: Any) -> dict[str, Any]:
    body = {
        "workspace_id": WORKSPACE,
        "owner_principal_id": PRINCIPAL,
        "kind": "fact",
        "text": "用户喜欢简洁的回答",
        "visibility": "principal",
        "session_id": SESSION,
        "source_run_id": RUN,
    }
    body.update(overrides)
    return body