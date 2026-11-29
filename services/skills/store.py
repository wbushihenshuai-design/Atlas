"""Skill state-store interface and an isolated SQLite implementation.

The caller supplies the database path (including ':memory:'); this module has
no production database default and never imports the legacy store.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Protocol

from services.skills.errors import SkillConflictError


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class SkillVersion:
    name: str
    version: str
    commit: str
    path: str
    manifest: dict[str, Any]
    inventory: tuple[dict[str, Any], ...]
    status: str
    installed_at: str


@dataclass(frozen=True)
class SkillState:
    name: str
    description: str
    current_version: str
    permissions: tuple[str, ...]
    enabled: bool
    installed_at: str
    updated_at: str


@dataclass(frozen=True)
class Approval:
    approval_id: str
    name: str
    action: str
    from_version: str
    to_version: str
    commit: str
    from_permissions: tuple[str, ...]
    to_permissions: tuple[str, ...]
    action_hash: str
    status: str
    approver: str | None
    created_at: str
    resolved_at: str | None


class SkillStateStore(Protocol):
    def get_skill(self, name: str) -> SkillState | None: ...
    def list_skills(self) -> list[SkillState]: ...
    def stage_version(self, version: SkillVersion) -> None: ...
    def get_version(self, name: str, version: str) -> SkillVersion | None: ...
    def list_versions(self, name: str) -> list[SkillVersion]: ...
    def activate(self, name: str, version: str, *, enabled: bool = True) -> SkillState: ...
    def set_enabled(self, name: str, enabled: bool) -> SkillState: ...
    def delete_skill(self, name: str) -> None: ...
    def create_approval(self, approval: Approval) -> None: ...
    def get_approval(self, approval_id: str) -> Approval | None: ...
    def resolve_approval(self, approval_id: str, status: str, approver: str) -> Approval: ...
    def audit(self, action: str, name: str, detail: dict[str, Any]) -> None: ...


class SQLiteSkillStore:
    """Small transactional store suitable for tests or an owner-service DB."""

    def __init__(self, database: str | Path = ":memory:"):
        self._db = sqlite3.connect(str(database), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._db:
            self._db.executescript(
                """
                PRAGMA foreign_keys = ON;
                CREATE TABLE IF NOT EXISTS skill_states (
                    name TEXT PRIMARY KEY,
                    description TEXT NOT NULL,
                    current_version TEXT NOT NULL,
                    permissions_json TEXT NOT NULL,
                    enabled INTEGER NOT NULL,
                    installed_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS skill_versions (
                    name TEXT NOT NULL,
                    version TEXT NOT NULL,
                    "commit" TEXT NOT NULL,
                    path TEXT NOT NULL,
                    manifest_json TEXT NOT NULL,
                    inventory_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    installed_at TEXT NOT NULL,
                    PRIMARY KEY (name, version)
                );
                CREATE TABLE IF NOT EXISTS skill_approvals (
                    approval_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    from_version TEXT NOT NULL,
                    to_version TEXT NOT NULL,
                    "commit" TEXT NOT NULL,
                    from_permissions_json TEXT NOT NULL,
                    to_permissions_json TEXT NOT NULL,
                    action_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    approver TEXT,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                );
                CREATE TABLE IF NOT EXISTS skill_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL,
                    name TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @staticmethod
    def _state(row: sqlite3.Row | None) -> SkillState | None:
        if row is None:
            return None
        return SkillState(row["name"], row["description"], row["current_version"],
                          tuple(json.loads(row["permissions_json"])), bool(row["enabled"]),
                          row["installed_at"], row["updated_at"])

    @staticmethod
    def _version(row: sqlite3.Row | None) -> SkillVersion | None:
        if row is None:
            return None
        return SkillVersion(row["name"], row["version"], row["commit"], row["path"],
                            json.loads(row["manifest_json"]), tuple(json.loads(row["inventory_json"])),
                            row["status"], row["installed_at"])

    @staticmethod
    def _approval(row: sqlite3.Row | None) -> Approval | None:
        if row is None:
            return None
        return Approval(row["approval_id"], row["name"], row["action"], row["from_version"],
                        row["to_version"], row["commit"], tuple(json.loads(row["from_permissions_json"])),
                        tuple(json.loads(row["to_permissions_json"])), row["action_hash"], row["status"],
                        row["approver"], row["created_at"], row["resolved_at"])

    def get_skill(self, name: str) -> SkillState | None:
        with self._lock:
            return self._state(self._db.execute("SELECT * FROM skill_states WHERE name=?", (name,)).fetchone())

    def list_skills(self) -> list[SkillState]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM skill_states ORDER BY name").fetchall()
            return [self._state(row) for row in rows if row is not None]

    def stage_version(self, version: SkillVersion) -> None:
        with self._lock, self._db:
            existing = self._db.execute('SELECT "commit" FROM skill_versions WHERE name=? AND version=?',
                                        (version.name, version.version)).fetchone()
            if existing is not None:
                if existing["commit"] != version.commit:
                    raise SkillConflictError("the same skill version cannot point to different content")
                return
            self._db.execute(
                "INSERT INTO skill_versions VALUES (?,?,?,?,?,?,?,?)",
                (version.name, version.version, version.commit, version.path,
                 json.dumps(version.manifest, sort_keys=True), json.dumps(list(version.inventory), sort_keys=True),
                 version.status, version.installed_at),
            )

    def get_version(self, name: str, version: str) -> SkillVersion | None:
        with self._lock:
            return self._version(self._db.execute(
                "SELECT * FROM skill_versions WHERE name=? AND version=?", (name, version)).fetchone())

    def list_versions(self, name: str) -> list[SkillVersion]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM skill_versions WHERE name=? ORDER BY installed_at, version",
                                    (name,)).fetchall()
            return [self._version(row) for row in rows if row is not None]

    def activate(self, name: str, version: str, *, enabled: bool = True) -> SkillState:
        with self._lock, self._db:
            target = self._db.execute("SELECT * FROM skill_versions WHERE name=? AND version=?",
                                      (name, version)).fetchone()
            if target is None:
                raise SkillConflictError("target skill version is not installed")
            manifest = json.loads(target["manifest_json"])
            now = utc_now()
            current = self._db.execute("SELECT installed_at, enabled FROM skill_states WHERE name=?", (name,)).fetchone()
            self._db.execute("UPDATE skill_versions SET status='inactive' WHERE name=?", (name,))
            self._db.execute("UPDATE skill_versions SET status='active' WHERE name=? AND version=?", (name, version))
            if current is None:
                self._db.execute(
                    "INSERT INTO skill_states VALUES (?,?,?,?,?,?,?)",
                    (name, manifest["description"], version, json.dumps(manifest["permissions"]), int(enabled), now, now),
                )
            else:
                self._db.execute(
                    "UPDATE skill_states SET description=?, current_version=?, permissions_json=?, updated_at=? WHERE name=?",
                    (manifest["description"], version, json.dumps(manifest["permissions"]), now, name),
                )
            state = self._state(self._db.execute("SELECT * FROM skill_states WHERE name=?", (name,)).fetchone())
            assert state is not None
            return state

    def set_enabled(self, name: str, enabled: bool) -> SkillState:
        with self._lock, self._db:
            cursor = self._db.execute("UPDATE skill_states SET enabled=?, updated_at=? WHERE name=?",
                                      (int(enabled), utc_now(), name))
            if cursor.rowcount != 1:
                raise SkillConflictError("skill is not installed")
            state = self.get_skill(name)
            assert state is not None
            return state

    def delete_skill(self, name: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM skill_versions WHERE name=?", (name,))
            self._db.execute("DELETE FROM skill_states WHERE name=?", (name,))

    def create_approval(self, approval: Approval) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO skill_approvals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (approval.approval_id, approval.name, approval.action, approval.from_version,
                 approval.to_version, approval.commit, json.dumps(list(approval.from_permissions)),
                 json.dumps(list(approval.to_permissions)), approval.action_hash, approval.status,
                 approval.approver, approval.created_at, approval.resolved_at),
            )

    def get_approval(self, approval_id: str) -> Approval | None:
        with self._lock:
            return self._approval(self._db.execute("SELECT * FROM skill_approvals WHERE approval_id=?",
                                                   (approval_id,)).fetchone())

    def resolve_approval(self, approval_id: str, status: str, approver: str) -> Approval:
        with self._lock, self._db:
            cursor = self._db.execute(
                "UPDATE skill_approvals SET status=?, approver=?, resolved_at=? WHERE approval_id=? AND status='pending'",
                (status, approver, utc_now(), approval_id),
            )
            if cursor.rowcount != 1:
                raise SkillConflictError("approval is not pending")
            approval = self.get_approval(approval_id)
            assert approval is not None
            return approval

    def audit(self, action: str, name: str, detail: dict[str, Any]) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO skill_audit(action,name,detail_json,created_at) VALUES (?,?,?,?)",
                             (action, name, json.dumps(detail, sort_keys=True), utc_now()))
