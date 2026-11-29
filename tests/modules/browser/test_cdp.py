"""P05 target binding + minimal CDP client + bound service actions. Fake transport."""
from __future__ import annotations

import json
import unittest

import pytest

from services.browser.cdp import CDPConnection
from services.browser.profile import BrowserError
from services.browser.service import BrowserService
from services.browser.target import TargetBinding, assert_target


def test_assert_target_match():
    assert_target(TargetBinding("sess", "T1"), "T1")  # must not raise


def test_assert_target_mismatch():
    with pytest.raises(BrowserError) as exc:
        assert_target(TargetBinding("sess", "T1"), "T2")
    assert exc.value.code == "TARGET_MISMATCH"


def test_assert_target_empty():
    with pytest.raises(BrowserError):
        assert_target(TargetBinding("sess", "T1"), "")


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.sent = []
        self.closed = False

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def recv(self):
        return json.dumps(self.responses.pop(0))

    async def close(self):
        self.closed = True


class CDPConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_command_sends_and_returns_result(self):
        transport = FakeTransport([{"id": 1, "result": {"frameId": "f"}}])
        result = await CDPConnection(transport).command("Page.navigate", {"url": "https://x/"})
        self.assertEqual(result, {"frameId": "f"})
        self.assertEqual(transport.sent[0]["method"], "Page.navigate")
        self.assertEqual(transport.sent[0]["id"], 1)

    async def test_command_ignores_protocol_events(self):
        transport = FakeTransport([{"method": "Page.frameNavigated", "params": {}},
                                   {"id": 1, "result": {}}])
        result = await CDPConnection(transport).command("Page.enable")
        self.assertEqual(result, {})

    async def test_command_error_raises(self):
        transport = FakeTransport([{"id": 1, "error": {"message": "bad"}}])
        with self.assertRaises(BrowserError) as ctx:
            await CDPConnection(transport).command("X")
        self.assertEqual(ctx.exception.code, "CDP_ERROR")

    async def test_session_id_is_forwarded(self):
        transport = FakeTransport([{"id": 1, "result": {}}])
        await CDPConnection(transport).command("Page.navigate", {"url": "https://x/"}, session_id="sess")
        self.assertEqual(transport.sent[0]["sessionId"], "sess")


class BrowserServiceTests(unittest.IsolatedAsyncioTestCase):
    def _service(self, responses):
        transport = FakeTransport(responses)
        return BrowserService(CDPConnection(transport), TargetBinding("sess", "T1")), transport

    async def test_navigate_uses_bound_session(self):
        service, transport = self._service([{"id": 1, "result": {"frameId": "f"}}])
        await service.navigate("https://example.com/")
        self.assertEqual(transport.sent[0]["method"], "Page.navigate")
        self.assertEqual(transport.sent[0]["sessionId"], "sess")

    async def test_navigate_refuses_other_target(self):
        service, transport = self._service([])
        with self.assertRaises(BrowserError) as ctx:
            await service.navigate("https://x/", target_id="T2")
        self.assertEqual(ctx.exception.code, "TARGET_MISMATCH")
        self.assertEqual(transport.sent, [])

    async def test_navigate_rejects_non_http(self):
        service, transport = self._service([])
        with self.assertRaises(BrowserError) as ctx:
            await service.navigate("file:///etc/passwd")
        self.assertEqual(ctx.exception.code, "VALIDATION_FAILED")
        self.assertEqual(transport.sent, [])

    async def test_screenshot_bound(self):
        service, transport = self._service([{"id": 1, "result": {"data": "base64"}}])
        result = await service.screenshot()
        self.assertEqual(transport.sent[0]["method"], "Page.captureScreenshot")
        self.assertEqual(result, {"data": "base64"})

    async def test_evaluate_refuses_other_target(self):
        service, transport = self._service([])
        with self.assertRaises(BrowserError):
            await service.evaluate("1+1", target_id="OTHER")
        self.assertEqual(transport.sent, [])
