"""P17: v1 multi-database consistent backup/restore. Synthetic SQLite; temp dirs."""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

DELIVERY = Path(__file__).resolve().parents[3] / "delivery"
if str(DELIVERY) not in sys.path:
    sys.path.insert(0, str(DELIVERY))

from multidb import (  # noqa: E402
    MultiDBError,
    backup_databases,
    restore_databases,
)


def make_db(path: Path, version: int = 1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")
        connection.execute("INSERT INTO t(v) VALUES('hello')")
        connection.execute(f"PRAGMA user_version={version}")
        connection.commit()


class MultiDBTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_backup_and_restore_roundtrip(self):
        run, mem = self.tmp / "run.db", self.tmp / "memory.db"
        make_db(run, 1)
        make_db(mem, 2)
        backup = self.tmp / "backup"
        manifest = backup_databases({"run": run, "memory": mem}, backup)
        self.assertEqual(set(manifest["databases"]), {"run", "memory"})
        self.assertEqual(manifest["databases"]["run"]["schema_version"], 1)
        self.assertEqual(manifest["databases"]["memory"]["schema_version"], 2)

        run2 = self.tmp / "restored" / "run.db"
        mem2 = self.tmp / "restored" / "memory.db"
        result = restore_databases(backup, {"run": run2, "memory": mem2})
        self.assertEqual(result["run"]["sha256"], manifest["databases"]["run"]["sha256"])
        with closing(sqlite3.connect(run2)) as connection:
            self.assertEqual(connection.execute("SELECT v FROM t").fetchone()[0], "hello")

    def test_backup_missing_source(self):
        with self.assertRaises(MultiDBError):
            backup_databases({"run": self.tmp / "nope.db"}, self.tmp / "b")

    def test_backup_existing_destination(self):
        run = self.tmp / "run.db"
        make_db(run)
        dest = self.tmp / "b"
        dest.mkdir()
        with self.assertRaises(MultiDBError):
            backup_databases({"run": run}, dest)

    def test_restore_tampered_backup_rejected(self):
        run = self.tmp / "run.db"
        make_db(run)
        backup = self.tmp / "b"
        backup_databases({"run": run}, backup)
        with closing(sqlite3.connect(backup / "run.db")) as connection:
            connection.execute("INSERT INTO t(v) VALUES('evil')")
            connection.commit()
        with self.assertRaises(MultiDBError):
            restore_databases(backup, {"run": self.tmp / "r.db"})

    def test_restore_unknown_name_rejected(self):
        run = self.tmp / "run.db"
        make_db(run)
        backup = self.tmp / "b"
        backup_databases({"run": run}, backup)
        with self.assertRaises(MultiDBError):
            restore_databases(backup, {"memory": self.tmp / "m.db"})

    def test_invalid_name_rejected(self):
        run = self.tmp / "run.db"
        make_db(run)
        with self.assertRaises(MultiDBError):
            backup_databases({"../evil": run}, self.tmp / "b")

    def test_empty_rejected(self):
        with self.assertRaises(MultiDBError):
            backup_databases({}, self.tmp / "b")
