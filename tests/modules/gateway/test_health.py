"""Health endpoints: live isolation, bounded ready probes, no recursion, status."""
from __future__ import annotations

import time
import unittest

from tests.modules.gateway.support import (
    GOLDEN_STATUS,
    REMOTE_CLIENT,
    call,
    closed_port_url,
    fake_m1,
    fake_run,
    make_app,
    make_config,
    FakeUpstream,
)
from services.gateway.service import create_app


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.m1 = fake_m1()
        self.run = fake_run()
        self.app = make_app(legacy_url=self.m1.url, run_url=self.run.url)

    def test_live_never_touches_downstream(self):
        response = call(self.app, "GET", "/health/live")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["service"], "gateway")
        self.assertIn("version", body)
        self.assertEqual(self.m1.requests, [])
        self.assertEqual(self.run.requests, [])

    def test_ready_all_up_and_no_recursive_ready_calls(self):
        response = call(self.app, "GET", "/health/ready")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["service"], "gateway")
        self.assertEqual(body["schema_version"], "1")
        self.assertIn("version", body)
        self.assertIn("time", body)
        self.assertEqual(set(body["checks"]), {"legacy", "run"})
        for check in body["checks"].values():
            self.assertEqual(check["status"], "ok")
            self.assertGreaterEqual(check["latency_ms"], 0)
        for fake in (self.m1, self.run):
            self.assertTrue(fake.requests)
            for record in fake.requests:
                self.assertEqual(record["path"], "/health/live", "ready must never call downstream /health/ready")

    def test_ready_degraded_when_one_upstream_down(self):
        app = make_app(legacy_url=self.m1.url, run_url=closed_port_url())
        response = call(app, "GET", "/health/ready")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(body["checks"]["legacy"]["status"], "ok")
        self.assertEqual(body["checks"]["run"]["status"], "error")
        self.assertIn("error", body["checks"]["run"])

    def test_ready_not_ready_when_all_upstreams_down(self):
        app = make_app(legacy_url=closed_port_url(), run_url=closed_port_url())
        response = call(app, "GET", "/health/ready")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "not_ready")

    def test_ready_probe_latency_is_bounded(self):
        slow = FakeUpstream()

        def slow_live(handler, record):
            # Stay silent past the probe budget, then close WITHOUT writing:
            # writing into a connection the probe already timed out can deadlock
            # Windows proactor close (pending recv vs blocked send).
            time.sleep(0.5)

        slow.route("GET", "/health/live", handler=slow_live)
        slow.start_real()
        self.addCleanup(slow.stop_real)
        app = make_app(legacy_url=slow.url, run_url=self.run.url, ready_timeout_ms=200)
        started = time.monotonic()
        response = call(app, "GET", "/health/ready")
        elapsed = time.monotonic() - started
        self.assertEqual(response.status_code, 200)
        check = response.json()["checks"]["legacy"]
        self.assertEqual(check["status"], "error")
        self.assertLess(check["latency_ms"], 500)
        self.assertLess(elapsed, 1.5, "ready must not wait for the slow downstream")

    def test_ready_with_no_upstreams_configured_is_ok(self):
        app = make_app()
        response = call(app, "GET", "/health/ready")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")
        self.assertEqual(response.json()["checks"], {})

    def test_v1_status_requires_authentication(self):
        response = call(self.app, "GET", "/api/v1/status", client=REMOTE_CLIENT)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"]["code"], "UNAUTHENTICATED")

    def test_v1_status_shape_and_no_secret_or_path_leak(self):
        app = make_app(legacy_url=self.m1.url, run_url=self.run.url, token="super-secret-token-value")
        response = call(app, "GET", "/api/v1/status")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["service"], "gateway")
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["schema_version"], "1")
        self.assertEqual(body["replay_window_seconds"], 3600)
        self.assertEqual(body["replay_capacity"], 10000)
        self.assertIn("reasoning.raw_internal", body["feature_flags"])
        self.assertFalse(body["feature_flags"]["reasoning.raw_internal"])
        self.assertEqual(body["upstreams"], {"legacy": "ok", "run": "ok"})
        self.assertIn("time", body)
        text = response.text
        self.assertNotIn("super-secret-token-value", text)
        self.assertNotIn("ui_path", text)
        self.assertNotIn("D:\\", text)
        self.assertNotIn("/home/", text)

    def test_v1_status_degraded_when_upstream_down(self):
        app = make_app(legacy_url=self.m1.url, run_url=closed_port_url())
        response = call(app, "GET", "/api/v1/status")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "degraded")
        self.assertEqual(response.json()["upstreams"]["run"], "error")

    def test_invalid_config_degrades_ready_and_blocks_api(self):
        app = create_app(env={"ATLAS_GATEWAY_UPSTREAM_TIMEOUT_MS": "not-a-number"})
        ready = call(app, "GET", "/health/ready")
        self.assertEqual(ready.status_code, 503)
        self.assertEqual(ready.json()["status"], "not_ready")
        self.assertEqual(ready.json()["checks"]["config"]["status"], "error")
        live = call(app, "GET", "/health/live")
        self.assertEqual(live.status_code, 200)
        api = call(app, "GET", "/status")
        self.assertEqual(api.status_code, 500)
        self.assertEqual(api.json()["error"]["code"], "INTERNAL")

    def test_ready_timeout_config_above_500ms_is_rejected(self):
        with self.assertRaises(ValueError):
            make_config(ready_timeout_ms=501)


class LegacyHealthFallbackTests(unittest.TestCase):
    """Integration decision 2026-11-22: frozen M1 has /status but no /health/live.

    The gateway (legacy adapter per compatibility.md) falls back to /status for
    the legacy upstream only, within the same <= 500ms probe budget. v1
    upstreams keep the uniform /health/live probe with no fallback.
    """

    def test_legacy_404_falls_back_to_status_ok(self):
        legacy = FakeUpstream()  # no /health/live route -> 404, like frozen M1
        legacy.route("GET", "/status", json=GOLDEN_STATUS)
        run = fake_run()
        app = make_app(legacy_url=legacy.url, run_url=run.url)
        response = call(app, "GET", "/health/ready")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["checks"]["legacy"]["status"], "ok")
        self.assertEqual([r["path"] for r in legacy.requests], ["/health/live", "/status"])
        self.assertEqual([r["path"] for r in run.requests], ["/health/live"])
        status = call(app, "GET", "/api/v1/status")
        self.assertEqual(status.json()["upstreams"]["legacy"], "ok")

    def test_legacy_status_also_failing_keeps_degraded(self):
        legacy = FakeUpstream()
        legacy.route("GET", "/status", status=500, json={"error": "legacy down"})
        run = fake_run()
        app = make_app(legacy_url=legacy.url, run_url=run.url)
        response = call(app, "GET", "/health/ready")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(body["checks"]["legacy"]["status"], "error")
        self.assertEqual(body["checks"]["legacy"]["error"], "HTTP 500")
        self.assertEqual([r["path"] for r in legacy.requests], ["/health/live", "/status"])

    def test_legacy_all_down_keeps_not_ready_semantics(self):
        legacy = FakeUpstream()
        legacy.route("GET", "/status", status=500, json={"error": "legacy down"})
        app = make_app(legacy_url=legacy.url)
        response = call(app, "GET", "/health/ready")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "not_ready")

    def test_v1_upstream_404_never_falls_back(self):
        run = FakeUpstream()  # no /health/live -> 404
        run.route("GET", "/status", json={"ok": True})  # bait: must never be probed
        legacy = fake_m1()
        app = make_app(legacy_url=legacy.url, run_url=run.url)
        response = call(app, "GET", "/health/ready")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(body["checks"]["run"]["error"], "HTTP 404")
        self.assertEqual([r["path"] for r in run.requests], ["/health/live"])

    def test_legacy_with_health_live_never_probes_status(self):
        legacy = fake_m1()  # has /health/live
        run = fake_run()
        app = make_app(legacy_url=legacy.url, run_url=run.url)
        response = call(app, "GET", "/health/ready")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")
        self.assertEqual([r["path"] for r in legacy.requests], ["/health/live"])

    def test_fallback_shares_the_probe_budget(self):
        legacy = FakeUpstream()  # /health/live -> instant 404

        def slow_status(handler, record):
            # Silent past the remaining budget, then close without writing
            # (Windows proactor close-deadlock safe).
            time.sleep(0.5)

        legacy.route("GET", "/status", handler=slow_status)
        legacy.start_real()
        self.addCleanup(legacy.stop_real)
        run = fake_run()
        app = make_app(legacy_url=legacy.url, run_url=run.url, ready_timeout_ms=200)
        started = time.monotonic()
        response = call(app, "GET", "/health/ready")
        elapsed = time.monotonic() - started
        self.assertEqual(response.status_code, 200)
        check = response.json()["checks"]["legacy"]
        self.assertEqual(check["status"], "error")
        self.assertLess(check["latency_ms"], 500)
        self.assertLess(elapsed, 1.5)
        self.assertEqual([r["path"] for r in legacy.requests], ["/health/live", "/status"])

    def test_timeout_on_first_probe_skips_fallback(self):
        legacy = FakeUpstream()

        def slow_live(handler, record):
            time.sleep(0.5)

        legacy.route("GET", "/health/live", handler=slow_live)
        legacy.route("GET", "/status", json=GOLDEN_STATUS)  # bait: must not be reached
        legacy.start_real()
        self.addCleanup(legacy.stop_real)
        app = make_app(legacy_url=legacy.url, ready_timeout_ms=200)
        response = call(app, "GET", "/health/ready")
        self.assertEqual(response.status_code, 503)
        check = response.json()["checks"]["legacy"]
        self.assertEqual(check["status"], "error")
        self.assertLess(check["latency_ms"], 500)
        self.assertEqual([r["path"] for r in legacy.requests], ["/health/live"])


if __name__ == "__main__":
    unittest.main()