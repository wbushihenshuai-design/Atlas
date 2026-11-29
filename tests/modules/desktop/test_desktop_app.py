"""组合层冒烟测试：deploy/compose/desktop_app.py（desktop 属主编排入口）。

为什么这样测：组合层要证明的是"组装正确 + fail-closed 正确"，不是桌面能力本身——
真 X11 后端另有属主验收，这里**不许碰真 X**。因此：

* ``_adapter_factory`` 被替换成一个"必然失败"的探针（记调用次数），于是
  capabilities/observe/actions/screenshot 全部走"无后端"分支，任何本机都不会
  真的去 import Xlib 或连 display；
* 断言建 app 阶段零 build（懒加载）、/health 零 build、第一次 capabilities 只 build
  一次且失败被缓存——这是"启动不绑登录会话 + 不反复重试"的可执行证据；
* 路由面用真实请求证明（不是只看 app.routes）：每条内部路由都答非 404，
  且 GET /internal/v1/desktop/actions 是 405（只允许 POST）；
* timeout env 非法/非正值必须 fail closed（RuntimeError），不能静默跑无上限注入。

无端口绑定、无 lifespan 副作用、无 uvicorn。
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from deploy.compose import desktop_app
from services.desktop.capability import DesktopError

INTERNAL_PATHS = (
    "/internal/v1/desktop/capabilities",
    "/internal/v1/desktop/observe",
    "/internal/v1/desktop/screenshot",
)


def client_for(app: FastAPI) -> TestClient:
    """不进 lifespan 的 TestClient（本 app 也没有 lifespan）。"""
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture()
def failing_factory(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """把组合层的真 adapter 工厂换成必失败探针，并把主机固定成 Linux/Xvfb 形态。

    platform 与 DISPLAY 都固定，组合层测试才与跑测试的机器无关（Windows 开发机 /
    Linux CI 都走同一条 x11 分支），也保证永远不会真的去 import Xlib 或连 display。
    返回探针的调用计数。
    """
    calls: list[int] = []

    def boom():
        calls.append(1)
        raise DesktopError(
            "FEATURE_DISABLED",
            "X11 backend unavailable: cannot import Xlib.display: No module named 'Xlib'",
        )

    monkeypatch.setattr(desktop_app, "_adapter_factory", boom)
    monkeypatch.setattr("services.desktop.adapter.platform.system", lambda: "Linux")
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    monkeypatch.setenv("DISPLAY", ":77")
    monkeypatch.delenv("ATLAS_DESKTOP_DISPLAY", raising=False)
    monkeypatch.delenv("ATLAS_DESKTOP_ACTION_TIMEOUT", raising=False)
    return calls


def test_create_app_composes_without_touching_the_backend(
    failing_factory: list[int],
) -> None:
    app = desktop_app.create_app()
    assert isinstance(app, FastAPI)
    assert app.title == "atlas-desktop-service"
    # 冻结部署姿态：内部面不暴露交互式文档。
    assert app.docs_url is None and app.redoc_url is None and app.openapi_url is None

    provider = app.state.desktop_adapter_provider
    assert provider.adapter is None, "组合阶段不许 build adapter（不碰 X）"
    assert provider.error is None
    assert failing_factory == []

    with client_for(app) as client:
        health = client.get("/health")
        assert health.status_code == 200, health.text
        assert health.json() == {"ok": True, "owner": "desktop", "version": "0.2.0"}
        assert failing_factory == [], "/health 不许触碰后端"

        capabilities = client.get("/internal/v1/desktop/capabilities")
        assert capabilities.status_code == 200, capabilities.text
        body = capabilities.json()
        assert set(body) >= {"platform", "session", "backend", "capabilities",
                             "backend_available"}
        assert body["backend_available"] is False
        assert body["error"]["code"] == "FEATURE_DISABLED"
        assert "Xlib" in body["error"]["message"]
        assert failing_factory == [1], "首次探针才 build"

        again = client.get("/internal/v1/desktop/capabilities")
        assert again.status_code == 200
        assert failing_factory == [1], "build 失败必须缓存（不反复重试）"

        observe = client.get("/internal/v1/desktop/observe")
        assert observe.status_code == 503, observe.text
        assert observe.json()["error"]["code"] == "FEATURE_DISABLED"

        screenshot = client.get("/internal/v1/desktop/screenshot")
        assert screenshot.status_code == 503, screenshot.text
        assert screenshot.json()["error"]["code"] == "FEATURE_DISABLED"

        # 请求体错误要在触碰后端之前就被拒（422），不能被 503 盖掉。
        bad = client.post("/internal/v1/desktop/actions", json={})
        assert bad.status_code == 422, bad.text
        assert bad.json()["error"]["code"] == "INVALID_ARGUMENT"


def test_create_app_registers_only_the_frozen_route_surface(
    failing_factory: list[int],
) -> None:
    app = desktop_app.create_app()
    with client_for(app) as client:
        assert client.get("/health").status_code == 200
        for path in INTERNAL_PATHS:
            response = client.get(path)
            assert response.status_code != 404, (path, response.text)
        # actions 只接受 POST：GET 必须是 405，证明没顺手挂一个读路由。
        method_not_allowed = client.get("/internal/v1/desktop/actions")
        assert method_not_allowed.status_code == 405, method_not_allowed.text


def test_create_app_honors_timeout_env(
    failing_factory: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATLAS_DESKTOP_ACTION_TIMEOUT", "0.05")
    app = desktop_app.create_app()
    assert app.state.desktop_action_timeout == 0.05


def test_create_app_maps_configured_display_into_session_inference(
    monkeypatch: pytest.MonkeyPatch, failing_factory: list[int]
) -> None:
    """ATLAS_DESKTOP_DISPLAY 必须能驱动 session 推断（systemd 单元里可能没有 DISPLAY）。"""
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    monkeypatch.setenv("ATLAS_DESKTOP_DISPLAY", ":77")

    app = desktop_app.create_app()
    with client_for(app) as client:
        response = client.get("/internal/v1/desktop/capabilities")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["session"] == "x11"
    assert body["backend"] == "atspi_xtest"
    # 探针只被调用一次（本机没有真 X 后端），不会真的去连 display。
    assert failing_factory == [1]


@pytest.mark.parametrize("value", ["abc", "0", "-1", "  "])
def test_create_app_fails_closed_on_bad_timeout(
    failing_factory: list[int], monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("ATLAS_DESKTOP_ACTION_TIMEOUT", value)
    with pytest.raises(RuntimeError, match="ATLAS_DESKTOP_ACTION_TIMEOUT"):
        desktop_app.create_app()


def test_adapter_factory_uses_configured_display(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.desktop.x11 as x11

    seen: dict[str, object] = {}

    def fake_build(display: str | None = None, **_kwargs: object) -> object:
        seen["display"] = display
        return object()

    monkeypatch.setattr(x11, "build_x11_adapter", fake_build)
    monkeypatch.setenv("ATLAS_DESKTOP_DISPLAY", ":77")
    desktop_app._adapter_factory()
    assert seen["display"] == ":77"

    # 未配置时交给进程 $DISPLAY（不硬编码 :77，也不假装知道 display）。
    monkeypatch.delenv("ATLAS_DESKTOP_DISPLAY", raising=False)
    desktop_app._adapter_factory()
    assert seen["display"] is None


def test_provider_reports_build_failure_once(failing_factory: list[int]) -> None:
    provider = desktop_app.DesktopAdapterProvider(factory=desktop_app._adapter_factory)
    assert provider.adapter is None and provider.error is None

    for _ in range(2):
        with pytest.raises(DesktopError) as excinfo:
            asyncio.run(provider.get())
        assert excinfo.value.code == "FEATURE_DISABLED"
        assert "Xlib" in excinfo.value.message
    assert failing_factory == [1]
    assert provider.adapter is None
    assert provider.error is not None and "Xlib" in provider.error