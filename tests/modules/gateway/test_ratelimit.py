"""Token-bucket rate limiting: 429 envelope, Retry-After, exemptions, refill."""
from __future__ import annotations

import time
import unittest

from tests.modules.gateway.support import call, fake_m1, make_app


class RateLimitTests(unittest.TestCase):
    def setUp(self):
        self.m1 = fake_m1()
        self.app = make_app(legacy_url=self.m1.url, rate_capacity=2, rate_refill_per_sec=0.001)

    def test_exhausted_bucket_returns_429_envelope(self):
        first = call(self.app, "GET", "/status")
        second = call(self.app, "GET", "/status")
        third = call(self.app, "GET", "/status")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(third.status_code, 429)
        error = third.json()["error"]
        self.assertEqual(error["code"], "RATE_LIMITED")
        self.assertTrue(error["retryable"])
        self.assertIn("request_id", error)
        retry_after = int(third.headers["retry-after"])
        self.assertGreaterEqual(retry_after, 1)

    def test_health_and_static_ui_are_exempt(self):
        for _ in range(3):
            call(self.app, "GET", "/status")
        self.assertEqual(call(self.app, "GET", "/health/live").status_code, 200)
        self.assertEqual(call(self.app, "GET", "/health/ready").status_code, 200)
        self.assertEqual(call(self.app, "GET", "/").status_code, 200)

    def test_fast_refill_allows_bursts(self):
        app = make_app(legacy_url=self.m1.url, rate_capacity=1, rate_refill_per_sec=10000)
        self.assertEqual(call(app, "GET", "/status").status_code, 200)
        time.sleep(0.01)
        self.assertEqual(call(app, "GET", "/status").status_code, 200)

    def test_limit_applies_to_v1_routes_too(self):
        call(self.app, "GET", "/status")
        call(self.app, "GET", "/status")
        limited = call(self.app, "GET", "/api/v1/status")
        self.assertEqual(limited.status_code, 429)


if __name__ == "__main__":
    unittest.main()