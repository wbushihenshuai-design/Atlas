"""Bounded in-memory undo core (P11 foundation).

Pure core: no HTTP routes, no artifact/employee coupling. The gateway ``/api/undo/*``
routes and the artifact-inverse wiring are follow-ups owned by the parent task; they
register per-entry ``inverse``/``forward`` callables (or rely on the before/after
snapshots surfaced in every result DTO).

Semantics:
- record() stamps ``action_id`` (``undo_<uuid4>``) and RFC 3339 UTC ``applied_at``.
- undo()/redo() are idempotent: repeating them returns the identical result DTO and
  never invokes the callable twice. Unknown ids and cross-workspace access both raise
  ``NOT_FOUND`` with the same message, so existence in another workspace never leaks
  (contracts/README.md 404 rule).
- A failing inverse/forward propagates and leaves the entry state unchanged.
- Bounded: at most ``max_entries`` globally; the oldest recorded entries are evicted
  FIFO and can no longer be undone. In-memory only: a restart drops the log.
"""
from __future__ import annotations

import re
import threading
import uuid
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from services.undo.models import UndoEntry, UndoError

_WORKSPACE_RE = re.compile(r"^ws_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_RUN_RE = re.compile(r"^run_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_ACTION_RE = re.compile(r"^undo_[0-9a-f-]{36}$")

Inverse = Callable[[UndoEntry], None]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class UndoLog:
    """Workspace-isolated, bounded log of reversible actions (newest-first listing)."""

    def __init__(self, *, max_entries: int = 1000):
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        self.max_entries = max_entries
        # Insertion order == recording order; undo/redo replace values in place,
        # which preserves ordering. Values: (entry, inverse, forward).
        self._records: dict[str, tuple[UndoEntry, Optional[Inverse], Optional[Inverse]]] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _validate_workspace(workspace_id: str) -> None:
        if not isinstance(workspace_id, str) or not _WORKSPACE_RE.fullmatch(workspace_id):
            raise UndoError("VALIDATION_FAILED", "workspace_id must be a contract workspace identifier")

    def _validate_entry(self, entry: UndoEntry) -> None:
        self._validate_workspace(entry.workspace_id)
        if not isinstance(entry.run_id, str) or not _RUN_RE.fullmatch(entry.run_id):
            raise UndoError("VALIDATION_FAILED", "run_id must be a contract run identifier")
        if not isinstance(entry.kind, str) or not entry.kind:
            raise UndoError("VALIDATION_FAILED", "kind must be a non-empty string")
        if not isinstance(entry.target, str) or not entry.target:
            raise UndoError("VALIDATION_FAILED", "target must be a non-empty string")
        for name in ("before", "after"):
            snapshot = getattr(entry, name)
            if snapshot is not None and not isinstance(snapshot, dict):
                raise UndoError("VALIDATION_FAILED", f"{name} snapshot must be a JSON object or null")
        if entry.action_id and not _ACTION_RE.fullmatch(entry.action_id):
            raise UndoError("VALIDATION_FAILED", "action_id must be undo_ plus a lowercase UUID")
        if entry.applied_at:
            try:
                parsed = datetime.fromisoformat(entry.applied_at.replace("Z", "+00:00"))
            except (TypeError, ValueError):
                raise UndoError("VALIDATION_FAILED", "applied_at must be RFC 3339 UTC") from None
            if parsed.tzinfo is None:
                raise UndoError("VALIDATION_FAILED", "applied_at must carry an explicit timezone")

    def record(self, entry: UndoEntry, *, inverse: Optional[Inverse] = None,
               forward: Optional[Inverse] = None) -> str:
        """Record an already-applied reversible action; returns its action_id.

        Caller-supplied ``action_id``/``applied_at`` are honored (idempotent recording
        by stable key); a duplicate action_id raises CONFLICT. Snapshots are copied so
        later caller mutation cannot corrupt the restore point. ``inverse(entry)`` is
        invoked by undo(), ``forward(entry)`` by redo(); entries without callables are
        declarative — undo/redo only flip state and surface the snapshots.
        """
        if not isinstance(entry, UndoEntry):
            raise UndoError("VALIDATION_FAILED", "entry must be an UndoEntry")
        self._validate_entry(entry)
        action_id = entry.action_id or f"undo_{uuid.uuid4()}"
        stamped = replace(entry, action_id=action_id, applied_at=entry.applied_at or _now(),
                          undone=False, before=deepcopy(entry.before), after=deepcopy(entry.after))
        with self._lock:
            if action_id in self._records:
                raise UndoError("CONFLICT", "action_id is already recorded")
            self._records[action_id] = (stamped, inverse, forward)
            while len(self._records) > self.max_entries:
                del self._records[next(iter(self._records))]
        return action_id

    def _lookup(self, action_id: str, workspace_id: str) -> tuple[UndoEntry, Optional[Inverse], Optional[Inverse]]:
        self._validate_workspace(workspace_id)
        record = self._records.get(action_id) if isinstance(action_id, str) else None
        # Same error for unknown ids and foreign workspaces: no existence leak.
        if record is None or record[0].workspace_id != workspace_id:
            raise UndoError("NOT_FOUND", "undo action does not exist")
        return record

    def undo(self, action_id: str, workspace_id: str) -> dict[str, Any]:
        """Apply the inverse / restore the before-state; idempotent (double-undo is a
        no-op returning the identical result). Callables run under the reentrant log
        lock; a failure propagates and leaves the entry applied."""
        with self._lock:
            entry, inverse, forward = self._lookup(action_id, workspace_id)
            if entry.undone:
                return entry.to_dict()
            if inverse is not None:
                inverse(entry)
            updated = replace(entry, undone=True)
            self._records[action_id] = (updated, inverse, forward)
            return updated.to_dict()

    def redo(self, action_id: str, workspace_id: str) -> dict[str, Any]:
        """Re-apply a previously undone action; idempotent like undo()."""
        with self._lock:
            entry, inverse, forward = self._lookup(action_id, workspace_id)
            if not entry.undone:
                return entry.to_dict()
            if forward is not None:
                forward(entry)
            updated = replace(entry, undone=False)
            self._records[action_id] = (updated, inverse, forward)
            return updated.to_dict()

    def list(self, workspace_id: str) -> list[dict[str, Any]]:
        """Entries of one workspace, newest recorded first."""
        self._validate_workspace(workspace_id)
        with self._lock:
            return [entry.to_dict() for entry, _, _ in reversed(self._records.values())
                    if entry.workspace_id == workspace_id]
