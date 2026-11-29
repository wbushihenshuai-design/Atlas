"""Cross-language probe for internal/runclients (Go port of services/run/clients.py).

Run from the repo root:
    python internal/runclients/testdata/probe_runclients.py

Executes the REAL owner code, in-process, with no network, no live service and
no source modification:

  - services/run/clients.py: build_transport, context_headers, BaseClient
    (request/json_request), ModelClient (catalog, stream_generate,
    _normalize_contract_event, stream_with_failover), ToolsClient (list_tools,
    execute, get_call, wait_call, cancel_call, approval_status), MemoryClient
    (search, count_memories), TransportFailure, transport_failure_error.
  - services/run/errors.py: upstream_error (the error mapping owner).

I/O seams are substituted IN-MEMORY only, inside this probe:

  - clients.httpx.AsyncClient is replaced by FakeAsyncClient, which records the
    request (method/url/headers/params/json/trust_env) and returns canned
    responses (status_code/content/json()/lines) or raises scripted httpx
    exceptions. Nothing leaves the process.
  - clients.httpx.AsyncHTTPTransport is replaced by FakeTransport, which records
    the constructor kwargs (verify/retries/trust_env) so the transport policy
    decision is observable.
  - clients.datetime is replaced by FrozenDateTime whose now() is
    2026-01-02T03:04:05.123Z, so remaining_seconds/_timeout/effective_deadline
    are deterministic (the RUNBUDGET math itself is pinned in
    internal/runbudget; here it only makes the surrounding decisions stable).
  - wait_call is called with poll_sec=0 where the probe drives it directly; the
    execute(202) escalation keeps the owner's default poll and its real sleep.

Each case prints one JSON line {"case", "out"}; the literal outputs are
hardcoded as alignment pins (testdata/gen_test_pins.py -> pins_test.go).
Byte-level object order is pinned separately via the "<case>_json" entries,
which carry json.dumps(out, ensure_ascii=False, separators=(",", ":")) of the
owner's own dict.

NOT probed (no Python counterpart / not this owner): the actual httpx transport
and streaming machinery, SSL_CONTEXT construction, logging, the httpx.Timeout
object (internal/runbudget owns that math), runbudget's
parse_deadline/effective_deadline/remaining_seconds/_timeout outputs, and
modelroute's provider selection / model payload rules.
"""
from __future__ import annotations

import asyncio
import json
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

import services.run.clients as clients  # noqa: E402
from services.run.clients import (  # noqa: E402
    BaseClient,
    MemoryClient,
    ModelClient,
    ModelProviderConfig,
    ToolsClient,
    TransportFailure,
    build_transport,
    context_headers,
    transport_failure_error,
)
from services.run.errors import KNOWN_CODES, _STATUS_CODE_MAP, upstream_error  # noqa: E402

BASE = "http://run-upstream:9/v1"
FROZEN = datetime(2026, 1, 2, 3, 4, 5, 123000, tzinfo=timezone.utc)
SENTINEL = object()


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):  # noqa: D401 - mirrors datetime.now
        return FROZEN if tz is not None else FROZEN.replace(tzinfo=None)


class FakeTransport:
    kwargs: list[dict] = []

    def __init__(self, **kwargs):
        FakeTransport.kwargs.append(kwargs)


class FakeResponse:
    def __init__(self, status_code=200, content=b"{}", payload=None,
                 decode_error=None):
        self.status_code = status_code
        self.content = content
        self._payload = payload
        self._decode_error = decode_error

    def json(self):
        if self._decode_error is not None:
            raise self._decode_error
        return self._payload


class FakeStreamResponse:
    def __init__(self, status_code=200, content=b"", lines=()):
        self.status_code = status_code
        self.content = content
        self.lines = list(lines)

    async def aread(self):
        return self.content

    async def aiter_lines(self):
        for line in self.lines:
            if isinstance(line, Exception):
                raise line
            yield line


class FakeStream:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, *exc_info):
        return False


class FakeAsyncClient:
    script: list = []
    calls: list[dict] = []

    def __init__(self, timeout=None, trust_env=None, transport=None):
        self.timeout = timeout
        self.trust_env = trust_env
        self.transport = transport

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    def _record(self, method, url, headers, json_body, params):
        FakeAsyncClient.calls.append({
            "method": method, "url": url, "headers": headers,
            "json": json_body, "params": params, "trust_env": self.trust_env,
        })

    @staticmethod
    def _next():
        response = FakeAsyncClient.script.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def request(self, method, url, headers=None, json=None, params=None):
        self._record(method, url, headers, json, params)
        return FakeAsyncClient._next()

    def stream(self, method, url, headers=None, json=None):
        self._record(method, url, headers, json, None)
        return FakeStream(FakeAsyncClient._next())


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def emit_text(case, value):
    """Pin the owner's own object ORDER: a compact json.dumps text of `value`."""
    print(json.dumps({"case": case, "out": ordered(value)}, ensure_ascii=False))


def ordered(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def reset(responses):
    FakeAsyncClient.calls.clear()
    FakeAsyncClient.script = list(responses)


def error_out(exc):
    return exc.to_dict("req_probe")


def exception_out(exc):
    if isinstance(exc, TransportFailure):
        return {"transport_failure": {"kind": exc.kind, "message": str(exc)}}
    if isinstance(exc, clients.ModelStreamError):
        return {"model_stream_error": {"message": str(exc),
                                       "status_code": exc.status_code}}
    to_dict = getattr(exc, "to_dict", None)
    if callable(to_dict):
        return {"run_error": error_out(exc)}
    return {"raised": f"{type(exc).__name__}: {exc}"}


def outcome(coro):
    try:
        value = asyncio.run(coro)
    except Exception as exc:  # noqa: BLE001 - the owner lets these escape
        return exception_out(exc)
    return {"ok": value}


def stream_case(make_agen):
    events = []

    async def drive():
        async for event in make_agen():
            events.append(event)

    try:
        asyncio.run(drive())
    except Exception as exc:  # noqa: BLE001
        result = exception_out(exc)
        result["events"] = events
        return result
    return {"events": events}


def json_case(path, response, *, headers=None, params=None, body=None,
              method="GET"):
    reset([response])
    client = BaseClient(BASE, timeout_ms=30_000)
    out = outcome(client.json_request(
        method, path, headers=headers, json_body=body, params=params))
    out["request"] = FakeAsyncClient.calls[-1]
    return out


def request_case(method, path, response):
    reset([response])
    client = BaseClient(BASE, timeout_ms=30_000)
    out = outcome(client.request(method, path, headers={"X-A": "1"},
                                 json_body={"k": 1}, params={"p": "2"},
                                 deadline_at=None))
    if "ok" in out:
        resp = out["ok"]
        out["ok"] = {"status_code": resp.status_code,
                     "content": resp.content.decode("utf-8")}
    out["request"] = FakeAsyncClient.calls[-1]
    return out


def catalog_case(path, response, *, client=None):
    reset([response])
    client = client or ModelClient(BASE)
    out = outcome(client.catalog({"X-Request-ID": "req_probe"},
                                 request_id="req_probe"))
    out["request"] = FakeAsyncClient.calls[-1]
    return out


def tools_list_case(response, *, client=None):
    reset([response])
    client = client or ToolsClient(BASE)
    out = outcome(client.list_tools({"X-Request-ID": "req_probe"},
                                    request_id="req_probe"))
    out["request"] = FakeAsyncClient.calls[-1]
    return out


def execute_case(response, responses, call=None):
    reset([response] + list(responses))
    client = ToolsClient(BASE)
    call = call or {"call_id": "call_probe", "tool": {"name": "echo"}}
    out = outcome(client.execute(call, {"X-Run-ID": "run_probe"},
                                 deadline_at="2026-01-02T03:05:05.123Z",
                                 request_id="req_probe"))
    out["requests"] = FakeAsyncClient.calls
    return out


def wait_case(responses, deadline_at="2026-01-02T03:05:05.123Z", poll_sec=0.0):
    reset(list(responses))
    client = ToolsClient(BASE)
    out = outcome(client.wait_call("call_probe", {"X-Run-ID": "run_probe"},
                                   deadline_at=deadline_at, request_id="req_probe",
                                   poll_sec=poll_sec))
    out["requests"] = FakeAsyncClient.calls
    return out


def cancel_case(response):
    reset([response])
    client = ToolsClient(BASE)
    out = outcome(client.cancel_call("call_probe", {"X-Run-ID": "run_probe"},
                                     request_id="req_probe"))
    out["requests"] = FakeAsyncClient.calls
    return out


def approval_case(response):
    reset([response])
    client = ToolsClient(BASE)
    out = outcome(client.approval_status("ap_probe", {"X-Run-ID": "run_probe"},
                                         request_id="req_probe"))
    out["requests"] = FakeAsyncClient.calls
    return out


def memory_case(response, *, stats_path="", client=None):
    reset([response])
    client = client or MemoryClient(BASE)
    out = outcome(client.count_memories("ws_probe", {"X-Run-ID": "run_probe"},
                                        stats_path=stats_path,
                                        request_id="req_probe"))
    out["requests"] = FakeAsyncClient.calls
    return out


def search_case(response, body):
    reset([response])
    client = MemoryClient(BASE)
    out = outcome(client.search(body, {"X-Request-ID": "req_probe"},
                                request_id="req_probe"))
    out["request"] = FakeAsyncClient.calls[-1]
    return out


def provider(**overrides):
    fields = dict(provider_id="prov_base", base_url="http://model:8111",
                  model="base-model", api_key="sk-base",
                  reasoning_effort="medium", timeout_sec=300.0)
    fields.update(overrides)
    return ModelProviderConfig(**fields)


def generate_case(mode, config, *, messages, tools, temperature=0.3,
                  deadline_at="2026-01-02T03:05:05.123Z", lines=(),
                  attempt=1, max_output_tokens=None, run_id="run_probe",
                  request_id="req_probe", timeout_ms=30_000):
    path = "/internal/v1/model:generate" if mode == "contract" else "/api/v1/chat/stream"
    reset([FakeStreamResponse(200, lines=list(lines))])
    client = ModelClient(BASE, generate_path=path, timeout_ms=timeout_ms)
    out = stream_case(lambda: client.stream_generate(
        config=config, messages=messages, tools=tools, temperature=temperature,
        headers={"X-Run-ID": run_id}, attempt=attempt, deadline_at=deadline_at,
        request_id=request_id, run_id=run_id,
        max_output_tokens=max_output_tokens))
    out["request"] = FakeAsyncClient.calls[0]
    return out


def generate_status_case(status_code, *, deadline_at="2026-01-02T03:05:05.123Z"):
    reset([FakeStreamResponse(status_code, content=b"upstream said no")])
    client = ModelClient(BASE)
    return stream_case(lambda: client.stream_generate(
        config=provider(), messages=[{"role": "user", "content": "hi"}], tools=[],
        temperature=0.3, headers={}, attempt=1, deadline_at=deadline_at,
        request_id="req_probe", run_id="run_probe"))


def generate_transport_case(exc, *, deadline_at="2026-01-02T03:05:05.123Z"):
    reset([exc])
    client = ModelClient(BASE)
    return stream_case(lambda: client.stream_generate(
        config=provider(), messages=[{"role": "user", "content": "hi"}], tools=[],
        temperature=0.3, headers={}, attempt=1, deadline_at=deadline_at,
        request_id="req_probe", run_id="run_probe"))


def normalize_case(event):
    try:
        return {"events": ModelClient._normalize_contract_event(event)}
    except Exception as exc:  # noqa: BLE001
        return exception_out(exc)


def failover_case(candidates, streams):
    reset(list(streams))
    client = ModelClient(BASE)
    outcomes = stream_case(lambda: client.stream_with_failover(
        candidates,
        [{"role": "user", "content": "hi"}], [],
        temperature=0.3, headers={}, attempt=1,
        deadline_at="2026-01-02T03:05:05.123Z",
        request_id="req_probe", run_id="run_probe",
    ))
    outcomes["requests"] = FakeAsyncClient.calls
    return outcomes


def failover_status(status_code):
    """One candidate fails with `status_code`, the second candidate answers."""
    first = FakeStreamResponse(status_code, content=b"nope")
    second = FakeStreamResponse(200, lines=[
        'data: {"type": "delta", "text": "ok"}', "",
    ])
    return failover_case([provider(provider_id="prov_a", model="model-a"),
                          provider(provider_id="prov_b", model="model-b")],
                         [first, second])


def openai_messages_case(messages):
    try:
        return {"ok": clients._openai_messages(messages)}
    except Exception as exc:  # noqa: BLE001
        return exception_out(exc)


def openai_tools_case(tools):
    try:
        return {"ok": clients._openai_tools(tools)}
    except Exception as exc:  # noqa: BLE001
        return exception_out(exc)


def main():
    clients.datetime = FrozenDateTime
    clients.httpx.AsyncClient = FakeAsyncClient
    clients.httpx.AsyncHTTPTransport = FakeTransport

    emit("python", {"version": platform.python_version(),
                    "platform": sys.platform})
    # Frozen error vocabulary (errors.py) that upstream_error consults.
    emit("known_codes", sorted(KNOWN_CODES))
    emit("status_code_map", {
        str(status): [code, retryable]
        for status, (code, retryable) in sorted(_STATUS_CODE_MAP.items())
    })

    # ---------------------------------------------------------- paths/urls
    default_model = ModelClient(BASE)
    tools = ToolsClient(BASE)
    memory = MemoryClient(BASE)
    emit("paths", {
        "model_catalog": default_model.catalog_path,
        "model_generate": default_model.generate_path,
        "model_provider": default_model.provider,
        "model_catalog_url": default_model.base_url + default_model.catalog_path,
        "model_generate_url": default_model.base_url + default_model.generate_path,
        "tools_list": tools.base_url + "/internal/v1/tools",
        "tools_execute": tools.base_url + "/internal/v1/tools:execute",
        "tool_call": tools.base_url + "/internal/v1/tool-calls/call_probe",
        "tool_cancel": tools.base_url + "/internal/v1/tool-calls/call_probe/cancel",
        "approval": tools.base_url + "/api/v1/tool-approvals/ap_probe",
        "memory_search": memory.base_url + "/internal/v1/memories:search",
        "memory_profiles": memory.base_url + "/internal/v1/embedding-profiles",
    })
    emit("base_url_rstrip", {
        "many": BaseClient("http://h/v1////").base_url,
        "none": BaseClient("http://h/v1").base_url,
        "empty": BaseClient("").base_url,
        "only_slashes": BaseClient("////").base_url,
    })
    emit("contract_mode", {
        "m1": default_model.contract_mode,
        "contract": ModelClient(BASE, generate_path="/internal/v1/model:generate").contract_mode,
        "substring_anywhere": ModelClient(
            BASE, generate_path="/x/model:generate/y").contract_mode,
        "model_colon_only": ModelClient(BASE, generate_path="/model:generate").contract_mode,
        "similar": ModelClient(BASE, generate_path="/model/generate").contract_mode,
    })

    # ---------------------------------------------------------- transport
    FakeTransport.kwargs.clear()
    transport = build_transport(None, "http://h/v1")
    kwargs = FakeTransport.kwargs[-1]
    emit("transport_default", {
        "kwargs_recorded": isinstance(transport, FakeTransport),
        "retries": kwargs.get("retries"),
        "trust_env": kwargs.get("trust_env"),
        "verify_is_shared_ssl": kwargs.get("verify") is clients.SSL_CONTEXT,
    })
    seen_injected = {}

    def injected_factory(url):
        seen_injected["url"] = url
        return SENTINEL

    seen_none = {}

    def none_factory(url):
        seen_none["url"] = url
        return None

    injected = build_transport(injected_factory, "http://h/v1/x")
    factory_none = build_transport(none_factory, "http://h/v1/y")
    emit("transport_factory", {
        "injected_sentinel": injected is SENTINEL,
        "injected_url": seen_injected["url"],
        "none_is_default": isinstance(factory_none, FakeTransport),
        "none_url": seen_none["url"],
    })

    # ---------------------------------------------------------- headers
    emit("h1_full", context_headers(
        "req_probe", workspace_id="ws_probe", principal_id="usr_probe",
        principal_kind="user", scopes=["run:write", "memory:read"],
        run_id="run_probe", parent_run_id="run_parent",
        deadline_at="2026-01-02T03:05:05.123Z",
        idempotency_key="run_probe:call_probe"))
    emit("h2_minimal", context_headers(
        "req_probe", workspace_id="ws_probe", principal_id="usr_probe"))
    emit("h3_default_kind", context_headers(
        "req_probe", workspace_id="ws_probe", principal_id="usr_probe",
        scopes=[]))
    emit("h4_scopes_unsorted", context_headers(
        "req_probe", workspace_id="ws_probe", principal_id="usr_probe",
        scopes=["b", "a", "A", "b", "run:write"]))
    emit("h5_scopes_unicode", context_headers(
        "req_probe", workspace_id="ws_probe", principal_id="usr_probe",
        scopes=["é", "z", "Z", "a:b"]))
    emit("h6_optional_empty", context_headers(
        "req_probe", workspace_id="ws_probe", principal_id="usr_probe",
        principal_kind="", run_id="", parent_run_id="", deadline_at="",
        idempotency_key=""))
    emit("h7_service_principal", context_headers(
        "req_probe", workspace_id="ws_probe", principal_id="svc_probe",
        principal_kind="service", scopes=["run:write"], run_id="run_probe",
        parent_run_id=None, deadline_at=None, idempotency_key=None))
    emit("h8_none_scopes", context_headers(
        "req_probe", workspace_id="ws_probe", principal_id="usr_probe",
        scopes=None))

    # ---------------------------------------------------------- error map
    for name, status, body in [
        ("u1_structured_known", 409, {"error": {
            "code": "CONFLICT", "message": "snapshot is stale", "retryable": True,
            "details": {"expected": 3}, "run_id": "run_upstream"}}),
        ("u2_structured_retryable_false", 503, {"error": {
            "code": "UPSTREAM_UNAVAILABLE", "message": "down", "retryable": False}}),
        ("u3_structured_no_message", 400, {"error": {"code": "VALIDATION_FAILED"}}),
        ("u4_structured_empty_message", 400, {"error": {
            "code": "VALIDATION_FAILED", "message": ""}}),
        ("u5_structured_number_message", 422, {"error": {
            "code": "BUDGET_EXCEEDED", "message": 12.5}}),
        ("u6_structured_dict_message", 422, {"error": {
            "code": "BUDGET_EXCEEDED", "message": {"a": 1, "b": [True, None]}}}),
        ("u7_unknown_code", 409, {"error": {
            "code": "EMPLOYEE_BUSY", "message": "busy", "retryable": True}}),
        ("u8_lowercase_code", 409, {"error": {
            "code": "conflict", "message": "lower", "retryable": True}}),
        ("u9_code_not_str", 409, {"error": {"code": 7, "message": "x"}}),
        ("u10_details_not_dict", 409, {"error": {
            "code": "CONFLICT", "message": "m", "details": [1, 2]}}),
        ("u11_run_id_not_str", 409, {"error": {
            "code": "CONFLICT", "message": "m", "run_id": 5}}),
        ("u12_retryable_int", 429, {"error": {
            "code": "RATE_LIMITED", "message": "slow down", "retryable": 1}}),
        ("u13_error_not_dict", 400, {"error": "plain"}),
        ("u14_body_list", 400, [{"error": {"code": "CONFLICT"}}]),
        ("u15_body_none", 400, None),
        ("u16_status_418", 418, None),
        ("u17_status_499", 499, None),
        ("u18_status_500_plain", 500, "upstream exploded"),
        ("u19_status_503_plain", 503, None),
        ("u20_status_599", 599, None),
        ("u21_long_message", 500, {"error": {
            "code": "INTERNAL", "message": "x" * 2000}}),
        ("u22_unicode_message", 500, {"error": {
            "code": "INTERNAL", "message": "é" * 2000}}),
        ("u23_bool_message", 400, {"error": {
            "code": "VALIDATION_FAILED", "message": True}}),
        ("u24_nested_error_body", 410, {"error": {
            "code": "REPLAY_EXPIRED", "message": "gone",
            "details": {"run_id": "r", "oldest_available_seq": 5, "latest_seq": 9},
            "run_id": "r"}}),
    ]:
        emit(name, error_out(upstream_error(status, body, "req_probe")))

    emit("x1_timeout_failure", error_out(transport_failure_error(
        TransportFailure("timeout", "GET /x timed out"))))
    emit("x2_unavailable_failure", error_out(transport_failure_error(
        TransportFailure("unavailable", "GET /x transport failure"))))
    emit("x3_unknown_kind", error_out(transport_failure_error(
        TransportFailure("weird", "GET /x"))))

    # ---------------------------------------------------------- json_request
    emit("r1_204", json_case("/internal/v1/things", FakeResponse(
        204, content=b"", payload=None)))
    emit("r2_empty_content", json_case("/internal/v1/things", FakeResponse(
        200, content=b"", payload=None)))
    emit("r3_payload", json_case("/internal/v1/things", FakeResponse(
        200, content=b'{"b":1}', payload={"b": 1})))
    emit("r4_non_json", json_case("/internal/v1/things", FakeResponse(
        200, content=b"not-json",
        decode_error=json.JSONDecodeError("Expecting value", "not-json", 0))))
    emit("r5_400_structured", json_case("/internal/v1/things", FakeResponse(
        400, content=b'{"error":{"code":"VALIDATION_FAILED","message":"bad"}}',
        payload={"error": {"code": "VALIDATION_FAILED", "message": "bad"}})))
    emit("r6_400_non_json", json_case("/internal/v1/things", FakeResponse(
        400, content=b"oops",
        decode_error=json.JSONDecodeError("Expecting value", "oops", 0))))
    emit("r7_500_non_json", json_case("/internal/v1/things", FakeResponse(
        500, content=b"oops",
        decode_error=json.JSONDecodeError("Expecting value", "oops", 0))))
    emit("r8_404_structured_details", json_case("/internal/v1/things", FakeResponse(
        404, content=b"{}", payload={"error": {
            "code": "NOT_FOUND", "message": "no such thing",
            "details": {"id": "x"}}})))
    emit("r9_request_view", request_case("POST", "/internal/v1/things",
                                         FakeResponse(200, payload={"ok": True})))
    emit("r10_503_structured", json_case("/internal/v1/things", FakeResponse(
        503, content=b"{}", payload={"error": {
            "code": "UPSTREAM_UNAVAILABLE", "message": "down",
            "retryable": True}})))

    # ---------------------------------------------------------- catalog
    emit("c1_data_list", catalog_case("/api/v1/models", FakeResponse(
        200, payload={"data": [{"id": "a"}, {"id": "b"}]})))
    emit("c2_data_truthy_filter", catalog_case("/api/v1/models", FakeResponse(
        200, payload={"data": [{"id": ""}, {"id": 0}, {"id": 5},
                               {"id": "x"}, {"no_id": True}, "str", None]})))
    emit("c3_models_list", catalog_case("/api/v1/models", FakeResponse(
        200, payload={"models": [{"name": "m", "x": 1}]})))
    emit("c4_plain_list", catalog_case("/api/v1/models", FakeResponse(
        200, payload=[{"name": "m"}])))
    emit("c5_unexpected", catalog_case("/api/v1/models", FakeResponse(
        200, payload={"object": "list"})))
    emit("c6_null", catalog_case("/api/v1/models", FakeResponse(
        204, content=b"", payload=None)))
    emit("c7_custom_catalog_path", catalog_case("/api/v1/models", FakeResponse(
        200, payload={"data": [{"id": "a"}]}),
        client=ModelClient("http://model:8111///", catalog_path="/custom/models/")))

    # ---------------------------------------------------------- tools
    emit("t1_list_tools", tools_list_case(FakeResponse(
        200, payload={"tools": [{"name": "echo"}, {"name": "run"}]})))
    emit("t2_list_plain", tools_list_case(FakeResponse(
        200, payload=[{"name": "echo"}])))
    emit("t3_list_unexpected", tools_list_case(FakeResponse(
        200, payload={"object": "list"})))
    emit("t4_execute_200", execute_case(FakeResponse(200, payload={
        "call_id": "call_probe", "status": "succeeded", "result": {"echo": "hi"}}),
        []))
    emit("t5_execute_202_poll", execute_case(FakeResponse(202, payload={
        "call_id": "call_srv"}), [
        FakeResponse(200, payload={"status": "running"}),
        FakeResponse(200, payload={"status": "succeeded", "result": {"n": 1}})]))
    emit("t6_execute_202_fallback_id", execute_case(FakeResponse(202, payload={}), [
        FakeResponse(200, payload={"status": "queued"}),
        FakeResponse(200, payload={"status": "cancelled"})]))
    emit("t7_execute_400", execute_case(FakeResponse(
        400, payload={"error": {"code": "VALIDATION_FAILED", "message": "bad args"}}), []))
    emit("t8_execute_non_json", execute_case(FakeResponse(
        200, decode_error=json.JSONDecodeError("Expecting value", "", 0)), []))
    emit("t9_wait_done_immediately", wait_case([FakeResponse(
        200, payload={"status": "failed", "error": {"code": "INTERNAL"}})]))
    emit("t10_wait_deadline", wait_case([
        FakeResponse(200, payload={"status": "running"})] * 3,
        deadline_at="2026-01-02T03:04:04.000Z"))
    emit("t11_wait_unknown_status", wait_case([FakeResponse(
        200, payload={"no_status": 1})]))
    emit("t12_cancel_ok", cancel_case(FakeResponse(200, payload={"cancelled": True})))
    emit("t13_cancel_swallow_run_error", cancel_case(FakeResponse(
        404, payload={"error": {"code": "NOT_FOUND", "message": "no such call"}})))
    emit("t14_cancel_swallow_transport", cancel_case(
        httpx.ConnectError("refused")))
    emit("t15_approval", approval_case(FakeResponse(200, payload={
        "approval_id": "ap_probe", "status": "approved",
        "approved_by": "usr_boss", "approved_at": "2026-01-02T03:04:00.000Z",
        "expires_at": "2026-01-02T04:00:00.000Z"})))
    emit("t16_get_call", json_case(
        "/internal/v1/tool-calls/call_probe", FakeResponse(
            200, payload={"call_id": "call_probe", "status": "succeeded"})))
    # The wait_call poll gate: remaining_seconds(...) is not None and <= 0.1
    # (both are the owner's own expressions; the seconds MATH is runbudget's).
    gate_deadlines = [
        "2026-01-02T03:04:04.000Z", "2026-01-02T03:04:05.073Z",
        "2026-01-02T03:04:05.123Z", "2026-01-02T03:04:05.223Z",
        "2026-01-02T03:04:05.224Z", "bogus", "",
    ]
    emit("gate_sweep", [
        {"deadline": dl,
         "fires": clients.remaining_seconds(dl) is not None
                  and clients.remaining_seconds(dl) <= 0.1}
        for dl in gate_deadlines
    ])

    # ---------------------------------------------------------- memory
    emit("m1_stats_path", memory_case(FakeResponse(200, payload={"memories": 42}),
                                      stats_path="/internal/v1/memory-stats"))
    emit("m2_stats_float", memory_case(FakeResponse(200, payload={"memories": 42.0}),
                                       stats_path="/internal/v1/memory-stats"))
    emit("m3_stats_shape", memory_case(FakeResponse(200, payload={"count": 42}),
                                       stats_path="/internal/v1/memory-stats"))
    emit("m4_profiles_first_total", memory_case(FakeResponse(200, payload={
        "profiles": [{"profile_id": "p1", "migration": {"total": 7}},
                     {"profile_id": "p2", "migration": {"total": 9}}]})))
    emit("m5_profiles_skip_non_int", memory_case(FakeResponse(200, payload={
        "profiles": [{"migration": {"total": 7.5}}, {"migration": {"total": 3}},
                     "str", {"migration": "no"}]})))
    emit("m6_profiles_empty", memory_case(FakeResponse(200, payload={"profiles": []})))
    emit("m7_profiles_shape", memory_case(FakeResponse(200, payload={"profiles": {}})))
    emit("m8_profiles_not_dict", memory_case(FakeResponse(200, payload=[1])))
    emit("m9_search_passthrough", search_case(FakeResponse(
        200, payload={"memories": [{"id": "mem_1"}]}),
        {"query": "hello", "limit": 5}))

    # ---------------------------------------------------------- model bodies
    msgs = [{"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": None,
             "reasoning_content": "internal only",
             "tool_calls": [{"id": "c1", "name": "echo",
                             "arguments_json": '{"a": 1}'},
                            {"function": {"name": "run", "arguments": '{"b": 2}'}},
                            {"id": "", "name": "", "arguments_json": None}]},
            {"role": "tool", "tool_call_id": "c1", "name": "echo",
             "content": "done"}]
    tools = [{"type": "function",
              "function": {"name": "echo", "description": "d",
                           "parameters": {"type": "object"}}},
             {"name": "run", "description": "r",
              "input_schema": {"type": "object", "properties": {}}},
             {"name": "bare"}]

    b1 = generate_case("contract", provider(), messages=msgs, tools=tools,
                       temperature=0.3, max_output_tokens=512)
    emit("b1_contract_body", b1["request"])
    emit_text("o1_contract_body", b1["request"]["json"])
    b2 = generate_case("contract", provider(reasoning_effort=None),
                       messages=[{"role": "user"}], tools=[], temperature=0.0)
    emit("b2_contract_body_minimal", b2["request"])
    emit_text("o2_contract_body_minimal", b2["request"]["json"])
    b3 = generate_case("contract", provider(), messages=[], tools=[],
                       temperature=None)
    emit("b3_contract_body_no_temperature", b3["request"])
    emit_text("o3_contract_body_no_temperature", b3["request"]["json"])
    b4 = generate_case("m1", provider(), messages=msgs, tools=tools,
                       temperature=0.7)
    emit("b4_m1_body", b4["request"])
    emit_text("o4_m1_body", b4["request"]["json"])
    b5 = generate_case("m1", provider(model="", reasoning_effort=""),
                       messages=[{"role": "user", "content": "hi"}], tools=[],
                       temperature=0.3)
    emit("b5_m1_body_no_model", b5["request"])
    emit_text("o5_m1_body_no_model", b5["request"]["json"])
    b6 = generate_case("m1", provider(), messages=[], tools=[], temperature=None)
    emit("b6_m1_body_null_temperature", b6["request"])
    emit_text("o6_m1_body_null_temperature", b6["request"]["json"])
    reset([FakeStreamResponse(200, lines=['data: {"type": "model.completed"}', ""])])
    b7 = stream_case(lambda: ModelClient(
        BASE, generate_path="/internal/v1/model:generate").stream_with_failover(
        [provider()], [{"role": "user", "content": "hi"}], [],
        temperature=0.3, headers={}, attempt=1, deadline_at=None,
        request_id="req_probe", run_id="run_probe"))
    b7["requests"] = FakeAsyncClient.calls
    emit("b7_default_deadline", b7)
    emit_text("o7_default_deadline_body", b7["requests"][0]["json"])
    emit("b8_openai_messages", openai_messages_case(msgs))
    emit("b9_openai_messages_missing_role", openai_messages_case(
        [{"content": "x"}]))
    emit("b10_openai_messages_not_dict", openai_messages_case(["x"]))
    emit("b11_openai_tools", openai_tools_case(tools))
    emit("b12_openai_tools_missing_name", openai_tools_case([{"type": "function"}]))
    emit("b13_openai_messages_falsy_content", openai_messages_case([
        {"role": "user", "content": 0}, {"role": "user", "content": []},
        {"role": "user", "content": {"a": 1}}]))

    # ---------------------------------------------------------- stream frames
    contract_lines = [
        "event: model.output.delta",
        'data: {"type": "model.output.delta", "content_delta": "Hel", '
        '"reasoning_content_delta": "think"}',
        "",
        "event: model.started",
        'data: {"type": "model.started"}',
        "",
        "event: model.tool_call.delta",
        'data: {"type": "model.tool_call.delta", "index": 0, "id": "c1", '
        '"name": "echo", "arguments_delta": "{\\"a\\":"}',
        "",
        'data: {"type": "model.tool_call.delta", "index": 0, "arguments_delta": "1}"}',
        "",
        'data: {"type": "model.usage", "usage": {"prompt_tokens": 3, '
        '"completion_tokens": 2}}',
        "",
        'data: {"type": "model.completed", "finish_reason": "stop"}',
        "",
        'data: {"type": "model.completed"}',
        "",
        'data: {"type": "model.unknown.additive", "x": 1}',
        "",
    ]
    s1 = generate_case("contract", provider(),
                       messages=[{"role": "user", "content": "hi"}],
                       tools=[], lines=contract_lines)
    emit("s1_contract_stream", s1)
    emit_text("o_s1_contract_events", s1["events"])

    m1_lines = [
        'data: {"type": "role", "role": "assistant"}', "",
        "event: message",
        'data: {"type": "delta", "text": "Hel"}', "",
        'data: {"type": "delta", "text": "lo"}', "",
        "event: message",
        'data: {"type": "finish", "reason": "stop"}', "",
    ]
    emit("s2_m1_stream", generate_case(
        "m1", provider(), messages=[{"role": "user", "content": "hi"}], tools=[],
        lines=m1_lines))

    emit("s3_m1_error_event", generate_case(
        "m1", provider(), messages=[], tools=[], lines=[
            "event: error",
            'data: {"message": "upstream blew up", "status_code": 503}', ""]))
    emit("s4_m1_error_type", generate_case(
        "m1", provider(), messages=[], tools=[], lines=[
            'data: {"type": "error", "message": "", "status_code": "500"}', ""]))
    emit("s5_m1_malformed", generate_case(
        "m1", provider(), messages=[], tools=[], lines=[
            'data: {"type":', 'data: 1', ""]))
    emit("s6_m1_non_object_frame", generate_case(
        "m1", provider(), messages=[], tools=[], lines=['data: [1, 2]', ""]))
    emit("s7_m1_trailing_frame_dropped", generate_case(
        "m1", provider(), messages=[], tools=[], lines=[
            'data: {"type": "delta", "text": "x"}']))
    emit("s8_m1_empty_data_resets_kind", generate_case(
        "m1", provider(), messages=[], tools=[], lines=[
            "event: error", "", 'data: {"type": "delta", "text": "ok"}', ""]))
    emit("s9_m1_prefixed_lines", generate_case(
        "m1", provider(), messages=[], tools=[], lines=[
            "  data: ignored", "event:deltas", "data:   {\"type\": \"delta\", "
            "\"text\": \"sp\"}", "  "] ))
    emit("s10_status_error", generate_status_case(500))
    emit("s11_status_error_404", generate_status_case(404))
    emit("s12_transport_timeout", generate_transport_case(
        httpx.ReadTimeout("slow")))
    emit("s13_transport_connect", generate_transport_case(
        httpx.ConnectError("refused")))
    emit("s14_mid_stream_timeout", generate_case(
        "m1", provider(), messages=[], tools=[], lines=[
            'data: {"type": "delta", "text": "par"}', "",
            httpx.ReadTimeout("slow")]))
    emit("s15_status_204_empty", generate_status_case(204))

    # ------------------------------------------------ contract normalizer
    def normalize_emit(name, event):
        result = normalize_case(event)
        emit(name, result)
        if "events" in result:
            emit_text("o_" + name, result["events"])

    normalize_emit("n1_output_delta_both",
                   {"type": "model.output.delta", "content_delta": "a",
                    "reasoning_content_delta": "r"})
    normalize_emit("n2_output_delta_content_only",
                   {"type": "model.output.delta", "content_delta": "a"})
    normalize_emit("n3_output_delta_empty",
                   {"type": "model.output.delta", "content_delta": "",
                    "reasoning_content_delta": ""})
    normalize_emit("n4_tool_call_both",
                   {"type": "model.tool_call.delta", "index": 2, "id": "c2",
                    "name": "echo", "arguments_delta": "{"})
    normalize_emit("n5_tool_call_id_only",
                   {"type": "model.tool_call.delta", "id": "c3"})
    normalize_emit("n6_tool_call_name_none",
                   {"type": "model.tool_call.delta", "name": None, "index": 0})
    normalize_emit("n7_tool_call_string_index",
                   {"type": "model.tool_call.delta", "index": "3", "name": "n"})
    normalize_emit("n8_tool_call_float_index",
                   {"type": "model.tool_call.delta", "index": 3.9, "name": "n"})
    normalize_emit("n9_tool_call_bad_index",
                   {"type": "model.tool_call.delta", "index": None, "name": "n"})
    normalize_emit("n10_usage_missing", {"type": "model.usage"})
    normalize_emit("n11_usage_null", {"type": "model.usage", "usage": None})
    normalize_emit("n12_completed_default", {"type": "model.completed"})
    normalize_emit("n13_completed_empty_reason",
                   {"type": "model.completed", "finish_reason": ""})
    normalize_emit("n14_failed", {"type": "model.failed", "error": {
        "message": "provider exploded", "status_code": 503}})
    normalize_emit("n15_failed_no_error", {"type": "model.failed"})
    normalize_emit("n16_unknown", {"type": "model.started"})
    normalize_emit("n17_no_type", {"content_delta": "x"})

    # ---------------------------------------------------------- failover
    def failover_emit(name, result):
        emit(name, result)
        if result.get("events"):
            emit_text("o_" + name, result["events"])

    for code in (408, 409, 425, 429, 500, 502, 503, 504, 400, 401, 404, 422,
                 501, 505):
        failover_emit(f"f{code}_failover_sweep", failover_status(code))
    failover_emit("f_content_then_error", failover_case(
        [provider(provider_id="prov_a", model="model-a"),
         provider(provider_id="prov_b", model="model-b")],
        [FakeStreamResponse(200, lines=[
            'data: {"type": "delta", "text": "partial"}', "",
            httpx.ReadTimeout("slow")]),
         FakeStreamResponse(200, lines=['data: {"type": "delta", "text": "ok"}', ""])]))
    failover_emit("f_last_candidate", failover_case(
        [provider(provider_id="prov_only", model="model-only")],
        [FakeStreamResponse(503, content=b"nope")]))
    failover_emit("f_empty_candidates", failover_case([], []))
    failover_emit("f_three_candidates", failover_case(
        [provider(provider_id="prov_a", model="model-a"),
         provider(provider_id="prov_b", model="model-b"),
         provider(provider_id="prov_c", model="model-c")],
        [FakeStreamResponse(500, content=b"a"),
         FakeStreamResponse(503, content=b"b"),
         FakeStreamResponse(200, lines=['data: {"type": "delta", "text": "c"}', ""])]))
    f_c = generate_case(
        "contract", provider(), messages=[], tools=[], lines=[
            'data: {"type": "model.completed"}', ""])
    emit("f_contract_success", f_c)
    emit_text("o_f_contract_success_events", f_c["events"])


if __name__ == "__main__":
    main()