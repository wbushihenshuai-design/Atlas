"""HTTP seam smoke: the new Wave 1 endpoints mount and behave behind a FastAPI app."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.employees.chat import EmployeeCardChat
from services.employees.orchestrator import EmployeeOrchestrator
from services.employees.provider import StaticModelProvider
from services.employees.repository import EmployeeRepository
from services.employees.router import create_router as employees_router
from services.model.gateway import ProviderConfig
from services.scheduler.provider import FunctionJobProvider
from services.scheduler.repository import SchedulerRepository
from services.scheduler.router import create_router as scheduler_router
from services.scheduler.service import SchedulerService
from tests.modules.employees_scheduler.helpers import FakeModel, add_employee, never_tool, text_round
from tests.modules.employees_scheduler.test_chat import CapturingModel, GOOD_SESSION


class RouterSmokeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repository = EmployeeRepository()
        self.repository.seed_fixed_roster(default_model_ref="default-model")
        model = FakeModel({"default-model": [text_round("ok")]})
        self.service = EmployeeOrchestrator(self.repository, model,
                                            StaticModelProvider({"default-model": [ProviderConfig("fake", "http://fake.invalid/v1", "default-model")]}),
                                            never_tool)
        add_employee(self.service, "emp1", model_ref="default-model")
        chat_model = CapturingModel(reply="好的。[告诉主管:收到]")
        chat = EmployeeCardChat(self.repository, chat_model,
                                StaticModelProvider({"default-model": [ProviderConfig("fake", "http://fake.invalid/v1", "default-model")]}),
                                default_model_ref="default-model", workspace_root=self.root)
        self.scheduler_repository = SchedulerRepository()
        self.scheduler = SchedulerService(self.scheduler_repository, FunctionJobProvider({}))
        app = FastAPI()
        app.include_router(employees_router(self.service, chat=chat, workspace_root=str(self.root),
                                            default_model_ref="default-model"))
        app.include_router(scheduler_router(self.scheduler))
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.repository.close()
        self.scheduler_repository.close()
        self._tmp.cleanup()

    def test_card_fields_patch_and_gating(self):
        response = self.client.patch("/api/v1/employees/cards/emp1/fields", json={"parallel": 7})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["parallel"], 7)
        view = self.client.post("/api/v1/employees/cards", json={
            "employee_id": "viewer", "name": "查看型", "role": "tester", "model_ref": "default-model", "kind": "view"})
        self.assertEqual(view.status_code, 201)
        forbidden = self.client.patch("/api/v1/employees/cards/viewer/fields", json={"commands": True})
        self.assertEqual(forbidden.status_code, 409)
        self.assertEqual(forbidden.json()["detail"]["code"], "CARD_FIELD_FORBIDDEN")
        bad = self.client.patch("/api/v1/employees/cards/emp1/fields", json={"parallel": 99})
        self.assertEqual(bad.status_code, 400)
        untouched = self.client.patch("/api/v1/employees/cards/emp1/fields", json={"avatar": "a.png"})
        self.assertEqual(untouched.json()["parallel"], 7)  # 不传就不动

    def test_remove_custom_only_and_folder_move(self):
        fixed = self.client.delete("/api/v1/employees/cards/worker")
        self.assertEqual(fixed.status_code, 409)
        self.assertEqual(fixed.json()["detail"]["code"], "EMPLOYEE_NOT_REMOVABLE")
        folder = self.root / "employees" / "emp1"
        folder.mkdir(parents=True)
        (folder / "profile.json").write_text("{}", encoding="utf-8")
        removed = self.client.delete("/api/v1/employees/cards/emp1")
        self.assertEqual(removed.status_code, 200)
        self.assertTrue(removed.json()["ok"])
        self.assertFalse(folder.exists())
        self.assertTrue(Path(removed.json()["removed_folder"]).exists())
        self.assertEqual(self.client.get("/api/v1/employees/cards/emp1").status_code, 404)

    def test_dispatch_resolve_endpoint(self):
        response = self.client.post("/api/v1/employees/dispatch/resolve", json={"employee": "阿工"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["target"]["employee_id"], "worker")
        self.assertEqual(body["timeout_seconds"], 300)
        temp = self.client.post("/api/v1/employees/dispatch/resolve", json={"role": "文案"})
        self.assertEqual(temp.json()["temporary"]["timeout_seconds"], 180)
        bare = self.client.post("/api/v1/employees/dispatch/resolve", json={})
        self.assertEqual(bare.json()["timeout_seconds"], 300)

    def test_chat_endpoint_and_tags(self):
        response = self.client.post("/api/v1/employees/cards/emp1/chat",
                                    json={"message": "在吗", "session": GOOD_SESSION})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["model_called"])
        self.assertEqual(body["supervisor_messages"], ["收到"])
        refused = self.client.post("/api/v1/employees/cards/emp1/chat",
                                   json={"message": "在吗", "session": {"authenticated": True, "locked": True, "local": True}})
        self.assertIn("聊不了", refused.json()["reply"])

    def test_run_continue_and_outbox_relay_endpoints(self):
        from datetime import datetime, timedelta, timezone

        deadline = (datetime.now(timezone.utc) + timedelta(seconds=15)).isoformat()
        root = self.client.post("/api/v1/employees/runs", json={
            "workspace_id": "ws_test", "principal_id": "usr_test", "scopes": ["runs:write"],
            "budget": {"deadline_at": deadline, "max_elapsed_ms": 15000, "max_steps": 100, "max_tool_calls": 50},
        })
        self.assertEqual(root.status_code, 201)
        root_id = root.json()["run_id"]
        child = self.client.post(f"/api/v1/employees/runs/{root_id}/children", json={
            "employee_id": "emp1", "messages": [{"role": "user", "content": "go"}],
            "budget": {"deadline_at": deadline, "max_elapsed_ms": 10000, "max_steps": 4, "max_tool_calls": 5},
        })
        self.assertEqual(child.status_code, 201)
        child_id = child.json()["run_id"]
        self.assertEqual(self.client.post(f"/api/v1/employees/runs/{root_id}/start").status_code, 200)
        waited = self.client.post(f"/api/v1/employees/runs/{root_id}/wait")
        self.assertEqual(waited.json()["state"], "succeeded")
        continued = self.client.post(f"/api/v1/employees/runs/{child_id}/continue", json={"timeout_seconds": 300})
        self.assertEqual(continued.status_code, 200)
        self.assertEqual(continued.json()["attempt"], 2)
        bad = self.client.post(f"/api/v1/employees/runs/{child_id}/continue", json={"timeout_seconds": 0})
        self.assertEqual(bad.status_code, 409)
        self.assertIn("continue 要写 timeout_seconds", bad.json()["detail"]["message"])
        pending = self.client.get("/api/v1/employees/events/pending")
        self.assertEqual(pending.status_code, 200)
        self.assertTrue(pending.json())
        marked = self.client.post("/api/v1/employees/events/mark-published",
                                  json={"event_ids": [event["event_id"] for event in pending.json()]})
        self.assertEqual(marked.json()["marked"], len(pending.json()))
        self.assertEqual(self.client.get("/api/v1/employees/events/pending").json(), [])
        self.assertEqual(self.client.get("/api/v1/employees/restart-reminders").json(), [])

    def test_scheduler_events_endpoints(self):
        from services.scheduler.models import ScheduleSpec, iso_time
        import time

        async def smoke_job(context):
            return "ok"

        self.scheduler.jobs.register("smoke", smoke_job)
        schedule = self.scheduler_repository.create_schedule(ScheduleSpec(
            name="smoke", handler="smoke", kind="once", timezone_name="UTC",
            once_at=iso_time(time.time() + 3600),
        ))
        response = self.client.post(f"/api/v1/scheduler/schedules/{schedule['schedule_id']}/trigger")
        self.assertEqual(response.status_code, 202)
        occurrence_id = response.json()["occurrence_id"]
        for _ in range(100):  # let the portal loop finish the job
            occurrence = self.client.get(f"/api/v1/scheduler/occurrences/{occurrence_id}").json()
            if occurrence["state"] in {"succeeded", "failed", "cancelled"}:
                break
            time.sleep(0.02)
        self.assertEqual(occurrence["state"], "succeeded")
        events = self.client.get(f"/api/v1/scheduler/occurrences/{occurrence_id}/events")
        self.assertEqual(events.status_code, 200)
        self.assertEqual([event["type"] for event in events.json()],
                         ["schedule.occurrence.queued", "schedule.occurrence.started", "schedule.occurrence.succeeded"])
        pending = self.client.get("/api/v1/scheduler/events", params={"unpublished_only": True})
        self.assertTrue(pending.json())
        marked = self.client.post("/api/v1/scheduler/events/mark-published",
                                  json={"event_ids": [event["event_id"] for event in pending.json()]})
        self.assertEqual(marked.json()["marked"], len(pending.json()))


if __name__ == "__main__":
    unittest.main()