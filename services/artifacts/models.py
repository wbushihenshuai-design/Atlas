"""Artifact DTOs; host storage paths deliberately never appear in these models."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Optional


class ArtifactError(Exception):
    """A public, structured artifact-service error."""

    def __init__(self, code: str, message: str, *, retryable: bool = False,
                 details: Optional[dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details or {}


@dataclass(frozen=True)
class ArtifactRef:
    artifact_id: str
    workspace_id: str
    uri: str
    media_type: str
    size_bytes: int
    sha256: str
    revision: int
    created_by_run_id: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WorkspaceFile:
    workspace_id: str
    path: str
    media_type: str
    size_bytes: int
    sha256: str
    revision: int
    etag: str
    updated_by_run_id: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
