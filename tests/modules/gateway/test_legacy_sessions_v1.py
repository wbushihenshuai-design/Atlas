"""P01 opt-in: legacy /api/sessions|messages served from the run v1 store.

Default (flag off) keeps the frozen M1 proxy; flag on routes to the run owner's
/internal/v1/sessions faces (shapes identical — both use the shared store).
"""
from __future__ import annotations

import unittest

from tests.modules.gateway.support import (
    GOLDEN_MESSAGES,
    GOLDEN_SESSIONS,
    LEGACY_SESSION,
    call,
    fake_m1,
    fake_run,
    make_app,
)


class LegacySessionsV1Tests(unittest.TestCase):
    def setUp(self):
        self.m1 = fake_m1()
        self.run = fake_run()
        self.run.route("GET", "/internal/v1/sessions", json=GOLDEN_SESSIONS)
        self.run.route("GET", f"/internal/v1/sessions/{LEGACY_SESSION}/messages", json=GOLDEN_MESSAGES)
        self.app = make_app(legacy_url=self.m1.url, run_url=self.run.url, legacy_sessions_v1=True)

    def test_sessions_served_from_run_v1(self):
        response = call(self.app, "GET", "/api/sessions")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), GOLDEN_SESSIONS)
        self.assertEqual(len(self.run.requests_to("GET", "/internal/v1/sessions")), 1)
        self.assertEqual(self.m1.requests_to("GET", "/api/sessions"), [])

    def test_messages_served_from_run_v1(self):
        response = call(self.app, "GET", f"/api/sessions/{LEGACY_SESSION}/messages")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), GOLDEN_MESSAGES)
        self.assertEqual(
            len(self.run.requests_to("GET", f"/internal/v1/sessions/{LEGACY_SESSION}/messages")), 1)
        self.assertEqual(self.m1.requests_to("GET", f"/api/sessions/{LEGACY_SESSION}/messages"), [])


class LegacySessionsDefaultTests(unittest.TestCase):
    def setUp(self):
        self.m1 = fake_m1()
        self.run = fake_run()
        self.app = make_app(legacy_url=self.m1.url, run_url=self.run.url)  # default flag off

    def test_default_still_proxies_m1(self):
        response = call(self.app, "GET", "/api/sessions")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), GOLDEN_SESSIONS)
        self.assertEqual(len(self.m1.requests_to("GET", "/api/sessions")), 1)
        self.assertEqual(self.run.requests_to("GET", "/internal/v1/sessions"), [])
