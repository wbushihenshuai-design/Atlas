"""Employees roster + emotion-state proxy (router mounted in service.py)."""
from __future__ import annotations

import unittest

from tests.modules.gateway.support import (
    PRINCIPAL,
    WORKSPACE,
    FakeUpstream,
    call,
    make_app,
)

REQ = "req_019b0000-0000-7000-8000-000000000013"
CARDS = {"cards": [{"employee_id": "emp_1", "name": "写手", "role": "writer",
                    "status": "active", "model_ref": "dumate/x"}]}
EMOTION = {"values": {"joy": 0.6}, "stored_values": {"joy": 0.7},
           "baseline": 0.5, "decay_half_life_seconds": 43200}


class EmployeesProxyTests(unittest.TestCase):
    def setUp(self):
        self.employees = FakeUpstream()
        self.employees.route("GET", "/api/v1/employees/cards", json=CARDS)
        self.memory = FakeUpstream()
        self.memory.route("GET", "/internal/v1/emotion-state", json=EMOTION)
        self.app = make_app(employees_url=self.employees.url, memory_url=self.memory.url)

    def test_cards_proxies_with_context_headers(self):
        response = call(self.app, "GET", "/api/v1/employees/cards", headers={"X-Request-ID": REQ})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), CARDS)
        record = self.employees.requests_to("GET", "/api/v1/employees/cards")[0]
        self.assertEqual(record["headers"]["x-principal-id"], PRINCIPAL)
        self.assertEqual(record["headers"]["x-workspace-id"], WORKSPACE)

    def test_emotion_state_proxies(self):
        response = call(self.app, "GET", "/internal/v1/emotion-state", headers={"X-Request-ID": REQ})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), EMOTION)
        self.assertEqual(len(self.memory.requests_to("GET", "/internal/v1/emotion-state")), 1)

    def test_forged_identity_ignored(self):
        call(self.app, "GET", "/api/v1/employees/cards",
             headers={"X-Principal-ID": "usr_evil", "X-Workspace-ID": "ws_evil"})
        record = self.employees.requests_to("GET", "/api/v1/employees/cards")[0]
        self.assertEqual(record["headers"]["x-principal-id"], PRINCIPAL)
        self.assertEqual(record["headers"]["x-workspace-id"], WORKSPACE)

    def test_cards_unconfigured_503(self):
        app = make_app(memory_url=self.memory.url)
        response = call(app, "GET", "/api/v1/employees/cards")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(len(self.employees.requests_to("GET", "/api/v1/employees/cards")), 0)

    def test_owner_error_envelope_preserved(self):
        self.employees.route("GET", "/api/v1/employees/cards", status=404,
                             json={"error": {"code": "NOT_FOUND", "message": "no cards"}})
        response = call(self.app, "GET", "/api/v1/employees/cards")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
