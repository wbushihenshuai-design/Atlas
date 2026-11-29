"""Error envelope, X-Request-ID propagation, upstream failure mapping."""
from __future__ import annotations

import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from services.gateway.upstream import UpstreamClient
from tests.modules.gateway.support import (
    REQ,
    RUN,
    FakeUpstream,
    call,
    default_run_events,
    fake_run,
    make_app,
    parse_sse,
)


class RequestIdTests(unittest.TestCase):
    def setUp(self):
        self.run = fake_run()
        self.app = make_app(run_url=self.run.url)

    def test_valid_request_id_propagates_end_to_end(self):
        response = call(self.app, "GET", f"/api/v1/runs/{RUN}", headers={"X-Request-ID": REQ})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["x-request-id"], REQ)
        recorded = self.run.requests_to("GET", f"/internal/v1/runs/{RUN}")[0]
        self.assertEqual(recorded["headers"]["x-request-id"], REQ)

    def test_missing_request_id_is_generated(self):
        response = call(self.app, "GET", f"/api/v1/runs/{RUN}")
        rid = response.headers["x-request-id"]
        self.assertRegex(rid, r"^req_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
        recorded = self.run.requests_to("GET", f"/internal/v1/runs/{RUN}")[0]
        self.assertEqual(recorded["headers"]["x-request-id"], rid)

    def test_invalid_request_id_is_rejected_not_silently_swapped(self):
        response = call(self.app, "GET", f"/api/v1/runs/{RUN}", headers={"X-Request-ID": "bogus-id"})
        self.assertEqual(response.status_code, 400)
        error = response.json()["error"]
        self.assertEqual(error["code"], "VALIDATION_FAILED")
        self.assertNotEqual(response.headers["x-request-id"], "bogus-id")
        self.assertRegex(response.headers["x-request-id"], r"^req_[0-9a-f-]{36}$")
        self.assertEqual(self.run.requests, [])

    def test_error_envelope_carries_the_propagated_request_id(self):
        self.run.route("GET", f"/internal/v1/runs/{RUN}", status=404, json={"error": {
            "code": "NOT_FOUND", "message": "run missing", "retryable": False,
            "request_id": "req_ffffffff-ffff-4fff-8fff-ffffffffffff",
            "details": {"hint": "check the run id"},
        }})
        response = call(self.app, "GET", f"/api/v1/runs/{RUN}", headers={"X-Request-ID": REQ})
        self.assertEqual(response.status_code, 404)
        error = response.json()["error"]
        self.assertEqual(error["request_id"], REQ)
        self.assertEqual(error["code"], "NOT_FOUND")
        self.assertEqual(error["details"], {"hint": "check the run id"})
        self.assertEqual(response.headers["x-request-id"], REQ)

    def test_deadline_header_validation_and_propagation(self):
        bad = call(self.app, "GET", f"/api/v1/runs/{RUN}", headers={"X-Deadline-At": "soon"})
        self.assertEqual(bad.status_code, 400)
        future = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        good = call(self.app, "GET", f"/api/v1/runs/{RUN}", headers={"X-Deadline-At": future})
        self.assertEqual(good.status_code, 200)
        recorded = self.run.requests_to("GET", f"/internal/v1/runs/{RUN}")[0]
        self.assertEqual(recorded["headers"]["x-deadline-at"], future)


class UpstreamErrorMappingTests(unittest.TestCase):
    def setUp(self):
        self.run = fake_run()
        self.app = make_app(run_url=self.run.url)

    def test_non_envelope_upstream_error_maps_without_leaking_body(self):
        self.run.route("GET", f"/internal/v1/runs/{RUN}", status=500,
                       json={"detail": "secret internal stacktrace D:\\private\\path"})
        response = call(self.app, "GET", f"/api/v1/runs/{RUN}")
        self.assertEqual(response.status_code, 503)
        error = response.json()["error"]
        self.assertEqual(error["code"], "UPSTREAM_UNAVAILABLE")
        self.assertTrue(error["retryable"])
        self.assertNotIn("secret", response.text)
        self.assertNotIn("D:\\", response.text)

    def test_upstream_429_preserves_retry_after(self):
        self.run.route("GET", f"/internal/v1/runs/{RUN}", status=429,
                       json={"error": {"code": "RATE_LIMITED", "message": "slow down",
                                       "retryable": True, "request_id": REQ}},
                       headers={"Retry-After": "2"})
        response = call(self.app, "GET", f"/api/v1/runs/{RUN}")
        self.assertEqual(response.status_code, 429)
        self.assertTrue(response.json()["error"]["retryable"])
        self.assertEqual(response.headers["retry-after"], "2")

    def test_upstream_read_timeout_maps_to_504(self):
        slow = FakeUpstream()

        def slow_snapshot(handler, record):
            # Silent past the read budget, then close without writing (avoids a
            # Windows proactor close deadlock on the timed-out connection).
            time.sleep(0.4)

        slow.route("GET", "/health/live", json={"status": "ok"})
        slow.route("GET", f"/internal/v1/runs/{RUN}", handler=slow_snapshot)
        slow.start_real()
        self.addCleanup(slow.stop_real)
        app = make_app(run_url=slow.url, upstream_timeout_ms=150)
        response = call(app, "GET", f"/api/v1/runs/{RUN}")
        self.assertEqual(response.status_code, 504)
        error = response.json()["error"]
        self.assertEqual(error["code"], "UPSTREAM_TIMEOUT")
        self.assertTrue(error["retryable"])

    def test_unknown_route_and_method_use_envelopes(self):
        missing = call(self.app, "GET", "/api/v1/definitely-not-a-route")
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["error"]["code"], "NOT_FOUND")
        wrong_method = call(self.app, "GET", "/api/v1/runs")
        self.assertEqual(wrong_method.status_code, 405)
        self.assertEqual(wrong_method.json()["error"]["code"], "VALIDATION_FAILED")

    def test_unexpected_exception_becomes_generic_internal_envelope(self):
        async def boom(*_args, **_kwargs):
            raise RuntimeError("secret-boom detail")

        with mock.patch.object(UpstreamClient, "request", boom):
            response = call(self.app, "GET", f"/api/v1/runs/{RUN}")
        self.assertEqual(response.status_code, 500)
        error = response.json()["error"]
        self.assertEqual(error["code"], "INTERNAL")
        self.assertFalse(error["retryable"])
        self.assertNotIn("secret-boom", response.text)
        self.assertRegex(error["request_id"], r"^req_[0-9a-f-]{36}$")

    def test_higher_schema_version_events_are_forwarded_for_consumer_rejection(self):
        # events.md: consumers must reject higher major versions; the gateway
        # preserves the event (no silent drop) and the web client enforces v1.
        envelope = default_run_events()[1]
        envelope["schema_version"] = 2
        run = fake_run(events=[envelope])
        app = make_app(run_url=run.url)
        response = call(app, "GET", f"/api/v1/runs/{RUN}/events")
        events = parse_sse(response.text)
        self.assertEqual(events[0]["data"]["schema_version"], 2)


if __name__ == "__main__":
    unittest.main()