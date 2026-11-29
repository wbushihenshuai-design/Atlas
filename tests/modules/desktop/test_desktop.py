"""P06 desktop safety core: action hash binding, approval classification,
capability gating, validation, and indeterminate-on-timeout. Fake adapter."""
from __future__ import annotations

import asyncio
import unittest

import pytest

from services.desktop.action import approval_requirement, canonical_action_sha256
from services.desktop.capability import DesktopError, assert_capability
from services.desktop.service import DesktopService

WS = "ws_019b0000-0000-7000-8000-000000000002"
DSK = "dsk_019b0000-0000-7000-8000-000000000001"
ACT = "act_019b0000-0000-7000-8000-000000000001"
TARGET = {"backend": "atspi_xtest", "window_id": "w1", "element_id": "e1"}


def make_action(kind="click", arguments=None, backend="atspi_xtest"):
    args = arguments if arguments is not None else {}
    target = {**TARGET, "backend": backend}
    sha = canonical_action_sha256(desktop_session_id=DSK, target=target, kind=kind,
                                  arguments=args, workspace_id=WS)
    return {"action_id": ACT, "request_id": "req_x", "run_id": "run_x", "workspace_id": WS,
            "principal": {"principal_id": "usr_x", "kind": "user", "scopes": ["desktop:execute"]},
            "desktop_session_id": DSK, "target": target, "kind": kind, "arguments": args,
            "action_sha256": sha, "approval_ref": None, "idempotency_key": "key-x",
            "deadline_at": "2030-01-01T00:00:00Z"}


def approval_for(action):
    return {"approval_id": "apr_x", "action_sha256": action["action_sha256"],
            "workspace_id": WS, "expires_at": "2030-01-01T00:00:00Z"}


def test_canonical_hash_stable_and_sensitive():
    base = dict(desktop_session_id=DSK, target=TARGET, kind="click", arguments={"x": 1}, workspace_id=WS)
    sha = canonical_action_sha256(**base)
    assert sha == canonical_action_sha256(**base)
    assert sha != canonical_action_sha256(**{**base, "arguments": {"x": 2}})
    assert sha != canonical_action_sha256(**{**base, "kind": "type"})
    assert sha != canonical_action_sha256(**{**base, "workspace_id": "ws_other"})
    assert sha != canonical_action_sha256(**{**base, "desktop_session_id": "dsk_other"})
    assert sha != canonical_action_sha256(**{**base, "target": {**TARGET, "element_id": "e2"}})


@pytest.mark.parametrize("kind,arguments,expected", [
    ("screenshot", {}, "never"),
    ("wait", {}, "never"),
    ("click", {}, "policy"),
    ("type", {"text": "hi"}, "policy"),
    ("launch", {}, "policy"),
    ("click", {"intent": "submit"}, "always"),
    ("type", {"intent": "credential"}, "always"),
    ("click", {"delete": True}, "always"),
    ("launch", {"send": True}, "always"),
])
def test_approval_requirement(kind, arguments, expected):
    assert approval_requirement(kind, arguments) == expected


def test_capability_x11_full():
    assert_capability("atspi_xtest", "click")
    assert_capability("atspi_xtest", "enumerate")


def test_capability_portal_limited():
    assert_capability("xdg_portal", "screenshot")
    with pytest.raises(DesktopError) as exc:
        assert_capability("xdg_portal", "enumerate")
    assert exc.value.code == "FEATURE_DISABLED"
    with pytest.raises(DesktopError):
        assert_capability("xdg_portal", "launch")


def test_capability_probe_override():
    with pytest.raises(DesktopError):
        assert_capability("xdg_portal", "click", supported={"screenshot"})


def test_validate_hash_mismatch():
    action = make_action()
    action["action_sha256"] = "0" * 64
    with pytest.raises(DesktopError) as exc:
        DesktopService(adapter=None).validate(action, approval_for(action))
    assert exc.value.code == "APPROVAL_INVALID"


def test_validate_side_effect_requires_approval():
    action = make_action("click")
    with pytest.raises(DesktopError) as exc:
        DesktopService(adapter=None).validate(action, None)
    assert exc.value.code == "APPROVAL_REQUIRED"


def test_validate_approval_bound_to_different_action():
    action = make_action("click")
    ref = approval_for(action)
    ref["action_sha256"] = "f" * 64
    with pytest.raises(DesktopError) as exc:
        DesktopService(adapter=None).validate(action, ref)
    assert exc.value.code == "APPROVAL_INVALID"


def test_validate_read_only_needs_no_approval():
    action = make_action("screenshot")
    assert DesktopService(adapter=None).validate(action, None) == "never"


def test_validate_valid_click_with_approval():
    action = make_action("click")
    assert DesktopService(adapter=None).validate(action, approval_for(action)) == "policy"


def test_policy_waiver_allows_unapproved_click():
    action = make_action("click")
    service = DesktopService(adapter=None, approval_policy=lambda a: False)
    assert service.validate(action, None) == "policy"


class FakeAdapter:
    def __init__(self, delay=0.0):
        self.delay = delay
        self.calls = []

    async def execute(self, action):
        self.calls.append(action)
        if self.delay:
            await asyncio.sleep(self.delay)
        return {"action_id": action["action_id"], "status": "succeeded",
                "observation": {}, "screenshot": None, "error": None}


class ExecuteTests(unittest.IsolatedAsyncioTestCase):
    async def test_execute_success(self):
        adapter = FakeAdapter()
        action = make_action("click")
        result = await DesktopService(adapter).execute(action, approval_for(action))
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(len(adapter.calls), 1)

    async def test_execute_timeout_is_indeterminate(self):
        adapter = FakeAdapter(delay=0.2)
        action = make_action("click")
        result = await DesktopService(adapter).execute(action, approval_for(action), timeout=0.01)
        self.assertEqual(result["status"], "indeterminate")
        self.assertEqual(result["error"]["code"], "DEADLINE_EXCEEDED")
        self.assertFalse(result["error"]["retryable"])

    async def test_execute_blocked_before_adapter_when_unapproved(self):
        adapter = FakeAdapter()
        action = make_action("click")
        with self.assertRaises(DesktopError):
            await DesktopService(adapter).execute(action, None)
        self.assertEqual(adapter.calls, [])
