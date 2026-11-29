"""Reversible artifact file writes for the undo core (additive P11 bridge).

Wires ArtifactService writes into UndoLog without touching either frozen core:
the caller applies put_bytes, then record_file_write() registers inverse/forward
closures holding the before/after bytes. Entry snapshots are content metadata
(sha256/size_bytes); the bytes themselves live in the closures.

Conflict safety (contracts/tools-artifacts.md, no last-write-wins): both
callables re-read the current ETag and compare it with the state the entry
expects; any drift raises ArtifactError REVISION_CONFLICT carrying the latest
WorkspaceFile so the caller re-reads and merges. The restore/reapply itself is
conditional (put_bytes if_match / delete_path if_match), closing the race
between the check and the write. Undoing a creation (before_bytes=None)
tombstones the path; redo recreates it with If-None-Match: *.

Expected-state tracking is strict ETag equality: ANY intervening write — even
another entry's restore of identical bytes at a new revision — conflicts, so
stacked multi-entry undo chains need caller-side merge/re-record.
"""
from __future__ import annotations

import hashlib
from typing import Any, Optional

from services.artifacts.models import ArtifactError
from services.artifacts.paths import normalize_path
from services.artifacts.service import ArtifactService
from services.undo.models import UndoEntry
from services.undo.service import UndoLog


def snapshot_file(artifacts: ArtifactService, workspace_id: str, path: str) -> Optional[bytes]:
    """Before-state capture: current file bytes, or None when absent/tombstoned."""
    try:
        return artifacts.read_file(workspace_id, path)["content"]
    except ArtifactError as exc:
        if exc.code == "NOT_FOUND":
            return None
        raise


def _content_meta(data: Optional[bytes]) -> Optional[dict[str, Any]]:
    if data is None:
        return None
    return {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}


def _current_file(artifacts: ArtifactService, workspace_id: str, target: str) -> Optional[dict[str, Any]]:
    try:
        return artifacts.stat_path(workspace_id, target)
    except ArtifactError as exc:
        if exc.code == "NOT_FOUND":
            return None
        raise


def record_file_write(log: UndoLog, artifacts: ArtifactService, *, workspace_id: str, run_id: str,
                      path: str, before_bytes: Optional[bytes], after_bytes: bytes) -> str:
    """Record an already-applied file write; returns the undo action_id.

    The path must currently hold exactly ``after_bytes`` (the write the caller
    just applied); its ETag anchors the conflict-safe inverse/forward, and its
    media_type is reused for restore/reapply.
    """
    if not isinstance(after_bytes, bytes):
        raise ArtifactError("VALIDATION_FAILED", "after_bytes must be bytes")
    if before_bytes is not None and not isinstance(before_bytes, bytes):
        raise ArtifactError("VALIDATION_FAILED", "before_bytes must be bytes or None")
    target = normalize_path(path)
    node = _current_file(artifacts, workspace_id, target)
    if node is None or node.get("sha256") != hashlib.sha256(after_bytes).hexdigest():
        raise ArtifactError("REVISION_CONFLICT", "path does not hold the recorded after-content",
                            details={"current": node})
    media_type = node["media_type"]
    # Expected current state; None means "absent (tombstoned)". Mutated only by
    # the closures, which UndoLog serializes under its reentrant lock.
    state: dict[str, Optional[str]] = {"etag": node["etag"]}

    def _conflict(message: str, current: Optional[dict[str, Any]]) -> ArtifactError:
        return ArtifactError("REVISION_CONFLICT", message,
                             details={"expected_etag": state["etag"], "current": current})

    def inverse(_entry: UndoEntry) -> None:
        current = _current_file(artifacts, workspace_id, target)
        current_etag = current["etag"] if current is not None else None
        if current_etag != state["etag"]:
            raise _conflict("file changed since the recorded write; re-read and retry", current)
        if before_bytes is None:
            if current_etag is not None:
                artifacts.delete_path(workspace_id, target, run_id=run_id, if_match=current_etag)
            state["etag"] = None
        else:
            result = artifacts.put_bytes(workspace_id, target, before_bytes, run_id=run_id,
                                         if_match=current_etag, media_type=media_type)
            state["etag"] = result["file"]["etag"]

    def forward(_entry: UndoEntry) -> None:
        current = _current_file(artifacts, workspace_id, target)
        current_etag = current["etag"] if current is not None else None
        if current_etag != state["etag"]:
            raise _conflict("file changed since the undo; re-read and retry", current)
        condition = {"if_none_match": "*"} if current_etag is None else {"if_match": current_etag}
        result = artifacts.put_bytes(workspace_id, target, after_bytes, run_id=run_id,
                                     media_type=media_type, **condition)
        state["etag"] = result["file"]["etag"]

    entry = UndoEntry(workspace_id=workspace_id, run_id=run_id, kind="artifact.file_write",
                      target=target, before=_content_meta(before_bytes), after=_content_meta(after_bytes))
    return log.record(entry, inverse=inverse, forward=forward)
