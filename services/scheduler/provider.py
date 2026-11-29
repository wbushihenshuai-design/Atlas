"""Explicit job-handler registry; no dynamic imports or implicit side effects."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Protocol

from services.scheduler.models import JobOutcome, ScheduleSpec


@dataclass(frozen=True)
class JobContext:
    occurrence_id: str
    schedule_id: str
    scheduled_at: str
    attempt: int
    spec: ScheduleSpec


class JobHandler(Protocol):
    async def __call__(self, context: JobContext) -> JobOutcome | str | None: ...


class FunctionJobProvider:
    def __init__(self, handlers: dict[str, Callable[[JobContext], Awaitable[JobOutcome | str | None]]] | None = None):
        self._handlers = dict(handlers or {})

    def register(self, name: str, handler: Callable[[JobContext], Awaitable[JobOutcome | str | None]]) -> None:
        if not name or name in self._handlers:
            raise ValueError("handler name must be non-empty and unique")
        self._handlers[name] = handler

    async def invoke(self, context: JobContext) -> JobOutcome:
        try:
            handler = self._handlers[context.spec.handler]
        except KeyError as exc:
            raise ValueError(f"unknown job handler: {context.spec.handler}") from exc
        result = await handler(context)
        if result is None:
            return JobOutcome.success()
        if isinstance(result, str):
            return JobOutcome.success(result)
        if not isinstance(result, JobOutcome):
            raise TypeError("job handlers must return JobOutcome, str or None")
        return result
