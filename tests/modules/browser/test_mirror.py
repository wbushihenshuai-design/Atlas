"""P05 same-target workbench mirror: binding, projection, refresh, target-lost.

Every test drives BrowserMirror with a fake bound service/adapter (or the real
BrowserService over a fake CDP transport). No real browser, no network, no
second target: the fakes refuse navigate, record every read, and enforce
``assert_target`` so the same-target discipline is asserted, not assumed.
"""
from __future__ import annotations

import json
import unittest

import pytest

from services.browser import BrowserMirror
from services.browser.adapter import BrowserAdapter
from services.browser.cdp import CDPConnection
from services.browser.profile import BrowserError
from services.browser.service import BrowserService
from services.browser.target import TargetBinding, assert_target


class FakeBoundService:
    """BrowserService-shaped fake: mutable page state, records reads, refuses writes."""

    def __init__(self, binding: TargetBinding | None = None, page: dict | None = None):
        self._binding = binding if binding is not None else TargetBinding("sess", "T1")
        self.page = page if page is not None else {
            "url": "https://example.com/",
            "title": "Example",
            "body": "hello body",
            "screenshot": "base64png-1",
        }
        self.calls: list[tuple] = []
        self.closed = False

    @property
    def binding(self) -> TargetBinding:
        return self._binding

    def _check(self, target_id: str | None) -> None:
        assert_target(self._binding, target_id)
        if self.closed:
            raise BrowserError("TARGET_LOST", "bound target is closed")

    async def evaluate(self, expression: str, *, target_id: str | None = None) -> dict:
        self._check(target_id)
        self.calls.append(("evaluate", expression, target_id))
        if "location.href" in expression:
            value = self.page["url"]
        elif "document.title" in expression:
            value = self.page["title"]
        elif "innerText" in expression:
            value = self.page["body"]
        else:
            value = None
        return {"result": {"type": "string", "value": value}}

    async def screenshot(self, *, target_id: str | None = None) -> dict:
        self._check(target_id)
        self.calls.append(("screenshot", target_id))
        return {"data": self.page["screenshot"]}

    async def navigate(self, url: str, *, target_id: str | None = None) -> dict:
        raise AssertionError("mirror must never navigate (read-only projection, no second target)")

    async def close(self) -> None:
        # The controller closes the bound target; the mirror must never call this.
        self.calls.append(("close",))
        self.closed = True


class FakeBoundAdapter:
    """BrowserAdapter-shaped fake: observe() payload is the body snapshot."""

    def __init__(self, binding: TargetBinding | None = None, observed: dict | None = None):
        self._binding = binding if binding is not None else TargetBinding("sess", "T1")
        self.observed = observed if observed is not None else {
            "url": "https://example.org/",
            "title": "Org",
            "text": "observed body",
        }
        self.screenshot_data = "adapterpng-1"
        self.calls: list[tuple] = []
        self.closed = False

    @property
    def binding(self) -> TargetBinding:
        return self._binding

    def _check(self, target_id: str | None) -> None:
        assert_target(self._binding, target_id)
        if self.closed:
            raise BrowserError("TARGET_LOST", "bound target is closed")

    async def observe(self, *, target_id: str | None = None) -> dict:
        self._check(target_id)
        self.calls.append(("observe", target_id))
        return dict(self.observed)

    async def screenshot(self, *, target_id: str | None = None) -> dict:
        self._check(target_id)
        self.calls.append(("screenshot", target_id))
        return {"data": self.screenshot_data}

    async def navigate(self, url: str, *, target_id: str | None = None) -> dict:
        raise AssertionError("mirror must never navigate (read-only projection, no second target)")

    async def close(self) -> None:
        self.calls.append(("close",))
        self.closed = True


# --- binding: same authoritative target, never a new one --------------------


def test_mirror_binds_same_authoritative_target():
    fake = FakeBoundService()
    mirror = BrowserMirror(fake)
    assert mirror.binding is fake.binding
    assert mirror.target_id == fake.binding.target_id == "T1"


def test_mirror_without_binding_is_target_lost():
    class NoBinding:
        pass

    with pytest.raises(BrowserError) as exc:
        BrowserMirror(NoBinding())
    assert exc.value.code == "TARGET_LOST"


def test_mirror_empty_target_id_is_target_lost():
    fake = FakeBoundService(binding=TargetBinding("sess", ""))
    with pytest.raises(BrowserError) as exc:
        BrowserMirror(fake)
    assert exc.value.code == "TARGET_LOST"


def test_mirror_without_read_surface_is_validation_failed():
    class OnlyBinding:
        binding = TargetBinding("sess", "T1")

    with pytest.raises(BrowserError) as exc:
        BrowserMirror(OnlyBinding())
    assert exc.value.code == "VALIDATION_FAILED"


# --- projection + refresh ----------------------------------------------------


class MirrorProjectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_mirror_state_projects_url_title_screenshot_body(self):
        fake = FakeBoundService()
        mirror = BrowserMirror(fake)
        state = await mirror.mirror_state()
        self.assertEqual(state["target_id"], "T1")
        self.assertEqual(state["session_id"], "sess")
        self.assertEqual(state["url"], "https://example.com/")
        self.assertEqual(state["title"], "Example")
        self.assertEqual(state["screenshot_ref"], {"data": "base64png-1"})
        self.assertEqual(state["body_snapshot"], "hello body")

    async def test_refresh_rereads_changed_state(self):
        fake = FakeBoundService()
        mirror = BrowserMirror(fake)
        first = await mirror.refresh()
        fake.page.update(url="https://example.com/next", title="Next",
                         body="changed body", screenshot="base64png-2")
        second = await mirror.refresh()
        self.assertEqual(first["url"], "https://example.com/")
        self.assertEqual(second["url"], "https://example.com/next")
        self.assertEqual(second["title"], "Next")
        self.assertEqual(second["body_snapshot"], "changed body")
        self.assertEqual(second["screenshot_ref"], {"data": "base64png-2"})
        self.assertEqual(second["target_id"], "T1")  # same target across refreshes
        self.assertEqual((await mirror.mirror_state())["url"], "https://example.com/next")

    async def test_mirror_state_caches_until_refresh(self):
        fake = FakeBoundService()
        mirror = BrowserMirror(fake)
        await mirror.mirror_state()
        fake.page["title"] = "Mutated"
        self.assertEqual((await mirror.mirror_state())["title"], "Example")  # cached projection
        self.assertEqual((await mirror.refresh())["title"], "Mutated")

    async def test_every_read_names_the_bound_target(self):
        fake = FakeBoundService()
        mirror = BrowserMirror(fake)
        await mirror.refresh()
        await mirror.refresh()
        self.assertTrue(fake.calls)
        for kind, *rest in fake.calls:
            self.assertIn(kind, ("evaluate", "screenshot"))
            self.assertEqual(rest[-1], "T1")  # explicit bound target_id on every read

    async def test_adapter_observe_projection(self):
        fake = FakeBoundAdapter()
        self.assertIsInstance(fake, BrowserAdapter)
        mirror = BrowserMirror(fake)
        self.assertIs(mirror.binding, fake.binding)
        state = await mirror.refresh()
        self.assertEqual(state["target_id"], "T1")
        self.assertEqual(state["url"], "https://example.org/")
        self.assertEqual(state["title"], "Org")
        self.assertEqual(state["body_snapshot"],
                         {"url": "https://example.org/", "title": "Org", "text": "observed body"})
        self.assertEqual(state["screenshot_ref"], {"data": "adapterpng-1"})
        self.assertEqual([c[0] for c in fake.calls], ["observe", "screenshot"])
        self.assertTrue(all(c[-1] == "T1" for c in fake.calls))

    async def test_adapter_observe_without_url_title_projects_none(self):
        fake = FakeBoundAdapter(observed={"text": "only body"})
        state = await BrowserMirror(fake).refresh()
        self.assertIsNone(state["url"])  # honestly unknown, never invented
        self.assertIsNone(state["title"])
        self.assertEqual(state["body_snapshot"], {"text": "only body"})


# --- closed/missing target: structured error, never a fake snapshot ----------


class MirrorTargetLostTests(unittest.IsolatedAsyncioTestCase):
    async def test_closed_target_raises_target_lost_not_stale_snapshot(self):
        fake = FakeBoundService()
        mirror = BrowserMirror(fake)
        await mirror.refresh()  # a real projection exists in the cache
        reads_before = len(fake.calls)
        await fake.close()  # controller closes the bound target
        with self.assertRaises(BrowserError) as ctx:
            await mirror.mirror_state()
        self.assertEqual(ctx.exception.code, "TARGET_LOST")
        with self.assertRaises(BrowserError) as ctx2:
            await mirror.refresh()
        self.assertEqual(ctx2.exception.code, "TARGET_LOST")
        self.assertEqual(len(fake.calls), reads_before + 1)  # only the controller's close, no reads

    async def test_mid_read_target_loss_invalidates_cache(self):
        fake = FakeBoundService()
        mirror = BrowserMirror(fake)
        await mirror.refresh()

        async def dying_evaluate(expression, *, target_id=None):
            raise BrowserError("TARGET_LOST", "target closed mid-read")

        fake.evaluate = dying_evaluate
        with self.assertRaises(BrowserError) as ctx:
            await mirror.refresh()
        self.assertEqual(ctx.exception.code, "TARGET_LOST")
        with self.assertRaises(BrowserError):
            await mirror.mirror_state()  # cache dropped: no stale snapshot served

    async def test_closed_during_read_translates_to_target_lost(self):
        fake = FakeBoundService()
        mirror = BrowserMirror(fake)

        async def dying_screenshot(*, target_id=None):
            fake.closed = True
            raise BrowserError("CDP_ERROR", "target closed during capture")

        fake.screenshot = dying_screenshot
        with self.assertRaises(BrowserError) as ctx:
            await mirror.refresh()
        self.assertEqual(ctx.exception.code, "TARGET_LOST")

    async def test_other_browser_errors_propagate_unchanged(self):
        fake = FakeBoundService()
        mirror = BrowserMirror(fake)

        async def broken_screenshot(*, target_id=None):
            raise BrowserError("CDP_ERROR", "capture failed")

        fake.screenshot = broken_screenshot
        with self.assertRaises(BrowserError) as ctx:
            await mirror.refresh()
        self.assertEqual(ctx.exception.code, "CDP_ERROR")
        with self.assertRaises(BrowserError):
            await mirror.mirror_state()  # failed projection is never served


# --- real BrowserService over a fake transport: wire-level same-target proof --


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.sent = []
        self.closed = False

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def recv(self):
        return json.dumps(self.responses.pop(0))

    async def close(self):
        self.closed = True


class MirrorOverRealServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_wire_reads_stay_on_bound_session_and_target(self):
        transport = FakeTransport([
            {"id": 1, "result": {"result": {"type": "string", "value": "https://example.com/"}}},
            {"id": 2, "result": {"result": {"type": "string", "value": "Example"}}},
            {"id": 3, "result": {"result": {"type": "string", "value": "hello body"}}},
            {"id": 4, "result": {"data": "base64png"}},
        ])
        service = BrowserService(CDPConnection(transport), TargetBinding("sess", "T1"))
        mirror = BrowserMirror(service)
        self.assertIs(mirror.binding, service.binding)
        state = await mirror.refresh()
        self.assertEqual(state["target_id"], "T1")
        self.assertEqual(state["url"], "https://example.com/")
        self.assertEqual(state["title"], "Example")
        self.assertEqual(state["body_snapshot"], "hello body")
        self.assertEqual(state["screenshot_ref"], {"data": "base64png"})
        # Only reads on the bound session: no navigate, no target creation, no close.
        self.assertEqual([m["method"] for m in transport.sent],
                         ["Runtime.evaluate", "Runtime.evaluate", "Runtime.evaluate",
                          "Page.captureScreenshot"])
        self.assertTrue(all(m["sessionId"] == "sess" for m in transport.sent))
        self.assertEqual(transport.sent[0]["params"]["expression"], "location.href")
        self.assertEqual(transport.sent[1]["params"]["expression"], "document.title")
        self.assertFalse(transport.closed)

    async def test_repeated_projection_only_reads_bound_target(self):
        fake = FakeBoundService()
        mirror = BrowserMirror(fake)
        for _ in range(3):
            await mirror.refresh()
            await mirror.mirror_state()
        # navigate() raises AssertionError if ever called; close() would be recorded.
        self.assertEqual({c[0] for c in fake.calls}, {"evaluate", "screenshot"})
        self.assertTrue(all(c[-1] == "T1" for c in fake.calls))
