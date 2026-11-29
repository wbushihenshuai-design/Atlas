"""Desktop + browser proxies: /api/v1/{desktop,browser}/* -> owner /internal/v1/*.

``services/gateway/service.py`` mounts both routers inside ``create_app`` (same as
skills/voice/employees/terminal), so this test only wires the fake owners through
the suite's virtual-port registry: no sockets, no network, no real desktop and no
real browser.

What is pinned here is the proxy contract, not the domain:
- the owner body/status/content-type is relayed verbatim (no re-shaping, no
  re-implementation of desktop/browser logic in the gateway);
- the caller context headers come from the authenticated principal, and
  client-supplied ``X-Principal-ID`` / ``X-Workspace-ID`` never override them;
- an unconfigured upstream answers 503 ``UPSTREAM_UNAVAILABLE`` (fail-closed)
  instead of proxying to a default port that might belong to another service;
- an owner error envelope survives with its code (approvals are not flattened
  into a generic gateway 500).
"""
from __future__ import annotations

import unittest
from typing import Any

import httpx

from services.gateway.config import GatewayConfig
from services.gateway.service import create_app
from tests.modules.gateway.support import (
    FAKE_REGISTRY,
    OTHER_WORKSPACE,
    PRINCIPAL,
    WORKSPACE,
    FakeUpstream,
    call,
    make_config,
)

REQ = "req_019b0000-0000-7000-8000-000000000013"

DESKTOP_CAPS_URL = "/internal/v1/desktop/capabilities"
DESKTOP_OBSERVE_URL = "/internal/v1/desktop/observe"
DESKTOP_SHOT_URL = "/internal/v1/desktop/screenshot"
DESKTOP_ACTION_URL = "/internal/v1/desktop/actions"
BROWSER_CAPS_URL = "/internal/v1/browser/capabilities"
BROWSER_OBSERVE_URL = "/internal/v1/browser/observe"
BROWSER_LAUNCH_URL = "/internal/v1/browser/launch"
BROWSER_ACTION_URL = "/internal/v1/browser/actions"
BROWSER_SHOT_URL = "/internal/v1/browser/screenshot"

CAPS = {
    "platform": "Linux", "session": "x11", "backend": "atspi_xtest",
    "capabilities": ["click", "double_click", "enumerate", "key", "launch",
                     "screenshot", "scroll", "type", "wait"],
    "backend_available": True,
}
OBSERVE = {"backend": "atspi_xtest", "meta": {"nodes": 2},
           "windows": [{"window_id": "0x1", "name": "fixture"}]}
RESULT = {
    "action_id": "act_019b0000-0000-7000-8000-000000000001",
    "status": "succeeded", "observation": {"clicked": True},
    "screenshot": None, "error": None,
}
LAUNCH = {"pid": 4242, "debug_port": 51234, "ws_endpoint": "ws://127.0.0.1:51234/devtools/browser/x",
          "target_id": "T1", "bound": True}
PNG = b"\x89PNG\r\n\x1a\nfake-bytes"


def fake_platform() -> FakeUpstream:
    """Programmable desktop + browser owners on one virtual port."""
    fake = FakeUpstream()
    fake.route("GET", DESKTOP_CAPS_URL, json=CAPS)
    fake.route("GET", DESKTOP_OBSERVE_URL, json=OBSERVE)
    fake.route("GET", DESKTOP_SHOT_URL, body=PNG, headers={"Content-Type": "image/png"})
    fake.route("POST", DESKTOP_ACTION_URL, json=RESULT)
    fake.route("GET", BROWSER_CAPS_URL, json={"backend": "chromium", "capabilities": ["navigate"],
                                             "executable": None})
    fake.route("GET", BROWSER_OBSERVE_URL, json={"url": "about:blank", "title": "", "bound": True,
                                                "screenshot_sha256": None})
    fake.route("POST", BROWSER_LAUNCH_URL, json=LAUNCH)
    fake.route("POST", BROWSER_ACTION_URL, json={"results": [{"kind": "navigate", "ok": True}],
                                                "stopped_at": None})
    fake.route("GET", BROWSER_SHOT_URL, body=PNG, headers={"Content-Type": "image/png"})
    return fake


def _virtual_transport(url: str) -> httpx.AsyncBaseTransport | None:
    """Resolve support.FakeUpstream virtual ports in-process (no real sockets)."""
    fake = FAKE_REGISTRY.get(httpx.URL(url).port)
    return httpx.ASGITransport(app=fake.asgi_app) if fake is not None else None


def make_platform_app(config: GatewayConfig) -> Any:
    return create_app(config=config, transport_factory=_virtual_transport)


class DesktopProxyTests(unittest.TestCase):
    def setUp(self):
        self.owner = fake_platform()
        self.app = make_platform_app(make_config(
            desktop_url=self.owner.url, browser_url=self.owner.url))

    def test_capabilities_relayed_with_principal_context(self):
        response = call(self.app, "GET", "/api/v1/desktop/capabilities",
                        headers={"X-Request-ID": REQ})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), CAPS)
        self.assertEqual(response.headers["x-request-id"], REQ)
        record = self.owner.requests_to("GET", DESKTOP_CAPS_URL)[0]
        self.assertEqual(record["headers"]["x-principal-id"], PRINCIPAL)
        self.assertEqual(record["headers"]["x-workspace-id"], WORKSPACE)
        self.assertEqual(record["body"], b"")

    def test_observe_and_screenshot_read_paths(self):
        observe = call(self.app, "GET", "/api/v1/desktop/observe")
        self.assertEqual(observe.status_code, 200, observe.text)
        self.assertEqual(observe.json(), OBSERVE)
        shot = call(self.app, "GET", "/api/v1/desktop/screenshot")
        self.assertEqual(shot.status_code, 200)
        self.assertEqual(shot.content, PNG)
        self.assertEqual(shot.headers["content-type"], "image/png")

    def test_actions_post_body_is_forwarded_verbatim(self):
        import json as _json
        action = {"action": {"action_id": "act_019b0000-0000-7000-8000-000000000001",
                             "target": {"backend": "atspi_xtest", "window_id": "0x1",
                                        "element_id": None},
                             "kind": "click", "arguments": {}},
                  "approval_ref": None}
        response = call(self.app, "POST", "/api/v1/desktop/actions", json=action,
                        headers={"X-Request-ID": REQ})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), RESULT)
        record = self.owner.requests_to("POST", DESKTOP_ACTION_URL)[0]
        self.assertEqual(_json.loads(record["body"]), action)
        self.assertEqual(record["headers"]["x-principal-id"], PRINCIPAL)

    def test_owner_error_envelope_survives(self):
        self.owner.route("POST", DESKTOP_ACTION_URL, status=403, json={
            "error": {"code": "APPROVAL_REQUIRED", "message": "needs approval",
                      "retryable": False}})
        response = call(self.app, "POST", "/api/v1/desktop/actions", json={"action": {}})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()["error"]["code"], "APPROVAL_REQUIRED")

    def test_internal_alias_reads_same_owner(self):
        response = call(self.app, "GET", "/internal/v1/desktop/capabilities")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), CAPS)

    def test_forged_identity_headers_are_ignored(self):
        forged = {
            "X-Principal-ID": "usr_019b0000-0000-7000-8000-0000000000ff",
            "X-Workspace-ID": OTHER_WORKSPACE,
            "X-Request-ID": REQ,
        }
        response = call(self.app, "GET", "/api/v1/desktop/capabilities", headers=forged)
        self.assertEqual(response.status_code, 200, response.text)
        record = self.owner.requests_to("GET", DESKTOP_CAPS_URL)[0]
        self.assertEqual(record["headers"]["x-principal-id"], PRINCIPAL)
        self.assertEqual(record["headers"]["x-workspace-id"], WORKSPACE)

    def test_unconfigured_upstream_is_fail_closed(self):
        app = make_platform_app(make_config(desktop_url="", browser_url=""))
        response = call(app, "GET", "/api/v1/desktop/capabilities")
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()["error"]["code"], "UPSTREAM_UNAVAILABLE")


class BrowserProxyTests(unittest.TestCase):
    def setUp(self):
        self.owner = fake_platform()
        self.app = make_platform_app(make_config(
            desktop_url=self.owner.url, browser_url=self.owner.url))

    def test_capabilities_read(self):
        response = call(self.app, "GET", "/api/v1/browser/capabilities")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["backend"], "chromium")

    def test_launch_forwards_body_and_returns_session(self):
        import json as _json
        body = {"url": "about:blank", "headless": True}
        response = call(self.app, "POST", "/api/v1/browser/launch", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), LAUNCH)
        record = self.owner.requests_to("POST", BROWSER_LAUNCH_URL)[0]
        self.assertEqual(_json.loads(record["body"]), body)

    def test_actions_and_screenshot_paths(self):
        actions = call(self.app, "POST", "/api/v1/browser/actions",
                       json={"actions": [{"kind": "navigate", "url": "about:blank"}]})
        self.assertEqual(actions.status_code, 200, actions.text)
        self.assertIsNone(actions.json()["stopped_at"])
        shot = call(self.app, "GET", "/api/v1/browser/screenshot")
        self.assertEqual(shot.status_code, 200)
        self.assertEqual(shot.content, PNG)

    def test_not_bound_409_is_relayed(self):
        self.owner.route("GET", BROWSER_OBSERVE_URL, status=409, json={
            "error": {"code": "BROWSER_NOT_BOUND", "message": "no bound target",
                      "retryable": False}})
        response = call(self.app, "GET", "/api/v1/browser/observe")
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["error"]["code"], "BROWSER_NOT_BOUND")