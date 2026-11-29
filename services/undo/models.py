"""Undo DTOs (P11 foundation); pure data, no host paths or service handles."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Optional


class UndoError(Exception):
    """A public, structured undo-core error (same shape as ArtifactError)."""

    def __init__(self, code: str, message: str, *, retryable: bool = False,
                 details: Optional[dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details or {}


@dataclass(frozen=True)
class UndoEntry:
    """One reversible action. ``action_id``/``applied_at``/``undone`` are log-managed:
    UndoLog.record() stamps identity and time, undo()/redo() flip ``undone``.

    ``before``/``after`` are JSON-object snapshots of the target; an entry may instead
    (or additionally) carry inverse/forward callables registered via UndoLog.record().
    """

    workspace_id: str
    run_id: str
    kind: str
    target: str
    before: Optional[dict[str, Any]] = None
    after: Optional[dict[str, Any]] = None
    action_id: str = ""
    applied_at: str = ""
    undone: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
