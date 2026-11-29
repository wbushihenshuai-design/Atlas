"""Tool execution owner: scopes, approvals, deadlines, idempotency and cancellation."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from services.artifacts.models import ArtifactError
from services.tools.legacy import LegacyAdapter, legacy_projection, validate_arguments
from services.tools.models import (ToolCall, ToolError, ToolResult, ToolSpec, new_id, parse_rfc3339,
                                   result_for, utc_now)
from services.tools.registry import ToolRegistry

_USR_PATTERN = re.compile(r"^usr_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _parse_time(value: str) -> datetime:
    try:
        return parse_rfc3339(value)
    except ToolError:
        raise ToolError("VALIDATION_FAILED", "deadline_at and approval timestamps must be RFC 3339 UTC") from None


def _fingerprint(call: ToolCall) -> str:
    value = {"run_id": call.run_id, "workspace_id": call.workspace_id,
             "tool": call.tool, "arguments": call.arguments}
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _action_hash(call: ToolCall) -> str:
    value = {"workspace_id": call.workspace_id, "tool": call.tool, "arguments": call.arguments}
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass
class _CallRecord:
    call: ToolCall
    fingerprint: str
    key: tuple[str, str, str, str]
    cancel_event: threading.Event = field(default_factory=threading.Event)
    task: Optional[asyncio.Task] = None
    result: Optional[ToolResult] = None
    started_at: str = field(default_factory=utc_now)


class ToolService:
    def __init__(self, adapter: LegacyAdapter, registry: Optional[ToolRegistry] = None, *,
                 approval_policy: Optional[Callable[[ToolCall, ToolSpec], bool]] = None,
                 approval_ttl_seconds: int = 300):
        if approval_ttl_seconds < 1:
            raise ValueError("approval_ttl_seconds must be positive")
        self.adapter = adapter
        self.registry = registry or ToolRegistry()
        self.approval_policy = approval_policy
        self.approval_ttl_seconds = approval_ttl_seconds
        self._records: dict[tuple[str, str, str, str], _CallRecord] = {}
        self._calls: dict[str, _CallRecord] = {}
        self._used_approvals: set[str] = set()
        self._approvals: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    def _check_scopes(self, call: ToolCall, spec: ToolSpec) -> None:
        scopes = call.principal.get("scopes")
        principal_id = call.principal.get("principal_id", "")
        if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
            raise ToolError("UNAUTHENTICATED", "principal scopes are missing")
        if call.principal.get("kind") not in ("user", "service", "channel") or not principal_id:
            raise ToolError("UNAUTHENTICATED", "principal identity is invalid")
        required = {"tools:execute", *spec.permissions["required_scopes"]}
        # Exact scope matching only: the contract grammar has no bare super-token,
        # and `domain:*` is not implicitly expanded (conservative default).
        if not required.issubset(set(scopes)):
            raise ToolError("FORBIDDEN", "principal lacks a required tool scope",
                            details={"required": sorted(required)})

    def _approval_required(self, call: ToolCall, spec: ToolSpec) -> bool:
        return spec.approval == "always" or (
            spec.approval == "policy" and self.approval_policy is not None and self.approval_policy(call, spec))

    def _issue_approval(self, call: ToolCall) -> dict[str, Any]:
        """Create (or reuse) a pending server-side approval bound to this exact action.

        Only a record issued here can later become a valid ApprovalRef, so a caller
        cannot forge an approval by recomputing the action hash (G0 #6).
        """
        action_sha256 = _action_hash(call)
        now = datetime.now(timezone.utc)
        for record in self._approvals.values():
            if (record["status"] == "pending" and record["workspace_id"] == call.workspace_id
                    and record["action_sha256"] == action_sha256
                    and _parse_time(record["expires_at"]) > now):
                return self._approval_projection(record)
        approval_id = new_id("apr")
        record = {
            "approval_id": approval_id, "workspace_id": call.workspace_id,
            "action_sha256": action_sha256, "tool": dict(call.tool), "arguments": copy.deepcopy(call.arguments),
            "status": "pending", "created_at": utc_now(),
            "expires_at": (now + timedelta(seconds=self.approval_ttl_seconds)).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "approved_by": None, "approved_at": None,
        }
        self._approvals[approval_id] = record
        return self._approval_projection(record)

    @staticmethod
    def _approval_projection(record: dict[str, Any]) -> dict[str, Any]:
        projection = {"approval_id": record["approval_id"], "workspace_id": record["workspace_id"],
                      "action_sha256": record["action_sha256"], "tool": dict(record["tool"]),
                      "arguments": copy.deepcopy(record["arguments"]), "status": record["status"],
                      "created_at": record["created_at"], "expires_at": record["expires_at"]}
        # Additive: once a human has approved, the run owner polls this projection to
        # rebuild the ApprovalRef and retry the call. It needs the approver identity
        # and timestamp; without them run refuses to forge a ref and waits to its
        # deadline. pending/denied records keep the original eight-key shape.
        if record["status"] in ("approved", "consumed"):
            projection["approved_by"] = record["approved_by"]
            projection["approved_at"] = record["approved_at"]
        return projection

    def _check_approval(self, call: ToolCall, spec: ToolSpec) -> Optional[ToolResult]:
        if not self._approval_required(call, spec):
            return None
        approval = call.approval_ref
        if approval is None:
            pending = self._issue_approval(call)
            return result_for(call, status="approval_required", text="ERROR: 该工具调用需要真人审批",
                              error=ToolError("APPROVAL_REQUIRED", "a single-action human approval is required",
                                              details={"approval_id": pending["approval_id"],
                                                       "action_sha256": pending["action_sha256"],
                                                       "workspace_id": pending["workspace_id"],
                                                       "expires_at": pending["expires_at"]}),
                              effect_outcome="none")
        fields = {"approval_id", "workspace_id", "action_sha256", "approved_by", "approved_at", "expires_at"}
        valid = isinstance(approval, dict) and set(approval) == fields
        if valid:
            valid = (approval["workspace_id"] == call.workspace_id and
                     approval["action_sha256"] == _action_hash(call) and
                     str(approval["approved_by"]).startswith("usr_") and
                     approval["approval_id"] not in self._used_approvals)
        if valid and call.principal["kind"] == "service":
            valid = approval["approved_by"] != call.principal["principal_id"]
        record = self._approvals.get(approval["approval_id"]) if valid else None
        if valid:
            valid = (record is not None and record["status"] == "approved" and
                     record["workspace_id"] == approval["workspace_id"] and
                     record["action_sha256"] == approval["action_sha256"] and
                     record["approved_by"] == approval["approved_by"] and
                     record["approved_at"] == approval["approved_at"] and
                     record["expires_at"] == approval["expires_at"])
        if valid:
            try:
                approved_at = _parse_time(approval["approved_at"])
                expires_at = _parse_time(approval["expires_at"])
                valid = approved_at <= expires_at and datetime.now(timezone.utc) < expires_at
            except ToolError:
                valid = False
        if not valid:
            return result_for(call, status="failed", text="ERROR: 审批无效、过期、已使用或动作已变化",
                              error=ToolError("APPROVAL_INVALID", "approval is expired, reused, or bound to a different action"),
                              effect_outcome="none")
        self._used_approvals.add(approval["approval_id"])
        record["status"] = "consumed"
        return None

    async def approve(self, approval_id: str, *, approved_by: str) -> dict[str, Any]:
        """Single-action human approval. ``approved_by`` must be the authenticated user principal."""
        async with self._lock:
            record = self._approvals.get(approval_id)
            if record is None:
                raise ToolError("NOT_FOUND", "approval does not exist")
            if not isinstance(approved_by, str) or not _USR_PATTERN.fullmatch(approved_by):
                raise ToolError("APPROVAL_INVALID", "only a user principal may approve a tool action")
            if record["status"] != "pending":
                raise ToolError("APPROVAL_INVALID", "approval is not pending")
            if datetime.now(timezone.utc) >= _parse_time(record["expires_at"]):
                raise ToolError("APPROVAL_INVALID", "approval request has expired")
            record["status"] = "approved"
            record["approved_by"] = approved_by
            record["approved_at"] = utc_now()
            return {"approval_id": approval_id, "workspace_id": record["workspace_id"],
                    "action_sha256": record["action_sha256"], "approved_by": approved_by,
                    "approved_at": record["approved_at"], "expires_at": record["expires_at"]}

    async def deny(self, approval_id: str) -> dict[str, Any]:
        async with self._lock:
            record = self._approvals.get(approval_id)
            if record is None:
                raise ToolError("NOT_FOUND", "approval does not exist")
            if record["status"] not in ("pending", "approved"):
                raise ToolError("APPROVAL_INVALID", "approval can no longer be denied")
            record["status"] = "denied"
            return {"approval_id": approval_id, "status": "denied"}

    def approval_status(self, approval_id: str) -> dict[str, Any]:
        record = self._approvals.get(approval_id)
        if record is None:
            raise ToolError("NOT_FOUND", "approval does not exist")
        return self._approval_projection(record)

    @staticmethod
    def _artifact_error(error: ArtifactError) -> ToolError:
        legacy = {
            "FORBIDDEN": "ERROR: 路径越界（仅允许 workspace 内）",
            "NOT_FOUND": "ERROR: 文件或目录不存在",
            "REVISION_CONFLICT": "ERROR: ETag/revision 冲突，请重读最新文件",
            "PRECONDITION_REQUIRED": "ERROR: 此操作必须提供 If-Match",
            "EDIT_NO_MATCH": "ERROR: 未找到待替换的原文（old_string 必须逐字匹配，含缩进）",
            "QUOTA_EXCEEDED": "ERROR: workspace 配额不足",
        }.get(error.code)
        if error.code == "EDIT_NOT_UNIQUE":
            count = error.details.get("matches", "多")
            legacy = f"ERROR: 原文出现 {count} 次，需 replace_all=true 或给出更长的唯一片段"
        return ToolError(error.code, error.message, retryable=error.retryable,
                         details=error.details, legacy_text=legacy)

    @staticmethod
    def _side_effecting(spec: ToolSpec) -> bool:
        return spec.risk in ("write", "destructive", "privileged")

    async def _run(self, record: _CallRecord, spec: ToolSpec) -> ToolResult:
        call = record.call
        started_at = record.started_at
        try:
            remaining = int((_parse_time(call.deadline_at) - datetime.now(timezone.utc)).total_seconds() * 1000)
            timeout_ms = min(call.timeout_ms, spec.timeout_ms["maximum"], remaining)
            if timeout_ms <= 0:
                raise ToolError("DEADLINE_EXCEEDED", "tool deadline has already elapsed")
            worker = asyncio.create_task(asyncio.to_thread(
                self.adapter.execute, call, spec, timeout_ms=timeout_ms, cancel_event=record.cancel_event))
            try:
                result = await asyncio.wait_for(asyncio.shield(worker), timeout=timeout_ms / 1000 + 0.25)
            except asyncio.TimeoutError:
                record.cancel_event.set()
                worker.add_done_callback(lambda task: task.exception() if not task.cancelled() else None)
                unknown = self._side_effecting(spec)
                return result_for(call, status="indeterminate" if unknown else "failed", started_at=started_at,
                                  text="ERROR: 工具执行超时，执行结果需要查询，禁止盲重放" if unknown else "ERROR: 工具执行超时",
                                  error=ToolError("DEADLINE_EXCEEDED", "tool execution exceeded its effective deadline"),
                                  effect_outcome="unknown" if unknown else "none", retry_safe=not unknown)
            if record.cancel_event.is_set() and result.status == "succeeded":
                unknown = self._side_effecting(spec)
                result.status = "cancelled"
                result.effect = {"outcome": "unknown" if unknown else "none", "retry_safe": False}
                result.error = {"code": "CANCELLED", "message": "cancellation raced with tool completion",
                                "retryable": False, "request_id": call.request_id, "run_id": call.run_id}
            return result
        except ArtifactError as exc:
            error = self._artifact_error(exc)
            return result_for(call, status="failed", started_at=started_at, text=error.legacy_text or f"ERROR: {error.message}",
                              error=error, retry_safe=not self._side_effecting(spec))
        except ToolError as exc:
            cancelled = exc.code == "CANCELLED"
            unknown = exc.effect_outcome == "unknown" and self._side_effecting(spec)
            status = "cancelled" if cancelled else ("indeterminate" if unknown else "failed")
            return result_for(call, status=status, started_at=started_at,
                              text=exc.legacy_text or f"ERROR: {exc.message}", error=exc,
                              effect_outcome="unknown" if unknown else "none",
                              retry_safe=False if unknown else not self._side_effecting(spec))
        except Exception:
            unknown = self._side_effecting(spec)
            error = ToolError("INTERNAL", "tool executor failed without a reliable outcome")
            return result_for(call, status="indeterminate" if unknown else "failed", started_at=started_at,
                              text="ERROR: 工具内部失败，副作用结果未知" if unknown else "ERROR: 工具内部失败",
                              error=error, effect_outcome="unknown" if unknown else "none")

    async def execute(self, value: ToolCall | dict[str, Any]) -> ToolResult:
        call = value if isinstance(value, ToolCall) else ToolCall.from_dict(value)
        spec = self.registry.get(call.tool["name"], call.tool["version"])
        self._check_scopes(call, spec)
        validate_arguments(spec, call.arguments)
        fingerprint = _fingerprint(call)
        principal_id = call.principal["principal_id"]
        key = (principal_id, call.workspace_id, spec.name, call.idempotency_key)
        async with self._lock:
            existing = self._records.get(key)
            if existing is not None:
                if existing.fingerprint != fingerprint:
                    return result_for(call, status="failed", text="ERROR: 幂等键已用于不同请求",
                                      error=ToolError("IDEMPOTENCY_KEY_REUSED", "idempotency key belongs to a different request"))
                if existing.result is not None:
                    replay = copy.deepcopy(existing.result)
                    replay.replayed = True
                    return replay
                record = existing
            elif call.attempt > 1:
                return result_for(call, status="indeterminate", text="ERROR: 原调用结果未知，禁止盲重放",
                                  error=ToolError("TOOL_OUTCOME_UNKNOWN", "no prior call record exists for this retry attempt"),
                                  effect_outcome="unknown")
            else:
                by_id = self._calls.get(call.call_id)
                if by_id is not None and by_id.fingerprint != fingerprint:
                    return result_for(call, status="failed", error=ToolError("CONFLICT", "call_id is already in use"))
                approval_result = self._check_approval(call, spec)
                if approval_result is not None:
                    return approval_result
                record = _CallRecord(call=call, fingerprint=fingerprint, key=key)
                self._records[key] = record
                self._calls[call.call_id] = record
                record.task = asyncio.create_task(self._run(record, spec))
        result = await asyncio.shield(record.task)
        if record.result is None:
            record.result = result
        if existing is not None:
            result = copy.deepcopy(result)
            result.replayed = True
        return result

    async def cancel(self, call_id: str) -> dict[str, Any]:
        async with self._lock:
            record = self._calls.get(call_id)
            if record is None:
                raise ToolError("NOT_FOUND", "tool call does not exist")
            record.cancel_event.set()
            return {"call_id": call_id, "cancel_requested": True,
                    "finished": record.result is not None,
                    "repeated": record.result is not None or record.cancel_event.is_set()}

    def get(self, call_id: str) -> dict[str, Any]:
        record = self._calls.get(call_id)
        if record is None:
            raise ToolError("NOT_FOUND", "tool call does not exist")
        if record.result is None:
            return {"call_id": call_id, "status": "running", "started_at": record.started_at,
                    "attempt": record.call.attempt}
        return record.result.to_dict()

    async def execute_legacy(self, name: str, arguments: dict[str, Any], *, workspace_id: str, run_id: str,
                             principal: dict[str, Any], timeout_ms: int = 20000,
                             approval_ref: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        call = ToolCall.create(name=name, arguments=arguments, workspace_id=workspace_id, run_id=run_id,
                               principal=principal, timeout_ms=timeout_ms, approval_ref=approval_ref)
        result = await self.execute(call)
        return {"name": name, "result": legacy_projection(result), "call_id": call.call_id,
                "status": result.status, "effect": result.effect, "error": result.error}
