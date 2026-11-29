"""Gateway test-connection proxy: POST /internal/v1/model/test-connection -> model owner."""
from __future__ import annotations

import unittest

from tests.modules.gateway.support import PRINCIPAL, WORKSPACE, FakeUpstream, call, make_app

REQ = "req_019b0000-0000-7000-8000-000000000014"
PROBE_OK = {"ok": True, "chat_ok": True, "tools_ok": True, "model": "m",
            "latency_ms": 100, "tool_call_observed": True}


class ModelProbeProxyTests(unittest.TestCase):
    def setUp(self):
        self.model = FakeUpstream()
        self.model.route("POST", "/internal/v1/model/test-connection", json=PROBE_OK)
        self.app = make_app(model_url=self.model.url)

    def test_probe_proxies_with_context(self):
        response = call(self.app, "POST", "/internal/v1/model/test-connection",
                        json={"model": "m"}, headers={"X-Request-ID": REQ})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), PROBE_OK)
        record = self.model.requests_to("POST", "/internal/v1/model/test-connection")[0]
        self.assertEqual(record["headers"]["x-principal-id"], PRINCIPAL)
        self.assertEqual(record["headers"]["x-workspace-id"], WORKSPACE)

    def test_api_alias_proxies(self):
        response = call(self.app, "POST", "/api/v1/model/test-connection", json={})
        self.assertEqual(response.status_code, 200)

    def test_tools_unsupported_preserved(self):
        self.model.route("POST", "/internal/v1/model/test-connection",
                         json={"ok": False, "chat_ok": True, "tools_ok": False,
                               "error_code": "tools_unsupported"})
        response = call(self.app, "POST", "/internal/v1/model/test-connection", json={})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["tools_ok"])


if __name__ == "__main__":
    unittest.main()
