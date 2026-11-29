"""Cross-language probe for internal/toolapproval (Go port of the tool approval logic).

Run from the repo root:

    python internal/toolapproval/testdata/probe_toolapproval.py

Executes the REAL owner code in services/tools/service.py with only I/O replaced
IN-MEMORY (no source file is modified, nothing outside internal/ is touched):

  - the clock: ``services.tools.service.datetime`` and ``services.tools.models.
    datetime`` are replaced by a frozen provider returning one aware UTC instant
    (2026-01-02T03:04:05.123Z); the clock is advanced between cases exactly where
    the expiry branches need it. ``timedelta``/``timezone`` stay real.
  - ``new_id``: replaced on both modules by a deterministic UUID-shaped counter,
    reset at every scenario boundary so approval ids are reproducible
    (``apr_...000001``, ``...000002``, ...) and each scenario can be replayed
    independently by the Go test.
  - execution: ToolService is constructed with an empty adapter namespace and the
    real ToolRegistry. No process/sandbox/filesystem I/O ever runs: the probe
    only calls _issue_approval / _action_hash / _fingerprint / _check_approval /
    approve / deny / approval_status and the router ``_ERROR_STATUS`` map.

Every case prints one JSON line {"case", "in", "out"}; ``in`` carries the exact
inputs so a reader can retrace the scenario, and the literal outputs are
hardcoded as alignment pins in internal/toolapproval/pins_test.go.

Two runs of this probe must produce byte-identical output.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import platform
import sys
import types
from datetime import datetime as RealDateTime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import services.tools.models as models_mod  # noqa: E402
import services.tools.service as service_mod  # noqa: E402
from services.tools.models import ToolCall, ToolError  # noqa: E402
from services.tools.registry import ToolRegistry  # noqa: E402
from services.tools.router import _ERROR_STATUS  # noqa: E402
from services.tools.service import ToolService  # noqa: E402

WS = "ws_019b0000-0000-7000-8000-000000000002"
WS2 = "ws_019b0000-0000-7000-8000-0000000000ff"
RUN = "run_019b0000-0000-7000-8000-000000000003"
RUN2 = "run_019b0000-0000-7000-8000-000000000004"
USER = "usr_019b0000-0000-7000-8000-000000000005"
USER2 = "usr_019b0000-0000-7000-8000-000000000006"
SVC = "svc_019b0000-0000-7000-8000-000000000007"
CHN = "chn_019b0000-0000-7000-8000-000000000008"
CALL = "call_019b0000-0000-7000-8000-000000000001"
REQ = "req_019b0000-0000-7000-8000-000000000001"
DEADLINE = "2026-01-02T04:00:00Z"
SCOPES = ["tools:execute", "artifacts:read", "artifacts:write"]

FROZEN = RealDateTime(2026, 1, 2, 3, 4, 5, 123000, tzinfo=timezone.utc)
EXPIRED = FROZEN.replace(minute=9, second=5, microsecond=124000)  # just past expires_at
CLOCK = {"now": FROZEN}


class FrozenDateTime:
    """datetime stand-in: now() is frozen, fromisoformat() stays real."""

    @staticmethod
    def now(tz=None):  # noqa: ARG004 - the owner passes timezone.utc
        return CLOCK["now"]

    @staticmethod
    def fromisoformat(value):
        return RealDateTime.fromisoformat(value)


models_mod.datetime = FrozenDateTime
service_mod.datetime = FrozenDateTime

_IDS = itertools.count(1)


def reset_ids() -> None:
    """Restart the deterministic uuid counter (every scenario is replayable)."""
    global _IDS
    _IDS = itertools.count(1)


def fake_new_id(prefix: str) -> str:
    return f"{prefix}_00000000-0000-0000-0000-{next(_IDS):012d}"


models_mod.new_id = fake_new_id
service_mod.new_id = fake_new_id


def emit(case, out, inputs=None):
    print(json.dumps({"case": case, "in": inputs, "out": out}, ensure_ascii=False, sort_keys=True))


def err_dict(exc: ToolError):
    return {"kind": "ToolError", "code": exc.code, "message": exc.message,
            "retryable": exc.retryable, "effect_outcome": exc.effect_outcome,
            "details": exc.details, "status": _ERROR_STATUS.get(exc.code, 500),
            "legacy_text": exc.legacy_text}


def plain_err(exc: Exception):
    return {"kind": type(exc).__name__, "err": str(exc)}


def isoTs(dt):
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def user_principal(principal_id=USER, kind="user"):
    return {"principal_id": principal_id, "kind": kind, "scopes": list(SCOPES)}


def make_call(arguments=None, *, approval_ref=None, principal=None, tool=None,
              workspace_id=WS, run_id=RUN, call_id=CALL):
    return ToolCall(
        call_id=call_id, request_id=REQ, run_id=run_id, workspace_id=workspace_id,
        principal=principal or user_principal(),
        tool=tool or {"name": "delete_path", "version": "1.0.0"},
        arguments={"path": "victim.txt", "if_match": "etag-1"} if arguments is None else arguments,
        idempotency_key="probe-idem-key-1", deadline_at=DEADLINE, timeout_ms=20000,
        attempt=1, approval_ref=approval_ref,
    )


def forced_ref(ref):
    """A call whose approval_ref bypasses ToolCall validation (probe only)."""
    call = make_call()
    object.__setattr__(call, "approval_ref", ref)
    return call


def call_inputs(call):
    return {"call_id": call.call_id, "request_id": call.request_id, "run_id": call.run_id,
            "workspace_id": call.workspace_id, "principal": call.principal,
            "tool": call.tool, "arguments": call.arguments,
            "idempotency_key": call.idempotency_key, "deadline_at": call.deadline_at,
            "timeout_ms": call.timeout_ms, "attempt": call.attempt,
            "approval_ref": call.approval_ref}


def result_dict(result):
    if result is None:
        return {"result": None}
    return {"result": {"status": result.status, "text": result.text,
                       "error": result.error, "effect": result.effect}}


def call_error(fn):
    try:
        return {"ok": True, "value": fn()}
    except ToolError as exc:
        return {"ok": False, **err_dict(exc)}
    except Exception as exc:  # noqa: BLE001 - pinned as a plain error class
        return {"ok": False, **plain_err(exc)}


def service():
    return ToolService(types.SimpleNamespace(), ToolRegistry())


REG = ToolRegistry()


def spec(name):
    return REG.get(name, "1.0.0")


def approval_flow(svc, call, *, approved_by=USER):
    """issue + approve through the real owner methods; returns the ApprovalRef."""
    return asyncio.run(svc.approve(svc._issue_approval(call)["approval_id"], approved_by=approved_by))


# ------------------------------------------------------------------ 1. hashes
def hash_cases():
    cases = {
        "basic": make_call(),
        "nested": make_call({"path": "a/b.txt", "if_match": "e",
                             "meta": {"n": 1, "f": 1.5, "flag": True, "none": None,
                                      "list": [1, "two", {"z": 0}]}}),
        "unicode": make_call({"path": "文档/目录.txt", "content": "行 1\n行 2", "emoji": "🚀"}),
        "empty_args": make_call({}),
        "run_diff": make_call(run_id=RUN2),
        "ws_diff": make_call(workspace_id=WS2),
        "tool_extra": make_call(tool={"name": "write_file", "version": "1.0.0", "extra": "x"}),
        "tool_version": make_call(tool={"name": "delete_path", "version": "1.0.1"}),
        "float_arg": make_call({"path": "p", "n": 3.0}),
        "int_arg": make_call({"path": "p", "n": 3}),
    }
    for name, call in cases.items():
        emit(f"hash[{name}]",
             {"action_sha256": service_mod._action_hash(call),
              "fingerprint": service_mod._fingerprint(call)},
             {"call": call_inputs(call)})


# -------------------------------------------------------------- 2. issue/ttl
def issue_cases():
    call = make_call()
    reset_ids()
    svc = service()
    first = svc._issue_approval(call)
    emit("issue[fresh]", first, {"call": call_inputs(call)})
    emit("issue[reuse]", svc._issue_approval(call), {"call": call_inputs(call)})
    emit("issue[reuse_same_id]", {"same": svc._issue_approval(call)["approval_id"] == first["approval_id"]})
    # approval expires_at is frozen now + 300s; move past it.
    CLOCK["now"] = EXPIRED
    emit("issue[expired_pending]", svc._issue_approval(call), {"call": call_inputs(call)})
    CLOCK["now"] = FROZEN
    # a different action hash / workspace never reuses
    other_args_call = make_call({"path": "other.txt", "if_match": "etag-1"})
    emit("issue[args_diff]", svc._issue_approval(other_args_call), {"call": call_inputs(other_args_call)})
    other_ws_call = make_call(workspace_id=WS2)
    emit("issue[ws_diff]", svc._issue_approval(other_ws_call), {"call": call_inputs(other_ws_call)})
    # an approved record is not reusable as pending
    reset_ids()
    svc2 = service()
    pending = svc2._issue_approval(call)
    asyncio.run(svc2.approve(pending["approval_id"], approved_by=USER))
    emit("issue[approved_not_reused]", svc2._issue_approval(call), {"call": call_inputs(call)})
    # ttl validation (bare ValueError)
    try:
        ToolService(types.SimpleNamespace(), ToolRegistry(), approval_ttl_seconds=0)
        emit("ttl_invalid", {"ok": True})
    except Exception as exc:  # noqa: BLE001
        emit("ttl_invalid", {"ok": False, **plain_err(exc)})
    # a denied record is not reusable as pending either
    reset_ids()
    svc3 = service()
    p = svc3._issue_approval(call)
    asyncio.run(svc3.deny(p["approval_id"]))
    emit("issue[denied_not_reused]", svc3._issue_approval(call), {"call": call_inputs(call)})


# ----------------------------------------------------------- 3. projections
def projection_cases():
    call = make_call()
    reset_ids()
    svc = service()
    pending = svc._issue_approval(call)
    emit("projection[pending]", svc.approval_status(pending["approval_id"]),
         {"call": call_inputs(call)})
    ref = asyncio.run(svc.approve(pending["approval_id"], approved_by=USER))
    emit("projection[approved]", svc.approval_status(pending["approval_id"]))
    emit("approve[ref]", ref, {"call": call_inputs(call)})
    consumed_probe = svc._check_approval(make_call(approval_ref=ref), spec("delete_path"))
    emit("check[valid_consume]", result_dict(consumed_probe),
         {"spec": "delete_path", "call": call_inputs(make_call(approval_ref=ref))})
    emit("projection[consumed]", svc.approval_status(pending["approval_id"]))
    # denied, and denied-after-approved shapes
    reset_ids()
    svc2 = service()
    p2 = svc2._issue_approval(call)
    emit("deny[pending]", asyncio.run(svc2.deny(p2["approval_id"])),
         {"call": call_inputs(call)})
    emit("projection[denied]", svc2.approval_status(p2["approval_id"]))
    reset_ids()
    svc3 = service()
    p3 = svc3._issue_approval(call)
    asyncio.run(svc3.approve(p3["approval_id"], approved_by=USER))
    emit("deny[approved]", asyncio.run(svc3.deny(p3["approval_id"])),
         {"call": call_inputs(call)})
    emit("projection[denied_after_approved]", svc3.approval_status(p3["approval_id"]))


# --------------------------------------------------------- 4. check_approval
def check_cases():
    base = make_call()
    # not required: read_file is approval "never"; write_file is "policy" with a
    # None policy callback -> no approval gate and NO approval record issued.
    reset_ids()
    svc = service()
    emit("check[not_required]",
         result_dict(svc._check_approval(
             make_call({"path": "a.txt"}, tool={"name": "read_file", "version": "1.0.0"}),
             spec("read_file"))),
         {"spec": "read_file"})
    emit("check[policy_false_no_issue]", result_dict(svc._check_approval(base, spec("write_file"))),
         {"spec": "write_file"})
    # pending -> approval_required (issues a record)
    reset_ids()
    svc = service()
    emit("check[pending]", result_dict(svc._check_approval(base, spec("delete_path"))),
         {"spec": "delete_path", "call": call_inputs(base)})
    # "policy" + a policy callback returning True also gates (and issues)
    reset_ids()
    svc = ToolService(types.SimpleNamespace(), ToolRegistry(),
                      approval_policy=lambda call, spec: True)
    emit("check[policy_true]",
         result_dict(svc._check_approval(base, spec("write_file"))),
         {"spec": "write_file", "policy": True})
    # valid user approval consumes; the second use of the same ref is rejected
    reset_ids()
    svc = service()
    ref = approval_flow(svc, base)
    emit("ref[user]", ref, {"call": call_inputs(base)})
    emit("check[valid]", result_dict(svc._check_approval(make_call(approval_ref=ref), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": ref})
    emit("check[reused]", result_dict(svc._check_approval(make_call(approval_ref=ref), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": ref})
    emit("check[reused_record_status]", {"status": svc.approval_status(ref["approval_id"])["status"]})
    # changed arguments bind to a different action hash
    reset_ids()
    svc = service()
    ref = approval_flow(svc, base)
    changed = make_call({"path": "other.txt", "if_match": "etag-1"}, approval_ref=ref)
    emit("check[changed_args]", result_dict(svc._check_approval(changed, spec("delete_path"))),
         {"spec": "delete_path", "call": call_inputs(changed)})
    # expired ref
    reset_ids()
    svc = service()
    ref = approval_flow(svc, base)
    CLOCK["now"] = EXPIRED
    emit("check[expired_ref]", result_dict(svc._check_approval(make_call(approval_ref=ref), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": ref})
    CLOCK["now"] = FROZEN
    # corrupt record: approved_at after expires_at (unreachable through approve;
    # pinned so the approved_at <= expires_at branch is exercised)
    reset_ids()
    svc = service()
    ref = approval_flow(svc, base)
    svc._approvals[ref["approval_id"]]["approved_at"] = "2026-01-02T03:09:05.124Z"
    inverted = {**ref, "approved_at": "2026-01-02T03:09:05.124Z"}
    emit("check[inverted_window]",
         result_dict(svc._check_approval(make_call(approval_ref=inverted), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": inverted})
    # forged / malformed refs (unknown id -> no server record)
    reset_ids()
    svc = service()
    forged = {"approval_id": "apr_00000000-0000-0000-0000-0000000000ff", "workspace_id": WS,
              "action_sha256": service_mod._action_hash(base), "approved_by": USER,
              "approved_at": "2026-01-02T03:04:05.123Z", "expires_at": "2099-01-01T00:00:00Z"}
    emit("check[forged]", result_dict(svc._check_approval(make_call(approval_ref=forged), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": forged})
    # The extra/missing-key/wrong-type refs all violate models._validate_approval_ref,
    # so they are unreachable through a validated ToolCall; pinned via
    # object.__setattr__ so the service's own runtime shape check is exercised.
    extra = {**forged, "extra": 1}
    emit("check[extra_key]", result_dict(svc._check_approval(forced_ref(extra), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": extra})
    missing = {k: v for k, v in forged.items() if k != "approved_at"}
    emit("check[missing_key]", result_dict(svc._check_approval(forced_ref(missing), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": missing})
    emit("check[non_dict_ref]", result_dict(svc._check_approval(forced_ref("not-a-dict"), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": "not-a-dict"})
    nonstr = {**forged, "approved_by": 1}
    emit("check[nonstr_approver]", result_dict(svc._check_approval(forced_ref(nonstr), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": nonstr})
    svc_approver = {**forged, "approved_by": SVC}
    emit("check[svc_approver]", result_dict(svc._check_approval(forced_ref(svc_approver), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": svc_approver})
    # The wrong-key-set ref short-circuits BEFORE _action_hash, so arguments that
    # json.dumps cannot serialize (a Python set here) still fail closed as
    # APPROVAL_INVALID instead of raising TypeError. Pins the port's laziness.
    reset_ids()
    svc = service()
    unserializable = forced_ref(extra)
    object.__setattr__(unserializable, "arguments", {"path": "x", "weird": {1, 2}})
    emit("check[unserializable_args]",
         result_dict(svc._check_approval(unserializable, spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": extra,
          "arguments": "<Python set: not JSON serializable>"})
    # workspace / hash / binding mismatches against a real approved record
    reset_ids()
    svc = service()
    ref = approval_flow(svc, base)
    bad_ws = {**ref, "workspace_id": WS2}
    emit("check[workspace_mismatch]",
         result_dict(svc._check_approval(make_call(approval_ref=bad_ws), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": bad_ws})
    bad_hash = {**ref, "action_sha256": "0" * 64}
    emit("check[hash_mismatch]",
         result_dict(svc._check_approval(make_call(approval_ref=bad_hash), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": bad_hash})
    bad_at = {**ref, "approved_at": "2026-01-02T03:04:05.124Z"}
    emit("check[record_binding_mismatch]",
         result_dict(svc._check_approval(make_call(approval_ref=bad_at), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": bad_at})
    # each individual record-vs-ref binding equality is checked, so corrupting
    # ONE stored field (with the ref unchanged) is rejected by that conjunct
    for name, field, corrupt_value in (
            ("check[record_workspace_mismatch]", "workspace_id", WS2),
            ("check[record_hash_mismatch]", "action_sha256", "0" * 64),
            ("check[record_approver_mismatch]", "approved_by", USER2),
            ("check[record_expiry_mismatch]", "expires_at", "2026-01-02T03:10:00.000Z")):
        reset_ids()
        svc = service()
        ref = approval_flow(svc, base)
        svc._approvals[ref["approval_id"]][field] = corrupt_value
        emit(name, result_dict(svc._check_approval(make_call(approval_ref=ref), spec("delete_path"))),
             {"spec": "delete_path", "approval_ref": ref, "corrupt_record_field":
              {field: corrupt_value}})
    # service principal: may not redeem an approval it signed itself, but may
    # redeem a user's approval
    reset_ids()
    svc = service()
    svc_principal = user_principal(USER, kind="service")
    svc_call = make_call(principal=svc_principal)
    ref = approval_flow(svc, svc_call)
    emit("check[service_self_redeem]",
         result_dict(svc._check_approval(
             make_call(principal=svc_principal, approval_ref=ref), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": ref, "principal": svc_principal})
    reset_ids()
    svc = service()
    ref = approval_flow(svc, base, approved_by=USER2)
    emit("check[service_other_user_redeem]",
         result_dict(svc._check_approval(
             make_call(principal=svc_principal, approval_ref=ref), spec("delete_path"))),
         {"spec": "delete_path", "principal": svc_principal, "approval_ref": ref})
    # denied record + a ref that matches every recorded field
    reset_ids()
    svc = service()
    p = svc._issue_approval(base)
    asyncio.run(svc.deny(p["approval_id"]))
    denied_ref = {"approval_id": p["approval_id"], "workspace_id": p["workspace_id"],
                  "action_sha256": p["action_sha256"], "approved_by": USER,
                  "approved_at": "2026-01-02T03:04:05.123Z", "expires_at": p["expires_at"]}
    emit("check[denied_record]",
         result_dict(svc._check_approval(make_call(approval_ref=denied_ref), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": denied_ref})
    # a ref whose timestamps cannot be parsed fails closed
    reset_ids()
    svc = service()
    p = svc._issue_approval(base)
    asyncio.run(svc.deny(p["approval_id"]))
    unparseable = {"approval_id": p["approval_id"], "workspace_id": p["workspace_id"],
                   "action_sha256": p["action_sha256"], "approved_by": USER,
                   "approved_at": "2026-01-02T03:04:05", "expires_at": p["expires_at"]}
    emit("check[unparseable_time]",
         result_dict(svc._check_approval(forced_ref(unparseable), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": unparseable})
    # ...and the same ref shape against a record whose stored approved_at is
    # itself unparseable: the record binding matches, so the parse branch is the
    # one that rejects (fail closed, still APPROVAL_INVALID).
    reset_ids()
    svc = service()
    ref = approval_flow(svc, base)
    svc._approvals[ref["approval_id"]]["approved_at"] = "2026-01-02T03:04:05"
    corrupt = {**ref, "approved_at": "2026-01-02T03:04:05"}
    emit("check[unparseable_record_time]",
         result_dict(svc._check_approval(forced_ref(corrupt), spec("delete_path"))),
         {"spec": "delete_path", "approval_ref": corrupt})


# -------------------------------------------------- 5. approve/deny/status
def lifecycle_cases():
    base = make_call()
    reset_ids()
    svc = service()
    p = svc._issue_approval(base)
    emit("approve[unknown]", call_error(lambda: asyncio.run(
        svc.approve("apr_00000000-0000-0000-0000-0000000000ff", approved_by=USER))))
    emit("approve[svc_approver]", call_error(
        lambda: asyncio.run(svc.approve(p["approval_id"], approved_by=SVC))))
    emit("approve[chn_approver]", call_error(
        lambda: asyncio.run(svc.approve(p["approval_id"], approved_by=CHN))))
    emit("approve[bad_approver]", call_error(
        lambda: asyncio.run(svc.approve(p["approval_id"], approved_by="nope"))))
    asyncio.run(svc.deny(p["approval_id"]))
    emit("approve[not_pending_denied]", call_error(
        lambda: asyncio.run(svc.approve(p["approval_id"], approved_by=USER))))
    reset_ids()
    svc = service()
    p = svc._issue_approval(base)
    emit("approve[ok]", call_error(lambda: asyncio.run(svc.approve(p["approval_id"], approved_by=USER))))
    emit("approve[twice]", call_error(
        lambda: asyncio.run(svc.approve(p["approval_id"], approved_by=USER))))
    # expired pending approval
    reset_ids()
    svc = service()
    p = svc._issue_approval(base)
    CLOCK["now"] = EXPIRED
    emit("approve[expired]", call_error(
        lambda: asyncio.run(svc.approve(p["approval_id"], approved_by=USER))))
    # precedence: the approver identity is checked BEFORE the expiry
    reset_ids()
    svc = service()
    p = svc._issue_approval(base)
    CLOCK["now"] = EXPIRED
    emit("approve[expired_bad_approver]", call_error(
        lambda: asyncio.run(svc.approve(p["approval_id"], approved_by="nope"))))
    CLOCK["now"] = FROZEN
    # deny matrix
    reset_ids()
    svc = service()
    emit("deny[unknown]", call_error(
        lambda: asyncio.run(svc.deny("apr_00000000-0000-0000-0000-0000000000ff"))))
    p = svc._issue_approval(base)
    asyncio.run(svc.deny(p["approval_id"]))
    emit("deny[twice]", call_error(lambda: asyncio.run(svc.deny(p["approval_id"]))))
    reset_ids()
    svc = service()
    p = svc._issue_approval(base)
    ref = asyncio.run(svc.approve(p["approval_id"], approved_by=USER))
    svc._check_approval(make_call(approval_ref=ref), spec("delete_path"))  # consumes
    emit("deny[after_consume]", call_error(lambda: asyncio.run(svc.deny(p["approval_id"]))))
    emit("status[unknown]", call_error(
        lambda: svc.approval_status("apr_00000000-0000-0000-0000-0000000000ff")))
    emit("status[consumed]", call_error(lambda: svc.approval_status(p["approval_id"])))
    # denial is also possible while approved (not yet consumed)
    reset_ids()
    svc = service()
    p = svc._issue_approval(base)
    asyncio.run(svc.approve(p["approval_id"], approved_by=USER))
    emit("deny[after_approve]", call_error(lambda: asyncio.run(svc.deny(p["approval_id"]))))
    emit("status[denied]", call_error(lambda: svc.approval_status(p["approval_id"])))


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform,
                    "frozen_now": isoTs(FROZEN), "expired_now": isoTs(EXPIRED)})
    emit("router_status", {k: v for k, v in sorted(_ERROR_STATUS.items())})
    emit("approval_required_status", {"status": _ERROR_STATUS.get("APPROVAL_REQUIRED", 500)})
    hash_cases()
    issue_cases()
    projection_cases()
    check_cases()
    lifecycle_cases()


if __name__ == "__main__":
    main()