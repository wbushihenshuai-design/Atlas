"""spec §5.4 R1/B4/B7/B9/B15 regression at the orchestrator seam: parallel batch,
foreground→background wait, continue, all-or-nothing quotas, restart reminders."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from services.employees.dispatch import DispatchQuota
from services.employees.models import BudgetExceeded, EmployeeError
from services.employees.orchestrator import EmployeeOrchestrator
from services.employees.repository import EmployeeRepository
from tests.modules.employees_scheduler.helpers import (
    FakeModel, add_employee, budget, child_spec, never_tool, provider_for, root_spec, text_round,
)


class BatchParallelTests(unittest.TestCase):
    def test_batch_dispatches_all_at_once_not_serially(self):
        async def scenario():
            started = 0
            all_started = asyncio.Event()
            runs_at_first_start = []

            def probe(service, root_id):
                async def run():
                    nonlocal started
                    started += 1
                    if started == 1:
                        runs_at_first_start.append(len(service.repository.list_runs(root_id)))
                    if started == 3:
                        all_started.set()
                    await asyncio.wait_for(all_started.wait(), 2)
                return run

            names = ("a", "b", "c")
            repository = EmployeeRepository()
            service = EmployeeOrchestrator(repository, FakeModel({}), provider_for(*names), never_tool)
            for name in names:
                add_employee(service, name)
            root = service.create_root(root_spec(max_concurrency=3))
            model = FakeModel({name: [[probe(service, root["run_id"]), *text_round(name)]] for name in names})
            service.model = model
            result = await service.execute_children(root["run_id"], [child_spec(name) for name in names])
            self.assertEqual(result["counts"], {"succeeded": 3})
            # All three children existed before the first one started (一次一起派，不要串行).
            self.assertEqual(runs_at_first_start, [4])
            await service.aclose()
        asyncio.run(scenario())

    def test_batch_limit_exceeded_dispatches_nothing(self):
        async def scenario():
            model = FakeModel({"w": [text_round("ok")]})
            service = EmployeeOrchestrator(EmployeeRepository(), model, provider_for("w"), never_tool)
            add_employee(service, "w")
            root = service.create_root(root_spec())
            with self.assertRaisesRegex(EmployeeError, "错误: 一批最多 2 件，一件都没派。"):
                await service.execute_children(root["run_id"], [child_spec("w") for _ in range(3)], batch_limit=2)
            self.assertEqual(len(service.repository.list_runs(root["run_id"])), 1)  # root only
            self.assertEqual(model.calls["w"], 0)
            await service.aclose()
        asyncio.run(scenario())

    def test_turn_quota_exceeded_dispatches_nothing(self):
        async def scenario():
            model = FakeModel({"w": [text_round("ok")]})
            service = EmployeeOrchestrator(EmployeeRepository(), model, provider_for("w"), never_tool)
            add_employee(service, "w")
            quota = DispatchQuota(batch_limit=10, turn_limit=2)
            quota.begin_turn()
            root = service.create_root(root_spec())
            await service.execute_children(root["run_id"], [child_spec("w"), child_spec("w")], quota=quota)
            root2 = service.create_root(root_spec())
            with self.assertRaisesRegex(EmployeeError, "错误: 这一轮已经派了"):
                await service.execute_children(root2["run_id"], [child_spec("w")], quota=quota)
            self.assertEqual(len(service.repository.list_runs(root2["run_id"])), 1)
            quota.begin_turn()
            await service.execute_children(root2["run_id"], [child_spec("w")], quota=quota)
            await service.aclose()
        asyncio.run(scenario())


class ForegroundWaitTests(unittest.TestCase):
    def test_wait_timeout_leaves_branches_running_in_background(self):
        async def scenario():
            async def slow():
                await asyncio.sleep(0.25)

            model = FakeModel({"w": [[slow, *text_round("late")]]})
            service = EmployeeOrchestrator(EmployeeRepository(), model, provider_for("w"), never_tool)
            add_employee(service, "w")
            root = service.create_root(root_spec())
            child = service.create_child(root["run_id"], child_spec("w"))
            await service.start(root["run_id"])
            partial = await service.wait(root["run_id"], timeout=0.05)
            self.assertEqual(partial["state"], "running")  # root not finalized
            self.assertEqual(service.repository.get_run(child["run_id"])["state"], "running")
            self.assertGreaterEqual(service.health()["owned_tasks"], 1)
            final = await service.wait(root["run_id"])
            self.assertEqual(final["state"], "succeeded")
            self.assertEqual(final["results"][0]["output"], "late")
            await service.aclose()
        asyncio.run(scenario())


class ContinueTests(unittest.TestCase):
    def test_continue_requires_positive_integer_seconds(self):
        async def scenario():
            model = FakeModel({"w": [text_round("done"), text_round("more")]})
            service = EmployeeOrchestrator(EmployeeRepository(), model, provider_for("w"), never_tool)
            add_employee(service, "w")
            root = service.create_root(root_spec())
            result = await service.execute_children(root["run_id"], [child_spec("w", child_budget=budget(steps=4))])
            child_id = result["results"][0]["run_id"]
            for bad in (None, 0, -3, 1.5, "300", True):
                with self.assertRaises(EmployeeError) as caught:
                    service.continue_run(child_id, bad)
                self.assertEqual(str(caught.exception),
                                 "Error: continue 要写 timeout_seconds（正整数秒）：从现在起再给多久；时限没有变。")
            self.assertEqual(service.repository.get_run(child_id)["attempt"], 1)  # 时限没有变
            await service.aclose()
        asyncio.run(scenario())

    def test_continue_same_id_same_workspace_new_attempt(self):
        async def scenario():
            model = FakeModel({"w": [text_round("done"), text_round("more")]})
            service = EmployeeOrchestrator(EmployeeRepository(), model, provider_for("w"), never_tool)
            add_employee(service, "w")
            root = service.create_root(root_spec())
            result = await service.execute_children(root["run_id"], [child_spec("w", child_budget=budget(steps=4))])
            child_id = result["results"][0]["run_id"]
            before = service.repository.get_run(child_id)
            continued = service.continue_run(child_id, 300.0)
            self.assertEqual(continued["run_id"], child_id)  # 编号不变
            self.assertEqual(continued["workspace_id"], before["workspace_id"])  # 原工作间
            self.assertEqual(continued["attempt"], 2)
            self.assertEqual(continued["state"], "queued")
            await service.start(root["run_id"])
            final = await service.wait(root["run_id"])
            self.assertEqual(final["state"], "succeeded")
            self.assertEqual(final["results"][0]["output"], "more")
            await service.aclose()
        asyncio.run(scenario())

    def test_continue_after_restart_says_process_gone(self):
        async def scenario():
            model = FakeModel({"w": [text_round("done")]})
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "employees.db"
                first = EmployeeOrchestrator(EmployeeRepository(path), model, provider_for("w"), never_tool)
                add_employee(first, "w")
                root = first.create_root(root_spec())
                result = await first.execute_children(root["run_id"], [child_spec("w")])
                child_id = result["results"][0]["run_id"]
                await first.aclose()
                second = EmployeeOrchestrator(EmployeeRepository(path), model, provider_for("w"), never_tool)
                with self.assertRaises(EmployeeError) as caught:
                    second.continue_run(child_id, 300)
                self.assertEqual(str(caught.exception),
                                 "要接着做的那件活的过程已经不在了（重启过或太早被淘汰），这件没做；要做就重新派一件。")
                await second.aclose()
                first.repository.close()
                second.repository.close()
        asyncio.run(scenario())

    def test_continue_without_remaining_budget_refused(self):
        async def scenario():
            model = FakeModel({"w": [text_round("done")]})
            service = EmployeeOrchestrator(EmployeeRepository(), model, provider_for("w"), never_tool)
            add_employee(service, "w")
            root = service.create_root(root_spec())
            result = await service.execute_children(root["run_id"], [child_spec("w", child_budget=budget(steps=1))])
            child_id = result["results"][0]["run_id"]
            with self.assertRaises(BudgetExceeded):
                service.continue_run(child_id, 300)
            await service.aclose()
        asyncio.run(scenario())


class RestartReminderTests(unittest.TestCase):
    def test_interrupted_runs_surface_as_reminders_until_retried(self):
        async def scenario():
            started = asyncio.Event()

            async def block():
                started.set()
                await asyncio.Event().wait()

            model = FakeModel({"w": [[block], text_round("later")]})
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "employees.db"
                first = EmployeeOrchestrator(EmployeeRepository(path), model, provider_for("w"), never_tool)
                add_employee(first, "w")
                root = first.create_root(root_spec())
                child = first.create_child(root["run_id"], child_spec("w"))
                await first.start(root["run_id"])
                await asyncio.wait_for(started.wait(), 1)
                await first.aclose()
                second = EmployeeOrchestrator(EmployeeRepository(path), model, provider_for("w"), never_tool)
                reminders = second.repository.restart_reminders()
                self.assertIn(child["run_id"], {item["run_id"] for item in reminders})
                second.retry(child["run_id"])
                second.retry(root["run_id"])
                self.assertEqual(second.repository.restart_reminders(), [])
                await second.start(root["run_id"])
                result = await second.wait(root["run_id"])
                self.assertEqual(result["state"], "succeeded")
                await second.aclose()
                first.repository.close()
                second.repository.close()
        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()