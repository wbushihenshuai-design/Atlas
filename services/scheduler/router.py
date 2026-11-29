"""Scheduler and board HTTP adapter; no production handler is registered here."""
from __future__ import annotations

import math
from typing import Any

from fastapi import APIRouter, Body, HTTPException

from services.scheduler.health import health
from services.scheduler.models import ScheduleSpec, SchedulerError, iso_time
from services.scheduler.service import SchedulerService


def _http_error(exc: Exception) -> None:
    if isinstance(exc, SchedulerError):
        status = 404 if exc.code.endswith("NOT_FOUND") else 409
        raise HTTPException(status, {"code": exc.code, "message": str(exc)}) from exc
    if isinstance(exc, ValueError):
        raise HTTPException(422, {"code": "INVALID_REQUEST", "message": str(exc)}) from exc
    raise exc


def _schedule_public(item: dict[str, Any]) -> dict[str, Any]:
    next_run = item["next_run_at"]
    return {
        "schedule_id": item["schedule_id"], "enabled": item["enabled"], **item["spec"].to_dict(),
        "next_run_at": None if math.isinf(next_run) else iso_time(next_run),
        "created_at": item["created_at"], "updated_at": item["updated_at"],
    }


def create_router(service: SchedulerService, *, prefix: str = "/api/v1/scheduler") -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["scheduler"])

    @router.get("/health")
    def get_health() -> dict[str, Any]:
        return health(service)

    @router.get("/board")
    def board(limit: int = 200) -> dict[str, Any]:
        return service.board(limit=limit)

    @router.post("/schedules", status_code=201)
    def create_schedule(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return _schedule_public(service.create_schedule(ScheduleSpec(**payload)))
        except (ValueError, TypeError, SchedulerError) as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.get("/schedules")
    def schedules() -> list[dict[str, Any]]:
        return [_schedule_public(item) for item in service.repository.list_schedules()]

    @router.patch("/schedules/{schedule_id}")
    def set_enabled(schedule_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return _schedule_public(service.repository.set_enabled(schedule_id, bool(payload["enabled"])))
        except (KeyError, SchedulerError) as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.post("/schedules/{schedule_id}/trigger", status_code=202)
    async def trigger(schedule_id: str) -> dict[str, Any]:
        try:
            return await service.trigger(schedule_id)
        except SchedulerError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.get("/occurrences")
    def occurrences(schedule_id: str | None = None, state: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        try:
            return service.repository.list_occurrences(schedule_id=schedule_id, state=state, limit=limit)
        except ValueError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.get("/occurrences/{occurrence_id}")
    def occurrence(occurrence_id: str) -> dict[str, Any]:
        try:
            return service.repository.get_occurrence(occurrence_id)
        except SchedulerError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.get("/occurrences/{occurrence_id}/events")
    def occurrence_events(occurrence_id: str, limit: int = 1000) -> list[dict[str, Any]]:
        try:
            return service.repository.list_events(occurrence_id=occurrence_id, limit=limit)
        except ValueError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.get("/events")
    def events(schedule_id: str | None = None, occurrence_id: str | None = None,
               unpublished_only: bool = False, limit: int = 1000) -> list[dict[str, Any]]:
        """Outbox relay surface: at-least-once fetch; consumers dedupe by (consumer_name, event_id)."""
        try:
            return service.repository.list_events(schedule_id=schedule_id, occurrence_id=occurrence_id,
                                                  unpublished_only=unpublished_only, limit=limit)
        except ValueError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.post("/events/mark-published")
    def mark_events_published(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return {"marked": service.repository.mark_events_published(list(payload.get("event_ids", [])))}

    @router.post("/occurrences/{occurrence_id}/cancel")
    async def cancel(occurrence_id: str, payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        try:
            return await service.cancel(occurrence_id, (payload or {}).get("reason", "requested"))
        except SchedulerError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.post("/occurrences/{occurrence_id}/retry")
    async def retry(occurrence_id: str) -> dict[str, Any]:
        try:
            return await service.retry(occurrence_id)
        except SchedulerError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.post("/occurrences/{occurrence_id}/complete")
    def complete(occurrence_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return service.complete_waiting(
                occurrence_id, succeeded=bool(payload["succeeded"]),
                output=payload.get("output", ""), error=payload.get("error", ""),
            )
        except (KeyError, ValueError, SchedulerError) as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.post("/start")
    async def start() -> dict[str, Any]:
        try:
            await service.start()
            return health(service)
        except SchedulerError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    @router.post("/stop")
    async def stop() -> dict[str, Any]:
        await service.stop()
        return health(service)

    @router.post("/poll")
    async def poll() -> dict[str, Any]:
        planned = await service.poll()
        return {"planned": planned, "health": health(service)}

    @router.post("/recover")
    async def recover() -> dict[str, Any]:
        try:
            return await service.recover()
        except SchedulerError as exc:
            _http_error(exc)
        raise AssertionError("unreachable")

    return router
