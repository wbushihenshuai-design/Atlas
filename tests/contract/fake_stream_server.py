"""Slow OpenAI-compatible SSE server used by streaming/cancellation tests."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeStreamServer:
    def __init__(self, *, chunks: int = 20, delay: float = 0.03, with_tool_call: bool = False):
        self.chunks = chunks
        self.delay = delay
        self.with_tool_call = with_tool_call
        self.sent_chunks = 0
        self.disconnects = 0
        self.finished_at = None
        self.finished = threading.Event()
        self.disconnected = threading.Event()
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_POST(self):  # noqa: N802 - stdlib handler API
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                try:
                    payload = json.loads(body or b"{}")
                except json.JSONDecodeError:
                    self.send_response(400)
                    self.end_headers()
                    return
                if payload.get("model") == "missing":
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b'{"error":"model missing"}')
                    return

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()

                def emit(delta, finish=None):
                    choice = {"delta": delta}
                    if finish:
                        choice["finish_reason"] = finish
                    self.wfile.write(("data: " + json.dumps({"choices": [choice]}) + "\n\n").encode())
                    self.wfile.flush()

                try:
                    emit({"role": "assistant", "reasoning_content": "reason"})
                    for index in range(fixture.chunks):
                        emit({"content": f"part-{index} "})
                        fixture.sent_chunks += 1
                        time.sleep(fixture.delay)
                    if fixture.with_tool_call:
                        emit({"tool_calls": [{"index": 0, "id": "call_fixture", "type": "function",
                                              "function": {"name": "list_dir", "arguments": ""}}]})
                        emit({"tool_calls": [{"index": 0, "function": {"arguments": '{"path":"."}'}}]})
                        emit({}, "tool_calls")
                    else:
                        emit({}, "stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    fixture.disconnects += 1
                    fixture.disconnected.set()
                finally:
                    fixture.finished_at = time.monotonic()
                    fixture.finished.set()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1/chat/completions"

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
