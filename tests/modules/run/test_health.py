"""Health: live zero-downstream, ready self-only (no recursive ready), status."""
from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from tests.modules.run.support import (
    acall,
    ctx_headers,
    fake_memory,
    fake_model,
    fake_tools,
    make_app,
    make_config,
)


class HealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.model = fake_model()
        self.tools = fake_tools()
        self.memory = fake_memory()
        self.config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
        )
        self.app = make_app(self.config)

    async def asyncTearDown(self):
        await self.app.state.run_service.aclose()
        self._tmp.cleanup()

    async def test_live_zero_downstream(self):
        response = await acall(self.app, "GET", "/health/live")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["service"], "run")
        self.assertIn("version", body)
        self.assertEqual(self.model.requests, [])
        self.assertEqual(self.tools.requests, [])
        self.assertEqual(self.memory.requests, [])

    async def test_ready_self_only_no_downstream_probes(self):
        started = time.monotonic()
        response = await acall(self.app, "GET", "/health/ready")
        elapsed_ms = (time.monotonic() - started) * 1000
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ready")
        self.assertEqual(body["service"], "run")
        self.assertEqual(body["schema_version"], 1)
        self.assertIn("time", body)
        self.assertIn("checks", body)
        for check in body["checks"].values():
            self.assertIn("status", check)
            self.assertIn("latency_ms", check)
        # No downstream was touched (and certainly no recursive /health/ready).
        self.assertEqual(self.model.requests, [])
        self.assertEqual(self.tools.requests, [])
        self.assertEqual(self.memory.requests, [])
        self.assertLess(elapsed_ms, 500)

    async def test_ready_not_ready_when_schema_missing(self):
        connection = sqlite3.connect(self.config.db_path)
        try:
            connection.execute("PRAGMA user_version = 0")
            connection.commit()
        finally:
            connection.close()
        response = await acall(self.app, "GET", "/health/ready")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "not_ready")
        self.assertEqual(response.json()["checks"]["schema"]["status"], "fail")

    async def test_ready_config_error_503(self):
        app = make_app(make_config(self.tmp, model_url=self.model.url))
        # Simulate an invalid env configuration captured at factory time.
        app.state.config_error = "ATLAS_RUN_REPLAY_CAPACITY must be positive"
        try:
            response = await acall(app, "GET", "/health/ready")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["checks"]["config"]["status"], "fail")
        finally:
            await app.state.run_service.aclose()

    async def test_from_env_invalid_config_is_captured_not_raised(self):
        from services.run.service import create_app

        app = create_app(env={"ATLAS_RUN_REPLAY_CAPACITY": "0", "ATLAS_RUN_DB": str(self.tmp / "env.db")})
        try:
            self.assertIsNotNone(app.state.config_error)
            response = await acall(app, "GET", "/health/ready")
            self.assertEqual(response.status_code, 503)
        finally:
            await app.state.run_service.aclose()

    async def test_status_capability_projection_no_secrets_no_paths(self):
        response = await acall(self.app, "GET", "/api/v1/status", headers=ctx_headers())
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["service"], "run")
        self.assertEqual(body["schema_version"], 1)
        self.assertEqual(body["replay_window_seconds"], 3600)
        self.assertEqual(body["replay_capacity"], 10000)
        self.assertIn("feature_flags", body)
        self.assertIn("upstreams", body)
        self.assertIn("runs", body)
        text = response.text
        self.assertNotIn(str(self.tmp), text)  # no absolute host paths
        self.assertNotIn("api_key", text)
        self.assertNotIn("secret", text.lower())

    async def test_status_remote_403(self):
        response = await acall(self.app, "GET", "/api/v1/status", headers=ctx_headers(),
                               client=("203.0.113.7", 40002))
        self.assertEqual(response.status_code, 403)

    async def test_invalid_request_id_rejected_even_on_health(self):
        response = await acall(self.app, "GET", "/health/live", headers={"X-Request-ID": "garbage"})
        # Health is exempt from auth, not from request-id validation: an invalid
        # id is rejected uniformly, never silently swapped (contracts/README.md).
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "VALIDATION_FAILED")

    async def test_unknown_route_envelope_404(self):
        response = await acall(self.app, "GET", "/internal/v1/nope", headers=ctx_headers())
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "NOT_FOUND")
        self.assertIn("x-request-id", response.headers)
