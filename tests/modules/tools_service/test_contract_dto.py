"""ToolSpec/ToolCall/ToolResult/ArtifactRef/WorkspaceFile frozen-schema conformance."""
from __future__ import annotations

import copy
import json
import re

import pytest

from services.tools.models import ToolCall, ToolError, ToolResult, result_for
from services.tools.registry import ToolRegistry, build_specs
from tests.modules.tools_service.conftest import RUN_ID, USER_ID, WORKSPACE_ID, make_call, user_principal

LEGACY_NAMES = [
    "read_file", "write_file", "edit_file", "list_dir", "make_dir", "delete_path",
    "move_path", "copy_path", "search_files", "run_shell", "run_python", "fetch_url",
    "web_search", "read_document", "system_info", "memory_save", "memory_search",
]
_SNAKE = re.compile(r"^[a-z][a-z0-9_]*$")


def _assert_snake_case(value, path="root"):
    if isinstance(value, dict):
        for key, item in value.items():
            assert _SNAKE.fullmatch(key), f"{path}.{key} is not snake_case"
            _assert_snake_case(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _assert_snake_case(item, f"{path}[{index}]")


def _assert_dto_snake_case(payload):
    # input_schema/output_schema are JSON Schema documents; their keywords
    # (additionalProperties, minLength, ...) follow the JSON Schema spec, not the
    # contract's snake_case rule for DTO field names.
    checked = {key: value for key, value in payload.items()
               if key not in ("input_schema", "output_schema")}
    _assert_snake_case(checked)


def test_all_seventeen_specs_validate_against_frozen_schema(validate_schema):
    specs = build_specs()
    assert [spec.name for spec in specs] == LEGACY_NAMES
    for spec in specs:
        validate_schema(spec.to_dict(), "tool-spec")
        _assert_dto_snake_case(spec.to_dict())


def test_registry_rejects_duplicate_name_and_major():
    specs = build_specs()
    with pytest.raises(ValueError):
        ToolRegistry(specs + [specs[0]])


def test_registry_version_lookup_is_exact():
    registry = ToolRegistry()
    assert registry.get("read_file", "1.0.0").name == "read_file"
    with pytest.raises(ToolError) as caught:
        registry.get("read_file", "1.0.1")
    assert caught.value.code == "NOT_FOUND"
    with pytest.raises(ToolError) as caught:
        registry.get("no_such_tool")
    assert caught.value.code == "NOT_FOUND"


def test_fake_tool_call_round_trips_through_dto(validate_schema, fake_payload):
    fake = fake_payload("tool-call")
    validate_schema(fake, "tool-call")
    call = ToolCall.from_dict(fake)
    assert call.to_dict() == fake
    validate_schema(call.to_dict(), "tool-call")


def test_fake_tool_result_and_artifact_dtos_validate(validate_schema, fake_payload):
    for name in ("tool-result", "artifact-ref", "workspace-file", "tool-spec"):
        validate_schema(fake_payload(name), name)


def test_default_idempotency_key_is_run_colon_call():
    call = make_call("read_file", {"path": "a.txt"})
    assert call.idempotency_key == f"{call.run_id}:{call.call_id}"
    assert re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", call.idempotency_key)


def test_tool_call_rejects_unknown_and_missing_fields(fake_payload):
    fake = fake_payload("tool-call")
    with pytest.raises(ToolError) as caught:
        ToolCall.from_dict({**fake, "extra_field": 1})
    assert caught.value.code == "VALIDATION_FAILED"
    assert "extra_field" in caught.value.details["unknown"]
    missing = {key: value for key, value in fake.items() if key != "attempt"}
    with pytest.raises(ToolError) as caught:
        ToolCall.from_dict(missing)
    assert "attempt" in caught.value.details["missing"]


@pytest.mark.parametrize("field", ["call_id", "request_id", "run_id", "workspace_id"])
def test_tool_call_rejects_non_contract_identifiers(fake_payload, field):
    fake = fake_payload("tool-call")
    fake[field] = "not-a-contract-id"
    with pytest.raises(ToolError) as caught:
        ToolCall.from_dict(fake)
    assert caught.value.code == "VALIDATION_FAILED"


def test_tool_call_rejects_bare_super_token_scope(fake_payload):
    fake = fake_payload("tool-call")
    fake["principal"]["scopes"] = ["*"]
    with pytest.raises(ToolError) as caught:
        ToolCall.from_dict(fake)
    assert caught.value.code == "VALIDATION_FAILED"


@pytest.mark.parametrize("principal", [
    {"principal_id": USER_ID, "kind": "user"},
    {"principal_id": USER_ID, "kind": "root", "scopes": ["tools:execute"]},
    {"principal_id": "usr_short", "kind": "user", "scopes": ["tools:execute"]},
    {"principal_id": USER_ID, "kind": "user", "scopes": ["tools:execute", "tools:execute"]},
    {"principal_id": USER_ID, "kind": "user", "scopes": ["TOOLS:EXECUTE"]},
    {"principal_id": USER_ID, "kind": "user", "scopes": ["nocolon"]},
    {"principal_id": USER_ID, "kind": "user", "scopes": "tools:execute"},
])
def test_tool_call_rejects_invalid_principal(fake_payload, principal):
    fake = fake_payload("tool-call")
    fake["principal"] = principal
    with pytest.raises(ToolError) as caught:
        ToolCall.from_dict(fake)
    assert caught.value.code == "VALIDATION_FAILED"


def test_tool_call_rejects_naive_deadline(fake_payload):
    fake = fake_payload("tool-call")
    fake["deadline_at"] = "2026-11-20T12:10:00"
    with pytest.raises(ToolError) as caught:
        ToolCall.from_dict(fake)
    assert caught.value.code == "VALIDATION_FAILED"


def test_tool_call_rejects_malformed_approval_ref(fake_payload):
    fake = fake_payload("tool-call")
    fake["approval_ref"] = {"approval_id": "apr_x"}
    with pytest.raises(ToolError) as caught:
        ToolCall.from_dict(fake)
    assert caught.value.code == "VALIDATION_FAILED"


def test_tool_call_accepts_contract_approval_ref(fake_payload):
    fake = fake_payload("tool-call")
    fake["approval_ref"] = {
        "approval_id": "apr_019b0000-0000-7000-8000-000000000009",
        "workspace_id": WORKSPACE_ID,
        "action_sha256": "a" * 64,
        "approved_by": USER_ID,
        "approved_at": "2026-11-20T12:00:00Z",
        "expires_at": "2026-11-20T12:05:00Z",
    }
    call = ToolCall.from_dict(fake)
    assert call.approval_ref["approval_id"].startswith("apr_")


@pytest.mark.asyncio
async def test_real_results_validate_against_frozen_schema(service, artifacts, validate_schema):
    artifacts.put_bytes(WORKSPACE_ID, "hello.txt", b"hello\nworld\n", run_id=RUN_ID)
    cases = [
        make_call("read_file", {"path": "hello.txt"}),
        make_call("list_dir", {}),
        make_call("system_info", {}),
        make_call("write_file", {"path": "new.txt", "content": "x"}),
        make_call("read_file", {"path": "missing.txt"}),
        make_call("delete_path", {"path": "hello.txt", "if_match": '"1-wrong"'}),
    ]
    for call in cases:
        result = await service.execute(call)
        payload = result.to_dict()
        validate_schema(payload, "tool-result")
        _assert_snake_case({key: value for key, value in payload.items() if key != "output"})
        assert payload["call_id"] == call.call_id
        assert payload["run_id"] == call.run_id
        assert payload["effect"]["outcome"] in ("none", "committed", "unknown")


@pytest.mark.asyncio
async def test_result_text_is_optional_and_omitted_when_none(service):
    call = make_call("system_info", {})
    result = await service.execute(call)
    assert isinstance(result, ToolResult)
    result.text = None
    assert "text" not in result.to_dict()


def test_result_for_defaults_are_contract_shaped():
    call = make_call("read_file", {"path": "a.txt"})
    result = result_for(call, status="succeeded")
    payload = result.to_dict()
    assert payload["output"] == {}
    assert payload["artifacts"] == []
    assert payload["error"] is None
    assert payload["replayed"] is False
    assert payload["effect"] == {"outcome": "none", "retry_safe": False}
    assert payload["truncation"] is None
    assert payload["started_at"].endswith("Z") and payload["finished_at"].endswith("Z")


def test_public_error_never_contains_host_paths_or_secrets():
    call = make_call("read_file", {"path": "a.txt"})
    error = ToolError("FORBIDDEN", "path leaves the workspace", details={"path": "a.txt"})
    result = result_for(call, status="failed", error=error)
    serialized = json.dumps(result.to_dict(), ensure_ascii=False)
    assert "C:\\" not in serialized and "/home/" not in serialized
    assert "secret" not in serialized.lower()
    assert result.error["request_id"] == call.request_id


def test_specs_do_not_leak_internal_policy_to_model_projection():
    registry = ToolRegistry()
    for entry in registry.openai_list():
        assert set(entry) == {"type", "function"}
        assert set(entry["function"]) == {"name", "description", "parameters"}
        serialized = json.dumps(entry, ensure_ascii=False)
        assert "SecretRef" not in serialized and "required_scopes" not in serialized
    for entry in registry.legacy_list():
        assert set(entry) == {"name", "description"}


def test_copy_of_call_dict_is_independent(fake_payload):
    fake = fake_payload("tool-call")
    call = ToolCall.from_dict(copy.deepcopy(fake))
    call.arguments["path"] = "changed.txt"
    assert fake["arguments"]["path"] == "hello.txt"
    assert call.principal is not None and user_principal()["kind"] == "user"
