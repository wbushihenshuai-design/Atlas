from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from services.employees.models import Budget, ChildSpec, EmployeeCard, GroupPolicy, RootSpec, iso_time
from services.employees.provider import StaticModelProvider
from services.model.gateway import ProviderConfig


class FakeModel:
    def __init__(self, scripts: dict[str, list[list[Any]]]):
        self.scripts = scripts
        self.calls = Counter()

    async def stream_with_failover(self, configs, messages, tools, *, temperature=0.3):
        configs = list(configs)
        model = configs[0].model
        rounds = self.scripts[model]
        index = min(self.calls[model], len(rounds) - 1)
        self.calls[model] += 1
        for event in rounds[index]:
            if callable(event):
                await event()
            elif isinstance(event, Exception):
                raise event
            else:
                yield dict(event)


def text_round(text: str, *, input_tokens: int = 2, output_tokens: int = 2) -> list[dict[str, Any]]:
    return [
        {"type": "delta", "text": text},
        {"type": "usage", "usage": {"prompt_tokens": input_tokens, "completion_tokens": output_tokens}},
        {"type": "finish", "reason": "stop"},
    ]


def budget(*, seconds: float = 10, steps: int = 10, tools: int = 10,
           input_tokens: int = 10_000, output_tokens: int = 1_000) -> Budget:
    deadline = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return Budget(
        deadline_at=deadline.isoformat(), max_elapsed_ms=max(1000, int(seconds * 1000)),
        max_steps=steps, max_tool_calls=tools, max_input_tokens=input_tokens, max_output_tokens=output_tokens,
    )


def root_spec(*, max_depth: int = 2, max_concurrency: int = 4, seconds: float = 15) -> RootSpec:
    return RootSpec(
        workspace_id="ws_test", principal_id="usr_test", scopes=frozenset({"runs:write", "tools:read"}),
        budget=budget(seconds=seconds, steps=100, tools=50, input_tokens=100_000, output_tokens=20_000),
        policy=GroupPolicy(max_depth=max_depth, max_concurrency=max_concurrency),
    )


def child_spec(employee_id: str, text: str = "go", *, review: bool = False,
               child_budget: Budget | None = None, tools: frozenset[str] | None = None,
               scopes: frozenset[str] | None = None) -> ChildSpec:
    return ChildSpec(
        employee_id=employee_id, messages=({"role": "user", "content": text},),
        scopes=scopes if scopes is not None else frozenset({"runs:write"}),
        allowed_tools=tools if tools is not None else frozenset(),
        budget=child_budget or budget(), requires_review=review,
    )


def provider_for(*model_refs: str) -> StaticModelProvider:
    return StaticModelProvider({
        model_ref: [ProviderConfig("fake", "http://fake.invalid/v1", model_ref)] for model_ref in model_refs
    })


def add_employee(service, employee_id: str, model_ref: str | None = None) -> None:
    service.repository.create_employee(EmployeeCard(
        employee_id=employee_id, name=employee_id, role="tester", skills=("synthetic",),
        model_ref=model_ref or employee_id,
    ))


async def never_tool(name, args, *, run_id):
    raise AssertionError(f"unexpected tool call: {name}")
