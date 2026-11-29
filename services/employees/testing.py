"""Test execution semantics from spec §5.4 R10/R11 (0x24dfac56/0x24deecc9/0x24e0064f).

The system never guesses a test command (a guessed pytest could run the full suite for
an hour): commands come from the task or the worker, empty means none. run_check returns
{state, returncode, output_tail(last 40 lines), summary} and looks at the stop flag every
0.25 seconds.
"""
from __future__ import annotations

import asyncio
import os
import shlex
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

# CHECK_STATES: the original names the constant but does not enumerate it; these are the
# atlas states (documented as a contract choice in services/employees/README.md).
CHECK_STATES = ("passed", "failed", "timeout", "stopped", "error")
OUTPUT_TAIL_LINES = 40
POLL_INTERVAL = 0.25


def resolve_test_command(task: dict[str, Any] | None, worker_handback: dict[str, Any] | None) -> list[str] | None:
    """spec §5.4 R11: only task/worker supplied commands; no command → None (never guessed)."""
    for source in (task or {}, worker_handback or {}):
        command = source.get("test_command")
        if isinstance(command, str) and command.strip():
            return _split_command(command)
        if isinstance(command, (list, tuple)) and command:
            return [str(item) for item in command]
    return None


def _split_command(command: str) -> list[str]:
    return shlex.split(command, posix=(os.name != "nt"))


async def _kill_tree(process: asyncio.subprocess.Process) -> None:
    """spec §5.4 R18: stop the whole tree, children included (POSIX process group; Windows taskkill /T)."""
    if process.returncode is not None:
        return
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()
    else:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True)
        if process.returncode is None:
            process.kill()
    try:
        await asyncio.wait_for(process.wait(), 5)
    except (TimeoutError, asyncio.TimeoutError):
        pass


async def run_check(
    command: list[str] | str,
    *,
    cwd: str | Path,
    timeout_seconds: float,
    stop: asyncio.Event | None = None,
) -> dict[str, Any]:
    """Run one test command inside the (test copy) cwd and report the structured result."""
    argv = _split_command(command) if isinstance(command, str) else [str(item) for item in command]
    if not argv:
        raise ValueError("run_check needs a command from the task/worker; the system does not guess one")
    started = time.monotonic()
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, cwd=str(cwd), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=(os.name == "posix"),
        )
    except (FileNotFoundError, PermissionError, OSError) as exc:
        return {"state": "error", "returncode": None, "output_tail": "",
                "summary": f"测试命令没起来：{type(exc).__name__}"}
    output_task = asyncio.create_task(process.stdout.read())
    state = "failed"
    try:
        while True:
            if stop is not None and stop.is_set():
                await _kill_tree(process)
                state = "stopped"
                break
            if time.monotonic() - started >= timeout_seconds:
                await _kill_tree(process)
                state = "timeout"
                break
            try:
                await asyncio.wait_for(process.wait(), POLL_INTERVAL)
                state = "passed" if process.returncode == 0 else "failed"
                break
            except (TimeoutError, asyncio.TimeoutError):
                continue
    finally:
        if process.returncode is None:
            await _kill_tree(process)
        output = await output_task
    text = output.decode("utf-8", errors="replace")
    lines = text.splitlines()
    tail = lines[-OUTPUT_TAIL_LINES:]
    returncode = process.returncode
    summary = {
        "passed": f"测试通过（returncode=0，输出{len(lines)}行）。",
        "failed": f"测试没过（returncode={returncode}，输出{len(lines)}行）。",
        "timeout": f"测试超时被停（{timeout_seconds:g}s，输出{len(lines)}行）。",
        "stopped": f"测试按请求停下（输出{len(lines)}行）。",
    }[state]
    return {"state": state, "returncode": returncode, "output_tail": "\n".join(tail), "summary": summary}