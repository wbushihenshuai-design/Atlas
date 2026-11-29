"""Browser owner core (P05): controlled navigation/observation on a bound target.

Platform-agnostic CDP actions bound to one authoritative target. The per-OS
launcher (installed Chromium + dedicated profile, visible window) and the
same-target workbench mirror are layered on top; real-browser acceptance is a
separate gate. This module never injects desktop-global input (desktop owner).
"""
from __future__ import annotations

from urllib.parse import urlsplit

from services.browser.cdp import CDPConnection
from services.browser.profile import BrowserError
from services.browser.target import TargetBinding, assert_target


class BrowserService:
    def __init__(self, connection: CDPConnection, binding: TargetBinding):
        self._cdp = connection
        self._binding = binding

    @property
    def binding(self) -> TargetBinding:
        return self._binding

    def _check(self, target_id: str | None) -> None:
        assert_target(self._binding, target_id if target_id is not None else self._binding.target_id)

    async def navigate(self, url: str, *, target_id: str | None = None) -> dict:
        self._check(target_id)
        if urlsplit(url).scheme not in ("http", "https"):
            raise BrowserError("VALIDATION_FAILED", "only http/https URLs can be navigated")
        return await self._cdp.command("Page.navigate", {"url": url},
                                       session_id=self._binding.session_id)

    async def evaluate(self, expression: str, *, target_id: str | None = None) -> dict:
        self._check(target_id)
        return await self._cdp.command("Runtime.evaluate",
                                       {"expression": expression, "returnByValue": True},
                                       session_id=self._binding.session_id)

    async def screenshot(self, *, target_id: str | None = None) -> dict:
        self._check(target_id)
        return await self._cdp.command("Page.captureScreenshot", {"format": "png"},
                                       session_id=self._binding.session_id)

    async def close(self) -> None:
        await self._cdp.close()
