"""Readiness, owned-task visibility and migration proposal."""
from __future__ import annotations

from typing import Any

from services.scheduler.repository import MIGRATION_SPEC
from services.scheduler.service import SchedulerService


def health(service: SchedulerService) -> dict[str, Any]:
    payload = service.health()
    payload.update({"service": "scheduler", "ready": not payload["closed"] and not payload["last_error"],
                    "migration_spec": MIGRATION_SPEC})
    return payload
