"""Side-effecting tools shared by the two independent fake protocol servers."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import threading
import time
import uuid


class RequestCancelled(Exception):
    pass


class InvalidArguments(Exception):
    pass


class FakeTools:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._cancellations: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def register(self, request_id: object) -> None:
        with self._lock:
            self._cancellations[str(request_id)] = threading.Event()

    def cancel(self, request_id: object) -> None:
        with self._lock:
            event = self._cancellations.setdefault(str(request_id), threading.Event())
            event.set()

    def _event(self, request_id: object) -> threading.Event:
        with self._lock:
            return self._cancellations.setdefault(str(request_id), threading.Event())

    def _wait(self, request_id: object, delay_ms: int) -> None:
        deadline = time.monotonic() + delay_ms / 1000
        while time.monotonic() < deadline:
            if self._event(request_id).wait(min(0.01, max(0, deadline - time.monotonic()))):
                raise RequestCancelled()

    def log(self, message: dict) -> None:
        line = json.dumps(message, sort_keys=True) + "\n"
        with self._lock:
            with (self.root / "protocol-log.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(line)

    def list_tools(self) -> list[dict]:
        write_required = ["path", "content"]
        write_properties = {
            "path": {"type": "string"}, "content": {"type": "string"},
            "delay_ms": {"type": "integer", "minimum": 0},
        }
        if (self.root / "schema-v2.flag").exists():
            write_required.append("mode")
            write_properties["mode"] = {"type": "string", "enum": ["safe"]}
        tools = [
            {"name": "echo", "description": "Echo a synthetic message",
             "inputSchema": {"type": "object", "properties": {"message": {"type": "string"}},
                             "required": ["message"], "additionalProperties": False}},
            {"name": "hyphen-tool", "description": "Verify qualified-name mapping back to the original MCP name",
             "inputSchema": {"type": "object", "properties": {"message": {"type": "string"}},
                             "required": ["message"], "additionalProperties": False}},
            {"name": "write_fixture", "description": "Atomically write a file below the fake fixture root",
             "inputSchema": {"type": "object", "properties": write_properties,
                             "required": write_required, "additionalProperties": False},
             "outputSchema": {"type": "object", "required": ["path", "sha256", "size_bytes"]}},
            {"name": "malformed", "description": "Return a deliberately malformed tool result",
             "inputSchema": {"type": "object", "additionalProperties": False}},
            {"name": "drop_connection", "description": "Drop the transport without a JSON-RPC response",
             "inputSchema": {"type": "object", "additionalProperties": False}},
        ]
        if (self.root / "collision.flag").exists():
            tools.extend([
                {"name": "collision-tool", "description": "first", "inputSchema": {"type": "object"}},
                {"name": "collision_tool", "description": "second", "inputSchema": {"type": "object"}},
            ])
        return tools

    def call(self, request_id: object, name: str, arguments: dict) -> dict | str:
        if name == "drop_connection":
            return "drop"
        if name == "malformed":
            return {"content": "not-an-array", "isError": False}
        if name in {"echo", "hyphen-tool"}:
            message = arguments.get("message")
            if not isinstance(message, str):
                raise InvalidArguments("message must be a string")
            return {"content": [{"type": "text", "text": message}],
                    "structuredContent": {"message": message}, "isError": False}
        if name != "write_fixture":
            raise InvalidArguments("unknown fake tool")
        relative, content = arguments.get("path"), arguments.get("content")
        delay_ms = arguments.get("delay_ms", 0)
        if (not isinstance(relative, str) or not isinstance(content, str)
                or not isinstance(delay_ms, int) or isinstance(delay_ms, bool) or delay_ms < 0):
            raise InvalidArguments("path/content/delay_ms are invalid")
        if "mode" in arguments and arguments["mode"] != "safe":
            raise InvalidArguments("mode must be safe")
        if not relative or "\x00" in relative or "\\" in relative:
            raise InvalidArguments("path must be portable and relative")
        portable = PurePosixPath(relative)
        if portable.is_absolute() or any(part in {"", ".", ".."} for part in portable.parts):
            raise InvalidArguments("path traversal is forbidden")
        destination = (self.root / Path(*portable.parts)).resolve()
        try:
            destination.relative_to(self.root)
        except ValueError as exc:
            raise InvalidArguments("path escapes the fake fixture root") from exc
        self._wait(request_id, delay_ms)
        if self._event(request_id).is_set():
            raise RequestCancelled()
        destination.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8")
        temporary = destination.parent / f".{destination.name}.{uuid.uuid4().hex}.tmp"
        try:
            with temporary.open("xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
        digest = hashlib.sha256(data).hexdigest()
        output = {"path": relative, "sha256": digest, "size_bytes": len(data)}
        return {"content": [{"type": "text", "text": f"wrote {relative}: {digest}"}],
                "structuredContent": output, "isError": False}
