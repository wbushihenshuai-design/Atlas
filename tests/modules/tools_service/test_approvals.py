"""Approval lifecycle: server-issued, hash-bound, single-use, human-only (G0 #6)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import time

import pytest

from services.tools.models import ToolCall, ToolError, new_id
from services.tools.registry import ToolRegistry
from services.tools.service import ToolService
from tests.modules.tools_service.conftest import (RUN_ID, SERVICE_ID, USER_ID, WORKSPACE_ID,
                                          approve_pending, make_call, service_principal, user_principal)


def action_hash(workspace_id: str, name: str, arguments: dict) -> str:
    value = {"workspace_id": workspace_id, "tool": {"name": name, "version": "1.0.0"}, "arguments": arguments}
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def seed_file(artifacts, path: str = "victim.txt") -> str:
    written = artifacts.put_bytes(WORKSPACE_ID, path, b"precious bytes\n", run_id=RUN_ID)
    return written["file"]["etag"]


def delete_call(etag: str, path: str = "victim.txt", **kwargs) -> ToolCall:
    return make_call("delete_path", {"path": path, "if_match": etag}, **kwargs)


@pytest.mark.asyncio
async def test_destructive_call_without_approval_is_not_executed(service, artifacts):
    etag = seed_file(artifacts)
    call = delete_call(etag)
    result = await service.execute(call)
    assert result.status == "approval_required"
    assert result.effect == {"outcome": "none", "retry_safe": False}
    assert result.error["code"] == "APPROVAL_REQUIRED"
    details = result.error["details"]
    assert details["approval_id"].startswith("apr_")
    assert details["action_sha256"] == action_hash(WORKSPACE_ID, "delete_path", call.arguments)
    assert artifacts.read_file(WORKSPACE_ID, "victim.txt")["content"] == b"precious bytes\n"
    with pytest.raises(ToolError) as caught:
        service.get(call.call_id)
    assert caught.value.code == "NOT_FOUND"


@pytest.mark.asyncio
async def test_approval_lifecycle_approve_then_execute_once(service, artifacts):
    etag = seed_file(artifacts)
    call = delete_call(etag)
    first = await service.execute(call)
    ref = await approve_pending(service, first)
    assert ref["approved_by"] == USER_ID
    assert ref["action_sha256"] == action_hash(WORKSPACE_ID, "delete_path", call.arguments)
    retry = ToolCall.create(name="delete_path", arguments=call.arguments, workspace_id=WORKSPACE_ID,
                            run_id=RUN_ID, principal=user_principal(), approval_ref=ref)
    result = await service.execute(retry)
    assert result.status == "succeeded", result.to_dict()
    assert result.effect["outcome"] == "committed"
    from services.artifacts.models import ArtifactError
    with pytest.raises(ArtifactError) as caught:
        artifacts.read_file(WORKSPACE_ID, "victim.txt")
    assert caught.value.code == "NOT_FOUND"
    status = service.approval_status(ref["approval_id"])
    assert status["status"] == "consumed"


@pytest.mark.asyncio
async def test_forged_approval_ref_without_server_record_is_rejected(service, artifacts):
    etag = seed_file(artifacts)
    call = delete_call(etag)
    forged = {
        "approval_id": new_id("apr"), "workspace_id": WORKSPACE_ID,
        "action_sha256": action_hash(WORKSPACE_ID, "delete_path", call.arguments),
        "approved_by": USER_ID, "approved_at": "2026-11-20T12:00:00Z",
        "expires_at": "2099-01-01T00:00:00Z",
    }
    result = await service.execute(delete_call(etag, approval_ref=forged))
    assert result.status == "failed"
    assert result.error["code"] == "APPROVAL_INVALID"
    assert artifacts.read_file(WORKSPACE_ID, "victim.txt")["content"] == b"precious bytes\n"


@pytest.mark.asyncio
async def test_changed_arguments_after_approval_invalidates_hash(service, artifacts):
    etag = seed_file(artifacts)
    seed_file(artifacts, "other.txt")
    call = delete_call(etag)
    ref = await approve_pending(service, await service.execute(call))
    tampered = delete_call(etag, path="other.txt", approval_ref=ref)
    result = await service.execute(tampered)
    assert result.status == "failed"
    assert result.error["code"] == "APPROVAL_INVALID"
    assert artifacts.read_file(WORKSPACE_ID, "other.txt")["content"] == b"precious bytes\n"


@pytest.mark.asyncio
async def test_approval_is_single_use_across_calls(service, artifacts):
    etag = seed_file(artifacts)
    etag2 = seed_file(artifacts, "second.txt")
    call = delete_call(etag)
    ref = await approve_pending(service, await service.execute(call))
    first = await service.execute(delete_call(etag, approval_ref=ref))
    assert first.status == "succeeded"
    second = await service.execute(delete_call(etag2, path="second.txt", approval_ref=ref))
    assert second.status == "failed"
    assert second.error["code"] == "APPROVAL_INVALID"
    assert artifacts.read_file(WORKSPACE_ID, "second.txt")["content"] == b"precious bytes\n"


@pytest.mark.asyncio
async def test_deny_blocks_execution(service, artifacts):
    etag = seed_file(artifacts)
    call = delete_call(etag)
    pending = await service.execute(call)
    approval_id = pending.error["details"]["approval_id"]
    denied = await service.deny(approval_id)
    assert denied["status"] == "denied"
    ref = {"approval_id": approval_id, "workspace_id": WORKSPACE_ID,
           "action_sha256": action_hash(WORKSPACE_ID, "delete_path", call.arguments),
           "approved_by": USER_ID, "approved_at": "2026-11-20T12:00:00Z",
           "expires_at": "2099-01-01T00:00:00Z"}
    result = await service.execute(delete_call(etag, approval_ref=ref))
    assert result.status == "failed"
    assert result.error["code"] == "APPROVAL_INVALID"
    assert artifacts.read_file(WORKSPACE_ID, "victim.txt")["content"] == b"precious bytes\n"


@pytest.mark.asyncio
async def test_service_principal_cannot_approve_but_may_use_user_approval(service, artifacts):
    etag = seed_file(artifacts)
    call = delete_call(etag, principal=service_principal())
    pending = await service.execute(call)
    approval_id = pending.error["details"]["approval_id"]
    with pytest.raises(ToolError) as caught:
        await service.approve(approval_id, approved_by=SERVICE_ID)
    assert caught.value.code == "APPROVAL_INVALID"
    ref = await service.approve(approval_id, approved_by=USER_ID)
    result = await service.execute(delete_call(etag, principal=service_principal(), approval_ref=ref))
    assert result.status == "succeeded"


@pytest.mark.asyncio
async def test_pending_approval_expires(adapter, artifacts):
    service = ToolService(adapter, ToolRegistry(), approval_ttl_seconds=1)
    etag = seed_file(artifacts)
    pending = await service.execute(delete_call(etag))
    approval_id = pending.error["details"]["approval_id"]
    time.sleep(1.2)
    with pytest.raises(ToolError) as caught:
        await service.approve(approval_id, approved_by=USER_ID)
    assert caught.value.code == "APPROVAL_INVALID"


@pytest.mark.asyncio
async def test_approved_ref_expires_before_use(adapter, artifacts):
    service = ToolService(adapter, ToolRegistry(), approval_ttl_seconds=1)
    etag = seed_file(artifacts)
    call = delete_call(etag)
    ref = await approve_pending(service, await service.execute(call))
    time.sleep(1.2)
    result = await service.execute(delete_call(etag, approval_ref=ref))
    assert result.status == "failed"
    assert result.error["code"] == "APPROVAL_INVALID"
    assert artifacts.read_file(WORKSPACE_ID, "victim.txt")["content"] == b"precious bytes\n"


@pytest.mark.asyncio
async def test_policy_approval_hits_only_when_callback_says_so(adapter, artifacts):
    service = ToolService(adapter, ToolRegistry(),
                          approval_policy=lambda call, spec: spec.name == "write_file")
    write = make_call("write_file", {"path": "policy.txt", "content": "data"})
    pending = await service.execute(write)
    assert pending.status == "approval_required"
    ref = await approve_pending(service, pending)
    approved_write = make_call("write_file", {"path": "policy.txt", "content": "data"}, approval_ref=ref)
    assert (await service.execute(approved_write)).status == "succeeded"
    read = make_call("read_file", {"path": "policy.txt"})
    assert (await service.execute(read)).status == "succeeded"


@pytest.mark.asyncio
async def test_policy_false_means_no_approval_needed(adapter, artifacts):
    service = ToolService(adapter, ToolRegistry(), approval_policy=lambda call, spec: False)
    write = make_call("write_file", {"path": "no-policy.txt", "content": "data"})
    assert (await service.execute(write)).status == "succeeded"


@pytest.mark.asyncio
async def test_run_shell_always_requires_approval_before_any_process(service, artifacts, sandbox):
    call = make_call("run_shell", {"command": "echo approval-gate"})
    result = await service.execute(call)
    assert result.status == "approval_required"
    assert result.effect["outcome"] == "none"
    if sandbox.status()["backend"] == "UNAVAILABLE":
        pytest.skip("no process execution backend on this host")
    ref = await approve_pending(service, result)
    approved = make_call("run_shell", {"command": "echo approval-gate"}, approval_ref=ref)
    executed = await service.execute(approved)
    assert executed.status == "succeeded"
    assert "approval-gate" in executed.output["stdout"]


@pytest.mark.asyncio
async def test_unknown_approval_id_is_not_found(service):
    with pytest.raises(ToolError) as caught:
        await service.approve(new_id("apr"), approved_by=USER_ID)
    assert caught.value.code == "NOT_FOUND"
    with pytest.raises(ToolError) as caught:
        await service.deny(new_id("apr"))
    assert caught.value.code == "NOT_FOUND"
    with pytest.raises(ToolError) as caught:
        service.approval_status(new_id("apr"))
    assert caught.value.code == "NOT_FOUND"


@pytest.mark.asyncio
async def test_concurrent_duplicate_approval_requests_reuse_one_pending(service, artifacts):
    etag = seed_file(artifacts)
    results = await asyncio.gather(*(service.execute(delete_call(etag)) for _ in range(3)))
    ids = {result.error["details"]["approval_id"] for result in results}
    assert len(ids) == 1
    assert all(result.status == "approval_required" for result in results)


_PROJECTION_BASE_KEYS = {"approval_id", "workspace_id", "action_sha256", "tool",
                         "arguments", "status", "created_at", "expires_at"}
_REF_KEYS = ("approval_id", "workspace_id", "action_sha256", "approved_by", "approved_at", "expires_at")


@pytest.mark.asyncio
async def test_projection_carries_approver_and_run_can_rebuild_ref(service, artifacts):
    """The run owner polls GET /api/v1/tool-approvals/{id} and rebuilds the
    ApprovalRef from the projection; approved/consumed must expose
    approved_by/approved_at (additive fix for the E2E waiting_approval gap)."""
    from services.tools.models import parse_rfc3339
    etag = seed_file(artifacts)
    pending = await service.execute(delete_call(etag))
    approval_id = pending.error["details"]["approval_id"]

    pending_projection = service.approval_status(approval_id)
    assert pending_projection["status"] == "pending"
    assert set(pending_projection) == _PROJECTION_BASE_KEYS

    ref = await service.approve(approval_id, approved_by=USER_ID)
    approved_projection = service.approval_status(approval_id)
    assert approved_projection["status"] == "approved"
    assert set(approved_projection) == _PROJECTION_BASE_KEYS | {"approved_by", "approved_at"}
    assert approved_projection["approved_by"] == USER_ID == ref["approved_by"]
    assert approved_projection["approved_at"] == ref["approved_at"]
    parse_rfc3339(approved_projection["approved_at"])

    # Exactly what run/execution.py _wait_approval does: subset -> ApprovalRef.
    rebuilt = {key: approved_projection[key] for key in _REF_KEYS}
    assert rebuilt == ref
    result = await service.execute(delete_call(etag, approval_ref=rebuilt))
    assert result.status == "succeeded", result.to_dict()

    consumed_projection = service.approval_status(approval_id)
    assert consumed_projection["status"] == "consumed"
    assert consumed_projection["approved_by"] == USER_ID
    assert consumed_projection["approved_at"] == ref["approved_at"]
    assert set(consumed_projection) == _PROJECTION_BASE_KEYS | {"approved_by", "approved_at"}


@pytest.mark.asyncio
async def test_denied_projection_shape_is_unchanged(service, artifacts):
    etag = seed_file(artifacts)
    pending = await service.execute(delete_call(etag))
    approval_id = pending.error["details"]["approval_id"]
    await service.deny(approval_id)
    denied = service.approval_status(approval_id)
    assert denied["status"] == "denied"
    assert set(denied) == _PROJECTION_BASE_KEYS

    # denied-after-approved also keeps the base shape (no approver leak on deny).
    second = await service.execute(delete_call(etag))
    second_id = second.error["details"]["approval_id"]
    assert second_id != approval_id
    await service.approve(second_id, approved_by=USER_ID)
    await service.deny(second_id)
    denied_after_approved = service.approval_status(second_id)
    assert denied_after_approved["status"] == "denied"
    assert set(denied_after_approved) == _PROJECTION_BASE_KEYS


@pytest.mark.asyncio
async def test_projection_fix_does_not_weaken_single_use_or_forgery(service, artifacts):
    etag = seed_file(artifacts)
    etag2 = seed_file(artifacts, "second.txt")
    pending = await service.execute(delete_call(etag))
    approval_id = pending.error["details"]["approval_id"]
    await service.approve(approval_id, approved_by=USER_ID)
    projection = service.approval_status(approval_id)
    ref = {key: projection[key] for key in _REF_KEYS}
    first = await service.execute(delete_call(etag, approval_ref=ref))
    assert first.status == "succeeded"
    replayed_ref = await service.execute(delete_call(etag2, path="second.txt", approval_ref=ref))
    assert replayed_ref.status == "failed"
    assert replayed_ref.error["code"] == "APPROVAL_INVALID"
    forged = {**ref, "approval_id": new_id("apr")}
    rejected = await service.execute(delete_call(etag2, path="second.txt", approval_ref=forged))
    assert rejected.status == "failed"
    assert rejected.error["code"] == "APPROVAL_INVALID"
    assert artifacts.read_file(WORKSPACE_ID, "second.txt")["content"] == b"precious bytes\n"
