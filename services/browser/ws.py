"""Websocket CDP transport (P05): connects the minimal CDP client to the browser
endpoint read from DevToolsActivePort. Loopback only. Real-browser connection is
a separate acceptance gate; the wrap/unwrap logic is unit-tested with a fake ws.
"""
from __future__ import annotations

from typing import Any

from services.browser.profile import BrowserError


class WebSocketTransport:
    def __init__(self, ws: Any):
        self._ws = ws

    async def send(self, data: str) -> None:
        await self._ws.send(data)

    async def recv(self) -> str:
        return await self._ws.recv()

    async def close(self) -> None:
        await self._ws.close()


async def connect_browser_ws(port: int, ws_path: str, *, host: str = "127.0.0.1") -> WebSocketTransport:
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise BrowserError("FORBIDDEN", "browser CDP endpoint must be loopback")
    if not ws_path:
        raise BrowserError("CDP_PORT_UNAVAILABLE", "no browser websocket path")
    import websockets

    url = f"ws://{host}:{port}{ws_path}"
    try:
        ws = await websockets.connect(url, max_size=16 * 1024 * 1024)
    except Exception:  # noqa: BLE001 - surface a structured, retryable connect error
        raise BrowserError("CDP_CONNECT_FAILED", "could not connect to browser CDP endpoint",
                           retryable=True) from None
    return WebSocketTransport(ws)
