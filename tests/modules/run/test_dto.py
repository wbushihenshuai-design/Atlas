"""Contract DTO mirrors vs the frozen JSON Schemas (contracts/schemas/*.json).

Every DTO is exercised against the authoritative schema with full $ref
resolution (jsonschema Draft 2020-12 + referencing registry), plus negative
cases for extra=forbid, ID patterns, budget ranges and RFC 3339 UTC.
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

import jsonschema
from pydantic import ValidationError
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from services.run.dto import (
    BudgetModel,
    CancelBodyModel,
    ErrorModel,
    EventEnvelopeModel,
    HeartbeatPayload,
    ModelGenerateRequestModel,
    OutputDeltaPayload,
    RunResultModel,
    RunSpecModel,
    TerminalPayload,
    ToolCallModel,
    ToolCallPayload,
    ToolResultModel,
    ToolResultPayload,
)

CONTRACTS = Path(__file__).resolve().parents[3] / "contracts"
SCHEMAS = CONTRACTS / "schemas"
FAKES = CONTRACTS / "fakes"


def _registry() -> Registry:
    resources = []
    for path in SCHEMAS.glob("*.json"):
        contents = json.loads(path.read_text(encoding="utf-8"))
        resources.append((contents["$id"], Resource.from_contents(contents, default_specification=DRAFT202012)))
    return Registry().with_resources(resources)


REGISTRY = _registry()


def validator(name: str) -> jsonschema.Draft202012Validator:
    schema = json.loads((SCHEMAS / name).read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema, registry=REGISTRY)


def fake(name: str) -> dict:
    return json.loads((FAKES / name).read_text(encoding="utf-8"))


def envelope_of(kind: str, payload: dict, *, persistence: str = "durable", seq: int = 1) -> dict:
    return {
        "event_id": "evt_019b0000-0000-7000-8000-000000000004",
        "request_id": "req_019b0000-0000-7000-8000-000000000001",
        "workspace_id": "ws_019b0000-0000-7000-8000-000000000002",
        "principal_id": "usr_019b0000-0000-7000-8000-000000000005",
        "run_id": "run_019b0000-0000-7000-8000-000000000003",
        "parent_run_id": None,
        "seq": seq, "type": kind, "schema_version": 1,
        "occurred_at": "2026-11-20T12:00:01Z", "producer": "run",
        "persistence": persistence, "payload": payload,
    }


class FrozenSchemaRoundTripTests(unittest.TestCase):
    def test_run_spec_fake_validates_and_mirrors(self):
        data = fake("run-spec.json")
        validator("run-spec.schema.json").validate(data)
        model = RunSpecModel.model_validate(data)
        wire = model.model_dump(exclude_none=True)
        wire["parent_run_id"] = model.parent_run_id  # required, nullable
        validator("run-spec.schema.json").validate(wire)

    def test_run_result_fake_validates_and_mirrors(self):
        data = fake("run-result.json")
        validator("run-result.schema.json").validate(data)
        model = RunResultModel.model_validate(data)
        wire = model.model_dump(exclude_none=True)
        for key in ("parent_run_id", "started_at", "finished_at", "error"):
            wire[key] = getattr(model, key)  # required, nullable
        wire["recovery"]["reason"] = model.recovery.reason
        validator("run-result.schema.json").validate(wire)

    def test_event_fake_validates_and_mirrors(self):
        data = fake("event.json")
        validator("event-envelope.schema.json").validate(data)
        validator("run-event.schema.json").validate(data)
        model = EventEnvelopeModel.model_validate(data)
        wire = model.model_dump(exclude_none=True)
        wire["run_id"] = model.run_id
        wire["parent_run_id"] = model.parent_run_id
        validator("event-envelope.schema.json").validate(wire)

    def test_tool_call_fake_validates_and_mirrors(self):
        data = fake("tool-call.json")
        validator("tool-call.schema.json").validate(data)
        model = ToolCallModel.model_validate(data)
        validator("tool-call.schema.json").validate(json.loads(model.model_dump_json()))

    def test_tool_result_fake_validates_and_mirrors(self):
        data = fake("tool-result.json")
        validator("tool-result.schema.json").validate(data)
        model = ToolResultModel.model_validate(data)
        validator("tool-result.schema.json").validate(json.loads(model.model_dump_json()))

    def test_model_generate_request_shape(self):
        data = fake("model-gateway.json")
        validator("model-gateway.schema.json").validate(data)
        ModelGenerateRequestModel.model_validate(data)

    def test_error_envelope_shape(self):
        error = {
            "code": "BUDGET_EXCEEDED", "message": "run exceeded max_steps",
            "retryable": False, "request_id": "req_019b0000-0000-7000-8000-000000000001",
            "run_id": "run_019b0000-0000-7000-8000-000000000003",
            "details": {"max_steps": 6},
        }
        schema = json.loads((SCHEMAS / "common.schema.json").read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator(
            {"$ref": "https://contracts.atlas.invalid/schemas/common.schema.json#/$defs/Error"},
            registry=REGISTRY,
        ).validate(error)
        ErrorModel.model_validate(error)
        self.assertIn("$defs", schema)

    def test_run_event_payload_branches(self):
        run_event = validator("run-event.schema.json")
        delta = OutputDeltaPayload(message_id="msg_1", content_delta="你好",
                                   reasoning_content_delta="", attempt=1)
        run_event.validate(envelope_of("run.output.delta", delta.model_dump()))
        terminal = TerminalPayload(state="succeeded", last_seq=3, error=None)
        run_event.validate(envelope_of("run.succeeded", terminal.model_dump(), seq=3))
        call = ToolCallPayload(call_id="call_019b0000-0000-7000-8000-000000000006",
                               name="read_file", arguments={"path": "a.txt"}, attempt=1)
        run_event.validate(envelope_of("run.tool.call", call.model_dump()))
        result = ToolResultModel.model_validate(fake("tool-result.json"))
        payload = ToolResultPayload(call_id=result.call_id, name="read_file",
                                    status=result.status, result=json.loads(result.model_dump_json()))
        run_event.validate(envelope_of("run.tool.result", payload.model_dump()))
        heartbeat = HeartbeatPayload(last_committed_seq=2, server_time="2026-11-20T12:00:02Z")
        run_event.validate(envelope_of("stream.heartbeat", heartbeat.model_dump(),
                                       persistence="transient", seq=2))


class StrictValidationTests(unittest.TestCase):
    def test_unknown_field_rejected_everywhere(self):
        spec = fake("run-spec.json")
        spec["surprise"] = True
        with self.assertRaises(ValidationError):
            RunSpecModel.model_validate(spec)
        result = fake("run-result.json")
        result["surprise"] = True
        with self.assertRaises(ValidationError):
            RunResultModel.model_validate(result)
        event = fake("event.json")
        event["surprise"] = True
        with self.assertRaises(ValidationError):
            EventEnvelopeModel.model_validate(event)
        call = fake("tool-call.json")
        call["surprise"] = True
        with self.assertRaises(ValidationError):
            ToolCallModel.model_validate(call)
        with self.assertRaises(ValidationError):
            CancelBodyModel.model_validate({"reason": "x", "surprise": 1})

    def test_id_patterns_enforced(self):
        spec = fake("run-spec.json")
        for field, bad in (
            ("run_id", "run_123"), ("run_id", "run_019B0000-0000-7000-8000-000000000003"),
            ("request_id", "req_zzz"), ("workspace_id", "ws_019b0000-0000-7000-8000-000000000002 "),
            ("session_id", "session_1"),
        ):
            mutated = {**spec, field: bad}
            with self.assertRaises(ValidationError, msg=f"{field}={bad!r}"):
                RunSpecModel.model_validate(mutated)
        # legacy session id is accepted by the frozen pattern
        RunSpecModel.model_validate({**spec, "session_id": "s_aaaaaaaaaaaa"})

    def test_budget_ranges_enforced(self):
        base = fake("run-spec.json")["budget"]
        for field, bad in (("max_elapsed_ms", 999), ("max_elapsed_ms", 3_600_001),
                           ("max_steps", 0), ("max_steps", 101),
                           ("max_tool_calls", -1), ("max_tool_calls", 201),
                           ("max_output_tokens", 0), ("max_input_tokens", 0),
                           ("max_cost_microusd", -1)):
            with self.assertRaises(ValidationError, msg=f"{field}={bad!r}"):
                BudgetModel.model_validate({**base, field: bad})

    def test_spec_version_const(self):
        spec = fake("run-spec.json")
        with self.assertRaises(ValidationError):
            RunSpecModel.model_validate({**spec, "spec_version": "2.0"})

    def test_rfc3339_requires_timezone(self):
        spec = fake("run-spec.json")
        budget = {**spec["budget"], "deadline_at": "2026-11-20T12:10:00"}
        with self.assertRaises(ValidationError):
            RunSpecModel.model_validate({**spec, "budget": budget})

    def test_schema_version_const_one(self):
        event = fake("event.json")
        with self.assertRaises(ValidationError):
            EventEnvelopeModel.model_validate({**event, "schema_version": 2})

    def test_principal_scopes_unique_and_patterned(self):
        spec = fake("run-spec.json")
        principal = {**spec["principal"], "scopes": ["run:write", "run:write"]}
        with self.assertRaises(ValidationError):
            RunSpecModel.model_validate({**spec, "principal": principal})
        principal = {**spec["principal"], "scopes": ["Run:Write"]}
        with self.assertRaises(ValidationError):
            RunSpecModel.model_validate({**spec, "principal": principal})

    def test_allowed_tools_unique_and_patterned(self):
        spec = fake("run-spec.json")
        policy = {"allowed_tools": ["read_file", "read_file"], "approval_policy": "default"}
        with self.assertRaises(ValidationError):
            RunSpecModel.model_validate({**spec, "tool_policy": policy})
        policy = {"allowed_tools": ["ReadFile"], "approval_policy": "default"}
        with self.assertRaises(ValidationError):
            RunSpecModel.model_validate({**spec, "tool_policy": policy})

    def test_messages_min_items(self):
        spec = fake("run-spec.json")
        with self.assertRaises(ValidationError):
            RunSpecModel.model_validate({**spec, "messages": []})

    def test_idempotency_key_bounds(self):
        spec = fake("run-spec.json")
        with self.assertRaises(ValidationError):
            RunSpecModel.model_validate({**spec, "idempotency_key": "short"})
        with self.assertRaises(ValidationError):
            RunSpecModel.model_validate({**spec, "idempotency_key": "bad key with spaces"})
