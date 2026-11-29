"""Desktop 属主 HTTP 面（services/desktop/router.py）模块测试。

为什么这样测：真 X11 后端（services/desktop/x11.py）另有属主负责，这里只用鸭子类型
假 adapter（execute/observe/screenshot）注入，**不碰真 X**、不开 display、不注入输入。
覆盖的是 HTTP 面的四件事：

* capabilities：x11 可用 / build 抛错（backend_available=false，失败被缓存只 build 一次）
  / Wayland 能力受限 / 推不出 display server → 503 FEATURE_DISABLED；
* actions：缺字段 422 INVALID_ARGUMENT、缺审批 403 APPROVAL_REQUIRED、哈希不符 409
  APPROVAL_INVALID、正常执行 succeeded、超时 indeterminate 原样透传、后端不可用 503；
* observe：原样返回 adapter 观测、后端不可用 503；
* screenshot：无 path → 501 SCREENSHOT_UNAVAILABLE、有 path → image/png 字节、
  path 读不到 → 500 CAPTURE_FAILED。

时间相关的用例不真睡：超时用 ``timeout=0.01`` + 假 adapter 睡 0.2s。
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.desktop.action import canonical_action_sha256
from services.desktop.capability import DesktopError
from services.desktop.router import (
    DesktopAdapterProvider,
    create_router,
)

WS = "ws_019b0000-0000-7000-8000-000000000002"
REQ = "req_019b0000-0000-7000-8000-000000000001"
RUN = "run_019b0000-0000-7000-8000-000000000003"
USR = "usr_019b0000-0000-7000-8000-000000000005"
DSK = "dsk_019b0000-0000-7000-8000-000000000001"
ACT = "act_019b0000-0000-7000-8000-000000000001"
APR = "apr_019b0000-0000-7000-8000-000000000001"

X11_TARGET = {"backend": "atspi_xtest", "window_id": "x:0x3a00007", "element_id": "atspi:0/0/0"}
WAYLAND_TARGET = {"backend": "xdg_portal", "window_id": "portal:w1", "element_id": None}


class FakeAdapter:
    """鸭子类型 adapter：所有调用都被记录，永不接触真实桌面。"""

    def __init__(self, *, delay: float = 0.0, screenshot: Any = None) -> None:
        self.calls: list[tuple[str, Any]] = []
        self._delay = delay
        self._screenshot = screenshot if screenshot is not None else {"backend": "atspi_xtest"}

    async def execute(self, action: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("execute", action))
        if self._delay:
            await asyncio.sleep(self._delay)
        return {
            "action_id": action["action_id"],
            "status": "succeeded",
            "observation": {"backend": "atspi_xtest", "via": "fake"},
            "screenshot": None,
            "error": None,
        }

    async def observe(self) -> dict[str, Any]:
        self.calls.append(("observe", None))
        return {
            "backend": "atspi_xtest",
            "controls": [{"node_id": "atspi:0/0/0", "name": "Fixture", "role": "push button"}],
            "windows": [],
            "meta": {"backend": "atspi_xtest", "node_count": 1, "errors": []},
        }

    async def screenshot(self) -> dict[str, Any]:
        self.calls.append(("screenshot", None))
        return self._screenshot


def build_action(
    kind: str = "click",
    *,
    arguments: dict[str, Any] | None = None,
    target: dict[str, Any] | None = None,
    sha: str | None = None,
    approval_ref: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造一条契约形状的 DesktopAction；默认哈希自洽。"""
    action_target = dict(target) if target is not None else dict(X11_TARGET)
    action_arguments = {} if arguments is None else arguments
    digest = sha if sha is not None else canonical_action_sha256(
        desktop_session_id=DSK,
        target=action_target,
        kind=kind,
        arguments=action_arguments,
        workspace_id=WS,
    )
    return {
        "action_id": ACT,
        "request_id": REQ,
        "run_id": RUN,
        "workspace_id": WS,
        "principal": {"principal_id": USR, "kind": "user", "scopes": ["desktop:execute"]},
        "desktop_session_id": DSK,
        "target": action_target,
        "kind": kind,
        "arguments": action_arguments,
        "action_sha256": digest,
        "approval_ref": approval_ref,
        "idempotency_key": "desktop-test-key-1",
        "deadline_at": "2030-01-01T00:00:00Z",
    }


def build_approval(action: dict[str, Any], *, sha: str | None = None) -> dict[str, Any]:
    return {
        "approval_id": APR,
        "workspace_id": WS,
        "action_sha256": sha if sha is not None else action["action_sha256"],
        "approved_by": USR,
        "approved_at": "2026-01-01T00:00:00Z",
        "expires_at": "2030-01-01T00:00:00Z",
    }


def client_for(router: Any) -> TestClient:
    app = FastAPI(title="atlas-desktop-router-test", docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.include_router(router)
    return TestClient(app, raise_server_exceptions=False)


def x11_router(adapter: Any | None = None, *, timeout: float | None = None) -> Any:
    provider = DesktopAdapterProvider(adapter=adapter if adapter is not None else FakeAdapter())
    return create_router(
        provider=provider, platform_name="Linux", session_type="x11", timeout=timeout
    )


@pytest.fixture()
def failing_provider() -> tuple[DesktopAdapterProvider, list[int]]:
    """每次都抛 DesktopError 的工厂 + 调用计数（验证失败被缓存）。"""
    calls: list[int] = []

    def boom() -> Any:
        calls.append(1)
        raise DesktopError(
            "FEATURE_DISABLED",
            "X11 backend unavailable: cannot import Xlib.display: No module named 'Xlib'",
        )

    return DesktopAdapterProvider(factory=boom), calls


# ---------------------------------------------------------------------- health
def test_health_reports_owner_and_version() -> None:
    with client_for(x11_router()) as client:
        response = client.get("/health")
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "owner": "desktop", "version": "0.2.0"}


# ---------------------------------------------------------------- capabilities
def test_capabilities_x11_backend_available() -> None:
    adapter = FakeAdapter()
    with client_for(x11_router(adapter)) as client:
        response = client.get("/internal/v1/desktop/capabilities")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["platform"] == "Linux"
    assert body["session"] == "x11"
    assert body["backend"] == "atspi_xtest"
    assert body["backend_available"] is True
    assert "error" not in body
    assert {"click", "double_click", "enumerate", "launch", "screenshot", "scroll",
            "type", "wait"} <= set(body["capabilities"])
    # 声明是只读投影：capabilities 不执行任何动作。
    assert adapter.calls == []


def test_capabilities_build_failure_is_reported_and_cached(
    failing_provider: tuple[DesktopAdapterProvider, list[int]],
) -> None:
    provider, calls = failing_provider
    router = create_router(provider=provider, platform_name="Linux", session_type="x11")
    with client_for(router) as client:
        first = client.get("/internal/v1/desktop/capabilities")
        second = client.get("/internal/v1/desktop/capabilities")
    for response in (first, second):
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["backend"] == "atspi_xtest"
        assert body["backend_available"] is False
        assert body["error"]["code"] == "FEATURE_DISABLED"
        assert "Xlib" in body["error"]["message"]  # 原因字符串原样带出
        assert body["error"]["retryable"] is False
        # 能力仍如实声明（后端不可用 ≠ 假装没这个能力）
        assert "click" in body["capabilities"]
    assert calls == [1], "build 失败必须缓存，不能在每次探针上重试"


def test_capabilities_wayland_is_restricted() -> None:
    router = create_router(
        provider=DesktopAdapterProvider(adapter=FakeAdapter()),
        platform_name="Linux",
        session_type="wayland",
    )
    with client_for(router) as client:
        response = client.get("/internal/v1/desktop/capabilities")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["backend"] == "xdg_portal"
    capabilities = set(body["capabilities"])
    assert capabilities == {"click", "key", "screenshot", "type"}
    for kind in ("enumerate", "launch", "scroll", "double_click"):
        assert kind not in capabilities
    # 只有能力声明、没有真后端：绝不报 available。
    assert body["backend_available"] is False
    assert body["error"]["code"] == "FEATURE_DISABLED"
    assert "xdg_portal" in body["error"]["message"]


def test_capabilities_windows_declares_uia_without_backend() -> None:
    router = create_router(
        provider=DesktopAdapterProvider(adapter=FakeAdapter()), platform_name="Windows"
    )
    with client_for(router) as client:
        response = client.get("/internal/v1/desktop/capabilities")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["platform"] == "Windows"
    assert body["session"] is None
    assert body["backend"] == "windows_uia"
    assert body["backend_available"] is False
    assert body["error"]["code"] == "FEATURE_DISABLED"


def test_capabilities_unknown_display_server_is_feature_disabled() -> None:
    router = create_router(
        provider=DesktopAdapterProvider(adapter=FakeAdapter()),
        platform_name="Linux",
        environ={},  # 没有 XDG_SESSION_TYPE，也没有 DISPLAY
    )
    with client_for(router) as client:
        response = client.get("/internal/v1/desktop/capabilities")
    assert response.status_code == 503, response.text
    error = response.json()["error"]
    assert error["code"] == "FEATURE_DISABLED"
    assert error["retryable"] is False
    assert "display server" in error["message"]


def test_capabilities_session_falls_back_to_display_for_bare_xvfb() -> None:
    # VM202 验收环境：裸 Xvfb，DISPLAY=:77，没有 XDG_SESSION_TYPE。
    router = create_router(
        provider=DesktopAdapterProvider(adapter=FakeAdapter()),
        platform_name="Linux",
        environ={"DISPLAY": ":77"},
    )
    with client_for(router) as client:
        response = client.get("/internal/v1/desktop/capabilities")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["session"] == "x11"
    assert body["backend"] == "atspi_xtest"


def test_capabilities_ignores_non_graphical_session_marker() -> None:
    # systemd 单元继承登录 shell 的 XDG_SESSION_TYPE=tty：不能因此否认真实存在的 X display。
    router = create_router(
        provider=DesktopAdapterProvider(adapter=FakeAdapter()),
        platform_name="Linux",
        environ={"XDG_SESSION_TYPE": "tty", "DISPLAY": ":77"},
    )
    with client_for(router) as client:
        response = client.get("/internal/v1/desktop/capabilities")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["session"] == "x11"
    assert body["backend"] == "atspi_xtest"


def test_capabilities_keeps_declared_wayland_session_over_display() -> None:
    # XWayland 也会给 DISPLAY，但 XDG_SESSION_TYPE=wayland 说了算（不能冒充 X11）。
    router = create_router(
        provider=DesktopAdapterProvider(adapter=FakeAdapter()),
        platform_name="Linux",
        environ={"XDG_SESSION_TYPE": "Wayland", "DISPLAY": ":0"},
    )
    with client_for(router) as client:
        response = client.get("/internal/v1/desktop/capabilities")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["session"] == "wayland"
    assert body["backend"] == "xdg_portal"


# --------------------------------------------------------------------- actions
def test_actions_missing_required_field_is_invalid_argument() -> None:
    adapter = FakeAdapter()
    action = build_action("click")
    del action["kind"]
    with client_for(x11_router(adapter)) as client:
        response = client.post("/internal/v1/desktop/actions",
                               json={"action": action, "approval_ref": None})
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "INVALID_ARGUMENT"
    assert "kind" in error["message"]
    assert error["retryable"] is False
    assert adapter.calls == []


def test_actions_missing_target_subfield_is_invalid_argument() -> None:
    adapter = FakeAdapter()
    action = build_action("click")
    action["target"] = {"backend": "atspi_xtest", "window_id": "w1"}  # 缺 element_id
    with client_for(x11_router(adapter)) as client:
        response = client.post("/internal/v1/desktop/actions", json={"action": action})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVALID_ARGUMENT"
    assert "element_id" in response.json()["error"]["message"]
    assert adapter.calls == []


def test_actions_reject_extra_fields() -> None:
    adapter = FakeAdapter()
    action = build_action("screenshot")
    action["undeclared_field"] = 1
    with client_for(x11_router(adapter)) as client:
        response = client.post("/internal/v1/desktop/actions", json={"action": action})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVALID_ARGUMENT"
    assert adapter.calls == []


def test_actions_non_json_body_is_invalid_argument() -> None:
    with client_for(x11_router()) as client:
        response = client.post("/internal/v1/desktop/actions", content=b"not json",
                               headers={"content-type": "application/json"})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVALID_ARGUMENT"


def test_actions_click_without_approval_is_forbidden() -> None:
    adapter = FakeAdapter()
    action = build_action("click")
    with client_for(x11_router(adapter)) as client:
        explicit_null = client.post("/internal/v1/desktop/actions",
                                    json={"action": action, "approval_ref": None})
        omitted = client.post("/internal/v1/desktop/actions", json={"action": action})
    for response in (explicit_null, omitted):
        assert response.status_code == 403, response.text
        error = response.json()["error"]
        assert error["code"] == "APPROVAL_REQUIRED"
        assert error["retryable"] is False
    # 未获批准的动作绝不能到达 adapter（输入不可回滚）。
    assert adapter.calls == []


def test_actions_hash_mismatch_is_conflict() -> None:
    adapter = FakeAdapter()
    action = build_action("click", sha="0" * 64)
    with client_for(x11_router(adapter)) as client:
        response = client.post("/internal/v1/desktop/actions",
                               json={"action": action, "approval_ref": build_approval(action)})
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "APPROVAL_INVALID"
    assert adapter.calls == []


def test_actions_approval_bound_to_other_action_is_conflict() -> None:
    adapter = FakeAdapter()
    action = build_action("click")
    approval = build_approval(action, sha="a" * 64)  # 绑到别的东西上
    with client_for(x11_router(adapter)) as client:
        response = client.post("/internal/v1/desktop/actions",
                               json={"action": action, "approval_ref": approval})
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "APPROVAL_INVALID"
    assert adapter.calls == []


def test_actions_approved_click_executes() -> None:
    adapter = FakeAdapter()
    action = build_action("click")
    approval = build_approval(action)
    with client_for(x11_router(adapter)) as client:
        response = client.post("/internal/v1/desktop/actions",
                               json={"action": action, "approval_ref": approval})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "action_id": ACT,
        "status": "succeeded",
        "observation": {"backend": "atspi_xtest", "via": "fake"},
        "screenshot": None,
        "error": None,
    }
    assert len(adapter.calls) == 1
    kind, forwarded = adapter.calls[0]
    assert kind == "execute"
    assert forwarded["action_sha256"] == action["action_sha256"]
    assert forwarded["target"] == action["target"]


def test_actions_embedded_approval_ref_is_honored() -> None:
    adapter = FakeAdapter()
    action = build_action("click")
    action["approval_ref"] = build_approval(action)  # 契约里 approval_ref 就在 action 上
    with client_for(x11_router(adapter)) as client:
        response = client.post("/internal/v1/desktop/actions", json={"action": action})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "succeeded"
    assert len(adapter.calls) == 1


def test_actions_read_only_needs_no_approval() -> None:
    adapter = FakeAdapter()
    action = build_action("screenshot")
    with client_for(x11_router(adapter)) as client:
        response = client.post("/internal/v1/desktop/actions", json={"action": action})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "succeeded"


def test_actions_timeout_is_indeterminate_and_passed_through() -> None:
    adapter = FakeAdapter(delay=0.2)
    action = build_action("screenshot")
    with client_for(x11_router(adapter, timeout=0.01)) as client:
        response = client.post("/internal/v1/desktop/actions", json={"action": action})
    assert response.status_code == 200, response.text
    body = response.json()
    # 超时语义由 service 层给，router 原样透传：status 才是真相。
    assert body["status"] == "indeterminate"
    assert body["action_id"] == ACT
    assert body["error"]["code"] == "DEADLINE_EXCEEDED"
    assert "do not blindly retry" in body["error"]["message"]


def test_actions_backend_unavailable_is_feature_disabled(
    failing_provider: tuple[DesktopAdapterProvider, list[int]],
) -> None:
    provider, calls = failing_provider
    router = create_router(provider=provider, platform_name="Linux", session_type="x11")
    action = build_action("screenshot")
    with client_for(router) as client:
        response = client.post("/internal/v1/desktop/actions", json={"action": action})
    assert response.status_code == 503, response.text
    error = response.json()["error"]
    assert error["code"] == "FEATURE_DISABLED"
    assert "Xlib" in error["message"]
    assert calls == [1]


def test_actions_wayland_global_launch_is_feature_disabled() -> None:
    adapter = FakeAdapter()
    router = create_router(
        provider=DesktopAdapterProvider(adapter=adapter),
        platform_name="Linux",
        session_type="wayland",
    )
    action = build_action("launch", target=dict(WAYLAND_TARGET),
                          arguments={"command": ["xterm"]})
    with client_for(router) as client:
        response = client.post("/internal/v1/desktop/actions", json={"action": action})
    assert response.status_code == 503, response.text
    error = response.json()["error"]
    assert error["code"] == "FEATURE_DISABLED"
    assert "does not support action launch" in error["message"]
    assert adapter.calls == []


def test_create_router_rejects_ambiguous_injection() -> None:
    with pytest.raises(TypeError):
        create_router(adapter=FakeAdapter(), provider=DesktopAdapterProvider(adapter=FakeAdapter()))


# --------------------------------------------------------------------- observe
def test_observe_returns_adapter_payload() -> None:
    adapter = FakeAdapter()
    with client_for(x11_router(adapter)) as client:
        response = client.get("/internal/v1/desktop/observe")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["backend"] == "atspi_xtest"
    assert body["controls"][0]["node_id"] == "atspi:0/0/0"
    assert adapter.calls == [("observe", None)]


def test_observe_backend_unavailable_is_feature_disabled(
    failing_provider: tuple[DesktopAdapterProvider, list[int]],
) -> None:
    provider, _calls = failing_provider
    router = create_router(provider=provider, platform_name="Linux", session_type="x11")
    with client_for(router) as client:
        response = client.get("/internal/v1/desktop/observe")
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "FEATURE_DISABLED"


# ------------------------------------------------------------------ screenshot
def test_screenshot_without_path_is_unavailable() -> None:
    with client_for(x11_router(FakeAdapter())) as client:
        response = client.get("/internal/v1/desktop/screenshot")
    assert response.status_code == 501, response.text
    error = response.json()["error"]
    assert error["code"] == "SCREENSHOT_UNAVAILABLE"
    assert error["retryable"] is False


def test_screenshot_with_error_payload_reports_reason() -> None:
    adapter = FakeAdapter(screenshot={
        "backend": "atspi_xtest",
        "error": {"code": "CAPTURE_FAILED", "message": "XGetImage failed", "retryable": False},
    })
    with client_for(x11_router(adapter)) as client:
        response = client.get("/internal/v1/desktop/screenshot")
    assert response.status_code == 501, response.text
    error = response.json()["error"]
    assert error["code"] == "SCREENSHOT_UNAVAILABLE"
    assert "XGetImage failed" in error["message"]


def test_screenshot_reads_declared_png_bytes(tmp_path: Path) -> None:
    payload = b"\x89PNG\r\n\x1a\nfake-desktop-shot"
    shot = tmp_path / "shot.png"
    shot.write_bytes(payload)
    adapter = FakeAdapter(screenshot={
        "backend": "atspi_xtest", "path": str(shot), "width": 1, "height": 1,
        "sha256": "0" * 64,
    })
    with client_for(x11_router(adapter)) as client:
        response = client.get("/internal/v1/desktop/screenshot")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "image/png"
    assert response.content == payload
    assert adapter.calls == [("screenshot", None)]


def test_screenshot_accepts_desktop_result_shaped_payload(tmp_path: Path) -> None:
    payload = b"\x89PNG\r\n\x1a\nnested"
    shot = tmp_path / "nested.png"
    shot.write_bytes(payload)
    adapter = FakeAdapter(screenshot={
        "action_id": ACT, "status": "succeeded",
        "observation": {"backend": "atspi_xtest", "path": str(shot)},
        "screenshot": None, "error": None,
    })
    with client_for(x11_router(adapter)) as client:
        response = client.get("/internal/v1/desktop/screenshot")
    assert response.status_code == 200, response.text
    assert response.content == payload


def test_screenshot_unreadable_path_is_capture_failed(tmp_path: Path) -> None:
    adapter = FakeAdapter(screenshot={"backend": "atspi_xtest",
                                      "path": str(tmp_path / "missing.png")})
    with client_for(x11_router(adapter)) as client:
        response = client.get("/internal/v1/desktop/screenshot")
    assert response.status_code == 500, response.text
    assert response.json()["error"]["code"] == "CAPTURE_FAILED"
