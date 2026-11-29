"""P17 soak-test framework: sustained-load scenarios + delivery invariants.

Skeleton for the 24h delivery gate (clean install / upgrade / recovery /
rollback under sustained load). This module is a FRAMEWORK, not a soak run:
tests execute the seconds-long smoke_plan() against FakeDeliveryTarget with a
virtual FakeClock; executing daily_plan() against a real deployment (a
DeliveryManager-like target + RealClock) is a deployment activity, never CI.

Conventions follow atlasctl: DeliveryError for expected failures, atomic_json
for evidence, canonical sorted-key JSON digests for state comparison (the
logical_snapshot pattern). Additive-only: atlasctl/multidb/signing are imported
read-only and never modified.

The target is injectable and duck-typed against the delivery protocol:
snapshot() / install(release) / uninstall() / upgrade(release) / write(k, v) /
backup() -> id / restore(id) / rollback(id). A plain callable target works for
load generation, but the two state invariants then fail closed (cannot prove).

Determinism: all scheduling randomness comes from one seeded random.Random
(plan.seed unless an rng is injected) and all timing from the injected clock;
reports contain no wall-clock timestamps, so equal seeds give equal reports.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atlasctl import DeliveryError, atomic_json

REPORT_SCHEMA_VERSION = 1
DEFAULT_FAILURE_THRESHOLD = 0.05
DEFAULT_MIN_TICK = 0.001


class SoakFault(DeliveryError):
    """A safe, expected soak failure with a machine-readable code (SigningError pattern)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class FakeClock:
    """Deterministic virtual clock: time only moves when advance() is called."""

    def __init__(self, start: float = 0.0):
        self._now = float(start)

    def now(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise DeliveryError("virtual clock cannot go backwards")
        self._now += float(seconds)


class RealClock:
    """Wall-clock adapter for real deployment soaks; advance() is a no-op."""

    def now(self) -> float:
        return time.monotonic()

    def advance(self, seconds: float) -> None:
        pass


def _positive_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise DeliveryError(f"{label} must be a positive number")
    return float(value)


def _state_digest(state: Any) -> str:
    """Canonical sorted-key compact JSON digest, mirroring atlasctl.logical_snapshot."""
    encoded = json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _error_code(exc: Exception) -> str:
    return str(getattr(exc, "code", "") or type(exc).__name__)


def _latency_summary(latencies: list[float]) -> dict | None:
    if not latencies:
        return None
    ordered = sorted(latencies)
    p95_index = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
    return {
        "min": ordered[0],
        "mean": sum(ordered) / len(ordered),
        "max": ordered[-1],
        "p95": ordered[p95_index],
    }


@dataclass(frozen=True)
class SoakScenario:
    """One workload step repeated under load.

    operation(target, rng) performs a single delivery operation; it may draw
    from rng for payload variation. duration_seconds is the scenario's virtual
    time budget; weight controls its share of the interleaved mix.
    """

    name: str
    duration_seconds: float
    operation: Callable[..., Any]
    weight: float = 1.0

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name.strip():
            raise DeliveryError("scenario name must be a non-empty string")
        _positive_number(self.duration_seconds, f"scenario {self.name} duration_seconds")
        _positive_number(self.weight, f"scenario {self.name} weight")
        if not callable(self.operation):
            raise DeliveryError(f"scenario {self.name} operation must be callable")


@dataclass(frozen=True)
class SoakPlan:
    """A list of scenarios, the total virtual duration, and the scheduling seed."""

    scenarios: list[SoakScenario]
    total_duration_seconds: float
    seed: int = 17

    def __post_init__(self):
        if not isinstance(self.scenarios, (list, tuple)) or not self.scenarios:
            raise DeliveryError("plan requires a non-empty scenario list")
        names: set[str] = set()
        for scenario in self.scenarios:
            if not isinstance(scenario, SoakScenario):
                raise DeliveryError("plan scenarios must be SoakScenario instances")
            if scenario.name in names:
                raise DeliveryError(f"duplicate scenario name: {scenario.name}")
            names.add(scenario.name)
        _positive_number(self.total_duration_seconds, "plan total_duration_seconds")
        if isinstance(self.seed, bool) or not isinstance(self.seed, int):
            raise DeliveryError("plan seed must be an integer")


def _ensure_installed(target: Any) -> None:
    if target.snapshot()["release"] is None:
        target.install("soak-baseline")


def op_clean_install(target: Any, rng: random.Random) -> None:
    """Uninstall (data preserved) then clean install, mirroring atlasctl semantics."""
    if target.snapshot()["release"] is not None:
        target.uninstall()
    target.install("soak-clean-r1")


def op_write(target: Any, rng: random.Random) -> None:
    _ensure_installed(target)
    target.write(f"k{rng.randrange(64)}", str(rng.randrange(1_000_000)))


def op_backup_restore(target: Any, rng: random.Random) -> None:
    """Backup, write past it, restore: the round-trip must discard the new write."""
    _ensure_installed(target)
    backup_id = target.backup()
    target.write(f"k{rng.randrange(64)}", str(rng.randrange(1_000_000)))
    target.restore(backup_id)


def op_upgrade(target: Any, rng: random.Random) -> None:
    _ensure_installed(target)
    target.upgrade(f"soak-r{rng.randrange(2, 100)}")


def op_upgrade_rollback(target: Any, rng: random.Random) -> None:
    """Upgrade then roll back to the pre-upgrade backup (recovery cycle)."""
    _ensure_installed(target)
    backup_id = target.backup()
    target.upgrade(f"soak-r{rng.randrange(2, 100)}")
    target.rollback(backup_id)


class FakeDeliveryTarget:
    """In-memory DeliveryManager stand-in for framework smoke tests.

    Deterministic: no I/O, no uuid, no wall clock. Mutating methods advance the
    injected clock by a fixed simulated cost and may raise SoakFault with
    probability failure_rate (seeded rng). Subclass and override restore() or
    rollback() to prove the invariants detect data loss / bad rollback.
    """

    COSTS = {
        "install": 0.5, "uninstall": 0.2, "upgrade": 0.5, "write": 0.01,
        "backup": 0.2, "restore": 0.15, "rollback": 0.4,
    }

    def __init__(self, clock: Any = None, failure_rate: float = 0.0, seed: int = 0):
        if isinstance(failure_rate, bool) or not isinstance(failure_rate, (int, float)) or not 0.0 <= failure_rate <= 1.0:
            raise DeliveryError("failure_rate must be a number in [0, 1]")
        self.clock = clock
        self.failure_rate = float(failure_rate)
        self.rng = random.Random(seed)
        self.release: str | None = None
        self.schema = 0
        self.data: dict[str, str] = {}
        self._backups: dict[str, dict] = {}
        self._backup_seq = 0

    def _tick(self, operation: str) -> None:
        if self.clock is not None:
            self.clock.advance(self.COSTS[operation])

    def _maybe_fail(self) -> None:
        if self.rng.random() < self.failure_rate:
            raise SoakFault("INJECTED_TRANSIENT", "synthetic transient failure")

    def _require_installed(self) -> None:
        if self.release is None:
            raise SoakFault("NOT_INSTALLED", "operation requires an installed release")

    def _require_backup(self, backup_id: str) -> dict:
        backup = self._backups.get(backup_id)
        if backup is None:
            raise SoakFault("BACKUP_MISSING", f"backup does not exist: {backup_id}")
        return backup

    def snapshot(self) -> dict:
        return {"release": self.release, "schema": self.schema, "data": dict(self.data)}

    def install(self, release_id: str) -> None:
        self._tick("install")
        if self.release is not None:
            raise SoakFault("ALREADY_INSTALLED", "deployment is already installed; use upgrade")
        self._maybe_fail()
        self.release = release_id
        self.schema = 1

    def uninstall(self) -> None:
        self._tick("uninstall")
        self._require_installed()
        self._maybe_fail()
        self.release = None  # data and schema preserved, like atlasctl uninstall

    def upgrade(self, release_id: str) -> None:
        self._tick("upgrade")
        self._require_installed()
        self._maybe_fail()
        self.release = release_id
        self.schema = 1

    def write(self, key: str, value: str) -> None:
        self._tick("write")
        self._require_installed()
        self._maybe_fail()
        self.data[key] = value

    def backup(self) -> str:
        self._tick("backup")
        self._require_installed()
        self._maybe_fail()
        self._backup_seq += 1
        backup_id = f"b-{self._backup_seq:04d}"
        self._backups[backup_id] = self.snapshot()
        return backup_id

    def restore(self, backup_id: str) -> None:
        self._tick("restore")
        backup = self._require_backup(backup_id)
        self._maybe_fail()
        self.data = dict(backup["data"])
        self.schema = backup["schema"]

    def rollback(self, backup_id: str) -> None:
        self._tick("rollback")
        backup = self._require_backup(backup_id)
        self._maybe_fail()
        self.release = backup["release"]
        self.schema = backup["schema"]
        self.data = dict(backup["data"])


class SoakRunner:
    """Execute a SoakPlan against an injectable target and gate on invariants.

    Scheduling: weighted interleaving (rng.choices by weight) until the plan's
    total virtual duration is reached; a scenario stops being picked once its
    own duration_seconds budget is spent. Virtual time comes from the injected
    clock, so a 24h plan only ever runs against a real target with RealClock
    as a deployment activity.

    Invariants (evaluated after load, reported as pass/fail, never silent):
    no_data_loss (backup/restore round-trip integrity), rollback_restores_state
    (backup -> upgrade -> rollback returns the prior snapshot), and
    failure_rate_below_threshold. Missing target protocol fails closed.
    """

    def __init__(self, target: Any, clock: Any = None, rng: random.Random | None = None,
                 failure_threshold: float = DEFAULT_FAILURE_THRESHOLD,
                 min_tick: float = DEFAULT_MIN_TICK):
        self.target = target
        self.clock = clock if clock is not None else FakeClock()
        if not callable(getattr(self.clock, "now", None)) or not callable(getattr(self.clock, "advance", None)):
            raise DeliveryError("clock must expose now() and advance(seconds)")
        if isinstance(failure_threshold, bool) or not isinstance(failure_threshold, (int, float)) or not 0.0 <= failure_threshold <= 1.0:
            raise DeliveryError("failure_threshold must be a number in [0, 1]")
        _positive_number(min_tick, "min_tick")
        self.rng = rng
        self.failure_threshold = float(failure_threshold)
        self.min_tick = float(min_tick)
        self._plan: SoakPlan | None = None
        self._metrics: dict[str, dict] = {}
        self._invariants: list[dict] = []
        self._elapsed = 0.0

    def run(self, plan: SoakPlan) -> dict:
        if not isinstance(plan, SoakPlan):
            raise DeliveryError("run requires a SoakPlan")
        rng = self.rng if self.rng is not None else random.Random(plan.seed)
        self._plan = plan
        self._metrics = {
            scenario.name: {"attempted": 0, "succeeded": 0, "failed": 0,
                            "latencies": [], "error_codes": {}, "error_samples": {}}
            for scenario in plan.scenarios
        }
        spent = {scenario.name: 0.0 for scenario in plan.scenarios}
        start = self.clock.now()
        while self.clock.now() - start < plan.total_duration_seconds:
            available = [s for s in plan.scenarios if spent[s.name] < s.duration_seconds]
            if not available:
                break
            scenario = rng.choices(available, weights=[s.weight for s in available])[0]
            spent[scenario.name] += self._execute(scenario, rng)
        self._elapsed = self.clock.now() - start
        self._invariants = [
            self._probe_no_data_loss(),
            self._probe_rollback(),
            self._check_failure_rate(),
        ]
        return self.report()

    def _execute(self, scenario: SoakScenario, rng: random.Random) -> float:
        metrics = self._metrics[scenario.name]
        metrics["attempted"] += 1
        started = self.clock.now()
        try:
            scenario.operation(self.target, rng)
        except Exception as exc:
            code = _error_code(exc)
            metrics["failed"] += 1
            metrics["error_codes"][code] = metrics["error_codes"].get(code, 0) + 1
            metrics["error_samples"].setdefault(code, str(exc)[:200])
        else:
            metrics["succeeded"] += 1
        latency = self.clock.now() - started
        if latency <= 0:
            # Progress guarantee: operations that do not advance the virtual clock
            # still consume min_tick, so fake-clock runs always terminate.
            self.clock.advance(self.min_tick)
            latency = self.min_tick
        metrics["latencies"].append(latency)
        return latency

    def _missing_protocol(self, methods: tuple[str, ...]) -> list[str]:
        return [method for method in methods if not callable(getattr(self.target, method, None))]

    @staticmethod
    def _probe_error(name: str, exc: Exception) -> dict:
        return {"name": name, "passed": False,
                "detail": {"error_code": _error_code(exc), "error": str(exc)[:200]}}

    def _probe_no_data_loss(self) -> dict:
        name = "no_data_loss"
        missing = self._missing_protocol(("snapshot", "backup", "restore"))
        if missing:
            return {"name": name, "passed": False, "detail": {"missing_protocol": missing}}
        try:
            before = self.target.snapshot()
            backup_id = self.target.backup()
            self.target.restore(backup_id)
            after = self.target.snapshot()
        except Exception as exc:
            return self._probe_error(name, exc)
        equal = before == after
        return {"name": name, "passed": equal,
                "detail": {"before_sha256": _state_digest(before), "after_sha256": _state_digest(after),
                           "round_trip_equal": equal}}

    def _probe_rollback(self) -> dict:
        name = "rollback_restores_state"
        missing = self._missing_protocol(("snapshot", "backup", "upgrade", "rollback"))
        if missing:
            return {"name": name, "passed": False, "detail": {"missing_protocol": missing}}
        try:
            prior = self.target.snapshot()
            backup_id = self.target.backup()
            self.target.upgrade("soak-probe")
            self.target.rollback(backup_id)
            after = self.target.snapshot()
        except Exception as exc:
            return self._probe_error(name, exc)
        equal = prior == after
        return {"name": name, "passed": equal,
                "detail": {"prior_sha256": _state_digest(prior), "after_sha256": _state_digest(after),
                           "state_equal": equal}}

    def _check_failure_rate(self) -> dict:
        attempted = sum(m["attempted"] for m in self._metrics.values())
        failed = sum(m["failed"] for m in self._metrics.values())
        rate = failed / attempted if attempted else 0.0
        return {"name": "failure_rate_below_threshold",
                "passed": attempted > 0 and rate <= self.failure_threshold,
                "detail": {"attempted": attempted, "failed": failed,
                           "failure_rate": rate, "threshold": self.failure_threshold}}

    def report(self) -> dict:
        """Structured, JSON-serializable soak report: per-scenario counts + invariant pass/fail."""
        if self._plan is None:
            raise DeliveryError("no soak run recorded; call run(plan) first")
        scenarios = {}
        for scenario in self._plan.scenarios:
            metrics = self._metrics[scenario.name]
            scenarios[scenario.name] = {
                "operation": getattr(scenario.operation, "__name__", "callable"),
                "duration_seconds": scenario.duration_seconds,
                "weight": scenario.weight,
                "attempted": metrics["attempted"],
                "succeeded": metrics["succeeded"],
                "failed": metrics["failed"],
                "error_codes": dict(metrics["error_codes"]),
                "error_samples": dict(metrics["error_samples"]),
                "latency_seconds": _latency_summary(metrics["latencies"]),
            }
        attempted = sum(m["attempted"] for m in self._metrics.values())
        succeeded = sum(m["succeeded"] for m in self._metrics.values())
        failed = sum(m["failed"] for m in self._metrics.values())
        return {
            "schema_version": REPORT_SCHEMA_VERSION,
            "seed": self._plan.seed,
            "total_duration_seconds": self._plan.total_duration_seconds,
            "virtual_duration_seconds": self._elapsed,
            "totals": {"attempted": attempted, "succeeded": succeeded, "failed": failed,
                       "failure_rate": failed / attempted if attempted else 0.0},
            "scenarios": scenarios,
            "invariants": [dict(item) for item in self._invariants],
            "passed": all(item["passed"] for item in self._invariants),
        }

    def assert_passed(self) -> dict:
        """Gate helper: raise DeliveryError naming every failed invariant."""
        report = self.report()
        if not report["passed"]:
            failed = [item["name"] for item in report["invariants"] if not item["passed"]]
            raise DeliveryError(f"soak invariants failed: {', '.join(failed)}")
        return report

    def save_report(self, path: Path) -> dict:
        """Persist evidence with the atlasctl atomic_json convention."""
        report = self.report()
        atomic_json(Path(path), report)
        return report


def smoke_plan(seed: int = 17) -> SoakPlan:
    """Seconds-long virtual plan for tests; safe to execute anywhere."""
    return SoakPlan(
        scenarios=[
            SoakScenario("clean_install", 0.5, op_clean_install, 1.0),
            SoakScenario("sustained_write", 2.0, op_write, 4.0),
            SoakScenario("backup_restore", 1.0, op_backup_restore, 2.0),
            SoakScenario("upgrade_rollback", 1.0, op_upgrade_rollback, 2.0),
        ],
        total_duration_seconds=4.5,
        seed=seed,
    )


def daily_plan(seed: int = 17) -> SoakPlan:
    """24h P17 gate TEMPLATE — never executed by tests or CI.

    Real execution is a deployment activity: inject a DeliveryManager-like
    target and RealClock, run under sustained load, then gate on report().
    Weights are proportional to duration budgets (1h clean install, 12h
    sustained writes, 4h upgrades, 4h backup/restore, 3h rollback recovery).
    """
    return SoakPlan(
        scenarios=[
            SoakScenario("clean_install", 3600.0, op_clean_install, 1.0),
            SoakScenario("sustained_write", 43200.0, op_write, 12.0),
            SoakScenario("upgrade", 14400.0, op_upgrade, 4.0),
            SoakScenario("backup_restore", 14400.0, op_backup_restore, 4.0),
            SoakScenario("rollback_recovery", 10800.0, op_upgrade_rollback, 3.0),
        ],
        total_duration_seconds=86400.0,
        seed=seed,
    )
