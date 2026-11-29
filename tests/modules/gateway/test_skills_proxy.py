"""Skills proxy: /api/v1/skills -> skills owner /internal/v1/skills.

``services/gateway/service.py`` deliberately does NOT mount the skills router
(composition belongs to the parent), so this module test performs the same
composition the deployment does: build the gateway with ``create_app()``, then
``include_router(create_skills_router(state, upstream))``.

The fake skills owner mirrors the ``support.fake_*`` pattern: a programmable
``FakeUpstream`` served on a virtual port through the suite registry (no
sockets, no network, no real service).
"""
from __future__ import annotations

import json
import unittest
from typing import Any

import httpx

from services.gateway.config import GatewayConfig
from services.gateway.idempotency import IdempotencyStore
from services.gateway.ratelimit import RateLimiter
from services.gateway.service import create_app
from services.gateway.skills import create_skills_router
from services.gateway.state import GatewayState
from services.gateway.upstream import UpstreamClient
from tests.modules.gateway.support import (
    FAKE_REGISTRY,
    OTHER_WORKSPACE,
    PRINCIPAL,
    WORKSPACE,
    FakeUpstream,
    call,
    make_config,
)

SKILL = "plugin-ops/pdf-tools"
REQ = "req_019b0000-0000-7000-8000-000000000011"
APPROVER = "usr_019b0000-0000-7000-8000-000000000021"

SKILL_SUMMARY = {
    "name": SKILL, "version": "1.2.0", "enabled": False,
    "description": "PDF 工具集", "permissions": ["fs:read"],
    "installed_at": "2026-11-20T12:00:00Z", "updated_at": "2026-11-20T12:00:00Z",
}
INVENTORY = {"skills": [SKILL_SUMMARY], "installed": 1, "enabled": 0}
DETAIL = {**SKILL_SUMMARY, "status": "installed", "commit": "0" * 40}
DETAILS_URL = f"/internal/v1/skills/{SKILL}"


def fake_skills() -> FakeUpstream:
    """Programmable skills owner (same hybrid fake as support.fake_*)."""
    fake = FakeUpstream()
    fake.route("GET", "/health/live", json={"ok": True, "service": "skills"})
    fake.route("GET", "/internal/v1/skills", json=INVENTORY)
    fake.route("GET", DETAILS_URL, json=DETAIL)

    def toggle(record: dict[str, Any]) -> dict[str, Any]:
        enabled = json.loads(record["body"])["enabled"]
        return {"json": {**DETAIL, "enabled": enabled}}

    fake.route("POST", f"{DETAILS_URL}/toggle", respond=toggle)
    fake.route("POST", f"{DETAILS_URL}/confirm", json={**DETAIL, "enabled": True})
    return fake


def _virtual_transport(url: str) -> httpx.AsyncBaseTransport | None:
    """Resolve support.FakeUpstream virtual ports in-process (no real sockets)."""
    fake = FAKE_REGISTRY.get(httpx.URL(url).port)
    return httpx.ASGITransport(app=fake.asgi_app) if fake is not None else None


def make_skills_app(config: GatewayConfig) -> Any:
    """Gateway app with the skills router composed in (parent-integration mirror)."""
    app = create_app(config=config, transport_factory=_virtual_transport)
    state = GatewayState(
        config=config, config_error=None,
        idempotency=IdempotencyStore(config.idempotency_ttl_sec),
        limiter=RateLimiter(config.rate_capacity, config.rate_refill_per_sec),
    )
    app.include_router(
        create_skills_router(state, UpstreamClient(config, transport_factory=_virtual_transport))
    )
    return app


class SkillsProxyTests(unittest.TestCase):
    def setUp(self):
        self.skills = fake_skills()
        self.app = self._app()

    def _app(self, **overrides: Any) -> Any:
        return make_skills_app(make_config(skills_url=self.skills.url, **overrides))

    # --------------------------------------------------------------- reads
    def test_list_proxies_inventory_with_context_headers(self):
        response = call(self.app, "GET", "/api/v1/skills", headers={"X-Request-ID": REQ})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), INVENTORY)
        self.assertEqual(response.headers["x-request-id"], REQ)
        record = self.skills.requests_to("GET", "/internal/v1/skills")[0]
        self.assertEqual(record["headers"]["x-principal-id"], PRINCIPAL)
        self.assertEqual(record["headers"]["x-workspace-id"], WORKSPACE)
        self.assertEqual(record["headers"]["x-request-id"], REQ)

    def test_detail_proxies_nested_skill_name(self):
        response = call(self.app, "GET", f"/api/v1/skills/{SKILL}", headers={"X-Request-ID": REQ})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), DETAIL)
        self.assertEqual(response.headers["content-type"], "application/json")
        record = self.skills.requests_to("GET", DETAILS_URL)[0]
        self.assertEqual(record["headers"]["x-principal-id"], PRINCIPAL)

    def test_client_identity_headers_never_override_context(self):
        response = call(self.app, "GET", "/api/v1/skills", headers={
            "X-Principal-ID": "usr_019b0000-0000-7000-8000-0000000000ff",
            "X-Workspace-ID": OTHER_WORKSPACE,
            "X-Request-ID": REQ,
        })
        self.assertEqual(response.status_code, 200, response.text)
        record = self.skills.requests_to("GET", "/internal/v1/skills")[0]
        self.assertEqual(record["headers"]["x-principal-id"], PRINCIPAL)
        self.assertEqual(record["headers"]["x-workspace-id"], WORKSPACE)
        self.assertNotIn("000000ff", record["headers"]["x-workspace-id"])

    # ---------------------------------------------------------------- writes
    def test_toggle_forwards_enabled_body_and_status(self):
        response = call(self.app, "POST", f"/api/v1/skills/{SKILL}/toggle",
                        json={"enabled": False}, headers={"X-Request-ID": REQ})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {**DETAIL, "enabled": False})
        record = self.skills.requests_to("POST", f"{DETAILS_URL}/toggle")[0]
        self.assertEqual(json.loads(record["body"]), {"enabled": False})
        self.assertEqual(record["headers"]["content-type"], "application/json")
        self.assertEqual(record["headers"]["x-request-id"], REQ)
        self.assertEqual(record["headers"]["x-workspace-id"], WORKSPACE)

    def test_confirm_forwards_approver_body(self):
        response = call(self.app, "POST", f"/api/v1/skills/{SKILL}/confirm",
                        json={"approver": APPROVER}, headers={"X-Request-ID": REQ})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["enabled"])
        record = self.skills.requests_to("POST", f"{DETAILS_URL}/confirm")[0]
        self.assertEqual(json.loads(record["body"]), {"approver": APPROVER})
        self.assertEqual(record["headers"]["x-principal-id"], PRINCIPAL)

    # ------------------------------------------------------------------ scope
    def test_list_and_detail_require_run_read_scope(self):
        app = self._app(scopes=("run:write",))
        for path in ("/api/v1/skills", f"/api/v1/skills/{SKILL}"):
            with self.subTest(path=path):
                response = call(app, "GET", path)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()["error"]["code"], "FORBIDDEN")
                self.assertEqual(response.json()["error"]["details"]["required_scope"], "run:read")
        self.assertEqual(self.skills.requests, [])

    def test_toggle_requires_run_write_scope(self):
        app = self._app(scopes=("run:read",))
        response = call(app, "POST", f"/api/v1/skills/{SKILL}/toggle", json={"enabled": True})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["details"]["required_scope"], "run:write")
        self.assertEqual(self.skills.requests, [])

    def test_confirm_requires_run_write_scope(self):
        app = self._app(scopes=("run:read",))
        response = call(app, "POST", f"/api/v1/skills/{SKILL}/confirm", json={"approver": APPROVER})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["details"]["required_scope"], "run:write")
        self.assertEqual(self.skills.requests, [])

    # --------------------------------------------------------------- failures
    def test_owner_error_envelope_is_preserved(self):
        self.skills.route("GET", DETAILS_URL, status=404, json={"error": {
            "code": "NOT_FOUND", "message": "skill is not installed", "retryable": False,
            "request_id": "req_upstream00000000-0000-7000-8000-000000000000",
        }})
        response = call(self.app, "GET", f"/api/v1/skills/{SKILL}", headers={"X-Request-ID": REQ})
        self.assertEqual(response.status_code, 404)
        error = response.json()["error"]
        self.assertEqual(error["code"], "NOT_FOUND")
        self.assertEqual(error["message"], "skill is not installed")
        # The gateway rebinds request_id to the current request (never the owner's).
        self.assertEqual(error["request_id"], REQ)
        self.assertEqual(response.headers["x-request-id"], REQ)

    def test_owner_5xx_normalizes_to_503_without_leaking_the_body(self):
        secret = "traceback: /srv/host-only/skills.db"
        self.skills.route("POST", f"{DETAILS_URL}/toggle", status=500, body=secret.encode("utf-8"))
        response = call(self.app, "POST", f"/api/v1/skills/{SKILL}/toggle", json={"enabled": True})
        self.assertEqual(response.status_code, 503)
        error = response.json()["error"]
        self.assertEqual(error["code"], "UPSTREAM_UNAVAILABLE")
        self.assertTrue(error["retryable"])
        self.assertNotIn("host-only", response.text)

    def test_owner_retry_after_survives_failure_mapping(self):
        self.skills.route("POST", f"{DETAILS_URL}/confirm", status=429,
                          json={"error": {"code": "RATE_LIMITED", "message": "slow down",
                                          "retryable": True}},
                          headers={"Retry-After": "7"})
        response = call(self.app, "POST", f"/api/v1/skills/{SKILL}/confirm",
                        json={"approver": APPROVER})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["retry-after"], "7")
        self.assertEqual(response.json()["error"]["code"], "RATE_LIMITED")

    def test_skills_url_config_default_and_env_override(self):
        self.assertEqual(GatewayConfig().skills_url, "")
        self.assertEqual(GatewayConfig.from_env({}).skills_url, "")
        self.assertEqual(
            GatewayConfig.from_env({
                "ATLAS_GATEWAY_SKILLS_URL": "http://127.0.0.1:8106",
            }).skills_url,
            "http://127.0.0.1:8106",
        )

    def test_unconfigured_skills_upstream_is_503(self):
        app = make_skills_app(make_config())  # skills_url defaults to ""
        listed = call(app, "GET", "/api/v1/skills")
        self.assertEqual(listed.status_code, 503)
        self.assertEqual(listed.json()["error"]["code"], "UPSTREAM_UNAVAILABLE")
        self.assertTrue(listed.json()["error"]["retryable"])
        toggled = call(app, "POST", f"/api/v1/skills/{SKILL}/toggle", json={"enabled": True})
        self.assertEqual(toggled.status_code, 503)
        self.assertEqual(self.skills.requests, [])


if __name__ == "__main__":
    unittest.main()