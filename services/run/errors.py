"""Contract error envelope for the run owner (common.schema.json#/$defs/Error).

Every non-2xx response produced by the run service is ``{"error": {...}}`` with
``code``, ``message``, ``retryable`` and ``request_id``. Messages never contain
secrets, SQL, absolute host paths or upstream response bodies; diagnostics go
to logs correlated by ``request_id`` (contracts/README.md 错误码).
"""
from __future__ import annotations

import logging
import re
from typing import Any

from fastapi.responses import JSONResponse

from services.run.ids import new_id

logger = logging.getLogger("atlas.run")

# HTTP status -> default contract code when a failure carries no explicit code.
_STATUS_CODE_MAP: dict[int, tuple[str, bool]] = {
    400: ("VALIDATION_FAILED", False),
    401: ("UNAUTHENTICATED", False),
    403: ("FORBIDDEN", False),
    404: ("NOT_FOUND", False),
    409: ("CONFLICT", False),
    410: ("REPLAY_EXPIRED", False),
    422: ("BUDGET_EXCEEDED", False),
    429: ("RATE_LIMITED", True),
    500: ("INTERNAL", False),
    503: ("UPSTREAM_UNAVAILABLE", True),
    504: ("UPSTREAM_TIMEOUT", True),
}

KNOWN_CODES = {
    "VALIDATION_FAILED", "SCHEMA_VERSION_UNSUPPORTED", "UNAUTHENTICATED", "FORBIDDEN",
    "FEATURE_DISABLED", "NOT_FOUND", "CONFLICT", "REVISION_CONFLICT", "RUN_NOT_CANCELLABLE",
    "CANCELLED", "IDEMPOTENCY_KEY_REUSED", "REPLAY_EXPIRED", "BUDGET_EXCEEDED",
    "APPROVAL_INVALID", "TOOL_OUTCOME_UNKNOWN", "RATE_LIMITED", "BUDGET_RATE_LIMITED",
    "CLIENT_CLOSED", "INTERNAL", "UPSTREAM_UNAVAILABLE", "RESOURCE_EXHAUSTED",
    "DEADLINE_EXCEEDED", "UPSTREAM_TIMEOUT",
}


class RunError(Exception):
    """A contract-shaped failure raised inside the run service."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
        run_id: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = (message or "request failed")[:1024]
        self.retryable = retryable
        self.details = details
        self.run_id = run_id
        self.headers = headers or {}

    def to_dict(self, request_id: str) -> dict[str, Any]:
        """The Error object itself (for RunResult.error / terminal payloads)."""
        error: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "request_id": request_id,
        }
        if self.run_id is not None:
            error["run_id"] = self.run_id
        if self.details is not None:
            error["details"] = self.details
        return error

    def envelope(self, request_id: str) -> dict[str, Any]:
        return {"error": self.to_dict(request_id)}

    def response(self, request_id: str) -> JSONResponse:
        headers = {"X-Request-ID": request_id, **self.headers}
        return JSONResponse(status_code=self.status_code, content=self.envelope(request_id), headers=headers)


def validation_failed(message: str, details: dict[str, Any] | None = None) -> RunError:
    return RunError(400, "VALIDATION_FAILED", message, details=details)


def forbidden(message: str, details: dict[str, Any] | None = None) -> RunError:
    return RunError(403, "FORBIDDEN", message, details=details)


def not_found(message: str = "resource not found") -> RunError:
    return RunError(404, "NOT_FOUND", message)


def conflict(message: str, code: str = "CONFLICT", details: dict[str, Any] | None = None) -> RunError:
    return RunError(409, code, message, details=details)


def budget_exceeded(message: str, details: dict[str, Any] | None = None) -> RunError:
    return RunError(422, "BUDGET_EXCEEDED", message, details=details)


def replay_expired(run_id: str, oldest_available_seq: int, latest_seq: int) -> RunError:
    return RunError(
        410, "REPLAY_EXPIRED", "replay window expired; recover from the run snapshot",
        run_id=run_id,
        details={"run_id": run_id, "oldest_available_seq": oldest_available_seq, "latest_seq": latest_seq},
    )


def upstream_unavailable(message: str = "upstream service unavailable") -> RunError:
    return RunError(503, "UPSTREAM_UNAVAILABLE", message, retryable=True)


def upstream_timeout(message: str = "upstream service timed out") -> RunError:
    return RunError(504, "UPSTREAM_TIMEOUT", message, retryable=True)


def internal(message: str = "internal run service error") -> RunError:
    return RunError(500, "INTERNAL", message)


def new_request_id() -> str:
    return new_id("req")


def upstream_error(status_code: int, body: Any, request_id: str) -> RunError:
    """Map an upstream HTTP failure to a run envelope.

    A well-formed upstream ``{"error": {...}}`` keeps its code/retryable/details
    (request_id rewritten to the current request); anything else falls back to
    the status table with a generic message so upstream body text never leaks.
    """
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            code = error["code"]
            if code in KNOWN_CODES and re.fullmatch(r"[A-Z][A-Z0-9_]+", code):
                message = str(error.get("message") or "upstream request failed")[:1024]
                retryable = bool(error.get("retryable", False))
                details = error.get("details") if isinstance(error.get("details"), dict) else None
                run_id = error.get("run_id") if isinstance(error.get("run_id"), str) else None
                return RunError(status_code, code, message, retryable=retryable, details=details, run_id=run_id)
    code, retryable = _STATUS_CODE_MAP.get(status_code, ("INTERNAL", False))
    if status_code >= 500:
        return RunError(503, "UPSTREAM_UNAVAILABLE", f"upstream returned HTTP {status_code}", retryable=True)
    return RunError(status_code, code, f"upstream returned HTTP {status_code}", retryable=retryable)
