"""HTTP surface regression for the skills owner router (ASGI transport, no ports).

Exercises the SAFE local face: health, list, status, toggle — plus the deferred
install/upgrade/rollback FEATURE_DISABLED stubs. Synthetic skills are staged
through the real store interface (no Git, no network, ':memory:' SQLite DB).
"""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from services.skills import SQLiteSkillStore, SkillManager, SkillVersion, create_skills_app
from services.skills.manifest import parse_skill_md
from services.skills.security import inventory_skill
from services.skills.store import utc_now

WORKSPACE_ID = "ws_00000000-0000-4000-8000-000000000001"
USER_ID = "usr_00000000-0000-4000-8000-000000000001"
REQUEST_ID = "req_019b0000-0000-7000-8000-000000000001"
DEFAULT_REQUEST_ID = "req_00000000-0000-7000-8000-000000000000"
CONTEXT = {"X-Request-ID": REQUEST_ID, "X-Workspace-ID": WORKSPACE_ID, "X-Principal-ID": USER_ID}


def seed_skill(manager: SkillManager, name: str = "fixture.writer", *, version: str = "1.0.0",
               permissions: tuple[str, ...] = ("workspace:read",), enabled: bool = False):
    """Stage + activate a synthetic skill via the real store interface (no Git)."""
    manifest_name = name.rsplit("/", 1)[-1]
    perms = ", ".join(permissions)
    content = (f"---\nname: {manifest_name}\nversion: {version}\n"
               f"description: Local fixture skill\npermissions: [{perms}]\n---\n"
               "# Fixture\nNever executed by the router tests.\n").encode("utf-8")
    commit = hashlib.sha1(content).hexdigest()  # synthetic 40-hex commit id (fixture only)
    root = manager.install_root / "skills" / name / "versions" / f"{version}-{commit[:12]}"
    root.mkdir(parents=True, exist_ok=True)
    (root / "SKILL.md").write_bytes(content)
    manifest = parse_skill_md(root / "SKILL.md")
    inventory = tuple(item.as_dict() for item in inventory_skill(root))
    manager.store.stage_version(SkillVersion(name, version, commit, str(root), manifest.as_dict(),
                                             inventory, "staged", utc_now()))
    return manager.store.activate(name, version, enabled=enabled)


@pytest.fixture
def env(tmp_path):
    store = SQLiteSkillStore(":memory:")
    manager = SkillManager(tmp_path / "installed", store)
    app = create_skills_app(manager)
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, manager=manager, store=store, root=tmp_path)
    store.close()


def test_health_live_needs_no_context(env):
    response = env.client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "service": "skills"}


def test_health_ready_probes_store(env):
    response = env.client.get("/health/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready" and body["service"] == "skills"
    assert body["schema_version"] == 1 and "time" in body
    assert body["checks"]["store"]["status"] == "pass"


def test_health_ready_not_ready_when_store_closed(env):
    env.store.close()
    response = env.client.get("/health/ready")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["checks"]["store"]["status"] == "fail"


def test_list_empty(env):
    response = env.client.get("/internal/v1/skills", headers=CONTEXT)
    assert response.status_code == 200
    assert response.json() == {"skills": [], "installed": 0, "enabled": 0}
    assert response.headers["X-Request-ID"] == REQUEST_ID


def test_list_seeded_skills_with_enabled_state_and_version(env):
    seed_skill(env.manager, "fixture.writer", enabled=True)
    seed_skill(env.manager, "fixture.calc", version="2.1.0", permissions=("workspace:read", "memory:read"))
    body = env.client.get("/internal/v1/skills", headers=CONTEXT).json()
    assert body["installed"] == 2 and body["enabled"] == 1
    assert [item["name"] for item in body["skills"]] == ["fixture.calc", "fixture.writer"]
    calc, writer = body["skills"]
    assert calc["version"] == "2.1.0" and calc["enabled"] is False
    assert calc["permissions"] == ["memory:read", "workspace:read"]  # manifest stores sorted
    assert writer["version"] == "1.0.0" and writer["enabled"] is True
    assert writer["description"] == "Local fixture skill"


@pytest.mark.parametrize("missing,code,status", [
    ("X-Principal-ID", "UNAUTHENTICATED", 401),
    ("X-Workspace-ID", "VALIDATION_FAILED", 400),
])
def test_list_requires_context_headers(env, missing, code, status):
    headers = {key: value for key, value in CONTEXT.items() if key != missing}
    response = env.client.get("/internal/v1/skills", headers=headers)
    assert response.status_code == status
    error = response.json()["error"]
    assert error["code"] == code and error["retryable"] is False
    assert error["request_id"] == REQUEST_ID


def test_detail_status_version_permissions(env):
    seed_skill(env.manager, "fixture.writer", permissions=("workspace:read", "artifacts:read"))
    response = env.client.get("/internal/v1/skills/fixture.writer", headers=CONTEXT)
    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "fixture.writer"
    assert body["status"] == "installed"
    assert body["version"] == "1.0.0"
    assert body["enabled"] is False
    assert body["permissions"] == ["artifacts:read", "workspace:read"]  # manifest stores sorted
    assert len(body["commit"]) == 40
    assert "path" not in body
    assert response.headers["X-Request-ID"] == REQUEST_ID


def test_detail_and_toggle_qualified_nested_name(env):
    seed_skill(env.manager, "demo.plugin/reader", enabled=True)
    response = env.client.get("/internal/v1/skills/demo.plugin/reader", headers=CONTEXT)
    assert response.status_code == 200
    assert response.json()["name"] == "demo.plugin/reader"
    toggled = env.client.post("/internal/v1/skills/demo.plugin/reader/toggle",
                              json={"enabled": False}, headers=CONTEXT)
    assert toggled.status_code == 200
    assert toggled.json()["enabled"] is False
    assert env.store.get_skill("demo.plugin/reader").enabled is False


def test_detail_unknown_skill_404(env):
    response = env.client.get("/internal/v1/skills/fixture.missing", headers=CONTEXT)
    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "NOT_FOUND" and error["request_id"] == REQUEST_ID


def test_toggle_roundtrip_state_and_audit(env):
    seed_skill(env.manager)  # G0 #13: installed disabled by default
    enable = env.client.post("/internal/v1/skills/fixture.writer/toggle",
                             json={"enabled": True}, headers=CONTEXT)
    assert enable.status_code == 200
    body = enable.json()
    assert body["enabled"] is True and body["status"] == "installed"
    assert body["version"] == "1.0.0" and body["permissions"] == ["workspace:read"]
    assert env.store.get_skill("fixture.writer").enabled is True
    disable = env.client.post("/internal/v1/skills/fixture.writer/toggle",
                              json={"enabled": False}, headers=CONTEXT)
    assert disable.status_code == 200 and disable.json()["enabled"] is False
    assert env.store.get_skill("fixture.writer").enabled is False
    # Manager audit + HTTP caller-context audit (test-only introspection of the synthetic DB).
    rows = env.store._db.execute("SELECT action, detail_json FROM skill_audit ORDER BY id").fetchall()
    assert [row["action"] for row in rows] == ["enabled", "http_toggle", "disabled", "http_toggle"]
    assert json.loads(rows[1]["detail_json"]) == {
        "enabled": True, "principal_id": USER_ID, "workspace_id": WORKSPACE_ID, "request_id": REQUEST_ID}


def test_toggle_idempotent_when_already_enabled(env):
    seed_skill(env.manager, enabled=True)
    response = env.client.post("/internal/v1/skills/fixture.writer/toggle",
                               json={"enabled": True}, headers=CONTEXT)
    assert response.status_code == 200 and response.json()["enabled"] is True


def test_toggle_unknown_skill_404(env):
    response = env.client.post("/internal/v1/skills/fixture.missing/toggle",
                               json={"enabled": True}, headers=CONTEXT)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"
    assert env.store.list_skills() == []


@pytest.mark.parametrize("body", [
    None, {}, {"enabled": "yes"}, {"enabled": 1}, {"enabled": None},
    {"enabled": True, "extra": 1}, [],
])
def test_toggle_body_validation(env, body):
    seed_skill(env.manager)
    kwargs = {"headers": CONTEXT}
    if body is not None:
        kwargs["json"] = body
    response = env.client.post("/internal/v1/skills/fixture.writer/toggle", **kwargs)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"
    assert env.store.get_skill("fixture.writer").enabled is False


def test_toggle_malformed_json_body(env):
    seed_skill(env.manager)
    response = env.client.post("/internal/v1/skills/fixture.writer/toggle", content=b"{not json",
                               headers={**CONTEXT, "Content-Type": "application/json"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"
    assert env.store.get_skill("fixture.writer").enabled is False


@pytest.mark.parametrize("missing,code,status", [
    ("X-Principal-ID", "UNAUTHENTICATED", 401),
    ("X-Workspace-ID", "VALIDATION_FAILED", 400),
])
def test_toggle_requires_context_headers(env, missing, code, status):
    seed_skill(env.manager)
    headers = {key: value for key, value in CONTEXT.items() if key != missing}
    response = env.client.post("/internal/v1/skills/fixture.writer/toggle",
                               json={"enabled": True}, headers=headers)
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert env.store.get_skill("fixture.writer").enabled is False


def test_toggle_accepts_service_principal_management_plane(env):
    # set_enabled is the trusted management-plane primitive; user-facing first
    # enablement stays confirm(), routed by the gateway/tools owner (G0 #13).
    seed_skill(env.manager)
    headers = {**CONTEXT, "X-Principal-ID": "svc_00000000-0000-4000-8000-000000000001"}
    response = env.client.post("/internal/v1/skills/fixture.writer/toggle",
                               json={"enabled": True}, headers=headers)
    assert response.status_code == 200 and response.json()["enabled"] is True


def test_deferred_install_upgrade_rollback_feature_disabled(env):
    seed_skill(env.manager, enabled=True)
    paths = ("/internal/v1/skills/install",
             "/internal/v1/skills/fixture.writer/upgrade",
             "/internal/v1/skills/fixture.writer/rollback")
    for path in paths:
        response = env.client.post(path, json={}, headers=CONTEXT)
        assert response.status_code == 403
        error = response.json()["error"]
        assert error["code"] == "FEATURE_DISABLED" and error["retryable"] is False
        assert error["request_id"] == REQUEST_ID
    state = env.store.get_skill("fixture.writer")
    assert state.enabled is True and state.current_version == "1.0.0"
    anonymous = env.client.post("/internal/v1/skills/install", json={})
    assert anonymous.status_code == 401
    assert anonymous.json()["error"]["code"] == "UNAUTHENTICATED"


def test_request_id_echo_and_default(env):
    seed_skill(env.manager)
    headers = {key: value for key, value in CONTEXT.items() if key != "X-Request-ID"}
    missing = env.client.get("/internal/v1/skills/fixture.missing", headers=headers)
    assert missing.status_code == 404
    assert missing.json()["error"]["request_id"] == DEFAULT_REQUEST_ID
    listed = env.client.get("/internal/v1/skills", headers=headers)
    assert listed.headers["X-Request-ID"] == DEFAULT_REQUEST_ID


def test_payloads_do_not_leak_host_paths(env):
    seed_skill(env.manager)
    texts = [
        env.client.get("/internal/v1/skills", headers=CONTEXT).text,
        env.client.get("/internal/v1/skills/fixture.writer", headers=CONTEXT).text,
        env.client.post("/internal/v1/skills/fixture.writer/toggle",
                        json={"enabled": True}, headers=CONTEXT).text,
        env.client.get("/internal/v1/skills/fixture.missing", headers=CONTEXT).text,
        env.client.post("/internal/v1/skills/install", json={}, headers=CONTEXT).text,
    ]
    for text in texts:
        assert str(env.root) not in text
        assert env.root.name not in text
