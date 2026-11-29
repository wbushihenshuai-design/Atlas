"""Configuration loading: defaults, env/file precedence, validation, secret hygiene."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from services.gateway.config import GatewayConfig
from services.gateway.service import create_app
from tests.modules.gateway.support import REMOTE_CLIENT, call, fake_m1


class ConfigLoadingTests(unittest.TestCase):
    def test_defaults_are_loopback_safe(self):
        config = GatewayConfig.from_env({})
        self.assertEqual(config.legacy_url, "http://127.0.0.1:8100")
        self.assertTrue(config.allow_loopback)
        self.assertFalse(config.token_configured)
        self.assertFalse(config.feature_flags["reasoning.raw_internal"])
        self.assertNotIn("reasoning:read", config.scopes)
        self.assertEqual(config.ready_timeout_ms, 500)

    def test_env_overrides(self):
        config = GatewayConfig.from_env({
            "ATLAS_GATEWAY_TOKEN": "env-token",
            "ATLAS_GATEWAY_LEGACY_URL": "http://127.0.0.1:9999/",
            "ATLAS_GATEWAY_ALLOW_LOOPBACK": "0",
            "ATLAS_GATEWAY_RATE_CAPACITY": "10",
            "ATLAS_GATEWAY_SCOPES": "run:read, memory:read",
            "ATLAS_GATEWAY_FEATURE_FLAGS": '{"reasoning.raw_internal": true}',
        })
        self.assertEqual(config.token, "env-token")
        self.assertEqual(config.legacy_url, "http://127.0.0.1:9999/")
        self.assertFalse(config.allow_loopback)
        self.assertEqual(config.rate_capacity, 10.0)
        self.assertEqual(config.scopes, ("run:read", "memory:read"))
        self.assertTrue(config.feature_flags["reasoning.raw_internal"])

    def test_json_file_then_env_precedence(self):
        with tempfile.TemporaryDirectory(prefix="atlas-gateway-cfg-") as tmp:
            path = Path(tmp) / "gateway.json"
            path.write_text(json.dumps({
                "token": "file-token", "legacy_url": "http://file:1", "rate_capacity": 5,
            }), encoding="utf-8")
            config = GatewayConfig.from_env({
                "ATLAS_GATEWAY_CONFIG": str(path),
                "ATLAS_GATEWAY_TOKEN": "env-token",
            })
            self.assertEqual(config.token, "env-token")
            self.assertEqual(config.legacy_url, "http://file:1")
            self.assertEqual(config.rate_capacity, 5.0)

    def test_unknown_keys_and_bad_values_are_rejected(self):
        for env in (
            {"ATLAS_GATEWAY_NOPE": "1"},
            {"ATLAS_GATEWAY_ALLOW_LOOPBACK": "maybe"},
            {"ATLAS_GATEWAY_RATE_CAPACITY": "abc"},
            {"ATLAS_GATEWAY_READY_TIMEOUT_MS": "501"},
            {"ATLAS_GATEWAY_FEATURE_FLAGS": '{"x": 1}'},
        ):
            with self.assertRaises(ValueError, msg=env):
                GatewayConfig.from_env(env)

    def test_token_never_leaks_into_repr_or_public_dict(self):
        config = GatewayConfig(token="super-secret")
        self.assertNotIn("super-secret", repr(config))
        public = config.public_dict()
        self.assertNotIn("super-secret", json.dumps(public))
        self.assertNotIn("token", public)
        self.assertTrue(public["token_configured"])
        self.assertNotIn("ui_path", public)

    def test_create_app_with_env_token_authenticates_remote(self):
        m1 = fake_m1().start_real()
        self.addCleanup(m1.stop_real)
        app = create_app(env={
            "ATLAS_GATEWAY_TOKEN": "env-secret-token",
            "ATLAS_GATEWAY_LEGACY_URL": m1.url,
            "ATLAS_GATEWAY_RUN_URL": "", "ATLAS_GATEWAY_MODEL_URL": "",
            "ATLAS_GATEWAY_TOOLS_URL": "", "ATLAS_GATEWAY_MEMORY_URL": "",
            "ATLAS_GATEWAY_ARTIFACTS_URL": "",
        })
        denied = call(app, "GET", "/status", client=REMOTE_CLIENT)
        self.assertEqual(denied.status_code, 401)
        allowed = call(app, "GET", "/status", client=REMOTE_CLIENT,
                       headers={"Authorization": "Bearer env-secret-token"})
        self.assertEqual(allowed.status_code, 200)


if __name__ == "__main__":
    unittest.main()