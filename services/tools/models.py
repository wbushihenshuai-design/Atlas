"""Tool contract models and public errors, independent of HTTP frameworks."""
from __future__ import annotations

import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

_ID_PATTERNS = {
    "call_id": r"^call_[0-9a-f-]{36}$",
    "request_id": r"^req_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    "run_id": r"^run_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    "workspace_id": r"^ws_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
}
_PRINCIPAL_ID_PATTERN = r"^(usr|svc|chn)_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
_SCOPE_PATTERN = r"^[a-z][a-z0-9_.-]*:[a-z][a-z0-9_.*-]*$"
_APPROVAL_ID_PATTERN = r"^apr_[0-9a-f-]{36}$"
_SHA256_PATTERN = r"^[0-9a-f]{64}$"
_APPROVAL_FIELDS = {"approval_id", "workspace_id", "action_sha256", "approved_by", "approved_at", "expires_at"}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4()}"


def parse_rfc3339(value: Any) -> datetime:
    """Contract timestamps are RFC 3339 with an explicit offset; naive values are rejected."""
    if not isinstance(value, str):
        raise ToolError("VALIDATION_FAILED", "timestamp must be an RFC 3339 UTC string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ToolError("VALIDATION_FAILED", "timestamp must be an RFC 3339 UTC string") from None
    if parsed.tzinfo is None:
        raise ToolError("VALIDATION_FAILED", "timestamp must carry an explicit UTC offset")
    return parsed.astimezone(timezone.utc)


class ToolError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False,
                 details: Optional[dict[str, Any]] = None, legacy_text: Optional[str] = None,
                 effect_outcome: str = "none"):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details or {}
        self.legacy_text = legacy_text
        # "unknown" marks an ambiguous failure whose side effects cannot be ruled out;
        # the service turns it into status=indeterminate for side-effecting tools.
        self.effect_outcome = effect_outcome


@dataclass(frozen=True)
class ToolSpec:
    name: str
    version: str
    owner: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    risk: str
    idempotency: str
    timeout_ms: dict[str, int]
    permissions: dict[str, Any]
    approval: str
    legacy: Optional[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    request_id: str
    run_id: str
    workspace_id: str
    principal: dict[str, Any]
    tool: dict[str, str]
    arguments: dict[str, Any]
    idempotency_key: str
    deadline_at: str
    timeout_ms: int
    attempt: int = 1
    approval_ref: Optional[dict[str, Any]] = None

    def __post_init__(self) -> None:
        for name, pattern in _ID_PATTERNS.items():
            if not re.fullmatch(pattern, getattr(self, name) or ""):
                raise ToolError("VALIDATION_FAILED", f"{name} is not a contract identifier")
        if not re.fullmatch(r"[a-z][a-z0-9_]*", self.tool.get("name", "")):
            raise ToolError("VALIDATION_FAILED", "invalid tool name")
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", self.tool.get("version", "")):
            raise ToolError("VALIDATION_FAILED", "invalid tool version")
        if not isinstance(self.arguments, dict) or not isinstance(self.principal, dict):
            raise ToolError("VALIDATION_FAILED", "arguments and principal must be objects")
        self._validate_principal()
        parse_rfc3339(self.deadline_at)
        if self.approval_ref is not None:
            self._validate_approval_ref()
        if not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", self.idempotency_key or ""):
            raise ToolError("VALIDATION_FAILED", "invalid idempotency key")
        if not isinstance(self.timeout_ms, int) or isinstance(self.timeout_ms, bool) or self.timeout_ms < 1:
            raise ToolError("VALIDATION_FAILED", "timeout_ms must be a positive integer")
        if not isinstance(self.attempt, int) or isinstance(self.attempt, bool) or self.attempt < 1:
            raise ToolError("VALIDATION_FAILED", "attempt must be a positive integer")

    def _validate_principal(self) -> None:
        """common.schema.json#/$defs/Principal, including additionalProperties: false.

        A bare "*" scope is rejected: the contract scope grammar is domain:action and
        G0 forbids a shared super-token. Wildcards are only legal in the action part
        and are matched literally (no implicit expansion) by the service.
        """
        principal = self.principal
        if set(principal) != {"principal_id", "kind", "scopes"}:
            raise ToolError("VALIDATION_FAILED", "principal fields do not match the contract")
        if not isinstance(principal["principal_id"], str) or not re.fullmatch(
                _PRINCIPAL_ID_PATTERN, principal["principal_id"]):
            raise ToolError("VALIDATION_FAILED", "principal_id is not a contract identifier")
        if principal["kind"] not in ("user", "service", "channel"):
            raise ToolError("VALIDATION_FAILED", "principal kind is invalid")
        scopes = principal["scopes"]
        if not isinstance(scopes, list) or len(set(scopes)) != len(scopes):
            raise ToolError("VALIDATION_FAILED", "principal scopes must be a unique list")
        for scope in scopes:
            if not isinstance(scope, str) or not re.fullmatch(_SCOPE_PATTERN, scope):
                raise ToolError("VALIDATION_FAILED", "principal scope does not match the contract grammar")

    def _validate_approval_ref(self) -> None:
        approval = self.approval_ref
        if not isinstance(approval, dict) or set(approval) != _APPROVAL_FIELDS:
            raise ToolError("VALIDATION_FAILED", "approval_ref fields do not match the contract")
        if not re.fullmatch(_APPROVAL_ID_PATTERN, approval["approval_id"] or ""):
            raise ToolError("VALIDATION_FAILED", "approval_id is not a contract identifier")
        if not re.fullmatch(_ID_PATTERNS["workspace_id"], approval["workspace_id"] or ""):
            raise ToolError("VALIDATION_FAILED", "approval workspace_id is not a contract identifier")
        if not re.fullmatch(_SHA256_PATTERN, approval["action_sha256"] or ""):
            raise ToolError("VALIDATION_FAILED", "approval action_sha256 must be lowercase hex")
        if not re.fullmatch(_PRINCIPAL_ID_PATTERN, approval["approved_by"] or ""):
            raise ToolError("VALIDATION_FAILED", "approval approved_by is not a contract identifier")
        parse_rfc3339(approval["approved_at"])
        parse_rfc3339(approval["expires_at"])

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "ToolCall":
        if not isinstance(value, dict):
            raise ToolError("VALIDATION_FAILED", "ToolCall must be an object")
        fields = set(cls.__dataclass_fields__)
        unknown = set(value) - fields
        missing = fields - set(value)
        if unknown or missing:
            raise ToolError("VALIDATION_FAILED", "ToolCall fields do not match the contract",
                            details={"unknown": sorted(unknown), "missing": sorted(missing)})
        return cls(**value)

    @classmethod
    def create(cls, *, name: str, arguments: dict[str, Any], workspace_id: str, run_id: str,
               principal: dict[str, Any], version: str = "1.0.0", timeout_ms: int = 20000,
               idempotency_key: Optional[str] = None, approval_ref: Optional[dict[str, Any]] = None,
               attempt: int = 1) -> "ToolCall":
        call_id = new_id("call")
        return cls(
            call_id=call_id, request_id=new_id("req"), run_id=run_id, workspace_id=workspace_id,
            principal=principal, tool={"name": name, "version": version}, arguments=arguments,
            idempotency_key=idempotency_key or f"{run_id}:{call_id}",
            deadline_at=(datetime.now(timezone.utc) + timedelta(milliseconds=timeout_ms)).isoformat().replace("+00:00", "Z"),
            timeout_ms=timeout_ms, attempt=attempt, approval_ref=approval_ref,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ToolResult:
    call_id: str
    run_id: str
    status: str
    output: Any
    artifacts: list[dict[str, Any]]
    error: Optional[dict[str, Any]]
    started_at: str
    finished_at: str
    attempt: int
    replayed: bool
    effect: dict[str, Any]
    truncation: Optional[dict[str, Any]]
    text: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        if self.text is None:
            value.pop("text", None)
        return value


def public_error(call: ToolCall, error: ToolError) -> dict[str, Any]:
    result = {"code": error.code, "message": error.message, "retryable": error.retryable,
              "request_id": call.request_id, "run_id": call.run_id}
    if error.details:
        result["details"] = error.details
    return result


def result_for(call: ToolCall, *, status: str, output: Any = None, text: Optional[str] = None,
               error: Optional[ToolError] = None, artifacts: Optional[list[dict[str, Any]]] = None,
               started_at: Optional[str] = None, effect_outcome: str = "none", retry_safe: bool = False,
               truncation: Optional[dict[str, Any]] = None) -> ToolResult:
    return ToolResult(
        call_id=call.call_id, run_id=call.run_id, status=status, output={} if output is None else output,
        artifacts=artifacts or [], error=public_error(call, error) if error else None,
        started_at=started_at or utc_now(), finished_at=utc_now(), attempt=call.attempt,
        replayed=False, effect={"outcome": effect_outcome, "retry_safe": retry_safe},
        truncation=truncation, text=text,
    )
