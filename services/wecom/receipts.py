"""WeCom outbound receipt state machine (P16).

Aligns with contracts/channel-audio-desktop.md §企业微信 出站与回执: states
``accepted → sent → delivered → read`` (a provider may offer only a subset);
``failed`` may appear at any non-terminal state and carries a structured error.
Records are idempotent by ``(receipt_id, message_id, status)`` and a late lower
state never downgrades a higher one (read never becomes sent). ``read`` and
``failed`` are terminal.

Events are built from a fixed field whitelist (receipt / correlation / state),
so access tokens can never enter them — even if a caller smuggles extra keys
into ``correlation`` or ``error``, only the contract fields pass through.
"""
from __future__ import annotations

from datetime import datetime, timezone

from services.wecom.security import WecomError

RECEIPT_STATUSES = ("accepted", "sent", "delivered", "read")
_RANK = {status: i for i, status in enumerate(RECEIPT_STATUSES)}
TERMINAL_STATUSES = frozenset({"read", "failed"})


class ReceiptStore:
    """In-memory receipt state machine for the safety core.

    Production must persist receipts in the owner table across restarts; this
    core models the idempotency and no-downgrade semantics.
    """

    def __init__(self):
        self._records: dict[tuple[str, str, str], dict] = {}
        self._state: dict[str, str] = {}

    def state(self, message_id: str) -> str | None:
        """Highest state reached for a message (None before the first receipt)."""
        return self._state.get(message_id)

    def apply(self, receipt_id: str, message_id: str, status: str, *,
              external_message_id: str = "", occurred_at: str | None = None,
              error: dict | None = None, correlation: dict | None = None) -> dict:
        """Record one receipt event; returns the (whitelisted) event envelope.

        ``applied`` marks a state advance, ``duplicate`` an exact-triple replay
        (returns the original receipt, never a second record). A late lower or
        equal state, or anything after a terminal state, is a no-op:
        ``applied=False`` and the current state is returned unchanged.
        """
        if not isinstance(receipt_id, str) or not receipt_id \
                or not isinstance(message_id, str) or not message_id:
            raise WecomError("RECEIPT_ID_INVALID", "receipt_id and message_id must be non-empty strings")
        if status != "failed" and status not in _RANK:
            raise WecomError("RECEIPT_STATUS_INVALID", "unknown wecom receipt status")
        error_copy = None
        if status == "failed":
            code = error.get("code") if isinstance(error, dict) else None
            message = error.get("message") if isinstance(error, dict) else None
            if not isinstance(code, str) or not code or not isinstance(message, str) or not message:
                raise WecomError("RECEIPT_ERROR_MISSING", "failed receipts must carry a structured error")
            error_copy = {"code": code, "message": message, "retryable": bool(error.get("retryable", False))}
        if correlation is not None:
            if not isinstance(correlation, dict):
                raise WecomError("RECEIPT_CORRELATION_INVALID", "correlation must be an object")
            correlation = {"request_id": correlation.get("request_id"), "run_id": correlation.get("run_id")}

        key = (receipt_id, message_id, status)
        if key in self._records:
            return {**self._records[key], "duplicate": True, "applied": False}
        current = self._state.get(message_id)
        if current in TERMINAL_STATUSES or (
                current is not None and status != "failed" and _RANK[status] <= _RANK[current]):
            return {"receipt": None, "correlation": None, "state": current,
                    "duplicate": False, "applied": False}
        receipt = {
            "receipt_id": receipt_id,
            "message_id": message_id,
            "external_message_id": external_message_id,
            "status": status,
            "occurred_at": occurred_at if occurred_at is not None
            else datetime.now(timezone.utc).isoformat(),
            "error": error_copy,
        }
        envelope = {"receipt": receipt, "correlation": correlation, "state": status,
                    "duplicate": False, "applied": True}
        self._records[key] = envelope
        self._state[message_id] = status
        return envelope
