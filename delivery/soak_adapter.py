"""P17 real-target soak adapter: the soak protocol over a real DeliveryManager.

soak.SoakRunner drives an injectable, duck-typed target. Frameworks tests use
FakeDeliveryTarget; this module supplies the real half: RealDeliveryTarget
delegates install/uninstall/upgrade/backup/rollback to an UNMODIFIED
atlasctl.DeliveryManager and only adds the two protocol operations the manager
does not expose as-is:

* write(key, value)   -> upsert a kv row in the deployment's atlas.db ``meta``
                         table (the deployment has no public write command);
* restore(backup_id)  -> the manager's own verified single-database restore
                         primitive (the one rollback() uses), WITHOUT the state
                         transition. delivery/multidb is not used here: it
                         verifies a multi-database manifest layout that
                         atlasctl's single-db backups do not produce.

snapshot() returns one canonical-JSON-serializable dict (active_release/status/
schema_version plus the atlas.db logical digest when the database exists), so
soak's two state invariants compare real deployment state rather than a fake.
The ``release`` key is soak.py's alias for active_release (_ensure_installed and
op_clean_install read snapshot()["release"]); it is additive, not a contract
change.

make_real_soak_plan() wires a SHORT, smoke-scale SoakPlan to RealDeliveryTarget
and RealClock against a temporary deployment root and a synthetic source
release. Executing soak.daily_plan() for 24h against a real deployment remains a
deployment activity, never a test; the builder refuses non-smoke plans.

Limitations (honest, by design):
* One soak run per deployment root: atlasctl releases are immutable, so the
  rollback probe's fixed "soak-probe" release id collides on a second run over
  the same root. Use a fresh temp root per run.
* Nothing here creates venvs or touches the network. A real deployment's
  upgrade/install prepares a pinned environment; for hermetic tests inject a
  DeliveryManager whose _prepare_environment is a synthetic double (the same
  precedent as tests/modules/delivery/test_atlasctl.py).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atlasctl import (
    DeliveryError,
    DeliveryManager,
    logical_snapshot,
    read_json,
    schema_version,
    validate_release_id,
)
from soak import RealClock, SoakFault, SoakPlan, SoakRunner, SoakScenario

PROTOCOL_METHODS = ("snapshot", "install", "uninstall", "upgrade", "write", "backup", "restore", "rollback")
MAX_SMOKE_SECONDS = 120.0
DEFAULT_SEED = 17


def _resolve(path: Path | str) -> Path:
    return Path(path).expanduser().resolve()


class RealDeliveryTarget:
    """Soak target that delegates every real operation to a DeliveryManager.

    The manager must already exist (constructed against a deployment root and a
    synthetic or real source release); this adapter never edits the source
    checkout and never guesses a root. Mutating calls preserve atlasctl semantics:
    install/upgrade/rollback keep their own atomic cutover + automatic backup, and
    uninstall still preserves data/config/backups.
    """

    def __init__(self, manager: DeliveryManager):
        if not isinstance(manager, DeliveryManager):
            raise DeliveryError("RealDeliveryTarget requires an atlasctl.DeliveryManager")
        self.manager = manager
        self.root = Path(manager.root)
        self.database_path = self.root / "data" / "atlas.db"
        self._release_seq = 0

    # -- state -------------------------------------------------------------

    def state(self) -> dict | None:
        """Deployment state, or None before the deployment marker/state exist."""
        state_path = Path(self.manager.state_path)
        marker_path = Path(self.manager.marker_path)
        if not (state_path.is_file() and marker_path.is_file()):
            return None
        return read_json(state_path)

    def _installed_state(self, operation: str) -> dict:
        state = self.state()
        if not state or not state.get("installed"):
            raise SoakFault("NOT_INSTALLED", f"{operation} requires an installed deployment")
        return state

    @staticmethod
    def _meta_digest(database: Path) -> dict:
        uri = database.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=30)) as connection:
            rows = connection.execute("SELECT k, v FROM meta ORDER BY k").fetchall()
        normalized = [[str(key), None if value is None else str(value)] for key, value in rows]
        encoded = json.dumps(
            normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return {"sha256": hashlib.sha256(encoded).hexdigest(), "count": len(normalized)}

    def _database_state(self) -> dict | None:
        """Logical atlas.db digests: atlasctl's business-data digest + the meta kv digest."""
        if not self.database_path.is_file():
            return None
        try:
            logical = logical_snapshot(self.database_path)
            meta = self._meta_digest(self.database_path)
            version = schema_version(self.database_path)
        except (DeliveryError, sqlite3.Error) as exc:
            raise DeliveryError(f"cannot snapshot atlas.db: {exc}") from exc
        return {
            "logical_sha256": logical["logical_sha256"],
            "counts": dict(logical["counts"]),
            "meta_sha256": meta["sha256"],
            "meta_rows": meta["count"],
            "schema_version": version,
        }

    def snapshot(self) -> dict:
        """Canonical-JSON-serializable deployment state for the soak invariants."""
        state = self.state()
        database = self._database_state()
        active = state.get("active_release") if state else None
        if database is not None:
            version: Any = database["schema_version"]
        else:
            version = state.get("schema_version") if state else None
        return {
            "active_release": active,
            "release": active,  # soak.py operations read snapshot()["release"]
            "status": (state.get("status") if state else None) or "new",
            "schema_version": version,
            "atlas_db": database,
        }

    # -- protocol operations ----------------------------------------------

    def install(self, release_id: str) -> None:
        validate_release_id(release_id)
        state = self.state()
        if state and state.get("installed"):
            raise SoakFault("ALREADY_INSTALLED", "deployment is already installed; use upgrade")
        self.manager.install(release_id)

    def uninstall(self) -> None:
        self._installed_state("uninstall")
        self.manager.uninstall()

    def upgrade(self, release_id: str, fault: str | None = None) -> None:
        """Upgrade, optionally passing atlasctl's non-production fault injection point."""
        validate_release_id(release_id)
        self._installed_state("upgrade")
        self.manager.upgrade(release_id, fault=fault)

    def backup(self) -> str:
        if not self.database_path.is_file():
            raise SoakFault("ATLAS_DB_MISSING", "cannot back up: deployment has no atlas.db")
        result = self.manager.backup()
        backup_id = result.get("id") if isinstance(result, dict) else None
        if not isinstance(backup_id, str) or not backup_id:
            raise DeliveryError("DeliveryManager.backup returned no backup id")
        return backup_id

    def restore(self, backup_id: str) -> None:
        restore = getattr(self.manager, "restore", None)
        if callable(restore):
            restore(backup_id)
            return
        restore_backup = getattr(self.manager, "_restore_backup", None)
        if not callable(restore_backup):
            raise DeliveryError("DeliveryManager exposes no restore primitive")
        restore_backup(backup_id)

    def rollback(self, backup_id: str) -> None:
        self._installed_state("rollback")
        self.manager.rollback(backup_id)

    def write(self, key: str, value: str) -> None:
        """Write one kv row into the deployment database (the protocol's write())."""
        if not isinstance(key, str) or not key:
            raise DeliveryError("write key must be a non-empty string")
        if not isinstance(value, str):
            raise DeliveryError("write value must be a string")
        self._installed_state("write")
        if not self.database_path.is_file():
            raise SoakFault("ATLAS_DB_MISSING", "deployment has no atlas.db to write")
        try:
            with closing(sqlite3.connect(self.database_path, timeout=30)) as connection:
                connection.execute("PRAGMA busy_timeout=30000")
                with connection:
                    connection.execute(
                        "INSERT INTO meta(k, v) VALUES(?, ?) "
                        "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                        (key, value),
                    )
        except sqlite3.Error as exc:
            raise SoakFault("WRITE_FAILED", f"cannot write meta key {key!r}: {exc}") from exc

    # -- helpers -----------------------------------------------------------

    def next_release_id(self, prefix: str = "soak-r") -> str:
        """Monotonic, collision-free release id: atlasctl releases are immutable."""
        self._release_seq += 1
        return validate_release_id(f"{prefix}{self._release_seq}")


# -- workload operations (real-target variants of soak.smoke_plan) ---------


def _next_release_id(target: Any, rng: Any, prefix: str = "soak-r") -> str:
    allocate = getattr(target, "next_release_id", None)
    if callable(allocate):
        return allocate(prefix)
    return f"{prefix}{rng.randrange(2, 1_000_000)}"


def _ensure_installed(target: Any, rng: Any) -> None:
    if target.snapshot()["release"] is None:
        target.install(_next_release_id(target, rng))


def op_real_clean_install(target: Any, rng: Any) -> None:
    """Uninstall (data preserved) then install a fresh release id."""
    if target.snapshot()["release"] is not None:
        target.uninstall()
    target.install(_next_release_id(target, rng, "soak-clean-r"))


def op_real_write(target: Any, rng: Any) -> None:
    _ensure_installed(target, rng)
    target.write(f"k{rng.randrange(64)}", str(rng.randrange(1_000_000)))


def op_real_backup_restore(target: Any, rng: Any) -> None:
    """Backup, write past it, restore: the round-trip must discard the new write."""
    _ensure_installed(target, rng)
    backup_id = target.backup()
    target.write(f"k{rng.randrange(64)}", str(rng.randrange(1_000_000)))
    target.restore(backup_id)


def op_real_upgrade_rollback(target: Any, rng: Any) -> None:
    """Upgrade then roll back to the pre-upgrade backup (recovery cycle)."""
    _ensure_installed(target, rng)
    backup_id = target.backup()
    target.upgrade(_next_release_id(target, rng))
    target.rollback(backup_id)


def real_smoke_plan(seed: int = DEFAULT_SEED) -> SoakPlan:
    """Seconds-long plan of real delivery operations; safe against a temp root.

    Budgets are shares of a ~1s run (not hours); weights bias the interleaved mix
    toward sustained writes while keeping every delivery operation in the draw.
    A run this short is statistically, not strictly, exhaustive: to force every
    scenario, inject a round-robin rng into make_real_soak_plan.
    """
    return SoakPlan(
        scenarios=[
            SoakScenario("clean_install", 0.15, op_real_clean_install, 3.0),
            SoakScenario("sustained_write", 0.35, op_real_write, 4.0),
            SoakScenario("backup_restore", 0.20, op_real_backup_restore, 2.0),
            SoakScenario("upgrade_rollback", 0.20, op_real_upgrade_rollback, 2.0),
        ],
        total_duration_seconds=0.90,
        seed=seed,
    )


@dataclass(frozen=True)
class RealSoakHarness:
    """A smoke-scale SoakPlan wired to one real deployment (target + clock + runner)."""

    plan: SoakPlan
    target: RealDeliveryTarget
    clock: Any
    runner: SoakRunner

    def run(self) -> dict:
        return self.runner.run(self.plan)

    def assert_passed(self) -> dict:
        return self.runner.assert_passed()


def _default_manager(root: Path, source: Path) -> DeliveryManager:
    return DeliveryManager(root, source, acknowledged_non_production=True)


def make_real_soak_plan(
    tmp_root: Path | str,
    source: Path | str,
    *,
    seed: int = DEFAULT_SEED,
    plan: SoakPlan | None = None,
    manager: DeliveryManager | None = None,
    manager_factory: Callable[[Path, Path], DeliveryManager] | None = None,
    clock: Any | None = None,
    rng: Any | None = None,
    allow_non_temp_root: bool = False,
) -> RealSoakHarness:
    """Build a smoke-scale soak run over a real DeliveryManager on a temp root.

    Returns a RealSoakHarness because the SoakPlan itself carries no target or
    clock: runner.run(harness.plan) executes the plan against harness.target with
    harness.clock. The deployment root must live under the system temp directory,
    the plan must be smoke-scale, and a manager that is injected must be rooted at
    tmp_root. rng overrides the seeded scheduler stream (SoakRunner's documented
    lever); a round-robin rng makes a sub-second run exercise every scenario.
    Nothing runs here; call harness.run() explicitly.
    """
    root = _resolve(tmp_root)
    if not allow_non_temp_root:
        temp_root = Path(tempfile.gettempdir()).resolve()
        if not root.is_relative_to(temp_root):
            raise DeliveryError(
                f"real soak plans require a deployment root under the system temp directory: {root}"
            )
    selected = plan if plan is not None else real_smoke_plan(seed)
    if not isinstance(selected, SoakPlan):
        raise DeliveryError("make_real_soak_plan requires a soak.SoakPlan")
    if selected.total_duration_seconds > MAX_SMOKE_SECONDS:
        raise DeliveryError(
            f"refusing a non-smoke soak plan ({selected.total_duration_seconds}s > {MAX_SMOKE_SECONDS}s): "
            "executing soak.daily_plan() against a real deployment is a deployment activity, not a test"
        )
    resolved_source = _resolve(source)
    if manager is None:
        factory = manager_factory if manager_factory is not None else _default_manager
        manager = factory(root, resolved_source)
    if not isinstance(manager, DeliveryManager):
        raise DeliveryError("make_real_soak_plan requires an atlasctl.DeliveryManager")
    if Path(manager.root) != root:
        raise DeliveryError(f"manager root {manager.root} does not match tmp_root {root}")
    target = RealDeliveryTarget(manager)
    selected_clock = clock if clock is not None else RealClock()
    runner = SoakRunner(target, clock=selected_clock, rng=rng)
    return RealSoakHarness(plan=selected, target=target, clock=selected_clock, runner=runner)