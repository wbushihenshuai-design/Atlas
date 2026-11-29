"""Employee cards and child-run value objects; no shared ORM state."""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class RunStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


TERMINAL_STATES = {
    RunStatus.SUCCEEDED.value,
    RunStatus.FAILED.value,
    RunStatus.CANCELLED.value,
}
ACTIVE_STATES = {
    RunStatus.QUEUED.value,
    RunStatus.RUNNING.value,
    RunStatus.WAITING_APPROVAL.value,
}
APPROVAL_STRICTNESS = {"default": 0, "always": 1, "reject_required": 2}

# spec §5.4 R4/B3: helper kinds and fixed-role mapping.
KINDS = ("view", "work", "review")
ROLE_KIND = {"scout": "view", "analyst": "view", "worker": "work", "reviewer": "review", "monitor": "view"}
FIXED_ROLES = ("scout", "analyst", "worker", "reviewer", "monitor")
DEFAULT_PARALLEL = 5
MAX_MCP = 3
CARD_FIELDS = ("avatar", "parallel", "commands", "check")


class EmployeeError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class BudgetExceeded(EmployeeError):
    def __init__(self, message: str):
        super().__init__("BUDGET_EXCEEDED", message)


class PermissionDenied(EmployeeError):
    def __init__(self, message: str):
        super().__init__("PERMISSION_DENIED", message)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("deadline_at must include an explicit timezone")
    return parsed.astimezone(timezone.utc)


def iso_time(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4()}"


@dataclass(frozen=True)
class Budget:
    deadline_at: str
    max_elapsed_ms: int = 60_000
    max_steps: int = 6
    max_tool_calls: int = 20
    max_input_tokens: int | None = 100_000
    max_output_tokens: int | None = 16_000
    max_cost_microusd: int | None = None

    def __post_init__(self) -> None:
        parse_datetime(self.deadline_at)
        for name in ("max_elapsed_ms", "max_steps", "max_tool_calls", "max_input_tokens", "max_output_tokens"):
            value = getattr(self, name)
            if value is not None and value < (1000 if name == "max_elapsed_ms" else 0):
                raise ValueError(f"invalid {name}")
        if self.max_steps < 1:
            raise ValueError("max_steps must be positive")
        for name in ("max_input_tokens", "max_output_tokens"):
            value = getattr(self, name)
            if value is not None and value < 1:
                raise ValueError(f"{name} must be positive")

    @property
    def deadline_ts(self) -> float:
        return parse_datetime(self.deadline_at).timestamp()

    def effective(self, *, now: float | None = None, parent_deadline_ts: float | None = None) -> "Budget":
        current = time.time() if now is None else now
        deadline = min(self.deadline_ts, current + self.max_elapsed_ms / 1000)
        if parent_deadline_ts is not None:
            deadline = min(deadline, parent_deadline_ts)
        if deadline <= current:
            raise BudgetExceeded("deadline has already passed")
        return Budget(
            deadline_at=iso_time(deadline),
            max_elapsed_ms=self.max_elapsed_ms,
            max_steps=self.max_steps,
            max_tool_calls=self.max_tool_calls,
            max_input_tokens=self.max_input_tokens,
            max_output_tokens=self.max_output_tokens,
            max_cost_microusd=self.max_cost_microusd,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "deadline_at": self.deadline_at,
            "max_elapsed_ms": self.max_elapsed_ms,
            "max_steps": self.max_steps,
            "max_tool_calls": self.max_tool_calls,
            "max_input_tokens": self.max_input_tokens,
            "max_output_tokens": self.max_output_tokens,
            "max_cost_microusd": self.max_cost_microusd,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "Budget":
        return cls(**value)


@dataclass(frozen=True)
class GroupPolicy:
    max_depth: int = 2
    max_concurrency: int = 4

    def __post_init__(self) -> None:
        if self.max_depth < 1 or self.max_concurrency < 1:
            raise ValueError("max_depth and max_concurrency must be positive")


@dataclass(frozen=True)
class RootSpec:
    workspace_id: str
    principal_id: str
    scopes: frozenset[str]
    budget: Budget
    policy: GroupPolicy = field(default_factory=GroupPolicy)
    request_id: str = field(default_factory=lambda: new_id("req"))


@dataclass(frozen=True)
class ChildSpec:
    employee_id: str
    messages: tuple[dict[str, Any], ...]
    scopes: frozenset[str]
    allowed_tools: frozenset[str]
    budget: Budget
    workspace_id: str | None = None
    approval_policy: str = "default"
    requires_review: bool = False

    def __post_init__(self) -> None:
        if not self.messages or any(not m.get("role") or "content" not in m for m in self.messages):
            raise ValueError("messages must contain role and content")
        if self.approval_policy not in APPROVAL_STRICTNESS:
            raise ValueError("unknown approval_policy")


@dataclass(frozen=True)
class EmployeeCard:
    employee_id: str
    name: str
    role: str
    skills: tuple[str, ...]
    model_ref: str
    status: str = "active"
    current_run_id: str | None = None
    experience_summary: str = ""
    created_at: float = 0
    updated_at: float = 0
    # spec §5.4 R4: card-API-only fields; kind gates commands/check switches.
    kind: str = "work"
    avatar: str | None = None
    parallel: int | None = None
    commands_enabled: bool = False
    check_enabled: bool = False
    custom: bool = True
    mcp: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}")
        if self.parallel is not None:
            if isinstance(self.parallel, bool) or not isinstance(self.parallel, int) or not 1 <= self.parallel <= 10:
                raise ValueError("parallel must be an integer in 1..10 or null (default 5)")
        if self.commands_enabled and self.kind not in ("work", "review"):
            raise ValueError("commands can only be enabled for work/review kind employees")
        if self.check_enabled and self.kind not in ("view", "work"):
            raise ValueError("check can only be enabled for view/work kind employees")
        if len(self.mcp) > MAX_MCP:
            raise ValueError(f"at most {MAX_MCP} MCP servers per employee")

    @property
    def effective_parallel(self) -> int:
        return DEFAULT_PARALLEL if self.parallel is None else self.parallel

    def to_dict(self) -> dict[str, Any]:
        return {
            "employee_id": self.employee_id,
            "name": self.name,
            "role": self.role,
            "skills": list(self.skills),
            "model_ref": self.model_ref,
            "status": self.status,
            "current_run_id": self.current_run_id,
            "experience_summary": self.experience_summary,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "kind": self.kind,
            "avatar": self.avatar,
            "parallel": self.parallel,
            "commands_enabled": self.commands_enabled,
            "check_enabled": self.check_enabled,
            "custom": self.custom,
            "mcp": list(self.mcp),
        }
