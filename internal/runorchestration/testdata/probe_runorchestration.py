"""Cross-language probe for internal/runorchestration.

Run from the repo root:

    python internal/runorchestration/testdata/probe_runorchestration.py

It executes the REAL Python owner code (no source file is modified) and prints
one JSON line per case::

    {"case": "<name>", "out": <json>}

The literal outputs are hardcoded as alignment pins in
internal/runorchestration/runorchestration_test.go. Cases:

  orchestrator   services/run/orchestrator.py AgentOrchestrator.execute driven
                 end-to-end with a fake model/events registry/sink/executor:
                 tool-call vs final-answer routing, the finish_reason="tool_calls"
                 with no buffered call edge, the step cap (max_steps), invalid
                 JSON arguments and tool-result publication truncation.
  execution      services/run/execution.py: estimate_tokens/messages_tokens,
                 sanitize_error, RunExecution.remaining_tool_budget,
                 ContractEventBridge._check_output_budget and
                 ToolsExecutor.__call__ (real class, fake clients) for the
                 max_tool_calls refusal, allowed_tools refusal, indeterminate
                 outcome and APPROVAL_INVALID classification.
  dispatch       services/run/dispatch.py module helpers (_normalize_timeout,
                 _local_item_timeouts, _local_flow_cap, _local_wait_seconds,
                 _map_seam_error), DispatchService._root_spec/_child_spec with
                 the module datetime frozen in memory, and dispatch_batch driven
                 against a fake dispatcher/resolver (batch rejections, batch and
                 turn caps, foreground/background decision).
  employees_http services/run/employees_http.py _LocalTurnQuota (the documented
                 timeout-matrix mirror): message texts and counter semantics.
  repr           the f-string ``{name!r}`` formatting used by
                 ToolsExecutor._failed_result for a refused tool name.
  inline         verbatim inline expressions from dispatch.py that have no
                 standalone Python function (_drive_flow final state, flow root
                 seconds, foreground wait, background aggregate states).

Only in-memory substitution is used: dispatch.datetime is replaced by a
subclass returning 2026-01-02T03:04:05.123Z (so _deadline is deterministic).
No clock is frozen for the orchestrator (no timestamp is pinned).
"""
from __future__ import annotations

import asyncio
import json
import math
import platform
import re
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import services.run.dispatch as dispatch_mod  # noqa: E402
import services.run.employees_http as employees_http_mod  # noqa: E402
from services.run.config import RunConfig  # noqa: E402
from services.run.dispatch import DispatchService, _map_seam_error  # noqa: E402
from services.run.employees_http import _LocalTurnQuota as HttpTurnQuota  # noqa: E402
from services.run.errors import RunError, budget_exceeded  # noqa: E402
from services.run.events import EventLog  # noqa: E402
from services.run.execution import (  # noqa: E402
    ContractEventBridge,
    RunExecution,
    ToolsExecutor,
    estimate_tokens,
    messages_tokens,
    sanitize_error,
)
from services.run.orchestrator import AgentOrchestrator, AgentTurnRequest  # noqa: E402
from services.run.registry import RunRegistry  # noqa: E402

FROZEN_ISO = "2026-01-02T03:04:05.123+00:00"
FROZEN_DT = datetime(2026, 1, 2, 3, 4, 5, 123000, tzinfo=timezone.utc)


_CALL_ID_RE = re.compile(
    r"call_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def scrub(value):
    """Replace the uuid4-derived tool call ids so two probe runs are byte-identical
    (the ids themselves are I/O randomness, not orchestration decisions)."""
    if isinstance(value, str):
        return _CALL_ID_RE.sub("call_<uuid>", value)
    if isinstance(value, dict):
        return {scrub(key) if isinstance(key, str) else key: scrub(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [scrub(item) for item in value]
    return value


def emit(case, out):
    print(json.dumps({"case": case, "out": scrub(json_safe(out))}, ensure_ascii=False))


def err_dict(exc):
    return {"status": exc.status_code, "code": exc.code, "retryable": exc.retryable,
            "error": exc.to_dict("req_probe")}


def ctx():
    def principal_dict():
        return {"principal_id": "p_probe", "kind": "user", "scopes": ["s1", "s2"]}

    return types.SimpleNamespace(
        request_id="req_probe", workspace_id="ws_probe", principal_id="p_probe",
        principal_kind="user", scopes=["s1", "s2"], principal_dict=principal_dict,
    )


# --------------------------------------------------------------------------- #
# orchestrator: real AgentOrchestrator.execute over fake infrastructure
# --------------------------------------------------------------------------- #
def minimal_spec(run_id):
    return {
        "run_id": run_id, "session_id": "s_probe", "workspace_id": "ws_probe",
        "principal": {"principal_id": "p_probe", "scopes": []}, "messages": [],
        "budget": {}, "model": {},
    }


class FakeSink:
    def __init__(self):
        self.calls = []

    async def assistant_message(self, run_id, content, *, reasoning="", tool_calls=None):
        self.calls.append({"kind": "assistant", "content": content, "reasoning": reasoning,
                           "has_tool_calls": bool(tool_calls),
                           "tool_call_names": [c["function"]["name"] for c in (tool_calls or [])]})

    async def tool_message(self, run_id, name, result, *, tool_call_id=""):
        self.calls.append({"kind": "tool", "name": name, "result": result,
                           "tool_call_id": tool_call_id})

    async def finish_run(self, run_id, state, *, error=""):
        self.calls.append({"kind": "finish", "state": getattr(state, "value", str(state)),
                           "error": error})


class FakeModel:
    """Yields the scripted turns one after another; records the model calls."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.calls = 0

    async def stream_with_failover(self, providers, messages, tools, *, temperature=0.3):
        self.calls += 1
        turn = self.turns[min(self.calls - 1, len(self.turns) - 1)] if self.turns else []
        for event in turn:
            yield event


def turn_stop(text):
    return [{"type": "delta", "text": text}, {"type": "finish", "reason": "stop"}]


def turn_calls(*calls):
    """`calls` is (index, id, name, args_json) tuples yielded in the given order."""
    events = []
    for index, call_id, name, args in calls:
        events.append({"type": "tool_call_start", "index": index, "id": call_id, "name": name})
        # split the argument buffer the way streaming providers do
        half = len(args) // 2
        events.append({"type": "tool_call_delta", "index": index, "arguments": args[:half]})
        events.append({"type": "tool_call_delta", "index": index, "arguments": args[half:]})
    events.append({"type": "finish", "reason": "tool_calls"})
    return events


def json_safe(value):
    """Replace non-finite floats (json.dumps emits bare NaN/Infinity) for the
    JSONL evidence file; the Go pins only need to know Python accepted them."""
    if isinstance(value, float) and not math.isfinite(value):
        return {"nonfinite": repr(value)}
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_safe(item) for item in value]
    return value


async def run_orchestrator(turns, *, max_steps=6, tools=None, executor_result="tool result"):
    sink = FakeSink()
    model = FakeModel(turns)
    registry = RunRegistry()
    events = EventLog()
    orchestrator = AgentOrchestrator(model, events, registry, sink)
    executed = []

    async def executor(name, args, *, run_id):
        executed.append({"name": name, "args": json_safe(args), "run_id": run_id})
        return executor_result

    request = AgentTurnRequest(
        messages=[{"role": "user", "content": "hi"}], tools=tools or [],
        providers=[], parent_run_id=None, run_id="run_probe", max_steps=max_steps,
    )
    result = await orchestrator.execute(request, executor)
    published = [{"type": e["type"], "payload": e["payload"]}
                 for e in events.replay("run_probe", limit=200)]
    # Keep the truncated tool_result publication compact: pin its length and ends.
    for p in published:
        if isinstance(p["payload"].get("result"), str):
            text = p["payload"]["result"]
            p["payload"]["result"] = {"len": len(text), "head": text[:5], "tail": text[-5:]}
    return {
        "state": result.state.value, "text": result.text, "reasoning": result.reasoning,
        "error": result.error,
        "message_roles": [m.get("role") for m in result.messages],
        "usage": result.usage,
        "model_calls": model.calls,
        "sink": sink.calls,
        "executed": executed,
        "published": published,
    }


def orchestrator_cases():
    out = {}
    out["final_answer"] = asyncio.run(run_orchestrator([turn_stop("hello there")]))
    out["tool_then_answer"] = asyncio.run(run_orchestrator([
        turn_calls((0, "call_a", "search", '{"q":"x"}')),
        turn_stop("done"),
    ]))

    # two calls delivered out of index order: sorted() decides execution order
    two = turn_calls(
        (3, "call_c", "beta", '{"n":2}'),
        (1, "call_a", "alpha", '{"n":1}'),
    )
    # interleave the two call streams the way a provider may
    out["two_calls_order"] = asyncio.run(run_orchestrator([two, turn_stop("ok")]))

    # finish_reason="tool_calls" with NO buffered call falls through to the
    # final-answer branch (the `and tool_buffers` half of the condition)
    out["tool_calls_reason_no_buffers"] = asyncio.run(run_orchestrator([
        [{"type": "delta", "text": "answer"}, {"type": "finish", "reason": "tool_calls"}],
    ]))

    # step cap: max_steps=1 with a tool turn first -> loop exhausted
    out["max_steps_one"] = asyncio.run(run_orchestrator([
        turn_calls((0, "call_a", "search", "{}")),
    ], max_steps=1))

    # step cap zero: range(0) never runs the body
    out["max_steps_zero"] = asyncio.run(run_orchestrator([turn_stop("never")], max_steps=0))

    # negative and +2: same range() truth table
    out["max_steps_negative"] = asyncio.run(run_orchestrator([turn_stop("never")], max_steps=-2))

    # invalid JSON arguments raise inside the tool_calls branch
    out["invalid_json"] = asyncio.run(run_orchestrator([
        turn_calls((0, "call_bad", "bad", '{"a":}')),
        turn_stop("never"),
    ]))

    # NaN is accepted by CPython's json.loads (non-standard extension)
    out["nan_arguments"] = asyncio.run(run_orchestrator([
        turn_calls((0, "call_nan", "calc", '{"a": NaN}')),
        turn_stop("done"),
    ]))

    # tool result truncation is applied to the PUBLISHED tool_result only
    long_result = "a" * 15999 + "中文"
    out["truncation"] = asyncio.run(run_orchestrator([
        turn_calls((0, "call_t", "big", "{}")),
        turn_stop("ok"),
    ], executor_result=long_result))
    return out


def token_and_sanitize_cases():
    texts = ["", "a", "abc", "abcd", "中", "中文abc", "🙂", "a" * 100, "中a" * 50,
             "\u3400", "\uf900", "é", "e\u0301", "中\nabc\t"]
    return {
        "estimate_tokens": {json.dumps(t): estimate_tokens(t) for t in texts},
        "messages_tokens": {
            "empty": messages_tokens([]),
            "three": messages_tokens([{"content": "abc"}, {"content": None}, {}]),
            "dict_content": messages_tokens([{"content": "中a" * 10}]),
        },
        "sanitize_error": {
            "RunError": sanitize_error("RunError: run exceeded max_tool_calls"),
            "ModelStreamError": sanitize_error("ModelStreamError: upstream 500"),
            "BudgetExceeded": sanitize_error("BudgetExceeded: model input exceeds max_input_tokens"),
            "ValueError": sanitize_error(
                "ValueError: invalid JSON arguments for bad: Expecting property name"),
            "Traceback": sanitize_error("Traceback: secret host path /srv/x"),
            "ValueErrorOther": sanitize_error("ValueError: something else"),
            "NoColon": sanitize_error("boom"),
        },
    }


def remaining_budget_cases():
    spec = minimal_spec("r_budget")
    spec["budget"] = {"max_tool_calls": 20}
    execution = RunExecution(spec=spec, ctx=ctx(), attempt=1,
                             deadline_at="2099-01-01T00:00:00Z", created_ts=0.0)
    out = {}
    for used, reserved in [(0, 0), (0, 3), (20, 0), (19, 2), (25, 0), (5, 15), (5, 16)]:
        execution.tool_calls = used
        out[f"used={used},reserved={reserved}"] = execution.remaining_tool_budget(
            {"max_tool_calls": reserved} if reserved is not None else {})
    out["missing_reserved_key"] = execution.remaining_tool_budget({})
    return out


def output_budget_cases():
    out = {}
    for estimate, limit in [(10, 10), (11, 10), (10, None), (0, 0), (1, 0)]:
        spec = minimal_spec("r_out")
        spec["budget"] = {"max_output_tokens": limit}
        execution = RunExecution(spec=spec, ctx=ctx(), attempt=1,
                                 deadline_at="2099-01-01T00:00:00Z", created_ts=0.0)
        execution.output_estimate = estimate
        bridge = ContractEventBridge(execution, None, None, None)
        try:
            bridge._check_output_budget()
            out[f"estimate={estimate},limit={limit}"] = {"raised": False}
        except RunError as exc:
            out[f"estimate={estimate},limit={limit}"] = {"raised": True, **err_dict(exc)}
    return out


class FakeRepository:
    def __init__(self, reserved):
        self.reserved = reserved

    def get_run(self, run_id):
        return {"run_id": run_id, "reserved": self.reserved}


class FakeRegistry:
    def __init__(self):
        self.cancelled = False

    def throw_if_cancelled(self, run_id):
        if self.cancelled:
            raise RuntimeError("unexpected cancellation")


class FakeTools:
    def __init__(self, result):
        self.result = result
        self.executed = []
        self.queried = []

    async def execute(self, call, headers, *, deadline_at, request_id):
        self.executed.append({"call_id": call["call_id"], "name": call["tool"]["name"],
                              "arguments": call["arguments"],
                              "idempotency_key": call["idempotency_key"]})
        return self.result

    async def get_call(self, call_id, headers, *, request_id):
        self.queried.append(call_id)
        return None

    async def approval_status(self, approval_id, headers, *, request_id):
        return {"status": "pending"}


def tools_executor_case(*, allowed, name, args, max_tool_calls=20, used=0, reserved=0,
                        result=None):
    spec = minimal_spec("r_tool")
    spec["tool_policy"] = {"allowed_tools": allowed}
    spec["budget"] = {"max_tool_calls": max_tool_calls}
    execution = RunExecution(spec=spec, ctx=ctx(), attempt=1,
                             deadline_at="2099-01-01T00:00:00Z", created_ts=0.0)
    execution.tool_calls = used
    tools = FakeTools(result if result is not None else {"status": "succeeded", "text": "ok"})
    config = types.SimpleNamespace(upstream_timeout_ms=30000, approval_poll_sec=0.5)
    executor = ToolsExecutor(execution, tools, FakeRegistry(), FakeRepository(
        {"max_tool_calls": reserved}), None, config)
    out = {"tool_calls_after": None, "raised": False}
    try:
        text = asyncio.run(executor(name, args, run_id="r_tool"))
        out["text"] = text
    except RunError as exc:
        out["raised"] = True
        out["error"] = err_dict(exc)
    out["tool_calls_after"] = execution.tool_calls
    out["stashed_code"] = execution.stashed_error.code if execution.stashed_error else None
    out["executed"] = [{**e, "call_id": "<call_id>"} for e in tools.executed]
    out["results"] = {k: {"status": v.get("status"), "text": v.get("text"),
                          "error_code": (v.get("error") or {}).get("code"),
                          "effect": v.get("effect")}
                      for k, v in execution.tool_results.items()}
    return out


def tools_executor_cases():
    out = {}
    out["budget_refused"] = tools_executor_case(
        allowed=["search"], name="search", args={}, max_tool_calls=20, used=20)
    out["budget_refused_reserved"] = tools_executor_case(
        allowed=["search"], name="search", args={}, max_tool_calls=20, used=18, reserved=2)
    out["forbidden"] = tools_executor_case(
        allowed=["search"], name="other", args={"q": 1})
    out["indeterminate"] = tools_executor_case(
        allowed=["search"], name="search", args={}, result={"status": "indeterminate"})
    out["effect_unknown"] = tools_executor_case(
        allowed=["search"], name="search", args={},
        result={"status": "failed", "effect": {"outcome": "unknown"}})
    out["approval_invalid"] = tools_executor_case(
        allowed=["search"], name="search", args={},
        result={"status": "failed", "error": {"code": "APPROVAL_INVALID"}})
    out["succeeded"] = tools_executor_case(
        allowed=["search"], name="search", args={"q": "x"},
        result={"status": "succeeded", "text": "ok", "artifacts": [{"kind": "file"}]})
    return out


# --------------------------------------------------------------------------- #
# dispatch: timeout matrix, specs and batch caps
# --------------------------------------------------------------------------- #
def dispatch_timeout_cases():
    d = DispatchService(RunConfig())
    out = {
        "normalize": {},
        "item_timeouts": {},
        "flow_cap": {},
        "wait_seconds": {},
        "loop_test_timeout": {},
    }
    normalize = [None, True, False, 0, -1, 5, 3.0, 3.5, -3.0, -3.5, 0.0,
                 math.inf, -math.inf, math.nan, "5", [5], 1e6]
    for v in normalize:
        key = json.dumps(v if not isinstance(v, float) else repr(v))
        out["normalize"][key] = dispatch_mod._normalize_timeout(v)
    out["normalize"]["1e300"] = str(dispatch_mod._normalize_timeout(1e300))

    outer = {"timeout_seconds": 10, "test_seconds": 20, "review_seconds": 30}
    items = [
        {},
        {"timeout_seconds": 5},
        {"timeout_seconds": 0, "test_seconds": -1, "review_seconds": None},
        {"timeout_seconds": 3.5, "test_seconds": True, "review_seconds": 900},
        {"timeout_seconds": 7.0, "test_seconds": "9"},
    ]
    for i, item in enumerate(items):
        out["item_timeouts"][f"item{i}"] = dispatch_mod._local_item_timeouts(outer, item)

    caps = [[], [0], [0, 0], [None, 0], [5, 0], [0, 5], [3.5], [3.0], [-1]]
    for i, cap in enumerate(caps):
        out["flow_cap"][f"cap{i}"] = dispatch_mod._local_flow_cap(cap)

    waits = [None, 0, 5, 600, 601, 900, -3, 3.0, 3.5, True, "120"]
    for i, w in enumerate(waits):
        out["wait_seconds"][f"w{i}"] = {
            "capped": dispatch_mod._local_wait_seconds(w),
            "no_cap": dispatch_mod._local_wait_seconds(w, no_wait_cap=True),
        }
    for i, v in enumerate([None, 0, 5, 3.5, True]):
        out["loop_test_timeout"][f"v{i}"] = d._loop_test_timeout(v, 300)
    return out


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return FROZEN_DT if tz is not None else FROZEN_DT.replace(tzinfo=None)


def dispatch_spec_cases():
    dispatch_mod.datetime = FrozenDatetime
    config = RunConfig(dispatch_batch_limit=2, dispatch_max_concurrency=3)
    d = DispatchService(config)
    c = ctx()
    out = {"root": {}, "child": {}}
    for child_count, concurrency in [(0, 4), (1, 4), (2, 4), (5, 2), (40, 9)]:
        spec = d._root_spec(c, deadline_seconds=2700, max_concurrency=concurrency,
                           child_count=child_count)
        out["root"][f"n={child_count},c={concurrency}"] = spec
    root_default = d._root_spec(c, deadline_seconds=900, max_concurrency=1)
    out["root"]["default"] = root_default

    item_full = {"message": "do it", "allowed_tools": ["search"],
                 "approval_policy": "reject_required", "requires_review": 1,
                 "max_steps": 2, "max_tool_calls": 7,
                 "max_input_tokens": 1234, "max_output_tokens": 99}
    out["child"]["defaults"] = d._child_spec(c, "emp_a", {}, 300)
    out["child"]["full"] = d._child_spec(c, "emp_a", item_full, 120)
    out["child"]["timeout_zero"] = d._child_spec(c, "emp_a", {}, 0)
    out["child"]["float_steps"] = d._child_spec(c, "emp_a", {"max_steps": 3.9}, 60)
    out["child"]["messages_override"] = d._child_spec(
        c, "emp_a", {"messages": [{"role": "system", "content": "s"}]}, 60)
    return out


class FakeDispatcher:
    def __init__(self, aggregate, wait_state=None):
        self.agg = aggregate
        self.calls = []

    def create_root(self, spec):
        self.calls.append({"op": "create_root", "budget": spec["budget"],
                           "policy": spec["policy"], "workspace_id": spec["workspace_id"]})
        return {"run_id": "root_1"}

    def create_child(self, root_id, spec):
        self.calls.append({"op": "create_child", "root_id": root_id,
                           "employee_id": spec["employee_id"],
                           "budget": spec["budget"], "messages": spec["messages"]})
        return {"run_id": f"child_{len([c for c in self.calls if c['op'] == 'create_child'])}"}

    async def start(self, root_id):
        self.calls.append({"op": "start", "root_id": root_id})
        return ["child_1"]

    async def wait(self, root_id, *, timeout=None):
        self.calls.append({"op": "wait", "root_id": root_id, "timeout": timeout})
        return self.agg

    def aggregate(self, root_id):
        self.calls.append({"op": "aggregate", "root_id": root_id})
        return self.agg


def resolution_for(employee):
    return {"target": {"employee_id": employee}, "timeout_seconds": 120}


def run_batch(*, items, resolutions, body=None, config=None, quota=None, aggregate=None):
    config = config or RunConfig(dispatch_batch_limit=2, dispatch_max_concurrency=3)
    dispatcher = FakeDispatcher(aggregate or {
        "state": "succeeded", "counts": {"succeeded": 1}, "output": "out", "results": []})
    resolver_calls = {"n": 0}

    def resolver(**kwargs):
        resolution = resolutions[resolver_calls["n"]]
        resolver_calls["n"] += 1
        return resolution

    service = DispatchService(config, dispatcher=dispatcher, resolver=resolver, quota=quota)
    payload = {"items": items, **(body or {})}
    out = {"raised": False}
    try:
        result = asyncio.run(service.dispatch_batch(payload, ctx()))
        out["result"] = result
    except RunError as exc:
        out["raised"] = True
        out["error"] = err_dict(exc)
    out["calls"] = dispatcher.calls
    return out


def dispatch_batch_cases():
    dispatch_mod.datetime = FrozenDatetime
    out = {}
    items2 = [{"employee": "a", "message": "m1"}, {"employee": "b", "message": "m2"}]
    out["happy_foreground_wait"] = run_batch(
        items=items2, resolutions=[resolution_for("emp_a"), resolution_for("emp_b")],
        body={"wait_seconds": 5})
    out["happy_wait_flag"] = run_batch(
        items=items2, resolutions=[resolution_for("emp_a"), resolution_for("emp_b")],
        body={"wait": True})
    out["happy_background"] = run_batch(
        items=items2, resolutions=[resolution_for("emp_a"), resolution_for("emp_b")])
    out["wait_expired_background"] = run_batch(
        items=items2, resolutions=[resolution_for("emp_a"), resolution_for("emp_b")],
        body={"wait_seconds": 5},
        aggregate={"state": "running", "counts": {}, "output": "", "results": []})
    out["wait_terminal"] = run_batch(
        items=items2, resolutions=[resolution_for("emp_a"), resolution_for("emp_b")],
        body={"wait_seconds": 5},
        aggregate={"state": "failed", "counts": {}, "output": "", "results": []})
    out["batch_limit"] = run_batch(
        items=items2 + [{"employee": "c", "message": "m3"}],
        resolutions=[resolution_for("emp_a"), resolution_for("emp_b"), resolution_for("emp_c")])
    out["rejected_second"] = run_batch(
        items=items2,
        resolutions=[resolution_for("emp_a"),
                     {"target": None, "temporary": None, "rejection_reason": "reviewer offline",
                      "candidates": [{"employee_id": "emp_c"}, {"employee_id": "emp_d"}]}])
    out["rejected_default_reason"] = run_batch(
        items=[items2[0]],
        resolutions=[{"target": None, "temporary": None}])
    out["rejected_reason_only"] = run_batch(
        items=[items2[0]],
        resolutions=[{"target": {"employee_id": "emp_a"}, "rejection_reason": "nope"}])
    quota = HttpTurnQuota(batch_limit=10, turn_limit=5)
    quota.consume(4)
    out["turn_limit"] = run_batch(
        items=items2, resolutions=[resolution_for("emp_a"), resolution_for("emp_b")],
        quota=quota)
    out["quota_batch_limit"] = run_batch(
        items=items2 + [{"employee": "c", "message": "m3"}],
        resolutions=[resolution_for("emp_a"), resolution_for("emp_b"), resolution_for("emp_c")],
        quota=HttpTurnQuota(batch_limit=2, turn_limit=20))

    # zero/absent resolution timeouts: root_seconds = max([0,...], default=300)+600
    out["zero_timeouts"] = run_batch(
        items=[{"employee": "a", "message": "m"}],
        resolutions=[{"target": {"employee_id": "emp_a"}}])
    out["explicit_zero_timeout"] = run_batch(
        items=[{"employee": "a", "message": "m"}, {"employee": "b", "message": "m2"}],
        resolutions=[{"target": {"employee_id": "emp_a"}, "timeout_seconds": 0},
                     {"target": {"employee_id": "emp_b"}, "timeout_seconds": 0}])
    out["mixed_zero_120"] = run_batch(
        items=[{"employee": "a", "message": "m"}, {"employee": "b", "message": "m2"}],
        resolutions=[{"target": {"employee_id": "emp_a"}, "timeout_seconds": 0},
                     {"target": {"employee_id": "emp_b"}, "timeout_seconds": 120}])
    return out


def dispatch_error_cases():
    out = {"seam": {}, "employee": {}}

    class DomainError(Exception):
        def __init__(self, code, message):
            super().__init__(message)
            self.code = code

    class NoCodeError(Exception):
        pass

    for label, exc in [
        ("not_found", DomainError("EMPLOYEE_NOT_FOUND", "employee emp_x not found")),
        ("permission", DomainError("PERMISSION_DENIED", "not allowed")),
        ("budget", DomainError("BUDGET_EXCEEDED", "parent budget exhausted")),
        ("validation", DomainError("VALIDATION_FAILED", "bad item")),
        ("other", DomainError("WEIRD_CODE", "something")),
        ("known_contract", DomainError("CONFLICT", "already")),
        ("run_error", RunError(422, "BUDGET_EXCEEDED", "already contract")),
        ("no_code", NoCodeError("plain")),
        ("long", DomainError("VALIDATION_FAILED", "x" * 2000)),
    ]:
        try:
            raise _map_seam_error(exc)
        except RunError as mapped:
            d = err_dict(mapped)
            d["message_len"] = len(mapped.message)
            out["seam"][label] = d
        except Exception as passthrough:  # noqa: BLE001 - passthrough is the pin
            out["seam"][label] = {"passthrough": type(passthrough).__name__,
                                  "message": str(passthrough)}

    body_ok = {"detail": {"code": "EMPLOYEE_NOT_FOUND", "message": "missing " + "y" * 1100}}
    out["employee"]["detail_code"] = err_dict(
        employees_http_mod._map_employee_error(404, body_ok, "req_probe"))
    out["employee"]["detail_code_len"] = len(
        employees_http_mod._map_employee_error(404, body_ok, "req_probe").message)
    out["employee"]["unknown_code"] = err_dict(
        employees_http_mod._map_employee_error(409, {"detail": {"code": "WEIRD"}}, "req_probe"))
    out["employee"]["non_dict"] = err_dict(
        employees_http_mod._map_employee_error(502, "bad gateway", "req_probe"))
    return out


def quota_cases():
    out = {}
    for batch_limit in (2, 10):
        for count in (0, 1, 2, 3, 11):
            quota = HttpTurnQuota(batch_limit=batch_limit, turn_limit=20)
            try:
                quota.check_batch(count)
                out[f"check_batch[{batch_limit},{count}]"] = {"raised": False}
            except RunError as exc:
                out[f"check_batch[{batch_limit},{count}]"] = {"raised": True, **err_dict(exc)}
    for turn_limit in (0, 5):
        for consume, count in [(0, 1), (4, 1), (4, 2), (5, 0), (5, 1), (6, 1)]:
            quota = HttpTurnQuota(batch_limit=10, turn_limit=turn_limit)
            if consume <= turn_limit:
                quota.consume(consume)
            state = quota._turn_count
            try:
                quota.consume(count)
                out[f"consume[{turn_limit},{state},{count}]"] = {
                    "raised": False, "turn_count": quota._turn_count}
            except RunError as exc:
                out[f"consume[{turn_limit},{state},{count}]"] = {
                    "raised": True, "turn_count": quota._turn_count, **err_dict(exc)}
    quota = HttpTurnQuota()
    quota.consume(3)
    before = quota._turn_count
    quota.begin_turn()
    out["begin_turn_resets"] = {"before": before, "after": quota._turn_count}
    out["defaults"] = {"batch_limit": quota.batch_limit, "turn_limit": quota.turn_limit}
    return out


def inline_cases():
    """Verbatim inline expressions from dispatch.py (no standalone function)."""
    out = {"final_state": {}, "flow_root_seconds": {}, "foreground": {}, "background": {},
           "flow_timeout": {}, "reviewer": {}, "child_timeout": {}}
    for remainder in ["", "still broken", None, " "]:
        out["final_state"][json.dumps(remainder)] = "succeeded" if not remainder else "failed"
    for timeout_s, cap in [(300, None), (120, None), (2700, 2700), (0, None)]:
        out["flow_root_seconds"][f"t={timeout_s},cap={cap}"] = float(
            cap if cap is not None else timeout_s * 4 + 600)
    for wait_value, wait_flag in [(None, False), (0, False), (0, True), (5, False),
                                  (None, True)]:
        out["foreground"][f"{wait_value},{wait_flag}"] = wait_value is not None or wait_flag
    for state in ["succeeded", "failed", "cancelled", "running", "queued",
                  "waiting_approval", "cancelling", "recovering", "", None]:
        out["background"][json.dumps(state)] = state not in ("succeeded", "failed", "cancelled")
    # dispatch_flow: `timeouts["timeout_seconds"] or int(resolution.get("timeout_seconds") or 300)`
    for item_timeout, raw in [(0, None), (0, 0), (0, 120), (0, 3.0), (0, 3.9),
                              (0, "120"), (0, True), (300, None), (45, 120)]:
        out["flow_timeout"][f"{item_timeout},{json.dumps(raw)}"] = (
            item_timeout or int(raw or 300))
    # dispatch_flow: `target is not None and not rejection_reason`
    for target, reason in [(None, None), ({"employee_id": "e"}, None),
                           ({"employee_id": "e"}, ""), ({"employee_id": "e"}, "offline"),
                           ({"employee_id": "e"}, None)]:
        out["reviewer"][f"{json.dumps(target)},{json.dumps(reason)}"] = bool(
            target is not None and not reason)
    # dispatch_batch: `self._child_spec(..., timeout_s or 300)`
    for timeout_s in [0, 120, -5]:
        out["child_timeout"][str(timeout_s)] = timeout_s or 300
    return out


def repr_cases():
    names = ["", "x", "it's", 'a"b', "a'b\"c", "a\\b", "tab\there", "new\nline",
             "\x00\x7f", "中", "\u00a0", "🙂", "a\rb", "\x1b", "both'\"quotes"]
    return {json.dumps(n): repr(n) for n in names}


def sink_cases():
    """Drive the REAL RepositoryRunSink.finish_run error/recovery selection."""
    from services.run.execution import RepositoryRunSink
    from services.run.registry import RunState

    class FakeOutbox:
        def __init__(self):
            self.events = []

        async def publish(self, run_id, event_type, payload, **kwargs):
            self.events.append({"type": event_type, "payload": payload})
            return payload

    class FakeSinkRepository:
        def __init__(self, checkpoint_seq=0, won=True):
            self.checkpoint_seq = checkpoint_seq
            self.won = won
            self.marked = None
            self.usage = None

        def get_run(self, run_id):
            return {"state": "failed", "checkpoint_seq": self.checkpoint_seq}

        def mark_terminal(self, run_id, state, **kwargs):
            if not self.won:
                return False
            self.marked = {"state": state, **kwargs}
            return True

        def add_usage(self, run_id, **kwargs):
            self.usage = kwargs

    def run_case(state, error="", stashed=None, won=True, checkpoint_seq=7):
        spec = minimal_spec("r_sink")
        spec["budget"] = {"max_steps": 3}
        execution = RunExecution(spec=spec, ctx=ctx(), attempt=1,
                                 deadline_at="2099-01-01T00:00:00Z", created_ts=0.0)
        execution.steps = 2
        execution.tool_calls = 1
        if stashed is not None:
            execution.stash(stashed)
        outbox = FakeOutbox()
        repository = FakeSinkRepository(checkpoint_seq=checkpoint_seq, won=won)
        sink = RepositoryRunSink(execution, outbox, repository, None)
        asyncio.run(sink.finish_run("r_sink", state, error=error))
        marked = repository.marked or {}
        return {
            "error": marked.get("error"),
            "recovery": marked.get("recovery"),
            "output_content": marked.get("output_content"),
            "terminal_state": execution.terminal_state,
            "published": outbox.events,
            "usage": repository.usage,
        }

    out = {}
    out["max_steps_failed"] = run_case(RunState.FAILED,
                                       error="RuntimeError: agent exceeded max_steps=3")
    out["internal_failed"] = run_case(RunState.FAILED, error="Traceback: /srv/secret")
    out["sanitized_valueerror"] = run_case(RunState.FAILED, error="ValueError: something else")
    out["stashed_unknown"] = run_case(
        RunState.FAILED,
        stashed=RunError(422, "TOOL_OUTCOME_UNKNOWN",
                         "tool outcome is unknown; automatic replay is forbidden",
                         details={"call_id": "call_x"}))
    out["stashed_budget"] = run_case(RunState.FAILED, stashed=budget_exceeded(
        "model output exceeded max_output_tokens"))
    out["succeeded_no_error"] = run_case(RunState.SUCCEEDED)
    out["succeeded_with_error_text"] = run_case(
        RunState.SUCCEEDED, error="RuntimeError: agent exceeded max_steps=3")
    out["lost_race"] = run_case(RunState.FAILED, error="boom", won=False)
    return out


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform})
    emit("orchestrator", orchestrator_cases())
    emit("tokens", token_and_sanitize_cases())
    emit("remaining_budget", remaining_budget_cases())
    emit("output_budget", output_budget_cases())
    emit("tools_executor", tools_executor_cases())
    emit("sink", sink_cases())
    emit("dispatch_timeouts", dispatch_timeout_cases())
    emit("dispatch_specs", dispatch_spec_cases())
    emit("dispatch_batch", dispatch_batch_cases())
    emit("dispatch_errors", dispatch_error_cases())
    emit("quota", quota_cases())
    emit("inline", inline_cases())
    emit("repr", repr_cases())


if __name__ == "__main__":
    main()