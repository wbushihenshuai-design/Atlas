"""Domain objects for explicit memories, candidates, and immutable embeddings."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

MemoryKind = Literal["fact", "preference", "task", "episode"]
MemoryMode = Literal["keyword", "semantic", "hybrid"]
Visibility = Literal["principal", "workspace"]
KINDS = frozenset(("fact", "preference", "task", "episode"))
MODES = frozenset(("keyword", "semantic", "hybrid"))
VISIBILITIES = frozenset(("principal", "workspace"))
_PROFILE_ID = re.compile(r"^emb_[a-z0-9_.-]+$")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamps must include a timezone")
    return parsed.astimezone(timezone.utc)


def normalize_text(text: str) -> str:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text must be a non-empty string")
    if len(text) > 32768:
        raise ValueError("text exceeds 32768 characters")
    return unicodedata.normalize("NFC", text)


def content_sha256(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def new_memory_id() -> str:
    return f"mem_{uuid.uuid4()}"


@dataclass(frozen=True)
class Principal:
    principal_id: str
    kind: Literal["user", "service", "channel"] = "user"
    scopes: frozenset[str] = field(default_factory=frozenset)

    def has_scope(self, required: str) -> bool:
        namespace = required.split(":", 1)[0]
        return required in self.scopes or f"{namespace}:*" in self.scopes


@dataclass(frozen=True)
class RequestContext:
    workspace_id: str
    principal: Principal
    request_id: str = field(default_factory=lambda: f"req_{uuid.uuid4()}")
    run_id: str | None = None
    parent_run_id: str | None = None
    deadline_at: str | None = None


@dataclass(frozen=True)
class EmbeddingProfile:
    profile_id: str
    model: str
    model_revision: str
    tokenizer_revision: str
    dimensions: int
    normalization: Literal["l2", "none"] = "l2"
    distance: Literal["cosine", "l2", "dot"] = "cosine"

    def __post_init__(self) -> None:
        if not _PROFILE_ID.fullmatch(self.profile_id):
            raise ValueError("invalid embedding profile_id")
        if not self.model or not self.model_revision or not self.tokenizer_revision:
            raise ValueError("model and immutable revisions are required")
        if self.dimensions < 1:
            raise ValueError("embedding dimensions must be positive")
        if self.normalization not in ("l2", "none") or self.distance not in ("cosine", "l2", "dot"):
            raise ValueError("unsupported embedding normalization or distance")

    @staticmethod
    def derive_id(
        *, model: str, model_revision: str, tokenizer_revision: str,
        dimensions: int, normalization: str = "l2", distance: str = "cosine",
    ) -> str:
        definition = json.dumps(
            [model, model_revision, tokenizer_revision, dimensions, normalization, distance],
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        return "emb_" + hashlib.sha256(definition).hexdigest()[:20]

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "model": self.model,
            "model_revision": self.model_revision,
            "tokenizer_revision": self.tokenizer_revision,
            "dimensions": self.dimensions,
            "normalization": self.normalization,
            "distance": self.distance,
        }


@dataclass(frozen=True)
class Embedding:
    profile: EmbeddingProfile
    content_sha256: str
    status: Literal["pending", "ready", "failed"]

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.profile.to_dict(),
            "content_sha256": self.content_sha256,
            "status": self.status,
        }


@dataclass(frozen=True)
class MemoryRecord:
    memory_id: str
    workspace_id: str
    owner_principal_id: str
    session_id: str | None
    source_run_id: str | None
    kind: MemoryKind
    text: str
    visibility: Visibility
    revision: int
    embedding: Embedding
    created_at: str
    updated_at: str
    expires_at: str | None = None

    def __post_init__(self) -> None:
        normalize_text(self.text)
        if self.kind not in KINDS or self.visibility not in VISIBILITIES:
            raise ValueError("invalid memory kind or visibility")
        if self.revision < 1:
            raise ValueError("revision must be positive")
        parse_time(self.created_at)
        parse_time(self.updated_at)
        parse_time(self.expires_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "workspace_id": self.workspace_id,
            "owner_principal_id": self.owner_principal_id,
            "session_id": self.session_id,
            "source_run_id": self.source_run_id,
            "kind": self.kind,
            "text": self.text,
            "visibility": self.visibility,
            "revision": self.revision,
            "embedding": self.embedding.to_dict(),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True)
class MemoryFilters:
    kinds: frozenset[MemoryKind] = field(default_factory=frozenset)
    session_id: str | None = None
    include_expired: Literal[False] = False

    def __post_init__(self) -> None:
        if not self.kinds.issubset(KINDS):
            raise ValueError("invalid memory kind filter")
        if self.include_expired is not False:
            raise ValueError("include_expired=true is not supported by the frozen contract")

    def to_dict(self) -> dict[str, Any]:
        return {
            "kinds": sorted(self.kinds),
            "session_id": self.session_id,
            "include_expired": False,
        }


@dataclass(frozen=True)
class MemoryQuery:
    workspace_id: str
    query: str
    mode: MemoryMode = "hybrid"
    limit: int = 5
    filters: MemoryFilters = field(default_factory=MemoryFilters)
    embedding_profile_id: str | None = None

    def __post_init__(self) -> None:
        if not self.query.strip() or len(self.query) > 4096:
            raise ValueError("query must contain 1..4096 characters")
        if self.mode not in MODES or not 1 <= self.limit <= 50:
            raise ValueError("invalid memory search mode or limit")
        if self.embedding_profile_id is not None and not _PROFILE_ID.fullmatch(self.embedding_profile_id):
            raise ValueError("invalid embedding profile_id")

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "query": self.query,
            "mode": self.mode,
            "limit": self.limit,
            "embedding_profile_id": self.embedding_profile_id,
            "filters": self.filters.to_dict(),
        }


@dataclass(frozen=True)
class MemoryHit:
    memory_id: str
    text: str
    kind: MemoryKind
    score: float
    revision: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "text": self.text,
            "kind": self.kind,
            "score": self.score,
            "revision": self.revision,
        }


@dataclass(frozen=True)
class MemorySearchResult:
    query: str
    mode: MemoryMode
    embedding_profile_id: str | None
    hits: tuple[MemoryHit, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "mode": self.mode,
            "embedding_profile_id": self.embedding_profile_id,
            "hits": [hit.to_dict() for hit in self.hits],
        }


@dataclass(frozen=True)
class CandidateMemory:
    candidate_id: str
    workspace_id: str
    owner_principal_id: str
    session_id: str | None
    source_run_id: str | None
    kind: MemoryKind
    text: str
    status: Literal["proposed", "promoted", "rejected"]
    revision: int
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "workspace_id": self.workspace_id,
            "owner_principal_id": self.owner_principal_id,
            "session_id": self.session_id,
            "source_run_id": self.source_run_id,
            "kind": self.kind,
            "text": self.text,
            "status": self.status,
            "revision": self.revision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
