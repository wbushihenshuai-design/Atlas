"""Same-target workbench mirror (P05): pure projection of the bound target.

Product decision: the browser is an independent visible controlled window, and
the workbench mirrors the SAME authoritative target the controlled
BrowserService/adapter is bound to — NOT a second embedded browser. This module
therefore only *reads* the bound target (observe/evaluate/screenshot, every read
naming the bound target_id so the service's own ``assert_target`` enforces the
binding) and projects the result into a workbench-facing DTO. It never launches,
navigates, closes or creates a target, and never fabricates state: a closed or
missing bound target surfaces a structured ``TARGET_LOST`` BrowserError instead
of a snapshot.

Pure binding + projection logic, testable with a fake service/adapter — no real
browser, no network. Deferred to later waves (real-browser acceptance): CDP
screencast/input relay, and persisting captures through the artifacts owner
(B→A). ``screenshot_ref`` here is the bound target's capture payload projected
verbatim (e.g. ``{"data": "<base64 png>"}``), not an invented artifact reference.

Liveness: a bound object may expose a ``closed`` flag (checked before every
projection); otherwise loss is discovered when a read raises. Any failed read
drops the cached projection so a stale snapshot is never served as live state.
"""
from __future__ import annotations

from typing import Any

from services.browser.adapter import BrowserAdapter
from services.browser.profile import BrowserError
from services.browser.service import BrowserService
from services.browser.target import TargetBinding

_BODY_EXPR = "document.body ? document.body.innerText : ''"


class BrowserMirror:
    """Projects the bound service/adapter's authoritative target for the workbench.

    ``bound`` is a ``BrowserService`` or any ``BrowserAdapter``-shaped object:
    a ``binding`` property plus ``screenshot`` and at least one of
    ``observe``/``evaluate``. The mirror holds no connection of its own and
    opens no second target — all reads go through the bound object on its
    bound target_id.
    """

    def __init__(self, bound: BrowserService | BrowserAdapter):
        binding = getattr(bound, "binding", None)
        if not isinstance(binding, TargetBinding) or not binding.target_id:
            raise BrowserError("TARGET_LOST", "mirror requires a bound authoritative target")
        can_read = callable(getattr(bound, "observe", None)) or callable(getattr(bound, "evaluate", None))
        if not can_read or not callable(getattr(bound, "screenshot", None)):
            raise BrowserError("VALIDATION_FAILED",
                               "mirror requires a BrowserService/BrowserAdapter read surface")
        self._bound = bound
        self._state: dict[str, Any] | None = None

    @property
    def binding(self) -> TargetBinding:
        # Read through to the bound service: always its authoritative binding.
        return self._bound.binding

    @property
    def target_id(self) -> str:
        return self.binding.target_id

    def _assert_alive(self) -> None:
        if getattr(self._bound, "closed", False):
            raise BrowserError("TARGET_LOST", f"bound target {self.target_id} is closed")

    async def mirror_state(self) -> dict[str, Any]:
        """Workbench DTO ``{target_id, session_id, url, title, screenshot_ref, body_snapshot}``.

        Returns the latest projection (refreshing once if nothing was projected
        yet). Raises ``TARGET_LOST`` when the bound target is closed/missing —
        never a fabricated or stale snapshot.
        """
        self._assert_alive()
        if self._state is None:
            return await self.refresh()
        return dict(self._state)

    async def refresh(self) -> dict[str, Any]:
        """Re-read the bound target's current url/title/body/screenshot and re-project."""
        self._assert_alive()
        try:
            state = await self._project()
        except BrowserError as err:
            self._state = None  # a failed read must never leave a servable snapshot
            if err.code != "TARGET_LOST" and getattr(self._bound, "closed", False):
                raise BrowserError("TARGET_LOST", f"bound target {self.target_id} is closed") from err
            raise
        self._state = state
        return dict(state)

    async def _project(self) -> dict[str, Any]:
        bound = self._bound
        target_id = self.target_id
        observe = getattr(bound, "observe", None)
        evaluate = getattr(bound, "evaluate", None)
        observed = await observe(target_id=target_id) if callable(observe) else None
        if callable(evaluate):
            async def read(expression: str) -> Any:
                result = await evaluate(expression, target_id=target_id)
                return result.get("result", {}).get("value")

            url = await read("location.href")
            title = await read("document.title")
            body = observed if observed is not None else await read(_BODY_EXPR)
        else:
            # Adapter-only surface: observe() is the body snapshot; url/title are
            # projected from its payload when present, else honestly unknown.
            url, title, body = observed.get("url"), observed.get("title"), observed
        shot = await bound.screenshot(target_id=target_id)
        return {
            "target_id": target_id,
            "session_id": self.binding.session_id,
            "url": url,
            "title": title,
            "screenshot_ref": shot,
            "body_snapshot": body,
        }
