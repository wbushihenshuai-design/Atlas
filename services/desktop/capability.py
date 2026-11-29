"""Desktop backend capability gating (P06).

X11 (atspi_xtest) can enumerate controls and inject input; xdg_portal only declares
what the portal actually supports. Unsupported capabilities return FEATURE_DISABLED
— never a fake success (contracts: Wayland has no global enumeration/input).
"""
from __future__ import annotations


class DesktopError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


# Conservative defaults; a real backend probe overrides `supported` per session.
DEFAULT_CAPABILITIES: dict[str, set[str]] = {
    "atspi_xtest": {"click", "double_click", "type", "key", "scroll",
                    "screenshot", "launch", "wait", "enumerate"},
    # Portal: screenshot + scoped input only; no global window enumeration.
    "xdg_portal": {"screenshot", "click", "type", "key"},
}


def assert_capability(backend: str, kind: str, supported: set[str] | None = None) -> None:
    caps = supported if supported is not None else DEFAULT_CAPABILITIES.get(backend, set())
    if kind not in caps:
        raise DesktopError("FEATURE_DISABLED",
                           f"backend {backend} does not support action {kind}")
