"""Run state machine and idempotent cancellation registry."""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, Optional, Set


class RunCancelled(asyncio.CancelledError):
    """Raised by cooperative run code when its cancellation token is set."""


class RunState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


_TRANSITIONS = {
    RunState.QUEUED: {RunState.RUNNING, RunState.CANCELLING, RunState.CANCELLED, RunState.FAILED},
    RunState.RUNNING: {
        RunState.WAITING_APPROVAL, RunState.CANCELLING, RunState.CANCELLED,
        RunState.SUCCEEDED, RunState.FAILED, RunState.INTERRUPTED,
    },
    RunState.WAITING_APPROVAL: {RunState.RUNNING, RunState.CANCELLING, RunState.CANCELLED, RunState.FAILED},
    RunState.CANCELLING: {RunState.CANCELLED, RunState.FAILED, RunState.INTERRUPTED},
    RunState.CANCELLED: set(),
    RunState.SUCCEEDED: set(),
    RunState.FAILED: set(),
    RunState.INTERRUPTED: {RunState.QUEUED, RunState.CANCELLED},
}


@dataclass
class RunRecord:
    run_id: str
    parent_run_id: Optional[str]
    state: RunState
    created_at: float
    updated_at: float
    cancellation: asyncio.Event = field(default_factory=asyncio.Event)
    tasks: Set[asyncio.Task] = field(default_factory=set)

    @property
    def terminal(self) -> bool:
        return self.state in {RunState.CANCELLED, RunState.SUCCEEDED, RunState.FAILED}


class RunRegistry:
    def __init__(self):
        self._runs: Dict[str, RunRecord] = {}
        self._lock = asyncio.Lock()

    async def create(self, *, parent_run_id: Optional[str] = None,
                     run_id: Optional[str] = None) -> RunRecord:
        if run_id and run_id in self._runs:
            return self._runs[run_id]
        now = time.time()
        record = RunRecord(
            run_id=run_id or f"run_{uuid.uuid4().hex[:20]}",
            parent_run_id=parent_run_id,
            state=RunState.QUEUED,
            created_at=now,
            updated_at=now,
        )
        async with self._lock:
            self._runs[record.run_id] = record
        return record

    def get(self, run_id: str) -> RunRecord:
        try:
            return self._runs[run_id]
        except KeyError as exc:
            raise KeyError(f"unknown run_id: {run_id}") from exc

    async def transition(self, run_id: str, target: RunState) -> RunRecord:
        async with self._lock:
            record = self.get(run_id)
            if record.state == target:
                return record
            if target not in _TRANSITIONS[record.state]:
                raise ValueError(f"illegal run transition: {record.state.value} -> {target.value}")
            record.state = target
            record.updated_at = time.time()
            return record

    def attach_task(self, run_id: str, task: asyncio.Task) -> None:
        record = self.get(run_id)
        record.tasks.add(task)
        task.add_done_callback(lambda _t: record.tasks.discard(_t))
        if record.cancellation.is_set() and task is not asyncio.current_task():
            task.cancel()

    def throw_if_cancelled(self, run_id: str) -> None:
        if self.get(run_id).cancellation.is_set():
            raise RunCancelled(run_id)

    async def cancel(self, run_id: str) -> RunRecord:
        """Idempotently request cancellation and cancel attached tasks.

        State becomes CANCELLING, not CANCELLED: the worker must still publish
        its terminal state after cleanup and partial-result persistence.
        """
        record = self.get(run_id)
        if not record.cancellation.is_set():
            record.cancellation.set()
            if not record.terminal:
                await self.transition(run_id, RunState.CANCELLING)
            current = asyncio.current_task()
            for task in list(record.tasks):
                if task is not current and not task.done():
                    task.cancel()
        return record

    async def mark_cancelled(self, run_id: str) -> RunRecord:
        return await self.transition(run_id, RunState.CANCELLED)
