"""Streaming agent-turn orchestration shared by chat, jobs, and subagents."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional, Protocol

from services.model.gateway import ModelGateway, ProviderConfig
from services.run.events import EventLog
from services.run.registry import RunCancelled, RunRegistry, RunState


class RunSink(Protocol):
    async def assistant_message(self, run_id: str, content: str, *, reasoning: str = "",
                                tool_calls: Optional[List[Dict[str, Any]]] = None) -> None: ...
    async def tool_message(self, run_id: str, name: str, result: str, *, tool_call_id: str = "") -> None: ...
    async def finish_run(self, run_id: str, state: RunState, *, error: str = "") -> None: ...


class ToolExecutor(Protocol):
    async def __call__(self, name: str, args: Dict[str, Any], *, run_id: str) -> str: ...


@dataclass
class AgentTurnRequest:
    messages: List[Dict[str, Any]]
    tools: List[Dict[str, Any]]
    providers: List[ProviderConfig]
    parent_run_id: Optional[str] = None
    run_id: Optional[str] = None
    max_steps: int = 6
    temperature: float = 0.3


@dataclass
class AgentTurnResult:
    run_id: str
    state: RunState
    text: str = ""
    reasoning: str = ""
    messages: List[Dict[str, Any]] = field(default_factory=list)
    usage: Dict[str, Any] = field(default_factory=dict)
    error: str = ""


class AgentOrchestrator:
    def __init__(self, model: ModelGateway, events: EventLog, registry: RunRegistry, sink: RunSink):
        self.model = model
        self.events = events
        self.registry = registry
        self.sink = sink

    async def execute(self, request: AgentTurnRequest, tool_executor: ToolExecutor) -> AgentTurnResult:
        record = await self.registry.create(parent_run_id=request.parent_run_id, run_id=request.run_id)
        run_id = record.run_id
        await self.registry.transition(run_id, RunState.RUNNING)
        current = asyncio.current_task()
        if current:
            self.registry.attach_task(run_id, current)

        messages = [dict(m) for m in request.messages]
        answer_text = ""
        answer_reasoning = ""
        usage: Dict[str, Any] = {}
        try:
            for _step in range(request.max_steps):
                self.registry.throw_if_cancelled(run_id)
                step_text: List[str] = []
                step_reasoning: List[str] = []
                tool_buffers: Dict[int, Dict[str, Any]] = {}
                finish_reason: Optional[str] = None

                async for event in self.model.stream_with_failover(
                    request.providers, messages, request.tools, temperature=request.temperature
                ):
                    # A provider may synchronously yield another frame after a
                    # cancellation request; check before every side effect.
                    self.registry.throw_if_cancelled(run_id)
                    await self.events.publish(run_id, event["type"], event, parent_run_id=request.parent_run_id)
                    kind = event["type"]
                    if kind == "reasoning":
                        step_reasoning.append(event.get("text", ""))
                    elif kind == "delta":
                        step_text.append(event.get("text", ""))
                    elif kind == "usage":
                        usage = event.get("usage") or usage
                    elif kind == "tool_call_start":
                        tool_buffers[event["index"]] = {
                            "id": event.get("id") or f"call_{event['index']}",
                            "type": "function",
                            "function": {"name": event.get("name", ""), "arguments": ""},
                        }
                    elif kind == "tool_call_delta":
                        tool_buffers[event["index"]]["function"]["arguments"] += event.get("arguments", "")
                    elif kind == "finish":
                        finish_reason = event.get("reason")

                if finish_reason == "tool_calls" and tool_buffers:
                    calls = [tool_buffers[index] for index in sorted(tool_buffers)]
                    for call in calls:
                        try:
                            json.loads(call["function"].get("arguments") or "{}")
                        except json.JSONDecodeError as exc:
                            raise ValueError(f"invalid JSON arguments for {call['function'].get('name')}: {exc}") from exc

                    assistant_content = "".join(step_text)
                    assistant_reasoning = "".join(step_reasoning)
                    messages.append({"role": "assistant", "content": assistant_content, "tool_calls": calls})
                    await self.sink.assistant_message(
                        run_id, assistant_content, reasoning=assistant_reasoning, tool_calls=calls
                    )
                    for call in calls:
                        name = call["function"]["name"]
                        args = json.loads(call["function"].get("arguments") or "{}")
                        call_id = call.get("id", "")
                        await self.events.publish(run_id, "tool_call", {
                            "id": call_id, "name": name, "args": args,
                        }, parent_run_id=request.parent_run_id)
                        self.registry.throw_if_cancelled(run_id)
                        result = await tool_executor(name, args, run_id=run_id)
                        await self.events.publish(run_id, "tool_result", {
                            "id": call_id, "name": name, "result": result[:16000],
                        }, parent_run_id=request.parent_run_id)
                        await self.sink.tool_message(run_id, name, result, tool_call_id=call_id)
                        messages.append({
                            "role": "tool", "tool_call_id": call_id, "name": name, "content": result,
                        })
                    continue

                answer_text = "".join(step_text)
                answer_reasoning = "".join(step_reasoning)
                await self.sink.assistant_message(run_id, answer_text, reasoning=answer_reasoning)
                messages.append({"role": "assistant", "content": answer_text})
                await self.registry.transition(run_id, RunState.SUCCEEDED)
                await self.sink.finish_run(run_id, RunState.SUCCEEDED)
                return AgentTurnResult(run_id, RunState.SUCCEEDED, answer_text, answer_reasoning, messages, usage)

            raise RuntimeError(f"agent exceeded max_steps={request.max_steps}")

        except RunCancelled:
            partial = "".join(locals().get("step_text", []))
            partial_reasoning = "".join(locals().get("step_reasoning", []))
            if partial or partial_reasoning:
                await self.sink.assistant_message(run_id, partial, reasoning=partial_reasoning)
            await self.registry.mark_cancelled(run_id)
            await self.events.publish(run_id, "cancelled", {"partial_chars": len(partial)},
                                      parent_run_id=request.parent_run_id)
            await self.sink.finish_run(run_id, RunState.CANCELLED)
            return AgentTurnResult(run_id, RunState.CANCELLED, partial, partial_reasoning, messages, usage)

        except asyncio.CancelledError:
            # Cooperative external cancellation uses the same persisted terminal
            # semantics; never leave a run stuck in RUNNING.
            partial = "".join(locals().get("step_text", []))
            partial_reasoning = "".join(locals().get("step_reasoning", []))
            if partial or partial_reasoning:
                await self.sink.assistant_message(run_id, partial, reasoning=partial_reasoning)
            if self.registry.get(run_id).state != RunState.CANCELLED:
                await self.registry.mark_cancelled(run_id)
            await self.sink.finish_run(run_id, RunState.CANCELLED)
            return AgentTurnResult(run_id, RunState.CANCELLED, partial, partial_reasoning, messages, usage)

        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            await self.registry.transition(run_id, RunState.FAILED)
            await self.events.publish(run_id, "error", {"message": error},
                                      parent_run_id=request.parent_run_id)
            await self.sink.finish_run(run_id, RunState.FAILED, error=error)
            return AgentTurnResult(run_id, RunState.FAILED, answer_text, answer_reasoning,
                                   messages, usage, error)
