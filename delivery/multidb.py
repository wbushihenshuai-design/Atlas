"""Consistent multi-database backup/restore for the v1 owner architecture (P17).

The M1 delivery tool (atlasctl) backs up a single atlas.db. The v1 architecture has
multiple owner databases (run/memory/scheduler/artifacts...). This core snapshots
each via the SQLite online backup API (individually consistent), records a
manifest of per-DB SHA-256 + schema version, and restores atomically with hash
verification. Cross-DB transactional consistency requires pausing writers (a
deployment concern); each DB here is guaranteed internally consistent.

Non-production helper: never edits the source checkout; operates on explicit paths.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path


class MultiDBError(RuntimeError):
    """A safe, expected multi-db backup/restore failure."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _user_version(path: Path) -> int:
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as connection:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])


def backup_database(source: Path, destination: Path) -> None:
    source, destination = Path(source), Path(destination)
    if not source.is_file():
        raise MultiDBError(f"source database does not exist: {source.name}")
    if destination.exists():
        raise MultiDBError(f"backup destination already exists: {destination.name}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    uri = source.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as input_db, \
            closing(sqlite3.connect(destination)) as output_db:
        input_db.backup(output_db)
        output_db.commit()
    os.chmod(destination, 0o600)


def backup_databases(databases: dict[str, Path], destination: Path) -> dict:
    """Snapshot each named owner DB into destination/ with a verified manifest."""
    if not databases:
        raise MultiDBError("no databases to back up")
    destination = Path(destination)
    if destination.exists():
        raise MultiDBError(f"backup destination already exists: {destination.name}")
    staging = destination.parent / f".tmp-{uuid.uuid4().hex}"
    staging.mkdir(parents=True)
    manifest: dict = {"format_version": 1, "databases": {}}
    try:
        for name, source in databases.items():
            if not name or "/" in name or "\\" in name or name in {".", ".."}:
                raise MultiDBError(f"invalid database name: {name!r}")
            target = staging / f"{name}.db"
            backup_database(Path(source), target)
            manifest["databases"][name] = {
                "sha256": _sha256(target),
                "schema_version": _user_version(target),
            }
        (staging / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(staging, destination)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return manifest


def restore_databases(backup_dir: Path, targets: dict[str, Path]) -> dict:
    """Verify each backup hash, then atomically restore into the target paths."""
    backup_dir = Path(backup_dir)
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise MultiDBError("backup manifest is missing")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = manifest.get("databases", {})
    restored: dict = {}
    for name, target in targets.items():
        if name not in entries:
            raise MultiDBError(f"backup has no database named {name!r}")
        source = backup_dir / f"{name}.db"
        if not source.is_file():
            raise MultiDBError(f"backup database file missing: {name}.db")
        if _sha256(source) != entries[name]["sha256"]:
            raise MultiDBError(f"backup SHA-256 mismatch for {name}; refusing to restore")
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.parent / f".restore-{uuid.uuid4().hex}.db"
        shutil.copyfile(source, temporary)
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
        restored[name] = {"sha256": _sha256(target), "schema_version": _user_version(target)}
    return restored
