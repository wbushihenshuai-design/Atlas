#!/usr/bin/env python3
"""Real newline-delimited MCP stdio server used by WS3a acceptance tests."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import threading

if __package__:
    from .fake_tools import FakeTools, InvalidArguments, RequestCancelled
else:
    from fake_tools import FakeTools, InvalidArguments, RequestCancelled


class StdioFakeServer:
    def __init__(self, root: Path):
        self.tools = FakeTools(root)
        self.write_lock = threading.Lock()

    def send(self, payload: dict) -> None:
        with self.write_lock:
            sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
            sys.stdout.flush()

    def handle_request(self, message: dict) -> None:
        request_id = message.get("id")
        self.tools.register(request_id)
        try:
            method, params = message.get("method"), message.get("params", {})
            if method == "initialize":
                result = {"protocolVersion": params.get("protocolVersion", "2025-03-26"),
                          "capabilities": {"tools": {"listChanged": True}},
                          "serverInfo": {"name": "ws3a-stdio-fake", "version": "1.0.0"}}
            elif method == "tools/list":
                result = {"tools": self.tools.list_tools()}
            elif method == "tools/call":
                result = self.tools.call(request_id, params.get("name"), params.get("arguments", {}))
                if result == "drop":
                    os._exit(0)
            else:
                self.send({"jsonrpc": "2.0", "id": request_id,
                           "error": {"code": -32601, "message": "method not found"}})
                return
            self.send({"jsonrpc": "2.0", "id": request_id, "result": result})
        except RequestCancelled:
            self.send({"jsonrpc": "2.0", "id": request_id,
                       "error": {"code": -32800, "message": "request cancelled"}})
        except (InvalidArguments, TypeError, AttributeError):
            self.send({"jsonrpc": "2.0", "id": request_id,
                       "error": {"code": -32602, "message": "invalid params"}})
        except Exception:
            self.send({"jsonrpc": "2.0", "id": request_id,
                       "error": {"code": -32603, "message": "fake server internal error"}})

    def serve(self) -> None:
        for line in sys.stdin.buffer:
            try:
                message = json.loads(line)
                if not isinstance(message, dict):
                    continue
            except ValueError:
                continue
            self.tools.log({"method": message.get("method"), "id": message.get("id")})
            if "id" not in message:
                if message.get("method") == "notifications/cancelled":
                    self.tools.cancel(message.get("params", {}).get("requestId"))
                continue
            threading.Thread(target=self.handle_request, args=(message,), daemon=True).start()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    args = parser.parse_args()
    StdioFakeServer(Path(args.root)).serve()


if __name__ == "__main__":
    main()
