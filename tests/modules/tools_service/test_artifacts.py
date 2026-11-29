"""ArtifactService: atomic writes, ETag/revision, tombstones, jail, quota, blob integrity."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from pathlib import Path

import pytest

from services.artifacts.models import ArtifactError
from services.artifacts.paths import normalize_path
from services.artifacts.service import ArtifactService
from tests.modules.tools_service.conftest import OTHER_WORKSPACE_ID, RUN_ID, WORKSPACE_ID

ETAG_PATTERN = re.compile(r'^"[1-9][0-9]*-[0-9a-f]{64}"$')


def put(artifacts, path, data=b"content", **kwargs):
    return artifacts.put_bytes(WORKSPACE_ID, path, data, run_id=RUN_ID, **kwargs)


def test_put_roundtrip_dto_shapes(artifacts, validate_schema):
    written = put(artifacts, "docs/a.txt", b"hello bytes")
    validate_schema(written["file"], "workspace-file")
    validate_schema(written["artifact"], "artifact-ref")
    assert written["file"]["size_bytes"] == len(b"hello bytes")
    assert written["file"]["sha256"] == hashlib.sha256(b"hello bytes").hexdigest()
    assert ETAG_PATTERN.fullmatch(written["file"]["etag"])
    assert written["artifact"]["uri"] == f"artifact://{written['artifact']['artifact_id']}"
    read = artifacts.read_file(WORKSPACE_ID, "docs/a.txt")
    assert read["content"] == b"hello bytes"
    assert read["artifact"]["artifact_id"] == written["artifact"]["artifact_id"]


def test_revision_monotonic_and_tombstone_no_reuse(artifacts):
    first = put(artifacts, "r.txt", b"v1")
    second = put(artifacts, "r.txt", b"v2", if_match=first["file"]["etag"])
    assert second["file"]["revision"] == 2
    deleted = artifacts.delete_path(WORKSPACE_ID, "r.txt", run_id=RUN_ID, if_match=second["file"]["etag"])
    assert deleted["revision"] == 3
    recreated = put(artifacts, "r.txt", b"v3")
    assert recreated["file"]["revision"] == 4
    assert recreated["artifact"]["artifact_id"] != second["artifact"]["artifact_id"]


def test_overwrite_requires_if_match_and_conflict_returns_current(artifacts):
    put(artifacts, "c.txt", b"v1")
    with pytest.raises(ArtifactError) as caught:
        put(artifacts, "c.txt", b"v2")
    assert caught.value.code == "REVISION_CONFLICT"
    assert caught.value.details["current"]["revision"] == 1
    with pytest.raises(ArtifactError) as caught:
        put(artifacts, "c.txt", b"v2", if_match='"1-' + "0" * 64 + '"')
    assert caught.value.code == "REVISION_CONFLICT"


def test_if_none_match_star_create_only(artifacts):
    put(artifacts, "once.txt", b"1", if_none_match="*")
    with pytest.raises(ArtifactError) as caught:
        put(artifacts, "once.txt", b"2", if_none_match="*")
    assert caught.value.code == "REVISION_CONFLICT"
    with pytest.raises(ArtifactError) as caught:
        put(artifacts, "once.txt", b"2", if_none_match="\"1-x\"")
    assert caught.value.code == "VALIDATION_FAILED"


def test_concurrent_writers_same_revision_only_one_wins(artifacts):
    put(artifacts, "race.txt", b"base")
    etag = artifacts.stat_path(WORKSPACE_ID, "race.txt")["etag"]
    outcomes: list[str] = []
    lock = threading.Lock()

    def writer(index: int):
        try:
            put(artifacts, "race.txt", f"writer-{index}".encode(), if_match=etag)
            result = "ok"
        except ArtifactError as exc:
            result = exc.code
        with lock:
            outcomes.append(result)

    threads = [threading.Thread(target=writer, args=(index,)) for index in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert outcomes.count("ok") == 1
    assert outcomes.count("REVISION_CONFLICT") == 5
    assert artifacts.stat_path(WORKSPACE_ID, "race.txt")["revision"] == 2


def test_concurrent_writers_different_paths_do_not_block(artifacts):
    errors: list[str] = []

    def writer(index: int):
        try:
            put(artifacts, f"parallel/p{index}.txt", b"x")
        except ArtifactError as exc:
            errors.append(f"{exc.code}: {exc.message}")

    threads = [threading.Thread(target=writer, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == [], errors


@pytest.mark.parametrize("path", [
    "/etc/passwd", "../escape.txt", "a/../../b.txt", "C:/windows/x", "a\\b.txt",
    "bad\x00name", "a//b.txt", "",
])
def test_path_normalization_rejects_escapes(path):
    with pytest.raises(ArtifactError) as caught:
        normalize_path(path)
    assert caught.value.code in ("FORBIDDEN", "VALIDATION_FAILED")


def test_symlink_escape_is_forbidden(artifacts, tmp_path):
    import shutil
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    jail_root = artifacts.executor_workspace(WORKSPACE_ID)
    link = jail_root / "link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this host")
    # Unknown paths never reveal whether an out-of-jail target exists.
    with pytest.raises(ArtifactError) as caught:
        artifacts.read_file(WORKSPACE_ID, "link/secret.txt")
    assert caught.value.code == "NOT_FOUND"
    # Writing through a symlink parent is forbidden before any byte lands outside.
    with pytest.raises(ArtifactError) as caught:
        put(artifacts, "link/new.txt", b"x")
    assert caught.value.code == "FORBIDDEN"
    assert not (outside / "new.txt").exists()
    # A DB-tracked directory swapped for a symlink cannot be deleted or moved.
    put(artifacts, "real/sub.txt", b"x")
    shutil.rmtree(jail_root / "real")
    (jail_root / "real").symlink_to(outside, target_is_directory=True)
    etag = artifacts.stat_path(WORKSPACE_ID, "real")["etag"]
    with pytest.raises(ArtifactError) as caught:
        artifacts.delete_path(WORKSPACE_ID, "real", run_id=RUN_ID, if_match=etag)
    assert caught.value.code == "FORBIDDEN"
    with pytest.raises(ArtifactError) as caught:
        artifacts.move_path(WORKSPACE_ID, "real", "real2", run_id=RUN_ID)
    assert caught.value.code == "FORBIDDEN"
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "secret"


def test_symlink_in_tree_blocks_delete_move_copy(artifacts, tmp_path):
    put(artifacts, "tree/a.txt", b"a")
    jail_root = artifacts.executor_workspace(WORKSPACE_ID)
    try:
        (jail_root / "tree" / "lnk").symlink_to(tmp_path / "elsewhere")
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this host")
    etag = artifacts.stat_path(WORKSPACE_ID, "tree")["etag"]
    for operation in (
        lambda: artifacts.delete_path(WORKSPACE_ID, "tree", run_id=RUN_ID, if_match=etag),
        lambda: artifacts.move_path(WORKSPACE_ID, "tree", "tree-moved", run_id=RUN_ID),
        lambda: artifacts.copy_path(WORKSPACE_ID, "tree", "tree-copy", run_id=RUN_ID),
    ):
        with pytest.raises(ArtifactError) as caught:
            operation()
        assert caught.value.code == "FORBIDDEN"


def test_workspace_root_cannot_be_deleted(artifacts):
    with pytest.raises(ArtifactError) as caught:
        artifacts.delete_path(WORKSPACE_ID, ".", run_id=RUN_ID, if_match='"1-x"')
    assert caught.value.code == "FORBIDDEN"
    assert artifacts.stat_path(WORKSPACE_ID, ".")["kind"] == "directory"


def test_cross_workspace_access_is_not_found(artifacts):
    written = put(artifacts, "private.txt", b"private")
    with pytest.raises(ArtifactError) as caught:
        artifacts.read_file(OTHER_WORKSPACE_ID, "private.txt")
    assert caught.value.code == "NOT_FOUND"
    with pytest.raises(ArtifactError) as caught:
        artifacts.get_artifact(OTHER_WORKSPACE_ID, written["artifact"]["artifact_id"])
    assert caught.value.code == "NOT_FOUND"


def test_quota_and_file_size_limits(tmp_path):
    small = ArtifactService(tmp_path / "small-store", max_file_bytes=1024, workspace_quota_bytes=2048)
    small.put_bytes(WORKSPACE_ID, "a.bin", b"x" * 1024, run_id=RUN_ID)
    with pytest.raises(ArtifactError) as caught:
        small.put_bytes(WORKSPACE_ID, "big.bin", b"x" * 1025, run_id=RUN_ID)
    assert caught.value.code == "FILE_TOO_LARGE"
    small.put_bytes(WORKSPACE_ID, "b.bin", b"y" * 1024, run_id=RUN_ID)
    with pytest.raises(ArtifactError) as caught:
        small.put_bytes(WORKSPACE_ID, "c.bin", b"z" * 1024, run_id=RUN_ID)
    assert caught.value.code == "QUOTA_EXCEEDED"


def test_content_addressed_dedup_counts_quota_once(tmp_path):
    store = ArtifactService(tmp_path / "dedup-store", workspace_quota_bytes=1500)
    data = b"shared bytes" * 64
    store.put_bytes(WORKSPACE_ID, "one.bin", data, run_id=RUN_ID)
    store.put_bytes(WORKSPACE_ID, "two.bin", data, run_id=RUN_ID)
    blobs = list((store.executor_workspace(WORKSPACE_ID).parent / "blobs").iterdir())
    assert len(blobs) == 1
    with pytest.raises(ArtifactError) as caught:
        store.put_bytes(WORKSPACE_ID, "three.bin", b"other" * 200, run_id=RUN_ID)
    assert caught.value.code == "QUOTA_EXCEEDED"


def test_corrupt_blob_fails_integrity_check(artifacts):
    written = put(artifacts, "integrity.txt", b"trustworthy")
    blob = artifacts.executor_workspace(WORKSPACE_ID).parent / "blobs" / written["artifact"]["sha256"]
    os.chmod(blob, 0o600)
    blob.write_bytes(b"tampered!!")
    with pytest.raises(ArtifactError) as caught:
        artifacts.read_file(WORKSPACE_ID, "integrity.txt")
    assert caught.value.code == "ARTIFACT_CORRUPT"


def test_directory_etag_tracks_children(artifacts):
    put(artifacts, "d/a.txt", b"a")
    before = artifacts.stat_path(WORKSPACE_ID, "d")["etag"]
    put(artifacts, "d/b.txt", b"b")
    after = artifacts.stat_path(WORKSPACE_ID, "d")["etag"]
    assert before != after
    assert ETAG_PATTERN.fullmatch(after)


def test_edit_text_service_rules(artifacts):
    put(artifacts, "edit.txt", b"one two one")
    etag = artifacts.stat_path(WORKSPACE_ID, "edit.txt")["etag"]
    with pytest.raises(ArtifactError) as caught:
        artifacts.edit_text(WORKSPACE_ID, "edit.txt", "one", "1", run_id=RUN_ID, if_match=etag)
    assert caught.value.code == "EDIT_NOT_UNIQUE"
    edited = artifacts.edit_text(WORKSPACE_ID, "edit.txt", "one", "1", run_id=RUN_ID,
                                 if_match=etag, replace_all=True)
    assert edited["replacements"] == 2
    assert artifacts.read_file(WORKSPACE_ID, "edit.txt")["content"] == b"1 two 1"
    with pytest.raises(ArtifactError) as caught:
        artifacts.edit_text(WORKSPACE_ID, "edit.txt", "absent", "x", run_id=RUN_ID,
                            if_match=edited["file"]["etag"])
    assert caught.value.code == "EDIT_NO_MATCH"


def test_edit_text_requires_utf8(artifacts):
    put(artifacts, "binary.bin", b"\xff\xfe\x00")
    etag = artifacts.stat_path(WORKSPACE_ID, "binary.bin")["etag"]
    with pytest.raises(ArtifactError) as caught:
        artifacts.edit_text(WORKSPACE_ID, "binary.bin", "x", "y", run_id=RUN_ID, if_match=etag)
    assert caught.value.code == "VALIDATION_FAILED"


def test_media_type_is_validated_not_sniffed_here(artifacts):
    with pytest.raises(ArtifactError) as caught:
        put(artifacts, "x.txt", b"x", media_type="TEXT/HTML")
    assert caught.value.code == "VALIDATION_FAILED"
    written = put(artifacts, "page.html", b"<html></html>", media_type="text/html")
    assert written["file"]["media_type"] == "text/html"


def test_list_directory_pagination_and_validation(artifacts):
    for index in range(7):
        put(artifacts, f"page/{index:02d}.txt", b"x")
    first = artifacts.list_directory(WORKSPACE_ID, "page", max_entries=3)
    assert len(first["entries"]) == 3
    assert first["next_cursor"] == "3"
    second = artifacts.list_directory(WORKSPACE_ID, "page", max_entries=3, cursor=first["next_cursor"])
    assert second["entries"][0]["name"] == "03.txt"
    with pytest.raises(ArtifactError) as caught:
        artifacts.list_directory(WORKSPACE_ID, "page", cursor="not-a-number")
    assert caught.value.code == "VALIDATION_FAILED"
    with pytest.raises(ArtifactError) as caught:
        artifacts.list_directory(WORKSPACE_ID, "page", max_entries=0)
    assert caught.value.code == "VALIDATION_FAILED"


def test_search_files_worker_timeout_and_hits(artifacts):
    put(artifacts, "search/a.txt", b"alpha\nbeta\n")
    found = artifacts.search_files(WORKSPACE_ID, "alpha", "search", max_hits=5, timeout_ms=15000)
    assert found["hits"][0]["path"] == "search/a.txt"
    assert found["hits"][0]["line"] == 1
    put(artifacts, "search/evil.txt", b"a" * 48 + b"c\n")
    with pytest.raises(ArtifactError) as caught:
        artifacts.search_files(WORKSPACE_ID, r"(a+)+b", "search", timeout_ms=400)
    assert caught.value.code == "REGEX_TIMEOUT"


def test_crash_recovery_restores_pre_commit_state(tmp_path):
    root = tmp_path / "recovery-store"
    store = ArtifactService(root)
    store.put_bytes(WORKSPACE_ID, "f.txt", b"old", run_id=RUN_ID)
    jail = store.executor_workspace(WORKSPACE_ID)
    new_data = b"new-uncommitted"
    new_sha = hashlib.sha256(new_data).hexdigest()
    store._store_blob(WORKSPACE_ID, new_data, new_sha)
    temp = jail / ".f.txt.atlas-crash.tmp"
    temp.write_bytes(new_data)
    journal = {"workspace_id": WORKSPACE_ID, "path": "f.txt", "sha256": new_sha,
               "artifact_id": f"art_{uuid.uuid4()}", "temp": temp.name}
    journal_path = store._journal_path(WORKSPACE_ID, uuid.uuid4().hex)
    journal_path.write_text(json.dumps(journal), encoding="utf-8")
    reopened = ArtifactService(root)
    assert reopened.read_file(WORKSPACE_ID, "f.txt")["content"] == b"old"
    assert reopened.stat_path(WORKSPACE_ID, "f.txt")["revision"] == 1
    assert not temp.exists()
    assert not journal_path.exists()
    assert not (jail.parent / "blobs" / new_sha).exists()


def test_crash_recovery_keeps_committed_state(tmp_path):
    root = tmp_path / "recovery-committed"
    store = ArtifactService(root)
    store.put_bytes(WORKSPACE_ID, "f.txt", b"old", run_id=RUN_ID)
    written = store.put_bytes(WORKSPACE_ID, "f.txt", b"new", run_id=RUN_ID,
                              if_match=store.stat_path(WORKSPACE_ID, "f.txt")["etag"])
    journal = {"workspace_id": WORKSPACE_ID, "path": "f.txt",
               "sha256": written["artifact"]["sha256"],
               "artifact_id": written["artifact"]["artifact_id"], "temp": ".f.txt.leftover.tmp"}
    journal_path = store._journal_path(WORKSPACE_ID, uuid.uuid4().hex)
    journal_path.write_text(json.dumps(journal), encoding="utf-8")
    reopened = ArtifactService(root)
    assert reopened.read_file(WORKSPACE_ID, "f.txt")["content"] == b"new"
    assert reopened.stat_path(WORKSPACE_ID, "f.txt")["revision"] == 2
    assert not journal_path.exists()


def test_failed_write_leaves_no_temp_or_journal(artifacts, monkeypatch):
    put(artifacts, "stable.txt", b"stable")
    jail = artifacts.executor_workspace(WORKSPACE_ID)
    real_replace = os.replace

    def failing_replace(src, dst):
        if str(dst).endswith("rollback.txt"):
            raise OSError("synthetic disk failure before rename")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(ArtifactError):
        put(artifacts, "rollback.txt", b"never committed")
    monkeypatch.undo()
    assert not (jail / "rollback.txt").exists()
    assert list(jail.parent.glob("journals/*.json")) == []
    assert list(jail.glob(".rollback.txt.*")) == []
    assert artifacts.read_file(WORKSPACE_ID, "stable.txt")["content"] == b"stable"


def test_invalid_identities_are_rejected(artifacts):
    with pytest.raises(ArtifactError) as caught:
        artifacts.put_bytes("ws_bad", "a.txt", b"x", run_id=RUN_ID)
    assert caught.value.code == "VALIDATION_FAILED"
    with pytest.raises(ArtifactError) as caught:
        artifacts.put_bytes(WORKSPACE_ID, "a.txt", b"x", run_id="run_bad")
    assert caught.value.code == "VALIDATION_FAILED"
    with pytest.raises(ArtifactError) as caught:
        artifacts.put_bytes(WORKSPACE_ID, "a.txt", "not bytes", run_id=RUN_ID)
    assert caught.value.code == "VALIDATION_FAILED"


def test_no_host_paths_in_public_dtos(artifacts):
    written = put(artifacts, "meta.txt", b"x")
    serialized = json.dumps(written, ensure_ascii=False)
    assert str(artifacts.executor_workspace(WORKSPACE_ID)) not in serialized
    assert "artifact-store" not in serialized
    assert "C:\\" not in serialized and "/tmp/" not in serialized
