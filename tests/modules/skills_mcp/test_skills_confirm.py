"""HTTP regression for the first-enable confirm route (G0 #13).

POST /internal/v1/skills/{name}/confirm binds a usr_ approver to the
manager.confirm() first-use primitive: a skill installed disabled-by-default
is enabled only after a user principal confirms. Synthetic disabled skills
are staged through the real store interface (no Git, no network, ':memory:'
SQLite DB), mirroring test_skills_router.py. install/upgrade/rollback stay
FEATURE_DISABLED on this face.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from services.skills import SQLiteSkillStore, SkillManager, create_skills_app
from tests.modules.skills_mcp.test_skills_router import (
    CONTEXT, REQUEST_ID, USER_ID, WORKSPACE_ID, seed_skill,
)

SVC_ID = "svc_00000000-0000-4000-8000-000000000001"
CHN_ID = "chn_00000000-0000-4000-8000-000000000001"


@pytest.fixture
def env(tmp_path):
    store = SQLiteSkillStore(":memory:")
    manager = SkillManager(tmp_path / "installed", store)
    app = create_skills_app(manager)
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, manager=manager, store=store, root=tmp_path)
    store.close()


def _confirm(env, name="fixture.writer", *, approver=USER_ID, headers=None):
    return env.client.post(f"/internal/v1/skills/{name}/confirm",
                           json={"approver": approver}, headers=CONTEXT if headers is None else headers)


def _audit_actions(env):
    rows = env.store._db.execute("SELECT action, detail_json FROM skill_audit ORDER BY id").fetchall()
    return [row["action"] for row in rows], rows


def test_confirm_enables_disabled_skill_and_audits(env):
    seed_skill(env.manager)  # G0 #13: installed disabled by default
    assert env.store.get_skill("fixture.writer").enabled is False
    response = _confirm(env)
    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "fixture.writer" and body["status"] == "installed"
    assert body["enabled"] is True and body["version"] == "1.0.0"
    assert body["permissions"] == ["workspace:read"]
    assert len(body["commit"]) == 40 and "path" not in body
    assert response.headers["X-Request-ID"] == REQUEST_ID
    assert env.store.get_skill("fixture.writer").enabled is True
    # Manager decision audit (version + permissions + approver) then HTTP caller-context audit.
    actions, rows = _audit_actions(env)
    assert actions == ["first_confirmed", "http_confirm"]
    assert json.loads(rows[0]["detail_json"]) == {
        "version": "1.0.0", "permissions": ["workspace:read"], "approver": USER_ID}
    assert json.loads(rows[1]["detail_json"]) == {
        "approver": USER_ID, "principal_id": USER_ID, "workspace_id": WORKSPACE_ID, "request_id": REQUEST_ID}


@pytest.mark.parametrize("approver", [SVC_ID, CHN_ID])
def test_confirm_rejects_service_and_channel_approvers(env, approver):
    seed_skill(env.manager)
    response = _confirm(env, approver=approver)
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_FAILED" and error["retryable"] is False
    assert error["request_id"] == REQUEST_ID
    assert env.store.get_skill("fixture.writer").enabled is False
    assert _audit_actions(env)[0] == []  # no self-approval, no audit


@pytest.mark.parametrize("body", [
    None, {}, {"approver": None}, {"approver": 1}, {"approver": ""},
    {"approver": "usr_not-a-uuid"}, {"approver": USER_ID, "extra": 1}, [],
])
def test_confirm_missing_or_invalid_approver_400(env, body):
    seed_skill(env.manager)
    kwargs = {"headers": CONTEXT}
    if body is not None:
        kwargs["json"] = body
    response = env.client.post("/internal/v1/skills/fixture.writer/confirm", **kwargs)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"
    assert env.store.get_skill("fixture.writer").enabled is False
    assert _audit_actions(env)[0] == []


def test_confirm_malformed_json_body(env):
    seed_skill(env.manager)
    response = env.client.post("/internal/v1/skills/fixture.writer/confirm", content=b"{not json",
                               headers={**CONTEXT, "Content-Type": "application/json"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"
    assert env.store.get_skill("fixture.writer").enabled is False


def test_confirm_unknown_skill_404(env):
    response = _confirm(env, name="fixture.missing")
    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "NOT_FOUND" and error["request_id"] == REQUEST_ID
    assert env.store.list_skills() == []
    assert _audit_actions(env)[0] == []


def test_confirm_idempotent_when_already_enabled(env):
    # manager.confirm has no already-enabled guard: it re-audits and re-enables.
    seed_skill(env.manager)
    first = _confirm(env)
    second = _confirm(env)
    assert first.status_code == 200 and first.json()["enabled"] is True
    assert second.status_code == 200 and second.json()["enabled"] is True
    assert env.store.get_skill("fixture.writer").enabled is True
    actions, _ = _audit_actions(env)
    assert actions.count("first_confirmed") == 2


def test_confirm_already_enabled_seed_is_idempotent(env):
    seed_skill(env.manager, enabled=True)
    response = _confirm(env)
    assert response.status_code == 200 and response.json()["enabled"] is True


@pytest.mark.parametrize("missing,code,status", [
    ("X-Principal-ID", "UNAUTHENTICATED", 401),
    ("X-Workspace-ID", "VALIDATION_FAILED", 400),
])
def test_confirm_requires_context_headers(env, missing, code, status):
    seed_skill(env.manager)
    headers = {key: value for key, value in CONTEXT.items() if key != missing}
    response = _confirm(env, headers=headers)
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert env.store.get_skill("fixture.writer").enabled is False


def test_confirm_qualified_nested_name(env):
    seed_skill(env.manager, "demo.plugin/reader")
    response = _confirm(env, name="demo.plugin/reader")
    assert response.status_code == 200 and response.json()["name"] == "demo.plugin/reader"
    assert response.json()["enabled"] is True
    assert env.store.get_skill("demo.plugin/reader").enabled is True


def test_confirm_revalidates_staged_bytes(env):
    state = seed_skill(env.manager)
    version = env.store.get_version("fixture.writer", state.current_version)
    (Path(version.path) / "SKILL.md").write_text("tampered", encoding="utf-8")
    response = _confirm(env)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    assert env.store.get_skill("fixture.writer").enabled is False
    assert "first_confirmed" not in _audit_actions(env)[0]


def test_confirm_service_caller_relaying_user_approver(env):
    # Caller context (gateway service) is distinct from the approving user: a
    # svc_ principal may relay, but the approver itself must be usr_ (G0 #13).
    seed_skill(env.manager)
    headers = {**CONTEXT, "X-Principal-ID": SVC_ID}
    response = _confirm(env, approver=USER_ID, headers=headers)
    assert response.status_code == 200 and response.json()["enabled"] is True
    actions, rows = _audit_actions(env)
    assert actions == ["first_confirmed", "http_confirm"]
    assert json.loads(rows[1]["detail_json"])["principal_id"] == SVC_ID
    assert json.loads(rows[1]["detail_json"])["approver"] == USER_ID


def test_confirm_payload_does_not_leak_host_paths(env):
    seed_skill(env.manager)
    text = _confirm(env).text
    assert str(env.root) not in text
    assert env.root.name not in text
