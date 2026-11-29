"""Gateway-owned external idempotency records (contracts/README.md).

Scope: ``(principal_id, method, canonical_route, key)``. The request
fingerprint is a SHA-256 over the canonical business payload; transport
metadata that legitimately changes between attempts (``request_id``) is
excluded so a retry with a fresh X-Request-ID still replays.

Semantics:
- same key + same fingerprint, completed  -> first response, ``replayed=true``
- same key + different fingerprint        -> 409 ``IDEMPOTENCY_KEY_REUSED``
- same key, still executing               -> 202 + operation id + Retry-After
- upstream failure                        -> record aborted, key reusable

Wave 1 stores records in process memory with a 24h TTL (lazy purge). The
durable table is proposed as a MigrationSpec in README.md for the main agent.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable

IdempotencyScope = tuple[str, str, str, str]


def fingerprint_payload(
    method: str,
    canonical_route: str,
    *,
    query: dict[str, Any] | None = None,
    body: Any = None,
) -> str:
    """Canonical SHA-256 of the business request (request_id excluded)."""
    if isinstance(body, dict):
        body = {k: v for k, v in body.items() if k != "request_id"}
    canonical = json.dumps(
        {"method": method.upper(), "route": canonical_route, "query": query or {}, "body": body},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class IdempotencyRecord:
    fingerprint: str
    state: str = "in_flight"  # in_flight | complete
    status_code: int | None = None
    body: Any = None
    operation_id: str | None = None
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0


class IdempotencyStore:
    def __init__(self, ttl_sec: int = 86_400, *, clock: Callable[[], float] = time.time) -> None:
        self.ttl_sec = ttl_sec
        self._clock = clock
        self._records: dict[IdempotencyScope, IdempotencyRecord] = {}

    def _purge(self, now: float) -> None:
        expired = [key for key, record in self._records.items() if record.expires_at <= now]
        for key in expired:
            del self._records[key]

    def begin(
        self,
        scope: IdempotencyScope,
        fingerprint: str,
        *,
        operation_id: str | None = None,
    ) -> tuple[str, IdempotencyRecord | None]:
        """Return ("new"|"replay"|"in_flight"|"reused", existing record or None)."""
        now = self._clock()
        self._purge(now)
        record = self._records.get(scope)
        if record is None:
            self._records[scope] = IdempotencyRecord(
                fingerprint=fingerprint,
                operation_id=operation_id,
                created_at=now,
                expires_at=now + self.ttl_sec,
            )
            return "new", None
        if record.fingerprint != fingerprint:
            return "reused", record
        if record.state == "in_flight":
            return "in_flight", record
        return "replay", record

    def complete(self, scope: IdempotencyScope, status_code: int, body: Any) -> None:
        record = self._records.get(scope)
        if record is not None:
            record.state = "complete"
            record.status_code = status_code
            record.body = body

    def abort(self, scope: IdempotencyScope) -> None:
        """Release an in-flight record after an upstream failure (key stays reusable)."""
        record = self._records.get(scope)
        if record is not None and record.state == "in_flight":
            del self._records[scope]


def replay_response(record: IdempotencyRecord, request_id: str) -> "JSONResponse":
    """Return the stored first result marked ``replayed=true`` (body + header)."""
    from fastapi.responses import JSONResponse

    body = record.body
    if isinstance(body, dict):
        body = {**body, "replayed": True}
    return JSONResponse(
        content=body,
        status_code=record.status_code or 200,
        headers={"X-Request-ID": request_id, "Idempotency-Replayed": "true"},
    )


def in_flight_response(operation_id: str | None, request_id: str, *, id_field: str = "run_id") -> "JSONResponse":
    """202 + original operation id + Retry-After while the first execution runs."""
    from fastapi.responses import JSONResponse

    content: dict[str, Any] = {"status": "in_progress"}
    if operation_id:
        content[id_field] = operation_id
    return JSONResponse(
        content=content, status_code=202,
        headers={"Retry-After": "1", "X-Request-ID": request_id},
    )