"""Undo<->ArtifactService bridge on REAL services: temp-dir storage, no fakes.

Covers write->undo->redo round-trips, double-undo idempotency, creation-undo
tombstones, and conflict-safe inverse/forward refusal when the file changed
externally (contracts/tools-artifacts.md: revision mismatch -> REVISION_CONFLICT
with the latest WorkspaceFile; no last-write-wins).
"""
from __future__ import annotations

import hashlib

import pytest

from services.artifacts.models import ArtifactError
from services.artifacts.service import ArtifactService
from services.undo import UndoLog
from services.undo.artifacts import record_file_write, snapshot_file

WORKSPACE_ID = "ws_019b0000-0000-7000-8000-000000000002"
RUN_ID = "run_019b0000-0000-7000-8000-000000000003"

BEFORE = b"before-bytes\n"
AFTER = b"after-bytes\n"
EXTERNAL = b"external-edit\n"


@pytest.fixture
def artifacts(tmp_path) -> ArtifactService:
    return ArtifactService(tmp_path / "artifact-store")


@pytest.fixture
def log() -> UndoLog:
    return UndoLog()


def put(artifacts, path, data, **kwargs):
    return artifacts.put_bytes(WORKSPACE_ID, path, data, run_id=RUN_ID, **kwargs)


def content(artifacts, path):
    return artifacts.read_file(WORKSPACE_ID, path)["content"]


def apply_and_record(log, artifacts, path, data, **put_kwargs):
    """Caller flow: capture the before-state, apply the write, then record it."""
    before = snapshot_file(artifacts, WORKSPACE_ID, path)
    if_match = artifacts.stat_path(WORKSPACE_ID, path)["etag"] if before is not None else None
    result = put(artifacts, path, data, if_match=if_match, **put_kwargs)
    action_id = record_file_write(log, artifacts, workspace_id=WORKSPACE_ID, run_id=RUN_ID,
                                  path=path, before_bytes=before, after_bytes=data)
    return action_id, result


def test_snapshot_file_captures_bytes_or_none(artifacts):
    assert snapshot_file(artifacts, WORKSPACE_ID, "docs/a.txt") is None
    put(artifacts, "docs/a.txt", BEFORE)
    assert snapshot_file(artifacts, WORKSPACE_ID, "docs/a.txt") == BEFORE
    etag = artifacts.stat_path(WORKSPACE_ID, "docs/a.txt")["etag"]
    artifacts.delete_path(WORKSPACE_ID, "docs/a.txt", run_id=RUN_ID, if_match=etag)
    assert snapshot_file(artifacts, WORKSPACE_ID, "docs/a.txt") is None


def test_recorded_entry_dto_shape(log, artifacts):
    put(artifacts, "docs/a.txt", BEFORE)
    action_id, _ = apply_and_record(log, artifacts, "docs/a.txt", AFTER)
    row = log.list(WORKSPACE_ID)[0]
    assert row["action_id"] == action_id
    assert row["workspace_id"] == WORKSPACE_ID
    assert row["run_id"] == RUN_ID
    assert row["kind"] == "artifact.file_write"
    assert row["target"] == "docs/a.txt"
    assert row["before"] == {"sha256": hashlib.sha256(BEFORE).hexdigest(), "size_bytes": len(BEFORE)}
    assert row["after"] == {"sha256": hashlib.sha256(AFTER).hexdigest(), "size_bytes": len(AFTER)}
    assert row["undone"] is False


def test_write_undo_restores_before_and_redo_reapplies_after(log, artifacts):
    put(artifacts, "docs/a.txt", BEFORE)
    action_id, written = apply_and_record(log, artifacts, "docs/a.txt", AFTER)
    assert content(artifacts, "docs/a.txt") == AFTER

    undone = log.undo(action_id, WORKSPACE_ID)
    assert undone["undone"] is True
    assert content(artifacts, "docs/a.txt") == BEFORE
    restored = artifacts.stat_path(WORKSPACE_ID, "docs/a.txt")
    assert restored["revision"] == written["file"]["revision"] + 1
    assert restored["sha256"] == hashlib.sha256(BEFORE).hexdigest()

    redone = log.redo(action_id, WORKSPACE_ID)
    assert redone["undone"] is False
    assert content(artifacts, "docs/a.txt") == AFTER
    assert artifacts.stat_path(WORKSPACE_ID, "docs/a.txt")["revision"] == restored["revision"] + 1


def test_double_undo_is_noop(log, artifacts):
    put(artifacts, "docs/a.txt", BEFORE)
    action_id, _ = apply_and_record(log, artifacts, "docs/a.txt", AFTER)
    first = log.undo(action_id, WORKSPACE_ID)
    etag_after_undo = artifacts.stat_path(WORKSPACE_ID, "docs/a.txt")["etag"]
    second = log.undo(action_id, WORKSPACE_ID)
    assert first == second
    assert content(artifacts, "docs/a.txt") == BEFORE
    # The second undo must not have written again (no revision bump).
    assert artifacts.stat_path(WORKSPACE_ID, "docs/a.txt")["etag"] == etag_after_undo


def test_undo_of_created_file_tombstones(log, artifacts):
    action_id, written = apply_and_record(log, artifacts, "new.txt", AFTER)
    assert written["file"]["revision"] == 1
    assert log.list(WORKSPACE_ID)[0]["before"] is None

    log.undo(action_id, WORKSPACE_ID)
    with pytest.raises(ArtifactError) as caught:
        artifacts.read_file(WORKSPACE_ID, "new.txt")
    assert caught.value.code == "NOT_FOUND"
    # Tombstone proof: recreation must not reuse revisions (create=1, delete=2).
    recreated = put(artifacts, "new.txt", b"recreated", if_none_match="*")
    assert recreated["file"]["revision"] == 3


def test_created_file_undo_then_redo_recreates(log, artifacts):
    action_id, _ = apply_and_record(log, artifacts, "new.txt", AFTER)
    log.undo(action_id, WORKSPACE_ID)
    log.redo(action_id, WORKSPACE_ID)
    assert content(artifacts, "new.txt") == AFTER
    assert artifacts.stat_path(WORKSPACE_ID, "new.txt")["revision"] == 3


def test_inverse_refuses_external_change_and_keeps_entry_applied(log, artifacts):
    put(artifacts, "docs/a.txt", BEFORE)
    action_id, written = apply_and_record(log, artifacts, "docs/a.txt", AFTER)
    put(artifacts, "docs/a.txt", EXTERNAL, if_match=written["file"]["etag"])

    with pytest.raises(ArtifactError) as caught:
        log.undo(action_id, WORKSPACE_ID)
    assert caught.value.code == "REVISION_CONFLICT"
    assert caught.value.details["expected_etag"] == written["file"]["etag"]
    assert caught.value.details["current"]["sha256"] == hashlib.sha256(EXTERNAL).hexdigest()
    # No blind overwrite: the external content survives and the entry stays applied.
    assert content(artifacts, "docs/a.txt") == EXTERNAL
    assert log.list(WORKSPACE_ID)[0]["undone"] is False
    # Retrying without a fresh recording conflicts again; redo is a no-op (not undone).
    with pytest.raises(ArtifactError) as again:
        log.undo(action_id, WORKSPACE_ID)
    assert again.value.code == "REVISION_CONFLICT"
    assert log.redo(action_id, WORKSPACE_ID)["undone"] is False
    assert content(artifacts, "docs/a.txt") == EXTERNAL


def test_inverse_conflicts_when_file_deleted_externally(log, artifacts):
    put(artifacts, "docs/a.txt", BEFORE)
    action_id, written = apply_and_record(log, artifacts, "docs/a.txt", AFTER)
    artifacts.delete_path(WORKSPACE_ID, "docs/a.txt", run_id=RUN_ID, if_match=written["file"]["etag"])
    with pytest.raises(ArtifactError) as caught:
        log.undo(action_id, WORKSPACE_ID)
    assert caught.value.code == "REVISION_CONFLICT"
    assert caught.value.details["current"] is None


def test_redo_refuses_external_change_after_undo(log, artifacts):
    put(artifacts, "docs/a.txt", BEFORE)
    action_id, _ = apply_and_record(log, artifacts, "docs/a.txt", AFTER)
    log.undo(action_id, WORKSPACE_ID)
    restored_etag = artifacts.stat_path(WORKSPACE_ID, "docs/a.txt")["etag"]
    put(artifacts, "docs/a.txt", EXTERNAL, if_match=restored_etag)
    with pytest.raises(ArtifactError) as caught:
        log.redo(action_id, WORKSPACE_ID)
    assert caught.value.code == "REVISION_CONFLICT"
    assert content(artifacts, "docs/a.txt") == EXTERNAL
    assert log.list(WORKSPACE_ID)[0]["undone"] is True


def test_repeated_undo_redo_cycles_track_revisions(log, artifacts):
    put(artifacts, "docs/a.txt", BEFORE)
    action_id, _ = apply_and_record(log, artifacts, "docs/a.txt", AFTER)
    revision = artifacts.stat_path(WORKSPACE_ID, "docs/a.txt")["revision"]
    for operation, expected in ((log.undo, BEFORE), (log.redo, AFTER),
                                (log.undo, BEFORE), (log.redo, AFTER)):
        operation(action_id, WORKSPACE_ID)
        revision += 1
        node = artifacts.stat_path(WORKSPACE_ID, "docs/a.txt")
        assert node["revision"] == revision
        assert content(artifacts, "docs/a.txt") == expected


def test_restore_preserves_recorded_media_type(log, artifacts):
    put(artifacts, "docs/a.bin", BEFORE, media_type="application/vnd.atlas+json")
    action_id, _ = apply_and_record(log, artifacts, "docs/a.bin", AFTER,
                                    media_type="application/vnd.atlas+json")
    log.undo(action_id, WORKSPACE_ID)
    assert artifacts.stat_path(WORKSPACE_ID, "docs/a.bin")["media_type"] == "application/vnd.atlas+json"
    log.redo(action_id, WORKSPACE_ID)
    assert artifacts.stat_path(WORKSPACE_ID, "docs/a.bin")["media_type"] == "application/vnd.atlas+json"


def test_target_path_is_normalized(log, artifacts):
    put(artifacts, "docs/a.txt", BEFORE)
    action_id, _ = apply_and_record(log, artifacts, "docs/./a.txt", AFTER)
    assert log.list(WORKSPACE_ID)[0]["target"] == "docs/a.txt"
    log.undo(action_id, WORKSPACE_ID)
    assert content(artifacts, "docs/a.txt") == BEFORE


def test_record_requires_path_to_hold_after_bytes(log, artifacts):
    put(artifacts, "docs/a.txt", AFTER)
    with pytest.raises(ArtifactError) as caught:
        record_file_write(log, artifacts, workspace_id=WORKSPACE_ID, run_id=RUN_ID,
                          path="docs/a.txt", before_bytes=None, after_bytes=b"different")
    assert caught.value.code == "REVISION_CONFLICT"
    assert caught.value.details["current"]["sha256"] == hashlib.sha256(AFTER).hexdigest()
    assert log.list(WORKSPACE_ID) == []
    with pytest.raises(ArtifactError) as missing:
        record_file_write(log, artifacts, workspace_id=WORKSPACE_ID, run_id=RUN_ID,
                          path="absent.txt", before_bytes=None, after_bytes=AFTER)
    assert missing.value.code == "REVISION_CONFLICT"


@pytest.mark.parametrize("kwargs", [
    {"before_bytes": None, "after_bytes": None},
    {"before_bytes": None, "after_bytes": "text"},
    {"before_bytes": "text", "after_bytes": AFTER},
])
def test_record_validates_byte_arguments(log, artifacts, kwargs):
    with pytest.raises(ArtifactError) as caught:
        record_file_write(log, artifacts, workspace_id=WORKSPACE_ID, run_id=RUN_ID,
                          path="docs/a.txt", **kwargs)
    assert caught.value.code == "VALIDATION_FAILED"
