from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path

from services.employees.models import BudgetExceeded, ChildSpec, EmployeeError, PermissionDenied
from services.employees.orchestrator import EmployeeOrchestrator
from services.employees.provider import StaticModelProvider
from services.employees.repository import EmployeeRepository
from tests.modules.employees_scheduler.helpers import (
    FakeModel, add_employee, budget, child_spec, never_tool, provider_for, root_spec, text_round,
)


class EmployeeOrchestratorTests(unittest.TestCase):
    def test_parallel_timestamps_concurrency_and_employee_cards(self):
        async def scenario():
            active = 0
            maximum = 0
            started = []

            def probe():
                async def run():
                    nonlocal active, maximum
                    active += 1
                    maximum = max(maximum, active)
                    started.append(time.monotonic())
                    await asyncio.sleep(0.06)
                    active -= 1
                return run

            names = ("worker_a", "worker_b", "worker_c")
            model = FakeModel({name: [[probe(), *text_round(name)]] for name in names})
            service = EmployeeOrchestrator(
                EmployeeRepository(), model, provider_for(*names), never_tool, max_concurrency=8,
            )
            for name in names:
                add_employee(service, name)
            root = service.create_root(root_spec(max_concurrency=2))
            before = time.monotonic()
            result = await service.execute_children(root["run_id"], [child_spec(name) for name in names])
            elapsed = time.monotonic() - before
            self.assertEqual(maximum, 2)
            self.assertGreaterEqual(elapsed, 0.11)
            self.assertLess(elapsed, 1.0)
            self.assertEqual(result["counts"], {"succeeded": 3})
            for branch in result["results"]:
                self.assertIsNotNone(branch["started_at"])
                self.assertGreaterEqual(branch["finished_at"], branch["started_at"])
                card = service.repository.get_employee(branch["employee_id"])
                self.assertIsNone(card["current_run_id"])
                self.assertIn("Latest successful run", card["experience_summary"])
            self.assertEqual(service.health()["owned_tasks"], 0)
            await service.aclose()
        asyncio.run(scenario())

    def test_depth_workspace_scope_and_reservation_are_hard_limits(self):
        async def scenario():
            model = FakeModel({"worker": [text_round("ok")]})
            service = EmployeeOrchestrator(EmployeeRepository(), model, provider_for("worker"), never_tool)
            add_employee(service, "worker")
            root = service.create_root(root_spec(max_depth=1))
            spec = child_spec("worker", scopes=frozenset({"runs:write", "admin:all"}),
                              child_budget=budget(steps=6))
            child = service.create_child(root["run_id"], spec)
            self.assertEqual(child["scopes"], ["runs:write"])
            with self.assertRaises(BudgetExceeded):
                service.create_child(child["run_id"], child_spec("worker"))
            with self.assertRaises(PermissionDenied):
                service.create_child(root["run_id"], ChildSpec(
                    employee_id="worker", messages=({"role": "user", "content": "x"},),
                    scopes=frozenset(), allowed_tools=frozenset(), budget=budget(), workspace_id="ws_other",
                ))
            with self.assertRaises(BudgetExceeded):
                service.create_child(root["run_id"], child_spec("worker", child_budget=budget(steps=95)))
            service.create_child(root["run_id"], child_spec("worker", child_budget=budget(steps=94)))
            with self.assertRaises(BudgetExceeded):
                service.create_child(root["run_id"], child_spec("worker", child_budget=budget(steps=1)))
            self.assertEqual(len(service.repository.list_runs(root["run_id"])), 3)
            await service.aclose()
        asyncio.run(scenario())

    def test_tool_and_token_budget_fail_only_their_branch(self):
        async def scenario():
            calls = []
            tool_round = [
                {"type": "tool_call_start", "index": 0, "id": "call_1", "name": "echo"},
                {"type": "tool_call_delta", "index": 0, "arguments": "{}"},
                {"type": "usage", "usage": {"prompt_tokens": 2, "completion_tokens": 2}},
                {"type": "finish", "reason": "tool_calls"},
            ]
            model = FakeModel({"limited": [tool_round], "good": [text_round("done")],
                               "token_heavy": [[
                                   {"type": "delta", "text": "short"},
                                   {"type": "usage", "usage": {"prompt_tokens": 2, "completion_tokens": 100}},
                                   {"type": "finish", "reason": "stop"},
                               ]]})

            async def tool(name, args, *, run_id):
                calls.append(name)
                return "ok"

            service = EmployeeOrchestrator(
                EmployeeRepository(), model, provider_for("limited", "good", "token_heavy"), tool,
                tool_definitions=[{"name": "echo", "description": "fake", "input_schema": {"type": "object"}}],
            )
            for name in ("limited", "good", "token_heavy"):
                add_employee(service, name)
            root = service.create_root(root_spec())
            result = await service.execute_children(root["run_id"], [
                child_spec("limited", child_budget=budget(tools=0), tools=frozenset({"echo"})),
                child_spec("good"),
                child_spec("token_heavy", child_budget=budget(output_tokens=10)),
            ])
            self.assertEqual(calls, [])
            self.assertEqual(result["state"], "succeeded")
            self.assertEqual(result["counts"], {"failed": 2, "succeeded": 1})
            errors = {item["employee_id"]: item["error"]["code"] for item in result["results"] if item["error"]}
            self.assertEqual(errors, {"limited": "BUDGET_EXCEEDED", "token_heavy": "BUDGET_EXCEEDED"})
            failed_id = next(item["run_id"] for item in result["results"] if item["employee_id"] == "limited")
            failed = service.repository.get_run(failed_id)
            self.assertFalse(service.repository.succeed(failed_id, failed["attempt"], "forged success"))
            self.assertEqual(service.repository.get_run(failed_id)["state"], "failed")
            self.assertFalse(service.repository.fail(failed_id, failed["attempt"] + 1, "FORGED", "stale"))
            await service.aclose()
        asyncio.run(scenario())

    def test_wall_clock_deadline_interrupts_a_silent_model(self):
        async def scenario():
            async def silent():
                await asyncio.sleep(1)

            model = FakeModel({"slow": [[silent, *text_round("too late")]]})
            service = EmployeeOrchestrator(EmployeeRepository(), model, provider_for("slow"), never_tool)
            add_employee(service, "slow")
            root = service.create_root(root_spec())
            result = await service.execute_children(root["run_id"], [
                child_spec("slow", child_budget=budget(seconds=0.06)),
            ])
            branch = result["results"][0]
            self.assertEqual(branch["state"], "failed")
            self.assertEqual(branch["error"]["code"], "BUDGET_EXCEEDED")
            await service.aclose()
        asyncio.run(scenario())

    def test_cancellation_cascades_and_is_idempotent(self):
        async def scenario():
            both_started = asyncio.Event()
            count = 0

            async def block():
                nonlocal count
                count += 1
                if count == 2:
                    both_started.set()
                await asyncio.Event().wait()

            model = FakeModel({"a": [[block]], "b": [[block]]})
            service = EmployeeOrchestrator(EmployeeRepository(), model, provider_for("a", "b"), never_tool)
            add_employee(service, "a")
            add_employee(service, "b")
            root = service.create_root(root_spec(max_concurrency=2))
            for name in ("a", "b"):
                service.create_child(root["run_id"], child_spec(name))
            await service.start(root["run_id"])
            await asyncio.wait_for(both_started.wait(), 1)
            ids = await service.cancel(root["run_id"], "test cancellation")
            self.assertEqual(set(ids), {root["run_id"], *{run["run_id"] for run in service.repository.list_runs(root["run_id"])[1:]}})
            self.assertTrue(all(run["state"] == "cancelled" for run in service.repository.list_runs(root["run_id"])))
            again = await service.cancel(root["run_id"], "idempotent")
            self.assertEqual(set(again), set(ids))
            self.assertEqual(service.health()["owned_tasks"], 0)
            await service.aclose()
        asyncio.run(scenario())

    def test_review_rejection_recreates_only_that_branch(self):
        async def scenario():
            model = FakeModel({"author": [text_round("bad"), text_round("good")], "keeper": [text_round("keep")]})
            service = EmployeeOrchestrator(EmployeeRepository(), model, provider_for("author", "keeper"), never_tool)
            add_employee(service, "author")
            add_employee(service, "keeper")
            root = service.create_root(root_spec())
            result = await service.execute_children(root["run_id"], [
                child_spec("author", review=True), child_spec("keeper", review=True),
            ])
            self.assertEqual(result["state"], "waiting_approval")
            by_employee = {item["employee_id"]: item for item in result["results"]}
            rejected = await service.review(by_employee["author"]["run_id"], False, "reviewer", "rewrite only author")
            replacement_id = rejected["replacement_run_id"]
            self.assertIsNotNone(replacement_id)
            self.assertEqual(service.repository.get_run(by_employee["keeper"]["run_id"])["state"], "waiting_approval")
            self.assertEqual(service.repository.get_run(by_employee["keeper"]["run_id"])["attempt"], 1)
            result = await service.wait(root["run_id"])
            self.assertEqual(service.repository.get_run(replacement_id)["state"], "waiting_approval")
            await service.review(by_employee["keeper"]["run_id"], True, "reviewer")
            await service.review(replacement_id, True, "reviewer")
            result = await service.wait(root["run_id"])
            self.assertEqual(result["state"], "succeeded")
            self.assertEqual(result["counts"], {"cancelled": 1, "succeeded": 2})
            replacement = service.repository.get_run(replacement_id)
            self.assertEqual(replacement["retry_of"], by_employee["author"]["run_id"])
            self.assertEqual(replacement["output"], "good")
            self.assertEqual(service.repository.get_run(by_employee["keeper"]["run_id"])["output"], "keep")
            self.assertEqual(model.calls["keeper"], 1)
            await service.aclose()
        asyncio.run(scenario())

    def test_restart_recovers_same_run_with_new_attempt(self):
        async def scenario():
            started = asyncio.Event()

            async def first_attempt():
                started.set()
                await asyncio.Event().wait()

            model = FakeModel({"worker": [[first_attempt], text_round("recovered")]})
            provider = provider_for("worker")
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "employees.db"
                first = EmployeeOrchestrator(EmployeeRepository(path), model, provider, never_tool)
                add_employee(first, "worker")
                root = first.create_root(root_spec())
                child = first.create_child(root["run_id"], child_spec("worker"))
                await first.start(root["run_id"])
                await asyncio.wait_for(started.wait(), 1)
                await first.aclose()
                self.assertEqual(first.repository.get_run(child["run_id"])["state"], "interrupted")
                self.assertEqual(first.repository.get_run(root["run_id"])["state"], "interrupted")

                second = EmployeeOrchestrator(EmployeeRepository(path), model, provider, never_tool)
                self.assertEqual(await second.recover(), [])
                retried_child = second.retry(child["run_id"])
                second.retry(root["run_id"])
                self.assertEqual(retried_child["attempt"], 2)
                await second.start(root["run_id"])
                result = await second.wait(root["run_id"])
                self.assertEqual(result["state"], "succeeded")
                self.assertEqual(result["results"][0]["run_id"], child["run_id"])
                self.assertEqual(result["results"][0]["attempt"], 2)
                self.assertEqual(result["results"][0]["output"], "recovered")
                self.assertEqual(len(second.repository.list_runs(root["run_id"])), 2)
                await second.aclose()
                first.repository.close()
                second.repository.close()
        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
