"""Per-OS browser adapter capability interface (P05 foundation).

This module is *interfaces + pure discovery logic only*: the ``BrowserAdapter``
Protocol (navigate/observe/screenshot/close on one bound target) and injectable
per-OS executable discovery. Real input injection and real-browser acceptance are
deferred to real hardware; nothing here launches a browser or drives a page.

Owner boundary (contracts/README.md): the browser owner drives pages/tabs/
screenshots/body and CDP actions on a bound target. It NEVER injects desktop-global
input — that is the desktop owner's responsibility (P06). The capability declaration
below therefore excludes desktop-global kinds.

Discovery reuses the per-OS candidate enumeration in ``launcher.detect_candidates``
(Windows Program Files / LOCALAPPDATA, macOS /Applications, Linux /usr/bin) and
filters it with an injectable ``exists`` probe, so tests never touch the real disk.
"""
from __future__ import annotations

import os
import platform
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from services.browser.launcher import detect_candidates
from services.browser.profile import BrowserError
from services.browser.target import TargetBinding

# Capabilities a bound-target browser adapter declares. The CDP action surface is
# platform-agnostic: the per-OS difference is only *which* executable is discovered
# and launched, not what the adapter can do on the bound target. Desktop-global
# input/enumeration is deliberately NOT a browser capability (desktop owner, P06).
BROWSER_CAPABILITIES: frozenset[str] = frozenset({"navigate", "observe", "screenshot", "close"})


@runtime_checkable
class BrowserAdapter(Protocol):
    """Actions bound to one authoritative target (用户所见即 AI 所操).

    An implementation wraps a CDP connection plus a ``TargetBinding`` and operates
    on that bound target only; naming a different target must be refused. This is
    an interface — no real browser is driven here. ``BrowserService`` is the
    in-repo CDP implementation shape (navigate/screenshot/close); ``observe`` reads
    the page body/DOM snapshot.
    """

    @property
    def binding(self) -> TargetBinding: ...

    async def navigate(self, url: str, *, target_id: str | None = None) -> dict[str, Any]: ...

    async def observe(self, *, target_id: str | None = None) -> dict[str, Any]: ...

    async def screenshot(self, *, target_id: str | None = None) -> dict[str, Any]: ...

    async def close(self) -> None: ...


def discover_browser_executables(
    platform_name: str | None = None,
    env: dict[str, str] | None = None,
    exists: Callable[[Path], bool] | None = None,
) -> list[Path]:
    """Return installed Chrome/Edge/Chromium executables for one OS, in priority order.

    Pure, injectable discovery:
    - ``platform_name`` defaults to ``platform.system()`` (Windows/Darwin/Linux).
    - ``env`` defaults to ``os.environ`` (Windows reads ProgramFiles/ProgramFiles(x86)/
      LOCALAPPDATA).
    - ``exists`` defaults to the real ``Path.exists``; tests inject a fake so no disk
      access happens. Pass ``exists=lambda p: True`` to inspect the full per-OS
      candidate list, or ``lambda p: False`` to prove the empty result.

    Only candidates confirmed by ``exists`` are returned. An empty list means "no
    installed browser found" (discovery is exploratory); the launching layer's
    ``find_executable`` is what raises ``BROWSER_UNAVAILABLE``. This never launches
    anything and never reads or copies a personal profile.
    """
    system = platform_name if platform_name is not None else platform.system()
    environment = env if env is not None else os.environ
    check = exists if exists is not None else (lambda p: Path(p).exists())
    return [candidate for candidate in detect_candidates(system, environment) if check(candidate)]


def assert_browser_capability(kind: str, supported: set[str] | None = None) -> None:
    """Gate a browser capability; unsupported kinds raise ``FEATURE_DISABLED``.

    Mirrors the desktop owner's ``assert_capability``. Desktop-global kinds (e.g.
    ``enumerate`` windows or global input injection) are not browser capabilities and
    are refused here, keeping the P05/P06 owner boundary explicit.
    """
    caps = supported if supported is not None else BROWSER_CAPABILITIES
    if kind not in caps:
        raise BrowserError("FEATURE_DISABLED", f"browser adapter does not support capability {kind}")


def browser_capability_declaration() -> dict[str, Any]:
    """Structured capability declaration for the browser owner (status reporting).

    Platform-agnostic CDP surface on a bound target; ``desktop_global_input`` is
    False because global input injection belongs to the desktop owner (P06).
    """
    return {
        "owner": "browser",
        "capabilities": sorted(BROWSER_CAPABILITIES),
        "desktop_global_input": False,
    }
