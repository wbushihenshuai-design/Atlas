"""Per-OS browser launcher (P05): detect installed Chromium, launch an isolated
session, wait for the ephemeral CDP endpoint, and reclaim only our own process.

Detection/launch/poll/cleanup logic is injectable and unit-tested with fakes; a
real-browser run is a separate acceptance gate (needs permission). We never touch
a personal profile and never fall back to a fixed debugging port.
"""
from __future__ import annotations

import os
import platform
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from services.browser.profile import BrowserError, launch_args, read_devtools_endpoint

#: Grace period for a graceful SIGTERM before SIGKILL when reclaiming our child.
#: Chromium usually exits in well under a second; this only bounds a stuck one.
STOP_GRACE_SECONDS = 5.0


def detect_candidates(system: str | None = None, env: dict[str, str] | None = None) -> list[Path]:
    system = system or platform.system()
    env = env if env is not None else os.environ
    candidates: list[Path | None] = []
    if system == "Windows":
        pf = env.get("ProgramFiles", r"C:\Program Files")
        pf86 = env.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local = env.get("LOCALAPPDATA", "")
        candidates = [
            Path(pf) / "Google/Chrome/Application/chrome.exe",
            Path(pf86) / "Google/Chrome/Application/chrome.exe",
            Path(local) / "Google/Chrome/Application/chrome.exe" if local else None,
            Path(pf) / "Microsoft/Edge/Application/msedge.exe",
            Path(pf86) / "Microsoft/Edge/Application/msedge.exe",
        ]
    elif system == "Darwin":
        candidates = [
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
            Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
        ]
    else:  # Linux / other POSIX
        candidates = [Path(p) for p in (
            "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/microsoft-edge",
        )]
    return [c for c in candidates if c is not None]


def find_executable(system: str | None = None, env: dict[str, str] | None = None,
                    exists: Callable[[Path], bool] | None = None) -> Path:
    check = exists or (lambda p: Path(p).exists())
    for candidate in detect_candidates(system, env):
        if check(candidate):
            return candidate
    raise BrowserError("BROWSER_UNAVAILABLE", "no installed Chromium/Chrome/Edge found")


class BrowserLauncher:
    def __init__(self, *, popen: Callable[..., Any] | None = None,
                 sleep: Callable[[float], None] | None = None,
                 monotonic: Callable[[], float] | None = None):
        self._popen = popen or subprocess.Popen
        self._sleep = sleep or time.sleep
        self._monotonic = monotonic or time.monotonic
        self._process: Any = None

    def launch(self, executable: str | Path, profile_dir: str | Path, *, headless: bool = False) -> Any:
        args = [str(executable)] + launch_args(profile_dir, headless=headless)
        self._process = self._popen(args)
        return self._process

    def wait_endpoint(self, profile_dir: str | Path, *, timeout: float = 15.0) -> tuple[int, str]:
        deadline = self._monotonic() + timeout
        while self._monotonic() < deadline:
            try:
                return read_devtools_endpoint(profile_dir)
            except BrowserError as exc:
                if not exc.retryable:
                    raise
                self._sleep(0.05)
        raise BrowserError("CDP_PORT_UNAVAILABLE",
                           "browser did not expose DevToolsActivePort in time", retryable=True)

    def stop(self) -> None:
        """Reclaim only the process we launched (never unrelated browsers).

        ``terminate()`` alone leaves a zombie: the child is dead but nobody reaped
        it, so ``kill -0 <pid>`` keeps answering for the lifetime of this service
        (observed on VM202 during browser acceptance). Waiting here reaps it, and a
        browser that ignores SIGTERM gets killed after ``STOP_GRACE_SECONDS`` so a
        stuck renderer cannot pin the process slot forever.
        """
        process, self._process = self._process, None
        if process is None:
            return
        try:
            process.terminate()
        except Exception:  # noqa: BLE001 - best-effort cleanup of our own child
            pass
        try:
            process.wait(timeout=STOP_GRACE_SECONDS)
        except Exception:  # noqa: BLE001 - still alive (or no wait support)
            try:
                process.kill()
                process.wait(timeout=STOP_GRACE_SECONDS)
            except Exception:  # noqa: BLE001 - nothing more we can do here
                pass
