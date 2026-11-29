"""scheduler service composition (loopback 8107).

Recipe: SchedulerRepository(db, workspace/principal binding) +
FunctionJobProvider (Wave 1: no production job handlers registered yet; the
CRUD/board/trigger surface is live, occurrences for unknown handlers fail
closed at invoke time) -> SchedulerService -> create_router.

The poller starts with the app lifespan and stops cleanly on shutdown.

uvicorn --factory deploy.compose.scheduler_app:create_app
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from deploy.compose.common import TENANT_USR, TENANT_WS, env, health_routes, iso_now, service_db

from services.scheduler.health import health as scheduler_health
from services.scheduler.provider import FunctionJobProvider
from services.scheduler.repository import SchedulerRepository
from services.scheduler.router import create_router
from services.scheduler.service import SchedulerService


def _run_creator(run_url: str):
    """Back the run-dispatch handler with the run owner's frozen create surface."""
    import httpx

    async def create_run(run_spec: dict) -> Any:
        principal = run_spec["principal"]
        headers = {
            "Content-Type": "application/json",
            "X-Request-ID": run_spec["request_id"],
            "X-Workspace-ID": run_spec["workspace_id"],
            "X-Principal-ID": principal["principal_id"],
            "X-Principal-Kind": principal.get("kind", "user"),
            "X-Scopes": ",".join(principal.get("scopes", [])),
            "X-Run-ID": run_spec["run_id"],
            "Idempotency-Key": run_spec["idempotency_key"],
        }
        async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
            response = await client.post(f"{run_url}/internal/v1/runs", json=run_spec, headers=headers)
        if response.status_code >= 400:
            raise RuntimeError(f"run owner returned HTTP {response.status_code}")
        return response.json()

    return create_run


def create_app() -> FastAPI:
    db_path = service_db("scheduler", "scheduler.db", "ATLAS_SCHEDULER_DB")
    repository = SchedulerRepository(db_path, workspace_id=TENANT_WS, principal_id=TENANT_USR)
    jobs = FunctionJobProvider()
    # Production handler (P12): dispatch a run when a run owner URL is configured.
    # Without it the provider stays empty (prior behaviour); CRUD/poller unchanged.
    run_url = env("ATLAS_SCHEDULER_RUN_URL", "")
    if run_url:
        from deploy.compose.scheduler_handlers import run_dispatch_handler
        jobs.register("run_dispatch", run_dispatch_handler(_run_creator(run_url)))
    service = SchedulerService(repository, jobs,
                               poll_interval=float(env("ATLAS_SCHEDULER_POLL_INTERVAL", "0.25")),
                               max_concurrency=int(env("ATLAS_SCHEDULER_MAX_CONCURRENCY", "4")))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await service.start()
        yield
        await service.aclose()
        repository.close()

    app = FastAPI(title="atlas-scheduler-service", version="1.0.0",
                  docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.include_router(create_router(service))

    def ready() -> tuple[int, dict[str, Any]]:
        payload = scheduler_health(service)
        ok = bool(payload.get("ok", True)) and bool(payload.get("ready"))
        body = {"status": "ready" if ok else "not_ready", "service": "scheduler",
                "version": "1.0.0", "schema_version": payload.get("schema_version", 2),
                "time": iso_now(),
                "checks": {"repository": {"status": "pass" if payload.get("ok", True) else "fail", "latency_ms": 0},
                           "poller": {"status": "pass" if payload.get("running") else "fail", "latency_ms": 0}}}
        return (200 if ok else 503), body

    def status() -> dict[str, Any]:
        payload = scheduler_health(service)
        return {"service": "scheduler", "version": "1.0.0", "time": iso_now(),
                "running": payload.get("running", False),
                "owned_tasks": payload.get("owned_tasks", 0),
                "schedules": payload.get("schedules", 0),
                "job_handlers": []}

    health_routes(app, service="scheduler", version="1.0.0", ready=ready, status=status)
    app.state.scheduler_service = service
    return app