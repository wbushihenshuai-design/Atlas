from __future__ import annotations

from dataclasses import replace

import pytest

from services.documents import DocumentError, DocumentService, PreviewAuthorizationError, PreviewAuthorizer


def test_preview_grant_binds_identity_and_is_single_use(bundle):
    artifact = bundle["pdf"].artifact
    now = [1000.0]
    authorizer = PreviewAuthorizer(b"preview-test-secret-with-32-plus-bytes", ttl_seconds=60, clock=lambda: now[0])
    grant = authorizer.issue(artifact, principal_id="user-123")
    assert grant["expires_at"] == 1060
    assert grant["token_type"] == "Bearer"

    claims = authorizer.authorize(grant["token"], artifact, principal_id="user-123")
    assert claims["artifact_id"] == artifact.artifact_id
    assert claims["revision"] == artifact.revision
    assert claims["workspace_id"] == artifact.workspace_id
    assert claims["purpose"] == "preview"
    with pytest.raises(PreviewAuthorizationError) as caught:
        authorizer.authorize(grant["token"], artifact, principal_id="user-123")
    assert caught.value.code == "PREVIEW_NONCE_REPLAYED"


def test_preview_rejects_tampering_wrong_principal_and_revision(bundle):
    artifact = bundle["docx"].artifact
    authorizer = PreviewAuthorizer(b"preview-test-secret-with-32-plus-bytes", clock=lambda: 1000)
    grant = authorizer.issue(artifact, principal_id="user-123")
    tampered = ("A" if grant["token"][0] != "A" else "B") + grant["token"][1:]
    with pytest.raises(PreviewAuthorizationError) as caught:
        authorizer.authorize(tampered, artifact, principal_id="user-123")
    assert caught.value.code == "PREVIEW_TOKEN_INVALID"

    with pytest.raises(PreviewAuthorizationError) as caught:
        authorizer.authorize(grant["token"], artifact, principal_id="someone-else")
    assert caught.value.code == "PREVIEW_BINDING_MISMATCH"
    with pytest.raises(PreviewAuthorizationError) as caught:
        authorizer.authorize(grant["token"], replace(artifact, revision=artifact.revision + 1), principal_id="user-123")
    assert caught.value.code == "PREVIEW_BINDING_MISMATCH"
    assert authorizer.authorize(grant["token"], artifact, principal_id="user-123")["nonce"]


def test_preview_expiry_and_service_configuration(bundle, storage):
    artifact = bundle["pdf"].artifact
    now = [1000.0]
    authorizer = PreviewAuthorizer(
        b"preview-test-secret-with-32-plus-bytes", ttl_seconds=5, clock=lambda: now[0]
    )
    grant = authorizer.issue(artifact, principal_id="user-123")
    now[0] = 1006
    with pytest.raises(PreviewAuthorizationError) as caught:
        authorizer.authorize(grant["token"], artifact, principal_id="user-123")
    assert caught.value.code == "PREVIEW_TOKEN_EXPIRED"

    unsigned_service = DocumentService(storage)
    with pytest.raises(DocumentError) as caught:
        unsigned_service.issue_preview_grant(artifact, principal_id="user-123")
    assert caught.value.code == "PREVIEW_SIGNING_NOT_CONFIGURED"


def test_short_preview_secret_is_rejected():
    with pytest.raises(ValueError):
        PreviewAuthorizer(b"too-short")
