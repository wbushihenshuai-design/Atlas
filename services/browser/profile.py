"""Dedicated browser profile isolation + launch policy (P05, platform-agnostic).

Safety rules (Chrome 136+ remote-debugging security change):
- Automation MUST use an application-owned, non-default user-data-dir; Chrome
  ignores --remote-debugging-port against the default profile.
- Never use, copy, import, or unlock a personal browser profile.
- The debugging port is ephemeral (--remote-debugging-port=0) and read from
  DevToolsActivePort; there is NO fixed-port fallback (cross-instance takeover).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable

_SESSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class BrowserError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


def dedicated_profile_dir(base: str | Path, session_id: str) -> Path:
    """Return (and create) an application-owned profile dir for one session."""
    if not _SESSION_RE.match(session_id or ""):
        raise BrowserError("VALIDATION_FAILED", "invalid browser session id")
    root = Path(base).resolve()
    profile = (root / session_id).resolve()
    # The profile must stay strictly under the application-owned base.
    if profile == root or root not in profile.parents:
        raise BrowserError("FORBIDDEN", "browser profile must live under the application-owned base")
    profile.mkdir(parents=True, exist_ok=True)
    return profile


def assert_not_personal(profile_dir: str | Path, personal_roots: Iterable[str | Path]) -> None:
    """Refuse a profile that is, or sits inside, a known personal browser root.

    This is a guard against accidentally driving the user's real browser; it does
    not copy or read any personal data.
    """
    target = Path(profile_dir).resolve()
    for root in personal_roots:
        personal = Path(root).expanduser().resolve()
        if target == personal or personal in target.parents:
            raise BrowserError("FORBIDDEN", "refusing to use a personal browser profile")


def launch_args(profile_dir: str | Path, *, headless: bool = False) -> list[str]:
    """Chromium flags for a controlled, isolated, visible-by-default session.

    The executable path is resolved per-OS by the caller and prepended. Port 0 =
    ephemeral; the real port is read from DevToolsActivePort after launch.
    """
    args = [
        f"--user-data-dir={Path(profile_dir)}",
        "--remote-debugging-port=0",
        "--remote-debugging-address=127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
        "--metrics-recording-only",
    ]
    if headless:
        args.append("--headless=new")
    return args


def read_devtools_endpoint(profile_dir: str | Path) -> tuple[int, str]:
    """Read (port, browser_ws_path) from DevToolsActivePort. No fixed fallback."""
    path = Path(profile_dir) / "DevToolsActivePort"
    if not path.exists():
        raise BrowserError("CDP_PORT_UNAVAILABLE", "DevToolsActivePort not present yet", retryable=True)
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines:
        raise BrowserError("CDP_PORT_UNAVAILABLE", "DevToolsActivePort is empty", retryable=True)
    try:
        port = int(lines[0].strip())
    except ValueError:
        raise BrowserError("CDP_PORT_UNAVAILABLE", "DevToolsActivePort has no valid port") from None
    if not (1 <= port <= 65535):
        raise BrowserError("CDP_PORT_UNAVAILABLE", "DevToolsActivePort port out of range")
    ws_path = lines[1].strip() if len(lines) > 1 else ""
    return port, ws_path
