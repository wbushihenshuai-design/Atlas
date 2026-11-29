"""Production scheduler handler: dispatch a run (P12).

The scheduler previously had CRUD/poller but zero registered handlers. This
factory builds a run-dispatch handler from an injectable ``create_run`` coroutine
(the composition backs it with the run owner HTTP client). The occurrence returns
``waiting(run_id)`` because the run executes asynchronously; a run-completion
callback later calls ``complete_waiting``. Idempotency key is bound to the
occurrence so a retried dispatch does not create a second run.
"""
from __future__ import annotations

import os
from typing import Any, Awaitable, Callable

from services.scheduler.models import JobOutcome, new_id
from services.scheduler.provider import JobContext

DEFAULT_WORKSPACE = "ws_019b0000-0000-7000-8000-000000000002"
DEFAULT_PRINCIPAL = "usr_019b0000-0000-7000-8000-000000000005"


def run_dispatch_handler(create_run: Callable[[dict], Awaitable[Any]], *,
                         model: str | None = None, reasoning: str = "medium",
                         allowed_tools: list[str] | None = None,
                         timeout_seconds: float = 600.0) -> Callable[[JobContext], Awaitable[JobOutcome]]:
    default_model = (model or os.environ.get("LLM_MODEL") or "deepseek-v4.1-flash").strip()
    async def handler(context: JobContext) -> JobOutcome:
        spec = context.spec
        payload = spec.payload or {}
        message = payload.get("message")
        if not message or not str(message).strip():
            return JobOutcome.failure("run_dispatch payload requires a non-empty message")
        run_id = new_id("run")
        run_spec = {
            "spec_version": "1.0",
            "request_id": new_id("req"),
            "workspace_id": spec.workspace_id or DEFAULT_WORKSPACE,
            "principal": {"principal_id": spec.principal_id or DEFAULT_PRINCIPAL, "kind": "user",
                          "scopes": ["run:write", "run:read", "tools:execute"]},
            "run_id": run_id,
            "parent_run_id": None,
            "session_id": payload.get("session_id") or new_id("ses"),
            "messages": [{"role": "user", "content": str(message)}],
            "model": {"name": payload.get("model", default_model),
                      "reasoning_effort": payload.get("reasoning", reasoning), "temperature": 0.2},
            "tool_policy": {"allowed_tools": list(allowed_tools or payload.get("allowed_tools") or []),
                            "approval_policy": "default"},
            "budget": {"deadline_at": _deadline(timeout_seconds),
                       "max_elapsed_ms": int(timeout_seconds * 1000), "max_steps": 8,
                       "max_tool_calls": 12, "max_input_tokens": 64000, "max_output_tokens": 4096},
            "idempotency_key": f"sched-{context.occurrence_id}",
            "feature_flags": {},
            "client": {"name": "atlas-scheduler", "version": "0.1", "channel": "scheduler"},
        }
        try:
            await create_run(run_spec)
        except Exception as exc:  # noqa: BLE001 - surface a structured job failure
            return JobOutcome.failure(f"run dispatch failed: {type(exc).__name__}")
        return JobOutcome.waiting(output=run_id)

    return handler


def _deadline(seconds: float) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")
