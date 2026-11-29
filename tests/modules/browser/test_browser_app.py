"""browser composition app (deploy/compose/browser_app.py).

The factory must be a legitimate uvicorn ``--factory`` (no required arguments),
own exactly ONE runtime per process, keep the deployment posture (no docs, no
openapi) and expose the owner routes. Launches stay faked: the composition test
only proves wiring + env knobs, never a real Chromium.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, Iterable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from deploy.compose import browser_app
from deploy.compose.browser_app import create_app
from services.browser.adapter import BROWSER_CAPABILITIES
from services.browser.launcher import BrowserLauncher
from services.browser.router import BrowserRuntime

BASE = "/internal/v1/browser"
PNG = b"\x89PNG\r\n\x1a\n" + b"composition-frame"
PNG_B64 = base64.b64encode(PNG).decode("ascii")


# --------------------------------------------------------------------- fakes
class FakeProcess:
    def __init__(self, pid: int = 5150) -> None:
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
    def __init__(self) -> None:
        self.methods: list[str] = []
        self.closed = False
        self._reply: dict[str, Any] | None = None

    async def send(self, data: str) -> None:
        message = json.loads(data)
        self.methods.append(message["method"])
        params = message.get("params") or {}
        method = message["method"]
        if method == "Target.getTargets":
            result: Any = {"targetInfos": [{"targetId": "T7", "type": "page",
                                            "url": "about:blank", "title": ""}]}
        elif method == "Target.attachToTarget":
            result = {"sessionId": "S7"}
        elif method == "Runtime.evaluate":
            expression = params.get("expression", "")
            value = "https://example.test/app" if expression == "location.href" else "App"
            result = {"result": {"type": "string", "value": value}}
        elif method == "Page.captureScreenshot":
            result = {"data": PNG_B64}
        elif method == "Page.navigate":
            result = {"frameId": "F7"}
        else:
            result = {}
        self._reply = {"id": message["id"], "result": result}

    async def recv(self) -> str:
        assert self._reply is not None
        return json.dumps(self._reply)

    async def close(self) -> None:
        self.closed = True


def make_runtime(tmp_path: Path, *, headless_default: bool = False) -> tuple[BrowserRuntime,
                                                                            dict[str, Any]]:
    captured: dict[str, Any] = {"args": [], "process": None, "endpoints": []}

    def popen(args: list[str]) -> FakeProcess:
        captured["args"].append(list(args))
        process = FakeProcess()
        captured["process"] = process
        profile = _profile_from_args(args)
        (profile / "DevToolsActivePort").write_text("55123\n/devtools/browser/app\n",
                                                    encoding="utf-8")
        return process

    transport = FakeTransport()

    async def connect(endpoint: str) -> FakeTransport:
        captured["endpoints"].append(endpoint)
        return transport

    runtime = BrowserRuntime(
        profile_base=tmp_path / "profiles",
        find_executable_fn=lambda: Path("/usr/bin/chromium"),
        launcher=BrowserLauncher(popen=popen),
        connect=connect,
        platform_name="Windows",
        environ={"DISPLAY": ":0"},
        startup_timeout=0.05,
        default_headless=headless_default,
        frame_interval=0.01,
    )
    captured["transport"] = transport
    return runtime, captured


def iter_route_entries(app: FastAPI) -> list[Any]:
    """Expand deferred ``include_router`` placeholders (same walk as the smoke suite)."""
    entries: list[Any] = []

    def walk(routes: Iterable[Any]) -> None:
        for route in routes:
            expand = getattr(route, "effective_candidates", None)
            if expand is not None:
                try:
                    children = expand() if callable(expand) else expand
                except Exception:  # noqa: BLE001
                    children = None
                if children:
                    walk(children)
                    continue
            entries.append(route)

    walk(app.router.routes)
    return entries


def route_paths(app: FastAPI) -> set[str]:
    """Registered templates, including websockets (their effective path is empty)."""
    paths: set[str] = set()
    for entry in iter_route_entries(app):
        path = getattr(entry, "path", None)
        if not path:
            path = getattr(getattr(entry, "original_route", None), "path", None)
        if path:
            paths.add(path)
    return paths


@pytest.fixture()
def compose_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Synthetic data root; no ambient ATLAS_* knob is allowed to leak in."""
    import os

    for key in list(os.environ):
        if key.startswith("ATLAS_"):
            monkeypatch.delenv(key, raising=False)
    values = {"ATLAS_DATA_SERVICES_ROOT": str(tmp_path / "data-services")}
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return values


# --------------------------------------------------------------------- tests
def test_create_app_registers_the_owner_face(compose_env: dict[str, str],
                                             tmp_path: Path) -> None:
    runtime, _captured = make_runtime(tmp_path)
    app = create_app(runtime=runtime)
    assert isinstance(app, FastAPI)
    assert app.title == "atlas-browser-service"
    assert app.version == "0.2.0"
    # Deployment posture: no interactive docs on the composed app.
    assert app.docs_url is None and app.redoc_url is None and app.openapi_url is None
    assert app.state.browser_runtime is runtime

    paths = route_paths(app)
    expected = {
        "/health", "/health/live",
        f"{BASE}/capabilities", f"{BASE}/launch", f"{BASE}/close", f"{BASE}/bind",
        f"{BASE}/observe", f"{BASE}/actions", f"{BASE}/screenshot", f"{BASE}/mirror",
    }
    assert expected <= paths, sorted(expected - paths)


def test_health_and_capabilities_over_the_composed_app(compose_env: dict[str, str],
                                                       tmp_path: Path) -> None:
    runtime, _captured = make_runtime(tmp_path)
    app = create_app(runtime=runtime)
    with TestClient(app, raise_server_exceptions=False) as client:
        health = client.get("/health")
        capabilities = client.get(f"{BASE}/capabilities")
        unbound = client.get(f"{BASE}/observe")
    assert health.status_code == 200
    assert health.json() == {"ok": True, "owner": "browser", "version": "0.2.0"}
    assert capabilities.status_code == 200
    body = capabilities.json()
    assert body["capabilities"] == sorted(BROWSER_CAPABILITIES)
    assert body["backend"] == "chromium"
    assert Path(body["executable"]) == Path("/usr/bin/chromium")
    # Composing the app starts nothing and binds nothing.
    assert unbound.status_code == 409


def test_launch_over_the_composed_app_binds_a_target(compose_env: dict[str, str],
                                                     tmp_path: Path) -> None:
    runtime, captured = make_runtime(tmp_path)
    app = create_app(runtime=runtime)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(f"{BASE}/launch", json={"url": "https://example.test/app"})
        observed = client.get(f"{BASE}/observe")
        shot = client.get(f"{BASE}/screenshot")
    assert response.status_code == 200, response.text
    assert response.json() == {"pid": 5150, "debug_port": 55123,
                               "ws_endpoint": "ws://127.0.0.1:55123/devtools/browser/app",
                               "target_id": "T7", "bound": True}
    assert observed.json()["url"] == "https://example.test/app"
    assert shot.status_code == 200 and shot.content == PNG
    # The profile the composition asked for lives under the synthetic data root.
    profile = _profile_from_args(captured["args"][0])
    assert str(profile).startswith(str(tmp_path / "profiles"))


def test_headless_env_knob_reaches_the_launch(compose_env: dict[str, str],
                                              tmp_path: Path,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLAS_BROWSER_HEADLESS", "1")
    runtime, captured = make_runtime(tmp_path)
    app = create_app(runtime=runtime)
    assert runtime.default_headless is True
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(f"{BASE}/launch", json={})
    assert response.status_code == 200, response.text
    assert "--headless=new" in captured["args"][0]


def test_launch_body_headless_false_beats_the_env_knob(compose_env: dict[str, str],
                                                       tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLAS_BROWSER_HEADLESS", "1")
    runtime, captured = make_runtime(tmp_path)
    app = create_app(runtime=runtime)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(f"{BASE}/launch", json={"headless": False})
    assert response.status_code == 200, response.text
    assert "--headless=new" not in captured["args"][0]  # the body always wins


def test_mirror_interval_knob(compose_env: dict[str, str], tmp_path: Path,
                              monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLAS_BROWSER_MIRROR_INTERVAL", "0.25")
    runtime, _captured = make_runtime(tmp_path)
    app = create_app(runtime=runtime)
    assert runtime.frame_interval == 0.25
    assert app.state.browser_runtime is runtime


def test_mirror_interval_rejects_garbage(compose_env: dict[str, str],
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLAS_BROWSER_MIRROR_INTERVAL", "fast")
    with pytest.raises(RuntimeError, match="ATLAS_BROWSER_MIRROR_INTERVAL"):
        browser_app.mirror_interval()


def test_factory_is_a_no_argument_uvicorn_factory(compose_env: dict[str, str]) -> None:
    import inspect

    signature = inspect.signature(create_app)
    parameter = signature.parameters["runtime"]
    assert parameter.default is None  # uvicorn --factory passes no arguments
    app = create_app()
    assert isinstance(app, FastAPI)
    # One process = one browser runtime, shared by every app that asks for it.
    assert app.state.browser_runtime is create_app().state.browser_runtime
    paths = route_paths(app)
    assert "/health" in paths and f"{BASE}/mirror" in paths
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/health").json()["owner"] == "browser"


def test_profile_root_env_override(compose_env: dict[str, str], tmp_path: Path,
                                   monkeypatch: pytest.MonkeyPatch) -> None:
    custom = tmp_path / "custom-profiles"
    monkeypatch.setenv("ATLAS_BROWSER_PROFILE_ROOT", str(custom))
    runtime, _captured = make_runtime(tmp_path)
    app = create_app(runtime=runtime)
    assert isinstance(app, FastAPI)
    # The knob is read by the factory; the injected runtime keeps its own base.
    assert browser_app.env("ATLAS_BROWSER_PROFILE_ROOT") == str(custom)