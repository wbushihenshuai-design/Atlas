"""P05 websocket transport wrap/unwrap + loopback guard. No real connection."""
from __future__ import annotations

import unittest

from services.browser.profile import BrowserError
from services.browser.ws import WebSocketTransport, connect_browser_ws


class FakeWS:
    def __init__(self):
        self.sent = []
        self.incoming = []
        self.closed = False

    async def send(self, data):
        self.sent.append(data)

    async def recv(self):
        return self.incoming.pop(0)

    async def close(self):
        self.closed = True


class WebSocketTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_recv_close(self):
        ws = FakeWS()
        ws.incoming = ['{"id":1}']
        transport = WebSocketTransport(ws)
        await transport.send("hello")
        self.assertEqual(ws.sent, ["hello"])
        self.assertEqual(await transport.recv(), '{"id":1}')
        await transport.close()
        self.assertTrue(ws.closed)


class ConnectGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_loopback_refused(self):
        with self.assertRaises(BrowserError) as ctx:
            await connect_browser_ws(9222, "/devtools/browser/x", host="10.0.0.1")
        self.assertEqual(ctx.exception.code, "FORBIDDEN")

    async def test_empty_ws_path_refused(self):
        with self.assertRaises(BrowserError) as ctx:
            await connect_browser_ws(9222, "")
        self.assertEqual(ctx.exception.code, "CDP_PORT_UNAVAILABLE")
