"""spec §5.4 R1/R2/R20 + B2/B3/B4/B9/B16 regression: dispatch resolution and timeout matrix."""
from __future__ import annotations

import unittest

from services.employees.dispatch import (
    DISPATCH_META_RULE,
    FIXED_TIMEOUTS,
    FLOW_TOTAL_CAP_SECONDS,
    KIND_TIMEOUTS,
    TEMP_BARE_TIMEOUT,
    TEMP_ROLE_TIMEOUT,
    DispatchQuota,
    batch_item_timeouts,
    default_timeout_for,
    flow_total_cap,
    loop_test_timeout,
    mask_who,
    normalize_timeout,
    resolve_dispatch_target,
    resolve_timeout,
    review_timeout,
    should_switch_to_background,
    team_snapshot,
    wait_seconds,
)
from services.employees.models import EmployeeCard, EmployeeError
from services.employees.repository import EmployeeRepository


def card(employee_id: str, name: str, *, role: str = "tester", kind: str = "work",
         custom: bool = True, model_ref: str = "m", status: str = "active") -> dict:
    return {"employee_id": employee_id, "name": name, "role": role, "kind": kind,
            "custom": custom, "model_ref": model_ref, "status": status, "removed_at": None}


class TimeoutMatrixTests(unittest.TestCase):
    def test_fixed_role_and_custom_kind_defaults(self):
        # spec B2 (0x24f0331a): scout180/worker300/analyst240/monitor600/reviewer240.
        self.assertEqual(FIXED_TIMEOUTS, {"scout": 180, "worker": 300, "analyst": 240, "monitor": 600, "reviewer": 240})
        self.assertEqual(KIND_TIMEOUTS, {"view": 180, "work": 300, "review": 240})
        for role, seconds in FIXED_TIMEOUTS.items():
            self.assertEqual(default_timeout_for(card(role, role, role=role, custom=False)), seconds)
        for kind, seconds in KIND_TIMEOUTS.items():
            self.assertEqual(default_timeout_for(card("c", "自定义", kind=kind)), seconds)
        self.assertEqual(default_timeout_for(None, role="临时角色"), TEMP_ROLE_TIMEOUT)
        self.assertEqual(default_timeout_for(None, role=None), TEMP_BARE_TIMEOUT)
        self.assertEqual(TEMP_ROLE_TIMEOUT, 180)
        self.assertEqual(TEMP_BARE_TIMEOUT, 300)

    def test_normalize_timeout_bad_values_mean_not_written(self):
        # spec R20: positive integers (300.0 counts); 0/negative/fraction/string/bool → 0, never an error.
        self.assertEqual(normalize_timeout(300), 300)
        self.assertEqual(normalize_timeout(300.0), 300)
        for bad in (0, -5, 1.5, "300", True, False, None, [], {}):
            self.assertEqual(normalize_timeout(bad), 0)
        self.assertEqual(resolve_timeout(card("w", "阿工", role="worker", custom=False), 0), 300)
        self.assertEqual(resolve_timeout(card("w", "阿工", role="worker", custom=False), "900"), 300)
        self.assertEqual(resolve_timeout(card("w", "阿工", role="worker", custom=False), 900.0), 900)

    def test_flow_total_cap_any_written_uncapped_else_45_minutes(self):
        # spec B2: 三个时间写任一个整条不封顶；都没写整条最长 45 分钟.
        self.assertIsNone(flow_total_cap([600, 0, 0]))
        self.assertIsNone(flow_total_cap([0, 0, 240.0]))
        self.assertEqual(flow_total_cap([0, None, "x"]), FLOW_TOTAL_CAP_SECONDS)
        self.assertEqual(FLOW_TOTAL_CAP_SECONDS, 45 * 60)

    def test_batch_outer_times_are_per_item_defaults(self):
        outer = {"timeout_seconds": 600, "test_seconds": 300, "review_seconds": 240}
        item = {"timeout_seconds": 900}
        merged = batch_item_timeouts(outer, item)
        self.assertEqual(merged, {"timeout_seconds": 900, "test_seconds": 300, "review_seconds": 240})
        self.assertEqual(batch_item_timeouts(outer, {})["timeout_seconds"], 600)

    def test_loop_test_and_review_and_wait_defaults(self):
        # spec R20 (0x24df81e7): max(config 1~600 default 300, min(supervisor, 600)).
        self.assertEqual(loop_test_timeout(None, None, None), 300)
        self.assertEqual(loop_test_timeout(None, 120, 500), 500)
        self.assertEqual(loop_test_timeout(None, 120, 900), 600)
        self.assertEqual(loop_test_timeout(None, 9999, 100), 300)  # bad config → 300
        self.assertEqual(loop_test_timeout(450, 120, 100), 450)  # task value wins
        # review: max(supervisor, reviewer default, code 300 / research 420).
        self.assertEqual(review_timeout(100, 100), 300)
        self.assertEqual(review_timeout(100, 100, research=True), 420)
        self.assertEqual(review_timeout(800, 100), 800)
        # wait 1~600, bad → DEFAULT_WAIT; no_wait_cap lifts the ceiling.
        self.assertEqual(wait_seconds(0), 30)
        self.assertEqual(wait_seconds(900), 600)
        self.assertEqual(wait_seconds(900, no_wait_cap=True), 900)

    def test_foreground_wait_switches_to_background(self):
        # spec B4: user message or ~9 minutes unfinished → background.
        self.assertTrue(should_switch_to_background(1, user_message_arrived=True))
        self.assertTrue(should_switch_to_background(9 * 60, user_message_arrived=False))
        self.assertFalse(should_switch_to_background(60, user_message_arrived=False))


class ResolveDispatchTargetTests(unittest.TestCase):
    def setUp(self):
        self.repository = EmployeeRepository()
        self.repository.seed_fixed_roster(default_model_ref="default-model")

    def roster(self):
        return self.repository.list_employees()

    def test_id_first_then_case_insensitive_name_unique_only(self):
        roster = self.roster()
        by_id = resolve_dispatch_target(roster, employee="worker")
        self.assertEqual(by_id.target["employee_id"], "worker")
        self.assertEqual(by_id.timeout_seconds, 300)
        by_name = resolve_dispatch_target(roster, employee="阿工")
        self.assertEqual(by_name.target["employee_id"], "worker")
        # 编号优先：一个与名字相同的编号先按编号解析.
        self.repository.create_employee(EmployeeCard(
            employee_id="阿工", name="别人", role="tester", skills=(), model_ref="m"))
        mixed = resolve_dispatch_target(self.roster(), employee="阿工")
        self.assertEqual(mixed.target["employee_id"], "阿工")

    def test_ambiguous_name_returns_none_with_candidates(self):
        for index in (1, 2):
            self.repository.create_employee(EmployeeCard(
                employee_id=f"dup{index}", name="同名", role="tester", skills=(), model_ref="m"))
        resolution = resolve_dispatch_target(self.roster(), employee="同名")
        self.assertIsNone(resolution.target)
        self.assertEqual({item["employee_id"] for item in resolution.candidates}, {"dup1", "dup2"})
        self.assertIsNotNone(resolution.rejection_reason)
        missing = resolve_dispatch_target(self.roster(), employee="不存在")
        self.assertIsNone(missing.target)
        self.assertFalse(missing.resolved)

    def test_role_only_maps_to_fixed_employee(self):
        resolution = resolve_dispatch_target(self.roster(), role="scout")
        self.assertEqual(resolution.target["employee_id"], "scout")
        self.assertEqual(resolution.timeout_seconds, 180)
        monitor = resolve_dispatch_target(self.roster(), role="monitor")
        self.assertEqual(monitor.timeout_seconds, 600)

    def test_unknown_role_and_bare_are_temporary(self):
        temp = resolve_dispatch_target(self.roster(), role="文案写手", role_prompt="你写文案")
        self.assertIsNone(temp.target)
        self.assertEqual(temp.temporary["kind"], "work")
        self.assertEqual(temp.temporary["persona"], "你写文案")
        self.assertEqual(temp.timeout_seconds, 180)
        bare = resolve_dispatch_target(self.roster())
        self.assertEqual(bare.temporary["persona"], "执行员")
        self.assertEqual(bare.timeout_seconds, 300)

    def test_reviewer_refused_when_her_effective_model_is_not_configured(self):
        # spec R2 (0x24dfeacc): 拒派核对员给原因，按她真正会用的那家判断.
        repository = EmployeeRepository()
        repository.seed_fixed_roster(default_model_ref="")
        resolution = resolve_dispatch_target(repository.list_employees(), role="reviewer")
        self.assertIsNone(resolution.target)
        self.assertIn("的模型没配好（", resolution.rejection_reason)
        self.assertIn("没有换成别的模型，这件活没派。", resolution.rejection_reason)
        # Her own configured ref rescues her even without a default.
        repository.update_card_fields("reviewer", {})  # no-op keeps card
        with repository._lock:
            repository._db.execute("UPDATE employee_cards SET model_ref='her-own' WHERE employee_id='reviewer'")
        own = resolve_dispatch_target(repository.list_employees(), role="reviewer")
        self.assertIsNotNone(own.target)
        # A configured default also rescues her.
        configured = EmployeeRepository()
        configured.seed_fixed_roster(default_model_ref="default-model")
        rescued = resolve_dispatch_target(configured.list_employees(), role="reviewer")
        self.assertIsNotNone(rescued.target)
        self.assertEqual(rescued.timeout_seconds, 240)

    def test_removed_and_paused_employees_do_not_resolve(self):
        self.repository.create_employee(EmployeeCard(
            employee_id="gone", name="已删", role="tester", skills=(), model_ref="m"))
        self.repository.remove_employee("gone")
        self.repository.set_employee_status("scout", "paused")
        self.assertIsNone(resolve_dispatch_target(self.roster(), employee="已删").target)
        self.assertIsNone(resolve_dispatch_target(self.roster(), role="scout").target)

    def test_one_resolver_shared_by_batch(self):
        # spec R2: 单个派/整批派/当场等共用一份 — batch resolves each item with the same function.
        roster = self.roster()
        batch = [resolve_dispatch_target(roster, employee=name) for name in ("小探", "阿工", "核对员")]
        self.assertEqual([item.target["employee_id"] for item in batch], ["scout", "worker", "reviewer"])
        self.assertEqual([item.timeout_seconds for item in batch], [180, 300, 240])


class QuotaAndMetaRuleTests(unittest.TestCase):
    def test_meta_rule_text_is_the_dispatch_criterion(self):
        # spec R1 (0x24e13b23/0x24e13f13).
        self.assertIn("需要我", DISPATCH_META_RULE)
        self.assertIn("不需要就派", DISPATCH_META_RULE)
        self.assertIn("只是举例", DISPATCH_META_RULE)
        self.assertIn("一起派", DISPATCH_META_RULE)
        self.assertIn("不要串行", DISPATCH_META_RULE)

    def test_batch_and_turn_limits_dispatch_nothing(self):
        quota = DispatchQuota(batch_limit=2, turn_limit=3)
        quota.begin_turn()
        with self.assertRaisesRegex(EmployeeError, "错误: 一批最多 2 件，一件都没派。"):
            quota.check_batch(3)
        quota.consume(2)
        with self.assertRaisesRegex(EmployeeError, "错误: 这一轮已经派了"):
            quota.consume(2)
        self.assertEqual(quota.turn_count, 2)
        quota.consume(1)
        quota.begin_turn()
        self.assertEqual(quota.turn_count, 0)
        quota.consume(3)

    def test_team_snapshot_waiting_not_busy_and_names_by_id(self):
        cards = [card("worker", "阿工", role="worker", custom=False)]
        runs = [
            {"run_id": "r1", "parent_run_id": "root", "employee_id": "worker", "state": "running"},
            {"run_id": "r2", "parent_run_id": "root", "employee_id": "worker", "state": "waiting_approval"},
            {"run_id": "r3", "parent_run_id": "root", "employee_id": "temp1", "state": "queued"},
            {"run_id": "root", "parent_run_id": None, "employee_id": None, "state": "running"},
        ]
        snapshot = team_snapshot(cards, runs, recorded_names={"temp1": "临时帮手"})
        self.assertEqual(snapshot["busy"], 2)  # running + queued; waiting excluded
        names = {entry["name"] for entry in snapshot["cards"]}
        self.assertIn("临时帮手", names)
        self.assertEqual(mask_who("一二三四五六七八九十一二三四五六七八九十-extra"), "一二三四五六七八九十一二三四五六七八九…")
        self.assertEqual(len(mask_who("x" * 50)), 20)


if __name__ == "__main__":
    unittest.main()