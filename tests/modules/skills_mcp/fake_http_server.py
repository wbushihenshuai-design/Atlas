#!/usr/bin/env python3
"""Real loopback Streamable HTTP MCP server with JSON and SSE responses."""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import threading
import uuid

if __package__:
    from .fake_tools import FakeTools, InvalidArguments, RequestCancelled
else:
    from fake_tools import FakeTools, InvalidArguments, RequestCancelled


class FakeHTTPHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send(self, status: int, payload: dict | None, *, session: str | None = None) -> None:
        if payload is None:
            self.send_response(status)
            if session:
                self.send_header("Mcp-Session-Id", session)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.server.sse:  # type: ignore[attr-defined]
            body = f"event: message\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()
            content_type = "text/event-stream"
        else:
            body = json.dumps(payload, separators=(",", ":")).encode()
            content_type = "application/json"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if session:
            self.send_header("Mcp-Session-Id", session)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > 1024 * 1024:
                self._send(400, None)
                return
            message = json.loads(self.rfile.read(length))
            if not isinstance(message, dict):
                raise ValueError()
        except (ValueError, json.JSONDecodeError):
            self._send(400, None)
            return
        self.server.tools.log({"method": message.get("method"), "id": message.get("id")})  # type: ignore[attr-defined]
        session = self.headers.get("Mcp-Session-Id")
        if "id" not in message:
            if message.get("method") == "notifications/cancelled":
                self.server.tools.cancel(message.get("params", {}).get("requestId"))  # type: ignore[attr-defined]
            self._send(202, None)
            return
        request_id = message["id"]
        method, params = message.get("method"), message.get("params", {})
        if method == "initialize":
            session = uuid.uuid4().hex
            self.server.sessions.add(session)  # type: ignore[attr-defined]
        elif session not in self.server.sessions:  # type: ignore[attr-defined]
            self._send(404, {"jsonrpc": "2.0", "id": request_id,
                             "error": {"code": -32001, "message": "session not found"}})
            return
        self.server.tools.register(request_id)  # type: ignore[attr-defined]
        try:
            if method == "initialize":
                result = {"protocolVersion": params.get("protocolVersion", "2025-03-26"),
                          "capabilities": {"tools": {"listChanged": True}},
                          "serverInfo": {"name": "ws3a-http-fake", "version": "1.0.0"}}
            elif method == "tools/list":
                result = {"tools": self.server.tools.list_tools()}  # type: ignore[attr-defined]
            elif method == "tools/call":
                result = self.server.tools.call(request_id, params.get("name"), params.get("arguments", {}))  # type: ignore[attr-defined]
                if result == "drop":
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                    return
            else:
                self._send(200, {"jsonrpc": "2.0", "id": request_id,
                                 "error": {"code": -32601, "message": "method not found"}}, session=session)
                return
            self._send(200, {"jsonrpc": "2.0", "id": request_id, "result": result}, session=session)
        except RequestCancelled:
            self._send(200, {"jsonrpc": "2.0", "id": request_id,
                             "error": {"code": -32800, "message": "request cancelled"}}, session=session)
        except (InvalidArguments, TypeError, AttributeError):
            self._send(200, {"jsonrpc": "2.0", "id": request_id,
                             "error": {"code": -32602, "message": "invalid params"}}, session=session)
        except (BrokenPipeError, ConnectionError, OSError):
            return
        except Exception:
            self._send(200, {"jsonrpc": "2.0", "id": request_id,
                             "error": {"code": -32603, "message": "fake server internal error"}}, session=session)


class LocalFakeMCPServer:
    """In-process listener harness; bytes still cross a real TCP connection."""

    def __init__(self, root: str | Path, *, sse: bool = False):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeHTTPHandler)
        self.server.daemon_threads = True
        self.server.tools = FakeTools(root)  # type: ignore[attr-defined]
        self.server.sessions = set()  # type: ignore[attr-defined]
        self.server.sse = sse  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        host, port = self.server.server_address
        return f"http://{host}:{port}/mcp"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def __enter__(self) -> "LocalFakeMCPServer":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--sse", action="store_true")
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeHTTPHandler)
    server.tools = FakeTools(args.root)  # type: ignore[attr-defined]
    server.sessions = set()  # type: ignore[attr-defined]
    server.sse = args.sse  # type: ignore[attr-defined]
    print(f"http://127.0.0.1:{server.server_address[1]}/mcp", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
