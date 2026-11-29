"""run service composition (loopback 8102) with the IN-PROCESS employees seam.

run README section 4 path 2 (main-agent composition): the run app factory
instantiates the REAL EmployeeOrchestrator/LoopController/SlotPool(limit_for=
cards.effective_parallel)/run_check/Workspace/plan_loop/DispatchQuota against
the employees owner DB and injects them into services.run.service.create_app.
Flow joints and slot semantics therefore run in-process (HTTP-only mode cannot
drive fix/review rounds). ATLAS_RUN_EMPLOYEES_URL may still be set for the
status upstream projection; the injected dispatcher takes precedence over the
HTTP seam for every dispatch operation (DispatchService checks dispatcher
first).

Model path: employees helpers stream through the model OWNER (8111) via
services.run.clients.ModelClient (M1 surface). The dumate key never enters
this process. The run service's own runs use the same model owner.

uvicorn --factory deploy.compose.run_app:create_app
"""
from __future__ import annotations

from fastapi import FastAPI

from deploy.compose.common import DEFAULT_MODEL_REF, data_dir, env, run_coroutine_sync, service_db
from deploy.compose.employees_seams import (
    build_orchestrator,
    build_seams,
    fetch_tool_definitions,
    open_employees_repository,
)

from services.run.config import RunConfig
from services.run.service import create_app as run_create_app


def create_app() -> FastAPI:
    config = RunConfig.from_env()
    employees_db = service_db("employees", "employees.db", "ATLAS_EMPLOYEES_DB")
    repository = open_employees_repository(employees_db, model_ref=DEFAULT_MODEL_REF)
    # Fail fast when the tools owner is unreachable: helpers must see the real
    # registry snapshot (the up script starts tools/artifacts before run).
    tool_definitions = run_coroutine_sync(fetch_tool_definitions(config.tools_url))
    orchestrator = build_orchestrator(
        repository,
        model_url=config.model_url,
        tools_url=config.tools_url,
        model_ref=DEFAULT_MODEL_REF,
        model_name=env("ATLAS_EMPLOYEES_MODEL_NAME", "deepseek-v4.1-flash"),
        workspace_id=config.workspace_id,
        principal_id=config.principal_id,
        model_timeout_ms=max(config.upstream_timeout_ms, 300_000),
        tool_definitions=tool_definitions,
    )
    seams = build_seams(repository, orchestrator, model_ref=DEFAULT_MODEL_REF,
                        employees_data=data_dir("employees"),
                        batch_limit=config.dispatch_batch_limit,
                        turn_limit=config.dispatch_turn_limit)
    return run_create_app(config=config, **seams)