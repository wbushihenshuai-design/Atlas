"""17-tool compatibility matrix from contracts/compatibility.md, item by item."""
from __future__ import annotations

import pytest

from services.tools.registry import ToolRegistry, build_specs

# compatibility.md §17 个现有工具映射: name -> (owner, risk, idempotency, approval, workspace)
MATRIX = {
    "read_file":     ("artifacts", "read",        "idempotent",     "never",  "read"),
    "write_file":    ("artifacts", "write",       "conditional",    "policy", "write"),
    "edit_file":     ("artifacts", "write",       "conditional",    "policy", "write"),
    "list_dir":      ("artifacts", "read",        "idempotent",     "never",  "read"),
    "make_dir":      ("artifacts", "write",       "idempotent",     "policy", "write"),
    "delete_path":   ("artifacts", "destructive", "non_idempotent", "always", "write"),
    "move_path":     ("artifacts", "destructive", "non_idempotent", "policy", "write"),
    "copy_path":     ("artifacts", "write",       "conditional",    "policy", "write"),
    "search_files":  ("artifacts", "read",        "idempotent",     "never",  "read"),
    "run_shell":     ("tools",     "privileged",  "non_idempotent", "always", "write"),
    "run_python":    ("tools",     "privileged",  "non_idempotent", "always", "write"),
    "fetch_url":     ("web",       "read",        "idempotent",     "never",  "none"),
    "web_search":    ("web",       "read",        "idempotent",     "never",  "none"),
    "read_document": ("artifacts", "read",        "idempotent",     "never",  "read"),
    "system_info":   ("tools",     "read",        "idempotent",     "never",  "none"),
    "memory_save":   ("memory",    "write",       "conditional",    "policy", "none"),
    "memory_search": ("memory",    "read",        "idempotent",     "never",  "none"),
}
SCOPES = {
    "artifacts": {"read": "artifacts:read", "write": "artifacts:write"},
    "memory": {"read": "memory:read", "write": "memory:write"},
    "web": {"read": "web:read", "write": "web:read"},
}


@pytest.fixture(scope="module")
def specs_by_name():
    return {spec.name: spec for spec in build_specs()}


def test_matrix_covers_exactly_the_seventeen_legacy_tools(specs_by_name):
    assert set(specs_by_name) == set(MATRIX)


@pytest.mark.parametrize("name", sorted(MATRIX))
def test_owner_risk_idempotency_approval_workspace(specs_by_name, name):
    spec = specs_by_name[name]
    owner, risk, idempotency, approval, workspace = MATRIX[name]
    assert spec.owner == owner, name
    assert spec.risk == risk, name
    assert spec.idempotency == idempotency, name
    assert spec.approval == approval, name
    assert spec.permissions["workspace"] == workspace, name
    assert spec.version == "1.0.0"
    assert spec.legacy == {"name": name, "string_result": True}


@pytest.mark.parametrize("name", sorted(MATRIX))
def test_required_scopes_match_owner_domain(specs_by_name, name):
    spec = specs_by_name[name]
    owner, risk, _, _, _ = MATRIX[name]
    if owner == "tools":
        assert spec.permissions["required_scopes"] == []
    else:
        access = "write" if risk in ("write", "destructive") else "read"
        assert spec.permissions["required_scopes"] == [SCOPES[owner][access]]


def test_shell_and_python_default_to_twenty_seconds(specs_by_name):
    for name in ("run_shell", "run_python"):
        assert specs_by_name[name].timeout_ms["default"] == 20000
        assert specs_by_name[name].timeout_ms["maximum"] >= 20000


def test_network_tools_default_to_twenty_five_seconds(specs_by_name):
    for name in ("fetch_url", "web_search"):
        assert specs_by_name[name].timeout_ms["default"] == 25000


@pytest.mark.parametrize("name", sorted(MATRIX))
def test_timeout_bounds_are_positive_and_ordered(specs_by_name, name):
    timeout = specs_by_name[name].timeout_ms
    assert 1 <= timeout["default"] <= timeout["maximum"]


def test_destructive_and_privileged_tools_require_human_approval(specs_by_name):
    for name, spec in specs_by_name.items():
        if spec.risk in ("destructive", "privileged"):
            assert spec.approval in ("always", "policy"), name
    assert specs_by_name["delete_path"].approval == "always"
    assert specs_by_name["run_shell"].approval == "always"
    assert specs_by_name["run_python"].approval == "always"


def test_edit_file_accepts_v1_names_and_legacy_aliases(specs_by_name):
    schema = specs_by_name["edit_file"].input_schema
    assert schema["additionalProperties"] is False
    for field in ("old_string", "new_string", "old", "new", "replace_all", "if_match", "path"):
        assert field in schema["properties"]
    assert set(schema["required"]) == {"path", "if_match"}


def test_write_file_supports_conditional_headers(specs_by_name):
    properties = specs_by_name["write_file"].input_schema["properties"]
    assert properties["if_none_match"]["enum"] == ["*"]
    assert "if_match" in properties
    assert set(specs_by_name["write_file"].input_schema["required"]) == {"path", "content"}


def test_delete_path_requires_if_match(specs_by_name):
    assert set(specs_by_name["delete_path"].input_schema["required"]) == {"path", "if_match"}


def test_legacy_argument_shapes_are_preserved(specs_by_name):
    assert set(specs_by_name["read_file"].input_schema["properties"]) >= {"path", "start", "lines"}
    assert set(specs_by_name["move_path"].input_schema["properties"]) >= {"src", "dst"}
    assert set(specs_by_name["copy_path"].input_schema["properties"]) >= {"src", "dst"}
    assert set(specs_by_name["search_files"].input_schema["properties"]) >= {"pattern", "path", "max_hits"}
    assert set(specs_by_name["run_shell"].input_schema["required"]) == {"command"}
    assert set(specs_by_name["run_python"].input_schema["required"]) == {"code"}
    assert set(specs_by_name["fetch_url"].input_schema["properties"]) >= {"url", "max_chars"}
    assert set(specs_by_name["web_search"].input_schema["properties"]) >= {"query", "max_results"}
    assert set(specs_by_name["read_document"].input_schema["properties"]) >= {"path", "max_chars"}
    assert specs_by_name["system_info"].input_schema["properties"] == {}
    assert set(specs_by_name["memory_save"].input_schema["properties"]) >= {"text", "kind"}
    assert set(specs_by_name["memory_search"].input_schema["properties"]) >= {"query", "limit"}
    assert specs_by_name["memory_search"].input_schema["properties"]["limit"]["maximum"] == 50


def test_registry_list_projects_full_specs():
    registry = ToolRegistry()
    listed = registry.list()
    assert len(listed) == 17
    assert all(spec["name"] in MATRIX for spec in listed)
