"""Browser owner (P05): dedicated-profile CDP automation on a bound target."""
from services.browser.adapter import (
    BROWSER_CAPABILITIES,
    BrowserAdapter,
    assert_browser_capability,
    browser_capability_declaration,
    discover_browser_executables,
)
from services.browser.cdp import CDPConnection, CDPTransport
from services.browser.launcher import BrowserLauncher, detect_candidates, find_executable
from services.browser.mirror import BrowserMirror
from services.browser.profile import (
    BrowserError,
    assert_not_personal,
    dedicated_profile_dir,
    launch_args,
    read_devtools_endpoint,
)
from services.browser.service import BrowserService
from services.browser.target import TargetBinding, assert_target
from services.browser.ws import WebSocketTransport, connect_browser_ws

__all__ = [
    "BROWSER_CAPABILITIES",
    "BrowserAdapter",
    "BrowserError",
    "BrowserLauncher",
    "BrowserMirror",
    "BrowserService",
    "CDPConnection",
    "CDPTransport",
    "TargetBinding",
    "WebSocketTransport",
    "assert_browser_capability",
    "assert_not_personal",
    "assert_target",
    "browser_capability_declaration",
    "connect_browser_ws",
    "dedicated_profile_dir",
    "detect_candidates",
    "discover_browser_executables",
    "find_executable",
    "launch_args",
    "read_devtools_endpoint",
]
