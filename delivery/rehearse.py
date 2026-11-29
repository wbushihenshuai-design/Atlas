#!/usr/bin/env python3
"""Exercise the public delivery CLI using only a temporary root and synthetic M1 data."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import closing
from pathlib import Path

from atlasctl import (
    SCHEMA_VERSION,
    atomic_bytes,
    atomic_json,
    sha256_file,
    verify_database,
)

REPO = Path(__file__).resolve().parents[1]
CLI = Path(__file__).resolve().with_name("atlasctl.py")
EVIDENCE_DIR = REPO / "delivery" / "evidence"


def cli(root: Path, source: Path, command: str, *args: str, expected: int = 0) -> dict:
    argv = [
        sys.executable,
        str(CLI),
        "--root",
        str(root),
        "--source",
        str(source),
        "--non-production",
        command,
        *args,
    ]
    env = os.environ.copy()
    env.update({
        "ATLAS_DELIVERY_TEST_MODE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "UV_NO_PROGRESS": "1",
    })
    completed = subprocess.run(argv, env=env, capture_output=True, text=True, check=False, timeout=900)
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"CLI {command} did not return JSON (exit {completed.returncode}): "
            f"stdout={completed.stdout[-1000:]} stderr={completed.stderr[-1000:]}"
        ) from exc
    if completed.returncode != expected:
        raise AssertionError(f"CLI {command}: expected exit {expected}, got {completed.returncode}: {payload}")
    return payload


def make_synthetic_m1(path: Path) -> None:
    """Current-M1 shape with no schema_migrations and user_version=0."""
    with closing(sqlite3.connect(path)) as db:
        db.executescript(
            """
            CREATE TABLE sessions (
              id TEXT PRIMARY KEY, title TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
              summary TEXT DEFAULT NULL, compacted_upto INTEGER DEFAULT 0
            );
            CREATE TABLE messages (
              id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL,
              content TEXT NOT NULL, tool_calls TEXT, tool_call_id TEXT, name TEXT, created_at REAL NOT NULL
            );
            CREATE INDEX idx_msg_session ON messages(session_id, id);
            CREATE TABLE memories (
              id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, kind TEXT NOT NULL,
              text TEXT NOT NULL, created_at REAL NOT NULL
            );
            CREATE VIRTUAL TABLE memories_fts USING fts5(text, content='memories', content_rowid='id');
            CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
            PRAGMA user_version=0;
            """
        )
        db.executemany(
            "INSERT INTO sessions(id,title,created_at,updated_at,summary,compacted_upto) VALUES(?,?,?,?,?,?)",
            [
                ("s_alpha", "合成会话甲", 1700000000.0, 1700000100.0, "保留旧摘要", 1),
                ("s_beta", "合成会话乙", 1700000200.0, 1700000300.0, None, 0),
            ],
        )
        db.executemany(
            """INSERT INTO messages(id,session_id,role,content,tool_calls,tool_call_id,name,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            [
                (1, "s_alpha", "user", "第一个合成问题", None, None, None, 1700000001.0),
                (2, "s_alpha", "assistant", "第一个合成回答", None, None, None, 1700000002.0),
                (3, "s_alpha", "tool", "合成工具结果", None, "call_synthetic", "read_file", 1700000003.0),
                (4, "s_beta", "user", "第二个合成问题", None, None, None, 1700000201.0),
            ],
        )
        db.executemany(
            "INSERT INTO memories(id,session_id,kind,text,created_at) VALUES(?,?,?,?,?)",
            [
                (1, "s_alpha", "fact", "synthetic-alpha-memory", 1700000004.0),
                (2, None, "preference", "synthetic-global-preference", 1700000005.0),
            ],
        )
        db.executemany("INSERT INTO memories_fts(rowid,text) VALUES(?,?)", [(1, "synthetic-alpha-memory"), (2, "synthetic-global-preference")])
        db.commit()
    os.chmod(path, 0o600)


def smoke(root: Path, source: Path, temporary: Path) -> dict:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    log_path = temporary / "loopback-smoke.log"
    argv = [
        sys.executable,
        str(CLI),
        "--root",
        str(root),
        "--source",
        str(source),
        "--non-production",
        "run",
        "--port",
        str(port),
    ]
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(argv, cwd=temporary, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 60
            last_error = None
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise AssertionError(f"launcher exited early ({process.returncode}): {log_path.read_text(encoding='utf-8')[-2000:]}")
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=2) as response:
                        payload = json.load(response)
                    if response.status == 200:
                        return {
                            "http_status": response.status,
                            "service": payload["service"],
                            "version": payload["version"],
                            "mock": payload["mock"],
                            "tools": payload["tools"],
                            "counts": {key: payload[key] for key in ("sessions", "messages", "memories")},
                            "bind": "127.0.0.1",
                        }
                except Exception as exc:  # poll while uvicorn starts
                    last_error = exc
                    time.sleep(0.25)
            raise AssertionError(f"loopback smoke timed out: {last_error}")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)


def selected_install(payload: dict) -> dict:
    return {
        "release_id": payload["release_id"],
        "schema_version": payload["verification"]["schema_version"],
        "migration_changed": payload["migration"]["changed"],
        "counts": payload["verification"]["counts"],
        "lock_sha256": payload["environment"]["lock_sha256"],
        "package_manager": payload["environment"]["package_manager"],
        "dependency_versions_match": payload["environment"]["dependency_report"]["ok"],
        "bind_host": payload["config"]["bind_host"],
        "mock": payload["config"]["mock"],
    }


def run(output: Path) -> dict:
    output = output.resolve()
    if output.parent != EVIDENCE_DIR.resolve():
        raise ValueError(f"evidence output must be directly inside {EVIDENCE_DIR}")
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    assertions: list[dict] = []

    def check(name: str, condition: bool, detail: object) -> None:
        assertions.append({"name": name, "passed": bool(condition), "detail": detail})
        if not condition:
            raise AssertionError(f"{name}: {detail}")

    with tempfile.TemporaryDirectory(prefix="atlas-delivery-") as temp_name:
        temporary = Path(temp_name).resolve()
        root = temporary / "deployment"
        source = REPO
        synthetic = temporary / "synthetic-current-m1.db"
        make_synthetic_m1(synthetic)
        synthetic_source = verify_database(synthetic, expected_version=None)

        fresh = cli(root, source, "install", "--release-id", "m1-fresh-r1")
        fresh_summary = selected_install(fresh)
        check("fresh schema is explicit v1", fresh["verification"]["schema_version"] == SCHEMA_VERSION, fresh_summary)
        check("locked dependencies match", fresh["environment"]["dependency_report"]["ok"], fresh_summary["package_manager"])
        check("fresh install is loopback", fresh["config"]["bind_host"] == "127.0.0.1", fresh_summary["bind_host"])
        posix_permissions = {"applicable": os.name == "posix"}
        if os.name == "posix":
            posix_permissions.update({
                "root_mode": oct(stat.S_IMODE(root.stat().st_mode)),
                "config_mode": oct(stat.S_IMODE((root / "config.json").stat().st_mode)),
                "database_mode": oct(stat.S_IMODE((root / "data" / "atlas.db").stat().st_mode)),
            })
            check(
                "POSIX secret and data permissions are private",
                posix_permissions == {"applicable": True, "root_mode": "0o700", "config_mode": "0o600", "database_mode": "0o600"},
                posix_permissions,
            )
        else:
            posix_permissions["status"] = "not proven on Windows; run the Linux rehearsal"
        smoke_result = smoke(root, source, temporary)
        check("installed copy serves loopback status", smoke_result["http_status"] == 200 and smoke_result["mock"] is True, smoke_result)

        # Replace only the temporary deployment DB with the synthetic current-M1 fixture.
        active_db = root / "data" / "atlas.db"
        shutil.move(active_db, temporary / "fresh-empty-after-smoke.db")
        shutil.copyfile(synthetic, active_db)
        os.chmod(active_db, 0o600)
        before_upgrade = verify_database(active_db, expected_version=None)
        check("fixture is unversioned current M1", before_upgrade["schema_version"] == 0, before_upgrade["counts"])

        upgraded = cli(root, source, "upgrade", "--release-id", "m1-upgrade-r2")
        upgrade_summary = {
            "backup_id": upgraded["backup"]["id"],
            "backup_schema_version": upgraded["backup"]["manifest"]["schema_version"],
            "from": upgraded["migration"]["from_version"],
            "to": upgraded["migration"]["to_version"],
            "before_counts": before_upgrade["counts"],
            "after_counts": upgraded["verification"]["counts"],
            "before_logical_sha256": before_upgrade["logical_sha256"],
            "after_logical_sha256": upgraded["verification"]["logical_sha256"],
            "environment_reused": upgraded["environment"]["reused"],
        }
        check("upgrade automatically backs up M1", upgraded["backup"]["manifest"]["schema_version"] == 0, upgrade_summary)
        check("M1 data reconciles after migration", upgraded["verification"]["logical_sha256"] == before_upgrade["logical_sha256"], upgrade_summary)
        check("M1 migration reaches v1", upgraded["verification"]["schema_version"] == 1, upgrade_summary)

        pre_noop_hash = sha256_file(active_db)
        no_op = cli(root, source, "migrate")
        no_op_summary = {
            "changed": no_op["changed"],
            "sha256_unchanged": no_op["sha256_unchanged"],
            "sha256": pre_noop_hash,
            "migration_rows": len(no_op["verification"]["migrations"]),
        }
        check("repeat migration is a byte-stable no-op", not no_op["changed"] and pre_noop_hash == sha256_file(active_db), no_op_summary)
        check("migration remains single-row", len(no_op["verification"]["migrations"]) == 1, no_op_summary)

        pre_fault_hash = sha256_file(active_db)
        failed = cli(
            root,
            source,
            "upgrade",
            "--release-id",
            "m1-fault-r3",
            "--inject-failure",
            "after_cutover",
            expected=20,
        )
        after_fault = cli(root, source, "status")
        fault_backup = failed["recovery"]["backup_id"]
        fault_backup_manifest = json.loads((root / "backups" / fault_backup / "manifest.json").read_text(encoding="utf-8"))
        fault_summary = {
            "injected_exit": 20,
            "recovery": failed["recovery"],
            "active_release_after_recovery": after_fault["active_release"],
            "database_hash_before": pre_fault_hash,
            "database_hash_after": sha256_file(active_db),
            "backup_hash": fault_backup_manifest["database_sha256"],
            "logical_digest_preserved": after_fault["database"]["logical_sha256"] == before_upgrade["logical_sha256"],
        }
        check("post-cutover fault rolls back automatically", failed["recovery"]["status"] == "rolled_back", fault_summary)
        check("rollback restores previous release", after_fault["active_release"] == "m1-upgrade-r2", fault_summary)
        check("rollback restores verified backup bytes", sha256_file(active_db) == fault_backup_manifest["database_sha256"], fault_summary)
        check("rollback preserves business data", after_fault["database"]["logical_sha256"] == before_upgrade["logical_sha256"], fault_summary)

        # Exercise explicit rollback to the pre-upgrade M1 backup, then re-migrate.
        manual = cli(root, source, "rollback", "--backup-id", upgraded["backup"]["id"])
        manual_summary = {
            "restored_backup": manual["restored_backup"],
            "safety_backup": manual["safety_backup"]["id"],
            "active_release": manual["active_release"],
            "schema_version": manual["verification"]["schema_version"],
            "hash_matches_backup": manual["hash_matches_backup"],
            "logical_sha256": manual["verification"]["logical_sha256"],
        }
        check("explicit rollback restores code and M1 backup", manual["active_release"] == "m1-fresh-r1" and manual["hash_matches_backup"], manual_summary)
        remigrated = cli(root, source, "migrate")
        check("restored M1 can migrate again without data drift", remigrated["verification"]["logical_sha256"] == before_upgrade["logical_sha256"], remigrated["verification"]["counts"])

        workspace_sentinel = root / "workspace" / "synthetic-preserve.txt"
        workspace_sentinel.write_text("preserve-only-in-temp\n", encoding="utf-8")
        preserved_before = {
            "data/atlas.db": sha256_file(active_db),
            "config.json": sha256_file(root / "config.json"),
            "workspace/synthetic-preserve.txt": sha256_file(workspace_sentinel),
            "backup_manifests": {path.parent.name: sha256_file(path) for path in (root / "backups").glob("b-*/manifest.json")},
        }
        uninstalled = cli(root, source, "uninstall")
        preserved_after = {
            "data/atlas.db": sha256_file(active_db),
            "config.json": sha256_file(root / "config.json"),
            "workspace/synthetic-preserve.txt": sha256_file(workspace_sentinel),
            "backup_manifests": {path.parent.name: sha256_file(path) for path in (root / "backups").glob("b-*/manifest.json")},
        }
        uninstall_summary = {
            "status": uninstalled["status"],
            "preserved_identical": preserved_before == preserved_after,
            "preserved": preserved_after,
            "releases_removed": not any((root / "releases").iterdir()),
            "venvs_removed": not any((root / "venvs").iterdir()),
        }
        check("uninstall preserves data config workspace and backups", preserved_before == preserved_after, uninstall_summary)
        check("uninstall removes only code and environments", uninstall_summary["releases_removed"] and uninstall_summary["venvs_removed"], uninstall_summary)

        status_after_uninstall = cli(root, source, "status")
        wrong_purge = cli(
            root,
            source,
            "purge",
            "--confirm-root",
            str(root),
            "--confirm-deployment-id",
            "np_intentionally_wrong",
            expected=2,
        )
        check("wrong purge confirmation is non-destructive", root.exists() and not wrong_purge["ok"], wrong_purge)
        purged = cli(
            root,
            source,
            "purge",
            "--confirm-root",
            str(root),
            "--confirm-deployment-id",
            status_after_uninstall["deployment_id"],
        )
        check("only confirmed purge removes the temporary root", purged["purged"] and not root.exists(), purged)

        evidence = {
            "schema_version": 1,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "scope": {
                "source": "repository read-only snapshot",
                "deployment_root": "system-temp/atlas-delivery-*/deployment (removed by confirmed purge)",
                "database": "synthetic current-M1 SQLite only",
                "production_touched": False,
                "vm202_touched": False,
                "sudo_used": False,
            },
            "runtime": {
                "platform": platform.platform(),
                "python": platform.python_version(),
                "sqlite": sqlite3.sqlite_version,
                "package_manager": fresh["environment"]["package_manager"],
            },
            "synthetic_source": synthetic_source,
            "fresh_install": fresh_summary,
            "posix_permissions": posix_permissions,
            "loopback_smoke": smoke_result,
            "m1_upgrade": upgrade_summary,
            "repeat_migration": no_op_summary,
            "injected_failure_rollback": fault_summary,
            "explicit_rollback": manual_summary,
            "uninstall": uninstall_summary,
            "wrong_purge_confirmation": wrong_purge,
            "confirmed_purge": purged,
            "assertions": assertions,
            "passed": all(item["passed"] for item in assertions),
            "evidence_sha256_input": "canonical JSON excluding evidence_sha256_input and file_sha256",
        }
        canonical = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        evidence["file_sha256"] = hashlib.sha256(canonical).hexdigest()
        atomic_json(output, evidence)
        summary = "\n".join([
            "WS8 delivery rehearsal: PASS",
            f"runtime={evidence['runtime']['platform']} python={evidence['runtime']['python']} sqlite={evidence['runtime']['sqlite']}",
            f"package_manager={evidence['runtime']['package_manager']} locked_dependencies=PASS",
            f"fresh_install=PASS loopback_smoke=PASS m1_upgrade=PASS repeat_migration=PASS",
            f"after_cutover_rollback=PASS explicit_rollback=PASS uninstall_preserve=PASS confirmed_purge=PASS",
            f"assertions={len(assertions)} production_touched=false vm202_touched=false sudo_used=false",
            f"evidence={output.relative_to(REPO).as_posix()} sha256={evidence['file_sha256']}",
            "",
        ])
        atomic_bytes(output.with_suffix(".txt"), summary.encode("utf-8"), private=False)
        return evidence


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=EVIDENCE_DIR / "rehearsal-latest.json")
    args = parser.parse_args()
    try:
        evidence = run(args.output)
    except Exception as exc:
        failure = {
            "schema_version": 1,
            "passed": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
            "scope": {"production_touched": False, "vm202_touched": False, "database": "synthetic temporary only"},
        }
        output = args.output.resolve()
        if output.parent == EVIDENCE_DIR.resolve():
            atomic_json(output, failure)
        raise
    print(json.dumps({
        "passed": evidence["passed"],
        "assertions": len(evidence["assertions"]),
        "package_manager": evidence["runtime"]["package_manager"],
        "sha256": evidence["file_sha256"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
