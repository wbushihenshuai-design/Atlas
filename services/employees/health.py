"""Readiness and migration proposal exposed without shared-store access."""
from __future__ import annotations

from typing import Any

from services.employees.orchestrator import EmployeeOrchestrator
from services.employees.repository import MIGRATION_SPEC


def health(service: EmployeeOrchestrator) -> dict[str, Any]:
    payload = service.health()
    payload.update({"service": "employees", "ready": not payload["closed"],
                    "migration_spec": MIGRATION_SPEC})
    return payload
