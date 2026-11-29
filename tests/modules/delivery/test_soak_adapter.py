"""P17 real-target soak adapter tests: the smoke plan against a real DeliveryManager.

Everything runs against a temporary deployment root and a synthetic source
release; the only substitution is the environment-preparation step (no venv, no
network, no package installation) — the same SyntheticManager precedent as
tests/modules/delivery/test_atlasctl.py. The 24h daily_plan() is never executed.
"""
from __future__ import annotations

import json
import os
import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

# Sanitize the proxy environment IN-PROCESS before anything could attempt network I/O.
for _proxy_name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
    os.environ[_proxy_name] = ""
os.environ["no_proxy"] = "localhost,127.0.0.1"
os.environ["NO_PROXY"] = "localhost,127.0.0.1"

REPO = Path(__file__).resolve().parents[3]
DELIVERY = REPO / "delivery"
if str(DELIVERY) not in sys.path:
    sys.path.insert(0, str(DELIVERY))

from atlasctl import (  # noqa: E402
    DeliveryError,
    DeliveryManager,
    TransitionError,
    default_config,
    read_json,
    sha256_file,
    validate_lockfile,
    validate_release_id,
    verify_database,
)
from soak import (  # noqa: E402
    FakeClock,
    FakeDeliveryTarget,
    RealClock,
    SoakRunner,
    SoakScenario,
    daily_plan,
    smoke_plan,
)
from soak import _state_digest as state_digest  # noqa: E402
from soak_adapter import (  # noqa: E402
    MAX_SMOKE_SECONDS,
    PROTOCOL_METHODS,
    RealDeliveryTarget,
    RealSoakHarness,
    make_real_soak_plan,
    real_smoke_plan,
)


class SyntheticManager(DeliveryManager):
    """Skip network/package installation; everything else is the real manager.

    atlasctl's install path builds a venv from requirements/m1.lock, which needs
    network and a package index. Soak/smoke tests must stay hermetic, so only the
    environment preparation is doubled; install/upgrade/backup/rollback/state/
    database remain the unmodified production code paths.
    """

    def _prepare_environment(self, release_dir: Path, package_manager: str = "auto") -> dict:
        packages = validate_lockfile(release_dir / "requirements" / "m1.lock")
        lock_hash = sha256_file(release_dir / "requirements" / "m1.lock")
        return {
            "lock_sha256": lock_hash,
            "environment_id": lock_hash[:16],
            "python": sys.executable,
            "package_manager": "synthetic-soak-double",
            "reused": False,
            "dependency_report": {"ok": True, "packages": packages, "problems": {}},
        }


def write_synthetic_source(source: Path) -> None:
    (source / "requirements").mkdir(parents=True, exist_ok=True)
    files = {
        "app.py": "# synthetic app\n",
        "store.py": "# synthetic store\n",
        "tools.py": "# synthetic tools\n",
        "ui.html": "<title>synthetic soak source</title>\n",
        "config.example.json": json.dumps(default_config()),
        "pyproject.toml": "[project]\nname='synthetic-soak'\nversion='1.0.0'\n",
        "requirements/m1.lock": "demo-package==1.0.0\n",
    }
    for relative, content in files.items():
        (source / relative).write_text(content, encoding="utf-8")


class RoundRobinRng:
    """Deterministic scheduler double: cycles the available scenarios in order.

    SoakRunner documents rng injection; a short real-clock run is otherwise
    statistically (not strictly) exhaustive, so coverage tests need this lever.
    """

    def __init__(self, seed: int = 17):
        self._random = random.Random(seed)
        self._index = 0

    def choices(self, population, weights=None, k=1):
        pick = population[self._index % len(population)]
        self._index += 1
        return [pick]

    def randrange(self, *args):
        return self._random.randrange(*args)


class AdapterTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="atlas-soak-adapter-")
        self.addCleanup(self.temporary.cleanup)
        self.temp = Path(self.temporary.name).resolve()
        self.source = self.temp / "source"
        write_synthetic_source(self.source)
        self.root = self.temp / "deployment"

    def deployment(self, root: Path | None = None) -> tuple[DeliveryManager, RealDeliveryTarget]:
        manager = SyntheticManager(Path(root or self.root), self.source, acknowledged_non_production=True)
        return manager, RealDeliveryTarget(manager)

    @staticmethod
    def restore_env(previous: str | None) -> None:
        if previous is None:
            os.environ.pop("ATLAS_DELIVERY_TEST_MODE", None)
        else:
            os.environ["ATLAS_DELIVERY_TEST_MODE"] = previous


class ProtocolSurfaceTests(AdapterTestCase):
    def test_target_exposes_the_soak_protocol(self):
        _, target = self.deployment()
        for method in PROTOCOL_METHODS:
            self.assertTrue(callable(getattr(target, method, None)), method)
        runner = SoakRunner(target, clock=RealClock())
        self.assertEqual(runner._missing_protocol(PROTOCOL_METHODS), [])

    def test_rejects_a_non_delivery_manager(self):
        for candidate in (object(), "not-a-manager", None):
            with self.assertRaises(DeliveryError):
                RealDeliveryTarget(candidate)

    def test_next_release_id_is_monotonic_and_valid(self):
        _, target = self.deployment()
        ids = [target.next_release_id() for _ in range(3)]
        self.assertEqual(ids, ["soak-r1", "soak-r2", "soak-r3"])
        self.assertEqual(len(set(ids)), 3)
        for release_id in ids:
            validate_release_id(release_id)
        self.assertEqual(target.next_release_id("soak-clean-r"), "soak-clean-r4")
        with self.assertRaises(DeliveryError):
            target.next_release_id("Not Valid")


class DeploymentStateTests(AdapterTestCase):
    def test_snapshot_before_install_is_empty_and_json_serializable(self):
        _, target = self.deployment()
        snapshot = target.snapshot()
        self.assertEqual(
            snapshot,
            {
                "active_release": None,
                "release": None,
                "status": "new",
                "schema_version": None,
                "atlas_db": None,
            },
        )
        self.assertEqual(json.loads(json.dumps(snapshot)), snapshot)
        self.assertEqual(state_digest(snapshot), state_digest(target.snapshot()))

    def test_install_exposes_release_status_and_database_digest(self):
        manager, target = self.deployment()
        target.install("soak-r1")
        snapshot = target.snapshot()
        self.assertEqual(snapshot["active_release"], "soak-r1")
        self.assertEqual(snapshot["release"], "soak-r1")  # soak.py alias
        self.assertEqual(snapshot["status"], "ready")
        self.assertEqual(snapshot["schema_version"], 1)
        database = snapshot["atlas_db"]
        self.assertIsNotNone(database)
        self.assertEqual(len(database["logical_sha256"]), 64)
        self.assertEqual(database["schema_version"], 1)
        self.assertEqual(database["meta_rows"], 0)
        self.assertEqual(
            database["counts"],
            {"sessions": 0, "messages": 0, "memories": 0, "memories_fts": 0},
        )
        self.assertEqual(json.loads(json.dumps(snapshot)), snapshot)
        verification = verify_database(manager.root / "data" / "atlas.db")
        self.assertEqual(verification["logical_sha256"], database["logical_sha256"])
        self.assertTrue(manager.status()["installed"])

    def test_write_moves_the_meta_digest_but_not_the_business_digest(self):
        _, target = self.deployment()
        target.install("soak-r1")
        before = target.snapshot()
        target.write("k1", "v1")
        after = target.snapshot()
        self.assertEqual(after["atlas_db"]["logical_sha256"], before["atlas_db"]["logical_sha256"])
        self.assertNotEqual(after["atlas_db"]["meta_sha256"], before["atlas_db"]["meta_sha256"])
        self.assertEqual(after["atlas_db"]["meta_rows"], 1)
        self.assertNotEqual(state_digest(after), state_digest(before))
        target.write("k1", "v2")
        self.assertEqual(target.snapshot()["atlas_db"]["meta_rows"], 1)  # upsert, not append
        self.assertNotEqual(target.snapshot()["atlas_db"]["meta_sha256"], after["atlas_db"]["meta_sha256"])

    def test_snapshot_digest_is_stable_and_canonical(self):
        _, target = self.deployment()
        target.install("soak-r1")
        target.write("k2", "stable")
        first = target.snapshot()
        second = target.snapshot()
        self.assertEqual(first, second)
        self.assertEqual(state_digest(first), state_digest(second))
        self.assertEqual(json.dumps(first, sort_keys=True, separators=(",", ":")),
                         json.dumps(second, sort_keys=True, separators=(",", ":")))

    def test_install_on_an_installed_deployment_fails_with_a_protocol_code(self):
        _, target = self.deployment()
        target.install("soak-r1")
        with self.assertRaises(DeliveryError) as caught:
            target.install("soak-r2")
        self.assertEqual(getattr(caught.exception, "code", None), "ALREADY_INSTALLED")


class BackupRestoreRollbackTests(AdapterTestCase):
    def test_backup_restore_round_trip_discards_later_writes(self):
        _, target = self.deployment()
        target.install("soak-r1")
        target.write("seed", "1")
        before = target.snapshot()
        backup_id = target.backup()
        self.assertIsInstance(backup_id, str)
        target.write("after-backup", "2")
        self.assertNotEqual(target.snapshot(), before)
        target.restore(backup_id)
        after = target.snapshot()
        self.assertEqual(after, before)
        self.assertEqual(state_digest(after), state_digest(before))
        self.assertEqual(after["active_release"], "soak-r1")
        self.assertEqual(after["atlas_db"]["meta_rows"], 1)

    def test_rollback_restores_the_prior_release_and_state(self):
        _, target = self.deployment()
        target.install("soak-r1")
        target.write("seed", "1")
        prior = target.snapshot()
        backup_id = target.backup()
        target.upgrade("soak-r2")
        upgraded = target.snapshot()
        self.assertEqual(upgraded["active_release"], "soak-r2")
        self.assertEqual(upgraded["atlas_db"]["logical_sha256"], prior["atlas_db"]["logical_sha256"])
        target.rollback(backup_id)
        after = target.snapshot()
        self.assertEqual(after["active_release"], "soak-r1")
        self.assertEqual(after["status"], "ready")
        self.assertEqual(after, prior)
        self.assertEqual(state_digest(after), state_digest(prior))

    def test_uninstall_preserves_data_and_then_reports_not_installed(self):
        _, target = self.deployment()
        target.install("soak-r1")
        target.write("keep", "me")
        before = target.snapshot()
        target.uninstall()
        after = target.snapshot()
        self.assertIsNone(after["active_release"])
        self.assertEqual(after["status"], "uninstalled")
        self.assertEqual(after["atlas_db"], before["atlas_db"])  # data/config preserved
        for operation in (target.uninstall, lambda: target.write("k", "v")):
            with self.assertRaises(DeliveryError) as caught:
                operation()
            self.assertEqual(getattr(caught.exception, "code", None), "NOT_INSTALLED")
        target.install("soak-r3")  # reinstall over preserved data
        self.assertEqual(target.snapshot()["active_release"], "soak-r3")

    def test_write_requires_string_key_and_value(self):
        _, target = self.deployment()
        target.install("soak-r1")
        for key, value in (("", "v"), ("k", 5), (None, "v"), ("k", None)):
            with self.assertRaises(DeliveryError):
                target.write(key, value)
        self.assertEqual(target.snapshot()["atlas_db"]["meta_rows"], 0)

    def test_backup_without_a_database_fails_safely(self):
        _, target = self.deployment()
        with self.assertRaises(DeliveryError):
            target.backup()
        target.install("soak-r1")
        with self.assertRaises(DeliveryError):
            target.restore("b-20260101T000000.000000Z-deadbeef")

    def test_fault_injected_upgrade_rolls_back_to_the_prior_release(self):
        previous = os.environ.get("ATLAS_DELIVERY_TEST_MODE")
        os.environ["ATLAS_DELIVERY_TEST_MODE"] = "1"
        self.addCleanup(self.restore_env, previous)
        _, target = self.deployment()
        target.install("soak-r1")
        target.write("seed", "1")
        prior = target.snapshot()
        with self.assertRaises(TransitionError) as caught:
            target.upgrade("soak-fault-r2", fault="after_cutover")
        recovery = caught.exception.recovery
        self.assertEqual(recovery["status"], "rolled_back")
        self.assertEqual(recovery["active_release"], "soak-r1")
        self.assertEqual(target.snapshot(), prior)
        self.assertEqual(state_digest(target.snapshot()), state_digest(prior))


class SmokePlanWiringTests(AdapterTestCase):
    def test_builds_a_short_smoke_plan_wired_to_real_target_and_clock(self):
        manager, _ = self.deployment()
        harness = make_real_soak_plan(self.root, self.source, manager=manager, seed=17)
        self.assertIsInstance(harness, RealSoakHarness)
        self.assertIsInstance(harness.clock, RealClock)
        self.assertIsInstance(harness.target, RealDeliveryTarget)
        self.assertIs(harness.target.manager, manager)
        self.assertIs(harness.runner.target, harness.target)
        self.assertIs(harness.runner.clock, harness.clock)
        plan = harness.plan
        self.assertEqual(plan.seed, 17)
        self.assertLess(plan.total_duration_seconds, 5.0)
        self.assertLessEqual(plan.total_duration_seconds, MAX_SMOKE_SECONDS)
        self.assertNotEqual(plan.total_duration_seconds, daily_plan().total_duration_seconds)
        self.assertEqual(
            {scenario.name for scenario in plan.scenarios},
            {"clean_install", "sustained_write", "backup_restore", "upgrade_rollback"},
        )
        self.assertAlmostEqual(
            sum(scenario.duration_seconds for scenario in plan.scenarios), plan.total_duration_seconds)
        for scenario in plan.scenarios:
            self.assertLess(scenario.duration_seconds, 1.0)
            self.assertTrue(callable(scenario.operation))

    def test_real_smoke_plan_is_seconds_long_and_seeded(self):
        plan = real_smoke_plan(seed=5)
        self.assertEqual(plan.seed, 5)
        self.assertEqual(plan.total_duration_seconds, 0.90)
        self.assertLess(plan.total_duration_seconds, smoke_plan().total_duration_seconds)
        self.assertEqual(len(plan.scenarios), 4)
        self.assertEqual(
            sum(scenario.duration_seconds for scenario in plan.scenarios), plan.total_duration_seconds)

    def test_rejects_the_24h_daily_plan(self):
        manager, _ = self.deployment()
        with self.assertRaisesRegex(DeliveryError, "non-smoke"):
            make_real_soak_plan(self.root, self.source, manager=manager, plan=daily_plan())

    def test_requires_a_temp_deployment_root(self):
        non_temp = REPO / "tmp" / "real-soak-guard"
        self.assertFalse(non_temp.is_relative_to(Path(tempfile.gettempdir()).resolve()))
        with self.assertRaisesRegex(DeliveryError, "temp directory"):
            make_real_soak_plan(non_temp, self.source)

    def test_non_temp_root_needs_an_explicit_opt_out(self):
        non_temp = REPO / "tmp" / "real-soak-guard"
        manager = SyntheticManager(non_temp, self.source, acknowledged_non_production=True)
        harness = make_real_soak_plan(
            non_temp, self.source, manager=manager, allow_non_temp_root=True)
        self.assertEqual(Path(harness.target.manager.root), non_temp.resolve())
        self.assertFalse(non_temp.exists())  # construction only: nothing ran, nothing was created

    def test_injected_manager_must_be_rooted_at_tmp_root(self):
        manager, _ = self.deployment(self.temp / "other-deployment")
        with self.assertRaisesRegex(DeliveryError, "does not match"):
            make_real_soak_plan(self.root, self.source, manager=manager)

    def test_manager_factory_receives_resolved_root_and_source(self):
        calls: list[tuple[Path, Path]] = []

        def factory(root: Path, source: Path) -> DeliveryManager:
            calls.append((root, source))
            return SyntheticManager(root, source, acknowledged_non_production=True)

        harness = make_real_soak_plan(self.root, self.source, manager_factory=factory)
        self.assertEqual(calls, [(self.root.resolve(), self.source.resolve())])
        self.assertIsInstance(harness.target.manager, DeliveryManager)
        self.assertTrue(harness.target.manager.acknowledged_non_production)
        self.assertEqual(Path(harness.target.manager.root), self.root.resolve())


class RealSmokeRunTests(AdapterTestCase):
    def run_smoke(self) -> tuple[DeliveryManager, RealSoakHarness, dict]:
        manager, _ = self.deployment()
        harness = make_real_soak_plan(self.root, self.source, manager=manager, seed=17)
        report = harness.run()
        return manager, harness, report

    def test_smoke_plan_runs_against_a_real_deployment_and_passes(self):
        manager, harness, report = self.run_smoke()
        self.assertTrue(report["passed"], report["invariants"])
        self.assertEqual(
            [item["name"] for item in report["invariants"]],
            ["no_data_loss", "rollback_restores_state", "failure_rate_below_threshold"],
        )
        self.assertTrue(all(item["passed"] for item in report["invariants"]))
        self.assertGreaterEqual(report["totals"]["attempted"], len(harness.plan.scenarios))
        self.assertEqual(report["totals"]["failed"], 0)
        self.assertEqual(report["totals"]["succeeded"], report["totals"]["attempted"])
        self.assertEqual(
            set(report["scenarios"]),
            {"clean_install", "sustained_write", "backup_restore", "upgrade_rollback"},
        )
        attempted = 0
        for name, scenario in report["scenarios"].items():
            attempted += scenario["attempted"]
            self.assertEqual(scenario["error_codes"], {}, name)
            if scenario["attempted"]:
                self.assertGreater(scenario["latency_seconds"]["mean"], 0.0, name)
        self.assertEqual(attempted, report["totals"]["attempted"])
        # RealClock: the plan can only end after its wall-clock budget elapsed.
        self.assertGreaterEqual(report["virtual_duration_seconds"], harness.plan.total_duration_seconds)
        self.assertLess(harness.plan.total_duration_seconds, 5.0)
        self.assertEqual(json.loads(json.dumps(report)), report)

    def test_round_robin_rng_exercises_every_scenario_and_leaves_artifacts(self):
        manager, _ = self.deployment()
        harness = make_real_soak_plan(self.root, self.source, manager=manager, rng=RoundRobinRng())
        report = harness.run()
        self.assertTrue(report["passed"], report["invariants"])
        for name, scenario in report["scenarios"].items():
            self.assertGreater(scenario["attempted"], 0, name)
            self.assertEqual(scenario["error_codes"], {}, name)
        snapshot = harness.target.snapshot()
        self.assertIsNotNone(snapshot["active_release"])
        self.assertEqual(snapshot["status"], "ready")
        # Artifacts follow from the attempts actually made (the run is real-clock:
        # a pathological first cycle could end the loop early, which is still a pass).
        if report["scenarios"]["sustained_write"]["attempted"]:
            self.assertGreater(snapshot["atlas_db"]["meta_rows"], 0)
        if report["scenarios"]["backup_restore"]["attempted"] or \
                report["scenarios"]["upgrade_rollback"]["attempted"]:
            self.assertTrue(list((manager.root / "backups").glob("b-*")))
        self.assertGreater(len(list((manager.root / "releases").iterdir())), 0)

    def test_smoke_run_leaves_a_consistent_real_deployment(self):
        manager, harness, _ = self.run_smoke()
        status = manager.status()
        self.assertTrue(status["installed"])
        self.assertEqual(status["status"], "ready")
        self.assertIsNotNone(status["active_release"])
        self.assertEqual(status["database"]["logical_sha256"],
                         harness.target.snapshot()["atlas_db"]["logical_sha256"])
        self.assertIsNotNone(harness.target.snapshot()["atlas_db"]["logical_sha256"])

    def test_invariants_pass_again_when_the_saved_report_is_re_read(self):
        _, harness, report = self.run_smoke()
        self.assertTrue(harness.runner.assert_passed()["passed"])
        path = self.temp / "soak-report.json"
        harness.runner.save_report(path)
        self.assertEqual(read_json(path), report)

    def test_real_target_operations_are_pure_protocol(self):
        # The same operations also drive a fake target: no manager-specific coupling
        # beyond the optional next_release_id() allocator.
        clock = FakeClock()
        target = FakeDeliveryTarget(clock=clock)
        runner = SoakRunner(target, clock=clock)
        report = runner.run(real_smoke_plan(seed=17))
        self.assertTrue(report["passed"], report["invariants"])
        self.assertGreater(report["totals"]["attempted"], 0)
        self.assertIsNotNone(target.snapshot()["release"])


class OpsSmokeTests(AdapterTestCase):
    def test_operation_callables_are_named_for_the_report(self):
        plan = real_smoke_plan()
        names = {scenario.operation.__name__ for scenario in plan.scenarios}
        self.assertEqual(
            names,
            {"op_real_clean_install", "op_real_write", "op_real_backup_restore", "op_real_upgrade_rollback"},
        )
        # every operation works cleanly against the real adapter on an empty root
        _, target = self.deployment()
        rng = random.Random(17)
        for scenario in plan.scenarios:
            scenario.operation(target, rng)
        self.assertIsNotNone(target.snapshot()["release"])
        self.assertGreater(target.snapshot()["atlas_db"]["meta_rows"], 0)


if __name__ == "__main__":
    unittest.main()