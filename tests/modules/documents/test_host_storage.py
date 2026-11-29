"""DocumentService wired to the real ArtifactService through ArtifactServiceStorage.

Covers the regeneration/If-Match translation, read-back over content-addressed
blobs, and the G0 #5 rule that HTML/SVG are download-only (no preview grants).
"""
from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from services.artifacts.models import ArtifactError
from services.artifacts.service import ArtifactService
from services.documents import (
    ArtifactServiceStorage,
    DocumentService,
    PreviewAuthorizationError,
)
from services.documents.models import ArtifactRef
from tests.modules.documents.conftest import RUN_ID, WORKSPACE_ID


@pytest.fixture
def artifact_store(tmp_path: Path) -> ArtifactService:
    return ArtifactService(tmp_path / "doc-artifacts")


@pytest.fixture
def host_service(artifact_store: ArtifactService) -> DocumentService:
    return DocumentService(ArtifactServiceStorage(artifact_store),
                           preview_secret=b"host-storage-test-secret-32-bytes!")


def test_bundle_commits_through_real_atomic_storage(host_service, artifact_store, brief, data):
    bundle = host_service.generate_bundle(brief, data, workspace_id=WORKSPACE_ID, run_id=RUN_ID)
    assert set(bundle) == {"docx", "pptx", "xlsx", "pdf"}
    for generated in bundle.values():
        assert generated.artifact.revision == 1
        stored = artifact_store.read_file(WORKSPACE_ID, generated.path)
        assert hashlib.sha256(stored["content"]).hexdigest() == generated.artifact.sha256
        assert stored["file"]["etag"] == f'"1-{generated.artifact.sha256}"'
    assert host_service.validate_artifact(bundle["pdf"].artifact)["valid"] is True


def test_regeneration_bumps_revision_without_unconditional_overwrite(host_service, artifact_store, brief, data):
    first = host_service.generate_pdf(brief, data, workspace_id=WORKSPACE_ID, run_id=RUN_ID)
    second = host_service.generate_pdf(brief, data, workspace_id=WORKSPACE_ID, run_id=RUN_ID)
    assert first.artifact.revision == 1
    assert second.artifact.revision == 2
    assert first.artifact.artifact_id != second.artifact.artifact_id
    history = artifact_store.get_artifact(WORKSPACE_ID, first.artifact.artifact_id, content=True)
    assert history["content"] == artifact_store.get_artifact(
        WORKSPACE_ID, first.artifact.artifact_id, content=True)["content"]
    assert len(history["content"]) == first.artifact.size_bytes


def test_expected_revision_semantics(artifact_store, brief, data):
    storage = ArtifactServiceStorage(artifact_store)
    from services.documents.generators import generate_pdf
    payload = generate_pdf(brief, data)
    created = storage.put_bytes(workspace_id=WORKSPACE_ID, path="documents/cond.pdf", data=payload,
                                media_type="application/pdf", created_by_run_id=RUN_ID, expected_revision=0)
    assert created["revision"] == 1
    with pytest.raises(ArtifactError) as caught:
        storage.put_bytes(workspace_id=WORKSPACE_ID, path="documents/cond.pdf", data=payload,
                          media_type="application/pdf", created_by_run_id=RUN_ID, expected_revision=0)
    assert caught.value.code == "REVISION_CONFLICT"
    with pytest.raises(ArtifactError) as caught:
        storage.put_bytes(workspace_id=WORKSPACE_ID, path="documents/cond.pdf", data=payload,
                          media_type="application/pdf", created_by_run_id=RUN_ID, expected_revision=99)
    assert caught.value.code == "REVISION_CONFLICT"
    updated = storage.put_bytes(workspace_id=WORKSPACE_ID, path="documents/cond.pdf", data=payload,
                                media_type="application/pdf", created_by_run_id=RUN_ID, expected_revision=1)
    assert updated["revision"] == 2


def test_preview_grant_lifecycle_over_real_storage(host_service, brief, data):
    generated = host_service.generate_pdf(brief, data, workspace_id=WORKSPACE_ID, run_id=RUN_ID)
    grant = host_service.issue_preview_grant(generated.artifact, principal_id="usr_019b0000-0000-7000-8000-000000000005")
    claims = host_service.authorize_preview(grant["token"], generated.artifact,
                                            principal_id="usr_019b0000-0000-7000-8000-000000000005")
    assert claims["artifact_id"] == generated.artifact.artifact_id
    with pytest.raises(PreviewAuthorizationError) as caught:
        host_service.authorize_preview(grant["token"], generated.artifact,
                                       principal_id="usr_019b0000-0000-7000-8000-000000000005")
    assert caught.value.code == "PREVIEW_NONCE_REPLAYED"


@pytest.mark.parametrize("media_type", ["text/html", "image/svg+xml", "application/javascript", "text/plain"])
def test_html_svg_and_active_media_are_download_only(artifact_store, media_type):
    written = artifact_store.put_bytes(WORKSPACE_ID, "page.bin", b"<html><script>1</script></html>",
                                       run_id=RUN_ID, media_type=media_type)
    service = DocumentService(ArtifactServiceStorage(artifact_store),
                              preview_secret=b"host-storage-test-secret-32-bytes!")
    ref = ArtifactRef.from_value(written["artifact"])
    with pytest.raises(PreviewAuthorizationError) as caught:
        service.issue_preview_grant(ref, principal_id="usr_019b0000-0000-7000-8000-000000000005")
    assert caught.value.code == "PREVIEW_MEDIA_TYPE_UNSUPPORTED"
    forged_ref = replace(ref, media_type="application/pdf")
    from services.documents.errors import DocumentValidationError
    with pytest.raises(DocumentValidationError) as mismatch:
        service.issue_preview_grant(forged_ref, principal_id="usr_019b0000-0000-7000-8000-000000000005")
    assert mismatch.value.code == "DOCUMENT_TYPE_MISMATCH"


def test_get_bytes_verifies_content_integrity(artifact_store, host_service, brief, data):
    generated = host_service.generate_pdf(brief, data, workspace_id=WORKSPACE_ID, run_id=RUN_ID)
    blob = artifact_store.executor_workspace(WORKSPACE_ID).parent / "blobs" / generated.artifact.sha256
    import os
    os.chmod(blob, 0o600)
    blob.write_bytes(b"corrupted")
    from services.documents.errors import DocumentValidationError
    with pytest.raises(DocumentValidationError) as caught:
        host_service.validate_artifact(generated.artifact)
    assert caught.value.code == "ARTIFACT_CONTENT_MISMATCH"
