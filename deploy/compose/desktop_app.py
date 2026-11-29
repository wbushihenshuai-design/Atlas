"""desktop service composition（loopback 8110）。

组合配方：``build_x11_adapter(display=ATLAS_DESKTOP_DISPLAY or $DISPLAY)`` →
``DesktopAdapterProvider``（懒加载单例，失败原因缓存）→
``services/desktop/router.create_router`` → FastAPI。

为什么启动时不 build adapter：``build_x11_adapter`` 会 import Xlib/pyatspi/PIL 并校验
最小表面。放在 ``create_app`` 里等于把进程启动绑到登录会话状态上——无头容器、Windows
开发机、以及还没起 Xvfb 的 VM202 连 /health 都答不出来。改为首次 capabilities/observe/
actions/screenshot 请求时触发：失败在 capabilities 上表现为
``backend_available=false`` + 原因，在动作/截图/观测上表现为 503 FEATURE_DISABLED。

审批：本组合**从不生成 ApprovalRef、从不自动批准**。需要审批的动作若没有调用方提供的、
绑定同一 action_sha256 的 ApprovalRef，由属主 service 直接 403 APPROVAL_REQUIRED。

端口 8110 是本轮端口图里的下一个空位（8101 gateway / 8102 run / 8103 tools /
8104 memory / 8105 artifacts / 8106 employees / 8107 scheduler / 8108 mcp /
8109 workbench / 8111 model）；``deploy/vm202-services-up.sh`` 目前还没有 desktop 单元，
接进启停脚本与 gateway 代理是父级的步骤。

env：
- ``ATLAS_DESKTOP_PORT``：监听端口（默认 8110；本模块与 serve 脚本都用它）。
- ``ATLAS_COMPOSE_HOST``：绑定地址（默认 127.0.0.1；G0 #14 内部面只上 loopback）。
- ``ATLAS_DESKTOP_DISPLAY``：X display，缺省用进程 ``$DISPLAY``。
- ``ATLAS_DESKTOP_ACTION_TIMEOUT``：执行墙钟上限（秒，默认 30）。超时由 service 层
  转成 ``status=indeterminate``（副作用未知，不允许盲目重试）。

uvicorn --factory deploy.compose.desktop_app:create_app
（``ATLAS_COMPOSE_HOST`` / ``ATLAS_DESKTOP_PORT`` 由启动命令或后续 serve 脚本传入）
"""
from __future__ import annotations

import os
from typing import Any

from fastapi import FastAPI

from deploy.compose.common import env

from services.desktop.router import (
    DEFAULT_ACTION_TIMEOUT,
    DesktopAdapterProvider,
    VERSION,
    create_router,
)

DEFAULT_PORT = 8110


def _action_timeout() -> float:
    """读执行墙钟上限；非法/非正值 fail closed（宁可不起，也不跑无上限的注入）。"""
    raw = env("ATLAS_DESKTOP_ACTION_TIMEOUT", str(DEFAULT_ACTION_TIMEOUT))
    try:
        value = float(raw)
    except ValueError:
        raise RuntimeError(
            f"ATLAS_DESKTOP_ACTION_TIMEOUT must be a number of seconds, got {raw!r}"
        ) from None
    if not value > 0:
        raise RuntimeError("ATLAS_DESKTOP_ACTION_TIMEOUT must be greater than 0 seconds")
    return value


def _adapter_factory() -> Any:
    """真实 adapter 工厂：按需 import 真后端，display 缺省交给 ``$DISPLAY``。"""
    from services.desktop.x11 import build_x11_adapter

    display = env("ATLAS_DESKTOP_DISPLAY", "") or None
    return build_x11_adapter(display)


def _desktop_environ() -> dict[str, str]:
    """给 router 做 session 推断的环境快照，并把本组合的 display 旋钮映射成 ``DISPLAY``。

    为什么：systemd 单元里不一定有 ``DISPLAY``（Xvfb 通常由我们的启停脚本拉起），但运维
    会在 ``ATLAS_DESKTOP_DISPLAY`` 里写 ``:77``。映射成标准 ``DISPLAY`` 之后，属主 router
    仍然只按「``XDG_SESSION_TYPE`` → ``DISPLAY``」推断，不需要认识本组合私有的变量名。
    """
    environ = dict(os.environ)
    display = env("ATLAS_DESKTOP_DISPLAY", "")
    if display:
        environ["DISPLAY"] = display
    return environ


def create_app() -> FastAPI:
    timeout = _action_timeout()
    provider = DesktopAdapterProvider(factory=_adapter_factory)
    app = FastAPI(
        title="atlas-desktop-service",
        version=VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.include_router(
        create_router(provider=provider, environ=_desktop_environ(), timeout=timeout)
    )
    # 组合层把懒加载单例挂到 app.state：测试/运维可自证"启动未碰 X"与失败原因。
    app.state.desktop_adapter_provider = provider
    app.state.desktop_action_timeout = timeout
    return app