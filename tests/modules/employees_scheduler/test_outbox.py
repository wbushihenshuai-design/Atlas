"""contracts/events.md + MigrationSpec regression: envelope shape, transactional outbox,
at-least-once relay with consumer dedupe, replay pruning, and v1→v2 additive upgrades."""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

from services.employees.models import Budget, EmployeeCard, GroupPolicy, RootSpec
from services.employees.orchestrator import EmployeeOrchestrator
from services.employees.repository import EmployeeRepository
from services.scheduler.models import ScheduleSpec, iso_time
from services.scheduler.provider import FunctionJobProvider
from services.scheduler.repository import (
    LOCAL_DEV_PRINCIPAL_ID,
    LOCAL_DEV_WORKSPACE_ID,
    SchedulerRepository,
)
from services.scheduler.service import SchedulerService
from tests.modules.employees_scheduler.helpers import FakeModel, add_employee, child_spec, never_tool, provider_for, text_round

ENVELOPE_FIELDS = {
    "event_id", "request_id", "workspace_id", "principal_id", "run_id", "parent_run_id",
    "seq", "type", "schema_version", "occurred_at", "producer", "persistence", "payload",
}
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
TYPE_PATTERN = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
WS = f"ws_{UUID.replace('[0-9a-f]{8}', '019b0000').replace('[0-9a-f]{4}', '0000').replace('[0-9a-f]{12}', '000000000001')}"
USR = "usr_019b0000-0000-7000-8000-000000000002"


def assert_envelope(test: unittest.TestCase, envelope: dict, producer: str) -> None:
    test.assertEqual(set(envelope), ENVELOPE_FIELDS)
    test.assertRegex(envelope["event_id"], rf"^evt_{UUID}$")
    test.assertRegex(envelope["request_id"], rf"^req_{UUID}$")
    test.assertRegex(envelope["workspace_id"], rf"^ws_{UUID}$")
    test.assertRegex(envelope["principal_id"], rf"^(usr|svc|chn)_{UUID}$")
    if envelope["run_id"] is not None:
        test.assertRegex(envelope["run_id"], rf"^run_{UUID}$")
    test.assertRegex(envelope["type"], TYPE_PATTERN)
    test.assertEqual(envelope["schema_version"], 1)
    test.assertEqual(envelope["producer"], producer)
    test.assertEqual(envelope["persistence"], "durable")
    test.assertIsInstance(envelope["payload"], dict)
    test.assertIsInstance(envelope["seq"], int)
    parsed = datetime.fromisoformat(envelope["occurred_at"].replace("Z", "+00:00"))
    test.assertIsNotNone(parsed.tzinfo)


def employees_root_spec() -> RootSpec:
    from datetime import timedelta, timezone

    deadline = datetime.now(timezone.utc) + timedelta(seconds=15)
    return RootSpec(
        workspace_id=WS, principal_id=USR, scopes=frozenset({"runs:write"}),
        budget=Budget(deadline_at=deadline.isoformat(), max_elapsed_ms=15000, max_steps=100,
                      max_tool_calls=50, max_input_tokens=100000, max_output_tokens=20000),
        policy=GroupPolicy(max_depth=2, max_concurrency=4),
    )


class EmployeesOutboxTests(unittest.TestCase):
    def test_envelopes_per_run_seq_and_same_transaction(self):
        async def scenario():
            model = FakeModel({"w": [text_round("ok")]})
            repository = EmployeeRepository()
            service = EmployeeOrchestrator(repository, model, provider_for("w"), never_tool)
            add_employee(service, "w")
            root = service.create_root(employees_root_spec())
            result = await service.execute_children(root["run_id"], [child_spec("w")])
            child_id = result["results"][0]["run_id"]
            root_events = repository.events(root["run_id"])
            child_events = repository.events(child_id)
            for envelope in root_events + child_events:
                assert_envelope(self, envelope, "employees")
                self.assertEqual(envelope["workspace_id"], WS)
                self.assertEqual(envelope["principal_id"], USR)
            self.assertEqual([event["seq"] for event in root_events], list(range(1, len(root_events) + 1)))
            self.assertEqual([event["seq"] for event in child_events], list(range(1, len(child_events) + 1)))
            self.assertEqual(child_events[0]["parent_run_id"], root["run_id"])
            self.assertIsNone(root_events[0]["parent_run_id"])
            self.assertEqual(child_events[-1]["type"], "run.succeeded")
            self.assertEqual(root_events[-1]["type"], "run.succeeded")
            # after_seq replay is stable and does not mutate event ids.
            again = repository.events(child_id, after_seq=1)
            self.assertEqual([event["event_id"] for event in again],
                             [event["event_id"] for event in child_events[1:]])
            await service.aclose()
        asyncio.run(scenario())

    def test_relay_at_least_once_and_consumer_dedupe(self):
        repository = EmployeeRepository()
        root = repository.create_root(employees_root_spec())
        pending = repository.pending_events()
        self.assertTrue(pending)
        self.assertEqual(repository.pending_events(), pending)  # re-fetch before mark → same events
        processed = []
        seen = set()

        def consume(envelope):
            key = ("test-consumer", envelope["event_id"])
            if key in seen:
                return
            seen.add(key)
            processed.append(envelope["type"])

        for envelope in pending + pending:  # duplicate delivery
            consume(envelope)
        self.assertEqual(len(processed), len(pending))
        marked = repository.mark_events_published([event["event_id"] for event in pending])
        self.assertEqual(marked, len(pending))
        self.assertEqual(repository.pending_events(), [])
        self.assertEqual(repository.mark_events_published([pending[0]["event_id"]]), 0)
        repository.close()

    def test_prune_keeps_window_and_run_result(self):
        repository = EmployeeRepository()
        root = repository.create_root(employees_root_spec())
        for index in range(5):
            repository.append_event(root["run_id"], "run.output.delta", {"text": str(index)})
        removed = repository.prune_events(root["run_id"], keep_count=2, keep_seconds=3600)
        self.assertEqual(removed, 4)  # queued + 5 deltas = 6 events, keep newest 2
        remaining = repository.events(root["run_id"])
        self.assertEqual(len(remaining), 2)
        self.assertEqual(repository.get_run(root["run_id"])["state"], "queued")  # run row untouched
        removed_all = repository.prune_events(root["run_id"], keep_seconds=0, keep_count=10000)
        self.assertEqual(removed_all, 2)
        health = repository.health()
        self.assertEqual(health["replay_window_seconds"], 3600)
        self.assertEqual(health["replay_capacity"], 10000)
        repository.close()

    def test_v1_database_upgrades_additively(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "v1.db"
            connection = sqlite3.connect(path)
            connection.executescript("""
            CREATE TABLE schema_meta (version INTEGER NOT NULL);
            CREATE TABLE employee_cards (
                employee_id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL,
                skills_json TEXT NOT NULL, model_ref TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('active','paused','disabled')),
                current_run_id TEXT, experience_summary TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE runs (
                run_id TEXT PRIMARY KEY, root_id TEXT NOT NULL, parent_run_id TEXT,
                retry_of TEXT, employee_id TEXT, workspace_id TEXT NOT NULL, principal_id TEXT NOT NULL,
                request_id TEXT NOT NULL, scopes_json TEXT NOT NULL, model_ref TEXT NOT NULL,
                approval_policy TEXT NOT NULL, requires_review INTEGER NOT NULL DEFAULT 0,
                depth INTEGER NOT NULL, policy_json TEXT NOT NULL, budget_json TEXT NOT NULL,
                initial_messages_json TEXT NOT NULL, messages_json TEXT NOT NULL,
                allowed_tools_json TEXT NOT NULL, state TEXT NOT NULL, cancel_requested INTEGER NOT NULL DEFAULT 0,
                attempt INTEGER NOT NULL, pending_tool_json TEXT, output TEXT NOT NULL DEFAULT '',
                reasoning TEXT NOT NULL DEFAULT '', error_code TEXT, error_message TEXT,
                steps INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0, tool_calls INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL, started_at REAL, finished_at REAL, updated_at REAL NOT NULL);
            CREATE TABLE reviews (
                review_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, attempt INTEGER NOT NULL,
                approved INTEGER NOT NULL, reviewer TEXT NOT NULL, note TEXT NOT NULL, created_at REAL NOT NULL);
            CREATE TABLE run_events (
                run_id TEXT NOT NULL, seq INTEGER NOT NULL, event_id TEXT UNIQUE NOT NULL,
                envelope_json TEXT NOT NULL, PRIMARY KEY(run_id, seq));
            INSERT INTO schema_meta(version) VALUES (1);
            INSERT INTO employee_cards VALUES ('old','老员工','tester','[]','m','active',NULL,'',1.0,1.0);
            """)
            connection.commit()
            connection.close()
            repository = EmployeeRepository(path)
            self.assertEqual(repository.health()["schema_version"], 2)
            card = repository.get_employee("old")
            self.assertEqual(card["kind"], "work")
            self.assertTrue(card["custom"])
            self.assertIsNone(card["parallel"])
            self.assertEqual(card["mcp"], [])
            updated = repository.update_card_fields("old", {"parallel": 8})
            self.assertEqual(updated["parallel"], 8)
            repository.close()


class SchedulerOutboxTests(unittest.TestCase):
    def test_lifecycle_envelopes_and_binding(self):
        async def scenario():
            async def job(context):
                return "ok"

            repository = SchedulerRepository()
            service = SchedulerService(repository, FunctionJobProvider({"job": job}))
            bound_ws = "ws_019b0000-0000-7000-8000-000000000003"
            bound_usr = "usr_019b0000-0000-7000-8000-000000000004"
            schedule = repository.create_schedule(ScheduleSpec(
                name="bound", handler="job", kind="once", timezone_name="UTC",
                once_at=iso_time(time.time() + 3600),
                workspace_id=bound_ws, principal_id=bound_usr,
            ))
            occurrence = await service.trigger(schedule["schedule_id"])
            await service.wait_idle()
            events = repository.list_events(occurrence_id=occurrence["occurrence_id"])
            types = [event["type"] for event in events]
            self.assertEqual(types, ["schedule.occurrence.queued", "schedule.occurrence.started",
                                     "schedule.occurrence.succeeded"])
            for envelope in events:
                assert_envelope(self, envelope, "scheduler")
                self.assertEqual(envelope["seq"], 0)  # non-run service events
                self.assertIsNone(envelope["run_id"])
                self.assertIsNone(envelope["parent_run_id"])
                self.assertEqual(envelope["workspace_id"], bound_ws)
                self.assertEqual(envelope["principal_id"], bound_usr)
            self.assertEqual(len({event["request_id"] for event in events}), 1)  # same root request
            created = repository.list_events(schedule_id=schedule["schedule_id"])
            self.assertEqual(created[0]["type"], "schedule.created")
            await service.aclose()
        asyncio.run(scenario())

    def test_default_binding_and_relay_marks(self):
        async def scenario():
            async def job(context):
                return "ok"

            repository = SchedulerRepository()
            service = SchedulerService(repository, FunctionJobProvider({"job": job}))
            schedule = repository.create_schedule(ScheduleSpec(
                name="local", handler="job", kind="once", timezone_name="UTC",
                once_at=iso_time(time.time() + 3600),
            ))
            await service.trigger(schedule["schedule_id"])
            await service.wait_idle()
            pending = repository.list_events(unpublished_only=True)
            self.assertTrue(pending)
            for envelope in pending:
                self.assertEqual(envelope["workspace_id"], LOCAL_DEV_WORKSPACE_ID)
                self.assertEqual(envelope["principal_id"], LOCAL_DEV_PRINCIPAL_ID)
            marked = repository.mark_events_published([event["event_id"] for event in pending])
            self.assertEqual(marked, len(pending))
            self.assertEqual(repository.list_events(unpublished_only=True), [])
            self.assertEqual(repository.health()["outbox_pending"], 0)
            await service.aclose()
        asyncio.run(scenario())

    def test_missed_side_effect_emits_skipped_event(self):
        async def scenario():
            repository = SchedulerRepository()
            service = SchedulerService(repository, FunctionJobProvider({}))
            now = time.time()
            repository.create_schedule(ScheduleSpec(
                name="effect", handler="missing", kind="interval", timezone_name="UTC",
                interval_seconds=10, start_at=iso_time(now - 105), read_only=False,
            ), now=now)
            await service.recover()
            skipped = [event for event in repository.list_events() if event["type"] == "schedule.missed.skipped"]
            self.assertEqual(len(skipped), 1)
            self.assertEqual(skipped[0]["payload"]["reason"], "MISSED_SIDE_EFFECT")
            self.assertGreaterEqual(skipped[0]["payload"]["due_count"], 10)
            await service.aclose()
        asyncio.run(scenario())

    def test_v1_database_upgrades_additively(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "v1.db"
            connection = sqlite3.connect(path)
            connection.executescript("""
            CREATE TABLE schema_meta (version INTEGER NOT NULL);
            CREATE TABLE schedules (
                schedule_id TEXT PRIMARY KEY, spec_json TEXT NOT NULL, next_run_at REAL NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE occurrences (
                occurrence_id TEXT PRIMARY KEY, schedule_id TEXT NOT NULL, scheduled_for REAL NOT NULL,
                state TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 1,
                cancel_requested INTEGER NOT NULL DEFAULT 0, output TEXT NOT NULL DEFAULT '',
                error_code TEXT, error_message TEXT, created_at REAL NOT NULL, started_at REAL,
                finished_at REAL, updated_at REAL NOT NULL, UNIQUE(schedule_id, scheduled_for));
            INSERT INTO schema_meta(version) VALUES (1);
            """)
            spec = {"name": "old", "handler": "job", "kind": "once", "timezone_name": "UTC",
                    "payload": {}, "read_only": False, "once_at": "2026-01-01T00:00:00Z",
                    "interval_seconds": None, "cron": None, "start_at": None, "timeout_seconds": 30.0}
            old_ts = time.time() - 86400
            connection.execute("INSERT INTO schedules VALUES ('sch_old',?,?,1,1.0,1.0)",
                               (json.dumps(spec), old_ts + 3600))
            connection.execute("INSERT INTO occurrences(occurrence_id,schedule_id,scheduled_for,state,created_at,updated_at) "
                               "VALUES ('occ_old','sch_old',?,'failed',1.0,1.0)", (old_ts,))
            connection.commit()
            connection.close()
            repository = SchedulerRepository(path)
            self.assertEqual(repository.health()["schema_version"], 2)
            schedule = repository.get_schedule("sch_old")
            self.assertIsNone(schedule["spec"].workspace_id)
            occurrence = repository.get_occurrence("occ_old")
            self.assertEqual(occurrence["state"], "failed")
            retried = repository.retry("occ_old")
            self.assertEqual(retried["attempt"], 2)
            events = repository.list_events(occurrence_id="occ_old")
            self.assertEqual(events[-1]["type"], "schedule.occurrence.queued")
            assert_envelope(self, events[-1], "scheduler")
            repository.close()


if __name__ == "__main__":
    unittest.main()