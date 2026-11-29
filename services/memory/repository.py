"""SQLite repository with transactional FTS and exact NumPy cosine search.

The vector index interface is the seam for a future pgvector/sqlite-vec
implementation. Only the exact BLOB+NumPy implementation exists here.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from abc import ABC, abstractmethod
from dataclasses import replace
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence, TypeVar

import numpy as np

from services.memory.errors import (
    IdempotencyConflict,
    MemoryError,
    MemoryNotFound,
    ProfileConflict,
    RevisionConflict,
    StorageFailure,
)
from services.memory.models import (
    CandidateMemory,
    Embedding,
    EmbeddingProfile,
    MemoryRecord,
    utc_now,
)

_T = TypeVar("_T")


def _storage_errors(function: Callable[..., _T]) -> Callable[..., _T]:
    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> _T:
        try:
            return function(*args, **kwargs)
        except MemoryError:
            raise
        except sqlite3.Error as exc:
            raise StorageFailure(str(exc)) from exc
    return wrapped


class VectorIndex(ABC):
    """Minimal seam for exact or approximate per-workspace/profile indexes."""

    @abstractmethod
    def upsert(
        self, *, workspace_id: str, profile_id: str, memory_id: str,
        revision: int, content_sha256: str, vector: np.ndarray,
    ) -> None: ...

    @abstractmethod
    def delete(self, memory_id: str) -> None:
        """Delete every profile and revision for this memory."""

    @abstractmethod
    def search(
        self, *, workspace_id: str, profile_id: str, query_vector: np.ndarray,
        candidate_ids: frozenset[str], limit: int,
    ) -> list[tuple[str, float]]:
        """Return (memory_id, cosine) only inside the requested profile."""


class SqliteBlobVectorIndex(VectorIndex):
    """Exact cosine over float32 BLOBs; intentionally bounded to small datasets."""

    def __init__(self, connection: sqlite3.Connection):
        self._connection = connection

    def upsert(
        self, *, workspace_id: str, profile_id: str, memory_id: str,
        revision: int, content_sha256: str, vector: np.ndarray,
    ) -> None:
        array = np.asarray(vector, dtype=np.float32)
        if array.ndim != 1 or not np.isfinite(array).all():
            raise ValueError("a finite one-dimensional embedding is required")
        self._connection.execute(
            """
            INSERT INTO memory_embeddings(
                workspace_id, profile_id, memory_id, revision, content_sha256, vector
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (workspace_id, profile_id, memory_id, revision, content_sha256, array.tobytes()),
        )

    def delete(self, memory_id: str) -> None:
        self._connection.execute("DELETE FROM memory_embeddings WHERE memory_id = ?", (memory_id,))

    def search(
        self, *, workspace_id: str, profile_id: str, query_vector: np.ndarray,
        candidate_ids: frozenset[str], limit: int,
    ) -> list[tuple[str, float]]:
        query = np.asarray(query_vector, dtype=np.float32)
        if query.ndim != 1 or not np.isfinite(query).all():
            raise ValueError("a finite one-dimensional query embedding is required")
        query_norm = float(np.linalg.norm(query))
        if not candidate_ids or not query_norm:
            return []
        rows = self._connection.execute(
            """
            SELECT memory_id, vector FROM memory_embeddings
            WHERE workspace_id = ? AND profile_id = ?
            """,
            (workspace_id, profile_id),
        ).fetchall()
        scored: list[tuple[str, float]] = []
        for row in rows:
            if row["memory_id"] not in candidate_ids:
                continue
            vector = np.frombuffer(row["vector"], dtype=np.float32)
            if vector.shape != query.shape:
                raise StorageFailure("embedding dimensions do not match the immutable profile")
            norm = float(np.linalg.norm(vector))
            if not norm:
                continue
            score = float(np.dot(query, vector) / (query_norm * norm))
            scored.append((row["memory_id"], score))
        scored.sort(key=lambda item: (-item[1], item[0]))
        return scored[:limit]


class SQLiteMemoryRepository:
    """Owns only memory-service tables, never legacy ``memories`` tables."""

    def __init__(self, database: str | Path = ":memory:"):
        self.database = str(database)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(self.database, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._create_schema()
        self.vector_index = SqliteBlobVectorIndex(self._connection)
        self._profiles = self._load_profiles()

    def _create_schema(self) -> None:
        with self._connection:
            version = self._connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise StorageFailure(f"unsupported memory schema version: {version}")
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS embedding_profiles (
                    profile_id TEXT PRIMARY KEY,
                    definition_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS memory_records (
                    memory_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL,
                    owner_principal_id TEXT NOT NULL,
                    session_id TEXT,
                    source_run_id TEXT,
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL,
                    visibility TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    embedding_profile_id TEXT NOT NULL,
                    embedding_status TEXT NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT,
                    FOREIGN KEY (embedding_profile_id) REFERENCES embedding_profiles(profile_id)
                );
                CREATE INDEX IF NOT EXISTS memory_records_workspace
                    ON memory_records(workspace_id, owner_principal_id, kind, session_id);
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts
                    USING fts5(memory_id UNINDEXED, text, tokenize='trigram');
                CREATE TABLE IF NOT EXISTS memory_embeddings (
                    workspace_id TEXT NOT NULL,
                    profile_id TEXT NOT NULL,
                    memory_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    vector BLOB NOT NULL,
                    PRIMARY KEY(profile_id, memory_id, revision),
                    FOREIGN KEY (memory_id) REFERENCES memory_records(memory_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS memory_embeddings_workspace_profile
                    ON memory_embeddings(workspace_id, profile_id);
                CREATE TABLE IF NOT EXISTS memory_idempotency (
                    workspace_id TEXT NOT NULL,
                    owner_principal_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    memory_id TEXT NOT NULL,
                    PRIMARY KEY(workspace_id, owner_principal_id, idempotency_key)
                );
                CREATE TABLE IF NOT EXISTS memory_candidates (
                    candidate_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL,
                    owner_principal_id TEXT NOT NULL,
                    session_id TEXT,
                    source_run_id TEXT,
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL,
                    status TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS memory_candidates_workspace
                    ON memory_candidates(workspace_id, owner_principal_id, status);
                PRAGMA user_version = 1;
                """
            )

    def _load_profiles(self) -> dict[str, EmbeddingProfile]:
        rows = self._connection.execute("SELECT definition_json FROM embedding_profiles").fetchall()
        profiles = [EmbeddingProfile(**json.loads(row["definition_json"])) for row in rows]
        return {profile.profile_id: profile for profile in profiles}

    @_storage_errors
    def register_profile(self, profile: EmbeddingProfile) -> None:
        definition = profile.to_dict()
        encoded = json.dumps(definition, ensure_ascii=False, sort_keys=True)
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT definition_json FROM embedding_profiles WHERE profile_id = ?", (profile.profile_id,)
            ).fetchone()
            if row is not None and json.loads(row["definition_json"]) != definition:
                raise ProfileConflict("profile_id is already bound to a different immutable definition")
            if row is None:
                self._connection.execute(
                    "INSERT INTO embedding_profiles(profile_id, definition_json) VALUES (?, ?)",
                    (profile.profile_id, encoded),
                )
            self._profiles[profile.profile_id] = profile

    def get_profile(self, profile_id: str) -> EmbeddingProfile | None:
        return self._profiles.get(profile_id)

    def _row_to_record(self, row: sqlite3.Row) -> MemoryRecord:
        profile = self._profiles[row["embedding_profile_id"]]
        return MemoryRecord(
            memory_id=row["memory_id"], workspace_id=row["workspace_id"],
            owner_principal_id=row["owner_principal_id"], session_id=row["session_id"],
            source_run_id=row["source_run_id"], kind=row["kind"], text=row["text"],
            visibility=row["visibility"], revision=row["revision"],
            embedding=Embedding(profile, row["content_sha256"], row["embedding_status"]),
            created_at=row["created_at"], updated_at=row["updated_at"], expires_at=row["expires_at"],
        )

    @staticmethod
    def _row_to_candidate(row: sqlite3.Row) -> CandidateMemory:
        return CandidateMemory(
            candidate_id=row["candidate_id"], workspace_id=row["workspace_id"],
            owner_principal_id=row["owner_principal_id"], session_id=row["session_id"],
            source_run_id=row["source_run_id"], kind=row["kind"], text=row["text"],
            status=row["status"], revision=row["revision"],
            created_at=row["created_at"], updated_at=row["updated_at"],
        )

    @_storage_errors
    def create_record(
        self, record: MemoryRecord, vector: np.ndarray,
        *, idempotency_key: str | None = None, request_hash: str | None = None,
    ) -> MemoryRecord:
        with self._lock, self._connection:
            if idempotency_key is not None:
                previous = self._connection.execute(
                    """
                    SELECT request_hash, memory_id FROM memory_idempotency
                    WHERE workspace_id = ? AND owner_principal_id = ? AND idempotency_key = ?
                    """,
                    (record.workspace_id, record.owner_principal_id, idempotency_key),
                ).fetchone()
                if previous is not None:
                    if previous["request_hash"] != request_hash:
                        raise IdempotencyConflict()
                    row = self._connection.execute(
                        "SELECT * FROM memory_records WHERE memory_id = ?", (previous["memory_id"],)
                    ).fetchone()
                    if row is None:
                        raise MemoryNotFound("the original idempotent memory was deleted or forgotten")
                    return self._row_to_record(row)
            self._insert_record(record, vector)
            if idempotency_key is not None:
                self._connection.execute(
                    """
                    INSERT INTO memory_idempotency(
                        workspace_id, owner_principal_id, idempotency_key, request_hash, memory_id
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (record.workspace_id, record.owner_principal_id, idempotency_key,
                     request_hash, record.memory_id),
                )
            return record

    def _insert_record(self, record: MemoryRecord, vector: np.ndarray) -> None:
        self._connection.execute(
            """
            INSERT INTO memory_records(
                memory_id, workspace_id, owner_principal_id, session_id, source_run_id,
                kind, text, visibility, revision, embedding_profile_id, embedding_status,
                content_sha256, created_at, updated_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.memory_id, record.workspace_id, record.owner_principal_id,
                record.session_id, record.source_run_id, record.kind, record.text,
                record.visibility, record.revision, record.embedding.profile.profile_id,
                record.embedding.status, record.embedding.content_sha256,
                record.created_at, record.updated_at, record.expires_at,
            ),
        )
        self._connection.execute(
            "INSERT INTO memory_fts(memory_id, text) VALUES (?, ?)", (record.memory_id, record.text)
        )
        self.vector_index.upsert(
            workspace_id=record.workspace_id, profile_id=record.embedding.profile.profile_id,
            memory_id=record.memory_id, revision=record.revision,
            content_sha256=record.embedding.content_sha256, vector=vector,
        )

    @_storage_errors
    def get_record(self, memory_id: str) -> MemoryRecord | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM memory_records WHERE memory_id = ?", (memory_id,)
            ).fetchone()
            return self._row_to_record(row) if row is not None else None

    @_storage_errors
    def update_record(
        self, record: MemoryRecord, vector: np.ndarray, *, expected_revision: int,
    ) -> MemoryRecord:
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """
                UPDATE memory_records SET kind = ?, text = ?, visibility = ?, revision = ?,
                    embedding_profile_id = ?, embedding_status = ?, content_sha256 = ?,
                    updated_at = ?, expires_at = ?
                WHERE memory_id = ? AND revision = ?
                """,
                (
                    record.kind, record.text, record.visibility, record.revision,
                    record.embedding.profile.profile_id, record.embedding.status,
                    record.embedding.content_sha256, record.updated_at, record.expires_at,
                    record.memory_id, expected_revision,
                ),
            )
            if cursor.rowcount != 1:
                if self.get_record(record.memory_id) is None:
                    raise MemoryNotFound()
                raise RevisionConflict()
            self._connection.execute("DELETE FROM memory_fts WHERE memory_id = ?", (record.memory_id,))
            self._connection.execute(
                "INSERT INTO memory_fts(memory_id, text) VALUES (?, ?)", (record.memory_id, record.text)
            )
            self.vector_index.delete(record.memory_id)
            self.vector_index.upsert(
                workspace_id=record.workspace_id, profile_id=record.embedding.profile.profile_id,
                memory_id=record.memory_id, revision=record.revision,
                content_sha256=record.embedding.content_sha256, vector=vector,
            )
            return record

    @_storage_errors
    def delete_record(self, memory_id: str, *, expected_revision: int | None = None) -> None:
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT revision FROM memory_records WHERE memory_id = ?", (memory_id,)
            ).fetchone()
            if row is None:
                raise MemoryNotFound()
            if expected_revision is not None and row["revision"] != expected_revision:
                raise RevisionConflict()
            self._connection.execute("DELETE FROM memory_fts WHERE memory_id = ?", (memory_id,))
            self.vector_index.delete(memory_id)
            self._connection.execute("DELETE FROM memory_idempotency WHERE memory_id = ?", (memory_id,))
            self._connection.execute("DELETE FROM memory_records WHERE memory_id = ?", (memory_id,))

    @_storage_errors
    def list_records(self, workspace_id: str) -> list[MemoryRecord]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM memory_records WHERE workspace_id = ?", (workspace_id,)
            ).fetchall()
            return [self._row_to_record(row) for row in rows]

    @_storage_errors
    def keyword_scores(self, query: str, candidate_ids: frozenset[str]) -> dict[str, float]:
        stripped = query.strip()
        if len(stripped) < 3 or not candidate_ids:
            return {}
        # A single quoted phrase avoids FTS operator injection and preserves
        # Chinese trigram semantics. Short queries simply have no FTS hits.
        match = '"' + stripped.replace('"', '""') + '"'
        with self._lock:
            rows = self._connection.execute(
                "SELECT memory_id, bm25(memory_fts) AS rank FROM memory_fts WHERE memory_fts MATCH ?",
                (match,),
            ).fetchall()
        ranks = {row["memory_id"]: float(row["rank"]) for row in rows if row["memory_id"] in candidate_ids}
        if not ranks:
            return {}
        best = min(ranks.values())
        return {memory_id: 1.0 / (1.0 + rank - best) for memory_id, rank in ranks.items()}

    @_storage_errors
    def propose_candidate(self, candidate: CandidateMemory) -> CandidateMemory:
        with self._lock, self._connection:
            self._connection.execute(
                """
                INSERT INTO memory_candidates(
                    candidate_id, workspace_id, owner_principal_id, session_id, source_run_id,
                    kind, text, status, revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    candidate.candidate_id, candidate.workspace_id, candidate.owner_principal_id,
                    candidate.session_id, candidate.source_run_id, candidate.kind, candidate.text,
                    candidate.status, candidate.revision, candidate.created_at, candidate.updated_at,
                ),
            )
            return candidate

    @_storage_errors
    def get_candidate(self, candidate_id: str) -> CandidateMemory | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM memory_candidates WHERE candidate_id = ?", (candidate_id,)
            ).fetchone()
            return self._row_to_candidate(row) if row is not None else None

    @_storage_errors
    def list_candidates(self, workspace_id: str, *, include_history: bool = False) -> list[CandidateMemory]:
        sql = "SELECT * FROM memory_candidates WHERE workspace_id = ?"
        params: list[Any] = [workspace_id]
        if not include_history:
            sql += " AND status = 'proposed'"
        sql += " ORDER BY created_at, candidate_id"
        with self._lock:
            rows = self._connection.execute(sql, params).fetchall()
            return [self._row_to_candidate(row) for row in rows]

    @_storage_errors
    def correct_candidate(
        self, candidate: CandidateMemory, text: str, *, expected_revision: int,
    ) -> CandidateMemory:
        updated = replace(candidate, text=text, revision=candidate.revision + 1, updated_at=utc_now())
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """
                UPDATE memory_candidates SET text = ?, revision = ?, updated_at = ?
                WHERE candidate_id = ? AND revision = ? AND status = 'proposed'
                """,
                (text, updated.revision, updated.updated_at, candidate.candidate_id, expected_revision),
            )
            if cursor.rowcount != 1:
                raise RevisionConflict("candidate is stale, absent, or already reviewed")
            return updated

    @_storage_errors
    def promote_candidate(
        self, candidate: CandidateMemory, record: MemoryRecord, vector: np.ndarray,
        *, expected_revision: int,
    ) -> MemoryRecord:
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """
                UPDATE memory_candidates SET status = 'promoted', revision = revision + 1, updated_at = ?
                WHERE candidate_id = ? AND revision = ? AND status = 'proposed'
                """,
                (utc_now(), candidate.candidate_id, expected_revision),
            )
            if cursor.rowcount != 1:
                raise RevisionConflict("candidate is stale, absent, or already reviewed")
            self._insert_record(record, vector)
            return record

    @_storage_errors
    def reject_candidate(self, candidate_id: str, *, expected_revision: int) -> None:
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """
                UPDATE memory_candidates SET status = 'rejected', revision = revision + 1, updated_at = ?
                WHERE candidate_id = ? AND revision = ? AND status = 'proposed'
                """,
                (utc_now(), candidate_id, expected_revision),
            )
            if cursor.rowcount != 1:
                raise RevisionConflict("candidate is stale, absent, or already reviewed")

    @_storage_errors
    def delete_candidate(self, candidate_id: str) -> None:
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "DELETE FROM memory_candidates WHERE candidate_id = ?", (candidate_id,)
            )
            if cursor.rowcount != 1:
                raise MemoryNotFound("memory candidate not found")

    @_storage_errors
    def profile_progress(
        self, profile: EmbeddingProfile, records: Sequence[MemoryRecord],
    ) -> dict[str, Any]:
        expected = {
            (record.memory_id, record.revision, record.embedding.content_sha256)
            for record in records
        }
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT memory_id, revision, content_sha256 FROM memory_embeddings
                WHERE profile_id = ?
                """,
                (profile.profile_id,),
            ).fetchall()
        ready_keys = {(row["memory_id"], row["revision"], row["content_sha256"]) for row in rows}
        ready = len(expected & ready_keys)
        total = len(records)
        return {
            **profile.to_dict(),
            "status": "ready" if ready == total else "backfilling",
            "index_backend": "sqlite_blob_numpy_exact",
            "migration": {"total": total, "ready": ready, "pending": total - ready},
        }

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    @_storage_errors
    def health(self) -> dict[str, Any]:
        with self._lock:
            self._connection.execute("SELECT 1").fetchone()
            version = self._connection.execute("PRAGMA user_version").fetchone()[0]
        return {"ok": version == 1, "schema_version": version}


def new_candidate_id() -> str:
    return f"cand_{uuid.uuid4()}"
