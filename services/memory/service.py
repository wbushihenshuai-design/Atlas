"""ACL enforcement and use cases for memories, candidates, and reflection."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Iterable, Literal

from services.memory.embeddings import EmbeddingAdapter
from services.memory.errors import Forbidden, MemoryNotFound, RevisionConflict, ValidationFailed
from services.memory.models import (
    CandidateMemory,
    Embedding,
    MemoryFilters,
    MemoryHit,
    MemoryKind,
    MemoryQuery,
    MemoryRecord,
    MemorySearchResult,
    RequestContext,
    Visibility,
    content_sha256,
    new_memory_id,
    normalize_text,
    parse_time,
    utc_now,
)
from services.memory.repository import SQLiteMemoryRepository, new_candidate_id

_UNSET = object()
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")


class MemoryService:
    def __init__(
        self,
        repository: SQLiteMemoryRepository,
        adapter: EmbeddingAdapter,
        *,
        keyword_weight: float = 0.4,
        semantic_weight: float = 0.6,
        semantic_min_score: float = 0.12,
    ):
        if keyword_weight <= 0 or semantic_weight <= 0 or abs(keyword_weight + semantic_weight - 1.0) > 1e-9:
            raise ValueError("hybrid weights must be positive and sum to 1")
        self.repository = repository
        self.adapter = adapter
        self.keyword_weight = keyword_weight
        self.semantic_weight = semantic_weight
        # Relevance gate, NOT a quality promise: scores are only comparable
        # within one mode/profile (contracts/memory.md). The default separates
        # the fake adapter's collision-noise floor (max 0.089 measured on the
        # golden negatives) from its weakest legitimate paraphrase (min 0.236,
        # the synonym-free n-gram case). The old 0.2 default gated every
        # weak-but-correct match to {} and produced the golden empty-recall
        # bug. Real ONNX profiles may need their own gate; it is a constructor
        # parameter, never a silent fallback.
        self.semantic_min_score = semantic_min_score
        self.repository.register_profile(adapter.profile)

    @staticmethod
    def _context(context: RequestContext, workspace_id: str, scope: str) -> None:
        if context.workspace_id != workspace_id:
            raise Forbidden("request context and memory workspace differ")
        if not context.principal.has_scope(scope):
            raise Forbidden(f"required scope: {scope}")

    @staticmethod
    def _can_read(context: RequestContext, record: MemoryRecord) -> bool:
        if record.workspace_id != context.workspace_id:
            return False
        return record.visibility == "workspace" or record.owner_principal_id == context.principal.principal_id

    def _readable_record(self, context: RequestContext, memory_id: str) -> MemoryRecord:
        record = self.repository.get_record(memory_id)
        if record is None or not self._can_read(context, record):
            raise MemoryNotFound()
        return record

    def _writable_record(self, context: RequestContext, memory_id: str) -> MemoryRecord:
        self._context(context, context.workspace_id, "memory:read")
        self._context(context, context.workspace_id, "memory:write")
        return self._readable_record(context, memory_id)

    def create_memory(
        self,
        context: RequestContext,
        *,
        workspace_id: str,
        owner_principal_id: str,
        kind: MemoryKind,
        text: str,
        visibility: Visibility = "principal",
        session_id: str | None = None,
        source_run_id: str | None = None,
        expires_at: str | None = None,
        idempotency_key: str | None = None,
    ) -> MemoryRecord:
        """Create an explicit long-term memory; automation must use candidates."""
        self._context(context, workspace_id, "memory:write")
        if owner_principal_id != context.principal.principal_id:
            raise Forbidden("memory owner must be the authenticated principal")
        if idempotency_key is not None and not _IDEMPOTENCY_KEY.fullmatch(idempotency_key):
            raise ValidationFailed("Idempotency-Key must contain 8..128 safe characters")
        try:
            text = normalize_text(text)
            parse_time(expires_at)
            now = utc_now()
            source_run_id = context.run_id if source_run_id is None else source_run_id
            embedding = Embedding(self.adapter.profile, content_sha256(text), "ready")
            record = MemoryRecord(
                memory_id=new_memory_id(), workspace_id=workspace_id,
                owner_principal_id=owner_principal_id, session_id=session_id,
                source_run_id=source_run_id, kind=kind, text=text, visibility=visibility,
                revision=1, embedding=embedding, created_at=now, updated_at=now, expires_at=expires_at,
            )
            request_hash = hashlib.sha256(
                json.dumps(record.to_dict() | {"memory_id": None, "created_at": None, "updated_at": None},
                           ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            vector = self.adapter.embed([text])[0]
        except ValueError as exc:
            raise ValidationFailed(str(exc)) from exc
        return self.repository.create_record(
            record, vector, idempotency_key=idempotency_key, request_hash=request_hash,
        )

    def get_memory(self, context: RequestContext, memory_id: str) -> MemoryRecord:
        self._context(context, context.workspace_id, "memory:read")
        return self._readable_record(context, memory_id)

    def update_memory(
        self,
        context: RequestContext,
        memory_id: str,
        *,
        expected_revision: int,
        kind: MemoryKind | None = None,
        text: str | None = None,
        visibility: Visibility | None = None,
        expires_at: str | None | object = _UNSET,
    ) -> MemoryRecord:
        current = self._writable_record(context, memory_id)
        if current.revision != expected_revision:
            raise RevisionConflict()
        if kind is None and text is None and visibility is None and expires_at is _UNSET:
            raise ValidationFailed("at least one mutable memory field is required")
        try:
            new_text = normalize_text(current.text if text is None else text)
            new_expiry = current.expires_at if expires_at is _UNSET else expires_at
            parse_time(new_expiry)  # type: ignore[arg-type]
            embedding = Embedding(self.adapter.profile, content_sha256(new_text), "ready")
            updated = replace(
                current,
                kind=current.kind if kind is None else kind,
                text=new_text,
                visibility=current.visibility if visibility is None else visibility,
                expires_at=new_expiry,  # type: ignore[arg-type]
                revision=current.revision + 1,
                embedding=embedding,
                updated_at=utc_now(),
            )
            vector = self.adapter.embed([new_text])[0]
        except ValueError as exc:
            raise ValidationFailed(str(exc)) from exc
        return self.repository.update_record(updated, vector, expected_revision=expected_revision)

    def delete_memory(
        self, context: RequestContext, memory_id: str, *, expected_revision: int | None = None,
    ) -> None:
        current = self._writable_record(context, memory_id)
        expected = current.revision if expected_revision is None else expected_revision
        self.repository.delete_record(memory_id, expected_revision=expected)

    def forget_memory(self, context: RequestContext, memory_id: str) -> None:
        """Privacy forgetting purges正文, FTS and every vector profile atomically."""
        self._writable_record(context, memory_id)
        self.repository.delete_record(memory_id)

    def _filtered_records(self, context: RequestContext, query: MemoryQuery) -> list[MemoryRecord]:
        now = datetime.now(timezone.utc)
        records = []
        for record in self.repository.list_records(query.workspace_id):
            if not self._can_read(context, record):
                continue
            if query.filters.kinds and record.kind not in query.filters.kinds:
                continue
            if query.filters.session_id is not None and record.session_id != query.filters.session_id:
                continue
            expires = parse_time(record.expires_at)
            if expires is not None and expires <= now:
                continue
            records.append(record)
        return records

    def search(self, context: RequestContext, query: MemoryQuery) -> MemorySearchResult:
        self._context(context, query.workspace_id, "memory:read")
        profile_id = query.embedding_profile_id or self.adapter.profile.profile_id
        profile = self.repository.get_profile(profile_id)
        if profile is None:
            raise ValidationFailed("unknown embedding_profile_id; refusing to fall back to another profile")
        if profile.profile_id != self.adapter.profile.profile_id:
            raise ValidationFailed("the requested embedding profile has no loaded adapter")
        records = self._filtered_records(context, query)
        candidate_ids = frozenset(record.memory_id for record in records)
        by_id = {record.memory_id: record for record in records}
        keyword: dict[str, float] = {}
        semantic: dict[str, float] = {}
        if query.mode in ("keyword", "hybrid"):
            keyword = self.repository.keyword_scores(query.query, candidate_ids)
        if query.mode in ("semantic", "hybrid") and candidate_ids:
            query_vector = self.adapter.embed([query.query])[0]
            matches = self.repository.vector_index.search(
                workspace_id=query.workspace_id, profile_id=profile_id,
                query_vector=query_vector, candidate_ids=candidate_ids, limit=len(candidate_ids),
            )
            semantic = {memory_id: score for memory_id, score in matches if score >= self.semantic_min_score}
        if query.mode == "keyword":
            scores = keyword
        elif query.mode == "semantic":
            scores = semantic
        else:
            scores = {
                memory_id: self.keyword_weight * keyword.get(memory_id, 0.0)
                + self.semantic_weight * max(0.0, semantic.get(memory_id, 0.0))
                for memory_id in keyword.keys() | semantic.keys()
            }
        ordered = sorted(scores, key=lambda memory_id: (-scores[memory_id], memory_id))[:query.limit]
        hits = tuple(
            MemoryHit(
                memory_id=memory_id, text=by_id[memory_id].text, kind=by_id[memory_id].kind,
                score=float(scores[memory_id]), revision=by_id[memory_id].revision,
            )
            for memory_id in ordered
        )
        return MemorySearchResult(
            query=query.query, mode=query.mode,
            embedding_profile_id=None if query.mode == "keyword" else profile_id, hits=hits,
        )

    def propose_candidate(
        self,
        context: RequestContext,
        *,
        workspace_id: str,
        kind: MemoryKind,
        text: str,
        session_id: str | None = None,
        source_run_id: str | None = None,
    ) -> CandidateMemory:
        self._context(context, workspace_id, "memory:write")
        try:
            text = normalize_text(text)
            now = utc_now()
            candidate = CandidateMemory(
                candidate_id=new_candidate_id(), workspace_id=workspace_id,
                owner_principal_id=context.principal.principal_id, session_id=session_id,
                source_run_id=context.run_id if source_run_id is None else source_run_id,
                kind=kind, text=text, status="proposed", revision=1,
                created_at=now, updated_at=now,
            )
        except ValueError as exc:
            raise ValidationFailed(str(exc)) from exc
        return self.repository.propose_candidate(candidate)

    def _candidate(self, context: RequestContext, candidate_id: str) -> CandidateMemory:
        self._context(context, context.workspace_id, "memory:read")
        candidate = self.repository.get_candidate(candidate_id)
        if (
            candidate is None or candidate.workspace_id != context.workspace_id
            or candidate.owner_principal_id != context.principal.principal_id
        ):
            raise MemoryNotFound("memory candidate not found")
        return candidate

    def list_candidates(self, context: RequestContext, workspace_id: str) -> list[CandidateMemory]:
        self._context(context, workspace_id, "memory:read")
        return [
            candidate for candidate in self.repository.list_candidates(workspace_id)
            if candidate.owner_principal_id == context.principal.principal_id
        ]

    def correct_candidate(
        self, context: RequestContext, candidate_id: str, *, text: str, expected_revision: int,
    ) -> CandidateMemory:
        self._context(context, context.workspace_id, "memory:write")
        candidate = self._candidate(context, candidate_id)
        try:
            text = normalize_text(text)
        except ValueError as exc:
            raise ValidationFailed(str(exc)) from exc
        return self.repository.correct_candidate(candidate, text, expected_revision=expected_revision)

    def approve_candidate(
        self,
        context: RequestContext,
        candidate_id: str,
        *,
        expected_revision: int,
        visibility: Visibility = "principal",
    ) -> MemoryRecord:
        self._context(context, context.workspace_id, "memory:write")
        candidate = self._candidate(context, candidate_id)
        if candidate.revision != expected_revision or candidate.status != "proposed":
            raise RevisionConflict("candidate is stale or already reviewed")
        now = utc_now()
        embedding = Embedding(self.adapter.profile, content_sha256(candidate.text), "ready")
        record = MemoryRecord(
            memory_id=new_memory_id(), workspace_id=candidate.workspace_id,
            owner_principal_id=candidate.owner_principal_id, session_id=candidate.session_id,
            source_run_id=candidate.source_run_id, kind=candidate.kind, text=candidate.text,
            visibility=visibility, revision=1, embedding=embedding,
            created_at=now, updated_at=now,
        )
        vector = self.adapter.embed([candidate.text])[0]
        return self.repository.promote_candidate(candidate, record, vector, expected_revision=expected_revision)

    def reject_candidate(
        self, context: RequestContext, candidate_id: str, *, expected_revision: int,
    ) -> None:
        self._context(context, context.workspace_id, "memory:write")
        candidate = self._candidate(context, candidate_id)
        self.repository.reject_candidate(candidate_id, expected_revision=expected_revision)

    def forget_candidate(self, context: RequestContext, candidate_id: str) -> None:
        self._context(context, context.workspace_id, "memory:write")
        candidate = self._candidate(context, candidate_id)
        self.repository.delete_candidate(candidate.candidate_id)

    def reflect(
        self,
        context: RequestContext,
        observations: Iterable[str],
        *,
        workspace_id: str,
        session_id: str | None = None,
        kind: MemoryKind = "episode",
    ) -> list[CandidateMemory]:
        """Scheduled reflection can only enqueue candidates; it has no action API."""
        items = list(observations)
        if len(items) > 100:
            raise ValidationFailed("one reflection run is bounded to 100 candidate observations")
        return [
            self.propose_candidate(
                context, workspace_id=workspace_id, kind=kind, text=text,
                session_id=session_id, source_run_id=context.run_id,
            )
            for text in items if text.strip()
        ]

    def embedding_profiles(self, context: RequestContext, workspace_id: str) -> list[dict[str, Any]]:
        self._context(context, workspace_id, "memory:read")
        records = [
            record for record in self.repository.list_records(workspace_id)
            if self._can_read(context, record)
        ]
        return [self.repository.profile_progress(self.adapter.profile, records)]

    def health(self) -> dict[str, Any]:
        storage = self.repository.health()
        return {
            "ok": storage["ok"],
            "service": "memory",
            "schema_version": storage["schema_version"],
            "embedding_profile_id": self.adapter.profile.profile_id,
            "vector_index": "sqlite_blob_numpy_exact",
        }
