"""Schedule specifications, explicit-timezone cron and occurrence outcomes."""
from __future__ import annotations

import math
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class OccurrenceState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING = "waiting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


TERMINAL_STATES = {"succeeded", "failed", "cancelled"}


class SchedulerError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4()}"


def parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamps must include an explicit timezone")
    return parsed.astimezone(timezone.utc)


def timestamp(value: str) -> float:
    return parse_time(value).timestamp()


def iso_time(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class ScheduleSpec:
    name: str
    handler: str
    kind: str
    timezone_name: str
    payload: dict[str, Any] = field(default_factory=dict)
    read_only: bool = False
    once_at: str | None = None
    interval_seconds: int | None = None
    cron: str | None = None
    start_at: str | None = None
    timeout_seconds: float = 30.0
    # contracts/README.md: every resource/event carries a server-bound workspace/principal.
    # When omitted, the repository binds its configured local defaults (single-tenant dev baseline).
    workspace_id: str | None = None
    principal_id: str | None = None

    def __post_init__(self) -> None:
        if not self.name or not self.handler:
            raise ValueError("name and handler are required")
        if self.kind not in {"once", "interval", "cron"}:
            raise ValueError("kind must be once, interval or cron")
        try:
            ZoneInfo(self.timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"unknown IANA timezone: {self.timezone_name}") from exc
        if self.kind == "once" and not self.once_at:
            raise ValueError("once schedules require once_at")
        if self.kind == "interval" and (self.interval_seconds is None or self.interval_seconds < 1):
            raise ValueError("interval schedules require interval_seconds >= 1")
        if self.kind == "cron":
            if not self.cron:
                raise ValueError("cron schedules require cron")
            _cron_fields(self.cron)
        if self.once_at:
            timestamp(self.once_at)
        if self.start_at:
            timestamp(self.start_at)
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "handler": self.handler, "kind": self.kind,
            "timezone_name": self.timezone_name, "payload": self.payload, "read_only": self.read_only,
            "once_at": self.once_at, "interval_seconds": self.interval_seconds, "cron": self.cron,
            "start_at": self.start_at, "timeout_seconds": self.timeout_seconds,
            "workspace_id": self.workspace_id, "principal_id": self.principal_id,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "ScheduleSpec":
        return cls(**value)


@dataclass(frozen=True)
class JobOutcome:
    state: str
    output: str = ""
    error: str = ""

    def __post_init__(self) -> None:
        if self.state not in {"succeeded", "failed", "waiting"}:
            raise ValueError("job outcome must be succeeded, failed or waiting")
        if self.state == "failed" and not self.error:
            raise ValueError("failed outcome requires an error")

    @classmethod
    def success(cls, output: str = "") -> "JobOutcome":
        return cls("succeeded", output=output)

    @classmethod
    def failure(cls, error: str) -> "JobOutcome":
        return cls("failed", error=error)

    @classmethod
    def waiting(cls, output: str = "") -> "JobOutcome":
        return cls("waiting", output=output)


def initial_next(spec: ScheduleSpec, now: float) -> float:
    if spec.kind == "once":
        return timestamp(spec.once_at or "")
    anchor = timestamp(spec.start_at) if spec.start_at else now
    if spec.kind == "interval":
        return anchor + float(spec.interval_seconds or 1)
    return next_cron_after(spec, anchor)


def due_plan(spec: ScheduleSpec, next_run_at: float, now: float) -> tuple[int, float | None, float]:
    """Return due count, latest due timestamp and the first future timestamp."""
    if next_run_at > now:
        return 0, None, next_run_at
    if spec.kind == "once":
        return 1, next_run_at, math.inf
    if spec.kind == "interval":
        interval = float(spec.interval_seconds or 1)
        count = int((now - next_run_at) // interval) + 1
        latest = next_run_at + (count - 1) * interval
        return count, latest, next_run_at + count * interval
    count = 0
    latest = None
    cursor = next_run_at
    while cursor <= now:
        count += 1
        latest = cursor
        if count > 10_000:
            raise SchedulerError("MISSED_RANGE_TOO_LARGE", "move start_at forward before recovering this cron")
        cursor = next_cron_after(spec, cursor)
    return count, latest, cursor


def next_cron_after(spec: ScheduleSpec, after_ts: float) -> float:
    minute, hour, dom, month, dow = _cron_fields(spec.cron or "")
    candidate = (int(after_ts // 60) + 1) * 60
    limit = candidate + 8 * 366 * 86400
    while candidate <= limit:
        local = datetime.fromtimestamp(candidate, spec.zone)
        if (local.minute in minute and local.hour in hour and local.month in month
                and _day_matches(local, dom, dow)):
            return float(candidate)
        candidate += 60
    raise SchedulerError("CRON_NO_OCCURRENCE", "cron has no occurrence in the next eight years")


def _day_matches(local: datetime, dom: set[int], dow: set[int]) -> bool:
    dom_all = dom == set(range(1, 32))
    dow_all = dow == set(range(7))
    dom_match = local.day in dom
    # Python Monday=0; cron Sunday=0.
    dow_match = ((local.weekday() + 1) % 7) in dow
    if not dom_all and not dow_all:
        return dom_match or dow_match
    return dom_match and dow_match


def _cron_fields(expression: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    parts = expression.split()
    if len(parts) != 5:
        raise ValueError("cron requires five fields: minute hour day-of-month month day-of-week")
    ranges = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
    fields = [_parse_field(part, *bounds) for part, bounds in zip(parts, ranges)]
    if 7 in fields[4]:
        fields[4].remove(7)
        fields[4].add(0)
    return fields[0], fields[1], fields[2], fields[3], fields[4]


def _parse_field(value: str, minimum: int, maximum: int) -> set[int]:
    result: set[int] = set()
    for item in value.split(","):
        base, separator, step_text = item.partition("/")
        if separator:
            try:
                step = int(step_text)
            except ValueError as exc:
                raise ValueError(f"invalid cron step: {item}") from exc
            if step < 1:
                raise ValueError("cron step must be positive")
        else:
            step = 1
        if base == "*":
            start, end = minimum, maximum
        elif "-" in base:
            left, right = base.split("-", 1)
            start, end = int(left), int(right)
        else:
            start = end = int(base)
        if start < minimum or end > maximum or start > end:
            raise ValueError(f"cron value outside {minimum}..{maximum}: {item}")
        result.update(range(start, end + 1, step))
    if not result:
        raise ValueError("empty cron field")
    return result
