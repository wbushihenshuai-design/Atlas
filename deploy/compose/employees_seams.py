"""run <-> employees in-process seam composition (run README section 4 recipe).

Verbatim mirror of tests/modules/run/test_flow_composition.py, with the fake
model replaced by the real model-owner HTTP path:

- EmployeeOrchestrator.model  = services.run.clients.ModelClient (M1 surface,
  POST 8111 /api/v1/chat/stream). The model service owns the dumate key; this
  process never sees it (contracts README SecretRef rule 2). ModelClient
  already implements the exact stream_with_failover duck signature the
  employees ModelGateway Protocol declares, with trust_env=False + shared SSL.
- EmployeeOrchestrator.models = StaticModelProvider mapping the seeded roster
  model_ref to a non-secret ProviderConfig (M1 mode: the model service applies
  its own configured provider/reasoning_effort=high).
- EmployeeOrchestrator.tool_executor = HTTP adapter to the tools owner (8103)
  speaking the frozen ToolCall DTO with a stable run_id:call_id idempotency key.

The flow joints (LoopController/SlotPool/run_check/build_copy/plan_loop) and
the resolver/timeout matrix/quota/cards/spec factories are the REAL employees
public objects, injected into services.run.service.create_app(**seams).
"""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from deploy.compose.common import (
    DEFAULT_MODEL_NAME,
    DEFAULT_MODEL_REF,
    DEFAULT_SCOPES,
    TENANT_USR,
    TENANT_WS,
    env,
    rfc3339_utc,
)

from services.employees import dispatch as emp_dispatch
from services.employees.cards import effective_parallel
from services.employees.loop import LoopController, SlotPool, plan_loop
from services.employees.models import (
    Budget,
    ChildSpec,
    EmployeeCard,
    GroupPolicy,
    RootSpec,
    new_id as emp_new_id,
)
from services.employees.orchestrator import EmployeeOrchestrator
from services.employees.provider import StaticModelProvider
from services.employees.repository import EmployeeRepository
from services.employees.testing import run_check
from services.employees.workspace import Workspace
from services.model.gateway import ProviderConfig
from services.run.clients import ModelClient, ToolsClient, context_headers
from services.run.ids import new_id


async def fetch_tool_definitions(tools_url: str, *, workspace_id: str = TENANT_WS,
                                 principal_id: str = TENANT_USR) -> list[dict[str, Any]]:
    """Registry snapshot for the employees orchestrator (fail fast if tools down)."""
    client = ToolsClient(tools_url, timeout_ms=10_000)
    headers = context_headers(new_id("req"), workspace_id=workspace_id,
                              principal_id=principal_id, scopes=["tools:execute"])
    return await client.list_tools(headers)


def build_orchestrator(repository: EmployeeRepository, *, model_url: str, tools_url: str,
                       model_ref: str = DEFAULT_MODEL_REF, model_name: str = DEFAULT_MODEL_NAME,
                       workspace_id: str = TENANT_WS, principal_id: str = TENANT_USR,
                       model_timeout_ms: int = 300_000,
                       tool_definitions: list[dict[str, Any]] | None = None) -> EmployeeOrchestrator:
    # Generous per-chunk HTTP timeout: dumate reasoning_effort=high can think
    # before the first byte; the orchestrator enforces the real budget deadline
    # per event via asyncio.wait_for (employees orchestrator._seconds_left).
    model = ModelClient(model_url, catalog_path="/api/v1/models",
                        generate_path="/api/v1/chat/stream", timeout_ms=model_timeout_ms)
    models = StaticModelProvider({
        model_ref: [ProviderConfig(provider_id="dumate", base_url=model_url,
                                   model=model_name, reasoning_effort="high")],
    })
    tools = ToolsClient(tools_url, timeout_ms=65_000)

    async def tool_executor(name: str, args: dict[str, Any], *, run_id: str) -> str:
        call_id = new_id("call")
        request_id = new_id("req")
        headers = context_headers(request_id, workspace_id=workspace_id,
                                  principal_id=principal_id, scopes=list(DEFAULT_SCOPES),
                                  run_id=run_id)
        call = {
            "call_id": call_id,
            "request_id": request_id,
            "run_id": run_id,
            "workspace_id": workspace_id,
            "principal": {"principal_id": principal_id, "kind": "user", "scopes": list(DEFAULT_SCOPES)},
            "tool": {"name": name, "version": "1.0.0"},
            "arguments": args,
            "idempotency_key": f"{run_id}:{call_id}",
            "deadline_at": rfc3339_utc(60),
            "timeout_ms": 60_000,
            "attempt": 1,
            "approval_ref": None,
        }
        result = await tools.execute(call, headers)
        return str(result.get("text") or "")

    return EmployeeOrchestrator(repository, model, models, tool_executor,
                                tool_definitions=tool_definitions or [])


def root_spec_factory(d: dict[str, Any]) -> RootSpec:
    return RootSpec(
        workspace_id=d["workspace_id"], principal_id=d["principal_id"],
        scopes=frozenset(d["scopes"]), budget=Budget(**d["budget"]),
        policy=GroupPolicy(**d["policy"]), request_id=d["request_id"],
    )


def child_spec_factory(d: dict[str, Any]) -> ChildSpec:
    return ChildSpec(
        employee_id=d["employee_id"], messages=tuple(d["messages"]),
        scopes=frozenset(d["scopes"]), allowed_tools=frozenset(d["allowed_tools"]),
        budget=Budget(**d["budget"]), workspace_id=d.get("workspace_id"),
        approval_policy=d.get("approval_policy", "default"),
        requires_review=bool(d.get("requires_review", False)),
    )


def build_seams(repository: EmployeeRepository, orchestrator: EmployeeOrchestrator, *,
                model_ref: str = DEFAULT_MODEL_REF, employees_data: Path,
                batch_limit: int = 10, turn_limit: int = 20) -> dict[str, Any]:
    """The full in-process seam set for services.run.service.create_app(**seams)."""
    slots = SlotPool(limit_for=lambda eid: effective_parallel(repository.get_employee(eid)))
    flow = LoopController(slot_pool=slots)
    homes = employees_data / "homes"
    workspaces = employees_data / "workspaces"
    copies = employees_data / "test-copies"
    copies.mkdir(parents=True, exist_ok=True)

    def resolver(**kwargs: Any) -> dict[str, Any]:
        # Mirrors employees router /dispatch/resolve (test_flow_composition verbatim).
        written = kwargs.pop("timeout_seconds", None)
        resolution = emp_dispatch.resolve_dispatch_target(
            repository.list_employees(), default_model_ref=model_ref, **kwargs)
        timeout = emp_dispatch.resolve_timeout(resolution.target, written, role=kwargs.get("role"))
        return {"target": resolution.target, "temporary": resolution.temporary,
                "candidates": resolution.candidates, "rejection_reason": resolution.rejection_reason,
                "timeout_seconds": timeout}

    def build_copy(loop: Any) -> Path:
        home = homes / loop.employee_id
        home.mkdir(parents=True, exist_ok=True)
        root = workspaces / loop.employee_id
        workspace = Workspace(home, root, loop.employee_id)
        return workspace.build_test_copy(copies / f"round-{loop.round_no}-{uuid.uuid4().hex[:6]}")

    def cards(card: dict[str, Any]) -> dict[str, Any]:
        return repository.create_employee(EmployeeCard(
            employee_id=emp_new_id("emp"), name=card["name"], role=card["role"], skills=(),
            model_ref=model_ref, kind=card.get("kind", "work"), custom=True,
        ))

    return {
        "dispatcher": orchestrator,
        "resolver": resolver,
        "timeout_policy": emp_dispatch,
        "slots": slots,
        "flow": flow,
        "check": run_check,
        "build_copy": build_copy,
        "planner": plan_loop,
        "quota": emp_dispatch.DispatchQuota(batch_limit=batch_limit, turn_limit=turn_limit),
        "cards": cards,
        "root_spec_factory": root_spec_factory,
        "child_spec_factory": child_spec_factory,
    }


def open_employees_repository(db_path: str, *, model_ref: str = DEFAULT_MODEL_REF) -> EmployeeRepository:
    """Employees owner DB + idempotent fixed-roster seed (NOTES #10 prerequisite)."""
    repository = EmployeeRepository(db_path)
    repository.seed_fixed_roster(default_model_ref=model_ref)
    return repository