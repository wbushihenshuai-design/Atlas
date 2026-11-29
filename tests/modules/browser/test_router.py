"""Browser owner HTTP/WS face: launch/bind/observe/actions/close + mirror.

Everything is faked: the launcher is the REAL ``BrowserLauncher`` driven by a
fake ``popen`` that writes ``DevToolsActivePort`` into the isolated profile (so
the real port-discovery path runs on a temp dir), the CDP endpoint is a fake
transport answering one command per send, and the websocket mirror is a fake
projection. No real Chromium, no display, no network.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.browser.adapter import BROWSER_CAPABILITIES
from services.browser.launcher import BrowserLauncher
from services.browser.profile import BrowserError
from services.browser.router import (
    _WS_NOT_BOUND_CODE,
    BrowserRuntime,
    create_router,
    default_runtime,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic-browser-frame"
PNG_B64 = base64.b64encode(PNG).decode("ascii")
BASE = "/internal/v1/browser"
LANDING_URL = "https://example.test/landing"
LANDING_TITLE = "Landing"


# ------------------------------------------------------------------- harness
class FakeProcess:
    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid
        self.terminated = False

    def terminate(self) -> None:
        self.terminated = True


def _profile_from_args(args: list[str]) -> Path:
    for arg in args:
        if arg.startswith("--user-data-dir="):
            return Path(arg.split("=", 1)[1])
    raise AssertionError(f"no --user-data-dir in {args}")


class FakeTransport:
    """One CDP response per command; records every method sent."""

    def __init__(self, responder: Any) -> None:
        self._responder = responder
        self.methods: list[str] = []
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self._reply: dict[str, Any] | None = None

    async def send(self, data: str) -> None:
        message = json.loads(data)
        self.sent.append(message)
        self.methods.append(message["method"])
        self._reply = self._responder(message)

    async def recv(self) -> str:
        assert self._reply is not None
        return json.dumps(self._reply)

    async def close(self) -> None:
        self.closed = True


def ok(message: dict[str, Any], result: Any = None) -> dict[str, Any]:
    return {"id": message["id"], "result": {} if result is None else result}


def cdp_error(message: dict[str, Any], text: str = "command failed") -> dict[str, Any]:
    return {"id": message["id"], "error": {"message": text}}


def default_responder(message: dict[str, Any]) -> dict[str, Any]:
    method = message["method"]
    params = message.get("params") or {}
    if method == "Target.getTargets":
        return ok(message, {"targetInfos": [{"targetId": "T1", "type": "page",
                                             "url": "about:blank", "title": ""}]})
    if method == "Target.attachToTarget":
        return ok(message, {"sessionId": "S1"})
    if method == "Runtime.evaluate":
        expression = params.get("expression", "")
        if expression == "location.href":
            value: Any = LANDING_URL
        elif expression == "document.title":
            value = LANDING_TITLE
        elif "document.querySelector" in expression:
            value = json.dumps({"x": 10, "y": 20})
        else:
            value = True
        return ok(message, {"result": {"type": "string", "value": value}})
    if method == "Page.captureScreenshot":
        return ok(message, {"data": PNG_B64})
    if method == "Page.navigate":
        return ok(message, {"frameId": "F1"})
    return ok(message, {})


class Harness:
    """One runtime + app wired to fakes (no real browser anywhere)."""

    def __init__(self, tmp_path: Path, *, write_endpoint: bool = True,
                 port: int = 55001, ws_path: str = "/devtools/browser/abc",
                 pid: int = 4242, responder: Any = None,
                 fail_methods: tuple[str, ...] = (),
                 platform_name: str = "Windows",
                 environ: dict[str, str] | None = None,
                 headless_default: bool = False,
                 executable: Path | None = Path("/usr/bin/chromium"),
                 mirror_factory: Any = None) -> None:
        self.tmp_path = tmp_path
        self.endpoints: list[str] = []
        self.launch_args: list[list[str]] = []
        self.launch_count = 0
        self.process_box: dict[str, FakeProcess] = {}

        def popen(args: list[str]) -> FakeProcess:
            self.launch_args.append(list(args))
            self.launch_count += 1
            process = FakeProcess(pid)
            self.process_box["process"] = process
            if write_endpoint:
                profile = _profile_from_args(args)
                (profile / "DevToolsActivePort").write_text(
                    f"{port}\n{ws_path}\n", encoding="utf-8")
            return process

        base_responder = responder or default_responder

        def responder_with_failures(message: dict[str, Any]) -> dict[str, Any]:
            if message["method"] in fail_methods:
                return cdp_error(message, f"{message['method']} failed")
            return base_responder(message)

        self.transport = FakeTransport(responder_with_failures)

        async def connect(endpoint: str) -> FakeTransport:
            self.endpoints.append(endpoint)
            return self.transport

        def finder() -> Path:
            if executable is None:
                raise BrowserError("BROWSER_UNAVAILABLE",
                                   "no installed Chromium/Chrome/Edge found")
            return executable

        self.runtime = BrowserRuntime(
            profile_base=tmp_path / "profiles", find_executable_fn=finder,
            launcher=BrowserLauncher(popen=popen), connect=connect,
            platform_name=platform_name,
            environ=environ if environ is not None else {"DISPLAY": ":0"},
            startup_timeout=0.05, default_headless=headless_default,
            mirror_factory=mirror_factory, frame_interval=0.01)

    def client(self) -> TestClient:
        app = FastAPI()
        app.include_router(create_router(self.runtime))
        return TestClient(app, raise_server_exceptions=False)


@pytest.fixture()
def harness(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


# ------------------------------------------------------------------ metadata
def test_capabilities_matches_declared_set(harness: Harness) -> None:
    with harness.client() as client:
        response = client.get(f"{BASE}/capabilities")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["capabilities"] == sorted(BROWSER_CAPABILITIES)
    assert Path(body["executable"]) == Path("/usr/bin/chromium")
    assert body["backend"] == "chromium"
    assert set(body) == {"backend", "capabilities", "executable"}
    assert harness.launch_count == 0  # discovery never starts a browser


def test_capabilities_executable_null_when_nothing_installed(tmp_path: Path) -> None:
    harness = Harness(tmp_path, executable=None)
    with harness.client() as client:
        body = client.get(f"{BASE}/capabilities").json()
    assert body["executable"] is None
    assert body["capabilities"] == sorted(BROWSER_CAPABILITIES)


def test_health_contract(harness: Harness) -> None:
    with harness.client() as client:
        assert client.get("/health").json() == {"ok": True, "owner": "browser", "version": "0.2.0"}
        assert client.get("/health/live").json() == {"ok": True, "owner": "browser",
                                                     "version": "0.2.0"}


def test_default_runtime_is_a_process_singleton(tmp_path: Path) -> None:
    first = default_runtime(tmp_path / "profiles")
    assert default_runtime() is first
    assert default_runtime(tmp_path / "elsewhere") is first


# -------------------------------------------------------------------- launch
def test_launch_field_shape_and_devtools_port(harness: Harness) -> None:
    with harness.client() as client:
        response = client.post(f"{BASE}/launch", json={"url": LANDING_URL})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {"pid": 4242, "debug_port": 55001,
                    "ws_endpoint": "ws://127.0.0.1:55001/devtools/browser/abc",
                    "target_id": "T1", "bound": True}
    assert set(body) == {"pid", "debug_port", "ws_endpoint", "target_id", "bound"}

    # The REAL launcher built the isolated, ephemeral-port command line.
    args = harness.launch_args[0]
    assert Path(args[0]) == Path("/usr/bin/chromium")
    assert "--remote-debugging-port=0" in args
    assert "--no-first-run" in args
    assert "--headless=new" not in args  # visible window is the default
    profile = _profile_from_args(args)
    assert profile.parent == harness.tmp_path / "profiles"
    # The endpoint was read from DevToolsActivePort, never a hard-coded 9222.
    assert harness.endpoints == ["ws://127.0.0.1:55001/devtools/browser/abc"]
    assert harness.transport.methods[:2] == ["Target.getTargets", "Target.attachToTarget"]
    assert "Page.navigate" in harness.transport.methods


def test_launch_missing_devtools_port_is_launch_failed(tmp_path: Path) -> None:
    harness = Harness(tmp_path, write_endpoint=False)
    with harness.client() as client:
        response = client.post(f"{BASE}/launch", json={})
        unbound = client.get(f"{BASE}/observe")
    assert response.status_code == 500, response.text
    error = response.json()["error"]
    assert error["code"] == "BROWSER_LAUNCH_FAILED"
    assert error["retryable"] is True
    assert "DevToolsActivePort" in error["message"]
    assert set(error) == {"code", "message", "retryable"}
    # The half-started child was reclaimed and no session was left behind.
    assert harness.process_box["process"].terminated is True
    assert harness.runtime.session is None
    assert unbound.status_code == 409


def test_launch_tears_down_when_the_first_navigation_fails(tmp_path: Path) -> None:
    harness = Harness(tmp_path, fail_methods=("Page.navigate",))
    with harness.client() as client:
        response = client.post(f"{BASE}/launch", json={"url": LANDING_URL})
        after = client.get(f"{BASE}/observe")
    assert response.status_code == 500, response.text
    assert response.json()["error"]["code"] == "BROWSER_LAUNCH_FAILED"
    # A launch that cannot navigate is not left half-alive.
    assert harness.process_box["process"].terminated is True
    assert harness.runtime.session is None
    assert after.status_code == 409


def test_launch_twice_never_starts_a_second_chromium(harness: Harness) -> None:
    with harness.client() as client:
        assert client.post(f"{BASE}/launch", json={}).status_code == 200
        second = client.post(f"{BASE}/launch", json={})
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "BROWSER_ALREADY_RUNNING"
    assert harness.launch_count == 1


def test_launch_rejects_non_http_url_before_starting(harness: Harness) -> None:
    with harness.client() as client:
        response = client.post(f"{BASE}/launch", json={"url": "file:///etc/passwd"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"
    assert harness.launch_count == 0


def test_launch_refuses_profile_escape(harness: Harness) -> None:
    with harness.client() as client:
        response = client.post(f"{BASE}/launch", json={"profile": "../escape"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"
    assert harness.launch_count == 0


def test_launch_rejects_unknown_and_mistyped_fields(harness: Harness) -> None:
    with harness.client() as client:
        unknown = client.post(f"{BASE}/launch", json={"visible": True})
        mistyped = client.post(f"{BASE}/launch", json={"headless": "yes"})
        broken = client.post(f"{BASE}/launch", content=b"{not json")
    assert unknown.status_code == 400
    assert "visible" in unknown.json()["error"]["message"]
    assert mistyped.status_code == 400
    assert broken.status_code == 400
    assert harness.launch_count == 0


def test_launch_headless_body_wins_and_linux_needs_a_display(tmp_path: Path) -> None:
    environ: dict[str, str] = {}
    harness = Harness(tmp_path, platform_name="Linux", environ=environ)
    with harness.client() as client:
        blind = client.post(f"{BASE}/launch", json={})
        hidden = client.post(f"{BASE}/launch", json={"headless": True})
    assert blind.status_code == 503
    assert blind.json()["error"]["code"] == "BROWSER_UNAVAILABLE"
    assert "headless=true" in blind.json()["error"]["message"]
    assert hidden.status_code == 200, hidden.text
    assert "--headless=new" in harness.launch_args[0]


# ---------------------------------------------------------------------- bind
def test_bind_then_observe_reports_the_bound_target(harness: Harness) -> None:
    endpoint = "ws://127.0.0.1:55001/devtools/browser/abc"
    with harness.client() as client:
        bound = client.post(f"{BASE}/bind", json={"ws_endpoint": endpoint, "target_id": "T1"})
        assert bound.status_code == 200, bound.text
        body = bound.json()
        assert body["bound"] is True
        assert body["target"] == {"target_id": "T1", "session_id": "S1",
                                  "url": LANDING_URL, "title": LANDING_TITLE}

        observed = client.get(f"{BASE}/observe")
    assert observed.status_code == 200, observed.text
    body = observed.json()
    assert body["url"] == LANDING_URL
    assert body["title"] == LANDING_TITLE
    assert body["bound"] is True
    assert body["screenshot_sha256"] is not None and len(body["screenshot_sha256"]) == 64
    assert set(body) == {"url", "title", "bound", "screenshot_sha256"}
    # Bind only attaches: it never launches or terminates anything.
    assert harness.launch_count == 0


def test_bind_is_loopback_only(harness: Harness) -> None:
    with harness.client() as client:
        response = client.post(f"{BASE}/bind", json={
            "ws_endpoint": "ws://203.0.113.9:9222/devtools/browser/x", "target_id": "T1"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    assert harness.endpoints == []


def test_bind_again_on_the_same_endpoint_rebinds(harness: Harness) -> None:
    endpoint = "ws://127.0.0.1:55001/devtools/browser/abc"
    with harness.client() as client:
        client.post(f"{BASE}/bind", json={"ws_endpoint": endpoint, "target_id": "T1"})
        rebound = client.post(f"{BASE}/bind", json={"ws_endpoint": endpoint, "target_id": "T2"})
        observed = client.get(f"{BASE}/observe")
    assert rebound.status_code == 200, rebound.text
    assert rebound.json()["target"]["target_id"] == "T2"
    assert harness.runtime.session.target_id == "T2"
    # The previous flat session was released, not silently leaked.
    assert "Target.detachFromTarget" in harness.transport.methods
    attaches = [message for message in harness.transport.sent
                if message["method"] == "Target.attachToTarget"]
    assert attaches[-1]["params"] == {"targetId": "T2", "flatten": True}
    assert observed.json()["bound"] is True


def test_bind_another_endpoint_while_bound_is_refused(harness: Harness) -> None:
    with harness.client() as client:
        client.post(f"{BASE}/bind", json={
            "ws_endpoint": "ws://127.0.0.1:55001/devtools/browser/abc", "target_id": "T1"})
        other = client.post(f"{BASE}/bind", json={
            "ws_endpoint": "ws://127.0.0.1:55002/devtools/browser/other", "target_id": "T9"})
    assert other.status_code == 409
    assert other.json()["error"]["code"] == "BROWSER_ALREADY_RUNNING"
    assert harness.endpoints == ["ws://127.0.0.1:55001/devtools/browser/abc"]


def test_observe_and_screenshot_unbound_are_409(harness: Harness) -> None:
    with harness.client() as client:
        observed = client.get(f"{BASE}/observe")
        shot = client.get(f"{BASE}/screenshot")
    for response in (observed, shot):
        assert response.status_code == 409, response.text
        error = response.json()["error"]
        assert error["code"] == "BROWSER_NOT_BOUND"
        assert error["retryable"] is False
        assert set(error) == {"code", "message", "retryable"}


# ----------------------------------------------------------- screenshot bytes
def test_screenshot_returns_raw_png(harness: Harness) -> None:
    with harness.client() as client:
        client.post(f"{BASE}/launch", json={})
        response = client.get(f"{BASE}/screenshot")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "image/png"
    assert response.content == PNG


# ------------------------------------------------------------------- actions
def test_actions_stop_at_first_failure(harness: Harness) -> None:
    harness = Harness(harness.tmp_path, fail_methods=("Page.navigate",))
    with harness.client() as client:
        client.post(f"{BASE}/launch", json={})
        before = list(harness.transport.methods)
        response = client.post(f"{BASE}/actions", json={"actions": [
            {"kind": "screenshot"},
            {"kind": "navigate", "url": LANDING_URL},
            {"kind": "screenshot"},
        ]})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["stopped_at"] == 1
    assert len(body["results"]) == 2
    assert body["results"][0]["ok"] is True
    assert body["results"][0]["kind"] == "screenshot"
    assert body["results"][1]["ok"] is False
    assert body["results"][1]["kind"] == "navigate"
    assert body["results"][1]["detail"]["error"]["code"] == "CDP_ERROR"
    # The third action never ran: exactly one capture for the whole batch.
    assert harness.transport.methods[len(before):].count("Page.captureScreenshot") == 1
    assert "Page.navigate" in harness.transport.methods[len(before):]


def test_actions_success_reports_no_stop(harness: Harness) -> None:
    with harness.client() as client:
        client.post(f"{BASE}/launch", json={})
        response = client.post(f"{BASE}/actions", json={"actions": [
            {"kind": "navigate", "url": LANDING_URL},
            {"kind": "click", "selector": "#submit"},
            {"kind": "type", "selector": "#q", "text": "atlas"},
            {"kind": "screenshot"},
        ]})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["stopped_at"] is None
    assert [entry["kind"] for entry in body["results"]] == ["navigate", "click", "type", "screenshot"]
    assert all(entry["ok"] for entry in body["results"])
    assert body["results"][1]["detail"] == {"x": 10, "y": 20}
    assert body["results"][2]["detail"] == {"text_length": 5}
    assert body["results"][3]["detail"]["byte_length"] == len(PNG)
    assert len(body["results"][3]["detail"]["screenshot_sha256"]) == 64
    methods = harness.transport.methods
    assert methods.count("Input.dispatchMouseEvent") == 2  # pressed + released
    assert "Input.insertText" in methods


def test_actions_validate_the_whole_batch_first(harness: Harness) -> None:
    with harness.client() as client:
        client.post(f"{BASE}/launch", json={})
        before = list(harness.transport.methods)
        unknown = client.post(f"{BASE}/actions", json={"actions": [
            {"kind": "screenshot"}, {"kind": "teleport"}]})
        empty = client.post(f"{BASE}/actions", json={"actions": []})
        bad_click = client.post(f"{BASE}/actions", json={"actions": [{"kind": "click"}]})
        bad_nav = client.post(f"{BASE}/actions", json={"actions": [{"kind": "navigate"}]})
    for response in (unknown, empty, bad_click, bad_nav):
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "VALIDATION_FAILED"
    # A schema error executes NOTHING (no half-run batch).
    assert harness.transport.methods == before


def test_actions_unbound_is_409(harness: Harness) -> None:
    with harness.client() as client:
        response = client.post(f"{BASE}/actions", json={"actions": [{"kind": "screenshot"}]})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "BROWSER_NOT_BOUND"


def test_actions_close_ends_the_session(harness: Harness) -> None:
    with harness.client() as client:
        client.post(f"{BASE}/launch", json={})
        closed = client.post(f"{BASE}/actions", json={"actions": [{"kind": "close"}]})
        after = client.get(f"{BASE}/observe")
    assert closed.status_code == 200, closed.text
    assert closed.json() == {"results": [{"kind": "close", "ok": True,
                                         "detail": {"closed": True}}],
                             "stopped_at": None}
    assert harness.process_box["process"].terminated is True
    assert after.status_code == 409


def test_actions_after_close_in_the_same_batch_stop(harness: Harness) -> None:
    with harness.client() as client:
        client.post(f"{BASE}/launch", json={})
        response = client.post(f"{BASE}/actions", json={"actions": [
            {"kind": "close"}, {"kind": "screenshot"}]})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["stopped_at"] == 1  # close completed, the capture did not
    assert [entry["ok"] for entry in body["results"]] == [True, False]
    assert body["results"][1]["detail"]["error"]["code"] == "BROWSER_NOT_BOUND"


# --------------------------------------------------------------------- close
def test_close_only_claims_our_own_pid(harness: Harness) -> None:
    with harness.client() as client:
        client.post(f"{BASE}/launch", json={})
        foreign = client.post(f"{BASE}/close", json={"pid": 9999})
        still_bound = client.get(f"{BASE}/observe")
        survived_foreign_pid = not harness.process_box["process"].terminated
        own = client.post(f"{BASE}/close", json={"pid": 4242})
        reclaimed_own_pid = harness.process_box["process"].terminated
        again = client.post(f"{BASE}/close", json={})
    assert foreign.status_code == 200
    assert foreign.json() == {"closed": False}
    assert survived_foreign_pid is True
    assert still_bound.status_code == 200  # a foreign pid changed nothing
    assert own.json() == {"closed": True}
    assert reclaimed_own_pid is True
    assert again.json() == {"closed": False}
    assert harness.transport.closed is True


def test_close_never_kills_a_browser_it_did_not_start(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    endpoint = "ws://127.0.0.1:55001/devtools/browser/abc"
    with harness.client() as client:
        client.post(f"{BASE}/bind", json={"ws_endpoint": endpoint, "target_id": "T1"})
        foreign = client.post(f"{BASE}/close", json={"pid": 4242})
        own = client.post(f"{BASE}/close", json={})
    assert foreign.json() == {"closed": False}  # we do not own pid 4242 here
    assert own.json() == {"closed": True}       # closing our own connection is fine
    assert harness.launch_count == 0
    assert "process" not in harness.process_box


# -------------------------------------------------------------------- mirror
class FakeMirror:
    """Projects two states, then reports the bound target as lost."""

    def __init__(self, states: list[dict[str, Any]]) -> None:
        self._states = list(states)
        self.refreshes = 0
        self.closed = False

    async def refresh(self) -> dict[str, Any]:
        self.refreshes += 1
        if not self._states:
            raise BrowserError("TARGET_LOST", "bound target T1 is closed")
        return self._states.pop(0)

    async def close(self) -> None:
        self.closed = True


def _mirror_state(url: str, title: str, data: str = PNG_B64) -> dict[str, Any]:
    return {"target_id": "T1", "session_id": "S1", "url": url, "title": title,
            "screenshot_ref": {"data": data}, "body_snapshot": "body"}


def test_mirror_streams_frames_and_cleans_up(tmp_path: Path) -> None:
    mirror = FakeMirror([_mirror_state(LANDING_URL, LANDING_TITLE),
                         _mirror_state(LANDING_URL, "Landing 2")])
    harness = Harness(tmp_path, mirror_factory=lambda _service: mirror)
    messages: list[dict[str, Any]] = []
    with harness.client() as client:
        client.post(f"{BASE}/launch", json={})
        with client.websocket_connect(f"{BASE}/mirror") as socket:
            while True:
                try:
                    messages.append(socket.receive_json())
                except Exception:  # noqa: BLE001 - starlette raises WebSocketDisconnect
                    break
    frames = [entry for entry in messages if entry["type"] == "frame"]
    events = [entry for entry in messages if entry["type"] == "event"]
    assert len(frames) >= 2
    assert frames[0] == {"type": "frame", "data": PNG_B64}
    assert events[0]["event"]["kind"] == "state"
    assert events[0]["event"]["url"] == LANDING_URL
    assert events[-1]["event"]["kind"] == "error"
    assert events[-1]["event"]["error"]["code"] == "TARGET_LOST"
    assert mirror.closed is True  # disconnect/loss released the mirror
    assert harness.runtime.session is not None  # the session itself stays usable


def test_mirror_unbound_reports_the_envelope_then_closes(harness: Harness) -> None:
    with harness.client() as client:
        with client.websocket_connect(f"{BASE}/mirror") as socket:
            message = socket.receive_json()
            with pytest.raises(Exception):  # noqa: B017 - WebSocketDisconnect after close
                socket.receive_json()
    assert message["type"] == "event"
    assert message["event"]["kind"] == "error"
    assert message["event"]["error"]["code"] == "BROWSER_NOT_BOUND"
    assert _WS_NOT_BOUND_CODE == 4409


def test_mirror_cleanup_survives_a_broken_projection(harness: Harness) -> None:
    class Exploding:
        def __init__(self) -> None:
            self.closed = False

        async def refresh(self) -> dict[str, Any]:
            raise BrowserError("CDP_ERROR", "capture failed")

        async def close(self) -> None:
            self.closed = True

    mirror = Exploding()
    runtime = harness.runtime
    runtime._mirror_factory = lambda _service: mirror  # noqa: SLF001 - test seam
    messages: list[dict[str, Any]] = []
    with harness.client() as client:
        client.post(f"{BASE}/launch", json={})
        with client.websocket_connect(f"{BASE}/mirror") as socket:
            while True:
                try:
                    messages.append(socket.receive_json())
                except Exception:  # noqa: BLE001
                    break
    assert messages[-1]["event"]["error"]["code"] == "CDP_ERROR"
    assert mirror.closed is True