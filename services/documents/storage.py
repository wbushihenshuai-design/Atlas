"""The only persistence boundary used by the document service."""

from __future__ import annotations

import unicodedata
from typing import Any, Protocol, runtime_checkable

from .errors import DocumentSecurityError
from .models import ArtifactRef


@runtime_checkable
class ArtifactStorage(Protocol):
    """Adapter implemented by the host's artifact/workspace-file service.

    ``put_bytes`` must perform the host's normal ACL, revision, immutable-blob and
    atomic-write handling. ``expected_revision=None`` has no precondition, ``0``
    means create-only (If-None-Match), and a positive value means If-Match.
    No method accepts a host filesystem path.
    """

    def put_bytes(
        self,
        *,
        workspace_id: str,
        path: str,
        data: bytes,
        media_type: str,
        created_by_run_id: str,
        expected_revision: int | None = None,
    ) -> ArtifactRef | dict[str, Any]: ...

    def get_bytes(self, artifact: ArtifactRef | dict[str, Any]) -> bytes: ...


def normalize_workspace_path(path: str) -> str:
    """Return a portable NFC relative path, rejecting traversal and host paths."""

    if not isinstance(path, str) or not path or len(path) > 240:
        raise DocumentSecurityError("Artifact path must be 1..240 characters", code="ARTIFACT_PATH_INVALID")
    if "\x00" in path or "\\" in path or ":" in path:
        raise DocumentSecurityError("Artifact path contains a forbidden character", code="ARTIFACT_PATH_INVALID")
    path = unicodedata.normalize("NFC", path)
    if path.startswith("/") or path.endswith("/"):
        raise DocumentSecurityError("Artifact path must be a relative file path", code="ARTIFACT_PATH_INVALID")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise DocumentSecurityError("Artifact path traversal is not allowed", code="ARTIFACT_PATH_INVALID")
    if any(ord(char) < 32 for char in path):
        raise DocumentSecurityError("Artifact path contains control characters", code="ARTIFACT_PATH_INVALID")
    return path
