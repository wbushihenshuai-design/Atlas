"""Concrete ArtifactStorage adapter backed by the artifacts owner service.

The documents module only depends on the ``ArtifactStorage`` protocol; this adapter
is the ready-made bridge for the main agent's wiring. It never weakens the host's
write rules: ``expected_revision=None`` (regeneration) is translated into an
If-Match bound to the current revision, so a concurrent edit still produces
``REVISION_CONFLICT`` instead of a last-write-wins overwrite.
"""
from __future__ import annotations

from typing import Any

from services.artifacts.models import ArtifactError
from services.artifacts.service import ArtifactService

from .errors import DocumentValidationError
from .models import ArtifactRef
from .storage import normalize_workspace_path


class ArtifactServiceStorage:
    """Implements ``services.documents.storage.ArtifactStorage`` over ArtifactService."""

    def __init__(self, artifacts: ArtifactService) -> None:
        self._artifacts = artifacts

    def put_bytes(
        self,
        *,
        workspace_id: str,
        path: str,
        data: bytes,
        media_type: str,
        created_by_run_id: str,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        path = normalize_workspace_path(path)
        if expected_revision is not None and expected_revision < 0:
            raise ArtifactError("VALIDATION_FAILED", "expected_revision must be None, 0 or positive")
        if expected_revision == 0:
            written = self._artifacts.put_bytes(
                workspace_id, path, data, run_id=created_by_run_id,
                media_type=media_type, if_none_match="*")
            return written["artifact"]
        try:
            current = self._artifacts.stat_path(workspace_id, path)
        except ArtifactError as exc:
            if exc.code != "NOT_FOUND":
                raise
            current = None
        if current is not None and current.get("kind", "file") != "file":
            raise ArtifactError("REVISION_CONFLICT", "a directory exists at the document path",
                                details={"current": current})
        if expected_revision is not None:
            if current is None or current["revision"] != expected_revision:
                raise ArtifactError("REVISION_CONFLICT", "expected revision does not match the live file",
                                    details={"current": current})
        if current is None:
            written = self._artifacts.put_bytes(
                workspace_id, path, data, run_id=created_by_run_id,
                media_type=media_type, if_none_match="*")
        else:
            written = self._artifacts.put_bytes(
                workspace_id, path, data, run_id=created_by_run_id,
                media_type=media_type, if_match=current["etag"])
        return written["artifact"]

    def get_bytes(self, artifact: ArtifactRef | dict[str, Any]) -> bytes:
        ref = ArtifactRef.from_value(artifact)
        try:
            return self._artifacts.get_artifact(ref.workspace_id, ref.artifact_id, content=True)["content"]
        except ArtifactError as exc:
            if exc.code == "ARTIFACT_CORRUPT":
                raise DocumentValidationError(
                    "Artifact storage content failed integrity verification",
                    code="ARTIFACT_CONTENT_MISMATCH") from None
            raise
