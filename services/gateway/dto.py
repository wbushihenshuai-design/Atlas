"""Pydantic mirrors of the frozen contract schemas (additionalProperties: false).

Validation failures are remapped to HTTP 400 ``VALIDATION_FAILED`` by the
gateway (contracts/README.md error table), never FastAPI's default 422.
Only DTO shapes live here — no domain logic, no other service internals.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from services.gateway.errors import (
    APPROVAL_ID_RE,
    ARTIFACT_ID_RE,
    CALL_ID_RE,
    CANDIDATE_ID_RE,
    EMBEDDING_PROFILE_RE,
    EVENT_ID_RE,
    MEMORY_ID_RE,
    PRINCIPAL_ID_RE,
    REQUEST_ID_RE,
    RUN_ID_RE,
    SCOPE_RE,
    SEMVER_RE,
    SESSION_ID_RE,
    SHA256_RE,
    TOOL_NAME_RE,
    WORKSPACE_ID_RE,
)

ReasoningEffort = Literal["minimal", "low", "medium", "high"]
MemoryKind = Literal["fact", "preference", "task", "episode"]
SearchMode = Literal["keyword", "semantic", "hybrid"]


def _check_rfc3339(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        raise ValueError("must be an RFC 3339 date-time string") from None
    if parsed.tzinfo is None:
        raise ValueError("must be an RFC 3339 date-time with timezone (UTC)")
    return value


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PrincipalModel(StrictModel):
    principal_id: str = Field(pattern=PRINCIPAL_ID_RE.pattern)
    kind: Literal["user", "service", "channel"]
    scopes: list[str] = Field(default_factory=list)

    @field_validator("scopes")
    @classmethod
    def _scopes(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("scopes must be unique")
        for scope in value:
            if not SCOPE_RE.fullmatch(scope):
                raise ValueError(f"invalid scope: {scope}")
        return value


class ModelToolCallModel(StrictModel):
    id: str = Field(min_length=1)
    name: str = Field(pattern=TOOL_NAME_RE.pattern)
    arguments_json: str


class ModelMessageModel(StrictModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    reasoning_content: str | None = None
    tool_calls: list[ModelToolCallModel] | None = None
    tool_call_id: str | None = None
    name: str | None = None


class ModelSelectionModel(StrictModel):
    name: str = Field(min_length=1)
    reasoning_effort: ReasoningEffort | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)


class ToolPolicyModel(StrictModel):
    allowed_tools: list[str]
    approval_policy: Literal["default", "always", "reject_required"]

    @field_validator("allowed_tools")
    @classmethod
    def _tools(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("allowed_tools must be unique")
        for name in value:
            if not TOOL_NAME_RE.fullmatch(name):
                raise ValueError(f"invalid tool name: {name}")
        return value


class BudgetModel(StrictModel):
    deadline_at: str
    max_elapsed_ms: int = Field(ge=1000, le=3_600_000)
    max_steps: int = Field(ge=1, le=100)
    max_tool_calls: int = Field(ge=0, le=200)
    max_input_tokens: int | None = Field(default=None, ge=1)
    max_output_tokens: int = Field(ge=1)
    max_cost_microusd: int | None = Field(default=None, ge=0)

    @field_validator("deadline_at")
    @classmethod
    def _deadline(cls, value: str) -> str:
        return _check_rfc3339(value)  # type: ignore[return-value]


class ClientModel(StrictModel):
    name: str = Field(min_length=1)
    version: str = Field(min_length=1)
    channel: str | None = None


class RunSpecModel(StrictModel):
    spec_version: Literal["1.0"]
    request_id: str = Field(pattern=REQUEST_ID_RE.pattern)
    workspace_id: str = Field(pattern=WORKSPACE_ID_RE.pattern)
    principal: PrincipalModel
    run_id: str = Field(pattern=RUN_ID_RE.pattern)
    parent_run_id: str | None = Field(default=None, pattern=RUN_ID_RE.pattern)
    session_id: str = Field(pattern=SESSION_ID_RE.pattern)
    messages: list[ModelMessageModel] = Field(min_length=1)
    model: ModelSelectionModel
    tool_policy: ToolPolicyModel
    budget: BudgetModel
    idempotency_key: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    feature_flags: dict[str, bool]
    client: ClientModel


class ApprovalRefModel(StrictModel):
    approval_id: str = Field(pattern=APPROVAL_ID_RE.pattern)
    workspace_id: str = Field(pattern=WORKSPACE_ID_RE.pattern)
    action_sha256: str = Field(pattern=SHA256_RE.pattern)
    approved_by: str = Field(pattern=PRINCIPAL_ID_RE.pattern)
    approved_at: str
    expires_at: str

    @field_validator("approved_at", "expires_at")
    @classmethod
    def _times(cls, value: str) -> str:
        return _check_rfc3339(value)  # type: ignore[return-value]


class ToolSelectionModel(StrictModel):
    name: str = Field(pattern=TOOL_NAME_RE.pattern)
    version: str = Field(pattern=SEMVER_RE.pattern)


class ToolCallModel(StrictModel):
    call_id: str = Field(pattern=CALL_ID_RE.pattern)
    request_id: str = Field(pattern=REQUEST_ID_RE.pattern)
    run_id: str = Field(pattern=RUN_ID_RE.pattern)
    workspace_id: str = Field(pattern=WORKSPACE_ID_RE.pattern)
    principal: PrincipalModel
    tool: ToolSelectionModel
    arguments: dict[str, Any]
    idempotency_key: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    deadline_at: str
    timeout_ms: int = Field(ge=1)
    attempt: int = Field(ge=1)
    approval_ref: ApprovalRefModel | None = None

    @field_validator("deadline_at")
    @classmethod
    def _deadline(cls, value: str) -> str:
        return _check_rfc3339(value)  # type: ignore[return-value]


class MemoryFiltersModel(StrictModel):
    kinds: list[MemoryKind]
    session_id: str | None = Field(pattern=SESSION_ID_RE.pattern)
    include_expired: Literal[False]

    @field_validator("kinds")
    @classmethod
    def _kinds(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("kinds must be unique")
        return value


class MemorySearchModel(StrictModel):
    workspace_id: str = Field(pattern=WORKSPACE_ID_RE.pattern)
    query: str = Field(min_length=1, max_length=4096)
    mode: SearchMode
    limit: int = Field(default=5, ge=1, le=50)
    embedding_profile_id: str | None = Field(default=None, pattern=EMBEDDING_PROFILE_RE.pattern)
    filters: MemoryFiltersModel


class MemoryCreateModel(StrictModel):
    workspace_id: str = Field(pattern=WORKSPACE_ID_RE.pattern)
    owner_principal_id: str = Field(pattern=PRINCIPAL_ID_RE.pattern)
    kind: MemoryKind
    text: str = Field(min_length=1, max_length=32768)
    visibility: Literal["principal", "workspace"] = "principal"
    session_id: str | None = Field(default=None, pattern=SESSION_ID_RE.pattern)
    source_run_id: str | None = Field(default=None, pattern=RUN_ID_RE.pattern)
    expires_at: str | None = None

    @field_validator("expires_at")
    @classmethod
    def _expires(cls, value: str | None) -> str | None:
        return _check_rfc3339(value)


class MemoryPatchModel(StrictModel):
    kind: MemoryKind | None = None
    text: str | None = Field(default=None, min_length=1, max_length=32768)
    visibility: Literal["principal", "workspace"] | None = None
    expires_at: str | None = None

    @field_validator("expires_at")
    @classmethod
    def _expires(cls, value: str | None) -> str | None:
        return _check_rfc3339(value)


class CandidateCreateModel(StrictModel):
    """Additive M2 candidate surface (G0: 自动记忆先入候选); mirrors memory owner DTO."""

    workspace_id: str = Field(pattern=WORKSPACE_ID_RE.pattern)
    kind: MemoryKind
    text: str = Field(min_length=1, max_length=16384)
    session_id: str | None = Field(default=None, pattern=SESSION_ID_RE.pattern)
    source_run_id: str | None = Field(default=None, pattern=RUN_ID_RE.pattern)


class CandidateCorrectModel(StrictModel):
    text: str = Field(min_length=1, max_length=16384)


class CandidateApproveModel(StrictModel):
    visibility: Literal["principal", "workspace"] = "principal"


class CancelBodyModel(StrictModel):
    reason: str = Field(default="", max_length=1024)
    deadline_at: str | None = None

    @field_validator("deadline_at")
    @classmethod
    def _deadline(cls, value: str | None) -> str | None:
        return _check_rfc3339(value)


class EmptyBodyModel(StrictModel):
    """For recover / approval actions / preview grants: an empty JSON object."""


# Path-parameter patterns reused by routers.
RUN_ID_PATTERN = RUN_ID_RE.pattern
CALL_ID_PATTERN = CALL_ID_RE.pattern
MEMORY_ID_PATTERN = MEMORY_ID_RE.pattern
CANDIDATE_ID_PATTERN = CANDIDATE_ID_RE.pattern
APPROVAL_ID_PATTERN = APPROVAL_ID_RE.pattern
ARTIFACT_ID_PATTERN = ARTIFACT_ID_RE.pattern
EVENT_ID_PATTERN = EVENT_ID_RE.pattern