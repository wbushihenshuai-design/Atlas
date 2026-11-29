"""Authoritative target binding (P05): actions are bound to one session target.

A browser session owns exactly one authoritative target; an action that names a
different target is refused (no cross-target / cross-session takeover). This is
the "用户所见即 AI 所操" guarantee at the protocol boundary.
"""
from __future__ import annotations

from dataclasses import dataclass

from services.browser.profile import BrowserError


@dataclass(frozen=True)
class TargetBinding:
    session_id: str  # CDP flat session id attached to the target
    target_id: str   # authoritative page/target id


def assert_target(binding: TargetBinding, requested_target_id: str | None) -> None:
    if not requested_target_id or requested_target_id != binding.target_id:
        raise BrowserError("TARGET_MISMATCH",
                           "action target does not match the bound session target")
