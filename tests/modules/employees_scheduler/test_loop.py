"""spec §5.4 R8/R9/R10/R21/R22/R26 + B5/B8 regression: memory-only flows, joints, slots, finalize."""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

from services.employees.loop import (
    FLOW_CODE,
    FLOW_RESEARCH,
    MAX_FIX_ROUNDS,
    MAX_ROUND,
    LoopController,
    PendingReports,
    SlotPool,
    TaskStopped,
    classify_stop_reason,
    plan_loop,
    worth_checking,
)
from services.employees.models import EmployeeError
from services.employees.workspace import HELD_MERGE_REPLY, Workspace


def full_plan(**overrides):
    kwargs = dict(writes_code=True, commands_enabled=True, test_command=["true"], reviewer_available=True)
    kwargs.update(overrides)
    return plan_loop(**kwargs)


def passed_check(command, *, cwd, timeout_seconds, stop=None):
    async def run():
        return {"state": "passed", "returncode": 0, "output_tail": "ok", "summary": "测试通过"}
    return run()


def failed_check(command, *, cwd, timeout_seconds, stop=None):
    async def run():
        return {"state": "failed", "returncode": 1, "output_tail": "1 failed", "summary": "测试没过：1 failed"}
    return run()


class PlanTests(unittest.TestCase):
    def test_plan_decided_at_dispatch_moment(self):
        plan = full_plan()
        self.assertEqual(plan.flow, FLOW_CODE)
        self.assertTrue(plan.test_on)
        self.assertTrue(plan.review_on)
        no_commands = full_plan(commands_enabled=False)
        self.assertFalse(no_commands.test_on)
        self.assertIn("没开「能跑命令」", no_commands.test_off_reason)
        no_command = full_plan(test_command=None)
        self.assertFalse(no_command.test_on)
        self.assertIn("系统不猜", no_command.test_off_reason)
        research = plan_loop(research=True, reviewer_available=True)
        self.assertEqual(research.flow, FLOW_RESEARCH)
        self.assertFalse(research.test_on)
        self.assertTrue(research.review_on)
        plain = plan_loop()
        self.assertEqual(plain.flow, "")
        self.assertFalse(plain.test_on)
        self.assertFalse(plain.review_on)
        no_reviewer = full_plan(reviewer_available=False)
        self.assertFalse(no_reviewer.review_on)
        self.assertIn("模型没配好", no_reviewer.review_off_reason)

    def test_flow_cap_from_three_times(self):
        self.assertEqual(full_plan(timeouts=(0, 0, 0)).total_cap_seconds, 45 * 60)
        self.assertIsNone(full_plan(timeouts=(0, 300, 0)).total_cap_seconds)
        self.assertIsNone(plan_loop().total_cap_seconds)

    def test_worth_checking_heuristic(self):
        self.assertFalse(worth_checking(changed_files=0, test_passed=True, open_findings=0))
        self.assertTrue(worth_checking(changed_files=1, test_passed=True, open_findings=0))
        self.assertTrue(worth_checking(changed_files=0, test_passed=False, open_findings=0))
        self.assertTrue(worth_checking(changed_files=0, test_passed=None, open_findings=2))


class SlotPoolTests(unittest.TestCase):
    def test_tickets_reserved_bypass_and_live_limit(self):
        limits = {"emp1": 1}
        pool = SlotPool(limit_for=lambda employee: limits.get(employee))

        async def scenario():
            ticket = await pool.acquire("emp1", "t1")
            self.assertEqual(ticket, ("reserved", 1))
            self.assertEqual(pool.held("emp1"), 1)
            bypass = await pool.acquire("emp2", "t2")  # no limit configured → bypass
            self.assertEqual(bypass, ("bypass", None))
            waiter = asyncio.create_task(pool.acquire("emp1", "t3"))
            await asyncio.sleep(0.01)
            self.assertFalse(waiter.done())  # 排着的不占线程
            limits["emp1"] = 2  # 改员工卡上限现读
            pool.release("emp1", "t1")
            self.assertEqual(await waiter, ("reserved", 2))
            pool.release("emp1", "t3")
            self.assertEqual(pool.held("emp1"), 0)
        asyncio.run(scenario())

    def test_stopped_queued_task_ends_promptly_at_front(self):
        pool = SlotPool(limit_for=lambda employee: 1)

        async def scenario():
            await pool.acquire("emp1", "t1")
            waiter = asyncio.create_task(pool.acquire("emp1", "t2"))
            await asyncio.sleep(0.01)
            self.assertTrue(pool.stop_waiting("t2"))
            with self.assertRaises(TaskStopped):
                await asyncio.wait_for(waiter, 1)
            pool.release("emp1", "t1")
            # t1 released; a new task still gets the slot normally.
            ticket = await pool.acquire("emp1", "t3")
            self.assertEqual(ticket[0], "reserved")
            pool.release("emp1", "t3")
        asyncio.run(scenario())

    def test_default_parallel_is_five(self):
        pool = SlotPool()

        async def scenario():
            tickets = [await pool.acquire("emp1", f"t{i}") for i in range(5)]
            self.assertTrue(all(ticket == ("reserved", 5) for ticket in tickets))
            waiter = asyncio.create_task(pool.acquire("emp1", "t5"))
            await asyncio.sleep(0.01)
            self.assertFalse(waiter.done())
            pool.release("emp1", "t0")
            await asyncio.wait_for(waiter, 1)
            for index in range(1, 6):
                pool.release("emp1", f"t{index}")
        asyncio.run(scenario())


class LoopLifecycleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "project"
        self.home.mkdir()
        (self.home / "main.py").write_text("broken\n", encoding="utf-8")
        self.workspace = Workspace(self.home, self.base / "ws", "worker")
        self.controller = LoopController()

    def tearDown(self):
        self._tmp.cleanup()

    def submit(self, plan=None):
        return self.controller.submit(root_task_id="task-1", employee_id="worker",
                                      plan=plan or full_plan(), workspace=self.workspace)

    def test_memory_only_restart_does_not_resume(self):
        self.submit()
        restarted = LoopController()
        self.assertIsNone(restarted.get("task-1"))
        self.assertEqual(restarted.active_loops(), [])
        with self.assertRaises(EmployeeError):
            restarted._active("task-1")

    def test_submit_locks_code_workspace_and_finalize_unlocks_once(self):
        loop = self.submit()
        self.assertTrue(self.workspace.locked)
        self.assertEqual(self.workspace.merge(), HELD_MERGE_REPLY)
        self.assertEqual(loop.stage, "test")
        self.assertTrue(self.controller.claim_finalize("task-1"))
        self.assertFalse(self.controller.claim_finalize("task-1"))  # 收尾只一次
        self.assertFalse(self.workspace.locked)
        self.assertEqual(len(self.controller.notifications), 1)
        reports = self.controller.pending.view_pending()
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["root_task_id"], "task-1")

    def test_joints_order_test_before_release_take_after(self):
        events = []
        self.submit()

        async def worker(loop):
            events.append("execute")
            self.workspace.read_original("main.py", round_no=loop.round_no)
            self.workspace.write_file("files/main.py", "fixed\n", round_no=loop.round_no)
            return {"handback": "改好了", "test_command": ["true"]}

        async def reviewer(loop):
            events.append("review")
            return "结论：过\n发现：\n    无\n做完没有：成\n"

        def build_copy(loop):
            events.append("copy")
            return self.workspace.build_test_copy(self.base / f"copy-r{loop.round_no}")

        async def scenario():
            await self.controller.execute_task("task-1", worker)
            self.assertEqual(self.controller.slots.held("worker"), 1)
            await self.controller.test_step("task-1", test_command=["true"], run_check=passed_check,
                                            build_copy=build_copy)
            events.append("test")
            self.assertEqual(self.controller.slots.held("worker"), 1)  # 测试步还占名额
            self.controller.release_slot("task-1")
            events.append("release")
            self.assertEqual(self.controller.slots.held("worker"), 0)
            decision = await self.controller.take("task-1", reviewer=reviewer)
            events.append("take")
            self.assertEqual(decision, "finalize")
        asyncio.run(scenario())
        self.assertEqual(events, ["execute", "copy", "test", "release", "review", "take"])

    def test_same_root_id_and_workspace_across_fix_rounds(self):
        loop = self.submit()
        seen = []

        async def worker(loop):
            seen.append((loop.root_task_id, loop.round_no, id(loop.workspace)))
            self.workspace.read_original("main.py", round_no=loop.round_no)
            self.workspace.write_file("files/main.py", f"round{loop.round_no}\n", round_no=loop.round_no)
            return {"handback": f"第{loop.round_no}轮"}

        async def scenario():
            await self.controller.execute_task("task-1", worker)
            await self.controller.test_step("task-1", test_command=["true"], run_check=failed_check,
                                            build_copy=lambda l: self.base / f"c{l.round_no}")
            self.controller.release_slot("task-1")
            self.assertEqual(await self.controller.take("task-1"), "fix")
            await self.controller.execute_task("task-1", worker)
            await self.controller.test_step("task-1", test_command=["true"], run_check=failed_check,
                                            build_copy=lambda l: self.base / f"c{l.round_no}")
            self.controller.release_slot("task-1")
            self.assertEqual(await self.controller.take("task-1"), "fix")
            await self.controller.execute_task("task-1", worker)
            await self.controller.test_step("task-1", test_command=["true"], run_check=failed_check,
                                            build_copy=lambda l: self.base / f"c{l.round_no}")
            self.controller.release_slot("task-1")
            self.assertEqual(await self.controller.take("task-1"), "finalize")
        asyncio.run(scenario())
        self.assertEqual(loop.fix_rounds, MAX_FIX_ROUNDS)
        self.assertEqual(loop.round_no, 3)
        self.assertTrue(all(root == "task-1" for root, _, _ in seen))
        self.assertEqual(len({ws for _, _, ws in seen}), 1)  # 同编号同工作间
        self.assertIn("改满2轮", loop.remainder)  # 改满还没全过也交回写明还剩什么
        self.assertIn("1 failed", loop.remainder)
        reports = self.controller.pending.view_pending()
        self.assertEqual(reports[0]["state"], "failed")

    def test_review_rejection_fix_then_pass(self):
        self.submit()
        replies = iter(["结论：不过\n发现：\n    还有问题\n", "结论：过\n发现：\n    改好了\n"])

        async def worker(loop):
            self.workspace.read_original("main.py", round_no=loop.round_no)
            self.workspace.write_file("files/main.py", "fixed\n", round_no=loop.round_no)
            return {"handback": "改"}

        async def reviewer(loop):
            return next(replies)

        async def scenario():
            await self.controller.execute_task("task-1", worker)
            await self.controller.test_step("task-1", test_command=["true"], run_check=passed_check,
                                            build_copy=lambda l: self.base / f"c{l.round_no}")
            self.controller.release_slot("task-1")
            self.assertEqual(await self.controller.take("task-1", reviewer=reviewer), "fix")
            self.assertEqual(self.controller.get("task-1").round_no, 2)
            await self.controller.execute_task("task-1", worker)
            await self.controller.test_step("task-1", test_command=["true"], run_check=passed_check,
                                            build_copy=lambda l: self.base / f"c{l.round_no}")
            self.controller.release_slot("task-1")
            self.assertEqual(await self.controller.take("task-1", reviewer=reviewer), "finalize")
        asyncio.run(scenario())
        self.assertTrue(self.controller.get("task-1").finalized)

    def test_review_rounds_capped_at_nine_with_remainder(self):
        self.submit()

        async def worker(loop):
            self.workspace.read_original("main.py", round_no=loop.round_no)
            self.workspace.write_file("files/main.py", "x\n", round_no=loop.round_no)
            return {"handback": "改"}

        async def reviewer(loop):
            return "结论：不过\n发现：\n    一直有问题\n"

        async def scenario():
            for _ in range(MAX_ROUND):
                await self.controller.execute_task("task-1", worker)
                await self.controller.test_step("task-1", test_command=["true"], run_check=passed_check,
                                                build_copy=lambda l: self.base / f"c{l.round_no}")
                self.controller.release_slot("task-1")
                decision = await self.controller.take("task-1", reviewer=reviewer)
                if decision == "finalize":
                    break
        asyncio.run(scenario())
        loop = self.controller.get("task-1")
        self.assertTrue(loop.finalized)
        self.assertEqual(loop.round_no, MAX_ROUND)
        self.assertIn("核对9轮", loop.remainder)

    def test_worth_checking_skips_review_when_no_evidence(self):
        self.submit()

        async def worker(loop):
            return {"handback": "没改任何东西"}

        async def reviewer(loop):
            raise AssertionError("reviewer must not be called when not worth checking")

        async def scenario():
            await self.controller.execute_task("task-1", worker)
            await self.controller.test_step("task-1", test_command=["true"], run_check=passed_check,
                                            build_copy=lambda l: self.base / f"c{l.round_no}")
            self.controller.release_slot("task-1")
            decision = await self.controller.take(
                "task-1", reviewer=reviewer,
                evidence={"changed_files": 0, "test_passed": True, "open_findings": 0},
            )
            self.assertEqual(decision, "finalize")
        asyncio.run(scenario())

    def test_no_test_command_never_builds_copy_or_guesses(self):
        plan = full_plan(test_command=None)
        self.assertFalse(plan.test_on)
        self.assertIn("系统不猜", plan.test_off_reason)
        self.submit(plan=plan)

        async def worker(loop):
            return {"handback": "改好了"}

        async def scenario():
            await self.controller.execute_task("task-1", worker)
            result = await self.controller.test_step("task-1", test_command=None, run_check=passed_check,
                                                     build_copy=lambda l: self.base / "unused")
            self.assertIsNone(result)
            self.controller.release_slot("task-1")
            decision = await self.controller.take("task-1", reviewer=None)
            self.assertEqual(decision, "wait")  # 等核对员，不占名额
        asyncio.run(scenario())
        self.assertFalse((self.base / "unused").exists())
        self.assertEqual(self.controller.slots.held("worker"), 0)

    def test_real_test_copy_pipeline(self):
        # Integration: the fresh copy carries her change, so the test outcome flips.
        self.submit()
        from services.employees.testing import run_check

        command = [sys.executable, "-c",
                   "import pathlib,sys; sys.exit(0 if pathlib.Path('main.py').read_text()=='fixed\\n' else 1)"]

        async def worker(loop):
            self.workspace.read_original("main.py", round_no=loop.round_no)
            self.workspace.write_file("files/main.py", "fixed\n", round_no=loop.round_no)
            return {"handback": "改好了", "test_command": command}

        async def reviewer(loop):
            return "结论：过\n发现：\n    副本里测试通过\n做完没有：成\n"

        async def scenario():
            result = await self.controller.execute_task("task-1", worker)
            check = await self.controller.test_step(
                "task-1", test_command=result["test_command"], run_check=run_check,
                build_copy=lambda l: self.workspace.build_test_copy(self.base / f"real-r{l.round_no}"),
                timeout_seconds=30,
            )
            self.assertEqual(check["state"], "passed")
            self.controller.release_slot("task-1")
            self.assertEqual(await self.controller.take("task-1", reviewer=reviewer), "finalize")
        asyncio.run(scenario())


class InterruptTests(unittest.TestCase):
    def setUp(self):
        self.controller = LoopController()

    def test_first_interrupt_true_then_false_and_reason_classes(self):
        self.controller.submit(root_task_id="t1", employee_id="worker", plan=full_plan())
        self.assertTrue(self.controller.interrupt("t1", reason="owner", actor="主人"))
        self.assertFalse(self.controller.interrupt("t1", reason="owner"))
        loop = self.controller.get("t1")
        self.assertEqual(loop.stop_reason, "owner")
        self.assertIn("主人", loop.stop_detail)
        self.assertEqual(classify_stop_reason("all"), "all")
        self.assertEqual(classify_stop_reason("me"), "me")
        self.assertEqual(classify_stop_reason("被停下"), "other")

    def test_interrupt_without_id_stops_all_running_flows(self):
        for index in range(3):
            self.controller.submit(root_task_id=f"t{index}", employee_id="worker", plan=full_plan())
        self.controller.claim_finalize("t2")
        self.assertTrue(self.controller.interrupt(reason="all"))
        self.assertTrue(self.controller.get("t0").stopped)
        self.assertTrue(self.controller.get("t1").stopped)
        self.assertFalse(self.controller.interrupt(reason="all"))  # nothing active left

    def test_review_only_stop_does_not_stop_the_flow(self):
        self.controller.submit(root_task_id="t1", employee_id="worker", plan=full_plan())
        self.assertTrue(self.controller.interrupt_review("t1"))
        loop = self.controller.get("t1")
        self.assertFalse(loop.stopped)
        self.assertTrue(loop.review_interrupted)

        async def scenario():
            decision = await self.controller.take("t1")
            self.assertEqual(decision, "finalize")
        asyncio.run(scenario())
        self.assertIn("核对那件被单独停下", loop.remainder)

    def test_stop_detail_names_the_step(self):
        self.controller.submit(root_task_id="t1", employee_id="worker", plan=full_plan())
        loop = self.controller.get("t1")
        loop.stage, loop.round_no = "review", 2
        self.controller.interrupt("t1", reason="me")
        self.assertEqual(loop.stop_detail, "核对员看第2轮")
        self.controller.submit(root_task_id="t2", employee_id="worker", plan=full_plan())
        loop2 = self.controller.get("t2")
        loop2.stage, loop2.round_no = "fix", 2
        self.controller.interrupt("t2")
        self.assertEqual(loop2.stop_detail, "阿工改第2轮")


class PendingReportTests(unittest.TestCase):
    def test_terminal_only_dedup_view_gate_and_idempotent_mark(self):
        pending = PendingReports()
        with self.assertRaises(EmployeeError):
            pending.add({"root_task_id": "t1", "state": "running"})  # status 瞥一眼不算
        report = {"root_task_id": "t1", "state": "succeeded", "output": "done"}
        self.assertTrue(pending.add(report))
        self.assertFalse(pending.add(dict(report)))  # 说过一次就算交代到了
        with self.assertRaises(EmployeeError):
            pending.report(["t1"])  # 禁止跳过 view_pending 直接汇报
        with self.assertRaises(EmployeeError):
            pending.mark_reported(["t1"])
        viewed = pending.view_pending()
        self.assertEqual(len(viewed), 1)
        self.assertEqual(pending.report(["t1"]), [report])
        self.assertEqual(pending.mark_reported(["t1"]), ["t1"])
        self.assertEqual(pending.mark_reported(["t1"]), [])  # 幂等
        self.assertEqual(pending.view_pending(), [])
        self.assertFalse(pending.add(dict(report)))  # 清掉之后不再出现
        with self.assertRaises(EmployeeError):
            pending.mark_reported(["never-seen"])  # 凭空标记未查看任务


if __name__ == "__main__":
    unittest.main()