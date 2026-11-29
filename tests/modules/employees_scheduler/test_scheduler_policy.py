"""G0 missed-run policy regression: side-effecting misses are never backfilled,
read-only misses backfill at most once (spec §5.4 B15 restart semantics included)."""
from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path

from services.scheduler.models import JobOutcome, ScheduleSpec, SchedulerError, iso_time
from services.scheduler.provider import FunctionJobProvider
from services.scheduler.repository import SchedulerRepository
from services.scheduler.service import SchedulerService


class MissedRunPolicyTests(unittest.TestCase):
    def test_once_schedules_during_downtime(self):
        async def scenario():
            calls = {"read": 0, "effect": 0}

            async def read_job(context):
                calls["read"] += 1
                return "read"

            async def effect_job(context):
                calls["effect"] += 1
                return "effect"

            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "once.db"
                repository = SchedulerRepository(path)
                now = time.time()
                read = repository.create_schedule(ScheduleSpec(
                    name="read", handler="read", kind="once", timezone_name="UTC",
                    once_at=iso_time(now - 60), read_only=True,
                ), now=now - 120)
                effect = repository.create_schedule(ScheduleSpec(
                    name="effect", handler="effect", kind="once", timezone_name="UTC",
                    once_at=iso_time(now - 60), read_only=False,
                ), now=now - 120)
                provider = FunctionJobProvider({"read": read_job, "effect": effect_job})
                service = SchedulerService(repository, provider)
                recovery = await service.recover()
                self.assertEqual(len(recovery["due"]), 2)
                await service.poll()
                await service.wait_idle()
                self.assertEqual(calls, {"read": 1, "effect": 0})
                read_occurrence = repository.list_occurrences(schedule_id=read["schedule_id"])[0]
                effect_occurrence = repository.list_occurrences(schedule_id=effect["schedule_id"])[0]
                self.assertEqual(read_occurrence["state"], "succeeded")
                self.assertEqual(effect_occurrence["state"], "cancelled")
                self.assertEqual(effect_occurrence["error_code"], "MISSED_SIDE_EFFECT")
                # Repeated recovery/poll never runs the skipped side effect nor doubles the read.
                await service.recover()
                await service.poll()
                await service.wait_idle()
                self.assertEqual(calls, {"read": 1, "effect": 0})
                self.assertEqual(len(repository.list_occurrences()), 2)
                await service.aclose()
                repository.close()
        asyncio.run(scenario())

    def test_queued_side_effect_before_restart_is_cancelled_on_recovery(self):
        async def scenario():
            calls = []

            async def effect_job(context):
                calls.append(context.occurrence_id)
                return "effect"

            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "queued.db"
                repository = SchedulerRepository(path)
                now = time.time()
                schedule = repository.create_schedule(ScheduleSpec(
                    name="effect", handler="effect", kind="interval", timezone_name="UTC",
                    interval_seconds=10, start_at=iso_time(now - 25), read_only=False,
                ), now=now - 30)
                # Enqueue while "down": due occurrence exists but was never dispatched.
                planned = repository.enqueue_due(schedule["schedule_id"], now=now, recovery=False)
                self.assertEqual(planned["occurrence"]["state"], "queued")
                provider = FunctionJobProvider({"effect": effect_job})
                service = SchedulerService(repository, provider)
                await service.recover()
                occurrence = repository.get_occurrence(planned["occurrence"]["occurrence_id"])
                self.assertEqual(occurrence["state"], "cancelled")
                self.assertEqual(occurrence["error_code"], "MISSED_SIDE_EFFECT")
                await service.poll()
                await service.wait_idle()
                self.assertEqual(calls, [])
                await service.aclose()
                repository.close()
        asyncio.run(scenario())

    def test_readonly_backfill_coalesces_to_exactly_one(self):
        async def scenario():
            calls = []

            async def read_job(context):
                calls.append(context.scheduled_at)
                return "read"

            repository = SchedulerRepository()
            now = time.time()
            schedule = repository.create_schedule(ScheduleSpec(
                name="read", handler="read", kind="interval", timezone_name="UTC",
                interval_seconds=10, start_at=iso_time(now - 105), read_only=True,
            ), now=now)
            service = SchedulerService(repository, FunctionJobProvider({"read": read_job}))
            recovery = await service.recover()
            planned = recovery["due"][0]
            self.assertGreaterEqual(planned["due_count"], 10)
            self.assertEqual(planned["coalesced"], planned["due_count"] - 1)
            self.assertTrue(planned["automatic_backfill"])
            await service.poll()
            await service.wait_idle()
            self.assertEqual(len(calls), 1)  # 只读最多补一次
            self.assertEqual(len(repository.list_occurrences(schedule_id=schedule["schedule_id"])), 1)
            await service.aclose()
        asyncio.run(scenario())

    def test_live_poll_coalesces_without_recovery_semantics(self):
        async def scenario():
            calls = []

            async def effect_job(context):
                calls.append(context.occurrence_id)
                return "effect"

            repository = SchedulerRepository()
            now = time.time()
            schedule = repository.create_schedule(ScheduleSpec(
                name="effect", handler="effect", kind="interval", timezone_name="UTC",
                interval_seconds=10, start_at=iso_time(now), read_only=False,
            ), now=now)
            service = SchedulerService(repository, FunctionJobProvider({"effect": effect_job}))
            planned = await service.poll(now=now + 35)
            await service.wait_idle()
            self.assertEqual(len(calls), 1)
            item = planned[0]
            self.assertEqual(item["due_count"], 3)
            self.assertEqual(item["coalesced"], 2)
            self.assertTrue(item["automatic_backfill"])  # not a restart recovery
            await service.aclose()
        asyncio.run(scenario())

    def test_disabled_schedule_never_enqueues(self):
        async def scenario():
            repository = SchedulerRepository()
            now = time.time()
            schedule = repository.create_schedule(ScheduleSpec(
                name="off", handler="job", kind="interval", timezone_name="UTC",
                interval_seconds=10, start_at=iso_time(now - 100), read_only=True,
            ), now=now)
            repository.set_enabled(schedule["schedule_id"], False)
            service = SchedulerService(repository, FunctionJobProvider({}))
            recovery = await service.recover()
            self.assertEqual(recovery["due"], [])
            self.assertEqual(await service.poll(), [])
            self.assertEqual(repository.list_occurrences(), [])
            await service.aclose()
        asyncio.run(scenario())

    def test_cron_missed_range_too_large_is_refused(self):
        repository = SchedulerRepository()
        now = time.time()
        schedule = repository.create_schedule(ScheduleSpec(
            name="ancient", handler="job", kind="cron", timezone_name="UTC",
            cron="* * * * *", start_at=iso_time(now - 20000 * 60), read_only=True,
        ), now=now)
        with self.assertRaises(SchedulerError) as caught:
            repository.enqueue_due(schedule["schedule_id"], now=now, recovery=True)
        self.assertEqual(caught.exception.code, "MISSED_RANGE_TOO_LARGE")
        self.assertEqual(repository.list_occurrences(), [])
        repository.close()

    def test_waiting_job_survives_restart_as_interrupted_not_waiting(self):
        async def scenario():
            async def waiting_job(context):
                return JobOutcome.waiting("needs approval")

            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "waiting.db"
                repository = SchedulerRepository(path)
                schedule = repository.create_schedule(ScheduleSpec(
                    name="wait", handler="wait", kind="once", timezone_name="UTC",
                    once_at=iso_time(time.time() + 3600),
                ))
                first = SchedulerService(repository, FunctionJobProvider({"wait": waiting_job}))
                occurrence = await first.trigger(schedule["schedule_id"])
                await first.wait_idle()
                self.assertEqual(repository.get_occurrence(occurrence["occurrence_id"])["state"], "waiting")
                await first.aclose()
                second = SchedulerService(SchedulerRepository(path), FunctionJobProvider({"wait": waiting_job}))
                await second.recover()
                # waiting is not running: recovery leaves it waiting for its explicit completion.
                self.assertEqual(second.repository.get_occurrence(occurrence["occurrence_id"])["state"], "waiting")
                completed = second.complete_waiting(occurrence["occurrence_id"], succeeded=True, output="approved")
                self.assertEqual(completed["state"], "succeeded")
                await second.aclose()
                repository.close()
                second.repository.close()
        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()