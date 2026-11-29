"""P17: soak framework smoke — fake target, virtual clock, no real 24h run.

The 24h daily_plan() is only structurally asserted here; executing it against
a real deployment is a deployment activity, never a test.
"""
from __future__ import annotations

import json
import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
DELIVERY = Path(__file__).resolve().parents[3] / "delivery"
if str(DELIVERY) not in sys.path:
    sys.path.insert(0, str(DELIVERY))

from atlasctl import DeliveryError, read_json  # noqa: E402
from soak import (  # noqa: E402
    FakeClock,
    FakeDeliveryTarget,
    RealClock,
    SoakFault,
    SoakPlan,
    SoakRunner,
    SoakScenario,
    daily_plan,
    op_write,
    smoke_plan,
)


def make_runner(target_factory=FakeDeliveryTarget, seed=17, **runner_kwargs):
    """Fresh virtual clock + fake target + runner; everything deterministic."""
    clock = FakeClock()
    target = target_factory(clock=clock)
    runner = SoakRunner(target, clock=clock, **runner_kwargs)
    return runner, target, clock


class SmokePlanTests(unittest.TestCase):
    def test_smoke_plan_passes_all_invariants(self):
        runner, target, _ = make_runner()
        report = runner.run(smoke_plan())
        self.assertTrue(report["passed"])
        self.assertEqual(
            [item["name"] for item in report["invariants"]],
            ["no_data_loss", "rollback_restores_state", "failure_rate_below_threshold"],
        )
        self.assertTrue(all(item["passed"] for item in report["invariants"]))
        self.assertGreater(report["totals"]["attempted"], 0)
        self.assertEqual(report["totals"]["failed"], 0)
        self.assertEqual(report["totals"]["succeeded"], report["totals"]["attempted"])
        self.assertGreater(report["virtual_duration_seconds"], 0.0)
        self.assertIsNotNone(target.snapshot()["release"])
        self.assertGreater(len(target.snapshot()["data"]), 0)

    def test_metrics_collected_per_scenario(self):
        runner, _, _ = make_runner()
        report = runner.run(smoke_plan())
        self.assertEqual(
            set(report["scenarios"]),
            {"clean_install", "sustained_write", "backup_restore", "upgrade_rollback"},
        )
        total = 0
        for name, scenario in report["scenarios"].items():
            self.assertEqual(scenario["attempted"], scenario["succeeded"] + scenario["failed"])
            self.assertGreater(scenario["attempted"], 0, name)
            latency = scenario["latency_seconds"]
            self.assertGreater(latency["min"], 0.0)
            self.assertLessEqual(latency["min"], latency["mean"])
            self.assertLessEqual(latency["mean"], latency["max"])
            self.assertLessEqual(latency["p95"], latency["max"])
            self.assertEqual(scenario["error_codes"], {})
            total += scenario["attempted"]
        self.assertEqual(total, report["totals"]["attempted"])
        # weight 4 of 9: the write scenario dominates the interleaved mix
        self.assertGreater(
            report["scenarios"]["sustained_write"]["attempted"],
            report["scenarios"]["clean_install"]["attempted"],
        )

    def test_report_json_serializable(self):
        runner, _, _ = make_runner()
        report = runner.run(smoke_plan())
        self.assertEqual(json.loads(json.dumps(report)), report)

    def test_save_report_atomic_json(self):
        runner, _, _ = make_runner()
        report = runner.run(smoke_plan())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "soak-report.json"
            runner.save_report(path)
            self.assertEqual(read_json(path), report)

    def test_assert_passed_returns_report(self):
        runner, _, _ = make_runner()
        runner.run(smoke_plan())
        self.assertTrue(runner.assert_passed()["passed"])

    def test_report_before_run_rejected(self):
        runner = SoakRunner(FakeDeliveryTarget())
        with self.assertRaises(DeliveryError):
            runner.report()


class InvariantDetectionTests(unittest.TestCase):
    def test_data_loss_fails_no_data_loss(self):
        class LossyTarget(FakeDeliveryTarget):
            def restore(self, backup_id):
                super().restore(backup_id)
                if self.data:
                    self.data.pop(sorted(self.data)[0])  # silently loses one key

        runner, _, _ = make_runner(target_factory=LossyTarget)
        report = runner.run(smoke_plan())
        self.assertFalse(report["passed"])
        invariants = {item["name"]: item for item in report["invariants"]}
        self.assertFalse(invariants["no_data_loss"]["passed"])
        self.assertNotEqual(
            invariants["no_data_loss"]["detail"]["before_sha256"],
            invariants["no_data_loss"]["detail"]["after_sha256"],
        )
        self.assertTrue(invariants["rollback_restores_state"]["passed"])
        self.assertTrue(invariants["failure_rate_below_threshold"]["passed"])
        with self.assertRaises(DeliveryError):
            runner.assert_passed()

    def test_bad_rollback_fails_rollback_invariant(self):
        class BadRollbackTarget(FakeDeliveryTarget):
            def rollback(self, backup_id):
                current = self.release
                super().rollback(backup_id)
                self.release = current  # keeps the post-upgrade release

        runner, _, _ = make_runner(target_factory=BadRollbackTarget)
        report = runner.run(smoke_plan())
        self.assertFalse(report["passed"])
        invariants = {item["name"]: item for item in report["invariants"]}
        self.assertFalse(invariants["rollback_restores_state"]["passed"])
        self.assertNotEqual(
            invariants["rollback_restores_state"]["detail"]["prior_sha256"],
            invariants["rollback_restores_state"]["detail"]["after_sha256"],
        )
        self.assertTrue(invariants["no_data_loss"]["passed"])
        self.assertTrue(invariants["failure_rate_below_threshold"]["passed"])

    def test_high_failure_rate_fails_threshold(self):
        def factory(clock):
            return FakeDeliveryTarget(clock=clock, failure_rate=0.5, seed=3)

        runner, _, _ = make_runner(target_factory=factory)
        report = runner.run(smoke_plan())
        self.assertFalse(report["passed"])
        invariants = {item["name"]: item for item in report["invariants"]}
        failure = invariants["failure_rate_below_threshold"]
        self.assertFalse(failure["passed"])
        self.assertGreater(failure["detail"]["failure_rate"], 0.05)
        self.assertGreater(report["totals"]["failed"], 0)
        codes = report["scenarios"]["sustained_write"]["error_codes"]
        self.assertIn("INJECTED_TRANSIENT", codes)
        self.assertGreater(codes["INJECTED_TRANSIENT"], 0)

    def test_missing_protocol_fails_state_invariants(self):
        plan = SoakPlan([SoakScenario("noop", 1.0, lambda target, rng: None, 1.0)], 1.0, seed=5)
        runner = SoakRunner(object(), clock=FakeClock())
        report = runner.run(plan)
        self.assertFalse(report["passed"])
        invariants = {item["name"]: item for item in report["invariants"]}
        self.assertFalse(invariants["no_data_loss"]["passed"])
        self.assertIn("snapshot", invariants["no_data_loss"]["detail"]["missing_protocol"])
        self.assertFalse(invariants["rollback_restores_state"]["passed"])
        self.assertTrue(invariants["failure_rate_below_threshold"]["passed"])
        self.assertGreater(report["totals"]["attempted"], 0)

    def test_operation_error_codes_recorded(self):
        def broken(target, rng):
            raise SoakFault("BROKEN_STEP", "synthetic broken operation")

        plan = SoakPlan([SoakScenario("broken", 0.05, broken, 1.0)], 0.05, seed=1)
        runner = SoakRunner(FakeDeliveryTarget(), clock=FakeClock())
        report = runner.run(plan)
        scenario = report["scenarios"]["broken"]
        self.assertEqual(scenario["error_codes"], {"BROKEN_STEP": report["totals"]["attempted"]})
        self.assertEqual(scenario["error_samples"]["BROKEN_STEP"], "synthetic broken operation")
        self.assertEqual(scenario["succeeded"], 0)
        self.assertFalse(report["passed"])

    def test_unexpected_exception_code_falls_back_to_type_name(self):
        def boom(target, rng):
            raise ValueError("boom")

        plan = SoakPlan([SoakScenario("boom", 0.02, boom, 1.0)], 0.02, seed=1)
        runner = SoakRunner(FakeDeliveryTarget(), clock=FakeClock())
        report = runner.run(plan)
        self.assertEqual(report["scenarios"]["boom"]["error_codes"], {"ValueError": report["totals"]["attempted"]})


class DeterminismTests(unittest.TestCase):
    def test_same_seed_identical_reports(self):
        runner_a, _, _ = make_runner(seed=17)
        runner_b, _, _ = make_runner(seed=17)
        report_a = runner_a.run(smoke_plan(seed=17))
        report_b = runner_b.run(smoke_plan(seed=17))
        self.assertEqual(report_a, report_b)
        self.assertEqual(json.dumps(report_a, sort_keys=True), json.dumps(report_b, sort_keys=True))

    def test_different_seed_changes_schedule(self):
        runner_a, _, _ = make_runner(seed=17)
        runner_b, _, _ = make_runner(seed=99)
        report_a = runner_a.run(smoke_plan(seed=17))
        report_b = runner_b.run(smoke_plan(seed=99))
        self.assertNotEqual(report_a, report_b)

    def test_injected_rng_overrides_plan_seed(self):
        clock = FakeClock()
        target = FakeDeliveryTarget(clock=clock)
        runner = SoakRunner(target, clock=clock, rng=random.Random(17))
        report = runner.run(smoke_plan(seed=999))
        reference_runner, _, _ = make_runner(seed=17)
        reference = reference_runner.run(smoke_plan(seed=17))
        self.assertEqual(report["scenarios"], reference["scenarios"])
        self.assertEqual(report["totals"], reference["totals"])
        self.assertEqual(report["seed"], 999)


class PlanValidationTests(unittest.TestCase):
    def test_scenario_validation(self):
        cases = (
            {"name": "", "duration_seconds": 1.0, "operation": op_write},
            {"name": "x", "duration_seconds": 0, "operation": op_write},
            {"name": "x", "duration_seconds": -1.0, "operation": op_write},
            {"name": "x", "duration_seconds": 1.0, "operation": op_write, "weight": 0},
            {"name": "x", "duration_seconds": 1.0, "operation": "not-callable"},
        )
        for kwargs in cases:
            with self.assertRaises(DeliveryError):
                SoakScenario(**kwargs)

    def test_plan_validation(self):
        good = SoakScenario("x", 1.0, op_write)
        with self.assertRaises(DeliveryError):
            SoakPlan([], 1.0)
        with self.assertRaises(DeliveryError):
            SoakPlan([good, good], 2.0)  # duplicate scenario names
        with self.assertRaises(DeliveryError):
            SoakPlan([good], 0)
        with self.assertRaises(DeliveryError):
            SoakPlan([good], 1.0, seed="nope")
        with self.assertRaises(DeliveryError):
            SoakPlan(["not-a-scenario"], 1.0)

    def test_daily_plan_is_24h_template_not_executed(self):
        plan = daily_plan()
        self.assertEqual(plan.total_duration_seconds, 86400.0)
        self.assertEqual(sum(s.duration_seconds for s in plan.scenarios), 86400.0)
        self.assertEqual(
            {s.name for s in plan.scenarios},
            {"clean_install", "sustained_write", "upgrade", "backup_restore", "rollback_recovery"},
        )
        for scenario in plan.scenarios:
            self.assertAlmostEqual(scenario.weight, scenario.duration_seconds / 3600.0)
            self.assertTrue(callable(scenario.operation))
        # structure only: this test never executes the 24h plan


class ClockTests(unittest.TestCase):
    def test_fake_clock_advances_and_rejects_negative(self):
        clock = FakeClock()
        self.assertEqual(clock.now(), 0.0)
        clock.advance(1.5)
        self.assertEqual(clock.now(), 1.5)
        with self.assertRaises(DeliveryError):
            clock.advance(-0.1)

    def test_real_clock_advance_is_noop(self):
        clock = RealClock()
        before = clock.now()
        clock.advance(3600.0)
        self.assertLess(clock.now() - before, 1.0)

    def test_min_tick_guarantees_progress_without_target_clock(self):
        clock = FakeClock()
        target = FakeDeliveryTarget()  # no clock wired: operations cost zero virtual time
        runner = SoakRunner(target, clock=clock)
        report = runner.run(smoke_plan())
        self.assertTrue(report["passed"])
        self.assertGreater(report["totals"]["attempted"], 0)
        for scenario in report["scenarios"].values():
            self.assertEqual(scenario["latency_seconds"]["min"], runner.min_tick)
            self.assertEqual(scenario["latency_seconds"]["max"], runner.min_tick)


if __name__ == "__main__":
    unittest.main()
