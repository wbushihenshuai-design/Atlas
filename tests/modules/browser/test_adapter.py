"""P05 browser adapter: per-OS executable discovery (injected platform/env/exists),
BrowserAdapter Protocol conformance, and capability declaration. No real browser is
launched and no real disk is probed — every path check uses an injected fake."""
from __future__ import annotations

import unittest
from pathlib import Path

import pytest

from services.browser import adapter as browser_adapter
from services.browser.adapter import (
    BROWSER_CAPABILITIES,
    BrowserAdapter,
    assert_browser_capability,
    browser_capability_declaration,
    discover_browser_executables,
)
from services.browser.profile import BrowserError
from services.browser.target import TargetBinding


# --- discovery: injected platform/env/exists -------------------------------


def _win(base: str, rel: str) -> Path:
    """Windows candidate path built exactly the way detect_candidates builds it.

    A literal like ``Path(r"C:\\PF\\Google\\...")`` is one filename on POSIX
    (backslash is not a separator there), so expectations must join with "/" to
    stay cross-platform — the product ships on Windows, Linux and macOS.
    """
    return Path(base) / rel


def test_discover_windows_full_candidate_set():
    env = {"ProgramFiles": r"C:\PF", "ProgramFiles(x86)": r"C:\PF86", "LOCALAPPDATA": r"C:\Local"}
    found = discover_browser_executables("Windows", env, exists=lambda p: True)
    chrome = "Google/Chrome/Application/chrome.exe"
    edge = "Microsoft/Edge/Application/msedge.exe"
    assert _win(r"C:\PF", chrome) in found
    assert _win(r"C:\PF86", chrome) in found
    assert _win(r"C:\Local", chrome) in found
    assert _win(r"C:\PF", edge) in found
    assert _win(r"C:\PF86", edge) in found
    # priority order: Chrome (PF, PF86, LOCALAPPDATA) before Edge (PF, PF86)
    assert found[0] == _win(r"C:\PF", chrome)


def test_discover_windows_without_localappdata():
    env = {"ProgramFiles": r"C:\PF", "ProgramFiles(x86)": r"C:\PF86", "LOCALAPPDATA": ""}
    found = discover_browser_executables("Windows", env, exists=lambda p: True)
    assert all("Local" not in str(p) for p in found)
    assert len(found) == 4  # chrome PF/PF86 + edge PF/PF86


def test_discover_windows_filters_by_exists():
    env = {"ProgramFiles": r"C:\PF", "ProgramFiles(x86)": r"C:\PF86", "LOCALAPPDATA": r"C:\Local"}
    only_edge = _win(r"C:\PF", "Microsoft/Edge/Application/msedge.exe")
    found = discover_browser_executables("Windows", env, exists=lambda p: p == only_edge)
    assert found == [only_edge]


def test_discover_darwin_candidates():
    found = discover_browser_executables("Darwin", {}, exists=lambda p: True)
    assert Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome") in found
    assert Path("/Applications/Chromium.app/Contents/MacOS/Chromium") in found
    assert Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge") in found


def test_discover_linux_candidates():
    found = discover_browser_executables("Linux", {}, exists=lambda p: True)
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge"):
        assert Path(f"/usr/bin/{name}") in found


def test_discover_preserves_priority_order():
    found = discover_browser_executables("Linux", {}, exists=lambda p: True)
    assert found == [
        Path("/usr/bin/google-chrome"),
        Path("/usr/bin/google-chrome-stable"),
        Path("/usr/bin/chromium"),
        Path("/usr/bin/chromium-browser"),
        Path("/usr/bin/microsoft-edge"),
    ]


def test_discover_none_existing_returns_empty():
    assert discover_browser_executables("Linux", {}, exists=lambda p: False) == []


def test_discover_defaults_use_platform_and_env(monkeypatch):
    # platform_name=None -> platform.system(); env=None -> os.environ (both injectable).
    monkeypatch.setattr(browser_adapter.platform, "system", lambda: "Windows")
    monkeypatch.setenv("ProgramFiles", r"C:\PF")
    monkeypatch.setenv("ProgramFiles(x86)", r"C:\PF86")
    monkeypatch.setenv("LOCALAPPDATA", "")
    target = _win(r"C:\PF86", "Google/Chrome/Application/chrome.exe")
    found = discover_browser_executables(exists=lambda p: p == target)
    assert found == [target]


# --- BrowserAdapter Protocol conformance -----------------------------------


class FakeBrowserAdapter:
    """Minimal conforming fake: bound target, records calls, returns canned dicts."""

    def __init__(self, binding: TargetBinding):
        self._binding = binding
        self.calls: list[tuple] = []
        self.closed = False

    @property
    def binding(self) -> TargetBinding:
        return self._binding

    async def navigate(self, url, *, target_id=None):
        self.calls.append(("navigate", url, target_id))
        return {"frameId": "f1", "url": url}

    async def observe(self, *, target_id=None):
        self.calls.append(("observe", target_id))
        return {"text": "page body"}

    async def screenshot(self, *, target_id=None):
        self.calls.append(("screenshot", target_id))
        return {"data": "base64png"}

    async def close(self):
        self.closed = True
        self.calls.append(("close",))


def test_fake_conforms_to_browser_protocol():
    fake = FakeBrowserAdapter(TargetBinding("sess", "T1"))
    assert isinstance(fake, BrowserAdapter)


class BrowserAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_adapter_methods_on_bound_target(self):
        fake = FakeBrowserAdapter(TargetBinding("sess", "T1"))
        self.assertEqual(fake.binding.target_id, "T1")
        nav = await fake.navigate("https://example.com/")
        self.assertEqual(nav["url"], "https://example.com/")
        self.assertIn("text", await fake.observe())
        shot = await fake.screenshot()
        self.assertEqual(shot["data"], "base64png")
        await fake.close()
        self.assertTrue(fake.closed)
        self.assertEqual([c[0] for c in fake.calls], ["navigate", "observe", "screenshot", "close"])


# --- capability declaration ------------------------------------------------


def test_browser_capabilities_declared():
    assert BROWSER_CAPABILITIES == frozenset({"navigate", "observe", "screenshot", "close"})


@pytest.mark.parametrize("kind", ["navigate", "observe", "screenshot", "close"])
def test_assert_browser_capability_supported(kind):
    assert_browser_capability(kind)  # must not raise


@pytest.mark.parametrize("kind", ["enumerate", "inject_global_input", "bogus"])
def test_assert_browser_capability_desktop_global_disabled(kind):
    # Desktop-global input/enumeration belongs to the desktop owner (P06), not browser.
    with pytest.raises(BrowserError) as exc:
        assert_browser_capability(kind)
    assert exc.value.code == "FEATURE_DISABLED"


def test_assert_browser_capability_override():
    with pytest.raises(BrowserError):
        assert_browser_capability("navigate", supported={"screenshot"})
    assert_browser_capability("screenshot", supported={"screenshot"})


def test_browser_capability_declaration():
    decl = browser_capability_declaration()
    assert decl["owner"] == "browser"
    assert decl["desktop_global_input"] is False
    assert decl["capabilities"] == sorted(BROWSER_CAPABILITIES)
