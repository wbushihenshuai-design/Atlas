"""HTTP-facing execution wiring around the reused M1 run primitives.

The frozen-for-M1 modules (orchestrator.py / registry.py / events.py /
sink_sqlite.py) are imported and reused **unchanged**; this module wraps them:

- ``ContractEventBridge`` duck-types the EventLog publish surface the
  AgentOrchestrator calls, translating the internal event vocabulary into
  frozen contract envelopes in the durable outbox (raw events still flow into
  a real EventLog for内部审计).
- ``RepositoryRunSink`` implements the orchestrator's RunSink protocol on the
  run-owned repository (sessions/messages via the legacy Store code) and emits
  run.message.completed / checkpoints / the unique terminal event.
- ``ToolsExecutor`` implements the orchestrator's ToolExecutor callable against
  the tools owner over HTTP: owner-issued call_ids, stable ``run_id:call_id``
  idempotency keys, allowed_tools/budget enforcement, the approval wait loop and
  indeterminate-outcome handling (no blind replay).
- ``RunModelAdapter`` duck-types ModelGateway.stream_with_failover against the
  model owner over HTTP (M1 or contract surface), enforcing the input-token
  budget before any side effect.

Nothing here changes the orchestrator's behavior: cancellation still flows
through RunRegistry tokens, never by direct upstream calls.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from services.run.clients import (
    ModelClient,
    ModelProviderConfig,
    ModelStreamError,
    ToolsClient,
    TransportFailure,
    context_headers,
    remaining_seconds,
    transport_failure_error,
)
from services.run.config import RunConfig
from services.run.context import RequestContext
from services.run.dto import TERMINAL_EVENT_TYPES
from services.run.errors import RunError, budget_exceeded, internal
from services.run.events import EventLog
from services.run.ids import iso_now, new_call_id, new_id, parse_rfc3339
from services.run.outbox import RunEventOutbox
from services.run.registry import RunCancelled, RunRegistry, RunState
from services.run.repository import RunRepository

logger = logging.getLogger("atlas.run")

_CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
# Error strings constructed by this service / the model adapter are safe to
# expose; anything else is reduced to its exception type (no upstream bodies,
# SQL or host paths in contract messages — contracts/README.md 错误码).
_SAFE_ERROR_PREFIXES = ("RunError:", "ModelStreamError:", "BudgetExceeded:", "ValueError: invalid JSON arguments")


def estimate_tokens(text: str) -> int:
    """M1 app.py heuristic: CJK ~1 token/char, other ~3.5 chars/token."""
    if not text:
        return 0
    cjk = len(_CJK.findall(text))
    other = len(text) - cjk
    return int(cjk + other / 3.5) + 1


def messages_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(estimate_tokens(str(m.get("content") or "")) + 4 for m in messages)


def sanitize_error(message: str) -> str:
    if message.startswith(_SAFE_ERROR_PREFIXES):
        return message[:1024]
    exc_type = message.split(":", 1)[0].strip() or "Exception"
    return f"run failed ({exc_type})"


@dataclass
class RunExecution:
    """Per-run mutable execution context shared by bridge/sink/executor."""
    spec: dict[str, Any]
    ctx: RequestContext
    attempt: int
    deadline_at: str
    created_ts: float
    message_id: str = field(default_factory=lambda: new_id("msg"))
    steps: int = 0
    tool_calls: int = 0
    usage_input: int = 0
    usage_output: int = 0
    usage_reasoning: int = 0
    output_estimate: int = 0
    answer_text: str = ""
    answer_reasoning: str = ""
    finish_reason: str | None = None
    stashed_error: RunError | None = None
    terminal_state: str | None = None
    call_map: dict[str, str] = field(default_factory=dict)
    pending_calls: deque = field(default_factory=deque)
    tool_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    in_flight_calls: set[str] = field(default_factory=set)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    tool_versions: dict[str, str] = field(default_factory=dict)
    messages: list[dict[str, Any]] = field(default_factory=list)

    @property
    def run_id(self) -> str:
        return self.spec["run_id"]

    @property
    def budget(self) -> dict[str, Any]:
        return self.spec["budget"]

    def headers(self, *, idempotency_key: str | None = None, call_id: str | None = None) -> dict[str, str]:
        return context_headers(
            self.ctx.request_id, workspace_id=self.ctx.workspace_id,
            principal_id=self.ctx.principal_id, principal_kind=self.ctx.principal_kind,
            scopes=self.ctx.scopes, run_id=self.run_id,
            parent_run_id=self.spec.get("parent_run_id"),
            deadline_at=self.deadline_at, idempotency_key=idempotency_key,
        )

    def check_deadline(self) -> None:
        if time.time() >= parse_rfc3339(self.deadline_at).timestamp():
            self.stash(budget_exceeded("run deadline exceeded", details={"deadline_at": self.deadline_at}))
            raise self.stashed_error

    def stash(self, error: RunError) -> None:
        if self.stashed_error is None:
            error.run_id = self.run_id
            self.stashed_error = error

    def remaining_tool_budget(self, reserved: dict[str, Any]) -> int:
        return (self.budget["max_tool_calls"] - self.tool_calls - reserved.get("max_tool_calls", 0))


class ContractEventBridge:
    """EventLog-compatible publish facade → contract outbox + internal audit log."""

    def __init__(self, execution: RunExecution, outbox: RunEventOutbox, repository: RunRepository,
                 internal_log: EventLog):
        self.exec = execution
        self.outbox = outbox
        self.repository = repository
        self.internal_log = internal_log

    async def publish(self, run_id: str, event_type: str, payload: dict[str, Any], *,
                      parent_run_id: str | None = None) -> dict[str, Any] | None:
        exec_ = self.exec
        # Internal audit log keeps the raw M1 vocabulary (EventLog reused as-is).
        await self.internal_log.publish(run_id, event_type, payload, parent_run_id=parent_run_id)
        # Deadline is enforced at every event boundary; once an error is stashed
        # the terminal publishes must pass through untouched.
        if exec_.stashed_error is None:
            exec_.check_deadline()
        spec = exec_.spec
        common = {
            "request_id": exec_.ctx.request_id,
            "workspace_id": exec_.ctx.workspace_id,
            "principal_id": exec_.ctx.principal_id,
            "parent_run_id": spec.get("parent_run_id"),
        }
        if event_type == "delta":
            text = payload.get("text", "")
            exec_.output_estimate += estimate_tokens(text)
            self._check_output_budget()
            return await self.outbox.publish(run_id, "run.output.delta", {
                "message_id": exec_.message_id, "content_delta": text,
                "reasoning_content_delta": "", "attempt": exec_.attempt,
            }, **common)
        if event_type == "reasoning":
            text = payload.get("text", "")
            exec_.output_estimate += estimate_tokens(text)
            self._check_output_budget()
            return await self.outbox.publish(run_id, "run.output.delta", {
                "message_id": exec_.message_id, "content_delta": "",
                "reasoning_content_delta": text, "attempt": exec_.attempt,
            }, **common)
        if event_type == "usage":
            usage = payload.get("usage") or {}
            exec_.usage_input += int(usage.get("input_tokens", usage.get("prompt_tokens", 0)) or 0)
            exec_.usage_output += int(usage.get("output_tokens", usage.get("completion_tokens", 0)) or 0)
            exec_.usage_reasoning += int(usage.get("reasoning_tokens", 0) or 0)
            return None
        if event_type == "finish":
            exec_.steps += 1
            exec_.finish_reason = payload.get("reason")
            exec_.message_id = new_id("msg")  # next model response gets a fresh id
            return None
        if event_type == "tool_call":
            model_id = str(payload.get("id") or "")
            call_id = new_call_id()
            exec_.call_map[model_id] = call_id
            arguments = payload.get("args") or {}
            exec_.pending_calls.append({
                "call_id": call_id, "model_id": model_id,
                "name": payload.get("name", ""), "arguments": arguments,
            })
            # Checkpoint BEFORE dispatch (contracts/run-model.md 恢复与幂等).
            self._checkpoint(pending_tool={
                "call_id": call_id, "name": payload.get("name", ""), "arguments": arguments,
                "idempotency_key": f"{run_id}:{call_id}",
            })
            return await self.outbox.publish(run_id, "run.tool.call", {
                "call_id": call_id, "name": payload.get("name", ""),
                "arguments": arguments, "attempt": exec_.attempt,
            }, **common)
        if event_type == "tool_result":
            model_id = str(payload.get("id") or "")
            call_id = exec_.call_map.get(model_id, model_id)
            result = exec_.tool_results.get(call_id)
            if result is None:
                result = {
                    "call_id": call_id, "run_id": run_id, "status": "failed",
                    "output": None, "text": str(payload.get("result", "")),
                    "artifacts": [], "error": internal("tool result was not recorded").to_dict(exec_.ctx.request_id),
                    "started_at": iso_now(), "finished_at": iso_now(),
                    "attempt": exec_.attempt, "replayed": False,
                    "effect": {"outcome": "unknown", "retry_safe": False}, "truncation": None,
                }
            return await self.outbox.publish(run_id, "run.tool.result", {
                "call_id": call_id, "name": payload.get("name", ""),
                "status": result.get("status", "failed"), "result": result,
            }, **common)
        # cancelled / error / provider_error / provider_failover / tool_call_start /
        # tool_call_delta: internal vocabulary only. Terminal events are emitted
        # exactly once by RepositoryRunSink.finish_run (all orchestrator paths
        # call it); provider failover stays in the internal audit log.
        return None

    def _check_output_budget(self) -> None:
        limit = self.exec.budget.get("max_output_tokens")
        if limit is not None and self.exec.output_estimate > limit:
            self.exec.stash(budget_exceeded("model output exceeded max_output_tokens"))
            raise self.exec.stashed_error

    def _checkpoint(self, pending_tool: dict[str, Any] | None) -> None:
        exec_ = self.exec
        messages = self.repository.store.history(exec_.spec["session_id"], limit=1000)
        seq = self.outbox.latest_seq(exec_.run_id)
        self.repository.save_checkpoint(exec_.run_id, seq, exec_.attempt, messages, pending_tool)


class RepositoryRunSink:
    """RunSink protocol on the run-owned repository; emits the unique terminal."""

    def __init__(self, execution: RunExecution, outbox: RunEventOutbox, repository: RunRepository,
                 registry: RunRegistry, *, on_terminal: Any = None):
        self.exec = execution
        self.outbox = outbox
        self.repository = repository
        self.registry = registry
        self.on_terminal = on_terminal

    async def assistant_message(self, run_id: str, content: str, *, reasoning: str = "",
                                tool_calls: list[dict[str, Any]] | None = None) -> None:
        exec_ = self.exec
        self.repository.store.add_message(
            exec_.spec["session_id"], "assistant", content,
            tool_calls=tool_calls, reasoning_content=reasoning or None,
        )
        if not tool_calls:
            exec_.answer_text = content
            exec_.answer_reasoning = reasoning
        # Checkpoint at each complete model message (contracts/run-model.md).
        messages = self.repository.store.history(exec_.spec["session_id"], limit=1000)
        seq = self.outbox.latest_seq(run_id)
        self.repository.save_checkpoint(run_id, seq, exec_.attempt, messages, None)
        await self.outbox.publish(run_id, "run.message.completed", {
            "message_id": exec_.message_id, "role": "assistant",
            "attempt": exec_.attempt, "has_tool_calls": bool(tool_calls),
        }, request_id=exec_.ctx.request_id, workspace_id=exec_.ctx.workspace_id,
            principal_id=exec_.ctx.principal_id, parent_run_id=exec_.spec.get("parent_run_id"))

    async def tool_message(self, run_id: str, name: str, result: str, *, tool_call_id: str = "") -> None:
        exec_ = self.exec
        self.repository.store.add_message(
            exec_.spec["session_id"], "tool", result,
            tool_call_id=tool_call_id or None, name=name,
        )
        # Checkpoint AFTER the ToolResult commit; pending dispatch cleared.
        messages = self.repository.store.history(exec_.spec["session_id"], limit=1000)
        seq = self.outbox.latest_seq(run_id)
        self.repository.save_checkpoint(run_id, seq, exec_.attempt, messages, None)

    async def finish_run(self, run_id: str, state: RunState, *, error: str = "") -> None:
        exec_ = self.exec
        terminal = {
            RunState.SUCCEEDED: ("succeeded", "run.succeeded"),
            RunState.FAILED: ("failed", "run.failed"),
            RunState.CANCELLED: ("cancelled", "run.cancelled"),
        }.get(state, ("failed", "run.failed"))
        state_name, event_type = terminal
        error_dict: dict[str, Any] | None = None
        if exec_.stashed_error is not None:
            error_dict = exec_.stashed_error.to_dict(exec_.ctx.request_id)
        elif state_name == "failed" and error.startswith("RuntimeError: agent exceeded max_steps"):
            # The orchestrator's step cap is a budget failure (run-model.md 预算).
            error_dict = budget_exceeded(
                "run exceeded max_steps", details={"max_steps": exec_.budget["max_steps"]},
            ).to_dict(exec_.ctx.request_id)
        elif state_name == "failed" and error:
            error_dict = {
                "code": "INTERNAL", "message": sanitize_error(error), "retryable": False,
                "request_id": exec_.ctx.request_id, "run_id": run_id,
                "details": {"stage": "run"},
            }
        reason = None
        if exec_.stashed_error is not None and exec_.stashed_error.code == "TOOL_OUTCOME_UNKNOWN":
            reason = "tool_outcome_unknown"
        recovery = {"resumable": False, "checkpoint_seq": self.repository.get_run(run_id)["checkpoint_seq"],
                    "reason": reason}
        won = self.repository.mark_terminal(
            run_id, state_name, error=error_dict,
            output_content=exec_.answer_text, output_reasoning=exec_.answer_reasoning or None,
            recovery=recovery, artifacts=exec_.artifacts,
        )
        if not won:
            # Another writer (cancel grace expiry) already finalized this run.
            exec_.terminal_state = self.repository.get_run(run_id)["state"]
            return
        exec_.terminal_state = state_name
        self.repository.add_usage(
            run_id, steps=exec_.steps, tool_calls=exec_.tool_calls,
            input_tokens=exec_.usage_input, output_tokens=exec_.usage_output,
            reasoning_tokens=exec_.usage_reasoning,
        )
        await self.outbox.publish(run_id, event_type, {
            "state": state_name, "error": error_dict,
        }, request_id=exec_.ctx.request_id, workspace_id=exec_.ctx.workspace_id,
            principal_id=exec_.ctx.principal_id, parent_run_id=exec_.spec.get("parent_run_id"))
        if self.on_terminal is not None:
            await self.on_terminal(exec_, state_name)


class ToolsExecutor:
    """The orchestrator's tool_executor callable → tools owner over HTTP."""

    def __init__(self, execution: RunExecution, tools: ToolsClient, registry: RunRegistry,
                 repository: RunRepository, outbox: RunEventOutbox, config: RunConfig):
        self.exec = execution
        self.tools = tools
        self.registry = registry
        self.repository = repository
        self.outbox = outbox
        self.config = config

    async def __call__(self, name: str, args: dict[str, Any], *, run_id: str) -> str:
        exec_ = self.exec
        self.registry.throw_if_cancelled(run_id)
        exec_.check_deadline()
        pending = exec_.pending_calls.popleft() if exec_.pending_calls else {
            "call_id": new_call_id(), "model_id": "", "name": name, "arguments": args,
        }
        call_id = pending["call_id"]
        # The run's OWN reservation (children carved out of this run's budget)
        # limits dispatch; a child's budget was already carved from its parent.
        own = self.repository.get_run(exec_.run_id)
        reserved = own["reserved"] if own else {}
        if exec_.remaining_tool_budget(reserved) < 1:
            exec_.stash(budget_exceeded("run exceeded max_tool_calls"))
            raise exec_.stashed_error
        # Count the attempt even when the tool is refused (employees parity):
        # a hallucinated tool must not loop forever outside the budget.
        exec_.tool_calls += 1
        # run validates allowed_tools (contracts/tools-artifacts.md 权限 1):
        # a hallucinated tool is never executed; the model sees a structured error.
        if name not in exec_.spec["tool_policy"]["allowed_tools"]:
            result = self._failed_result(call_id, name, "FORBIDDEN", f"tool {name!r} is not allowed by this run")
            exec_.tool_results[call_id] = result
            return result["text"]
        exec_.in_flight_calls.add(call_id)
        try:
            result = await self._execute_with_approval(call_id, name, args)
        finally:
            exec_.in_flight_calls.discard(call_id)
        exec_.tool_results[call_id] = result
        for artifact in result.get("artifacts") or []:
            if isinstance(artifact, dict):
                exec_.artifacts.append(artifact)
        status = result.get("status")
        if status == "indeterminate" or (result.get("effect") or {}).get("outcome") == "unknown":
            exec_.stash(RunError(
                422, "TOOL_OUTCOME_UNKNOWN", "tool outcome is unknown; automatic replay is forbidden",
                details={"call_id": call_id},
            ))
            raise exec_.stashed_error
        if status == "failed" and (result.get("error") or {}).get("code") == "APPROVAL_INVALID":
            exec_.stash(RunError(422, "APPROVAL_INVALID", "tool approval is invalid, expired or reused",
                                 details={"call_id": call_id}))
            raise exec_.stashed_error
        text = result.get("text")
        if text is None:
            text = json.dumps(result.get("output"), ensure_ascii=False) if result.get("output") is not None else ""
        return str(text)

    def _failed_result(self, call_id: str, name: str, code: str, message: str) -> dict[str, Any]:
        now = iso_now()
        return {
            "call_id": call_id, "run_id": self.exec.run_id, "status": "failed",
            "output": None, "text": f"ERROR: {message}", "artifacts": [],
            "error": {"code": code, "message": message, "retryable": False,
                      "request_id": self.exec.ctx.request_id},
            "started_at": now, "finished_at": now, "attempt": self.exec.attempt,
            "replayed": False, "effect": {"outcome": "none", "retry_safe": True}, "truncation": None,
        }

    def _tool_call_dto(self, call_id: str, name: str, args: dict[str, Any],
                       approval_ref: dict[str, Any] | None = None) -> dict[str, Any]:
        exec_ = self.exec
        remaining = remaining_seconds(exec_.deadline_at) or 0.0
        timeout_ms = max(1, min(int(remaining * 1000), self.config.upstream_timeout_ms))
        return {
            "call_id": call_id,
            "request_id": exec_.ctx.request_id,
            "run_id": exec_.run_id,
            "workspace_id": exec_.ctx.workspace_id,
            "principal": exec_.ctx.principal_dict(),
            "tool": {"name": name, "version": exec_.tool_versions.get(name, "1.0.0")},
            "arguments": args,
            "idempotency_key": f"{exec_.run_id}:{call_id}",
            "deadline_at": exec_.deadline_at,
            "timeout_ms": timeout_ms,
            "attempt": exec_.attempt,
            "approval_ref": approval_ref,
        }

    async def _execute_with_approval(self, call_id: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
        exec_ = self.exec
        call = self._tool_call_dto(call_id, name, args)
        headers = exec_.headers(idempotency_key=call["idempotency_key"])
        try:
            result = await self.tools.execute(call, headers, deadline_at=exec_.deadline_at,
                                              request_id=exec_.ctx.request_id)
        except TransportFailure as exc:
            # Transport failure after dispatch: query the SAME call_id/key once
            # before any retry decision (contracts/run-model.md 恢复表).
            try:
                queried = await self.tools.get_call(call_id, exec_.headers(), request_id=exec_.ctx.request_id)
                if isinstance(queried, dict) and queried.get("status") not in (None, "running", "queued"):
                    return queried
            except (RunError, TransportFailure):
                pass
            error = transport_failure_error(exc)
            exec_.stash(RunError(
                422, "TOOL_OUTCOME_UNKNOWN", "tool transport failed and the outcome could not be queried",
                details={"call_id": call_id, "cause": error.code},
            ))
            raise exec_.stashed_error from None
        if result.get("status") != "approval_required":
            return result
        return await self._wait_approval(call_id, name, args, result)

    async def _wait_approval(self, call_id: str, name: str, args: dict[str, Any],
                             pending: dict[str, Any]) -> dict[str, Any]:
        exec_ = self.exec
        details = (pending.get("error") or {}).get("details") or {}
        approval_id = details.get("approval_id", "")
        await self.outbox.publish(exec_.run_id, "run.approval.required", {
            "approval_id": approval_id, "call_id": call_id, "name": name,
            "action_sha256": details.get("action_sha256"), "expires_at": details.get("expires_at"),
        }, request_id=exec_.ctx.request_id, workspace_id=exec_.ctx.workspace_id,
            principal_id=exec_.ctx.principal_id, parent_run_id=exec_.spec.get("parent_run_id"))
        if exec_.spec["tool_policy"]["approval_policy"] == "reject_required":
            exec_.stash(RunError(422, "APPROVAL_INVALID",
                                 "approval is required but tool_policy.approval_policy=reject_required",
                                 details={"call_id": call_id, "approval_id": approval_id}))
            raise exec_.stashed_error
        try:
            await self.registry.transition(exec_.run_id, RunState.WAITING_APPROVAL)
        except ValueError:
            self.registry.throw_if_cancelled(exec_.run_id)
            raise
        self.repository.set_state(exec_.run_id, "waiting_approval", expected=("running",))
        try:
            while True:
                self.registry.throw_if_cancelled(exec_.run_id)
                exec_.check_deadline()
                await asyncio.sleep(self.config.approval_poll_sec)
                status = await self.tools.approval_status(approval_id, exec_.headers(),
                                                          request_id=exec_.ctx.request_id)
                if status.get("status") == "denied":
                    exec_.stash(RunError(422, "APPROVAL_INVALID", "tool approval was denied",
                                         details={"call_id": call_id, "approval_id": approval_id}))
                    raise exec_.stashed_error
                if status.get("status") == "approved":
                    ref = {
                        "approval_id": approval_id,
                        "workspace_id": status.get("workspace_id", exec_.ctx.workspace_id),
                        "action_sha256": status.get("action_sha256", details.get("action_sha256", "")),
                        "approved_by": status.get("approved_by"),
                        "approved_at": status.get("approved_at"),
                        "expires_at": status.get("expires_at", details.get("expires_at", "")),
                    }
                    if not ref["approved_by"] or not ref["approved_at"]:
                        # The tools owner's status projection does not yet expose
                        # approved_by/approved_at (additive proposal, README):
                        # the ApprovalRef cannot be forged — keep waiting.
                        continue
                    call = self._tool_call_dto(call_id, name, args, approval_ref=ref)
                    result = await self.tools.execute(call, exec_.headers(idempotency_key=call["idempotency_key"]),
                                                      deadline_at=exec_.deadline_at, request_id=exec_.ctx.request_id)
                    if result.get("status") == "approval_required":
                        continue  # approval expired/reissued; keep the loop bounded by deadline
                    return result
        finally:
            if self.repository.get_run(exec_.run_id)["state"] == "waiting_approval":
                self.repository.set_state(exec_.run_id, "running", expected=("waiting_approval",))
                try:
                    await self.registry.transition(exec_.run_id, RunState.RUNNING)
                except ValueError:
                    pass  # registry already moved on (cancelling/terminal)


class RunModelAdapter:
    """Duck-typed ModelGateway.stream_with_failover bound to one run execution."""

    def __init__(self, execution: RunExecution, model: ModelClient, config: RunConfig):
        self.exec = execution
        self.model = model
        self.config = config

    async def stream_with_failover(self, configs: Any, messages: list[dict[str, Any]],
                                   tools: list[dict[str, Any]], *, temperature: float = 0.3):
        exec_ = self.exec
        exec_.check_deadline()
        limit = exec_.budget.get("max_input_tokens")
        if limit is not None and messages_tokens(messages) > limit:
            exec_.stash(budget_exceeded("model input exceeds max_input_tokens; compaction required"))
            raise exec_.stashed_error
        exec_.messages = messages
        async for event in self.model.stream_with_failover(
            list(configs), messages, tools, temperature=temperature,
            headers=exec_.headers(), attempt=exec_.attempt, deadline_at=exec_.deadline_at,
            request_id=exec_.ctx.request_id, run_id=exec_.run_id,
            max_output_tokens=exec_.budget.get("max_output_tokens"),
        ):
            yield event


def provider_configs(config: RunConfig, spec: dict[str, Any]) -> list[ModelProviderConfig]:
    return [ModelProviderConfig(
        provider_id=config.model_provider, base_url=config.model_url,
        model=spec["model"]["name"], reasoning_effort=spec["model"].get("reasoning_effort"),
    )]


__all__ = [
    "RunExecution", "ContractEventBridge", "RepositoryRunSink", "ToolsExecutor",
    "RunModelAdapter", "provider_configs", "estimate_tokens", "messages_tokens",
    "sanitize_error", "RunCancelled", "ModelStreamError", "TERMINAL_EVENT_TYPES",
]
