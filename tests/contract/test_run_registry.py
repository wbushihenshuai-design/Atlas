import asyncio
import unittest

from services.run.events import EventLog
from services.run.registry import RunCancelled, RunRegistry, RunState


class RunRegistryTests(unittest.TestCase):
    def test_state_machine_and_terminal_guards(self):
        async def run():
            registry = RunRegistry()
            record = await registry.create()
            await registry.transition(record.run_id, RunState.RUNNING)
            await registry.transition(record.run_id, RunState.SUCCEEDED)
            self.assertTrue(registry.get(record.run_id).terminal)
            with self.assertRaises(ValueError):
                await registry.transition(record.run_id, RunState.RUNNING)
        asyncio.run(run())

    def test_cancel_is_idempotent_and_cancels_attached_task(self):
        async def run():
            registry = RunRegistry()
            record = await registry.create()
            await registry.transition(record.run_id, RunState.RUNNING)
            task = asyncio.create_task(asyncio.sleep(60))
            registry.attach_task(record.run_id, task)
            await registry.cancel(record.run_id)
            await registry.cancel(record.run_id)
            self.assertEqual(registry.get(record.run_id).state, RunState.CANCELLING)
            with self.assertRaises(asyncio.CancelledError):
                await task
            with self.assertRaises(RunCancelled):
                registry.throw_if_cancelled(record.run_id)
            await registry.mark_cancelled(record.run_id)
            self.assertEqual(registry.get(record.run_id).state, RunState.CANCELLED)
        asyncio.run(run())

    def test_late_attachment_is_cancelled_immediately(self):
        async def run():
            registry = RunRegistry()
            record = await registry.create()
            await registry.transition(record.run_id, RunState.RUNNING)
            await registry.cancel(record.run_id)
            task = asyncio.create_task(asyncio.sleep(60))
            registry.attach_task(record.run_id, task)
            with self.assertRaises(asyncio.CancelledError):
                await task
        asyncio.run(run())


class EventLogTests(unittest.TestCase):
    def test_sequences_and_replay(self):
        async def run():
            log = EventLog(max_replay_per_run=3)
            for i in range(5):
                await log.publish("run_1", "delta", {"i": i})
            self.assertEqual(log.next_seq("run_1"), 6)
            events = log.replay("run_1", after_seq=2)
            self.assertEqual([e["seq"] for e in events], [3, 4, 5])
            self.assertEqual([e["payload"]["i"] for e in events], [2, 3, 4])
            self.assertTrue(all(e["schema_version"] == 1 for e in events))
        asyncio.run(run())

    def test_subscribe_replays_then_receives_live_event(self):
        async def run():
            log = EventLog(heartbeat_sec=0.05)
            await log.publish("run_1", "delta", {"n": 1})
            received = []

            async def consume():
                async for event in log.subscribe("run_1", after_seq=0):
                    received.append(event)
                    if len(received) >= 2:
                        return

            task = asyncio.create_task(consume())
            await asyncio.sleep(0.01)
            await log.publish("run_1", "done", {})
            await asyncio.wait_for(task, 1)
            self.assertEqual([e["type"] for e in received], ["delta", "done"])
            self.assertEqual([e["seq"] for e in received], [1, 2])
        asyncio.run(run())

    def test_idle_subscription_emits_heartbeat(self):
        async def run():
            log = EventLog(heartbeat_sec=0.01)

            async def consume():
                async for event in log.subscribe("run_empty"):
                    return event

            event = await asyncio.wait_for(consume(), 0.2)
            self.assertEqual(event["type"], "heartbeat")
            self.assertEqual(event["run_id"], "run_empty")
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
