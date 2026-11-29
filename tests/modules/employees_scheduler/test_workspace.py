"""spec §5.4 R13/R14/R15/R28 + B6 regression: copy-on-write workspace, merge, test copies."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from services.employees.models import EmployeeError
from services.employees.workspace import (
    FILE_REVIEW_LIMIT,
    GENERATED_DIRS,
    HELD_MERGE_REPLY,
    LOCK_CHANGED_REPLY,
    LOCK_DELETED_REPLY,
    TEST_COPY_MAX_FILES,
    TOTAL_REVIEW_LIMIT,
    PrivateGuard,
    CopyLimitExceeded,
    Workspace,
    resolve_home,
)


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "project"
        self.home.mkdir()
        (self.home / "a.py").write_text("original\n", encoding="utf-8")
        self.root = self.base / "ws"
        self.workspace = Workspace(self.home, self.root, "emp1")

    def tearDown(self):
        self._tmp.cleanup()

    def test_resolve_home_workdir_wins_else_task_paths(self):
        self.assertEqual(resolve_home(self.home), self.home)
        self.assertEqual(resolve_home(None, [self.home / "a.py"]), self.home)
        nested = self.home / "src" / "pkg"
        nested.mkdir(parents=True)
        self.assertEqual(resolve_home(None, [nested / "x.py", self.home / "src" / "y.py"]), self.home / "src")
        with self.assertRaises(ValueError):
            resolve_home(None, [])

    def test_first_write_copies_original_and_home_untouched(self):
        self.workspace.read_original("a.py")
        self.workspace.write_file("files/a.py", "changed\n")
        self.assertEqual((self.home / "a.py").read_text(encoding="utf-8"), "original\n")
        self.assertEqual((self.workspace.files / "a.py").read_text(encoding="utf-8"), "changed\n")
        entry = self.workspace.manifest["files"]["a.py"]
        self.assertEqual(entry["origin"], str(self.home / "a.py"))
        self.assertIsNotNone(entry["original_hash"])
        self.assertFalse(entry["merged"])
        self.assertEqual(self.workspace.manifest["home"], str(self.home))
        self.assertEqual(self.workspace.changed_files(), ["a.py"])

    def test_helper_cannot_write_manifest_or_escape(self):
        with self.assertRaises(EmployeeError):
            self.workspace.write_file("manifest.json", "{}")
        with self.assertRaises(EmployeeError):
            self.workspace.write_file(".originals/a.py", "x")
        with self.assertRaises(EmployeeError):
            self.workspace.write_file("files/../../escape.txt", "x")
        with self.assertRaises(EmployeeError):
            self.workspace.read_original("../secret")

    def test_read_before_and_optimistic_lock(self):
        with self.assertRaisesRegex(EmployeeError, "先 read"):
            self.workspace.write_file("files/a.py", "no-read\n")
        self.workspace.read_original("a.py")
        (self.home / "a.py").write_text("someone else changed\n", encoding="utf-8")
        with self.assertRaises(EmployeeError) as caught:
            self.workspace.write_file("files/a.py", "mine\n")
        self.assertEqual(str(caught.exception), LOCK_CHANGED_REPLY)
        self.workspace.read_original("a.py")  # re-read latest
        self.workspace.write_file("files/a.py", "mine\n")
        (self.home / "a.py").unlink()
        with self.assertRaises(EmployeeError) as caught:
            self.workspace.copy_in("a.py", round_no=1)
        self.assertEqual(str(caught.exception), LOCK_DELETED_REPLY)

    def test_expected_hash_mismatch_refuses_copy(self):
        self.workspace.read_original("a.py")
        with self.assertRaises(EmployeeError):
            self.workspace.copy_in("a.py", expected_hash="0" * 64)

    def test_reads_registry_is_per_employee_and_round(self):
        self.workspace.read_original("a.py", round_no=0)
        # Round 1 must re-read before editing (流程闭环改那轮照问题改前要重读).
        with self.assertRaises(EmployeeError):
            self.workspace.write_file("files/a.py", "round1\n", round_no=1)
        self.workspace.read_original("a.py", round_no=1)
        self.workspace.write_file("files/a.py", "round1\n", round_no=1)
        other = Workspace(self.home, self.base / "ws2", "emp2")
        with self.assertRaises(EmployeeError):
            other.write_file("files/a.py", "other employee\n")

    def test_review_payload_limits_and_binary_exclusion(self):
        self.workspace.read_original("a.py")
        self.workspace.write_file("files/a.py", "x" * (FILE_REVIEW_LIMIT + 100))
        (self.workspace.files / "bin.dat").write_bytes(b"\x00\x01binary")
        self.workspace._manifest["files"]["bin.dat"] = {"origin": str(self.home / "bin.dat"), "original_hash": None, "merged": False}
        for index in range(4):
            name = f"big{index}.txt"
            (self.workspace.files / name).write_text("y" * (FILE_REVIEW_LIMIT - 10), encoding="utf-8")
            self.workspace._manifest["files"][name] = {"origin": str(self.home / name), "original_hash": None, "merged": False}
        payload = self.workspace.review_payload()
        self.assertIn("bin.dat", payload["skipped_binary"])
        first = next(item for item in payload["files"] if item["path"] == "a.py")
        self.assertTrue(first["truncated"])
        self.assertLessEqual(len(first["content"]), FILE_REVIEW_LIMIT)
        self.assertLessEqual(payload["total_chars"], TOTAL_REVIEW_LIMIT)
        self.assertTrue(payload["omitted"])
        self.assertEqual(payload["files"][-1]["content"], "…（合计超6万字，其余文件省略）")

    def test_show_diff_and_merge_subset_and_unmerge(self):
        (self.home / "b.py").write_text("b-original\n", encoding="utf-8")
        self.workspace.read_original("a.py")
        self.workspace.read_original("b.py")
        self.workspace.write_file("files/a.py", "a-new\n")
        self.workspace.write_file("files/b.py", "b-new\n")
        diff = self.workspace.show_diff()
        self.assertIn("-original", diff)
        self.assertIn("+a-new", diff)
        result = self.workspace.merge(files=["a.py"])
        self.assertEqual(result["merged"], ["a.py"])
        self.assertEqual((self.home / "a.py").read_text(encoding="utf-8"), "a-new\n")
        self.assertEqual((self.home / "b.py").read_text(encoding="utf-8"), "b-original\n")
        self.assertTrue(self.workspace.manifest["files"]["a.py"]["merged"])
        self.workspace.unmerge()
        self.assertEqual((self.home / "a.py").read_text(encoding="utf-8"), "original\n")
        self.assertFalse(self.workspace.manifest["files"]["a.py"]["merged"])

    def test_locked_workspace_returns_held_merge_reply(self):
        self.workspace.read_original("a.py")
        self.workspace.write_file("files/a.py", "locked\n")
        self.workspace.lock()
        self.assertEqual(self.workspace.merge(), HELD_MERGE_REPLY)
        self.assertEqual((self.home / "a.py").read_text(encoding="utf-8"), "original\n")
        self.workspace.unlock()
        self.assertNotEqual(self.workspace.merge(), HELD_MERGE_REPLY)

    def test_merge_keeps_on_disk_casing(self):
        (self.home / "Page.tsx").write_text("home\n", encoding="utf-8")
        # On a case-insensitive FS the helper casing resolves to the same original,
        # so read-before applies; on Linux it is a new-file path and merge finds the
        # on-disk casing by scanning the home directory.
        if (self.home / "page.TSX").exists():
            self.workspace.read_original("page.TSX")
        self.workspace.write_file("files/page.TSX", "helper\n")
        self.workspace.merge()
        names = {entry.name for entry in self.home.iterdir()}
        self.assertIn("Page.tsx", names)
        self.assertNotIn("page.TSX", names)
        self.assertEqual((self.home / "Page.tsx").read_text(encoding="utf-8"), "helper\n")

    def test_borrow_deps_env_and_links(self):
        (self.home / "node_modules").mkdir()
        (self.home / "node_modules" / "pkg").mkdir()
        (self.home / ".venv").mkdir()
        try:
            env = self.workspace.borrow_deps()
        except OSError:
            self.skipTest("directory links not available on this platform")
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(env["VIRTUAL_ENV"], str(self.root / ".venv"))
        self.assertTrue((self.root / "node_modules" / "pkg").exists())
        self.assertTrue((self.root / ".venv").exists())

    def test_private_places_never_read(self):
        (self.home / "identity.bin").write_bytes(b"secret")
        guard = PrivateGuard()
        self.assertTrue(guard.is_private(self.home / "identity.bin"))
        (self.home / "atlas").mkdir()
        self.assertTrue(guard.is_private(self.home / "atlas" / "anything"))
        copy_dir = self.home / "appcopy"
        copy_dir.mkdir()
        (copy_dir / ".atlas-app-copy").write_text("marker", encoding="utf-8")
        self.assertTrue(guard.is_private(copy_dir))
        with self.assertRaises(EmployeeError):
            self.workspace.read_original("identity.bin")


class TestCopyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "project"
        self.home.mkdir()
        (self.home / "main.py").write_text("print('hi')\n", encoding="utf-8")
        for generated in GENERATED_DIRS:
            (self.home / generated).mkdir()
            (self.home / generated / "junk.txt").write_text("junk", encoding="utf-8")
        (self.home / "pkg.egg-info").mkdir()
        (self.home / "pkg.egg-info" / "meta").write_text("x", encoding="utf-8")
        (self.home / "identity.bin").write_bytes(b"private")
        (self.home / "atlas").mkdir()
        (self.home / "atlas" / "secret").write_text("private", encoding="utf-8")
        self.workspace = Workspace(self.home, self.base / "ws", "emp1")

    def tearDown(self):
        self._tmp.cleanup()

    def test_copy_excludes_generated_and_private_and_overlays_changes(self):
        self.workspace.read_original("main.py")
        self.workspace.write_file("files/main.py", "print('changed')\n")
        (self.workspace.files / "new.py").write_text("new\n", encoding="utf-8")
        self.workspace._manifest["files"]["new.py"] = {"origin": str(self.home / "new.py"), "original_hash": None, "merged": False}
        dest = self.workspace.build_test_copy(self.base / "copy1")
        self.assertEqual((dest / "main.py").read_text(encoding="utf-8"), "print('changed')\n")
        self.assertTrue((dest / "new.py").exists())
        for generated in GENERATED_DIRS:
            self.assertFalse((dest / generated).exists())
        self.assertFalse((dest / "pkg.egg-info").exists())
        self.assertFalse((dest / "identity.bin").exists())
        self.assertFalse((dest / "atlas").exists())
        # 每轮重建：same destination refused until removed.
        with self.assertRaises(EmployeeError):
            self.workspace.build_test_copy(dest)
        Workspace.remove_test_copy(dest)
        self.assertFalse(dest.exists())
        rebuilt = self.workspace.build_test_copy(dest)
        self.assertTrue((rebuilt / "main.py").exists())

    def test_limits_counted_before_copy_and_nothing_created(self):
        with mock.patch("services.employees.workspace.TEST_COPY_MAX_FILES", 0):
            with self.assertRaises(CopyLimitExceeded):
                self.workspace.build_test_copy(self.base / "too-many")
            self.assertFalse((self.base / "too-many").exists())
        with mock.patch("services.employees.workspace.TEST_COPY_MAX_BYTES", 1):
            with self.assertRaises(CopyLimitExceeded):
                self.workspace.build_test_copy(self.base / "too-big")
            self.assertFalse((self.base / "too-big").exists())
        self.assertEqual(TEST_COPY_MAX_FILES, 20_000)

    def test_remove_copy_never_follows_links_outside(self):
        from services.employees.workspace import link_directory

        outside = self.base / "outside"
        outside.mkdir()
        sentinel = outside / "sentinel.txt"
        sentinel.write_text("keep me", encoding="utf-8")
        dest = self.workspace.build_test_copy(self.base / "copy2")
        try:
            link_directory(outside, dest / "escape")
        except OSError:
            self.skipTest("directory links not available on this platform")
        Workspace.remove_test_copy(dest)
        self.assertFalse(dest.exists())
        self.assertTrue(sentinel.exists())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep me")


if __name__ == "__main__":
    unittest.main()