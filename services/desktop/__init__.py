"""Desktop owner (P06): controlled computer actions with approval + capability gating."""
from services.desktop.action import (
    ALWAYS_INTENTS,
    approval_requirement,
    canonical_action_sha256,
)
from services.desktop.adapter import (
    DESKTOP_CAPABILITIES,
    DesktopAdapter,
    assert_desktop_capability,
    desktop_capabilities,
    desktop_capability_declaration,
    select_backend,
)
from services.desktop.capability import DEFAULT_CAPABILITIES, DesktopError, assert_capability
from services.desktop.service import DesktopService

__all__ = [
    "ALWAYS_INTENTS",
    "DEFAULT_CAPABILITIES",
    "DESKTOP_CAPABILITIES",
    "DesktopAdapter",
    "DesktopError",
    "DesktopService",
    "approval_requirement",
    "assert_capability",
    "assert_desktop_capability",
    "canonical_action_sha256",
    "desktop_capabilities",
    "desktop_capability_declaration",
    "select_backend",
]
