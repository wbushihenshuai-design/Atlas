"""Bounded child-run orchestration with durable checkpoints and branch review."""
from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from typing import Any

from services.employees.models import (
    Budget,
    BudgetExceeded,
    ChildSpec,
    EmployeeError,
    RootSpec,
    RunStatus,
    parse_datetime,
)
from services.employees.provider import ModelGateway, ModelProvider, RunOrchestrator, ToolExecutor
from services.employees.repository import EmployeeRepository


class _CancelRequested(Exception):
    pass


def estimate_tokens(value: str) -> int:
    if not value:
        return 0
    cjk = sum("\u3400" <= char <= "\u9fff" for char in value)
    return int(cjk + (len(value) - cjk) / 3.5) + 1


def messages_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(estimate_tokens(str(message.get("content") or "")) + 4 for message in messages)


class EmployeeOrchestrator(RunOrchestrator):
    def __init__(
        self,
        repository: EmployeeRepository,
        model: ModelGateway,
        models: ModelProvider,
        tool_executor: ToolExecutor,
        *,
        tool_definitions: list[dict[str, Any]] | None = None,
        max_concurrency: int = 8,
    ):
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be positive")
        self.repository = repository
        self.model = model
        self.models = models
        self.tool_executor = tool_executor
        self.tool_definitions = tool_definitions or []
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._root_semaphores: dict[str, asyncio.Semaphore] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._executed_this_boot: set[str] = set()
        self._closed = False
        self._closing = False

    def create_root(self, spec: RootSpec) -> dict[str, Any]:
        root = self.repository.create_root(spec)
        self._root_semaphores[root["run_id"]] = asyncio.Semaphore(spec.policy.max_concurrency)
        return root

    def create_child(self, parent_run_id: str, spec: ChildSpec) -> dict[str, Any]:
        return self.repository.create_child(parent_run_id, spec)

    async def execute_children(self, parent_run_id: str, specs: list[ChildSpec], *,
                               batch_limit: int | None = None, quota: Any = None) -> dict[str, Any]:
        # spec §5.4 B9: exceeding a batch/turn cap dispatches NOTHING (all-or-nothing).
        if batch_limit is not None and len(specs) > batch_limit:
            raise EmployeeError(
                "BATCH_LIMIT",
                f"错误: 一批最多 {batch_limit} 件，一件都没派。分两批派，或者把相近的几件合成一件。",
            )
        if quota is not None:
            quota.check_batch(len(specs))
            quota.consume(len(specs))
        parent = self.repository.get_run(parent_run_id)
        for spec in specs:
            self.repository.create_child(parent_run_id, spec)
        await self.start(parent["root_id"])
        return await self.wait(parent["root_id"])

    async def start(self, root_run_id: str) -> list[str]:
        if self._closed or self._closing:
            raise EmployeeError("SERVICE_CLOSED", "orchestrator is closed")
        root = self.repository.get_run(root_run_id)
        if root["parent_run_id"] is not None:
            raise EmployeeError("NOT_ROOT_RUN", "start requires a root run")
        if root["state"] in {"failed", "cancelled", "succeeded", "interrupted"}:
            raise EmployeeError("RUN_NOT_STARTABLE", f"cannot start {root['state']}")
        self._root_semaphores.setdefault(
            root_run_id, asyncio.Semaphore(root["policy"]["max_concurrency"])
        )
        self.repository.mark_root_running(root_run_id)
        started = []
        for run in self.repository.list_runs(root_run_id):
            if run["depth"] == 0 or run["state"] != RunStatus.QUEUED.value:
                continue
            existing = self._tasks.get(run["run_id"])
            if existing and not existing.done():
                continue
            task = asyncio.create_task(self._execute(run["run_id"], run["attempt"]))
            self._tasks[run["run_id"]] = task
            started.append(run["run_id"])
        return started

    async def wait(self, root_run_id: str, *, timeout: float | None = None) -> dict[str, Any]:
        """Wait for the root's branches. With a timeout this is a foreground wait (spec B4):
        when it expires the branches keep running in the background and the root is NOT finalized."""
        tasks = [task for run_id, task in list(self._tasks.items())
                 if self.repository.get_run(run_id)["root_id"] == root_run_id]
        if tasks:
            if timeout is None:
                await asyncio.gather(*tasks, return_exceptions=True)
            else:
                done, pending = await asyncio.wait(tasks, timeout=timeout)
                for task in done:
                    if not task.cancelled() and task.exception() is not None:
                        task.exception()  # retrieve to avoid unraisable warnings; branches record their own failures
                if pending:
                    return self.aggregate(root_run_id)
        runs = self.repository.list_runs(root_run_id)
        root = next(run for run in runs if run["run_id"] == root_run_id)
        if any(run["state"] == RunStatus.WAITING_APPROVAL.value for run in runs if run["run_id"] != root_run_id):
            self.repository.set_root_waiting(root_run_id)
        elif root["state"] == RunStatus.RUNNING.value:
            if root["cancel_requested"]:
                self.repository.mark_cancelled(root_run_id, root["attempt"])
            else:
                aggregate = self.aggregate(root_run_id)
                output = json.dumps(aggregate["results"], ensure_ascii=False, separators=(",", ":"))
                self.repository.succeed(root_run_id, root["attempt"], output)
        return self.aggregate(root_run_id)

    def aggregate(self, root_run_id: str) -> dict[str, Any]:
        runs = self.repository.list_runs(root_run_id)
        root = next(run for run in runs if run["run_id"] == root_run_id)
        branches = [run for run in runs if run["run_id"] != root_run_id]
        counts = Counter(run["state"] for run in branches)
        results = [{
            "run_id": run["run_id"], "parent_run_id": run["parent_run_id"], "retry_of": run["retry_of"],
            "employee_id": run["employee_id"], "state": run["state"], "output": run["output"],
            "error": ({"code": run["error_code"], "message": run["error_message"]}
                      if run["error_code"] else None),
            "attempt": run["attempt"], "steps": run["steps"], "tool_calls": run["tool_calls"],
            "input_tokens": run["input_tokens"], "output_tokens": run["output_tokens"],
            "started_at": run["started_at"], "finished_at": run["finished_at"],
        } for run in branches]
        return {
            "run_id": root_run_id, "state": root["state"], "counts": dict(counts), "results": results,
            "output": "\n\n".join(run["output"] for run in branches if run["state"] == "succeeded" and run["output"]),
        }

    async def cancel(self, run_id: str, reason: str = "requested") -> list[str]:
        ids = self.repository.request_cancel(run_id, reason)
        current = asyncio.current_task()
        tasks = [self._tasks[child_id] for child_id in ids
                 if child_id in self._tasks and not self._tasks[child_id].done() and self._tasks[child_id] is not current]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        run = self.repository.get_run(run_id)
        if run["cancel_requested"] and run["state"] == RunStatus.RUNNING.value:
            self.repository.mark_cancelled(run_id, run["attempt"], run["output"])
        return ids

    async def review(self, run_id: str, approved: bool, reviewer: str, note: str = "") -> dict[str, Any]:
        reviewed = self.repository.review(run_id, approved, reviewer, note)
        root_id = reviewed["root_id"]
        replacement_id = None
        if not approved:
            budget = self._remaining_budget(reviewed)
            messages = list(reviewed["initial_messages"])
            if note:
                messages.append({"role": "user", "content": f"Review feedback for this branch only: {note}"})
            replacement = self.repository.create_child(
                reviewed["parent_run_id"],
                ChildSpec(
                    employee_id=reviewed["employee_id"], messages=tuple(messages),
                    scopes=frozenset(reviewed["scopes"]), allowed_tools=frozenset(reviewed["allowed_tools"]),
                    budget=budget, workspace_id=reviewed["workspace_id"],
                    approval_policy=reviewed["approval_policy"], requires_review=reviewed["requires_review"],
                ),
                retry_of=run_id,
            )
            replacement_id = replacement["run_id"]
        self.repository.resume_root(root_id)
        await self.start(root_id)
        return {"reviewed_run": reviewed, "replacement_run_id": replacement_id}

    @staticmethod
    def _remaining_budget(run: dict[str, Any]) -> Budget:
        old = Budget.from_dict(run["budget"])
        values: dict[str, Any] = {
            "deadline_at": old.deadline_at, "max_elapsed_ms": old.max_elapsed_ms,
            "max_steps": old.max_steps - run["steps"],
            "max_tool_calls": old.max_tool_calls - run["tool_calls"],
        }
        for name, usage_name in (("max_input_tokens", "input_tokens"), ("max_output_tokens", "output_tokens")):
            limit = getattr(old, name)
            values[name] = None if limit is None else limit - run[usage_name]
        if values["max_steps"] < 1 or values["max_tool_calls"] < 0:
            raise BudgetExceeded("rejected branch has no step/tool budget left for its replacement")
        if any(values[name] is not None and values[name] < 1 for name in ("max_input_tokens", "max_output_tokens")):
            raise BudgetExceeded("rejected branch has no token budget left for its replacement")
        return Budget(**values)

    def retry(self, run_id: str) -> dict[str, Any]:
        return self.repository.retry(run_id)

    def continue_run(self, run_id: str, timeout_seconds: Any) -> dict[str, Any]:
        """spec §5.4 B7: continue a finished/timed-out task — only within this boot, same id/workspace."""
        from services.employees.dispatch import normalize_timeout

        if self._closed or self._closing:
            raise EmployeeError("SERVICE_CLOSED", "子智能体管理器已停止")
        seconds = normalize_timeout(timeout_seconds)
        if seconds <= 0:
            raise EmployeeError("CONTINUE_TIMEOUT_REQUIRED",
                                "Error: continue 要写 timeout_seconds（正整数秒）：从现在起再给多久；时限没有变。")
        if run_id not in self._executed_this_boot:
            raise EmployeeError("CONTINUE_PROCESS_GONE",
                                "要接着做的那件活的过程已经不在了（重启过或太早被淘汰），这件没做；要做就重新派一件。")
        return self.repository.continue_run(run_id, seconds)

    async def recover(self) -> list[str]:
        if any(not task.done() for task in self._tasks.values()):
            raise EmployeeError("SERVICE_ACTIVE", "stop owned tasks before recovery")
        return self.repository.recover()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closing = True
        tasks = [task for task in self._tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.repository.recover()
        self._closed = True
        self._closing = False

    def health(self) -> dict[str, Any]:
        return {**self.repository.health(), "closed": self._closed,
                "owned_tasks": sum(not task.done() for task in self._tasks.values())}

    async def _execute(self, run_id: str, attempt: int) -> None:
        run = self.repository.get_run(run_id)
        semaphore = self._root_semaphores[run["root_id"]]
        async with self._semaphore, semaphore:
            if not self.repository.mark_running(run_id, attempt):
                return
            self._executed_this_boot.add(run_id)
            output = ""
            try:
                await self._run_attempt(run_id, attempt)
            except _CancelRequested:
                self.repository.mark_cancelled(run_id, attempt, output)
            except asyncio.CancelledError:
                current = self.repository.get_run(run_id)
                if current["cancel_requested"]:
                    self.repository.mark_cancelled(run_id, attempt, current["output"])
                else:
                    self.repository.mark_interrupted(run_id, attempt, "owned task stopped")
            except BudgetExceeded as exc:
                self.repository.fail(run_id, attempt, exc.code, str(exc))
            except EmployeeError as exc:
                self.repository.fail(run_id, attempt, exc.code, str(exc))
            except TimeoutError:
                self.repository.fail(run_id, attempt, "BUDGET_EXCEEDED", "deadline exceeded")
            except Exception as exc:
                self.repository.fail(run_id, attempt, "RUN_FAILED", f"{type(exc).__name__}: {exc}")

    async def _run_attempt(self, run_id: str, attempt: int) -> None:
        run = self.repository.get_run(run_id)
        messages = list(run["messages"])
        while True:
            run = self._check_control(run_id)
            self.repository.consume_usage(run_id, steps=1)
            input_estimate = messages_tokens(messages)
            if run["budget"]["max_input_tokens"] is not None and input_estimate > run["budget"]["max_input_tokens"]:
                raise BudgetExceeded("estimated model input exceeds max_input_tokens")
            configs = self.models.configs(run["model_ref"])
            tools = self._tools_for(run["allowed_tools"])
            stream = self.model.stream_with_failover(configs, messages, tools, temperature=0.3)
            text_parts: list[str] = []
            reasoning_parts: list[str] = []
            buffers: dict[int, dict[str, Any]] = {}
            usage: dict[str, Any] = {}
            finish_reason = None
            try:
                iterator = stream.__aiter__()
                while True:
                    self._check_control(run_id)
                    try:
                        event = await asyncio.wait_for(iterator.__anext__(), self._seconds_left(run_id))
                    except StopAsyncIteration:
                        break
                    self._check_control(run_id)
                    kind = event.get("type")
                    if kind == "delta":
                        text_parts.append(event.get("text", ""))
                        self.repository.append_event(run_id, "run.output.delta", {"text": event.get("text", "")})
                    elif kind == "reasoning":
                        reasoning_parts.append(event.get("text", ""))
                        self.repository.append_event(run_id, "run.reasoning.delta", {"text": event.get("text", "")})
                    elif kind == "usage":
                        usage = event.get("usage") or usage
                    elif kind == "tool_call_start":
                        buffers[event["index"]] = {
                            "id": event.get("id") or f"call_{event['index']}", "type": "function",
                            "function": {"name": event.get("name", ""), "arguments": ""},
                        }
                    elif kind == "tool_call_delta":
                        buffers[event["index"]]["function"]["arguments"] += event.get("arguments", "")
                    elif kind == "finish":
                        finish_reason = event.get("reason")
                    if run["budget"]["max_output_tokens"] is not None:
                        estimate = estimate_tokens("".join(text_parts) + "".join(reasoning_parts))
                        if estimate > run["budget"]["max_output_tokens"]:
                            raise BudgetExceeded("model output exceeded max_output_tokens")
            finally:
                close = getattr(stream, "aclose", None)
                if close:
                    await close()

            text = "".join(text_parts)
            reasoning = "".join(reasoning_parts)
            input_tokens, output_tokens = self._usage_counts(usage, input_estimate, text + reasoning)
            self.repository.consume_usage(run_id, input_tokens=input_tokens, output_tokens=output_tokens)
            calls = [buffers[index] for index in sorted(buffers)]
            assistant: dict[str, Any] = {"role": "assistant", "content": text}
            if reasoning:
                assistant["reasoning_content"] = reasoning
            if calls:
                assistant["tool_calls"] = calls
            messages.append(assistant)
            self.repository.checkpoint(run_id, attempt, messages)

            if finish_reason == "tool_calls" and calls:
                for call in calls:
                    self._check_control(run_id)
                    name = call["function"].get("name", "")
                    if name not in run["allowed_tools"]:
                        raise EmployeeError("PERMISSION_DENIED", f"tool {name!r} is not allowed")
                    try:
                        args = json.loads(call["function"].get("arguments") or "{}")
                    except json.JSONDecodeError as exc:
                        raise EmployeeError("INVALID_TOOL_ARGUMENTS", str(exc)) from exc
                    if not isinstance(args, dict):
                        raise EmployeeError("INVALID_TOOL_ARGUMENTS", "tool arguments must be a JSON object")
                    self.repository.consume_usage(run_id, tool_calls=1)
                    pending = {"call_id": call["id"], "name": name, "args": args,
                               "idempotency_key": f"{run_id}:{call['id']}"}
                    self.repository.checkpoint(run_id, attempt, messages, pending)
                    self.repository.append_event(run_id, "run.tool_call", pending)
                    result = await asyncio.wait_for(
                        self.tool_executor(name, args, run_id=run_id), self._seconds_left(run_id)
                    )
                    result = str(result)
                    messages.append({"role": "tool", "tool_call_id": call["id"], "name": name, "content": result})
                    self.repository.checkpoint(run_id, attempt, messages, None)
                    self.repository.append_event(run_id, "run.tool_result",
                                                 {"call_id": call["id"], "name": name, "result": result[:16000]})
                continue

            if run["requires_review"]:
                self.repository.mark_waiting(run_id, attempt, text, reasoning)
            else:
                self.repository.succeed(run_id, attempt, text, reasoning)
            return

    def _check_control(self, run_id: str) -> dict[str, Any]:
        run = self.repository.get_run(run_id)
        if run["cancel_requested"]:
            raise _CancelRequested()
        if time.time() >= parse_datetime(run["budget"]["deadline_at"]).timestamp():
            raise BudgetExceeded("deadline exceeded")
        return run

    def _seconds_left(self, run_id: str) -> float:
        run = self.repository.get_run(run_id)
        remaining = parse_datetime(run["budget"]["deadline_at"]).timestamp() - time.time()
        if remaining <= 0:
            raise BudgetExceeded("deadline exceeded")
        return remaining

    @staticmethod
    def _usage_counts(usage: dict[str, Any], input_estimate: int, output: str) -> tuple[int, int]:
        input_tokens = usage.get("input_tokens", usage.get("prompt_tokens", input_estimate))
        output_tokens = usage.get("output_tokens", usage.get("completion_tokens"))
        if output_tokens is None:
            output_tokens = estimate_tokens(output)
        return int(input_tokens), int(output_tokens)

    def _tools_for(self, allowed: list[str]) -> list[dict[str, Any]]:
        selected = set(allowed)
        return [tool for tool in self.tool_definitions
                if tool.get("name", tool.get("function", {}).get("name")) in selected]
