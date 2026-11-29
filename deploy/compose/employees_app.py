"""employees service composition (loopback 8106).

Owner surface: EmployeeRepository + EmployeeOrchestrator wired with the real
model-owner HTTP path (8111) and tools-owner HTTP executor (8103), then
create_router(orchestrator, prefix="/api/v1/employees"). seed_fixed_roster
(default_model_ref=dumate ref) runs idempotently at startup (NOTES #10).

The SAME employees owner DB is opened by the run composition (run README
section 4 in-process seam recipe): dispatch execution lives in the run
process; this service exposes cards/resolve/runs/events over HTTP. SQLite WAL
+ conditional mark_running guard against double execution across processes.

uvicorn --factory deploy.compose.employees_app:create_app
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from deploy.compose.common import (
    DEFAULT_MODEL_REF,
    data_dir,
    env,
    health_routes,
    iso_now,
    run_coroutine_sync,
    service_db,
)
from deploy.compose.employees_seams import build_orchestrator, fetch_tool_definitions, open_employees_repository

from services.employees.health import health as employees_health
from services.employees.router import create_router


def create_app() -> FastAPI:
    db_path = service_db("employees", "employees.db", "ATLAS_EMPLOYEES_DB")
    repository = open_employees_repository(db_path, model_ref=DEFAULT_MODEL_REF)
    model_url = env("ATLAS_RUN_MODEL_URL", "http://127.0.0.1:8111")
    tools_url = env("ATLAS_RUN_TOOLS_URL", "http://127.0.0.1:8103")
    tool_definitions = run_coroutine_sync(fetch_tool_definitions(tools_url))
    orchestrator = build_orchestrator(repository, model_url=model_url, tools_url=tools_url,
                                      tool_definitions=tool_definitions)
    employees_data = data_dir("employees")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        await orchestrator.aclose()
        repository.close()

    app = FastAPI(title="atlas-employees-service", version="1.0.0",
                  docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.include_router(create_router(orchestrator,
                                     workspace_root=str(employees_data / "workspaces"),
                                     default_model_ref=DEFAULT_MODEL_REF))

    def ready() -> tuple[int, dict[str, Any]]:
        payload = employees_health(orchestrator)
        ok = bool(payload.get("ok")) and bool(payload.get("ready"))
        body = {"status": "ready" if ok else "not_ready", "service": "employees",
                "version": "1.0.0", "schema_version": payload.get("schema_version", 2),
                "time": iso_now(),
                "checks": {"repository": {"status": "pass" if payload.get("ok") else "fail", "latency_ms": 0},
                           "orchestrator": {"status": "pass" if payload.get("ready") else "fail", "latency_ms": 0}}}
        return (200 if ok else 503), body

    def status() -> dict[str, Any]:
        payload = employees_health(orchestrator)
        return {"service": "employees", "version": "1.0.0", "time": iso_now(),
                "employees": payload.get("employees", 0), "runs": payload.get("runs", {}),
                "owned_tasks": payload.get("owned_tasks", 0),
                "default_model_ref": DEFAULT_MODEL_REF}

    health_routes(app, service="employees", version="1.0.0", ready=ready, status=status)
    app.state.employee_orchestrator = orchestrator
    return app