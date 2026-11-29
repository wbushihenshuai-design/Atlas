"""Authentication negatives and positives: loopback default, remote token, scopes."""
from __future__ import annotations

import json
import unittest

from tests.modules.gateway.support import (
    LOOPBACK_CLIENT,
    PRINCIPAL,
    REMOTE_CLIENT,
    REQ,
    RUN,
    WORKSPACE,
    call,
    fake_m1,
    fake_run,
    make_app,
    valid_run_spec,
)

TOKEN = "test-token-123456"


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.m1 = fake_m1()
        self.run = fake_run()
        self.app = make_app(legacy_url=self.m1.url, run_url=self.run.url, token=TOKEN)

    def assert_error_envelope(self, response, status, code):
        self.assertEqual(response.status_code, status)
        body = response.json()
        self.assertEqual(set(body), {"error"})
        error = body["error"]
        self.assertTrue({"code", "message", "retryable", "request_id"}.issubset(set(error)))
        self.assertEqual(error["code"], code)
        self.assertIsInstance(error["retryable"], bool)
        self.assertRegex(error["request_id"], r"^req_[0-9a-f-]{36}$")
        self.assertTrue(1 <= len(error["message"]) <= 1024)
        return error

    def test_loopback_without_token_is_allowed_by_default(self):
        response = call(self.app, "GET", "/status", client=LOOPBACK_CLIENT)
        self.assertEqual(response.status_code, 200)

    def test_loopback_with_valid_token_is_allowed(self):
        response = call(self.app, "GET", "/status", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(response.status_code, 200)

    def test_loopback_with_wrong_token_is_rejected(self):
        response = call(self.app, "GET", "/status", headers={"Authorization": "Bearer wrong-token"})
        self.assert_error_envelope(response, 401, "UNAUTHENTICATED")
        self.assertFalse(response.json()["error"]["retryable"])

    def test_remote_without_token_rejected_when_unconfigured(self):
        app = make_app(legacy_url=self.m1.url, run_url=self.run.url, token="")
        read = call(app, "GET", "/status", client=REMOTE_CLIENT)
        self.assert_error_envelope(read, 401, "UNAUTHENTICATED")
        write = call(
            app, "POST", "/api/v1/runs", json=valid_run_spec(),
            headers={"Idempotency-Key": "remote-write-key-0001"}, client=REMOTE_CLIENT,
        )
        self.assert_error_envelope(write, 401, "UNAUTHENTICATED")
        self.assertEqual(self.run.requests_to("POST", "/internal/v1/runs"), [])

    def test_remote_with_valid_token_is_allowed(self):
        response = call(self.app, "GET", "/status", headers={"Authorization": f"Bearer {TOKEN}"},
                        client=REMOTE_CLIENT)
        self.assertEqual(response.status_code, 200)

    def test_remote_with_wrong_token_is_rejected(self):
        response = call(self.app, "GET", "/status", headers={"Authorization": "Bearer nope"},
                        client=REMOTE_CLIENT)
        self.assert_error_envelope(response, 401, "UNAUTHENTICATED")

    def test_remote_without_token_rejected_when_configured(self):
        response = call(self.app, "GET", "/status", client=REMOTE_CLIENT)
        self.assert_error_envelope(response, 401, "UNAUTHENTICATED")

    def test_loopback_strict_mode_requires_token(self):
        app = make_app(legacy_url=self.m1.url, token=TOKEN, allow_loopback=False)
        response = call(app, "GET", "/status", client=LOOPBACK_CLIENT)
        self.assert_error_envelope(response, 401, "UNAUTHENTICATED")

    def test_health_endpoints_are_exempt_even_remote(self):
        live = call(self.app, "GET", "/health/live", client=REMOTE_CLIENT)
        self.assertEqual(live.status_code, 200)
        ready = call(self.app, "GET", "/health/ready", client=REMOTE_CLIENT)
        self.assertEqual(ready.status_code, 200)

    def test_static_ui_shell_is_exempt_even_remote(self):
        response = call(self.app, "GET", "/", client=REMOTE_CLIENT)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))

    def test_non_bearer_scheme_is_rejected(self):
        response = call(self.app, "GET", "/status", headers={"Authorization": "Basic abc123"})
        self.assert_error_envelope(response, 401, "UNAUTHENTICATED")

    def test_client_principal_headers_are_never_trusted(self):
        spoof = "usr_ffffffff-ffff-4fff-8fff-ffffffffffff"
        response = call(
            self.app, "POST", "/api/v1/runs", json=valid_run_spec(),
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Idempotency-Key": "test-run-key-0001",
                "X-Request-ID": REQ,
                "X-Principal-ID": spoof,
                "X-Principal-Kind": "service",
                "X-Scopes": "*",
                "X-Workspace-ID": "ws_ffffffff-ffff-4fff-8fff-ffffffffffff",
            },
            client=REMOTE_CLIENT,
        )
        self.assertEqual(response.status_code, 202)
        recorded = self.run.requests_to("POST", "/internal/v1/runs")[0]
        forwarded = json.loads(recorded["body"])
        self.assertEqual(forwarded["principal"]["principal_id"], PRINCIPAL)
        self.assertEqual(forwarded["principal"]["kind"], "user")
        self.assertNotIn("*", forwarded["principal"]["scopes"])
        self.assertEqual(forwarded["workspace_id"], WORKSPACE)
        self.assertEqual(recorded["headers"]["x-principal-id"], PRINCIPAL)
        self.assertNotEqual(recorded["headers"]["x-principal-id"], spoof)

    def test_missing_scope_is_forbidden(self):
        app = make_app(legacy_url=self.m1.url, run_url=self.run.url, token=TOKEN,
                       scopes=("run:read",))
        response = call(
            app, "POST", "/api/v1/runs", json=valid_run_spec(),
            headers={"Idempotency-Key": "scope-test-key-0001"},
        )
        error = self.assert_error_envelope(response, 403, "FORBIDDEN")
        self.assertEqual(error["details"]["required_scope"], "run:write")
        read = call(app, "GET", f"/api/v1/runs/{RUN}")
        self.assertEqual(read.status_code, 200)

    def test_legacy_routes_also_enforce_scopes(self):
        app = make_app(legacy_url=self.m1.url, token=TOKEN, scopes=())
        response = call(app, "GET", "/api/tools")
        self.assert_error_envelope(response, 403, "FORBIDDEN")
        self.assertEqual(self.m1.requests_to("GET", "/api/tools"), [])

    def test_ipv6_loopback_is_recognized(self):
        response = call(self.app, "GET", "/status", client=("::1", 40003))
        self.assertEqual(response.status_code, 200)


if __name__ == "__main__":
    unittest.main()