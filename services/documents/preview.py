"""Preview descriptors and signed, expiring, single-use authorization grants."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from typing import Any, Callable, Mapping

from .errors import PreviewAuthorizationError
from .models import ArtifactRef
from .security import SUPPORTED_MIMES


def _assert_previewable(artifact: ArtifactRef) -> None:
    """G0 #5: HTML/SVG and any non-Office/PDF media are download-only, never previewed."""
    if artifact.media_type not in SUPPORTED_MIMES:
        raise PreviewAuthorizationError(
            "This media type is download-only; preview grants are limited to DOCX/PPTX/XLSX/PDF",
            code="PREVIEW_MEDIA_TYPE_UNSUPPORTED",
        )


_GRANT_PURPOSES = {"preview", "download"}


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, TypeError) as exc:
        raise PreviewAuthorizationError("Malformed preview token", code="PREVIEW_TOKEN_INVALID") from exc


class _SingleUseNonces:
    """Process-local nonce store; production replicas should provide a shared atomic store."""

    def __init__(self) -> None:
        self._items: dict[str, int] = {}
        self._lock = threading.Lock()

    def consume(self, nonce: str, expires_at: int, now: int) -> None:
        with self._lock:
            self._items = {key: expiry for key, expiry in self._items.items() if expiry > now}
            if nonce in self._items:
                raise PreviewAuthorizationError("Preview token was already used", code="PREVIEW_NONCE_REPLAYED")
            self._items[nonce] = expires_at


class PreviewAuthorizer:
    """HMAC authorizer; no public URL or unauthenticated download is created."""

    def __init__(
        self,
        secret: bytes,
        *,
        ttl_seconds: int = 300,
        audience: str = "atlas.documents.preview",
        clock: Callable[[], float] = time.time,
        nonce_store: Any | None = None,
    ) -> None:
        if not isinstance(secret, bytes) or len(secret) < 32:
            raise ValueError("Preview signing secret must contain at least 32 random bytes")
        if not 1 <= ttl_seconds <= 3600:
            raise ValueError("Preview TTL must be between 1 and 3600 seconds")
        self._secret = secret
        self.ttl_seconds = ttl_seconds
        self.audience = audience
        self._clock = clock
        self._nonces = nonce_store if nonce_store is not None else _SingleUseNonces()

    def _signature(self, payload: str) -> str:
        return _b64encode(hmac.new(self._secret, payload.encode("ascii"), hashlib.sha256).digest())

    def issue(self, artifact: ArtifactRef | Mapping[str, Any], *, principal_id: str, purpose: str = "preview") -> dict[str, Any]:
        artifact = ArtifactRef.from_value(artifact)
        if purpose not in _GRANT_PURPOSES:
            raise PreviewAuthorizationError("Unknown grant purpose", code="PREVIEW_GRANT_INVALID")
        if purpose == "preview":
            _assert_previewable(artifact)
        if not principal_id or purpose not in _GRANT_PURPOSES:
            raise PreviewAuthorizationError("A principal and a valid purpose are required", code="PREVIEW_GRANT_INVALID")
        now = int(self._clock())
        claims = {
            "artifact_id": artifact.artifact_id,
            "revision": artifact.revision,
            "workspace_id": artifact.workspace_id,
            "principal_id": principal_id,
            "purpose": purpose,
            "audience": self.audience,
            "sha256": artifact.sha256,
            "iat": now,
            "exp": now + self.ttl_seconds,
            "nonce": secrets.token_urlsafe(18),
        }
        encoded = _b64encode(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        token = f"{encoded}.{self._signature(encoded)}"
        return {
            "token": token,
            "token_type": "Bearer",
            "expires_at": claims["exp"],
            "expires_in": self.ttl_seconds,
            "audience": self.audience,
            "purpose": purpose,
        }

    def authorize(
        self,
        token: str,
        artifact: ArtifactRef | Mapping[str, Any],
        *,
        principal_id: str,
        purpose: str = "preview",
    ) -> dict[str, Any]:
        artifact = ArtifactRef.from_value(artifact)
        if purpose not in _GRANT_PURPOSES:
            raise PreviewAuthorizationError("Unknown grant purpose", code="PREVIEW_GRANT_INVALID")
        if purpose == "preview":
            _assert_previewable(artifact)
        if not isinstance(token, str) or len(token) > 8192:
            raise PreviewAuthorizationError("Malformed preview token", code="PREVIEW_TOKEN_INVALID")
        try:
            encoded, signature = token.split(".")
        except (ValueError, AttributeError) as exc:
            raise PreviewAuthorizationError("Malformed preview token", code="PREVIEW_TOKEN_INVALID") from exc
        if not hmac.compare_digest(signature, self._signature(encoded)):
            raise PreviewAuthorizationError("Preview token signature is invalid", code="PREVIEW_TOKEN_INVALID")
        try:
            claims = json.loads(_b64decode(encoded).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PreviewAuthorizationError("Malformed preview claims", code="PREVIEW_TOKEN_INVALID") from exc
        expected_keys = {
            "artifact_id",
            "revision",
            "workspace_id",
            "principal_id",
            "purpose",
            "audience",
            "sha256",
            "iat",
            "exp",
            "nonce",
        }
        if not isinstance(claims, dict) or set(claims) != expected_keys:
            raise PreviewAuthorizationError("Unexpected preview claims", code="PREVIEW_TOKEN_INVALID")
        expected = {
            "artifact_id": artifact.artifact_id,
            "revision": artifact.revision,
            "workspace_id": artifact.workspace_id,
            "principal_id": principal_id,
            "purpose": purpose,
            "audience": self.audience,
            "sha256": artifact.sha256,
        }
        if any(claims.get(key) != value for key, value in expected.items()):
            raise PreviewAuthorizationError("Preview token binding does not match", code="PREVIEW_BINDING_MISMATCH")
        now = int(self._clock())
        if not isinstance(claims["iat"], int) or not isinstance(claims["exp"], int):
            raise PreviewAuthorizationError("Invalid preview token timestamps", code="PREVIEW_TOKEN_INVALID")
        if claims["exp"] <= now or claims["iat"] > now + 30 or claims["exp"] <= claims["iat"]:
            raise PreviewAuthorizationError("Preview token is expired or not yet valid", code="PREVIEW_TOKEN_EXPIRED")
        if claims["exp"] - claims["iat"] > self.ttl_seconds:
            raise PreviewAuthorizationError("Preview token exceeds configured TTL", code="PREVIEW_TOKEN_INVALID")
        if not isinstance(claims["nonce"], str) or not claims["nonce"]:
            raise PreviewAuthorizationError("Preview nonce is missing", code="PREVIEW_TOKEN_INVALID")
        self._nonces.consume(claims["nonce"], claims["exp"], now)
        return dict(claims)


def preview_descriptor(artifact: ArtifactRef, validation: Mapping[str, Any]) -> dict[str, Any]:
    """Return safe metadata only; authorization is a separate operation."""

    kind = validation.get("kind")
    return {
        "artifact_id": artifact.artifact_id,
        "workspace_id": artifact.workspace_id,
        "media_type": artifact.media_type,
        "sha256": artifact.sha256,
        "revision": artifact.revision,
        "size_bytes": artifact.size_bytes,
        "kind": kind,
        "page_count": validation.get("page_count"),
        "slide_count": validation.get("slide_count"),
        "sheets": list(validation.get("sheets") or []),
        "requires_libreoffice_for_visual_preview": kind in {"docx", "pptx", "xlsx"},
        "authorization": "signed_expiring_single_use_grant_required",
    }
