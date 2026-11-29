"""Ed25519 detached signatures for upgrade-package release manifests (P17).

The atlasctl release manifest (release.json: files/sha256 map) is canonicalized
to sorted-key, compact, UTF-8 JSON and signed with Ed25519. verify_release
re-checks the detached signature (release.json.sig) and every listed file hash
before an upgrade package is trusted. Non-production helper: operates on
explicit paths and never edits the source checkout; tests use synthetic keys.
"""
from __future__ import annotations

import json
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from atlasctl import DeliveryError, read_json, sha256_file

MANIFEST_NAME = "release.json"
SIGNATURE_NAME = "release.json.sig"


class SigningError(DeliveryError):
    """A safe, expected signature failure with a machine-readable code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def canonical_manifest_bytes(manifest: dict) -> bytes:
    """Stable signing payload: sorted keys, compact separators, UTF-8 without ASCII escaping."""
    if not isinstance(manifest, dict):
        raise SigningError("MANIFEST_INVALID", "manifest must be a JSON object")
    try:
        return json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise SigningError("MANIFEST_INVALID", f"manifest is not JSON-serializable: {exc}") from exc


def generate_keypair() -> tuple[Ed25519PrivateKey, Ed25519PublicKey]:
    """Fresh Ed25519 keypair for tests and deployment bootstrapping."""
    private_key = Ed25519PrivateKey.generate()
    return private_key, private_key.public_key()


def sign_manifest(manifest: dict, private_key: Ed25519PrivateKey) -> bytes:
    if not isinstance(private_key, Ed25519PrivateKey):
        raise SigningError("KEY_INVALID", "signing requires an Ed25519 private key")
    return private_key.sign(canonical_manifest_bytes(manifest))


def verify_manifest(manifest: dict, signature: bytes, public_key: Ed25519PublicKey) -> bool:
    """True on a valid detached signature; SigningError on tamper, wrong signature or wrong key."""
    if not isinstance(public_key, Ed25519PublicKey):
        raise SigningError("KEY_INVALID", "verification requires an Ed25519 public key")
    if not isinstance(signature, bytes) or not signature:
        raise SigningError("SIGNATURE_INVALID", "signature must be non-empty bytes")
    try:
        public_key.verify(signature, canonical_manifest_bytes(manifest))
    except InvalidSignature as exc:
        raise SigningError("SIGNATURE_INVALID", "manifest signature does not verify") from exc
    return True


def verify_release(release_dir: Path, public_key: Ed25519PublicKey) -> dict:
    """Verify release.json's detached signature, then every files/sha256 entry on disk."""
    release_dir = Path(release_dir).resolve()
    manifest_path = release_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        raise SigningError("MANIFEST_MISSING", f"release manifest is missing: {MANIFEST_NAME}")
    manifest = read_json(manifest_path)
    signature_path = release_dir / SIGNATURE_NAME
    if not signature_path.is_file():
        raise SigningError("SIGNATURE_MISSING", f"detached signature is missing: {SIGNATURE_NAME}")
    verify_manifest(manifest, signature_path.read_bytes(), public_key)
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise SigningError("MANIFEST_INVALID", "release manifest files map is missing or empty")
    for relative, expected in sorted(files.items()):
        if not isinstance(relative, str) or not isinstance(expected, str):
            raise SigningError("MANIFEST_INVALID", "files map entries must be path -> sha256 strings")
        candidate = (release_dir / relative).resolve()
        if not candidate.is_relative_to(release_dir) or not candidate.is_file():
            raise SigningError("FILE_MISSING", f"release file missing or outside release dir: {relative}")
        if sha256_file(candidate) != expected:
            raise SigningError("FILE_HASH_MISMATCH", f"release file SHA-256 mismatch: {relative}")
    return {"ok": True, "release_id": manifest.get("release_id"), "files_verified": len(files)}
