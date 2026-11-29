"""Contract-facing value objects; no ORM or host filesystem coupling."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from .errors import DocumentValidationError

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_ARTIFACT_ID = re.compile(r"^art_[0-9a-f-]{36}$")
_WORKSPACE_ID = re.compile(r"^ws_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_RUN_ID = re.compile(r"^run_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_MEDIA_TYPE = re.compile(r"^[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+$")


def _field(value: Any, name: str) -> Any:
    if isinstance(value, Mapping):
        return value[name]
    return getattr(value, name)


def validate_workspace_run(workspace_id: str, run_id: str) -> None:
    if not _WORKSPACE_ID.fullmatch(workspace_id) or not _RUN_ID.fullmatch(run_id):
        raise DocumentValidationError("Workspace/run identity is invalid", code="ARTIFACT_REF_INVALID")


@dataclass(frozen=True, slots=True)
class ArtifactRef:
    """The frozen ArtifactRef contract, adapted from a mapping or storage object."""

    artifact_id: str
    workspace_id: str
    uri: str
    media_type: str
    size_bytes: int
    sha256: str
    revision: int
    created_by_run_id: str
    created_at: str

    @classmethod
    def from_value(cls, value: Any) -> "ArtifactRef":
        if isinstance(value, cls):
            value.validate()
            return value
        try:
            created_at = _field(value, "created_at")
            if isinstance(created_at, datetime):
                created_at = created_at.isoformat().replace("+00:00", "Z")
            artifact = cls(
                artifact_id=str(_field(value, "artifact_id")),
                workspace_id=str(_field(value, "workspace_id")),
                uri=str(_field(value, "uri")),
                media_type=str(_field(value, "media_type")),
                size_bytes=int(_field(value, "size_bytes")),
                sha256=str(_field(value, "sha256")),
                revision=int(_field(value, "revision")),
                created_by_run_id=str(_field(value, "created_by_run_id")),
                created_at=str(created_at),
            )
        except (KeyError, AttributeError, TypeError, ValueError) as exc:
            raise DocumentValidationError(f"Invalid ArtifactRef: {exc}", code="ARTIFACT_REF_INVALID") from exc
        artifact.validate()
        return artifact

    def validate(self) -> None:
        if not _ARTIFACT_ID.fullmatch(self.artifact_id):
            raise DocumentValidationError("Invalid artifact_id", code="ARTIFACT_REF_INVALID")
        if self.uri != f"artifact://{self.artifact_id}":
            raise DocumentValidationError("Artifact URI does not match artifact_id", code="ARTIFACT_REF_INVALID")
        validate_workspace_run(self.workspace_id, self.created_by_run_id)
        if not _SHA256.fullmatch(self.sha256):
            raise DocumentValidationError("Artifact sha256 must be lowercase hex", code="ARTIFACT_REF_INVALID")
        if self.size_bytes < 0 or self.revision < 1 or not _MEDIA_TYPE.fullmatch(self.media_type):
            raise DocumentValidationError("Invalid ArtifactRef metadata", code="ARTIFACT_REF_INVALID")
        if not self.created_at:
            raise DocumentValidationError("Artifact created_at is required", code="ARTIFACT_REF_INVALID")

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "workspace_id": self.workspace_id,
            "uri": self.uri,
            "media_type": self.media_type,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "revision": self.revision,
            "created_by_run_id": self.created_by_run_id,
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class GeneratedArtifact:
    """Tool-friendly output: immutable artifact plus its mutable workspace path."""

    path: str
    artifact: ArtifactRef
    validation: Mapping[str, Any]
    preview: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "artifact": self.artifact.to_dict(),
            "validation": dict(self.validation),
            "preview": dict(self.preview),
        }


def verify_artifact_bytes(artifact: ArtifactRef, data: bytes) -> None:
    """Never trust storage metadata or a caller-provided MIME type."""

    import hashlib

    digest = hashlib.sha256(data).hexdigest()
    if len(data) != artifact.size_bytes or digest != artifact.sha256:
        raise DocumentValidationError(
            "Artifact bytes do not match size/sha256 metadata", code="ARTIFACT_CONTENT_MISMATCH"
        )
