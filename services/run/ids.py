"""Contract identifiers, regexes and RFC 3339 UTC time helpers (run owner).

Frozen source: contracts/README.md (标识、时间与上下文) + contracts/schemas/common.schema.json.
IDs are "type prefix + lowercase UUID"; new deployments prefer UUIDv7-shaped
values but UUID4 is accepted by the frozen patterns. Time is always RFC 3339
UTC with an explicit ``Z`` suffix on the wire.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone

REQUEST_ID_RE = re.compile(r"^req_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
WORKSPACE_ID_RE = re.compile(r"^ws_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
RUN_ID_RE = re.compile(r"^run_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
EVENT_ID_RE = re.compile(r"^evt_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SESSION_ID_RE = re.compile(
    r"^(ses_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|s_[0-9a-f]{12})$"
)
PRINCIPAL_ID_RE = re.compile(r"^(usr|svc|chn)_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
CALL_ID_RE = re.compile(r"^call_[0-9a-f-]{36}$")
ARTIFACT_ID_RE = re.compile(r"^art_[0-9a-f-]{36}$")
APPROVAL_ID_RE = re.compile(r"^apr_[0-9a-f-]{36}$")
MEMORY_ID_RE = re.compile(r"^mem_[0-9a-f-]{36}$")
IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
SCOPE_RE = re.compile(r"^[a-z][a-z0-9_.-]*:[a-z][a-z0-9_.*-]*$")
TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
EMBEDDING_PROFILE_RE = re.compile(r"^emb_[a-z0-9_.-]+$")
MEDIA_TYPE_RE = re.compile(r"^[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+$")


def new_id(prefix: str) -> str:
    """``prefix_<lowercase uuid4>`` — matches every frozen ID pattern."""
    return f"{prefix}_{uuid.uuid4()}"


def new_call_id() -> str:
    return new_id("call")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return to_rfc3339(utc_now())


def to_rfc3339(value: datetime) -> str:
    """RFC 3339 UTC with ``Z`` (contracts/README.md: 时间一律 RFC 3339 UTC)."""
    if value.tzinfo is None:
        raise ValueError("naive datetime cannot be serialized as RFC 3339 UTC")
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def epoch_to_rfc3339(value: float) -> str:
    return to_rfc3339(datetime.fromtimestamp(value, timezone.utc))


def parse_rfc3339(value: str) -> datetime:
    """Parse an RFC 3339 date-time; timezone is mandatory (UTC on the wire)."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("RFC 3339 date-time must carry an explicit timezone")
    return parsed.astimezone(timezone.utc)


def is_rfc3339(value: str | None) -> bool:
    if not value:
        return False
    try:
        parse_rfc3339(value)
    except (ValueError, TypeError):
        return False
    return True
