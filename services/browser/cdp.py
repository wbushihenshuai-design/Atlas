"""Minimal CDP client over an injectable transport (P05, platform-agnostic).

The transport is a websocket-like async send/recv/close; tests inject a fake. The
real launcher (per-OS Chromium + dedicated profile) connects this to the browser
endpoint read from DevToolsActivePort. Only loopback endpoints are permitted.
"""
from __future__ import annotations

import json
from typing import Any, Protocol

from services.browser.profile import BrowserError


class CDPTransport(Protocol):
    async def send(self, data: str) -> None: ...
    async def recv(self) -> str: ...
    async def close(self) -> None: ...


class CDPConnection:
    def __init__(self, transport: CDPTransport):
        self._transport = transport
        self._next_id = 0

    async def command(self, method: str, params: dict[str, Any] | None = None,
                      *, session_id: str | None = None) -> dict[str, Any]:
        self._next_id += 1
        message: dict[str, Any] = {"id": self._next_id, "method": method, "params": params or {}}
        if session_id:
            message["sessionId"] = session_id
        await self._transport.send(json.dumps(message))
        while True:
            data = json.loads(await self._transport.recv())
            if data.get("id") == self._next_id:
                if "error" in data:
                    raise BrowserError("CDP_ERROR", str(data["error"].get("message", "cdp error")))
                return data.get("result", {})
            # Protocol events (no matching id) are not consumed by this minimal client.

    async def close(self) -> None:
        await self._transport.close()
