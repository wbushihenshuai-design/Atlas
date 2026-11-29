from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[3]
DELIVERY = REPO / "delivery"
if str(DELIVERY) not in sys.path:
    sys.path.insert(0, str(DELIVERY))

from atlasctl import (  # noqa: E402
    MARKER_NAME,
    DeliveryError,
    DeliveryManager,
    atomic_json,
    default_config,
    schema_version,
    sha256_file,
    validate_lockfile,
    verify_database,
)
from rehearse import make_synthetic_m1  # noqa: E402


class SyntheticManager(DeliveryManager):
    """Skip network/package installation; the real backend is covered by rehearse.py."""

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


class DeliveryTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="atlas-delivery-unit-")
        self.addCleanup(self.temporary.cleanup)
        self.temp = Path(self.temporary.name).resolve()
        self.source = self.temp / "source"
        (self.source / "requirements").mkdir(parents=True)
        files = {
            "app.py": "# synthetic app\n",
            "store.py": "# synthetic store\n",
            "tools.py": "# synthetic tools\n",
            "ui.html": "<title>synthetic</title>\n",
            "config.example.json": json.dumps(default_config()),
            "pyproject.toml": "[project]\nname='synthetic'\nversion='1.0.0'\n",
            "requirements/m1.lock": "demo-package==1.0.0\n",
        }
        for relative, content in files.items():
            path = self.source / relative
            path.write_text(content, encoding="utf-8")

    def manager(self, name="deployment") -> SyntheticManager:
        return SyntheticManager(self.temp / name, self.source, acknowledged_non_production=True)

    def install(self, name="deployment", release="r1"):
        manager = self.manager(name)
        result = manager.install(release)
        return manager, result


class FreshInstallAndValidationTests(DeliveryTestCase):
    def test_fresh_install_creates_explicit_schema_and_private_config(self):
        manager, result = self.install()
        self.assertTrue(result["ok"])
        self.assertTrue(result["migration"]["changed"])
        self.assertEqual(result["verification"]["schema_version"], 1)
        self.assertEqual(result["verification"]["counts"], {"sessions": 0, "messages": 0, "memories": 0, "memories_fts": 0})
        self.assertEqual(result["config"]["bind_host"], "127.0.0.1")
        self.assertTrue((manager.root / MARKER_NAME).is_file())
        self.assertEqual(schema_version(manager.root / "data" / "atlas.db"), 1)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE((manager.root / "config.json").stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE((manager.root / "data" / "atlas.db").stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(manager.root.stat().st_mode), 0o700)

    def test_insecure_source_config_is_rejected_before_install(self):
        if os.name != "posix":
            self.skipTest("exact POSIX mode assertion")
        config = self.temp / "input-config.json"
        atomic_json(config, default_config())
        config.chmod(0o644)
        manager = self.manager()
        with self.assertRaisesRegex(DeliveryError, "0600"):
            manager.install("r1", config_path=config)
        self.assertFalse((manager.root / "releases" / "r1").exists())

    def test_remote_bind_and_unlocked_dependencies_are_rejected(self):
        config = default_config()
        config["bind_host"] = "0.0.0.0"
        config_path = self.temp / "remote-config.json"
        atomic_json(config_path, config)
        manager = self.manager("remote")
        with self.assertRaisesRegex(DeliveryError, "loopback"):
            manager.install("r1", config_path=config_path)
        (self.source / "requirements" / "m1.lock").write_text("demo-package>=1.0.0\n", encoding="utf-8")
        with self.assertRaisesRegex(DeliveryError, "pinned"):
            self.manager("unlocked").install("r1")

    def test_source_deployment_overlap_is_refused(self):
        manager = SyntheticManager(self.source / "deployment", self.source, True)
        with self.assertRaisesRegex(DeliveryError, "disjoint|unsafe"):
            manager.install("r1")

    def test_launcher_rejects_non_loopback_before_exec(self):
        manager, _ = self.install()
        with self.assertRaisesRegex(DeliveryError, "loopback"):
            manager.run("0.0.0.0", 8100)


class LifecycleRecoveryTests(DeliveryTestCase):
    def test_m1_upgrade_idempotence_fault_rollback_and_purge_guard(self):
        os.environ["ATLAS_DELIVERY_TEST_MODE"] = "1"
        self.addCleanup(os.environ.pop, "ATLAS_DELIVERY_TEST_MODE", None)
        manager, _ = self.install()
        active_db = manager.root / "data" / "atlas.db"
        synthetic = self.temp / "current-m1.db"
        make_synthetic_m1(synthetic)
        active_db.unlink()
        shutil.copyfile(synthetic, active_db)
        before = verify_database(active_db, expected_version=None)
        self.assertEqual(before["schema_version"], 0)

        upgraded = manager.upgrade("r2")
        self.assertEqual(upgraded["backup"]["manifest"]["schema_version"], 0)
        self.assertEqual(upgraded["verification"]["logical_sha256"], before["logical_sha256"])
        self.assertEqual(upgraded["verification"]["counts"]["messages"], 4)

        before_noop = sha256_file(active_db)
        no_op = manager.migrate()
        self.assertFalse(no_op["changed"])
        self.assertTrue(no_op["sha256_unchanged"])
        self.assertEqual(sha256_file(active_db), before_noop)
        self.assertEqual(len(no_op["verification"]["migrations"]), 1)

        with self.assertRaises(Exception) as caught:
            manager.upgrade("r3", fault="after_cutover")
        recovery = caught.exception.recovery
        self.assertEqual(recovery["status"], "rolled_back")
        self.assertEqual(recovery["active_release"], "r2")
        self.assertEqual(sha256_file(active_db), recovery["database_sha256"])
        self.assertEqual(manager.status()["active_release"], "r2")
        self.assertEqual(manager.status()["database"]["logical_sha256"], before["logical_sha256"])

        manual = manager.rollback(upgraded["backup"]["id"])
        self.assertEqual(manual["active_release"], "r1")
        self.assertTrue(manual["hash_matches_backup"])
        self.assertEqual(manual["verification"]["logical_sha256"], before["logical_sha256"])
        manager.migrate()

        sentinel = manager.root / "workspace" / "keep.txt"
        sentinel.write_text("keep\n", encoding="utf-8")
        preserved = {path: sha256_file(path) for path in (active_db, manager.root / "config.json", sentinel)}
        manager.uninstall()
        for path, digest in preserved.items():
            self.assertTrue(path.exists())
            self.assertEqual(sha256_file(path), digest)
        self.assertTrue(list((manager.root / "backups").glob("b-*")))

        deployment_id = manager.status()["deployment_id"]
        with self.assertRaisesRegex(DeliveryError, "deployment id"):
            manager.purge(str(manager.root), "np_wrong")
        self.assertTrue(active_db.exists())
        manager.purge(str(manager.root), deployment_id)
        self.assertFalse(manager.root.exists())

    def test_tampered_backup_is_not_restorable(self):
        manager, _ = self.install()
        backup = manager.backup()
        backup_db = backup["path"] / "atlas.db"
        with backup_db.open("r+b") as handle:
            handle.seek(0)
            handle.write(b"not-a-sqlite-header")
        with self.assertRaisesRegex(DeliveryError, "SHA-256"):
            manager.rollback(backup["id"])

    def test_unknown_newer_schema_is_refused(self):
        manager, _ = self.install()
        with closing(sqlite3.connect(manager.root / "data" / "atlas.db")) as connection:
            connection.execute("PRAGMA user_version=99")
            connection.commit()
        with self.assertRaises(DeliveryError):
            manager.migrate()


if __name__ == "__main__":
    unittest.main()
