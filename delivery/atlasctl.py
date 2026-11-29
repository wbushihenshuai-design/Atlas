#!/usr/bin/env python3
"""Non-production install, backup, migration and rollback for atlas.

The CLI never uses sudo and never edits the source checkout. Mutating commands
require --non-production and a deployment marker created by this tool.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

FORMAT_VERSION = 1
SCHEMA_VERSION = 1
MIGRATION_ID = "20261120000000_m1_delivery_baseline"
MIGRATION_CHECKSUM = hashlib.sha256(
    b"explicit M1 shape; additive summary/compaction/reasoning columns; schema_migrations; user_version=1"
).hexdigest()
MARKER_NAME = ".atlas-non-production.json"
STATE_NAME = ".atlas-state.json"
RUNTIME_FILES = (
    "app.py",
    "store.py",
    "tools.py",
    "ui.html",
    "config.example.json",
    "pyproject.toml",
    "requirements/m1.lock",
)
RUNTIME_DIRS = ("services", "contracts", "migrations")
RELEASE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
BACKUP_ID_RE = re.compile(r"^b-[0-9TZ.-]+-[a-f0-9]{8}$")
NAME_RE = re.compile(r"[-_.a-zA-Z0-9]+")


class DeliveryError(RuntimeError):
    """A safe, expected operation failure."""


class TransitionError(DeliveryError):
    def __init__(self, message: str, recovery: dict):
        super().__init__(message)
        self.recovery = recovery


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def atomic_json(path: Path, payload: dict) -> None:
    atomic_bytes(path, (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def atomic_bytes(path: Path, content: bytes, private: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.tmp-{uuid.uuid4().hex}"
    try:
        with temporary.open("xb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if private:
            os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DeliveryError(f"cannot read JSON {path.name}: {exc}") from exc
    if not isinstance(value, dict):
        raise DeliveryError(f"JSON object required: {path.name}")
    return value


def validate_release_id(value: str) -> str:
    if not RELEASE_ID_RE.fullmatch(value) or value in {".", ".."}:
        raise DeliveryError("release id must match [a-z0-9][a-z0-9._-]{0,63}")
    return value


def validate_lockfile(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise DeliveryError("pinned lockfile is missing: requirements/m1.lock")
    packages: dict[str, str] = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9_.+!-]+)", line)
        if not match:
            raise DeliveryError(f"lockfile line {number} is not a plain pinned name==version requirement")
        name, version = match.groups()
        key = canonical_name(name)
        if key in packages:
            raise DeliveryError(f"duplicate lockfile package: {name}")
        packages[key] = version
    if not packages:
        raise DeliveryError("lockfile must contain at least one pinned package")
    return packages


def validate_config(config: dict) -> dict:
    base_url = config.get("base_url")
    model = config.get("model")
    api_key = config.get("api_key", "")
    if not isinstance(base_url, str) or not base_url.strip():
        raise DeliveryError("config base_url must be a non-empty string")
    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise DeliveryError("config base_url must be an http(s) URL without embedded credentials")
    if not isinstance(model, str) or not model.strip():
        raise DeliveryError("config model must be a non-empty string")
    if not isinstance(api_key, str):
        raise DeliveryError("config api_key must be a string")
    if not isinstance(config.get("mock", not api_key), bool):
        raise DeliveryError("config mock must be boolean")
    if not api_key and not config.get("mock", False):
        raise DeliveryError("an empty api_key is allowed only with mock=true")
    host = config.get("bind_host", "127.0.0.1")
    try:
        if not ipaddress.ip_address(host).is_loopback:
            raise ValueError
    except ValueError as exc:
        raise DeliveryError("bind_host must be a literal loopback address (127.0.0.1 or ::1)") from exc
    port = config.get("port", 8100)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise DeliveryError("config port must be an integer in 1..65535")
    for key in ("context_window", "reserved_output", "headroom"):
        value = config.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
            raise DeliveryError(f"config {key} must be a positive integer")
    return config


def default_config() -> dict:
    return {
        "base_url": "http://127.0.0.1:9/v1",
        "model": "synthetic-mock",
        "api_key": "",
        "mock": True,
        "bind_host": "127.0.0.1",
        "port": 8100,
    }


def _connect_readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise DeliveryError("SQLite database does not exist")
    uri = path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def schema_version(path: Path) -> int:
    with closing(_connect_readonly(path)) as connection:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def check_m1_shape(connection: sqlite3.Connection, target: bool = False) -> None:
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required = {"sessions", "messages", "memories", "memories_fts", "meta"}
    missing = required - tables
    if missing:
        raise DeliveryError(f"not an M1 database; missing tables: {', '.join(sorted(missing))}")
    required_columns = {
        "sessions": {"id", "title", "created_at", "updated_at"},
        "messages": {"id", "session_id", "role", "content", "created_at"},
        "memories": {"id", "session_id", "kind", "text", "created_at"},
    }
    if target:
        required_columns["sessions"].update({"summary", "compacted_upto"})
        required_columns["messages"].add("reasoning_content")
        required.add("schema_migrations")
    for table, columns in required_columns.items():
        missing_columns = columns - _columns(connection, table)
        if missing_columns:
            raise DeliveryError(f"unexpected {table} shape; missing: {', '.join(sorted(missing_columns))}")
    if target and "schema_migrations" not in tables:
        raise DeliveryError("schema_migrations is missing at schema version 1")


def logical_snapshot(path: Path) -> dict:
    """A stable business-data digest, independent of additive delivery metadata."""
    projections = {
        "sessions": (
            "id", "title", "created_at", "updated_at", "summary", "compacted_upto",
        ),
        "messages": (
            "id", "session_id", "role", "content", "tool_calls", "tool_call_id", "name",
            "reasoning_content", "created_at",
        ),
        "memories": ("id", "session_id", "kind", "text", "created_at"),
    }
    snapshot: dict[str, object] = {"tables": {}, "counts": {}, "watermarks": {}}
    with closing(_connect_readonly(path)) as connection:
        for table, columns in projections.items():
            rows = connection.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
            normalized = [{column: row[column] if column in row.keys() else None for column in columns} for row in rows]
            snapshot["tables"][table] = normalized
            snapshot["counts"][table] = len(normalized)
        snapshot["watermarks"] = {
            row["id"]: row["compacted_upto"] or 0
            for row in connection.execute("SELECT id,compacted_upto FROM sessions ORDER BY id")
        }
        fts_count = connection.execute("SELECT count(*) FROM memories_fts").fetchone()[0]
        snapshot["counts"]["memories_fts"] = fts_count
    encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    snapshot["logical_sha256"] = hashlib.sha256(encoded).hexdigest()
    return snapshot


def verify_database(path: Path, expected_version: int | None = SCHEMA_VERSION) -> dict:
    with closing(_connect_readonly(path)) as connection:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if expected_version is not None and version != expected_version:
            raise DeliveryError(f"schema version {version} does not match expected {expected_version}")
        check_m1_shape(connection, target=version >= 1)
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise DeliveryError(f"SQLite integrity_check failed: {integrity}")
        foreign_keys = [tuple(row) for row in connection.execute("PRAGMA foreign_key_check")]
        if foreign_keys:
            raise DeliveryError("SQLite foreign_key_check returned violations")
        migrations = []
        if version >= 1:
            migrations = [dict(row) for row in connection.execute(
                "SELECT version,migration_id,applied_at,checksum FROM schema_migrations ORDER BY version"
            )]
            if [row["version"] for row in migrations] != [1]:
                raise DeliveryError("unsupported or incomplete schema_migrations history")
    snapshot = logical_snapshot(path)
    return {
        "schema_version": version,
        "integrity_check": integrity,
        "foreign_key_violations": 0,
        "counts": snapshot["counts"],
        "logical_sha256": snapshot["logical_sha256"],
        "watermarks": snapshot["watermarks"],
        "migrations": migrations,
        "sha256": sha256_file(path),
    }


def initialize_m1(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    statements = [
        """CREATE TABLE sessions (
          id TEXT PRIMARY KEY, title TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
          summary TEXT DEFAULT NULL, compacted_upto INTEGER DEFAULT 0
        )""",
        """CREATE TABLE messages (
          id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL,
          content TEXT NOT NULL, tool_calls TEXT, tool_call_id TEXT, name TEXT,
          reasoning_content TEXT, created_at REAL NOT NULL
        )""",
        "CREATE INDEX idx_msg_session ON messages(session_id, id)",
        """CREATE TABLE memories (
          id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, kind TEXT NOT NULL,
          text TEXT NOT NULL, created_at REAL NOT NULL
        )""",
        "CREATE VIRTUAL TABLE memories_fts USING fts5(text, content='memories', content_rowid='id')",
        "CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)",
        "PRAGMA user_version=0",
    ]
    with closing(sqlite3.connect(path)) as connection:
        for statement in statements:
            connection.execute(statement)
        connection.commit()
    os.chmod(path, 0o600)


def migrate_database(path: Path) -> dict:
    """Apply the explicit, additive M1 baseline exactly once in one transaction."""
    with closing(sqlite3.connect(path, timeout=30)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version == SCHEMA_VERSION:
            return {"changed": False, "from_version": 1, "to_version": 1}
        if version != 0:
            raise DeliveryError(f"refusing to migrate unknown newer schema version {version}")
        check_m1_shape(connection)
        with connection:
            session_columns = _columns(connection, "sessions")
            if "summary" not in session_columns:
                connection.execute("ALTER TABLE sessions ADD COLUMN summary TEXT")
            if "compacted_upto" not in session_columns:
                connection.execute("ALTER TABLE sessions ADD COLUMN compacted_upto INTEGER DEFAULT 0")
            if "reasoning_content" not in _columns(connection, "messages"):
                connection.execute("ALTER TABLE messages ADD COLUMN reasoning_content TEXT")
            connection.execute("""CREATE TABLE schema_migrations (
              version INTEGER PRIMARY KEY,
              migration_id TEXT NOT NULL UNIQUE,
              applied_at TEXT NOT NULL,
              checksum TEXT NOT NULL
            )""")
            connection.execute(
                "INSERT INTO schema_migrations(version,migration_id,applied_at,checksum) VALUES(?,?,?,?)",
                (1, MIGRATION_ID, utc_now(), MIGRATION_CHECKSUM),
            )
            connection.execute("PRAGMA user_version=1")
    result = verify_database(path)
    return {"changed": True, "from_version": 0, "to_version": 1, "verification": result}


def create_m1_backup(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise DeliveryError(f"backup destination already exists: {destination.name}")
    with closing(_connect_readonly(source)) as input_db, closing(sqlite3.connect(destination)) as output_db:
        input_db.backup(output_db)
        output_db.commit()
    os.chmod(destination, 0o600)
    verify_database(destination, expected_version=None)


DEPENDENCY_CHECK = r"""
import importlib.metadata as metadata
import json,re,sys
from pathlib import Path
packages={}
for raw in Path(sys.argv[1]).read_text(encoding='utf-8').splitlines():
    line=raw.strip()
    if not line or line.startswith('#'): continue
    name,version=line.split('==',1)
    key=re.sub(r'[-_.]+','-',name).lower()
    try: actual=metadata.version(name)
    except metadata.PackageNotFoundError: actual=None
    packages[key]={'expected':version,'actual':actual}
problems={name:value for name,value in packages.items() if value['expected']!=value['actual']}
print(json.dumps({'ok':not problems,'packages':packages,'problems':problems},sort_keys=True))
sys.exit(1 if problems else 0)
"""


class DeliveryManager:
    def __init__(self, root: Path, source: Path, acknowledged_non_production: bool = False):
        self.root = Path(root).expanduser().resolve()
        self.source = Path(source).expanduser().resolve()
        self.acknowledged_non_production = acknowledged_non_production
        self.marker_path = self.root / MARKER_NAME
        self.state_path = self.root / STATE_NAME

    def _guard(self, create: bool = False, mutation: bool = True) -> None:
        if mutation and not self.acknowledged_non_production:
            raise DeliveryError("mutating commands require --non-production")
        anchor = Path(self.root.anchor)
        forbidden = {anchor, Path.home().resolve(), self.source, Path(__file__).resolve().parents[1]}
        if self.root in forbidden or self.root in self.source.parents:
            raise DeliveryError(f"unsafe deployment root: {self.root}")
        if self.root.is_relative_to(self.source) or self.source.is_relative_to(self.root):
            raise DeliveryError("deployment root and source checkout must be disjoint")
        if os.name == "nt" and self.root.drive.startswith("\\\\"):
            raise DeliveryError("UNC deployment roots are not supported by this non-production tool")
        if create:
            if self.root.exists() and any(self.root.iterdir()) and not self.marker_path.exists():
                raise DeliveryError("refusing to initialize a non-empty directory without a deployment marker")
            self.root.mkdir(parents=True, exist_ok=True)
            os.chmod(self.root, 0o700)
            if not self.marker_path.exists():
                atomic_json(self.marker_path, {
                    "format_version": FORMAT_VERSION,
                    "non_production": True,
                    "deployment_id": f"np_{uuid.uuid4().hex}",
                    "created_at": utc_now(),
                })
        marker = read_json(self.marker_path)
        if marker.get("non_production") is not True or not str(marker.get("deployment_id", "")).startswith("np_"):
            raise DeliveryError("valid non-production deployment marker required")
        for name in ("data", "backups", "workspace", "releases", "venvs", ".work"):
            path = self.root / name
            path.mkdir(parents=True, exist_ok=True)
            os.chmod(path, 0o700)

    def _state(self) -> dict:
        state = read_json(self.state_path)
        marker = read_json(self.marker_path)
        if state.get("deployment_id") != marker.get("deployment_id"):
            raise DeliveryError("state and deployment marker do not match")
        return state

    def _initial_state(self) -> dict:
        return {
            "format_version": FORMAT_VERSION,
            "deployment_id": read_json(self.marker_path)["deployment_id"],
            "installed": False,
            "status": "new",
            "active_release": None,
            "previous_release": None,
            "history": [],
        }

    def _save_state(self, state: dict) -> None:
        atomic_json(self.state_path, state)

    def _validate_source(self) -> None:
        missing = [name for name in RUNTIME_FILES if not (self.source / name).is_file()]
        if missing:
            raise DeliveryError(f"source is not an atlas release: missing {', '.join(missing)}")
        validate_lockfile(self.source / "requirements" / "m1.lock")

    def _release_dir(self, release_id: str) -> Path:
        validate_release_id(release_id)
        path = (self.root / "releases" / release_id).resolve()
        if path.parent != (self.root / "releases").resolve():
            raise DeliveryError("release path escapes deployment root")
        return path

    def _copy_release(self, release_id: str, sign_key=None) -> dict:
        destination = self._release_dir(release_id)
        if destination.exists():
            raise DeliveryError(f"release already exists: {release_id}")
        staging = self.root / ".work" / f"release-{uuid.uuid4().hex}"
        staging.mkdir(parents=True)
        files: dict[str, str] = {}
        try:
            for relative in RUNTIME_FILES:
                source_file = self.source / relative
                target_file = staging / relative
                target_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source_file, target_file)
                files[relative] = sha256_file(target_file)
            for directory in RUNTIME_DIRS:
                source_dir = self.source / directory
                if not source_dir.is_dir():
                    continue
                shutil.copytree(
                    source_dir,
                    staging / directory,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".pytest_cache"),
                )
                for file in sorted((staging / directory).rglob("*")):
                    if file.is_file():
                        files[file.relative_to(staging).as_posix()] = sha256_file(file)
            lock_hash = files["requirements/m1.lock"]
            manifest = {
                "format_version": FORMAT_VERSION,
                "release_id": release_id,
                "created_at": utc_now(),
                "files": files,
                "lock_sha256": lock_hash,
                "schema_version": SCHEMA_VERSION,
            }
            atomic_json(staging / "release.json", manifest)
            if sign_key is not None:
                # P17: sign the manifest at build (lazy import — signing imports atlasctl).
                from signing import sign_manifest
                atomic_bytes(staging / "release.json.sig", sign_manifest(manifest, sign_key))
            os.replace(staging, destination)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
        return manifest

    def _run(self, argv: list[str], env: dict[str, str], cwd: Path | None = None) -> subprocess.CompletedProcess:
        try:
            result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, check=False)
        except OSError as exc:
            raise DeliveryError(f"cannot execute {Path(argv[0]).name}: {exc}") from exc
        if result.returncode:
            details = (result.stderr or result.stdout or "")[-4000:]
            raise DeliveryError(f"dependency command failed ({Path(argv[0]).name}, exit {result.returncode}): {details}")
        return result

    def _environment_python(self, path: Path) -> Path:
        return path / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

    def _prepare_environment(self, release_dir: Path, package_manager: str = "auto") -> dict:
        lock = release_dir / "requirements" / "m1.lock"
        validate_lockfile(lock)
        lock_hash = sha256_file(lock)
        key = lock_hash[:16]
        final_dir = self.root / "venvs" / key
        python = self._environment_python(final_dir)
        env = os.environ.copy()
        env.update({
            "PYTHONDONTWRITEBYTECODE": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PIP_NO_INPUT": "1",
            "PIP_REQUIRE_VIRTUALENV": "true",
            "PIP_CACHE_DIR": str(self.root / ".work" / "pip-cache"),
            "UV_CACHE_DIR": str(self.root / ".work" / "uv-cache"),
            "UV_NO_CONFIG": "1",
        })
        if python.is_file():
            selected = "existing"
        else:
            staging = self.root / ".work" / f"venv-{uuid.uuid4().hex}"
            has_ensurepip = importlib.util.find_spec("ensurepip") is not None
            uv = shutil.which("uv")
            selected = package_manager
            if selected == "auto":
                selected = "pip" if has_ensurepip else "uv"
            if selected == "pip":
                if not has_ensurepip:
                    raise DeliveryError("Python ensurepip is unavailable; install python3-venv or select --package-manager uv")
                self._run([sys.executable, "-m", "venv", str(staging)], env)
            elif selected == "uv":
                if not uv:
                    raise DeliveryError("uv was requested but was not found on PATH")
                self._run([uv, "venv", "--python", sys.executable, str(staging)], env)
            else:
                raise DeliveryError("package manager must be auto, pip or uv")
            staged_python = self._environment_python(staging)
            if selected == "uv":
                self._run([uv, "pip", "install", "--python", str(staged_python), "--requirement", str(lock)], env)
            else:
                self._run([
                    str(staged_python), "-m", "pip", "--disable-pip-version-check", "install",
                    "--no-input", "--require-virtualenv", "--requirement", str(lock),
                ], env)
            os.replace(staging, final_dir)
            python = self._environment_python(final_dir)
        check = self._run([str(python), "-I", "-c", DEPENDENCY_CHECK, str(lock)], env)
        report = json.loads(check.stdout.strip().splitlines()[-1])
        self._run([str(python), "-I", "-m", "pip", "--disable-pip-version-check", "check"], env)
        return {
            "lock_sha256": lock_hash,
            "environment_id": key,
            "python": str(python),
            "package_manager": selected,
            "reused": selected == "existing",
            "dependency_report": report,
        }

    def _load_config(self) -> dict:
        path = self.root / "config.json"
        if os.name == "posix" and path.exists() and path.stat().st_mode & 0o077:
            raise DeliveryError("config.json must have mode 0600 (no group/other permissions)")
        return validate_config(read_json(path))

    def _write_config(self, config_path: Path | None) -> None:
        target = self.root / "config.json"
        if config_path is None:
            if not target.exists():
                atomic_json(target, default_config())
        else:
            source = Path(config_path).expanduser().resolve()
            if os.name == "posix" and source.stat().st_mode & 0o077:
                raise DeliveryError("source config must have mode 0600 before it is read")
            config = validate_config(read_json(source))
            atomic_bytes(target, (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        self._load_config()

    def backup(self) -> dict:
        self._guard(mutation=True)
        state = self._state()
        database = self.root / "data" / "atlas.db"
        if not database.is_file():
            raise DeliveryError("cannot back up: active database is missing")
        backup_id = "b-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ") + "-" + uuid.uuid4().hex[:8]
        staging = self.root / "backups" / f".tmp-{uuid.uuid4().hex}"
        final = self.root / "backups" / backup_id
        staging.mkdir(parents=True)
        try:
            backup_db = staging / "atlas.db"
            create_m1_backup(database, backup_db)
            verification = verify_database(backup_db, expected_version=None)
            manifest = {
                "format_version": FORMAT_VERSION,
                "backup_id": backup_id,
                "created_at": utc_now(),
                "deployment_id": state["deployment_id"],
                "release_id": state.get("active_release"),
                "database_sha256": verification["sha256"],
                "schema_version": verification["schema_version"],
                "counts": verification["counts"],
                "logical_sha256": verification["logical_sha256"],
                "watermarks": verification["watermarks"],
                "integrity_check": verification["integrity_check"],
            }
            atomic_json(staging / "manifest.json", manifest)
            atomic_bytes(staging / "SHA256SUMS.txt", f"{verification['sha256']}  atlas.db\n".encode("ascii"))
            os.replace(staging, final)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
        return {"id": backup_id, "path": final, "manifest": manifest}

    def _load_backup(self, backup_id: str) -> tuple[Path, dict, dict]:
        if not BACKUP_ID_RE.fullmatch(backup_id):
            raise DeliveryError("invalid backup id")
        directory = (self.root / "backups" / backup_id).resolve()
        if directory.parent != (self.root / "backups").resolve() or not directory.is_dir():
            raise DeliveryError("backup does not exist or escapes deployment root")
        manifest = read_json(directory / "manifest.json")
        state = self._state()
        if manifest.get("deployment_id") != state["deployment_id"]:
            raise DeliveryError("backup belongs to a different deployment")
        database = directory / "atlas.db"
        if sha256_file(database) != manifest.get("database_sha256"):
            raise DeliveryError("backup SHA-256 mismatch; refusing to restore")
        verification = verify_database(database, expected_version=None)
        if verification["logical_sha256"] != manifest.get("logical_sha256"):
            raise DeliveryError("backup business-data reconciliation mismatch")
        return directory, manifest, verification

    def _restore_backup(self, backup_id: str) -> dict:
        _, manifest, _ = self._load_backup(backup_id)
        source = self.root / "backups" / backup_id / "atlas.db"
        target = self.root / "data" / "atlas.db"
        temporary = self.root / "data" / f".restore-{uuid.uuid4().hex}.db"
        shutil.copyfile(source, temporary)
        os.chmod(temporary, 0o600)
        verify_database(temporary, expected_version=None)
        os.replace(temporary, target)
        result = verify_database(target, expected_version=None)
        if result["sha256"] != manifest["database_sha256"]:
            raise DeliveryError("restored database hash differs from the verified backup")
        return result

    def install(self, release_id: str, config_path: Path | None = None, package_manager: str = "auto",
                *, sign_key=None, verify_key=None) -> dict:
        self._guard(create=True)
        self._validate_source()
        validate_release_id(release_id)
        if self.state_path.exists():
            state = self._state()
            if state.get("installed"):
                raise DeliveryError("deployment is already installed; use upgrade")
        else:
            state = self._initial_state()
            self._save_state(state)
        self._write_config(config_path)
        return self._transition(release_id, package_manager, None, "install",
                                sign_key=sign_key, verify_key=verify_key)

    def upgrade(self, release_id: str, package_manager: str = "auto", fault: str | None = None,
                *, sign_key=None, verify_key=None) -> dict:
        self._guard()
        self._validate_source()
        state = self._state()
        if not state.get("installed") or not state.get("active_release"):
            raise DeliveryError("an installed active release is required before upgrade")
        if fault:
            test_root = Path(tempfile.gettempdir()).resolve()
            if os.environ.get("ATLAS_DELIVERY_TEST_MODE") != "1" or not self.root.is_relative_to(test_root):
                raise DeliveryError("fault injection requires ATLAS_DELIVERY_TEST_MODE=1 and a deployment under the system temp directory")
            if fault not in {"after_backup", "after_cutover"}:
                raise DeliveryError("supported fault injection points: after_backup, after_cutover")
        self._load_config()
        return self._transition(release_id, package_manager, fault, "upgrade",
                                sign_key=sign_key, verify_key=verify_key)

    def _transition(self, release_id: str, package_manager: str, fault: str | None, operation: str,
                    *, sign_key=None, verify_key=None) -> dict:
        previous_state = self._state()
        previous_state.setdefault("history", [])
        backup: dict | None = None
        cutover = False
        try:
            if (self.root / "data" / "atlas.db").exists():
                backup = self.backup()
            if fault == "after_backup":
                raise DeliveryError("injected failure after automatic backup")
            release = self._copy_release(release_id, sign_key=sign_key)
            release_dir = self._release_dir(release_id)
            if verify_key is not None:
                # P17: verify the detached signature + every file hash BEFORE applying.
                from signing import verify_release
                verify_release(release_dir, verify_key)
            environment = self._prepare_environment(release_dir, package_manager)
            candidate = self.root / ".work" / f"candidate-{uuid.uuid4().hex}.db"
            if backup:
                shutil.copyfile(backup["path"] / "atlas.db", candidate)
                before = backup["manifest"]
            else:
                initialize_m1(candidate)
                before = None
            migration = migrate_database(candidate)
            verification = verify_database(candidate)
            if before and verification["logical_sha256"] != before["logical_sha256"]:
                raise DeliveryError("post-migration business-data digest changed")
            in_progress = dict(previous_state)
            in_progress["status"] = f"{operation}_in_progress"
            in_progress["last_backup"] = backup["id"] if backup else None
            self._save_state(in_progress)
            temporary = self.root / "data" / f".cutover-{uuid.uuid4().hex}.db"
            shutil.copyfile(candidate, temporary)
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.root / "data" / "atlas.db")
            cutover = True
            new_state = dict(previous_state)
            new_state.update({
                "installed": True,
                "status": "ready",
                "active_release": release_id,
                "previous_release": previous_state.get("active_release"),
                "schema_version": SCHEMA_VERSION,
                "last_backup": backup["id"] if backup else None,
                "environment_id": environment["environment_id"],
                "updated_at": utc_now(),
            })
            history = list(previous_state.get("history", []))
            history.append({
                "operation": operation,
                "release_id": release_id,
                "backup_id": backup["id"] if backup else None,
                "migration": {"changed": migration["changed"], "from": migration["from_version"], "to": migration["to_version"]},
                "time": utc_now(),
            })
            new_state["history"] = history[-50:]
            new_state.pop("recovery", None)
            self._save_state(new_state)
            if fault == "after_cutover":
                raise DeliveryError("injected failure after database/release cutover")
            candidate.unlink(missing_ok=True)
            return {
                "ok": True,
                "operation": operation,
                "release_id": release_id,
                "backup": self._public_backup(backup),
                "migration": migration,
                "verification": verification,
                "environment": {key: value for key, value in environment.items() if key != "python"},
                "config": {"mock": self._load_config().get("mock", False), "bind_host": self._load_config().get("bind_host", "127.0.0.1")},
            }
        except Exception as exc:
            recovery = {
                "status": "not_started",
                "cutover": cutover,
                "backup_id": backup["id"] if backup else None,
                "error_type": type(exc).__name__,
                "error": str(exc),
            }
            try:
                if backup and cutover:
                    restored = self._restore_backup(backup["id"])
                    recovery["database_sha256"] = restored["sha256"]
                rolled_state = dict(previous_state)
                rolled_state["status"] = "ready" if previous_state.get("installed") else "install_failed"
                rolled_state["recovery"] = recovery
                self._save_state(rolled_state)
                recovery["status"] = "rolled_back" if cutover and backup else "aborted_before_cutover"
                recovery["active_release"] = rolled_state.get("active_release")
                rolled_state["recovery"] = recovery
                self._save_state(rolled_state)
            except Exception as recovery_exc:
                recovery["status"] = "manual_recovery_required"
                recovery["recovery_error"] = str(recovery_exc)
                emergency = dict(previous_state)
                emergency["status"] = "recovery_required"
                emergency["recovery"] = recovery
                self._save_state(emergency)
            if isinstance(exc, DeliveryError):
                raise TransitionError(str(exc), recovery) from exc
            raise TransitionError(f"unexpected {type(exc).__name__}: {exc}", recovery) from exc

    @staticmethod
    def _public_backup(backup: dict | None) -> dict | None:
        if not backup:
            return None
        return {"id": backup["id"], "manifest": backup["manifest"]}

    def migrate(self) -> dict:
        self._guard()
        state = self._state()
        if not state.get("installed"):
            raise DeliveryError("migrate requires an installed deployment")
        database = self.root / "data" / "atlas.db"
        before_hash = sha256_file(database)
        if schema_version(database) == SCHEMA_VERSION:
            verification = verify_database(database)
            return {"ok": True, "changed": False, "sha256_unchanged": before_hash == verification["sha256"], "verification": verification}
        backup = self.backup()
        try:
            candidate = self.root / ".work" / f"migrate-{uuid.uuid4().hex}.db"
            shutil.copyfile(backup["path"] / "atlas.db", candidate)
            result = migrate_database(candidate)
            verification = verify_database(candidate)
            if verification["logical_sha256"] != backup["manifest"]["logical_sha256"]:
                raise DeliveryError("migration changed business-data digest")
            temporary = self.root / "data" / f".migrate-{uuid.uuid4().hex}.db"
            shutil.copyfile(candidate, temporary)
            os.replace(temporary, database)
            candidate.unlink(missing_ok=True)
            state["schema_version"] = SCHEMA_VERSION
            state["last_backup"] = backup["id"]
            self._save_state(state)
            return {"ok": True, **result, "backup": self._public_backup(backup)}
        except Exception as exc:
            self._restore_backup(backup["id"])
            if isinstance(exc, DeliveryError):
                raise
            raise DeliveryError(f"migration failed and backup was restored: {exc}") from exc

    def rollback(self, backup_id: str) -> dict:
        self._guard()
        previous_state = self._state()
        if not previous_state.get("installed"):
            raise DeliveryError("rollback requires an installed deployment")
        _, manifest, _ = self._load_backup(backup_id)
        release_id = manifest.get("release_id")
        if not release_id or not self._release_dir(release_id).is_dir():
            raise DeliveryError("backup's release is not present; refusing code/schema mismatched rollback")
        safety = self.backup()
        try:
            restored = self._restore_backup(backup_id)
            state = dict(previous_state)
            state.update({
                "installed": True,
                "status": "ready",
                "active_release": release_id,
                "previous_release": previous_state.get("active_release"),
                "schema_version": restored["schema_version"],
                "last_backup": safety["id"],
                "updated_at": utc_now(),
            })
            self._save_state(state)
            return {
                "ok": True,
                "restored_backup": backup_id,
                "safety_backup": self._public_backup(safety),
                "active_release": release_id,
                "verification": restored,
                "hash_matches_backup": restored["sha256"] == manifest["database_sha256"],
            }
        except Exception:
            self._restore_backup(safety["id"])
            self._save_state(previous_state)
            raise

    def status(self) -> dict:
        self._guard(mutation=False)
        state = self._state()
        database = self.root / "data" / "atlas.db"
        verification = verify_database(database, expected_version=None) if database.is_file() else None
        backups = []
        for manifest_path in sorted((self.root / "backups").glob("b-*/manifest.json")):
            manifest = read_json(manifest_path)
            backups.append({"id": manifest["backup_id"], "release_id": manifest.get("release_id"), "schema_version": manifest["schema_version"]})
        return {
            "ok": state.get("status") == "ready",
            "deployment_id": state["deployment_id"],
            "installed": state.get("installed", False),
            "status": state.get("status"),
            "active_release": state.get("active_release"),
            "previous_release": state.get("previous_release"),
            "environment_id": state.get("environment_id"),
            "database": verification,
            "backups": backups,
            "recovery": state.get("recovery"),
        }

    def uninstall(self) -> dict:
        self._guard()
        state = self._state()
        preserved = {}
        for relative in ("data/atlas.db", "config.json", "workspace"):
            path = self.root / relative
            if path.is_file():
                preserved[relative] = sha256_file(path)
            elif path.is_dir():
                preserved[relative] = sorted(item.relative_to(path).as_posix() for item in path.rglob("*") if item.is_file())
        for name in ("releases", "venvs", ".work"):
            target = (self.root / name).resolve()
            if target.parent != self.root or target.name != name:
                raise DeliveryError("unsafe uninstall target")
            if target.exists():
                shutil.rmtree(target)
            target.mkdir(parents=True, exist_ok=True)
        state.update({"installed": False, "status": "uninstalled", "active_release": None, "previous_release": None, "environment_id": None})
        self._save_state(state)
        return {"ok": True, "status": "uninstalled", "preserved": preserved, "backups_preserved": bool(list((self.root / "backups").glob("b-*")))}

    def purge(self, confirm_root: str, confirm_deployment_id: str) -> dict:
        self._guard()
        state = self._state()
        if Path(confirm_root).expanduser().resolve() != self.root:
            raise DeliveryError("purge confirmation root does not exactly match the resolved deployment root")
        if confirm_deployment_id != state["deployment_id"]:
            raise DeliveryError("purge confirmation deployment id does not match")
        deployment_id = state["deployment_id"]
        resolved = self.root.resolve()
        if resolved in {Path(resolved.anchor), Path.home().resolve()} or not self.marker_path.is_file():
            raise DeliveryError("unsafe purge target")
        shutil.rmtree(resolved)
        return {"ok": True, "purged": True, "deployment_id": deployment_id}

    def run(self, host: str, port: int) -> None:
        self._guard(mutation=False)
        state = self._state()
        if not state.get("installed") or state.get("status") != "ready":
            raise DeliveryError("only a ready installed deployment can be started")
        try:
            if not ipaddress.ip_address(host).is_loopback:
                raise ValueError
        except ValueError as exc:
            raise DeliveryError("the phase-1 launcher only permits literal loopback hosts") from exc
        config = self._load_config()
        release_dir = self._release_dir(state["active_release"])
        environment = self._prepare_environment(release_dir, "auto")
        env = os.environ.copy()
        env.update({
            "ATLAS_DATA": str(self.root / "data"),
            "ATLAS_WORKSPACE": str(self.root / "workspace"),
            "LLM_BASE_URL": config["base_url"],
            "LLM_MODEL": config["model"],
            "LLM_API_KEY": config.get("api_key", ""),
            "LLM_REASONING_EFFORT": config.get("reasoning_effort", ""),
            "LLM_MOCK": "1" if config.get("mock", False) else "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        for source_key, env_key in (("context_window", "ATLAS_CTX"), ("reserved_output", "ATLAS_RESERVED"), ("headroom", "ATLAS_HEADROOM")):
            if source_key in config:
                env[env_key] = str(config[source_key])
        os.chdir(release_dir)
        os.execve(environment["python"], [environment["python"], "-m", "uvicorn", "app:app", "--host", host, "--port", str(port)], env)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="disjoint non-production deployment root")
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1], help="source checkout, read-only")
    parser.add_argument("--non-production", action="store_true", help="acknowledge that this is not a production deployment")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("install", "upgrade"):
        command = sub.add_parser(name)
        command.add_argument("--release-id", required=True)
        command.add_argument("--package-manager", choices=("auto", "pip", "uv"), default="auto")
        if name == "install":
            command.add_argument("--config", type=Path)
        else:
            command.add_argument("--inject-failure", choices=("after_backup", "after_cutover"))
    sub.add_parser("backup")
    sub.add_parser("status")
    sub.add_parser("schema-version")
    sub.add_parser("migrate")
    rollback = sub.add_parser("rollback")
    rollback.add_argument("--backup-id", required=True)
    sub.add_parser("uninstall")
    purge = sub.add_parser("purge")
    purge.add_argument("--confirm-root", required=True)
    purge.add_argument("--confirm-deployment-id", required=True)
    run = sub.add_parser("run")
    run.add_argument("--host", default="127.0.0.1")
    run.add_argument("--port", type=int, default=8100)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    manager = DeliveryManager(args.root, args.source, args.non_production)
    try:
        if args.command == "install":
            result = manager.install(args.release_id, args.config, args.package_manager)
        elif args.command == "upgrade":
            result = manager.upgrade(args.release_id, args.package_manager, args.inject_failure)
        elif args.command == "backup":
            result = {"ok": True, "backup": manager._public_backup(manager.backup())}
        elif args.command == "status":
            result = manager.status()
        elif args.command == "schema-version":
            manager._guard(mutation=False)
            result = {"ok": True, "schema_version": schema_version(manager.root / "data" / "atlas.db")}
        elif args.command == "migrate":
            result = manager.migrate()
        elif args.command == "rollback":
            result = manager.rollback(args.backup_id)
        elif args.command == "uninstall":
            result = manager.uninstall()
        elif args.command == "purge":
            result = manager.purge(args.confirm_root, args.confirm_deployment_id)
        elif args.command == "run":
            manager.run(args.host, args.port)
            return 0
        else:
            raise DeliveryError("unknown command")
        if isinstance(result, dict):
            result.pop("path", None)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0
    except TransitionError as exc:
        print(json.dumps({"ok": False, "error": str(exc), "recovery": exc.recovery}, ensure_ascii=False, indent=2))
        return 20
    except DeliveryError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
