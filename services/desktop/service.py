"""Desktop owner safety core (P06): validate approval/capability/target binding,
execute via an injectable per-OS adapter, and report indeterminate on timeout.

The assistant prepares actions; it never self-approves. Injected input cannot be
rolled back, so a timeout whose outcome is unknown returns status=indeterminate /
effect=unknown and must not be blindly retried (contracts §计算机动作).
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable

from services.desktop.action import approval_requirement, canonical_action_sha256
from services.desktop.capability import DesktopError, assert_capability


class DesktopService:
    def __init__(self, adapter: Any, *, capabilities: dict[str, set[str]] | None = None,
                 approval_policy: Callable[[dict], bool] | None = None):
        self._adapter = adapter
        self._capabilities = capabilities
        self._approval_policy = approval_policy

    def _caps(self, backend: str) -> set[str] | None:
        return None if self._capabilities is None else self._capabilities.get(backend)

    def validate(self, action: dict[str, Any], approval_ref: dict[str, Any] | None) -> str:
        target = action["target"]
        assert_capability(target["backend"], action["kind"], self._caps(target["backend"]))
        expected = canonical_action_sha256(
            desktop_session_id=action["desktop_session_id"], target=target,
            kind=action["kind"], arguments=action["arguments"],
            workspace_id=action["workspace_id"])
        if action.get("action_sha256") != expected:
            raise DesktopError("APPROVAL_INVALID", "action_sha256 does not match the canonical action")
        requirement = approval_requirement(action["kind"], action["arguments"])
        needs_approval = requirement == "always" or (
            requirement == "policy" and (self._approval_policy is None or self._approval_policy(action)))
        if needs_approval and not approval_ref:
            raise DesktopError("APPROVAL_REQUIRED", f"action requires {requirement} approval")
        if approval_ref is not None and approval_ref.get("action_sha256") != expected:
            raise DesktopError("APPROVAL_INVALID", "approval_ref is bound to a different action")
        return requirement

    async def execute(self, action: dict[str, Any], approval_ref: dict[str, Any] | None = None,
                      *, timeout: float | None = None) -> dict[str, Any]:
        self.validate(action, approval_ref)
        try:
            if timeout is not None:
                return await asyncio.wait_for(self._adapter.execute(action), timeout)
            return await self._adapter.execute(action)
        except (asyncio.TimeoutError, TimeoutError):
            return {
                "action_id": action["action_id"], "status": "indeterminate",
                "observation": {}, "screenshot": None,
                "error": {"code": "DEADLINE_EXCEEDED",
                          "message": "action timed out; outcome unknown; do not blindly retry",
                          "retryable": False},
            }
