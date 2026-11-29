"""Local ArtifactService owner: immutable blobs, revisioned paths and atomic writes.

One service instance owns its storage directory. API results contain contract DTOs,
never host paths. Production deployment must keep this owner singleton per storage
root (or replace the local lock/DB adapter without weakening the same semantics).
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import multiprocessing
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Optional

from services.artifacts.models import ArtifactError, ArtifactRef, WorkspaceFile
from services.artifacts.paths import WorkspaceJail, normalize_path

_ZERO_SHA = "0" * 64
_SYSTEM_RUN = "run_00000000-0000-7000-8000-000000000000"
_WORKSPACE_RE = re.compile(r"^ws_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_RUN_RE = re.compile(r"^run_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _rollback(db: sqlite3.Connection) -> None:
    if db.in_transaction:
        db.execute("ROLLBACK")


def _force_unlink(path: Path) -> None:
    """Windows refuses to delete read-only files; blobs are stored 0o400."""
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        try:
            os.chmod(path, 0o600)
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _media_type(path: str, supplied: Optional[str]) -> str:
    value = supplied or mimetypes.guess_type(path)[0] or "application/octet-stream"
    if not re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", value):
        raise ArtifactError("VALIDATION_FAILED", "media_type must be a lowercase type/subtype without parameters")
    return value


def _regex_worker(items: list[tuple[str, str]], pattern: str, max_hits: int, connection: Any) -> None:
    """Isolated so catastrophic regular expressions can actually be terminated."""
    try:
        rx = re.compile(pattern)
        hits = []
        for relative, blob in items:
            with open(blob, "rb") as handle:
                text = handle.read().decode("utf-8", errors="ignore")
            for line_number, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append({"path": relative, "line": line_number, "text": line.strip()[:200]})
                    if len(hits) >= max_hits:
                        connection.send({"hits": hits, "truncated": True})
                        return
        connection.send({"hits": hits, "truncated": False})
    except Exception as exc:
        connection.send({"error": type(exc).__name__})
    finally:
        connection.close()


class ArtifactService:
    def __init__(self, storage_root: os.PathLike[str] | str, *, max_file_bytes: int = 16 * 1024 * 1024,
                 workspace_quota_bytes: int = 64 * 1024 * 1024):
        if max_file_bytes < 1 or workspace_quota_bytes < 1:
            raise ValueError("artifact limits must be positive")
        self._root = Path(storage_root).resolve()
        self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._db_path = self._root / "artifacts.sqlite3"
        self.max_file_bytes = max_file_bytes
        self.workspace_quota_bytes = workspace_quota_bytes
        self._jails: dict[str, WorkspaceJail] = {}
        self._locks: dict[tuple[str, str], threading.RLock] = {}
        self._blob_locks: dict[tuple[str, str], threading.Lock] = {}
        self._lock_guard = threading.Lock()
        self._init_db()
        self._recover_journals()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._db_path, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _init_db(self) -> None:
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    media_type TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    created_by_run_id TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS artifacts_ws_sha ON artifacts(workspace_id, sha256);
                CREATE TABLE IF NOT EXISTS nodes (
                    workspace_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    artifact_id TEXT,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    media_type TEXT NOT NULL,
                    updated_by_run_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(workspace_id, path)
                );
                CREATE INDEX IF NOT EXISTS nodes_ws_kind ON nodes(workspace_id, kind);
            """)

    @staticmethod
    def _validate_workspace(workspace_id: str) -> None:
        if not isinstance(workspace_id, str) or not _WORKSPACE_RE.fullmatch(workspace_id):
            raise ArtifactError("VALIDATION_FAILED", "workspace_id must be a contract workspace identifier")

    @staticmethod
    def _validate_run(run_id: str) -> None:
        if not isinstance(run_id, str) or not _RUN_RE.fullmatch(run_id):
            raise ArtifactError("VALIDATION_FAILED", "run_id must be a contract run identifier")

    def _jail(self, workspace_id: str) -> WorkspaceJail:
        self._validate_workspace(workspace_id)
        with self._lock_guard:
            if workspace_id not in self._jails:
                base = self._root / "workspaces" / workspace_id
                jail = WorkspaceJail(base / "files")
                (base / "blobs").mkdir(parents=True, exist_ok=True, mode=0o700)
                (base / "tmp").mkdir(parents=True, exist_ok=True, mode=0o700)
                (base / "journals").mkdir(parents=True, exist_ok=True, mode=0o700)
                self._jails[workspace_id] = jail
                with self._db() as db:
                    db.execute("""
                        INSERT OR IGNORE INTO nodes VALUES (?, '.', 'directory', 1, NULL, ?, 0,
                            'application/octet-stream', ?, ?)
                    """, (workspace_id, _ZERO_SHA, _SYSTEM_RUN, _now()))
            return self._jails[workspace_id]

    def executor_workspace(self, workspace_id: str) -> Path:
        """Trusted in-process executor binding; never an authorization token or HTTP DTO."""
        return self._jail(workspace_id).root

    @contextmanager
    def _locked(self, workspace_id: str, paths: list[str]) -> Iterator[None]:
        locks = []
        with self._lock_guard:
            for path in sorted(set(paths)):
                key = (workspace_id, path)
                locks.append(self._locks.setdefault(key, threading.RLock()))
        for lock in locks:
            lock.acquire()
        try:
            yield
        finally:
            for lock in reversed(locks):
                lock.release()

    @staticmethod
    def _node(db: sqlite3.Connection, workspace_id: str, path: str) -> Optional[sqlite3.Row]:
        return db.execute("SELECT * FROM nodes WHERE workspace_id=? AND path=?",
                          (workspace_id, path)).fetchone()

    @staticmethod
    def _nodes(db: sqlite3.Connection, workspace_id: str) -> list[sqlite3.Row]:
        return list(db.execute("SELECT * FROM nodes WHERE workspace_id=?", (workspace_id,)))

    @staticmethod
    def _live(row: Optional[sqlite3.Row]) -> bool:
        return row is not None and row["kind"] in ("file", "directory")

    def _etag(self, db: sqlite3.Connection, row: sqlite3.Row) -> str:
        if row["kind"] != "directory":
            return f'"{row["revision"]}-{row["sha256"]}"'
        manifest = []
        prefix = "." if row["path"] == "." else row["path"] + "/"
        for child in self._nodes(db, row["workspace_id"]):
            if child["path"] == row["path"] or child["kind"] not in ("file", "directory"):
                continue
            if row["path"] == "." or child["path"].startswith(prefix):
                manifest.append(f'{child["path"]}\0{child["kind"]}\0{child["revision"]}\0{child["sha256"]}')
        digest = hashlib.sha256("\n".join(sorted(manifest)).encode("utf-8")).hexdigest()
        return f'"{row["revision"]}-{digest}"'

    def _public_node(self, db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        if row["kind"] == "file":
            return WorkspaceFile(
                workspace_id=row["workspace_id"], path=row["path"], media_type=row["media_type"],
                size_bytes=row["size_bytes"], sha256=row["sha256"], revision=row["revision"],
                etag=self._etag(db, row), updated_by_run_id=row["updated_by_run_id"],
                updated_at=row["updated_at"],
            ).to_dict()
        return {
            "workspace_id": row["workspace_id"], "path": row["path"], "kind": row["kind"],
            "revision": row["revision"], "etag": self._etag(db, row),
            "updated_by_run_id": row["updated_by_run_id"], "updated_at": row["updated_at"],
        }

    def _check_conditions(self, db: sqlite3.Connection, row: Optional[sqlite3.Row], *,
                          if_match: Optional[str], if_none_match: Optional[str],
                          require_match: bool = False, forbid_overwrite: bool = False) -> None:
        if if_none_match not in (None, "*"):
            raise ArtifactError("VALIDATION_FAILED", "only If-None-Match: * is supported")
        if require_match and if_match is None:
            raise ArtifactError("PRECONDITION_REQUIRED", "If-Match is required for this operation")
        if self._live(row):
            if if_none_match == "*" or (forbid_overwrite and row is not None):
                raise ArtifactError("REVISION_CONFLICT", "destination already exists",
                                    details={"current": self._public_node(db, row)})
            if if_match is not None and if_match != self._etag(db, row):
                raise ArtifactError("REVISION_CONFLICT", "ETag does not match the current revision",
                                    details={"current": self._public_node(db, row)})
        elif if_match is not None:
            if row is None or if_match != self._etag(db, row):
                raise ArtifactError("REVISION_CONFLICT", "If-Match does not match a live workspace path")

    @staticmethod
    def _upsert_node(db: sqlite3.Connection, workspace_id: str, path: str, kind: str, revision: int,
                     artifact_id: Optional[str], sha256: str, size_bytes: int, media_type: str,
                     run_id: str, updated_at: str) -> None:
        db.execute("""
            INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(workspace_id,path) DO UPDATE SET kind=excluded.kind,revision=excluded.revision,
                artifact_id=excluded.artifact_id,sha256=excluded.sha256,size_bytes=excluded.size_bytes,
                media_type=excluded.media_type,updated_by_run_id=excluded.updated_by_run_id,
                updated_at=excluded.updated_at
        """, (workspace_id, path, kind, revision, artifact_id, sha256, size_bytes, media_type, run_id, updated_at))

    def _ensure_directory_nodes(self, db: sqlite3.Connection, workspace_id: str, path: str,
                                run_id: str, updated_at: str, *, include_leaf: bool = False) -> None:
        parts = [] if path == "." else path.split("/")
        limit = len(parts) if include_leaf else max(0, len(parts) - 1)
        for index in range(limit):
            current_path = "/".join(parts[:index + 1])
            row = self._node(db, workspace_id, current_path)
            if self._live(row) and row["kind"] != "directory":
                raise ArtifactError("REVISION_CONFLICT", "a path parent is not a directory")
            if row is None or row["kind"] == "tombstone":
                revision = 1 if row is None else row["revision"] + 1
                self._upsert_node(db, workspace_id, current_path, "directory", revision, None,
                                  _ZERO_SHA, 0, "application/octet-stream", run_id, updated_at)

    @staticmethod
    def _artifact_ref(row: sqlite3.Row) -> dict[str, Any]:
        return ArtifactRef(
            artifact_id=row["artifact_id"], workspace_id=row["workspace_id"],
            uri=f'artifact://{row["artifact_id"]}', media_type=row["media_type"],
            size_bytes=row["size_bytes"], sha256=row["sha256"], revision=row["revision"],
            created_by_run_id=row["created_by_run_id"], created_at=row["created_at"],
        ).to_dict()

    def _insert_artifact(self, db: sqlite3.Connection, workspace_id: str, sha256: str, size: int,
                         media_type: str, revision: int, run_id: str, created_at: str,
                         artifact_id: Optional[str] = None) -> str:
        artifact_id = artifact_id or f"art_{uuid.uuid4()}"
        db.execute("INSERT INTO artifacts VALUES (?,?,?,?,?,?,?,?)",
                   (artifact_id, workspace_id, sha256, size, media_type, revision, run_id, created_at))
        return artifact_id

    @staticmethod
    def _write_temp(target: Path, data: bytes) -> Path:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0)
        # Windows os.open defaults to text mode and would translate LF to CRLF,
        # silently corrupting content-addressed bytes; force binary everywhere.
        flags |= getattr(os, "O_BINARY", 0)
        temp = target.parent / f".{target.name}.atlas-{uuid.uuid4().hex}.tmp"
        descriptor = os.open(temp, flags, 0o600)
        try:
            view = memoryview(data)
            while view:
                written = os.write(descriptor, view)
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return temp

    @staticmethod
    def _fsync_parent(path: Path) -> None:
        if os.name != "posix":
            return
        descriptor = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _blob_path(self, workspace_id: str, sha256: str) -> Path:
        return self._jail(workspace_id).root.parent / "blobs" / sha256

    def _read_blob(self, workspace_id: str, sha256: str, expected_size: int) -> bytes:
        path = self._blob_path(workspace_id, sha256)
        try:
            if not path.is_file() or path.is_symlink():
                raise ArtifactError("ARTIFACT_CORRUPT", "immutable artifact content is unavailable")
            data = path.read_bytes()
        except OSError:
            raise ArtifactError("ARTIFACT_CORRUPT", "immutable artifact content is unavailable") from None
        if len(data) != expected_size or hashlib.sha256(data).hexdigest() != sha256:
            raise ArtifactError("ARTIFACT_CORRUPT", "immutable artifact content failed integrity verification")
        return data

    def _blob_lock(self, workspace_id: str, sha256: str) -> threading.Lock:
        key = (workspace_id, sha256)
        with self._lock_guard:
            return self._blob_locks.setdefault(key, threading.Lock())

    def _store_blob(self, workspace_id: str, data: bytes, sha256: str) -> None:
        path = self._blob_path(workspace_id, sha256)
        # Serialize per content hash: on Windows a concurrent os.replace/read on the
        # same blob raises sharing violations, and the read-only chmod races overwrite.
        # Different hashes use different locks, so distinct paths never block.
        with self._blob_lock(workspace_id, sha256):
            if path.exists():
                self._read_blob(workspace_id, sha256, len(data))
                return
            temp = self._write_temp(path, data)
            try:
                os.replace(temp, path)
                os.chmod(path, 0o400)
                self._fsync_parent(path)
            finally:
                temp.unlink(missing_ok=True)

    @staticmethod
    def _quota_used(db: sqlite3.Connection, workspace_id: str) -> int:
        row = db.execute("SELECT COALESCE(SUM(size_bytes),0) AS used FROM "
                         "(SELECT DISTINCT sha256,size_bytes FROM artifacts WHERE workspace_id=?)",
                         (workspace_id,)).fetchone()
        return int(row["used"])

    def _journal_path(self, workspace_id: str, journal_id: str) -> Path:
        return self._jail(workspace_id).root.parent / "journals" / f"{journal_id}.json"

    def _recover_journals(self) -> None:
        for path in self._root.glob("workspaces/ws_*/journals/*.json"):
            try:
                journal = json.loads(path.read_text(encoding="utf-8"))
                self._recover_journal(path, journal)
            except Exception as exc:
                raise RuntimeError("artifact write recovery failed; service storage needs repair") from exc

    def _recover_journal(self, path: Path, journal: dict[str, Any]) -> None:
        workspace_id = journal["workspace_id"]
        relative = normalize_path(journal["path"])
        jail = self._jail(workspace_id)
        with self._locked(workspace_id, [relative]):
            with self._db() as db:
                artifact = db.execute("SELECT * FROM artifacts WHERE artifact_id=? AND workspace_id=?",
                                      (journal["artifact_id"], workspace_id)).fetchone()
                current = self._node(db, workspace_id, relative)
                committed = artifact is not None and current is not None and current["artifact_id"] == artifact["artifact_id"]
                if not committed:
                    target = jail.path(relative, create_parents=True)
                    if self._live(current) and current["kind"] == "file":
                        data = self._read_blob(workspace_id, current["sha256"], current["size_bytes"])
                        temp = self._write_temp(target, data)
                        os.replace(temp, target)
                        self._fsync_parent(target)
                    else:
                        if target.is_dir() and not target.is_symlink():
                            raise ArtifactError("ARTIFACT_RECOVERY_FAILED", "unexpected directory in write recovery")
                        target.unlink(missing_ok=True)
                    referenced = db.execute("SELECT 1 FROM artifacts WHERE workspace_id=? AND sha256=? LIMIT 1",
                                            (workspace_id, journal["sha256"])).fetchone()
                    if referenced is None:
                        _force_unlink(self._blob_path(workspace_id, journal["sha256"]))
            temp = jail.root / journal["temp"]
            temp.unlink(missing_ok=True)
            path.unlink(missing_ok=True)

    def put_bytes(self, workspace_id: str, path: str, data: bytes, *, run_id: str,
                  if_match: Optional[str] = None, if_none_match: Optional[str] = None,
                  media_type: Optional[str] = None) -> dict[str, Any]:
        self._validate_run(run_id)
        relative = normalize_path(path)
        if not isinstance(data, bytes):
            raise ArtifactError("VALIDATION_FAILED", "artifact content must be bytes")
        if if_none_match not in (None, "*"):
            raise ArtifactError("VALIDATION_FAILED", "only If-None-Match: * is supported")
        if len(data) > self.max_file_bytes:
            raise ArtifactError("FILE_TOO_LARGE", "file exceeds the configured size limit",
                                details={"max_bytes": self.max_file_bytes, "size_bytes": len(data)})
        jail = self._jail(workspace_id)
        with self._locked(workspace_id, [relative]):
            sha256 = hashlib.sha256(data).hexdigest()
            media = _media_type(relative, media_type)
            parent = str(PurePosixPath(relative).parent)
            jail.mkdir(parent)
            target = jail.path(relative, create_parents=True)
            if target.exists() and target.is_dir():
                raise ArtifactError("REVISION_CONFLICT", "cannot replace a directory with a file")
            self._store_blob(workspace_id, data, sha256)
            temp = self._write_temp(target, data)
            journal_id = uuid.uuid4().hex
            journal_path = self._journal_path(workspace_id, journal_id)
            journal = {"workspace_id": workspace_id, "path": relative, "sha256": sha256,
                       "artifact_id": "", "temp": temp.relative_to(jail.root).as_posix()}
            db = self._connect()
            renamed = False
            try:
                db.execute("BEGIN IMMEDIATE")
                current = self._node(db, workspace_id, relative)
                if self._live(current) and if_match is None:
                    raise ArtifactError("REVISION_CONFLICT", "overwriting a file requires If-Match",
                                        details={"current": self._public_node(db, current)})
                self._check_conditions(db, current, if_match=if_match, if_none_match=if_none_match)
                used = self._quota_used(db, workspace_id)
                stored = db.execute("SELECT 1 FROM artifacts WHERE workspace_id=? AND sha256=? LIMIT 1",
                                    (workspace_id, sha256)).fetchone()
                additional = 0 if stored else len(data)
                if used + additional > self.workspace_quota_bytes:
                    raise ArtifactError("QUOTA_EXCEEDED", "workspace artifact quota exceeded",
                                        details={"quota_bytes": self.workspace_quota_bytes,
                                                 "used_bytes": used, "additional_bytes": additional})
                revision = 1 if current is None else current["revision"] + 1
                created_at = _now()
                artifact_id = self._insert_artifact(db, workspace_id, sha256, len(data), media,
                                                    revision, run_id, created_at)
                journal["artifact_id"] = artifact_id
                journal_file = self._write_temp(journal_path, json.dumps(journal).encode("utf-8"))
                os.replace(journal_file, journal_path)
                self._fsync_parent(journal_path)
                self._ensure_directory_nodes(db, workspace_id, relative, run_id, created_at)
                self._upsert_node(db, workspace_id, relative, "file", revision, artifact_id,
                                  sha256, len(data), media, run_id, created_at)
                os.replace(temp, target)
                renamed = True
                self._fsync_parent(target)
                db.execute("COMMIT")
            except Exception as exc:
                _rollback(db)
                db.close()
                if renamed:
                    self._recover_journal(journal_path, journal)
                else:
                    temp.unlink(missing_ok=True)
                    journal_path.unlink(missing_ok=True)
                if isinstance(exc, OSError):
                    raise ArtifactError("INTERNAL", "artifact write failed at the storage layer") from None
                raise
            db.close()
            journal_path.unlink(missing_ok=True)
            with self._db() as read_db:
                row = self._node(read_db, workspace_id, relative)
                artifact = read_db.execute("SELECT * FROM artifacts WHERE artifact_id=?",
                                           (row["artifact_id"],)).fetchone()
                return {"file": self._public_node(read_db, row), "artifact": self._artifact_ref(artifact)}

    def stat_path(self, workspace_id: str, path: str) -> dict[str, Any]:
        relative = normalize_path(path, allow_root=True)
        self._jail(workspace_id)
        with self._locked(workspace_id, [relative]), self._db() as db:
            row = self._node(db, workspace_id, relative)
            if not self._live(row):
                raise ArtifactError("NOT_FOUND", "workspace path does not exist")
            return self._public_node(db, row)

    def read_file(self, workspace_id: str, path: str) -> dict[str, Any]:
        relative = normalize_path(path)
        self._jail(workspace_id)
        with self._locked(workspace_id, [relative]), self._db() as db:
            row = self._node(db, workspace_id, relative)
            if not self._live(row) or row["kind"] != "file":
                raise ArtifactError("NOT_FOUND", "workspace file does not exist")
            content = self._read_blob(workspace_id, row["sha256"], row["size_bytes"])
            artifact = db.execute("SELECT * FROM artifacts WHERE artifact_id=?", (row["artifact_id"],)).fetchone()
            return {"file": self._public_node(db, row), "artifact": self._artifact_ref(artifact),
                    "content": content}

    def get_artifact(self, workspace_id: str, artifact_id: str, *, content: bool = False) -> dict[str, Any]:
        self._validate_workspace(workspace_id)
        if not re.fullmatch(r"art_[0-9a-f-]{36}", artifact_id or ""):
            raise ArtifactError("VALIDATION_FAILED", "invalid artifact_id")
        with self._db() as db:
            row = db.execute("SELECT * FROM artifacts WHERE artifact_id=? AND workspace_id=?",
                             (artifact_id, workspace_id)).fetchone()
            if row is None:
                raise ArtifactError("NOT_FOUND", "artifact does not exist")
            result = {"artifact": self._artifact_ref(row)}
            if content:
                result["content"] = self._read_blob(workspace_id, row["sha256"], row["size_bytes"])
            return result

    def edit_text(self, workspace_id: str, path: str, old_string: str, new_string: str, *,
                  run_id: str, if_match: str, replace_all: bool = False) -> dict[str, Any]:
        if not isinstance(old_string, str) or not old_string or not isinstance(new_string, str):
            raise ArtifactError("VALIDATION_FAILED", "old_string must be non-empty and new_string must be text")
        relative = normalize_path(path)
        with self._locked(workspace_id, [relative]):
            current = self.read_file(workspace_id, relative)
            if if_match != current["file"]["etag"]:
                raise ArtifactError("REVISION_CONFLICT", "ETag does not match the current revision",
                                    details={"current": current["file"]})
            try:
                text = current["content"].decode("utf-8")
            except UnicodeDecodeError:
                raise ArtifactError("VALIDATION_FAILED", "exact text edit requires valid UTF-8") from None
            count = text.count(old_string)
            if count == 0:
                raise ArtifactError("EDIT_NO_MATCH", "old_string did not match the file")
            if count > 1 and not replace_all:
                raise ArtifactError("EDIT_NOT_UNIQUE", "old_string is not unique; use replace_all or a longer fragment",
                                    details={"matches": count})
            updated = text.replace(old_string, new_string, -1 if replace_all else 1)
            result = self.put_bytes(workspace_id, relative, updated.encode("utf-8"), run_id=run_id,
                                    if_match=if_match, media_type=current["file"]["media_type"])
            result["replacements"] = count if replace_all else 1
            return result

    def make_directory(self, workspace_id: str, path: str, *, run_id: str) -> dict[str, Any]:
        self._validate_run(run_id)
        relative = normalize_path(path, allow_root=True)
        jail = self._jail(workspace_id)
        with self._locked(workspace_id, [relative]):
            jail.mkdir(relative)
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    existing = self._node(db, workspace_id, relative)
                    if self._live(existing) and existing["kind"] != "directory":
                        raise ArtifactError("REVISION_CONFLICT", "a file already exists at this path")
                    timestamp = _now()
                    if relative != "." and (existing is None or existing["kind"] == "tombstone"):
                        parent = str(PurePosixPath(relative).parent)
                        self._ensure_directory_nodes(db, workspace_id, parent + "/x", run_id, timestamp)
                        revision = 1 if existing is None else existing["revision"] + 1
                        self._upsert_node(db, workspace_id, relative, "directory", revision, None,
                                          _ZERO_SHA, 0, "application/octet-stream", run_id, timestamp)
                    db.execute("COMMIT")
                except Exception:
                    _rollback(db)
                    raise
                return self._public_node(db, self._node(db, workspace_id, relative))

    def list_directory(self, workspace_id: str, path: str = ".", *, max_entries: int = 200,
                       cursor: Optional[str] = None) -> dict[str, Any]:
        relative = normalize_path(path, allow_root=True)
        if not 1 <= max_entries <= 1000:
            raise ArtifactError("VALIDATION_FAILED", "max_entries must be between 1 and 1000")
        try:
            offset = 0 if cursor is None else int(cursor)
            if offset < 0:
                raise ValueError
        except (TypeError, ValueError):
            raise ArtifactError("VALIDATION_FAILED", "invalid directory cursor") from None
        self._jail(workspace_id)
        with self._locked(workspace_id, [relative]), self._db() as db:
            directory = self._node(db, workspace_id, relative)
            if not self._live(directory) or directory["kind"] != "directory":
                raise ArtifactError("NOT_FOUND", "workspace directory does not exist")
            parent = PurePosixPath(relative)
            rows = [row for row in self._nodes(db, workspace_id)
                    if self._live(row) and row["path"] != "." and PurePosixPath(row["path"]).parent == parent]
            rows.sort(key=lambda row: row["path"])
            page = rows[offset:offset + max_entries]
            entries = []
            for row in page:
                item = self._public_node(db, row)
                item["name"] = PurePosixPath(row["path"]).name
                item["kind"] = row["kind"]
                entries.append(item)
            next_cursor = str(offset + max_entries) if offset + max_entries < len(rows) else None
            return {"path": relative, "entries": entries, "next_cursor": next_cursor,
                    "truncated": next_cursor is not None}

    def _subtree(self, db: sqlite3.Connection, workspace_id: str, path: str) -> list[sqlite3.Row]:
        prefix = path + "/"
        rows = [row for row in self._nodes(db, workspace_id)
                if self._live(row) and (row["path"] == path or row["path"].startswith(prefix))]
        return sorted(rows, key=lambda row: (row["path"].count("/"), row["path"]))

    def delete_path(self, workspace_id: str, path: str, *, run_id: str, if_match: str) -> dict[str, Any]:
        self._validate_run(run_id)
        relative = normalize_path(path, allow_root=True)
        if relative == ".":
            raise ArtifactError("FORBIDDEN", "deleting the workspace root is not allowed")
        jail = self._jail(workspace_id)
        self._jail(workspace_id)
        with self._locked(workspace_id, [relative]):
            with self._db() as db:
                current = self._node(db, workspace_id, relative)
                if not self._live(current):
                    raise ArtifactError("NOT_FOUND", "workspace path does not exist")
                subtree = self._subtree(db, workspace_id, relative)
            with self._locked(workspace_id, [row["path"] for row in subtree]):
                jail.assert_tree_has_no_symlinks(relative)
                target = jail.path(relative)
                trash = jail.root.parent / "tmp" / f"delete-{uuid.uuid4().hex}"
                moved = False
                with self._db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        current = self._node(db, workspace_id, relative)
                        self._check_conditions(db, current, if_match=if_match,
                                               if_none_match=None, require_match=True)
                        timestamp = _now()
                        tombstone = None
                        for row in self._subtree(db, workspace_id, relative):
                            revision = row["revision"] + 1
                            self._upsert_node(db, workspace_id, row["path"], "tombstone", revision,
                                              None, _ZERO_SHA, 0, "application/octet-stream", run_id, timestamp)
                            if row["path"] == relative:
                                tombstone = self._node(db, workspace_id, relative)
                        os.rename(target, trash)
                        moved = True
                        db.execute("COMMIT")
                    except Exception as exc:
                        _rollback(db)
                        if moved:
                            os.rename(trash, target)
                        if isinstance(exc, OSError):
                            raise ArtifactError("INTERNAL", "artifact delete failed at the storage layer") from None
                        raise
                if trash.is_dir():
                    shutil.rmtree(trash)
                else:
                    trash.unlink(missing_ok=True)
                with self._db() as read_db:
                    return {"deleted": True, **self._public_node(read_db, tombstone)}

    def _destination_plan(self, db: sqlite3.Connection, workspace_id: str, source_rows: list[sqlite3.Row],
                          src: str, dst: str, run_id: str, timestamp: str) -> list[dict[str, Any]]:
        plan = []
        for source in source_rows:
            suffix = source["path"][len(src):].lstrip("/")
            destination = dst + ("/" + suffix if suffix else "")
            existing = self._node(db, workspace_id, destination)
            if self._live(existing):
                raise ArtifactError("REVISION_CONFLICT", "copy/move would overwrite a live destination",
                                    details={"current": self._public_node(db, existing)})
            revision = 1 if existing is None else existing["revision"] + 1
            artifact_id = None
            if source["kind"] == "file":
                artifact_id = self._insert_artifact(db, workspace_id, source["sha256"], source["size_bytes"],
                                                    source["media_type"], revision, run_id, timestamp)
            plan.append({"source": source, "path": destination, "revision": revision,
                         "artifact_id": artifact_id, "timestamp": timestamp})
        return plan

    def _commit_plan(self, db: sqlite3.Connection, workspace_id: str, plan: list[dict[str, Any]], run_id: str,
                     timestamp: str, *, move: bool) -> list[dict[str, Any]]:
        artifacts = []
        for item in plan:
            source = item["source"]
            self._upsert_node(db, workspace_id, item["path"], source["kind"], item["revision"],
                              item["artifact_id"], source["sha256"], source["size_bytes"],
                              source["media_type"], run_id, timestamp)
            if item["artifact_id"]:
                artifact = db.execute("SELECT * FROM artifacts WHERE artifact_id=?", (item["artifact_id"],)).fetchone()
                artifacts.append(self._artifact_ref(artifact))
        if move:
            for item in plan:
                source = item["source"]
                self._upsert_node(db, workspace_id, source["path"], "tombstone", source["revision"] + 1,
                                  None, _ZERO_SHA, 0, "application/octet-stream", run_id, timestamp)
        return artifacts

    def move_path(self, workspace_id: str, src: str, dst: str, *, run_id: str,
                  if_match: Optional[str] = None, if_none_match: Optional[str] = "*") -> dict[str, Any]:
        self._validate_run(run_id)
        source_path = normalize_path(src, allow_root=True)
        destination_path = normalize_path(dst, allow_root=True)
        if "." in (source_path, destination_path) or destination_path.startswith(source_path + "/"):
            raise ArtifactError("VALIDATION_FAILED", "move requires non-root, non-nested source and destination")
        jail = self._jail(workspace_id)
        with self._locked(workspace_id, [source_path, destination_path]):
            with self._db() as db:
                source_rows = self._subtree(db, workspace_id, source_path)
                if not source_rows:
                    raise ArtifactError("NOT_FOUND", "move source does not exist")
            with self._locked(workspace_id, [row["path"] for row in source_rows]):
                jail.assert_tree_has_no_symlinks(source_path)
                source = jail.path(source_path)
                parent = str(PurePosixPath(destination_path).parent)
                jail.mkdir(parent)
                destination = jail.path(destination_path, create_parents=True)
                if destination.exists() or destination.is_symlink():
                    raise ArtifactError("REVISION_CONFLICT", "move destination already exists")
                moved = False
                with self._db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        current = self._node(db, workspace_id, source_path)
                        self._check_conditions(db, current, if_match=if_match, if_none_match=None)
                        destination_row = self._node(db, workspace_id, destination_path)
                        self._check_conditions(db, destination_row, if_match=None,
                                               if_none_match=if_none_match, forbid_overwrite=True)
                        timestamp = _now()
                        self._ensure_directory_nodes(db, workspace_id, destination_path, run_id, timestamp)
                        plan = self._destination_plan(db, workspace_id, source_rows, source_path,
                                                      destination_path, run_id, timestamp)
                        artifacts = self._commit_plan(db, workspace_id, plan, run_id, timestamp, move=True)
                        os.rename(source, destination)
                        moved = True
                        self._fsync_parent(destination)
                        db.execute("COMMIT")
                    except Exception as exc:
                        _rollback(db)
                        if moved:
                            os.rename(destination, source)
                        if isinstance(exc, OSError):
                            raise ArtifactError("INTERNAL", "artifact move failed at the storage layer") from None
                        raise
                return {"src": source_path, "dst": destination_path, "artifacts": artifacts,
                        "moved_paths": len(plan)}

    def copy_path(self, workspace_id: str, src: str, dst: str, *, run_id: str,
                  if_none_match: Optional[str] = "*") -> dict[str, Any]:
        self._validate_run(run_id)
        source_path = normalize_path(src, allow_root=True)
        destination_path = normalize_path(dst)
        if source_path == ".":
            raise ArtifactError("VALIDATION_FAILED", "copying the workspace root is not supported")
        jail = self._jail(workspace_id)
        with self._locked(workspace_id, [source_path, destination_path]):
            with self._db() as db:
                source_rows = self._subtree(db, workspace_id, source_path)
                if not source_rows:
                    raise ArtifactError("NOT_FOUND", "copy source does not exist")
            with self._locked(workspace_id, [row["path"] for row in source_rows]):
                jail.assert_tree_has_no_symlinks(source_path)
                if not jail.path(source_path).exists():
                    raise ArtifactError("NOT_FOUND", "copy source content is unavailable")
                parent = str(PurePosixPath(destination_path).parent)
                jail.mkdir(parent)
                destination = jail.path(destination_path, create_parents=True)
                if destination.exists() or destination.is_symlink():
                    raise ArtifactError("REVISION_CONFLICT", "copy destination already exists")
                staging = destination.parent / f".{destination.name}.atlas-copy-{uuid.uuid4().hex}"
                copied = False
                with self._db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        destination_row = self._node(db, workspace_id, destination_path)
                        self._check_conditions(db, destination_row, if_match=None,
                                               if_none_match=if_none_match, forbid_overwrite=True)
                        timestamp = _now()
                        self._ensure_directory_nodes(db, workspace_id, destination_path, run_id, timestamp)
                        plan = self._destination_plan(db, workspace_id, source_rows, source_path,
                                                      destination_path, run_id, timestamp)
                        artifacts = self._commit_plan(db, workspace_id, plan, run_id, timestamp, move=False)
                        if source_rows[0]["kind"] == "directory":
                            staging.mkdir(mode=0o700)
                            for item in plan[1:]:
                                suffix = item["path"][len(destination_path):].lstrip("/")
                                target = staging.joinpath(*suffix.split("/"))
                                if item["source"]["kind"] == "directory":
                                    target.mkdir(parents=True, exist_ok=True, mode=0o700)
                                else:
                                    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                                    data = self._read_blob(workspace_id, item["source"]["sha256"],
                                                           item["source"]["size_bytes"])
                                    temp = self._write_temp(target, data)
                                    os.replace(temp, target)
                        else:
                            data = self._read_blob(workspace_id, source_rows[0]["sha256"],
                                                   source_rows[0]["size_bytes"])
                            temp = self._write_temp(staging, data)
                            os.replace(temp, staging)
                        os.rename(staging, destination)
                        copied = True
                        self._fsync_parent(destination)
                        db.execute("COMMIT")
                    except Exception as exc:
                        _rollback(db)
                        target = destination if copied else staging
                        if target.is_dir():
                            shutil.rmtree(target)
                        else:
                            target.unlink(missing_ok=True)
                        if isinstance(exc, OSError):
                            raise ArtifactError("INTERNAL", "artifact copy failed at the storage layer") from None
                        raise
                return {"src": source_path, "dst": destination_path, "artifacts": artifacts,
                        "copied_paths": len(plan)}

    def search_files(self, workspace_id: str, pattern: str, path: str = ".", *, max_hits: int = 30,
                     timeout_ms: int = 20000) -> dict[str, Any]:
        relative = normalize_path(path, allow_root=True)
        if not isinstance(pattern, str) or not pattern or not 1 <= max_hits <= 1000:
            raise ArtifactError("VALIDATION_FAILED", "pattern must be non-empty and max_hits between 1 and 1000")
        if not 1 <= timeout_ms <= 30000:
            raise ArtifactError("VALIDATION_FAILED", "search timeout_ms must be between 1 and 30000")
        try:
            re.compile(pattern)
        except re.error:
            raise ArtifactError("VALIDATION_FAILED", "invalid regular expression") from None
        jail = self._jail(workspace_id)
        with self._locked(workspace_id, [relative]), self._db() as db:
            directory = self._node(db, workspace_id, relative)
            if not self._live(directory):
                raise ArtifactError("NOT_FOUND", "search path does not exist")
            if directory["kind"] == "file":
                rows = [directory]
            else:
                prefix = "." if relative == "." else relative + "/"
                rows = [row for row in self._nodes(db, workspace_id) if row["kind"] == "file"
                        and (relative == "." or row["path"].startswith(prefix))]
            items = [(row["path"], str(self._blob_path(workspace_id, row["sha256"]))) for row in rows
                     if row["size_bytes"] <= self.max_file_bytes]
        context = multiprocessing.get_context("spawn")
        receiving, sending = context.Pipe(duplex=False)
        process = context.Process(target=_regex_worker, args=(items, pattern, max_hits, sending))
        process.start()
        sending.close()
        started = time.monotonic()
        try:
            if not receiving.poll(timeout_ms / 1000):
                process.terminate()
                process.join(0.2)
                if process.is_alive():
                    process.kill()
                    process.join()
                raise ArtifactError("REGEX_TIMEOUT", "regular expression search exceeded its deadline",
                                    details={"timeout_ms": timeout_ms})
            result = receiving.recv()
            if "error" in result:
                raise ArtifactError("SEARCH_FAILED", "isolated regular expression worker failed")
            result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
            return result
        except (EOFError, OSError):
            raise ArtifactError("SEARCH_FAILED", "isolated regular expression worker died unexpectedly") from None
        finally:
            receiving.close()
            if process.is_alive():
                process.terminate()
                process.join(0.2)
                if process.is_alive():
                    process.kill()
            process.join()
