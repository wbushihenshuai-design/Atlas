"""P05 launcher: per-OS detection, isolated launch, endpoint poll, own-process
cleanup. Fake subprocess/clock; no real browser launched."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from services.browser.launcher import BrowserLauncher, detect_candidates, find_executable
from services.browser.profile import BrowserError


def _win(base: str, rel: str) -> Path:
    """Windows candidate path joined the way detect_candidates joins it.

    ``Path(r"C:\\PF\\...")`` is a single filename on POSIX, so expectations must
    build with "/" to keep these tests cross-platform.
    """
    return Path(base) / rel


def test_detect_windows_candidates():
    env = {"ProgramFiles": r"C:\PF", "ProgramFiles(x86)": r"C:\PF86", "LOCALAPPDATA": r"C:\Local"}
    candidates = detect_candidates("Windows", env)
    assert _win(r"C:\PF", "Google/Chrome/Application/chrome.exe") in candidates
    assert any("msedge" in str(p) for p in candidates)


def test_detect_linux_candidates():
    assert Path("/usr/bin/chromium") in detect_candidates("Linux", {})


def test_detect_darwin_candidates():
    assert any("Google Chrome" in str(p) for p in detect_candidates("Darwin", {}))


def test_find_executable_picks_first_existing():
    env = {"ProgramFiles": r"C:\PF", "ProgramFiles(x86)": r"C:\PF86", "LOCALAPPDATA": ""}
    target = _win(r"C:\PF86", "Google/Chrome/Application/chrome.exe")
    assert find_executable("Windows", env, exists=lambda p: p == target) == target


def test_find_executable_none_raises():
    with pytest.raises(BrowserError) as exc:
        find_executable("Linux", {}, exists=lambda p: False)
    assert exc.value.code == "BROWSER_UNAVAILABLE"


class FakeProcess:
    """Child stand-in that records every reclaim step (terminate/wait/kill)."""

    def __init__(self, *, ignore_terminate: bool = False):
        self.terminated = False
        self.killed = False
        self.waited = 0
        self._ignore_terminate = ignore_terminate

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        self.waited += 1
        if self._ignore_terminate and not self.killed:
            raise subprocess.TimeoutExpired(cmd="chromium", timeout=timeout)
        return 0

    def kill(self):
        self.killed = True


def test_stop_reaps_child_and_escalates_when_sigterm_is_ignored():
    """A terminated-but-unreaped child is a zombie for the life of the service.

    VM202 browser acceptance showed ``kill -0 <pid>`` still answering after close,
    so ``stop()`` must wait for the child and kill it if SIGTERM is ignored.
    """
    process = FakeProcess(ignore_terminate=True)
    launcher = BrowserLauncher(popen=lambda args: process)
    launcher._process = process

    launcher.stop()

    assert process.terminated is True
    assert process.killed is True          # escalated after the ignored SIGTERM
    assert process.waited >= 2             # waited for both terminate and kill


def test_launch_builds_isolated_args(tmp_path):
    captured = {}
    process = FakeProcess()

    def fake_popen(args):
        captured["args"] = args
        return process

    BrowserLauncher(popen=fake_popen).launch("/usr/bin/chromium", tmp_path / "p")
    args = captured["args"]
    assert args[0] == "/usr/bin/chromium"
    assert "--remote-debugging-port=0" in args
    assert f"--user-data-dir={tmp_path / 'p'}" in args


def test_wait_endpoint_polls_until_ready(tmp_path):
    clock = {"t": 0.0}
    calls = {"n": 0}

    def sleep(dt):
        clock["t"] += dt
        calls["n"] += 1
        if calls["n"] == 2:
            (tmp_path / "DevToolsActivePort").write_text("9222\n/devtools/browser/x\n", encoding="utf-8")

    launcher = BrowserLauncher(sleep=sleep, monotonic=lambda: clock["t"])
    port, ws_path = launcher.wait_endpoint(tmp_path, timeout=15)
    assert port == 9222
    assert ws_path == "/devtools/browser/x"


def test_wait_endpoint_timeout(tmp_path):
    clock = {"t": 0.0}

    def sleep(dt):
        clock["t"] += dt

    launcher = BrowserLauncher(sleep=sleep, monotonic=lambda: clock["t"])
    with pytest.raises(BrowserError) as exc:
        launcher.wait_endpoint(tmp_path, timeout=0.1)
    assert exc.value.code == "CDP_PORT_UNAVAILABLE"


def test_stop_terminates_only_own_process():
    process = FakeProcess()
    launcher = BrowserLauncher(popen=lambda args: process)
    launcher.launch("/x", "/tmp/p")
    launcher.stop()
    assert process.terminated is True
    launcher.stop()  # idempotent
