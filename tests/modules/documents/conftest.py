from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from services.documents import ArtifactRef, DocumentService

FIXTURES = Path(__file__).parent / "fixtures"
WORKSPACE_ID = "ws_019b0000-0000-7000-8000-000000000002"
RUN_ID = "run_019b0000-0000-7000-8000-000000000003"


class InMemoryArtifactStorage:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self.revisions: dict[tuple[str, str], int] = {}
        self.writes: list[dict[str, Any]] = []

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
        key = (workspace_id, path)
        current = self.revisions.get(key, 0)
        if expected_revision is not None and current != expected_revision:
            raise RuntimeError("revision conflict")
        revision = current + 1
        self.revisions[key] = revision
        artifact_id = f"art_{uuid.uuid4()}"
        artifact = {
            "artifact_id": artifact_id,
            "workspace_id": workspace_id,
            "uri": f"artifact://{artifact_id}",
            "media_type": media_type,
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "revision": revision,
            "created_by_run_id": created_by_run_id,
            "created_at": "2026-11-20T12:00:01Z",
        }
        self.blobs[artifact_id] = data
        self.writes.append({"path": path, "artifact": artifact})
        return artifact

    def get_bytes(self, artifact: ArtifactRef | dict[str, Any]) -> bytes:
        return self.blobs[ArtifactRef.from_value(artifact).artifact_id]


@pytest.fixture
def brief() -> dict[str, Any]:
    return json.loads((FIXTURES / "brief.json").read_text(encoding="utf-8"))


@pytest.fixture
def data() -> dict[str, Any]:
    return json.loads((FIXTURES / "data.json").read_text(encoding="utf-8"))


@pytest.fixture
def expected() -> dict[str, Any]:
    return json.loads((FIXTURES / "expected.json").read_text(encoding="utf-8"))


@pytest.fixture
def storage() -> InMemoryArtifactStorage:
    return InMemoryArtifactStorage()


@pytest.fixture
def service(storage: InMemoryArtifactStorage) -> DocumentService:
    return DocumentService(storage, preview_secret=b"test-only-preview-secret-32-bytes!!")


@pytest.fixture
def bundle(service: DocumentService, brief: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    return service.generate_bundle(brief, data, workspace_id=WORKSPACE_ID, run_id=RUN_ID)
