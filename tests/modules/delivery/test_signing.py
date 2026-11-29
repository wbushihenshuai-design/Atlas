"""P17: Ed25519 signed upgrade packages. Synthetic keys only; temp dirs."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
DELIVERY = Path(__file__).resolve().parents[3] / "delivery"
if str(DELIVERY) not in sys.path:
    sys.path.insert(0, str(DELIVERY))

from atlasctl import (  # noqa: E402
    DeliveryError,
    DeliveryManager,
    TransitionError,
    atomic_json,
    read_json,
    sha256_file,
    validate_lockfile,
)
from signing import (  # noqa: E402
    SigningError,
    canonical_manifest_bytes,
    generate_keypair,
    sign_manifest,
    verify_manifest,
    verify_release,
)


def sample_manifest() -> dict:
    """atlasctl release-manifest shape (files/sha256 map)."""
    return {
        "format_version": 1,
        "release_id": "r1",
        "created_at": "2026-01-01T00:00:00Z",
        "files": {"app.py": "a" * 64, "requirements/m1.lock": "b" * 64},
        "lock_sha256": "b" * 64,
        "schema_version": 1,
    }


class CanonicalBytesTests(unittest.TestCase):
    def test_key_order_independent_including_nested(self):
        first = {"z": {"k2": 2, "k1": 1}, "a": [1, {"y": 1, "x": 2}], "m": "升级"}
        second = {"m": "升级", "a": [1, {"x": 2, "y": 1}], "z": {"k1": 1, "k2": 2}}
        self.assertEqual(canonical_manifest_bytes(first), canonical_manifest_bytes(second))
        self.assertEqual(canonical_manifest_bytes(first), canonical_manifest_bytes(first))

    def test_compact_sorted_utf8_without_ascii_escaping(self):
        payload = canonical_manifest_bytes({"b": 1, "a": "升级"})
        self.assertEqual(payload, '{"a":"升级","b":1}'.encode("utf-8"))

    def test_non_dict_manifest_rejected(self):
        for value in ([], "manifest", None):
            with self.assertRaises(SigningError) as caught:
                canonical_manifest_bytes(value)
            self.assertEqual(caught.exception.code, "MANIFEST_INVALID")

    def test_unserializable_manifest_rejected(self):
        with self.assertRaises(SigningError) as caught:
            canonical_manifest_bytes({"x": object()})
        self.assertEqual(caught.exception.code, "MANIFEST_INVALID")


class ManifestSigningTests(unittest.TestCase):
    def setUp(self):
        self.private_key, self.public_key = generate_keypair()
        self.manifest = sample_manifest()

    def test_sign_verify_roundtrip(self):
        signature = sign_manifest(self.manifest, self.private_key)
        self.assertIsInstance(signature, bytes)
        self.assertEqual(len(signature), 64)
        self.assertTrue(verify_manifest(self.manifest, signature, self.public_key))

    def test_tampered_manifest_rejected(self):
        signature = sign_manifest(self.manifest, self.private_key)
        tampered = json.loads(json.dumps(self.manifest))
        tampered["files"]["app.py"] = "c" * 64
        with self.assertRaises(SigningError) as caught:
            verify_manifest(tampered, signature, self.public_key)
        self.assertEqual(caught.exception.code, "SIGNATURE_INVALID")

    def test_wrong_signature_rejected(self):
        signature = sign_manifest(self.manifest, self.private_key)
        for bad in (bytes([signature[0] ^ 0xFF]) + signature[1:], signature[:32], b""):
            with self.assertRaises(SigningError) as caught:
                verify_manifest(self.manifest, bad, self.public_key)
            self.assertEqual(caught.exception.code, "SIGNATURE_INVALID")

    def test_wrong_key_rejected(self):
        signature = sign_manifest(self.manifest, self.private_key)
        _, other_public = generate_keypair()
        with self.assertRaises(SigningError) as caught:
            verify_manifest(self.manifest, signature, other_public)
        self.assertEqual(caught.exception.code, "SIGNATURE_INVALID")

    def test_wrong_key_type_rejected(self):
        signature = sign_manifest(self.manifest, self.private_key)
        with self.assertRaises(SigningError) as caught:
            verify_manifest(self.manifest, signature, self.private_key)
        self.assertEqual(caught.exception.code, "KEY_INVALID")
        with self.assertRaises(SigningError) as caught:
            sign_manifest(self.manifest, self.public_key)
        self.assertEqual(caught.exception.code, "KEY_INVALID")

    def test_unicode_manifest_roundtrip(self):
        self.manifest["note"] = "升级包签名验证"
        signature = sign_manifest(self.manifest, self.private_key)
        self.assertTrue(verify_manifest(self.manifest, signature, self.public_key))


class VerifyReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="atlas-signing-unit-")
        self.addCleanup(self.temporary.cleanup)
        self.temp = Path(self.temporary.name).resolve()
        self.private_key, self.public_key = generate_keypair()

    def make_release(self, name: str = "r1") -> tuple[Path, dict]:
        release = self.temp / name
        (release / "requirements").mkdir(parents=True)
        contents = {
            "app.py": "# synthetic app\n",
            "ui.html": "<title>synthetic</title>\n",
            "requirements/m1.lock": "demo-package==1.0.0\n",
        }
        files = {}
        for relative, text in contents.items():
            path = release / relative
            path.write_text(text, encoding="utf-8")
            files[relative] = sha256_file(path)
        manifest = {
            "format_version": 1,
            "release_id": name,
            "created_at": "2026-01-01T00:00:00Z",
            "files": files,
            "lock_sha256": files["requirements/m1.lock"],
            "schema_version": 1,
        }
        atomic_json(release / "release.json", manifest)
        (release / "release.json.sig").write_bytes(sign_manifest(manifest, self.private_key))
        return release, manifest

    def test_happy_path(self):
        release, manifest = self.make_release()
        result = verify_release(release, self.public_key)
        self.assertTrue(result["ok"])
        self.assertEqual(result["release_id"], "r1")
        self.assertEqual(result["files_verified"], len(manifest["files"]))

    def test_on_disk_formatting_does_not_affect_verification(self):
        release, manifest = self.make_release()
        (release / "release.json").write_text(json.dumps(manifest, indent=4), encoding="utf-8")
        self.assertTrue(verify_release(release, self.public_key)["ok"])

    def test_tampered_file_rejected(self):
        release, _ = self.make_release()
        with (release / "app.py").open("a", encoding="utf-8") as handle:
            handle.write("# evil\n")
        with self.assertRaises(SigningError) as caught:
            verify_release(release, self.public_key)
        self.assertEqual(caught.exception.code, "FILE_HASH_MISMATCH")

    def test_tampered_manifest_rejected(self):
        release, manifest = self.make_release()
        manifest["files"]["app.py"] = "c" * 64
        atomic_json(release / "release.json", manifest)
        with self.assertRaises(SigningError) as caught:
            verify_release(release, self.public_key)
        self.assertEqual(caught.exception.code, "SIGNATURE_INVALID")

    def test_wrong_key_rejected(self):
        release, _ = self.make_release()
        _, other_public = generate_keypair()
        with self.assertRaises(SigningError) as caught:
            verify_release(release, other_public)
        self.assertEqual(caught.exception.code, "SIGNATURE_INVALID")

    def test_corrupt_signature_file_rejected(self):
        release, _ = self.make_release()
        signature = (release / "release.json.sig").read_bytes()
        (release / "release.json.sig").write_bytes(bytes([signature[0] ^ 0xFF]) + signature[1:])
        with self.assertRaises(SigningError) as caught:
            verify_release(release, self.public_key)
        self.assertEqual(caught.exception.code, "SIGNATURE_INVALID")

    def test_missing_signature_rejected(self):
        release, _ = self.make_release()
        (release / "release.json.sig").unlink()
        with self.assertRaises(SigningError) as caught:
            verify_release(release, self.public_key)
        self.assertEqual(caught.exception.code, "SIGNATURE_MISSING")

    def test_missing_manifest_rejected(self):
        with self.assertRaises(SigningError) as caught:
            verify_release(self.temp / "empty", self.public_key)
        self.assertEqual(caught.exception.code, "MANIFEST_MISSING")

    def test_missing_listed_file_rejected(self):
        release, _ = self.make_release()
        (release / "app.py").unlink()
        with self.assertRaises(SigningError) as caught:
            verify_release(release, self.public_key)
        self.assertEqual(caught.exception.code, "FILE_MISSING")

    def test_path_traversal_in_files_map_rejected(self):
        release, manifest = self.make_release()
        evil = self.temp / "evil.txt"
        evil.write_text("evil\n", encoding="utf-8")
        for key in ("../evil.txt", str(evil)):
            manifest["files"] = {key: sha256_file(evil)}
            atomic_json(release / "release.json", manifest)
            (release / "release.json.sig").write_bytes(sign_manifest(manifest, self.private_key))
            with self.assertRaises(SigningError) as caught:
                verify_release(release, self.public_key)
            self.assertEqual(caught.exception.code, "FILE_MISSING")

    def test_empty_files_map_rejected(self):
        release, manifest = self.make_release()
        manifest["files"] = {}
        atomic_json(release / "release.json", manifest)
        (release / "release.json.sig").write_bytes(sign_manifest(manifest, self.private_key))
        with self.assertRaises(SigningError) as caught:
            verify_release(release, self.public_key)
        self.assertEqual(caught.exception.code, "MANIFEST_INVALID")

    def test_non_object_manifest_rejected(self):
        release, _ = self.make_release()
        (release / "release.json").write_text("[]\n", encoding="utf-8")
        with self.assertRaises(DeliveryError):
            verify_release(release, self.public_key)


class SyntheticManager(DeliveryManager):
    """Skip network/package installation; mirrors test_atlasctl's unit double."""

    def _prepare_environment(self, release_dir: Path, package_manager: str = "auto") -> dict:
        packages = validate_lockfile(release_dir / "requirements" / "m1.lock")
        lock_hash = sha256_file(release_dir / "requirements" / "m1.lock")
        return {
            "lock_sha256": lock_hash,
            "environment_id": lock_hash[:16],
            "python": sys.executable,
            "package_manager": "synthetic-unit-double",
            "reused": False,
            "dependency_report": {"ok": True, "packages": packages, "problems": {}},
        }


class AtlasctlIntegrationTests(unittest.TestCase):
    """verify_release against a release directory produced by the real atlasctl install path."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="atlas-signing-integration-")
        self.addCleanup(self.temporary.cleanup)
        self.temp = Path(self.temporary.name).resolve()
        self.private_key, self.public_key = generate_keypair()
        self.source = self.temp / "source"
        (self.source / "requirements").mkdir(parents=True)
        files = {
            "app.py": "# synthetic app\n",
            "store.py": "# synthetic store\n",
            "tools.py": "# synthetic tools\n",
            "ui.html": "<title>synthetic</title>\n",
            "config.example.json": "{}\n",
            "pyproject.toml": "[project]\nname='synthetic'\nversion='1.0.0'\n",
            "requirements/m1.lock": "demo-package==1.0.0\n",
        }
        for relative, content in files.items():
            path = self.source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    def test_atlasctl_release_shape_signs_verifies_and_rejects_tamper(self):
        manager = SyntheticManager(self.temp / "deployment", self.source, acknowledged_non_production=True)
        manager.install("r1")
        release_dir = manager.root / "releases" / "r1"
        manifest = read_json(release_dir / "release.json")
        self.assertIn("requirements/m1.lock", manifest["files"])
        (release_dir / "release.json.sig").write_bytes(sign_manifest(manifest, self.private_key))
        result = verify_release(release_dir, self.public_key)
        self.assertTrue(result["ok"])
        self.assertEqual(result["release_id"], "r1")
        self.assertEqual(result["files_verified"], len(manifest["files"]))
        with (release_dir / "app.py").open("a", encoding="utf-8") as handle:
            handle.write("# evil\n")
        with self.assertRaises(SigningError) as caught:
            verify_release(release_dir, self.public_key)
        self.assertEqual(caught.exception.code, "FILE_HASH_MISMATCH")


class SignedTransitionTests(unittest.TestCase):
    """P17 wiring: sign_key at build + verify_key before apply in install/upgrade."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="atlas-signing-transition-")
        self.addCleanup(self.temporary.cleanup)
        self.temp = Path(self.temporary.name).resolve()
        self.private_key, self.public_key = generate_keypair()
        self.source = self.temp / "source"
        (self.source / "requirements").mkdir(parents=True)
        files = {
            "app.py": "# synthetic app\n",
            "store.py": "# synthetic store\n",
            "tools.py": "# synthetic tools\n",
            "ui.html": "<title>synthetic</title>\n",
            "config.example.json": "{}\n",
            "pyproject.toml": "[project]\nname='synthetic'\nversion='1.0.0'\n",
            "requirements/m1.lock": "demo-package==1.0.0\n",
        }
        for relative, content in files.items():
            path = self.source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        self.manager = SyntheticManager(self.temp / "deployment", self.source,
                                        acknowledged_non_production=True)

    def test_signed_install_creates_verifiable_signature(self):
        self.manager.install("r1", sign_key=self.private_key)
        release_dir = self.manager.root / "releases" / "r1"
        self.assertTrue((release_dir / "release.json.sig").is_file())
        self.assertTrue(verify_release(release_dir, self.public_key)["ok"])

    def test_signed_upgrade_verifies_and_applies(self):
        self.manager.install("r1", sign_key=self.private_key)
        result = self.manager.upgrade("r2", sign_key=self.private_key, verify_key=self.public_key)
        self.assertTrue(result["ok"])
        self.assertEqual(self.manager._state()["active_release"], "r2")

    def test_upgrade_wrong_verify_key_rejected_and_rolled_back(self):
        self.manager.install("r1", sign_key=self.private_key)
        _, other_public = generate_keypair()
        # _transition wraps the SigningError into TransitionError with recovery.
        with self.assertRaises(TransitionError) as caught:
            self.manager.upgrade("r2", sign_key=self.private_key, verify_key=other_public)
        self.assertIn("signature does not verify", str(caught.exception))
        self.assertEqual(self.manager._state()["active_release"], "r1")

    def test_upgrade_unsigned_release_missing_signature(self):
        self.manager.install("r1")
        with self.assertRaises(TransitionError) as caught:
            self.manager.upgrade("r2", verify_key=self.public_key)
        self.assertIn("signature is missing", str(caught.exception))
        self.assertEqual(self.manager._state()["active_release"], "r1")


if __name__ == "__main__":
    unittest.main()
