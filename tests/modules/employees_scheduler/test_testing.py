"""spec §5.4 R10/R11 regression: run_check states, 40-line tail, 0.25s stop polling, no guessed commands."""
from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path

from services.employees.testing import (
    CHECK_STATES,
    OUTPUT_TAIL_LINES,
    POLL_INTERVAL,
    resolve_test_command,
    run_check,
)


class RunCheckTests(unittest.TestCase):
    def test_command_only_from_task_or_worker_never_guessed(self):
        self.assertIsNone(resolve_test_command({}, {}))
        self.assertIsNone(resolve_test_command(None, None))
        self.assertEqual(resolve_test_command({"test_command": ["pytest", "-q"]}, {}), ["pytest", "-q"])
        self.assertEqual(resolve_test_command({}, {"test_command": "make test"}), ["make", "test"])
        self.assertEqual(resolve_test_command({"test_command": ""}, {"test_command": None}), None)

    def test_passed_failed_and_returncode(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as directory:
                passed = await run_check([sys.executable, "-c", "print('ok')"], cwd=directory, timeout_seconds=10)
                self.assertEqual(passed["state"], "passed")
                self.assertEqual(passed["returncode"], 0)
                self.assertIn("ok", passed["output_tail"])
                self.assertIn("summary", passed)
                failed = await run_check([sys.executable, "-c", "import sys; print('bad'); sys.exit(3)"],
                                         cwd=directory, timeout_seconds=10)
                self.assertEqual(failed["state"], "failed")
                self.assertEqual(failed["returncode"], 3)
                self.assertIn("bad", failed["output_tail"])
        asyncio.run(scenario())

    def test_output_tail_keeps_last_40_lines(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as directory:
                result = await run_check(
                    [sys.executable, "-c", "print('\\n'.join(str(i) for i in range(100)))"],
                    cwd=directory, timeout_seconds=10,
                )
                lines = result["output_tail"].splitlines()
                self.assertEqual(len(lines), OUTPUT_TAIL_LINES)
                self.assertEqual(lines[0], "60")
                self.assertEqual(lines[-1], "99")
        asyncio.run(scenario())

    def test_timeout_stops_the_whole_tree(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as directory:
                started = time.monotonic()
                result = await run_check([sys.executable, "-c", "import time; time.sleep(30)"],
                                         cwd=directory, timeout_seconds=0.4)
                elapsed = time.monotonic() - started
                self.assertEqual(result["state"], "timeout")
                self.assertLess(elapsed, 5)
        asyncio.run(scenario())

    def test_stop_flag_checked_every_quarter_second(self):
        self.assertEqual(POLL_INTERVAL, 0.25)

        async def scenario():
            with tempfile.TemporaryDirectory() as directory:
                stop = asyncio.Event()

                async def stop_soon():
                    await asyncio.sleep(0.05)
                    stop.set()

                asyncio.create_task(stop_soon())
                started = time.monotonic()
                result = await run_check([sys.executable, "-c", "import time; time.sleep(30)"],
                                         cwd=directory, timeout_seconds=30, stop=stop)
                elapsed = time.monotonic() - started
                self.assertEqual(result["state"], "stopped")
                self.assertLess(elapsed, 1.5)  # noticed at the next 0.25s poll, not after 30s
        asyncio.run(scenario())

    def test_missing_command_is_error_not_guess(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as directory:
                result = await run_check(["definitely-not-a-real-program-xyz"], cwd=directory, timeout_seconds=5)
                self.assertEqual(result["state"], "error")
                self.assertIsNone(result["returncode"])
                with self.assertRaises(ValueError):
                    await run_check([], cwd=directory, timeout_seconds=5)
        asyncio.run(scenario())

    def test_check_states_cover_the_contract(self):
        self.assertEqual(set(CHECK_STATES), {"passed", "failed", "timeout", "stopped", "error"})


if __name__ == "__main__":
    unittest.main()