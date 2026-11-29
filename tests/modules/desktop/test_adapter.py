"""P06 desktop adapter: per-OS/session backend selection (injected platform_name/
session_type), capability declaration with FEATURE_DISABLED for Wayland global
input/enumeration, DesktopAdapter Protocol conformance, and integration with the
existing DesktopService safety core. No real input is injected."""
from __future__ import annotations

import unittest

import pytest

from services.desktop import adapter as desktop_adapter
from services.desktop.action import canonical_action_sha256
from services.desktop.adapter import (
    DESKTOP_CAPABILITIES,
    DesktopAdapter,
    assert_desktop_capability,
    desktop_capabilities,
    desktop_capability_declaration,
    select_backend,
)
from services.desktop.capability import DEFAULT_CAPABILITIES, DesktopError
from services.desktop.service import DesktopService

# --- selection: injected platform_name/session_type ------------------------


@pytest.mark.parametrize("platform_name,session_type,expected", [
    ("Windows", None, "windows_uia"),
    ("Windows", "wayland", "windows_uia"),   # session_type irrelevant on Windows
    ("Darwin", None, "macos_ax"),
    ("Darwin", "x11", "macos_ax"),           # session_type irrelevant on macOS
    ("Linux", "x11", "atspi_xtest"),
    ("Linux", "X11", "atspi_xtest"),         # case normalized
    ("Linux", " xorg ", "atspi_xtest"),      # alias + whitespace normalized
    ("Linux", "wayland", "xdg_portal"),
    ("Linux", "Wayland", "xdg_portal"),
])
def test_select_backend(platform_name, session_type, expected):
    assert select_backend(platform_name, session_type) == expected


@pytest.mark.parametrize("platform_name,session_type", [
    ("Linux", None),       # display server unknown -> never assume global X11 input
    ("Linux", ""),
    ("Linux", "mir"),      # unrecognized display server
    ("FreeBSD", None),     # unsupported platform
    ("", None),            # explicit empty platform
])
def test_select_backend_unsupported_is_feature_disabled(platform_name, session_type):
    with pytest.raises(DesktopError) as exc:
        select_backend(platform_name, session_type)
    assert exc.value.code == "FEATURE_DISABLED"


def test_select_backend_defaults_to_platform_system(monkeypatch):
    monkeypatch.setattr(desktop_adapter.platform, "system", lambda: "Linux")
    assert select_backend(session_type="x11") == "atspi_xtest"
    assert select_backend(session_type="wayland") == "xdg_portal"
    monkeypatch.setattr(desktop_adapter.platform, "system", lambda: "Windows")
    assert select_backend() == "windows_uia"


# --- capability declaration reuses frozen defaults -------------------------


def test_declaration_reuses_frozen_linux_defaults():
    # Linux backends equal the frozen DEFAULT_CAPABILITIES, copied (not aliased).
    assert DESKTOP_CAPABILITIES["atspi_xtest"] == DEFAULT_CAPABILITIES["atspi_xtest"]
    assert DESKTOP_CAPABILITIES["xdg_portal"] == DEFAULT_CAPABILITIES["xdg_portal"]
    assert DESKTOP_CAPABILITIES["atspi_xtest"] is not DEFAULT_CAPABILITIES["atspi_xtest"]
    assert DESKTOP_CAPABILITIES["xdg_portal"] is not DEFAULT_CAPABILITIES["xdg_portal"]


def test_declaration_adds_windows_and_macos():
    assert "windows_uia" in DESKTOP_CAPABILITIES
    assert "macos_ax" in DESKTOP_CAPABILITIES
    assert "enumerate" in DESKTOP_CAPABILITIES["windows_uia"]
    assert "click" in DESKTOP_CAPABILITIES["macos_ax"]


@pytest.mark.parametrize("backend,kind", [
    ("atspi_xtest", "click"),
    ("atspi_xtest", "enumerate"),
    ("atspi_xtest", "launch"),
    ("xdg_portal", "screenshot"),
    ("xdg_portal", "click"),
    ("xdg_portal", "type"),
    ("xdg_portal", "key"),
    ("windows_uia", "enumerate"),
    ("macos_ax", "click"),
])
def test_assert_desktop_capability_supported(backend, kind):
    assert_desktop_capability(backend, kind)  # must not raise


@pytest.mark.parametrize("backend,kind", [
    ("xdg_portal", "enumerate"),    # Wayland: no global window enumeration
    ("xdg_portal", "launch"),       # Wayland: no global launch
    ("xdg_portal", "scroll"),       # portal does not declare scroll
    ("xdg_portal", "double_click"),
    ("unknown_backend", "click"),
])
def test_assert_desktop_capability_unsupported_is_feature_disabled(backend, kind):
    with pytest.raises(DesktopError) as exc:
        assert_desktop_capability(backend, kind)
    assert exc.value.code == "FEATURE_DISABLED"


def test_wayland_global_input_disabled_end_to_end():
    backend = select_backend("Linux", "wayland")
    assert backend == "xdg_portal"
    for kind in ("enumerate", "launch", "scroll"):  # global surface refused, never faked
        with pytest.raises(DesktopError) as exc:
            assert_desktop_capability(backend, kind)
        assert exc.value.code == "FEATURE_DISABLED"
    assert_desktop_capability(backend, "screenshot")  # portal screenshot + scoped input remain
    assert_desktop_capability(backend, "click")


def test_x11_global_surface_available_end_to_end():
    backend = select_backend("Linux", "x11")
    assert backend == "atspi_xtest"
    assert_desktop_capability(backend, "enumerate")
    assert_desktop_capability(backend, "click")


def test_desktop_capabilities_unknown_backend_empty():
    assert desktop_capabilities("nope") == set()


def test_desktop_capability_declaration_per_os():
    x11 = desktop_capability_declaration("Linux", "x11")
    assert x11 == {"owner": "desktop", "backend": "atspi_xtest",
                   "capabilities": sorted(DEFAULT_CAPABILITIES["atspi_xtest"])}
    wayland = desktop_capability_declaration("Linux", "wayland")
    assert wayland["backend"] == "xdg_portal"
    assert "enumerate" not in wayland["capabilities"]
    assert "screenshot" in wayland["capabilities"]
    assert desktop_capability_declaration("Windows")["backend"] == "windows_uia"
    assert desktop_capability_declaration("Darwin")["backend"] == "macos_ax"


def test_desktop_capability_declaration_unsupported_raises():
    with pytest.raises(DesktopError) as exc:
        desktop_capability_declaration("Linux", None)
    assert exc.value.code == "FEATURE_DISABLED"


# --- DesktopAdapter Protocol conformance + service integration -------------


class FakeDesktopAdapter:
    def __init__(self):
        self.calls = []

    async def execute(self, action):
        self.calls.append(("execute", action))
        return {"action_id": action["action_id"], "status": "succeeded",
                "observation": {}, "screenshot": None, "error": None}

    async def observe(self):
        self.calls.append(("observe",))
        return {"controls": []}

    async def screenshot(self):
        self.calls.append(("screenshot",))
        return {"artifact_ref": "art_x"}


def test_fake_conforms_to_desktop_protocol():
    assert isinstance(FakeDesktopAdapter(), DesktopAdapter)


class DesktopAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_adapter_execute_observe_screenshot(self):
        fake = FakeDesktopAdapter()
        result = await fake.execute({"action_id": "act_x"})
        self.assertEqual(result["status"], "succeeded")
        self.assertIn("controls", await fake.observe())
        self.assertIn("artifact_ref", await fake.screenshot())
        self.assertEqual([c[0] for c in fake.calls], ["execute", "observe", "screenshot"])


WS = "ws_019b0000-0000-7000-8000-000000000002"
DSK = "dsk_019b0000-0000-7000-8000-000000000001"
ACT = "act_019b0000-0000-7000-8000-000000000001"


def _action(kind, backend):
    target = {"backend": backend, "window_id": "w1", "element_id": "e1"}
    args: dict = {}
    sha = canonical_action_sha256(desktop_session_id=DSK, target=target, kind=kind,
                                  arguments=args, workspace_id=WS)
    return {"action_id": ACT, "request_id": "req_x", "run_id": "run_x", "workspace_id": WS,
            "principal": {"principal_id": "usr_x", "kind": "user", "scopes": ["desktop:execute"]},
            "desktop_session_id": DSK, "target": target, "kind": kind, "arguments": args,
            "action_sha256": sha, "approval_ref": None, "idempotency_key": "key-x",
            "deadline_at": "2030-01-01T00:00:00Z"}


class DesktopServiceIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_x11_screenshot_executes_via_adapter(self):
        backend = select_backend("Linux", "x11")
        fake = FakeDesktopAdapter()
        result = await DesktopService(fake).execute(_action("screenshot", backend))
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(len(fake.calls), 1)

    async def test_wayland_launch_blocked_before_adapter(self):
        backend = select_backend("Linux", "wayland")
        fake = FakeDesktopAdapter()
        with self.assertRaises(DesktopError) as ctx:
            await DesktopService(fake).execute(_action("launch", backend))
        self.assertEqual(ctx.exception.code, "FEATURE_DISABLED")
        self.assertEqual(fake.calls, [])  # gating refused before the adapter was reached
