"""Per-OS desktop adapter capability interface (P06 foundation).

This module is *interfaces + pure selection/declaration logic only*: the
``DesktopAdapter`` Protocol (execute/observe/screenshot), injectable per-OS backend
selection, and a capability declaration that gates unsupported actions with
``FEATURE_DISABLED``. Real input injection and real-hardware acceptance are deferred;
nothing here injects input or captures a real screen.

Owner boundary (contracts/README.md, channel-audio-desktop.md §计算机动作):
- X11: AT-SPI2 reads controls, XTEST injects input, single-window screenshot
  (``atspi_xtest`` — full surface incl. enumerate).
- Wayland: ``xdg_portal`` declares only what the portal supports (screenshot + scoped
  click/type/key). NO global window enumeration / global input -> ``FEATURE_DISABLED``,
  never a fake success.
- Windows UIA / macOS AX are declared for the per-OS foundation; real permission
  probes (e.g. macOS Accessibility grant) are deferred to real hardware.

Frozen-contract note: ``contracts/schemas/desktop-action.schema.json`` currently enums
``target.backend`` as {atspi_xtest, xdg_portal} (Linux-native) and ``kind`` without
``enumerate``. The ``windows_uia``/``macos_ax`` identifiers below are adapter-layer
foundation names for future per-OS support; they are NOT written into the frozen
action schema (additive-only boundary respected — contracts/ is untouched).

Capability gating reuses ``capability.DEFAULT_CAPABILITIES`` (Linux backends verbatim)
and ``capability.assert_capability``; the per-OS declaration only *adds* Windows/macOS.
"""
from __future__ import annotations

import platform
from typing import Any, Protocol, runtime_checkable

from services.desktop.capability import DEFAULT_CAPABILITIES, DesktopError, assert_capability

# Per-OS backend identifiers. The Linux names match the frozen action schema and
# DEFAULT_CAPABILITIES exactly; Windows/macOS are adapter-layer foundation names.
WINDOWS_UIA = "windows_uia"
MACOS_AX = "macos_ax"
LINUX_X11 = "atspi_xtest"
LINUX_WAYLAND = "xdg_portal"

# Full action surface for UIA/AX (enumerate + input). Whether the OS actually grants
# it (Accessibility permission, UIA access) is a runtime probe deferred to hardware.
_FULL_SURFACE: frozenset[str] = frozenset(
    {"click", "double_click", "type", "key", "scroll", "screenshot", "launch", "wait", "enumerate"}
)

# Per-OS capability declaration. Linux backends are copied from the frozen
# DEFAULT_CAPABILITIES (copied, not aliased, so the shared defaults stay immutable);
# Windows/macOS add their own surfaces. Unknown backends declare nothing.
DESKTOP_CAPABILITIES: dict[str, set[str]] = {
    **{backend: set(caps) for backend, caps in DEFAULT_CAPABILITIES.items()},
    WINDOWS_UIA: set(_FULL_SURFACE),
    MACOS_AX: set(_FULL_SURFACE),
}


@runtime_checkable
class DesktopAdapter(Protocol):
    """Per-OS desktop automation adapter (interface only; no real input injected here).

    ``execute(action)`` runs one already-validated/approved DesktopAction and returns a
    DesktopResult-shaped dict; ``observe()`` reads controls (AT-SPI2 / UIA / AX);
    ``screenshot()`` captures a single window. An implementation is injected into
    ``DesktopService`` (which owns approval/capability/hash validation before calling
    execute). The assistant prepares actions; it never self-approves.
    """

    async def execute(self, action: dict[str, Any]) -> dict[str, Any]: ...

    async def observe(self) -> dict[str, Any]: ...

    async def screenshot(self) -> dict[str, Any]: ...


def select_backend(platform_name: str | None = None, session_type: str | None = None) -> str:
    """Choose the per-OS desktop automation backend (pure, injectable).

    - Windows -> ``windows_uia`` (UI Automation); ``session_type`` is irrelevant.
    - macOS (Darwin) -> ``macos_ax`` (Accessibility API); ``session_type`` irrelevant.
    - Linux + X11 (``x11``/``xorg``) -> ``atspi_xtest`` (AT-SPI2 enumerate + XTEST inject).
    - Linux + Wayland (``wayland``) -> ``xdg_portal`` (portal screenshot + scoped input).

    ``platform_name`` defaults to ``platform.system()``; ``session_type`` is the Linux
    display server (case/whitespace normalized). An unsupported platform, or a Linux
    session whose display server is unknown/absent, raises ``DesktopError``
    ``FEATURE_DISABLED`` — we never silently assume global X11 input or fake success.
    """
    system = platform_name if platform_name is not None else platform.system()
    if system == "Windows":
        return WINDOWS_UIA
    if system == "Darwin":
        return MACOS_AX
    if system == "Linux":
        session = (session_type or "").strip().lower()
        if session in ("x11", "xorg"):
            return LINUX_X11
        if session == "wayland":
            return LINUX_WAYLAND
        raise DesktopError(
            "FEATURE_DISABLED",
            "Linux display server unknown; cannot select a desktop backend safely",
        )
    raise DesktopError("FEATURE_DISABLED", f"unsupported desktop platform: {system}")


def desktop_capabilities(backend: str) -> set[str]:
    """Declared capability set for a backend (empty set for an unknown backend)."""
    return DESKTOP_CAPABILITIES.get(backend, set())


def assert_desktop_capability(backend: str, kind: str) -> None:
    """Gate an action kind against the backend's per-OS declaration.

    Reuses ``capability.assert_capability`` with the per-OS supported set. Unsupported
    kinds — e.g. Wayland global ``enumerate``/``launch``/``scroll`` under ``xdg_portal``
    — raise ``DesktopError`` ``FEATURE_DISABLED`` (never a fake success).
    """
    assert_capability(backend, kind, supported=DESKTOP_CAPABILITIES.get(backend))


def desktop_capability_declaration(
    platform_name: str | None = None, session_type: str | None = None
) -> dict[str, Any]:
    """Structured per-OS/session capability declaration (status reporting).

    Selects the backend and declares its supported action kinds. Raises ``DesktopError``
    ``FEATURE_DISABLED`` when no safe backend exists (unsupported OS or unknown Linux
    display server), so a caller can never report a capability it cannot honor.
    """
    backend = select_backend(platform_name, session_type)
    return {
        "owner": "desktop",
        "backend": backend,
        "capabilities": sorted(DESKTOP_CAPABILITIES.get(backend, set())),
    }
