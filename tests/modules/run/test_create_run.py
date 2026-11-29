"""Run creation, worker lifecycle, budget enforcement and contract envelopes."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.modules.run.support import (
    CHILD,
    PARENT,
    REQ,
    RUN,
    SESSION,
    USR,
    WS,
    acall,
    ctx_headers,
    create_headers,
    fake_memory,
    fake_model,
    fake_tools,
    make_app,
    make_config,
    parse_sse,
    valid_run_spec,
    wait_state,
)
from tests.modules.run.test_dto import validator


class RunTestBase(unittest.IsolatedAsyncioTestCase):
    model_rounds = None

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.model = fake_model(rounds=self.model_rounds)
        self.tools = fake_tools()
        self.memory = fake_memory()
        self.config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            cancel_grace_sec=0.3, approval_poll_sec=0.02,
        )
        self.app = make_app(self.config)

    async def asyncTearDown(self):
        await self.app.state.run_service.aclose()
        self._tmp.cleanup()

    async def create(self, spec=None, headers=None, **overrides):
        spec = spec if spec is not None else valid_run_spec(**overrides)
        headers = headers if headers is not None else create_headers(spec)
        return await acall(self.app, "POST", "/internal/v1/runs", json=spec, headers=headers)

    async def events(self, run_id=RUN, headers=None, params=None):
        response = await acall(self.app, "GET", f"/internal/v1/runs/{run_id}/events",
                               headers=headers or ctx_headers(), params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return parse_sse(response.text)


class CreationTests(RunTestBase):
    async def test_create_returns_202_with_events_url(self):
        response = await self.create()
        self.assertEqual(response.status_code, 202)
        body = response.json()
        self.assertEqual(body["run_id"], RUN)
        self.assertEqual(body["events_url"], f"/api/v1/runs/{RUN}/events")
        self.assertEqual(response.headers["x-request-id"], REQ)

    async def test_full_lifecycle_snapshot_and_events(self):
        await self.create()
        snapshot = await wait_state(self.app, RUN, ("succeeded",))
        self.assertEqual(snapshot["output"]["content"], "你好")
        self.assertEqual(snapshot["state"], "succeeded")
        self.assertEqual(snapshot["steps"], 1)
        self.assertEqual(snapshot["attempt"], 1)
        self.assertEqual(snapshot["usage"]["input_tokens"], 8)
        self.assertEqual(snapshot["usage"]["output_tokens"], 3)
        self.assertIsNone(snapshot["error"])
        self.assertIsNotNone(snapshot["started_at"])
        self.assertIsNotNone(snapshot["finished_at"])
        self.assertEqual(snapshot["feature_flags"], {"reasoning.raw_internal": False})
        validator("run-result.schema.json").validate(snapshot)
        events = await self.events()
        kinds = [e["event"] for e in events]
        self.assertEqual(kinds, ["run.queued", "run.started", "run.output.delta",
                                 "run.message.completed", "run.succeeded"])
        for event in events:
            self.assertIsNotNone(event["id"])
            envelope = event["data"]
            validator("run-event.schema.json").validate(envelope)
            self.assertEqual(envelope["schema_version"], 1)
            self.assertEqual(envelope["producer"], "run")
            self.assertEqual(envelope["workspace_id"], WS)
            self.assertEqual(envelope["principal_id"], USR)
            self.assertEqual(envelope["request_id"], REQ)
        seqs = [e["data"]["seq"] for e in events]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
        terminal = events[-1]["data"]["payload"]
        self.assertEqual(terminal["state"], "succeeded")
        self.assertEqual(terminal["last_seq"], seqs[-1])
        self.assertEqual(snapshot["last_seq"], seqs[-1])

    async def test_snapshot_validates_frozen_schema_while_running(self):
        await self.create()
        response = await acall(self.app, "GET", f"/internal/v1/runs/{RUN}", headers=ctx_headers())
        self.assertEqual(response.status_code, 200)
        validator("run-result.schema.json").validate(response.json())

    async def test_unknown_field_rejected_400(self):
        response = await self.create(spec=valid_run_spec(surprise=True))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "VALIDATION_FAILED")

    async def test_invalid_ids_rejected_400(self):
        for field, bad in (("run_id", "run_123"), ("request_id", "req_bad"),
                           ("workspace_id", "ws_bad"), ("session_id", "session_1")):
            spec = valid_run_spec(**{field: bad})
            response = await self.create(spec=spec, headers=create_headers(spec))
            self.assertEqual(response.status_code, 400, f"{field}={bad}")

    async def test_budget_range_rejected_400(self):
        spec = valid_run_spec()
        spec["budget"]["max_steps"] = 0
        response = await self.create(spec=spec)
        self.assertEqual(response.status_code, 400)

    async def test_spec_version_rejected_400(self):
        response = await self.create(spec=valid_run_spec(spec_version="2.0"))
        self.assertEqual(response.status_code, 400)

    async def test_missing_idempotency_key_400(self):
        spec = valid_run_spec()
        headers = create_headers(spec)
        del headers["Idempotency-Key"]
        response = await self.create(spec=spec, headers=headers)
        self.assertEqual(response.status_code, 400)

    async def test_key_header_must_equal_body_400(self):
        spec = valid_run_spec()
        headers = create_headers(spec)
        headers["Idempotency-Key"] = "different-key-0001"
        response = await self.create(spec=spec, headers=headers)
        self.assertEqual(response.status_code, 400)

    async def test_spoofed_principal_body_400(self):
        spec = valid_run_spec()
        spec["principal"]["principal_id"] = "usr_019b0000-0000-7000-8000-000000000099"
        response = await self.create(spec=spec)
        self.assertEqual(response.status_code, 400)
        self.assertIn("principal", response.json()["error"]["message"])

    async def test_spoofed_workspace_header_403(self):
        headers = ctx_headers(**{"X-Workspace-ID": "ws_019b0000-0000-7000-8000-0000000000ff"})
        response = await self.create(headers=headers)
        self.assertEqual(response.status_code, 403)

    async def test_spoofed_workspace_body_400(self):
        spec = valid_run_spec(workspace_id="ws_019b0000-0000-7000-8000-0000000000ff")
        response = await self.create(spec=spec)
        self.assertEqual(response.status_code, 400)

    async def test_remote_client_403(self):
        response = await acall(self.app, "POST", "/internal/v1/runs", json=valid_run_spec(),
                               headers=create_headers(valid_run_spec()), client=("203.0.113.7", 40002))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "FORBIDDEN")

    async def test_invalid_request_id_400_not_silently_swapped(self):
        headers = ctx_headers(**{"X-Request-ID": "req_not-a-uuid"})
        response = await self.create(headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "VALIDATION_FAILED")

    async def test_request_id_propagates_to_events(self):
        rid = "req_019b0000-0000-7000-8000-0000000000aa"
        spec = valid_run_spec(request_id=rid)
        headers = create_headers(spec, **{"X-Request-ID": rid})
        response = await self.create(spec=spec, headers=headers)
        self.assertEqual(response.headers["x-request-id"], rid)
        await wait_state(self.app, RUN, ("succeeded",))
        events = await self.events(headers=ctx_headers(**{"X-Request-ID": rid}))
        for event in events:
            self.assertEqual(event["data"]["request_id"], rid)

    async def test_missing_scope_403(self):
        headers = ctx_headers(**{"X-Scopes": "run:read"})
        response = await self.create(headers=headers)
        self.assertEqual(response.status_code, 403)

    async def test_root_with_parent_run_id_400(self):
        spec = valid_run_spec(parent_run_id=PARENT)
        response = await self.create(spec=spec, headers=create_headers(spec))
        self.assertEqual(response.status_code, 400)

    async def test_duplicate_run_id_different_key_409(self):
        await self.create()
        spec = valid_run_spec(idempotency_key="another-key-0002")
        response = await self.create(spec=spec, headers=create_headers(spec))
        self.assertEqual(response.status_code, 409)

    async def test_run_not_found_404(self):
        response = await acall(self.app, "GET", f"/internal/v1/runs/{CHILD}", headers=ctx_headers())
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "NOT_FOUND")

    async def test_session_user_turn_persisted(self):
        await self.create()
        await wait_state(self.app, RUN, ("succeeded",))
        response = await acall(self.app, "GET", f"/internal/v1/sessions/{SESSION}/messages",
                               headers=ctx_headers())
        messages = response.json()
        self.assertEqual(messages[0]["role"], "user")
        self.assertEqual(messages[0]["content"], "用中文问候我")
        self.assertEqual(messages[-1]["role"], "assistant")
        self.assertEqual(messages[-1]["content"], "你好")


class ToolLoopTests(RunTestBase):
    model_rounds = [
        [
            {"type": "tool_call_start", "index": 0, "id": "call_upstream_1", "name": "read_file"},
            {"type": "tool_call_delta", "index": 0, "arguments": '{"path": "hello.txt"}'},
            {"type": "finish", "reason": "tool_calls"},
        ],
        [
            {"type": "delta", "text": "文件内容是 hello"},
            {"type": "usage", "usage": {"prompt_tokens": 20, "completion_tokens": 6}},
            {"type": "finish", "reason": "stop"},
        ],
    ]

    async def test_tool_call_result_lifecycle(self):
        await self.create()
        snapshot = await wait_state(self.app, RUN, ("succeeded",))
        self.assertEqual(snapshot["tool_calls"], 1)
        self.assertEqual(snapshot["steps"], 2)
        self.assertEqual(snapshot["output"]["content"], "文件内容是 hello")
        events = await self.events()
        kinds = [e["event"] for e in events]
        self.assertIn("run.tool.call", kinds)
        self.assertIn("run.tool.result", kinds)
        call_event = next(e["data"] for e in events if e["event"] == "run.tool.call")
        result_event = next(e["data"] for e in events if e["event"] == "run.tool.result")
        validator("run-event.schema.json").validate(call_event)
        validator("run-event.schema.json").validate(result_event)
        self.assertRegex(call_event["payload"]["call_id"], r"^call_[0-9a-f-]{36}$")
        self.assertEqual(call_event["payload"]["call_id"], result_event["payload"]["call_id"])
        self.assertEqual(call_event["payload"]["arguments"], {"path": "hello.txt"})
        self.assertEqual(result_event["payload"]["status"], "succeeded")
        validator("tool-result.schema.json").validate(result_event["payload"]["result"])
        # Stable idempotency key run_id:call_id reached the tools owner.
        execute = self.tools.requests_to("POST", "/internal/v1/tools:execute")[0]
        body = json.loads(execute["body"])
        self.assertEqual(body["idempotency_key"], f"{RUN}:{body['call_id']}")
        self.assertEqual(body["run_id"], RUN)
        self.assertEqual(execute["headers"]["x-run-id"], RUN)
        self.assertEqual(execute["headers"]["x-workspace-id"], WS)
        self.assertEqual(execute["headers"]["x-principal-id"], USR)
        # The tool result was persisted as a session tool message.
        messages = (await acall(self.app, "GET", f"/internal/v1/sessions/{SESSION}/messages",
                                headers=ctx_headers())).json()
        self.assertTrue(any(m["role"] == "tool" for m in messages))

    async def test_disallowed_tool_never_executed(self):
        self.model = fake_model(rounds=[
            [
                {"type": "tool_call_start", "index": 0, "id": "call_x", "name": "run_shell"},
                {"type": "tool_call_delta", "index": 0, "arguments": '{"command": "rm -rf /"}'},
                {"type": "finish", "reason": "tool_calls"},
            ],
            [{"type": "delta", "text": "抱歉，我不能执行该工具"}, {"type": "finish", "reason": "stop"}],
        ])
        self.app = make_app(make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
        ))
        await self.create()
        snapshot = await wait_state(self.app, RUN, ("succeeded",))
        self.assertEqual(snapshot["tool_calls"], 1)
        self.assertEqual(self.tools.requests_to("POST", "/internal/v1/tools:execute"), [])
        events = await self.events()
        result_event = next(e["data"] for e in events if e["event"] == "run.tool.result")
        self.assertEqual(result_event["payload"]["status"], "failed")
        self.assertEqual(result_event["payload"]["result"]["error"]["code"], "FORBIDDEN")

    async def test_max_tool_calls_budget_fails_run(self):
        spec = valid_run_spec()
        spec["budget"]["max_tool_calls"] = 0
        await self.create(spec=spec)
        snapshot = await wait_state(self.app, RUN, ("failed",))
        self.assertEqual(snapshot["error"]["code"], "BUDGET_EXCEEDED")
        self.assertEqual(self.tools.requests_to("POST", "/internal/v1/tools:execute"), [])

    async def test_max_steps_budget_fails_run(self):
        self.model = fake_model(rounds=[[
            {"type": "tool_call_start", "index": 0, "id": "call_x", "name": "read_file"},
            {"type": "tool_call_delta", "index": 0, "arguments": "{}"},
            {"type": "finish", "reason": "tool_calls"},
        ]])
        self.app = make_app(make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
        ))
        spec = valid_run_spec()
        spec["budget"]["max_steps"] = 1
        await self.create(spec=spec)
        snapshot = await wait_state(self.app, RUN, ("failed",))
        self.assertEqual(snapshot["error"]["code"], "BUDGET_EXCEEDED")
        validator("run-result.schema.json").validate(snapshot)


class BudgetAndFailureTests(RunTestBase):
    async def test_input_tokens_budget_fails_before_model_call(self):
        spec = valid_run_spec()
        spec["budget"]["max_input_tokens"] = 1
        await self.create(spec=spec)
        snapshot = await wait_state(self.app, RUN, ("failed",))
        self.assertEqual(snapshot["error"]["code"], "BUDGET_EXCEEDED")
        self.assertEqual(self.model.requests_to("POST", "/api/v1/chat/stream"), [])

    async def test_output_tokens_budget_fails_run(self):
        self.model = fake_model(rounds=[[
            {"type": "delta", "text": "这是一段远远超过一个 token 预算的很长很长的回答内容"},
            {"type": "finish", "reason": "stop"},
        ]])
        self.app = make_app(make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
        ))
        spec = valid_run_spec()
        spec["budget"]["max_output_tokens"] = 1
        await self.create(spec=spec)
        snapshot = await wait_state(self.app, RUN, ("failed",))
        self.assertEqual(snapshot["error"]["code"], "BUDGET_EXCEEDED")

    async def test_past_deadline_fails_run(self):
        spec = valid_run_spec()
        spec["budget"]["deadline_at"] = "2020-01-01T00:00:00Z"
        await self.create(spec=spec)
        snapshot = await wait_state(self.app, RUN, ("failed",))
        self.assertEqual(snapshot["error"]["code"], "BUDGET_EXCEEDED")

    async def test_model_failure_is_structured_no_body_leak(self):
        async def failing(record):
            return {"status": 502, "body": b"upstream secret detail /home/user/key.pem"}

        self.model.handler(failing)
        await self.create()
        snapshot = await wait_state(self.app, RUN, ("failed",))
        self.assertIsNotNone(snapshot["error"])
        self.assertNotIn("secret", json.dumps(snapshot["error"]))
        self.assertNotIn("/home/", json.dumps(snapshot["error"]))
        events = await self.events()
        self.assertEqual(events[-1]["event"], "run.failed")
        validator("run-event.schema.json").validate(events[-1]["data"])

    async def test_reasoning_stripped_by_default(self):
        self.model = fake_model(rounds=[[
            {"type": "reasoning", "text": "内部推理：应当用中文"},
            {"type": "delta", "text": "你好"},
            {"type": "finish", "reason": "stop"},
        ]])
        self.app = make_app(make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
        ))
        await self.create()
        snapshot = await wait_state(self.app, RUN, ("succeeded",))
        self.assertNotIn("reasoning_content", snapshot["output"])
        events = await self.events()
        deltas = [e["data"]["payload"] for e in events if e["event"] == "run.output.delta"]
        self.assertTrue(all(d["reasoning_content_delta"] == "" for d in deltas))
        # reasoning is still persisted internally for audit
        row = self.app.state.run_service.repository.get_run(RUN)
        self.assertEqual(row["output_reasoning"], "内部推理：应当用中文")

    async def test_reasoning_exposed_with_flag_and_scope(self):
        self.model = fake_model(rounds=[[
            {"type": "reasoning", "text": "内部推理"},
            {"type": "delta", "text": "你好"},
            {"type": "finish", "reason": "stop"},
        ]])
        config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            feature_flags={"reasoning.raw_internal": True},
        )
        self.app = make_app(config)
        await self.create()
        await wait_state(self.app, RUN, ("succeeded",))
        headers = ctx_headers(**{"X-Scopes": "run:write,run:read,reasoning:read"})
        response = await acall(self.app, "GET", f"/internal/v1/runs/{RUN}", headers=headers)
        self.assertEqual(response.json()["output"]["reasoning_content"], "内部推理")
        events = await self.events(headers=headers)
        deltas = [e["data"]["payload"] for e in events if e["event"] == "run.output.delta"]
        self.assertTrue(any(d["reasoning_content_delta"] == "内部推理" for d in deltas))

    async def test_reasoning_flag_without_scope_still_stripped(self):
        self.model = fake_model(rounds=[[
            {"type": "reasoning", "text": "内部推理"},
            {"type": "delta", "text": "你好"},
            {"type": "finish", "reason": "stop"},
        ]])
        config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            feature_flags={"reasoning.raw_internal": True},
        )
        self.app = make_app(config)
        await self.create()
        snapshot = await wait_state(self.app, RUN, ("succeeded",))
        self.assertNotIn("reasoning_content", snapshot["output"])


class ContractModelSurfaceTests(RunTestBase):
    async def test_contract_generate_path_normalizes_events(self):
        model = fake_model(contract=True, rounds=[[
            {"type": "reasoning", "text": "推理"},
            {"type": "delta", "text": "你好"},
            {"type": "usage", "usage": {"input_tokens": 5, "output_tokens": 2, "reasoning_tokens": 3}},
            {"type": "finish", "reason": "stop"},
        ]])
        config = make_config(
            self.tmp, model_url=model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            model_generate_path="/internal/v1/model:generate", model_catalog_path="/internal/v1/models",
        )
        self.app = make_app(config)
        await self.create()
        snapshot = await wait_state(self.app, RUN, ("succeeded",))
        self.assertEqual(snapshot["output"]["content"], "你好")
        self.assertEqual(snapshot["usage"]["input_tokens"], 5)
        self.assertEqual(snapshot["usage"]["reasoning_tokens"], 3)
        generate = model.requests_to("POST", "/internal/v1/model:generate")[0]
        body = json.loads(generate["body"])
        self.assertTrue(body["stream"])
        self.assertEqual(body["reasoning_content_policy"], "preserve_internal")
        self.assertEqual(body["model"]["name"], "fake-chat")
        self.assertIsNone(body["model"]["secret_ref"])
        self.assertEqual(body["run_id"], RUN)
        self.assertEqual(body["attempt"], 1)
