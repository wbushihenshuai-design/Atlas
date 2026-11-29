"""Pydantic mirrors of the frozen contract schemas (additionalProperties: false).

Verbatim shapes from contracts/schemas/{common,run-spec,run-result,run-event,
event-envelope,model-gateway,tool-call,tool-result,artifact-ref,memory-search}.
Validation failures are remapped to HTTP 400 ``VALIDATION_FAILED`` by the run
router (contracts/README.md error table), never FastAPI's default 422.

Only DTO shapes live here — no domain logic, no other service internals.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from services.run.ids import (
    APPROVAL_ID_RE,
    ARTIFACT_ID_RE,
    CALL_ID_RE,
    EMBEDDING_PROFILE_RE,
    EVENT_ID_RE,
    MEDIA_TYPE_RE,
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
    is_rfc3339,
)

ReasoningEffort = Literal["minimal", "low", "medium", "high"]
MemoryKind = Literal["fact", "preference", "task", "episode"]
SearchMode = Literal["keyword", "semantic", "hybrid"]
RunStateName = Literal[
    "queued", "running", "waiting_approval", "cancelling", "recovering",
    "succeeded", "failed", "cancelled",
]
ToolStatus = Literal["succeeded", "failed", "cancelled", "approval_required", "indeterminate"]


def _check_rfc3339(value: str | None) -> str | None:
    if value is None:
        return None
    if not is_rfc3339(value):
        raise ValueError("must be an RFC 3339 date-time string with timezone (UTC)")
    return value


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------- common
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


class SecretRefModel(StrictModel):
    provider: Literal["env", "file", "vault"]
    name: str = Field(min_length=1, max_length=256)
    version: str | None = Field(default=None, min_length=1, max_length=64)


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


class ErrorModel(StrictModel):
    code: str = Field(pattern=r"^[A-Z][A-Z0-9_]+$")
    message: str = Field(min_length=1, max_length=1024)
    retryable: bool
    request_id: str = Field(pattern=REQUEST_ID_RE.pattern)
    run_id: str | None = Field(default=None, pattern=RUN_ID_RE.pattern)
    details: dict[str, Any] | None = None


class ArtifactRefModel(StrictModel):
    artifact_id: str = Field(pattern=ARTIFACT_ID_RE.pattern)
    workspace_id: str = Field(pattern=WORKSPACE_ID_RE.pattern)
    uri: str = Field(pattern=r"^artifact://art_[0-9a-f-]{36}$")
    media_type: str = Field(pattern=MEDIA_TYPE_RE.pattern)
    size_bytes: int = Field(ge=0)
    sha256: str = Field(pattern=SHA256_RE.pattern)
    revision: int = Field(ge=1)
    created_by_run_id: str = Field(pattern=RUN_ID_RE.pattern)
    created_at: str

    @field_validator("created_at")
    @classmethod
    def _time(cls, value: str) -> str:
        return _check_rfc3339(value)  # type: ignore[return-value]


# ------------------------------------------------------------------ RunSpec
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


# ----------------------------------------------------------------- RunResult
class RunOutputModel(StrictModel):
    content: str
    reasoning_content: str | None = None
    reasoning_summary: str | None = None
    artifacts: list[ArtifactRefModel] = Field(default_factory=list)


class RunUsageModel(StrictModel):
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    reasoning_tokens: int = Field(ge=0)
    cost_microusd: int = Field(ge=0)


class RunRecoveryModel(StrictModel):
    resumable: bool
    checkpoint_seq: int = Field(ge=0)
    reason: str | None = None


class RunResultModel(StrictModel):
    spec_version: Literal["1.0"]
    run_id: str = Field(pattern=RUN_ID_RE.pattern)
    parent_run_id: str | None = Field(default=None, pattern=RUN_ID_RE.pattern)
    session_id: str = Field(pattern=SESSION_ID_RE.pattern)
    workspace_id: str = Field(pattern=WORKSPACE_ID_RE.pattern)
    state: RunStateName
    output: RunOutputModel
    usage: RunUsageModel
    steps: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    attempt: int = Field(ge=1)
    last_seq: int = Field(ge=0)
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    error: ErrorModel | None = None
    recovery: RunRecoveryModel
    feature_flags: dict[str, bool]

    @field_validator("created_at", "started_at", "finished_at")
    @classmethod
    def _times(cls, value: str | None) -> str | None:
        return _check_rfc3339(value)


# ------------------------------------------------------------- event envelope
class EventEnvelopeModel(StrictModel):
    event_id: str = Field(pattern=EVENT_ID_RE.pattern)
    request_id: str = Field(pattern=REQUEST_ID_RE.pattern)
    workspace_id: str = Field(pattern=WORKSPACE_ID_RE.pattern)
    principal_id: str = Field(pattern=PRINCIPAL_ID_RE.pattern)
    run_id: str | None = Field(default=None, pattern=RUN_ID_RE.pattern)
    parent_run_id: str | None = Field(default=None, pattern=RUN_ID_RE.pattern)
    seq: int = Field(ge=0)
    type: str = Field(pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
    schema_version: Literal[1]
    occurred_at: str
    producer: str = Field(pattern=r"^[a-z][a-z0-9-]*$")
    persistence: Literal["durable", "transient"]
    payload: dict[str, Any]

    @field_validator("occurred_at")
    @classmethod
    def _time(cls, value: str) -> str:
        return _check_rfc3339(value)  # type: ignore[return-value]


class OutputDeltaPayload(StrictModel):
    message_id: str = Field(min_length=1)
    content_delta: str
    reasoning_content_delta: str
    attempt: int = Field(ge=1)


class TerminalPayload(StrictModel):
    state: Literal["succeeded", "failed", "cancelled"]
    last_seq: int = Field(ge=1)
    error: ErrorModel | None = None


class ToolCallPayload(StrictModel):
    call_id: str = Field(pattern=CALL_ID_RE.pattern)
    name: str
    arguments: dict[str, Any]
    attempt: int = Field(ge=1)


class ToolResultPayload(StrictModel):
    call_id: str = Field(pattern=CALL_ID_RE.pattern)
    name: str
    status: ToolStatus
    result: dict[str, Any]  # ToolResult shape; validated by ToolResultModel at construction


class HeartbeatPayload(StrictModel):
    last_committed_seq: int = Field(ge=0)
    server_time: str

    @field_validator("server_time")
    @classmethod
    def _time(cls, value: str) -> str:
        return _check_rfc3339(value)  # type: ignore[return-value]


RUN_EVENT_TYPES = (
    "run.queued", "run.started", "run.output.delta", "run.message.completed",
    "run.tool.call", "run.tool.result", "run.compacted", "run.approval.required",
    "run.cancel_requested", "run.child.cancel_requested", "run.recovered",
    "run.succeeded", "run.failed", "run.cancelled", "stream.heartbeat", "stream.backpressure",
)
TERMINAL_EVENT_TYPES = {"run.succeeded", "run.failed", "run.cancelled"}


# --------------------------------------------------------- ToolCall/ToolResult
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


class ToolEffectModel(StrictModel):
    outcome: Literal["none", "committed", "unknown"]
    retry_safe: bool


class ToolTruncationModel(StrictModel):
    original_bytes: int = Field(ge=0)
    returned_bytes: int = Field(ge=0)
    next_cursor: str | None = None


class ToolResultModel(StrictModel):
    call_id: str = Field(pattern=CALL_ID_RE.pattern)
    run_id: str = Field(pattern=RUN_ID_RE.pattern)
    status: ToolStatus
    output: Any = None
    text: str | None = None
    artifacts: list[ArtifactRefModel] = Field(default_factory=list)
    error: ErrorModel | None = None
    started_at: str
    finished_at: str
    attempt: int = Field(ge=1)
    replayed: bool
    effect: ToolEffectModel
    truncation: ToolTruncationModel | None = None

    @field_validator("started_at", "finished_at")
    @classmethod
    def _times(cls, value: str) -> str:
        return _check_rfc3339(value)  # type: ignore[return-value]


# ------------------------------------------------- ModelGatewayGenerateRequest
class GatewayModelSelection(StrictModel):
    provider: str = Field(min_length=1)
    name: str = Field(min_length=1)
    secret_ref: SecretRefModel | None = None


class ModelToolDefinition(StrictModel):
    name: str = Field(pattern=TOOL_NAME_RE.pattern)
    description: str
    input_schema: dict[str, Any]


class ModelGenerateRequestModel(StrictModel):
    request_id: str = Field(pattern=REQUEST_ID_RE.pattern)
    run_id: str = Field(pattern=RUN_ID_RE.pattern)
    attempt: int = Field(ge=1)
    model: GatewayModelSelection
    messages: list[ModelMessageModel] = Field(min_length=1)
    tools: list[ModelToolDefinition]
    stream: Literal[True]
    reasoning_content_policy: Literal["preserve_internal"]
    reasoning_effort: ReasoningEffort | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_output_tokens: int | None = Field(default=None, ge=1)
    deadline_at: str

    @field_validator("deadline_at")
    @classmethod
    def _deadline(cls, value: str) -> str:
        return _check_rfc3339(value)  # type: ignore[return-value]


# ------------------------------------------------------------- memory search
class MemoryFiltersModel(StrictModel):
    kinds: list[MemoryKind]
    session_id: str | None = Field(default=None, pattern=SESSION_ID_RE.pattern)
    include_expired: Literal[False]

    @field_validator("kinds")
    @classmethod
    def _kinds(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("kinds must be unique")
        return value


class MemorySearchRequestModel(StrictModel):
    workspace_id: str = Field(pattern=WORKSPACE_ID_RE.pattern)
    query: str = Field(min_length=1, max_length=4096)
    mode: SearchMode
    limit: int = Field(default=5, ge=1, le=50)
    embedding_profile_id: str | None = Field(default=None, pattern=EMBEDDING_PROFILE_RE.pattern)
    filters: MemoryFiltersModel


class MemoryHitModel(StrictModel):
    memory_id: str = Field(pattern=MEMORY_ID_RE.pattern)
    text: str
    kind: MemoryKind
    score: float
    revision: int = Field(ge=1)


class MemorySearchResponseModel(StrictModel):
    query: str
    mode: SearchMode
    embedding_profile_id: str | None = None
    hits: list[MemoryHitModel]


# ---------------------------------------------------------------- misc bodies
class CancelBodyModel(StrictModel):
    reason: str = Field(default="", max_length=1024)
    deadline_at: str | None = None

    @field_validator("deadline_at")
    @classmethod
    def _deadline(cls, value: str | None) -> str | None:
        return _check_rfc3339(value)


class EmptyBodyModel(StrictModel):
    """recover / approval-style actions: an empty JSON object."""
