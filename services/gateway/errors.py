"""Contract error envelope (common.schema.json#/$defs/Error) and upstream error mapping.

Every non-2xx response produced by the gateway itself is ``{"error": {...}}``
with ``code``, ``message``, ``retryable`` and ``request_id``. Messages never
contain secrets, SQL, absolute host paths or upstream response bodies; the
diagnostic detail goes to logs correlated by ``request_id``.
"""
from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from fastapi.responses import JSONResponse

logger = logging.getLogger("atlas.gateway")

REQUEST_ID_RE = re.compile(r"^req_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
WORKSPACE_ID_RE = re.compile(r"^ws_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
RUN_ID_RE = re.compile(r"^run_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
EVENT_ID_RE = re.compile(r"^evt_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SESSION_ID_RE = re.compile(
    r"^(ses_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|s_[0-9a-f]{12})$"
)
PRINCIPAL_ID_RE = re.compile(r"^(usr|svc|chn)_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
CALL_ID_RE = re.compile(r"^call_[0-9a-f-]{36}$")
MEMORY_ID_RE = re.compile(r"^mem_[0-9a-f-]{36}$")
CANDIDATE_ID_RE = re.compile(r"^cand_[0-9a-f-]{36}$")
APPROVAL_ID_RE = re.compile(r"^apr_[0-9a-f-]{36}$")
ARTIFACT_ID_RE = re.compile(r"^art_[0-9a-f-]{36}$")
IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
SCOPE_RE = re.compile(r"^[a-z][a-z0-9_.-]*:[a-z][a-z0-9_.*-]*$")
TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
EMBEDDING_PROFILE_RE = re.compile(r"^emb_[a-z0-9_.-]+$")

# HTTP status -> default contract code when an upstream response has no usable envelope.
_STATUS_CODE_MAP: dict[int, tuple[str, bool]] = {
    400: ("VALIDATION_FAILED", False),
    401: ("UNAUTHENTICATED", False),
    403: ("FORBIDDEN", False),
    404: ("NOT_FOUND", False),
    409: ("CONFLICT", False),
    410: ("REPLAY_EXPIRED", False),
    422: ("BUDGET_EXCEEDED", False),
    429: ("RATE_LIMITED", True),
    500: ("UPSTREAM_UNAVAILABLE", True),
    502: ("UPSTREAM_UNAVAILABLE", True),
    503: ("UPSTREAM_UNAVAILABLE", True),
    504: ("UPSTREAM_TIMEOUT", True),
}
_KNOWN_CODES = {
    "VALIDATION_FAILED", "SCHEMA_VERSION_UNSUPPORTED", "UNAUTHENTICATED", "FORBIDDEN",
    "FEATURE_DISABLED", "NOT_FOUND", "CONFLICT", "REVISION_CONFLICT", "RUN_NOT_CANCELLABLE",
    "CANCELLED", "IDEMPOTENCY_KEY_REUSED", "REPLAY_EXPIRED", "BUDGET_EXCEEDED",
    "APPROVAL_INVALID", "TOOL_OUTCOME_UNKNOWN", "RATE_LIMITED", "BUDGET_RATE_LIMITED",
    "CLIENT_CLOSED", "INTERNAL", "UPSTREAM_UNAVAILABLE", "RESOURCE_EXHAUSTED",
    "DEADLINE_EXCEEDED", "UPSTREAM_TIMEOUT",
    # Additive wave-2 owner codes relayed verbatim by the desktop/browser proxies.
    # The allowlist exists to stop arbitrary upstream text leaking to clients; these
    # are the owner's own contract codes, so the client keeps the precise reason.
    "APPROVAL_REQUIRED", "INVALID_ARGUMENT", "CAPTURE_FAILED", "SCREENSHOT_UNAVAILABLE", "WINDOW_NOT_FOUND",
    "BROWSER_NOT_BOUND", "BROWSER_LAUNCH_FAILED", "BROWSER_ALREADY_RUNNING",
    "BROWSER_UNAVAILABLE", "CDP_CONNECT_FAILED", "CDP_ERROR", "CDP_PORT_UNAVAILABLE",
    "TARGET_LOST", "TARGET_MISMATCH", "SELECTOR_NOT_FOUND",
}


def new_request_id() -> str:
    return f"req_{uuid.uuid4()}"


class GatewayError(Exception):
    """A contract-shaped failure raised inside the gateway."""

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
        self.message = message[:1024] or "request failed"
        self.retryable = retryable
        self.details = details
        self.run_id = run_id
        self.headers = headers or {}

    def envelope(self, request_id: str) -> dict[str, Any]:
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
        return {"error": error}

    def response(self, request_id: str) -> JSONResponse:
        headers = {"X-Request-ID": request_id, **self.headers}
        return JSONResponse(status_code=self.status_code, content=self.envelope(request_id), headers=headers)


def validation_failed(message: str, details: dict[str, Any] | None = None) -> GatewayError:
    return GatewayError(400, "VALIDATION_FAILED", message, details=details)


def unauthenticated(message: str = "authentication required") -> GatewayError:
    return GatewayError(401, "UNAUTHENTICATED", message)


def forbidden(message: str, details: dict[str, Any] | None = None) -> GatewayError:
    return GatewayError(403, "FORBIDDEN", message, details=details)


def feature_disabled(message: str) -> GatewayError:
    return GatewayError(403, "FEATURE_DISABLED", message)


def not_found(message: str = "resource not found") -> GatewayError:
    return GatewayError(404, "NOT_FOUND", message)


def conflict(message: str, code: str = "CONFLICT", details: dict[str, Any] | None = None) -> GatewayError:
    return GatewayError(409, code, message, details=details)


def rate_limited(retry_after_sec: float) -> GatewayError:
    return GatewayError(
        429, "RATE_LIMITED", "request rate limited; retry with backoff",
        retryable=True, headers={"Retry-After": str(max(1, int(retry_after_sec + 0.999)))},
    )


def upstream_unavailable(message: str = "upstream service unavailable") -> GatewayError:
    return GatewayError(503, "UPSTREAM_UNAVAILABLE", message, retryable=True)


def upstream_timeout(message: str = "upstream service timed out") -> GatewayError:
    return GatewayError(504, "UPSTREAM_TIMEOUT", message, retryable=True)


def internal(message: str = "internal gateway error") -> GatewayError:
    return GatewayError(500, "INTERNAL", message)


def upstream_error(status_code: int, body: Any, request_id: str) -> GatewayError:
    """Map an upstream HTTP failure to a gateway envelope.

    A well-formed upstream ``{"error": {...}}`` envelope is preserved (code,
    retryable, details) with the current ``request_id``; anything else falls
    back to the status-code table with a generic message so upstream body text
    never leaks to external clients.
    """
    headers: dict[str, str] = {}
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            code = error["code"]
            if code in _KNOWN_CODES and re.fullmatch(r"[A-Z][A-Z0-9_]+", code):
                message = str(error.get("message") or "upstream request failed")[:1024]
                retryable = bool(error.get("retryable", False))
                details = error.get("details") if isinstance(error.get("details"), dict) else None
                run_id = error.get("run_id") if isinstance(error.get("run_id"), str) else None
                return GatewayError(
                    status_code, code, message,
                    retryable=retryable, details=details, run_id=run_id, headers=headers,
                )
    code, retryable = _STATUS_CODE_MAP.get(status_code, ("INTERNAL", False))
    if status_code >= 500:
        # Non-envelope upstream failures normalize to the gateway's own 503
        # (the upstream response body is never relayed to external clients).
        return GatewayError(503, "UPSTREAM_UNAVAILABLE", f"upstream returned HTTP {status_code}", retryable=True)
    return GatewayError(status_code, code, f"upstream returned HTTP {status_code}", retryable=retryable)