from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path

from services.scheduler.models import JobOutcome, ScheduleSpec, SchedulerError, initial_next, iso_time, timestamp
from services.scheduler.provider import FunctionJobProvider
from services.scheduler.repository import SchedulerRepository
from services.scheduler.service import SchedulerService


class SchedulerTests(unittest.TestCase):
    def test_cron_requires_timezone_and_uses_iana_zone(self):
        spec = ScheduleSpec(
            name="morning", handler="noop", kind="cron", timezone_name="Asia/Shanghai",
            cron="0 9 * * *", start_at="2026-01-01T00:00:00+00:00",
        )
        self.assertEqual(iso_time(initial_next(spec, 0)), "2026-01-01T01:00:00Z")
        with self.assertRaisesRegex(ValueError, "explicit timezone"):
            ScheduleSpec(name="bad", handler="noop", kind="once", timezone_name="UTC", once_at="2026-01-01T00:00:00")
        with self.assertRaisesRegex(ValueError, "unknown IANA timezone"):
            ScheduleSpec(name="bad", handler="noop", kind="once", timezone_name="Mars/Base", once_at="2026-01-01T00:00:00Z")

    def test_occurrence_deduplication_and_readonly_board(self):
        async def scenario():
            calls = []

            async def job(context):
                calls.append(context.occurrence_id)
                return "ok"

            repository = SchedulerRepository()
            service = SchedulerService(repository, FunctionJobProvider({"read": job}))
            now = time.time()
            schedule = repository.create_schedule(ScheduleSpec(
                name="read", handler="read", kind="once", timezone_name="UTC",
                once_at=iso_time(now + 0.02), read_only=True,
            ), now=now)
            await service.poll(now=now + 0.03)
            await service.wait_idle()
            await service.poll(now=now + 0.03)
            occurrences = repository.list_occurrences(schedule_id=schedule["schedule_id"])
            self.assertEqual(len(occurrences), 1)
            self.assertEqual(occurrences[0]["state"], "succeeded")
            self.assertEqual(calls, [occurrences[0]["occurrence_id"]])
            board = service.board()
            self.assertEqual(board["counts"], {"succeeded": 1})
            self.assertIsNone(board["schedules"][0]["next_run_at"])
            self.assertEqual(repository.health()["schema_version"], 2)
            await service.aclose()
        asyncio.run(scenario())

    def test_failure_cannot_be_overwritten_and_retry_reuses_occurrence(self):
        async def scenario():
            calls = 0

            async def flaky(context):
                nonlocal calls
                calls += 1
                if context.attempt == 1:
                    raise RuntimeError("synthetic failure")
                return "recovered"

            repository = SchedulerRepository()
            service = SchedulerService(repository, FunctionJobProvider({"flaky": flaky}))
            now = time.time()
            schedule = repository.create_schedule(ScheduleSpec(
                name="flaky", handler="flaky", kind="once", timezone_name="UTC", once_at=iso_time(now + 0.01),
            ), now=now)
            await service.poll(now=now + 0.02)
            await service.wait_idle()
            occurrence = repository.list_occurrences()[0]
            self.assertEqual(occurrence["state"], "failed")
            self.assertIn("synthetic failure", occurrence["error_message"])
            self.assertFalse(repository.succeed(occurrence["occurrence_id"], occurrence["attempt"], "forged"))
            self.assertFalse(repository.fail(occurrence["occurrence_id"], occurrence["attempt"] + 1, "FORGED", "stale"))
            self.assertEqual(repository.get_occurrence(occurrence["occurrence_id"])["state"], "failed")
            retried = await service.retry(occurrence["occurrence_id"])
            await service.wait_idle()
            retried = repository.get_occurrence(retried["occurrence_id"])
            self.assertEqual(retried["occurrence_id"], occurrence["occurrence_id"])
            self.assertEqual(retried["attempt"], 2)
            self.assertEqual(retried["state"], "succeeded")
            self.assertEqual(retried["output"], "recovered")
            self.assertEqual(calls, 2)
            self.assertEqual(len(repository.list_occurrences()), 1)
            with self.assertRaises(SchedulerError):
                await service.cancel(occurrence["occurrence_id"])
            await service.aclose()
        asyncio.run(scenario())

    def test_waiting_completion_and_running_cancellation(self):
        async def scenario():
            started = asyncio.Event()

            async def controlled(context):
                if context.spec.name == "wait":
                    return JobOutcome.waiting("approval needed")
                started.set()
                if context.attempt == 1:
                    await asyncio.Event().wait()
                return "after retry"

            repository = SchedulerRepository()
            service = SchedulerService(repository, FunctionJobProvider({"controlled": controlled}))
            now = time.time()
            waiting = repository.create_schedule(ScheduleSpec(
                name="wait", handler="controlled", kind="once", timezone_name="UTC", once_at=iso_time(now + 0.01),
            ), now=now)
            running = repository.create_schedule(ScheduleSpec(
                name="cancel", handler="controlled", kind="once", timezone_name="UTC",
                once_at=iso_time(now + 3600),
            ), now=now)
            await service.poll(now=now + 0.02)
            await service.wait_idle()
            waiting_occurrence = repository.list_occurrences(schedule_id=waiting["schedule_id"])[0]
            self.assertEqual(waiting_occurrence["state"], "waiting")
            completed = service.complete_waiting(waiting_occurrence["occurrence_id"], succeeded=True, output="approved")
            self.assertEqual(completed["state"], "succeeded")
            with self.assertRaises(SchedulerError):
                service.complete_waiting(waiting_occurrence["occurrence_id"], succeeded=False, error="forged late failure")

            running_occurrence = await service.trigger(running["schedule_id"])
            await asyncio.wait_for(started.wait(), 1)
            cancelled = await service.cancel(running_occurrence["occurrence_id"], "test")
            self.assertEqual(cancelled["state"], "cancelled")
            retried = await service.retry(running_occurrence["occurrence_id"])
            await service.wait_idle()
            self.assertEqual(repository.get_occurrence(retried["occurrence_id"])["state"], "succeeded")
            self.assertEqual(service.health()["owned_tasks"], 0)
            await service.aclose()
        asyncio.run(scenario())

    def test_restart_backfills_readonly_once_and_side_effect_never(self):
        async def scenario():
            calls = {"read": 0, "effect": 0}

            async def read_job(context):
                calls["read"] += 1
                return "read"

            async def effect_job(context):
                calls["effect"] += 1
                return "effect"

            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "scheduler.db"
                repository = SchedulerRepository(path)
                now = time.time()
                start = iso_time(now - 105)
                read = repository.create_schedule(ScheduleSpec(
                    name="read", handler="read", kind="interval", timezone_name="UTC", interval_seconds=10,
                    start_at=start, read_only=True,
                ), now=now)
                effect = repository.create_schedule(ScheduleSpec(
                    name="effect", handler="effect", kind="interval", timezone_name="UTC", interval_seconds=10,
                    start_at=start, read_only=False,
                ), now=now)
                provider = FunctionJobProvider({"read": read_job, "effect": effect_job})
                first = SchedulerService(repository, provider)
                recovery = await first.recover()
                self.assertEqual(len(recovery["due"]), 2)
                read_occurrence = repository.list_occurrences(schedule_id=read["schedule_id"])[0]
                effect_occurrence = repository.list_occurrences(schedule_id=effect["schedule_id"])[0]
                self.assertEqual(read_occurrence["state"], "queued")
                self.assertEqual(effect_occurrence["state"], "cancelled")
                self.assertEqual(effect_occurrence["error_code"], "MISSED_SIDE_EFFECT")
                await first.poll()
                await first.wait_idle()
                self.assertEqual(calls, {"read": 1, "effect": 0})
                self.assertEqual(repository.get_occurrence(read_occurrence["occurrence_id"])["state"], "succeeded")
                await first.aclose()

                second = SchedulerService(SchedulerRepository(path), provider)
                await second.recover()
                await second.poll()
                await second.wait_idle()
                self.assertEqual(calls, {"read": 1, "effect": 0})
                self.assertEqual(len(second.repository.list_occurrences()), 2)
                await second.aclose()
                repository.close()
                second.repository.close()
        asyncio.run(scenario())

    def test_restart_marks_running_interrupted_and_requires_explicit_retry(self):
        async def scenario():
            started = asyncio.Event()
            calls = 0

            async def job(context):
                nonlocal calls
                calls += 1
                started.set()
                if context.attempt == 1:
                    await asyncio.Event().wait()
                return "recovered"

            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "scheduler-running.db"
                repository = SchedulerRepository(path)
                schedule = repository.create_schedule(ScheduleSpec(
                    name="once", handler="job", kind="once", timezone_name="UTC",
                    once_at=iso_time(time.time() + 3600),
                ))
                provider = FunctionJobProvider({"job": job})
                first = SchedulerService(repository, provider)
                occurrence = await first.trigger(schedule["schedule_id"])
                await asyncio.wait_for(started.wait(), 1)
                await first.stop()
                self.assertEqual(repository.get_occurrence(occurrence["occurrence_id"])["state"], "interrupted")

                second = SchedulerService(SchedulerRepository(path), provider)
                await second.recover()
                await second.poll()
                await second.wait_idle()
                self.assertEqual(calls, 1)
                self.assertEqual(second.repository.get_occurrence(occurrence["occurrence_id"])["state"], "interrupted")
                await second.retry(occurrence["occurrence_id"])
                await second.wait_idle()
                recovered = second.repository.get_occurrence(occurrence["occurrence_id"])
                self.assertEqual(recovered["state"], "succeeded")
                self.assertEqual(recovered["attempt"], 2)
                self.assertEqual(calls, 2)
                await second.aclose()
                repository.close()
                second.repository.close()
        asyncio.run(scenario())

    def test_single_owned_poller_can_start_and_stop(self):
        async def scenario():
            repository = SchedulerRepository()
            service = SchedulerService(repository, FunctionJobProvider(), poll_interval=0.02)
            await service.start()
            await service.start()
            self.assertTrue(service.health()["poller_owned"])
            self.assertEqual(service.health()["owned_tasks"], 0)
            await service.stop()
            self.assertFalse(service.health()["poller_owned"])
            self.assertEqual(service.health()["owned_tasks"], 0)
            await service.aclose()
        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
