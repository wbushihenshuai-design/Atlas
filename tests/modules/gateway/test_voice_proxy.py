"""Voice proxy: /api/v1/voice/{status,models} -> voice owner /internal/v1/voice.

``services/gateway/service.py`` deliberately does NOT mount the voice router
(composition belongs to the parent), so this module test performs the same
composition the deployment does: build the gateway with ``create_app()``, then
``include_router(create_voice_router(state, upstream))``.

The fake voice owner mirrors the ``support.fake_*`` pattern: a programmable
``FakeUpstream`` served on a virtual port through the suite registry (no
sockets, no network, no real service). Everything is in-process and synthetic,
so the run is sanitized: no live voice service, no audio, no inference.
"""
from __future__ import annotations

import unittest
from typing import Any

import httpx

from services.gateway.config import GatewayConfig
from services.gateway.idempotency import IdempotencyStore
from services.gateway.ratelimit import RateLimiter
from services.gateway.service import create_app
from services.gateway.state import GatewayState
from services.gateway.upstream import UpstreamClient
from services.gateway.voice import create_voice_router
from tests.modules.gateway.support import (
    FAKE_REGISTRY,
    OTHER_WORKSPACE,
    PRINCIPAL,
    WORKSPACE,
    FakeUpstream,
    call,
    make_config,
)

REQ = "req_019b0000-0000-7000-8000-000000000012"

STATUS_URL = "/internal/v1/voice/status"
MODELS_URL = "/internal/v1/voice/models"

MANIFEST = {
    "count": 2,
    "models": [
        {"id": "kokoro-tts-v1", "kind": "tts", "license": "Apache-2.0",
         "commercial_ok": True, "sha256": None, "source": None},
        {"id": "parakeet-asr-v1", "kind": "asr", "license": "CC-BY-4.0",
         "commercial_ok": True, "sha256": None, "source": None},
    ],
    "kinds": ["tts", "asr"],
    "licenses": ["Apache-2.0", "CC-BY-4.0"],
    "rights_clean": True,
}
STATUS = {
    "service": "voice", "version": "1.0.0", "schema_version": 1,
    "time": "2026-11-20T12:00:00Z",
    "state": "idle",
    "states": ["idle", "listening", "thinking", "speaking"],
    "enabled": True, "available": True, "reason": None,
    "stages": {"wake": False, "asr": True, "tts": True, "voiceprint": False},
    "manifest": MANIFEST,
    "microphone": {"state": "unknown", "placeholder": True},
    "audio": {"real_audio": False, "inference": False, "mode": "foundation"},
}
MODELS = {
    "service": "voice", "version": "1.0.0", "schema_version": 1,
    "time": "2026-11-20T12:00:00Z",
    "count": MANIFEST["count"],
    "rights_clean": MANIFEST["rights_clean"],
    "licenses": MANIFEST["licenses"],
    "models": MANIFEST["models"],
}


def fake_voice() -> FakeUpstream:
    """Programmable voice owner (same hybrid fake as support.fake_*)."""
    fake = FakeUpstream()
    fake.route("GET", "/health/live", json={"ok": True, "service": "voice"})
    fake.route("GET", STATUS_URL, json=STATUS)
    fake.route("GET", MODELS_URL, json=MODELS)
    return fake


def _virtual_transport(url: str) -> httpx.AsyncBaseTransport | None:
    """Resolve support.FakeUpstream virtual ports in-process (no real sockets)."""
    fake = FAKE_REGISTRY.get(httpx.URL(url).port)
    return httpx.ASGITransport(app=fake.asgi_app) if fake is not None else None


def make_voice_app(config: GatewayConfig) -> Any:
    """Gateway app with the voice router composed in (parent-integration mirror)."""
    app = create_app(config=config, transport_factory=_virtual_transport)
    state = GatewayState(
        config=config, config_error=None,
        idempotency=IdempotencyStore(config.idempotency_ttl_sec),
        limiter=RateLimiter(config.rate_capacity, config.rate_refill_per_sec),
    )
    app.include_router(
        create_voice_router(state, UpstreamClient(config, transport_factory=_virtual_transport))
    )
    return app


class VoiceProxyTests(unittest.TestCase):
    def setUp(self):
        self.voice = fake_voice()
        self.app = self._app()

    def _app(self, **overrides: Any) -> Any:
        return make_voice_app(make_config(voice_url=self.voice.url, **overrides))

    # --------------------------------------------------------------- reads
    def test_status_proxies_payload_with_context_headers(self):
        response = call(self.app, "GET", "/api/v1/voice/status", headers={"X-Request-ID": REQ})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), STATUS)
        self.assertEqual(response.headers["x-request-id"], REQ)
        self.assertEqual(response.headers["content-type"], "application/json")
        record = self.voice.requests_to("GET", STATUS_URL)[0]
        self.assertEqual(record["headers"]["x-principal-id"], PRINCIPAL)
        self.assertEqual(record["headers"]["x-workspace-id"], WORKSPACE)
        self.assertEqual(record["headers"]["x-request-id"], REQ)
        # A read projection never carries a body upstream.
        self.assertEqual(record["body"], b"")

    def test_models_proxies_rights_clean_manifest(self):
        response = call(self.app, "GET", "/api/v1/voice/models", headers={"X-Request-ID": REQ})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), MODELS)
        self.assertTrue(response.json()["rights_clean"])
        self.assertEqual(response.headers["content-type"], "application/json")
        record = self.voice.requests_to("GET", MODELS_URL)[0]
        self.assertEqual(record["headers"]["x-principal-id"], PRINCIPAL)
        self.assertEqual(record["headers"]["x-workspace-id"], WORKSPACE)
        self.assertEqual(record["headers"]["x-request-id"], REQ)

    def test_client_identity_headers_never_override_context(self):
        forged = {
            "X-Principal-ID": "usr_019b0000-0000-7000-8000-0000000000ff",
            "X-Workspace-ID": OTHER_WORKSPACE,
            "X-Request-ID": REQ,
        }
        for path, upstream_path in (
            ("/api/v1/voice/status", STATUS_URL),
            ("/api/v1/voice/models", MODELS_URL),
        ):
            with self.subTest(path=path):
                response = call(self.app, "GET", path, headers=forged)
                self.assertEqual(response.status_code, 200, response.text)
                record = self.voice.requests_to("GET", upstream_path)[0]
                self.assertEqual(record["headers"]["x-principal-id"], PRINCIPAL)
                self.assertEqual(record["headers"]["x-workspace-id"], WORKSPACE)
                self.assertNotIn("000000ff", record["headers"]["x-workspace-id"])

    # ------------------------------------------------------------------ scope
    def test_status_and_models_require_run_read_scope(self):
        app = self._app(scopes=("run:write",))
        for path in ("/api/v1/voice/status", "/api/v1/voice/models"):
            with self.subTest(path=path):
                response = call(app, "GET", path)
                self.assertEqual(response.status_code, 403)
                error = response.json()["error"]
                self.assertEqual(error["code"], "FORBIDDEN")
                self.assertEqual(error["details"]["required_scope"], "run:read")
        self.assertEqual(self.voice.requests, [])

    def test_scope_is_enforced_before_the_fail_closed_upstream_check(self):
        # Unconfigured upstream + missing scope: the client sees the scope error,
        # never a 503 (authorization is the outer boundary).
        app = make_voice_app(make_config(scopes=()))
        response = call(app, "GET", "/api/v1/voice/status")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "FORBIDDEN")

    # --------------------------------------------------------------- failures
    def test_owner_error_envelope_is_preserved(self):
        self.voice.route("GET", MODELS_URL, status=404, json={"error": {
            "code": "NOT_FOUND", "message": "voice manifest is not available",
            "retryable": False,
            "request_id": "req_upstream00000000-0000-7000-8000-000000000000",
        }})
        response = call(self.app, "GET", "/api/v1/voice/models", headers={"X-Request-ID": REQ})
        self.assertEqual(response.status_code, 404)
        error = response.json()["error"]
        self.assertEqual(error["code"], "NOT_FOUND")
        self.assertEqual(error["message"], "voice manifest is not available")
        # The gateway rebinds request_id to the current request (never the owner's).
        self.assertEqual(error["request_id"], REQ)
        self.assertEqual(response.headers["x-request-id"], REQ)

    def test_owner_5xx_normalizes_to_503_without_leaking_the_body(self):
        secret = "traceback: /srv/host-only/voice-manifest.json"
        self.voice.route("GET", STATUS_URL, status=500, body=secret.encode("utf-8"))
        response = call(self.app, "GET", "/api/v1/voice/status")
        self.assertEqual(response.status_code, 503)
        error = response.json()["error"]
        self.assertEqual(error["code"], "UPSTREAM_UNAVAILABLE")
        self.assertTrue(error["retryable"])
        self.assertNotIn("host-only", response.text)

    def test_owner_retry_after_survives_failure_mapping(self):
        self.voice.route("GET", STATUS_URL, status=429,
                         json={"error": {"code": "RATE_LIMITED", "message": "slow down",
                                         "retryable": True}},
                         headers={"Retry-After": "5"})
        response = call(self.app, "GET", "/api/v1/voice/status")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["retry-after"], "5")
        self.assertEqual(response.json()["error"]["code"], "RATE_LIMITED")

    def test_unconfigured_voice_upstream_is_503(self):
        app = make_voice_app(make_config())  # voice_url defaults to ""
        for path in ("/api/v1/voice/status", "/api/v1/voice/models"):
            with self.subTest(path=path):
                response = call(app, "GET", path)
                self.assertEqual(response.status_code, 503)
                error = response.json()["error"]
                self.assertEqual(error["code"], "UPSTREAM_UNAVAILABLE")
                self.assertTrue(error["retryable"])
                self.assertIn("voice", error["message"])
        self.assertEqual(self.voice.requests, [])

    # ------------------------------------------------------------------ config
    def test_voice_url_config_default_env_override_and_frozen_health_set(self):
        self.assertEqual(GatewayConfig().voice_url, "")
        self.assertEqual(GatewayConfig.from_env({}).voice_url, "")
        self.assertEqual(
            GatewayConfig.from_env({
                "ATLAS_GATEWAY_VOICE_URL": "http://127.0.0.1:8107",
            }).voice_url,
            "http://127.0.0.1:8107",
        )
        # Frozen health contract: voice is configured but never a ready/status
        # upstream entry (the parent deployment owns that decision).
        configured = GatewayConfig(voice_url="http://127.0.0.1:8107")
        self.assertNotIn("voice", configured.upstreams())
        self.assertEqual(
            set(configured.upstreams()), {"legacy", "run", "model", "tools", "memory", "artifacts"},
        )


if __name__ == "__main__":
    unittest.main()