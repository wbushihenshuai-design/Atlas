"""Single-owner scheduler loop, bounded workers, restart recovery and board snapshots."""
from __future__ import annotations

import asyncio
import math
import time
from collections import Counter
from typing import Any

from services.scheduler.models import JobOutcome, OccurrenceState, ScheduleSpec, SchedulerError, iso_time
from services.scheduler.provider import FunctionJobProvider, JobContext
from services.scheduler.repository import SchedulerRepository


class SchedulerService:
    def __init__(self, repository: SchedulerRepository, jobs: FunctionJobProvider, *,
                 poll_interval: float = 0.25, max_concurrency: int = 4):
        if poll_interval <= 0 or max_concurrency < 1:
            raise ValueError("poll_interval must be positive and max_concurrency >= 1")
        self.repository = repository
        self.jobs = jobs
        self.poll_interval = poll_interval
        self.max_concurrency = max_concurrency
        self._poller: asyncio.Task | None = None
        self._tasks: dict[str, asyncio.Task] = {}
        self._running = False
        self._closed = False
        self._last_error: str | None = None

    def create_schedule(self, spec: ScheduleSpec) -> dict[str, Any]:
        return self.repository.create_schedule(spec)

    async def start(self) -> None:
        if self._closed:
            raise SchedulerError("SERVICE_CLOSED", "scheduler is closed")
        if self._running:
            return
        await self.recover()
        self._running = True
        self._poller = asyncio.create_task(self._poll_loop(), name="atlas-scheduler-poller")

    async def recover(self) -> dict[str, Any]:
        if any(not task.done() for task in self._tasks.values()):
            raise SchedulerError("SERVICE_ACTIVE", "stop workers before recovery")
        interrupted = self.repository.recover_running()
        cancelled_queued = self.repository.cancel_missed_queued_side_effects()
        due = []
        for schedule in self.repository.list_schedules():
            planned = self.repository.enqueue_due(schedule["schedule_id"], now=time.time(), recovery=True)
            if planned:
                due.append(planned)
        return {"interrupted": interrupted, "cancelled_queued": cancelled_queued, "due": due}

    async def stop(self) -> None:
        self._running = False
        current = asyncio.current_task()
        if self._poller and self._poller is not current:
            self._poller.cancel()
            await asyncio.gather(self._poller, return_exceptions=True)
        self._poller = None
        tasks = [task for task in self._tasks.values() if not task.done() and task is not current]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.repository.recover_running()

    async def aclose(self) -> None:
        if not self._closed:
            await self.stop()
            self._closed = True

    async def _poll_loop(self) -> None:
        while self._running:
            try:
                await self.poll()
                self._last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = f"{type(exc).__name__}: {exc}"
            try:
                await asyncio.sleep(self.poll_interval)
            except asyncio.CancelledError:
                raise

    async def poll(self, *, now: float | None = None) -> list[dict[str, Any]]:
        current = time.time() if now is None else now
        planned = []
        for schedule in self.repository.list_schedules():
            item = self.repository.enqueue_due(schedule["schedule_id"], now=current, recovery=False)
            if item:
                planned.append(item)
        await self._dispatch()
        return planned

    async def _dispatch(self) -> int:
        if self._closed:
            return 0
        active = sum(not task.done() for task in self._tasks.values())
        queued = self.repository.claim_queued(max(0, self.max_concurrency - active))
        for occurrence in queued:
            if occurrence["occurrence_id"] in self._tasks and not self._tasks[occurrence["occurrence_id"]].done():
                raise RuntimeError("occurrence claimed twice")
            self._tasks[occurrence["occurrence_id"]] = asyncio.create_task(
                self._execute(occurrence["occurrence_id"], occurrence["attempt"])
            )
        return len(queued)

    async def wait_idle(self) -> None:
        while True:
            tasks = [task for task in self._tasks.values() if not task.done()]
            if not tasks:
                return
            await asyncio.gather(*tasks, return_exceptions=True)

    async def trigger(self, schedule_id: str) -> dict[str, Any]:
        occurrence = self.repository.trigger(schedule_id)
        await self._dispatch()
        return self.repository.get_occurrence(occurrence["occurrence_id"])

    async def cancel(self, occurrence_id: str, reason: str = "requested") -> dict[str, Any]:
        self.repository.request_cancel(occurrence_id, reason)
        task = self._tasks.get(occurrence_id)
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        occurrence = self.repository.get_occurrence(occurrence_id)
        if occurrence["state"] == "running" and occurrence["cancel_requested"]:
            self.repository.mark_cancelled(occurrence_id, occurrence["attempt"])
        return self.repository.get_occurrence(occurrence_id)

    async def retry(self, occurrence_id: str) -> dict[str, Any]:
        occurrence = self.repository.retry(occurrence_id)
        await self._dispatch()
        return self.repository.get_occurrence(occurrence["occurrence_id"])

    def complete_waiting(self, occurrence_id: str, *, succeeded: bool,
                         output: str = "", error: str = "") -> dict[str, Any]:
        occurrence = self.repository.get_occurrence(occurrence_id)
        if not self.repository.complete_waiting(occurrence_id, occurrence["attempt"], succeeded=succeeded,
                                                output=output, error=error):
            raise SchedulerError("STALE_OCCURRENCE_ATTEMPT", "waiting completion was not accepted")
        return self.repository.get_occurrence(occurrence_id)

    async def _execute(self, occurrence_id: str, attempt: int) -> None:
        occurrence = self.repository.get_occurrence(occurrence_id)
        schedule = self.repository.get_schedule(occurrence["schedule_id"])
        context = JobContext(
            occurrence_id=occurrence_id, schedule_id=schedule["schedule_id"],
            scheduled_at=occurrence["scheduled_at"], attempt=attempt, spec=schedule["spec"],
        )
        try:
            outcome = await asyncio.wait_for(self.jobs.invoke(context), schedule["spec"].timeout_seconds)
            if outcome.state == "succeeded":
                self.repository.succeed(occurrence_id, attempt, outcome.output)
            elif outcome.state == "failed":
                self.repository.fail(occurrence_id, attempt, "JOB_FAILED", outcome.error)
            elif outcome.state == "waiting":
                self.repository.mark_waiting(occurrence_id, attempt, outcome.output)
        except asyncio.CancelledError:
            current = self.repository.get_occurrence(occurrence_id)
            if current["cancel_requested"]:
                self.repository.mark_cancelled(occurrence_id, attempt)
            else:
                self.repository.mark_interrupted(occurrence_id, attempt)
        except TimeoutError:
            self.repository.fail(occurrence_id, attempt, "JOB_TIMEOUT", "job exceeded its timeout")
        except Exception as exc:
            self.repository.fail(occurrence_id, attempt, "JOB_FAILED", f"{type(exc).__name__}: {exc}")

    def board(self, *, limit: int = 200) -> dict[str, Any]:
        schedules = []
        for item in self.repository.list_schedules():
            spec: ScheduleSpec = item["spec"]
            next_run = item["next_run_at"]
            schedules.append({
                "schedule_id": item["schedule_id"], "enabled": item["enabled"], **spec.to_dict(),
                "next_run_at": None if math.isinf(next_run) else iso_time(next_run),
                "created_at": item["created_at"], "updated_at": item["updated_at"],
            })
        occurrences = self.repository.list_occurrences(limit=limit)
        counts = Counter(item["state"] for item in occurrences)
        return {"schedules": schedules, "occurrences": occurrences, "counts": dict(counts)}

    def health(self) -> dict[str, Any]:
        return {**self.repository.health(), "running": self._running, "closed": self._closed,
                "poller_owned": bool(self._poller and not self._poller.done()),
                "owned_tasks": sum(not task.done() for task in self._tasks.values()),
                "last_error": self._last_error}
