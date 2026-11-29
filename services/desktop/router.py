"""Desktop 属主 HTTP 面（P06）：capabilities / observe / actions / screenshot。

为什么 HTTP 面这么薄：能力选择在 ``adapter.py``、审批/哈希/超时在 ``service.py``、
真 IO 在 ``x11.py``。这里只做三件事——请求 → 契约 DTO、``DesktopError`` → 统一错误包络、
结果原样交回。**本模块绝不生成 approval_ref、绝不自动批准**；审批只能由上层/真人给出，
缺失就是 403 APPROVAL_REQUIRED。

为什么 adapter 懒加载且失败要缓存：``build_x11_adapter`` 在构造期 import Xlib/pyatspi/PIL
并校验最小表面，Windows 开发机/纯容器上必然失败。若每个请求都重试一次，import 的失败路径
会拖慢每一个 capabilities 探针；缓存之后同一进程内的失败是稳定的（缺依赖不会自愈），
``/capabilities`` 才能如实报 ``backend_available=false`` 而不拖住其它接口。

为什么只有 ``atspi_xtest`` 报 available：本轮交付的真后端只有 ``build_x11_adapter``。
Wayland 的 ``xdg_portal`` 只有能力声明、没有实现，报成 available 就等于假装有能力；
契约明确要求 xdg_portal 的全局枚举/注入必须 FEATURE_DISABLED。所以 Wayland 会话返回
能力受限的投影 + ``backend_available=false`` + 原因字符串。

为什么 session 先看 ``XDG_SESSION_TYPE`` 再退 ``DISPLAY``：VM202 的验收环境是裸 Xvfb
（``DISPLAY=:77``，没有桌面会话管理器，不会写 ``XDG_SESSION_TYPE``）。``tty``/
``unspecified`` 这类"明确没有图形会话"的声明同样退到 ``DISPLAY``（systemd 单元可能继承
登录 shell 的 ``XDG_SESSION_TYPE=tty``，但机器上确实有 X display）。两者都推不出、或
声明了不认识的 display server（``mir`` 等）时，宁可 503 FEATURE_DISABLED，也不猜 X11。

为什么 actions 先 validate 再解析 adapter：``DesktopService.validate`` 是纯函数
（能力/哈希/审批），客户端错误必须保持 403/409，不能被"这台机器没有 X11"的 503 盖掉。
``_AdapterProxy`` 让 service 先构造好，首次 execute/observe/screenshot 才真正 build。

错误包络统一 ``{"error": {"code", "message", "retryable"}}``（本轮统一约定）。HTTP 码按
语义：INVALID_ARGUMENT 422 / APPROVAL_REQUIRED 403 / APPROVAL_INVALID 409 /
FEATURE_DISABLED 503 / SCREENSHOT_UNAVAILABLE 501 / CAPTURE_FAILED·INTERNAL 500。
"""
from __future__ import annotations

import asyncio
import json
import os
import platform
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from services.desktop.adapter import (
    LINUX_X11,
    desktop_capabilities,
    select_backend,
)
from services.desktop.capability import DesktopError
from services.desktop.service import DesktopService
from services.desktop.x11 import build_x11_adapter

__all__ = [
    "DEFAULT_ACTION_TIMEOUT",
    "DesktopAdapterProvider",
    "OWNER",
    "VERSION",
    "create_router",
    "infer_session",
]

OWNER = "desktop"
VERSION = "0.2.0"

#: 执行墙钟上限的默认值（秒）。桌面注入不可回滚，卡死的 X 调用必须有个终点。
DEFAULT_ACTION_TIMEOUT = 30.0

#: 只有这些 backend 有真实实现（本轮仅 Linux X11）；其余能声明、不能执行。
_BUILDABLE_BACKENDS = frozenset({LINUX_X11})

#: 统一错误码 → HTTP 状态。未知码 fail closed 到 500。
_ERROR_STATUS: dict[str, int] = {
    "INVALID_ARGUMENT": 422,
    "APPROVAL_REQUIRED": 403,
    "APPROVAL_INVALID": 409,
    "FEATURE_DISABLED": 503,
    "SCREENSHOT_UNAVAILABLE": 501,
    "WINDOW_NOT_FOUND": 404,
    "CAPTURE_FAILED": 500,
    "INTERNAL": 500,
}

_RESULT_KEYS = ("action_id", "status", "observation", "screenshot", "error")

_ACTION_ID_PATTERN = r"^act_[0-9a-f-]{36}$"
_SESSION_ID_PATTERN = r"^dsk_[0-9a-f-]{36}$"
_SHA256_PATTERN = r"^[0-9a-f]{64}$"


# --------------------------------------------------------------------------
# 错误包络
# --------------------------------------------------------------------------


def _error_response(exc: DesktopError) -> JSONResponse:
    """把 ``DesktopError`` 换成统一错误包络（HTTP 码按语义查表）。"""
    return JSONResponse(
        status_code=_ERROR_STATUS.get(exc.code, 500),
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                "retryable": bool(exc.retryable),
            }
        },
    )


# --------------------------------------------------------------------------
# session 推断
# --------------------------------------------------------------------------


#: "明确没有图形会话"的取值（glib/python 在没有会话时会写这些）。这些值不该盖掉
#: 真实存在的 X display——否则 systemd 单元继承了登录 shell 的 XDG_SESSION_TYPE=tty
#: 时，一台明明跑着 Xvfb 的机器会被判成"没有 display server"。
_NON_GRAPHICAL_SESSIONS = frozenset({"", "tty", "unspecified", "none"})


def infer_session(environ: Mapping[str, str] | None = None) -> str | None:
    """从环境推断 Linux display server：``XDG_SESSION_TYPE`` 优先，``DISPLAY`` 兜底。

    ``XDG_SESSION_TYPE`` 写什么就返回什么（小写）——不认识的值（比如 ``mir``）交给
    ``select_backend`` 拒掉，而不是在这里悄悄改判成 X11。只有"没声明 / 声明为非图形
    会话但确实有 X display"这一种情况才推成 ``x11``（VM202 裸 Xvfb 的形态）。都推不出
    返回 None，由调用方 503 FEATURE_DISABLED。
    """
    env = os.environ if environ is None else environ
    declared = (env.get("XDG_SESSION_TYPE") or "").strip().lower()
    if declared not in _NON_GRAPHICAL_SESSIONS:
        return declared
    if (env.get("DISPLAY") or "").strip():
        return "x11"
    return None


# --------------------------------------------------------------------------
# adapter 懒加载
# --------------------------------------------------------------------------


class DesktopAdapterProvider:
    """懒加载的 adapter 单例：首次使用时 build，build 失败永久缓存原因。

    ``adapter`` 注入（测试/上层替身）与 ``factory`` 二选一。失败缓存是刻意的：
    同一进程里缺 Xlib/pyatspi 不会自愈，反复 import 只会把每个探针都变慢；
    要恢复只能重启进程（或换新的 provider）。
    """

    def __init__(
        self,
        *,
        adapter: Any | None = None,
        factory: Callable[[], Any] | None = None,
    ) -> None:
        if adapter is not None and factory is not None:
            raise TypeError("pass either an adapter or a factory, not both")
        self._adapter = adapter
        self._factory = factory if factory is not None else build_x11_adapter
        self._error: str | None = None
        self._lock = threading.Lock()

    @property
    def adapter(self) -> Any | None:
        """已解析的 adapter；None 表示还没 build 过。"""
        return self._adapter

    @property
    def error(self) -> str | None:
        """缓存下来的 build 失败原因；None 表示没失败过。"""
        return self._error

    def _build(self) -> Any:
        """在 worker 线程里 build（import Xlib/pyatspi 是阻塞的）。

        双重检查 + 线程锁：两个并发请求同时越过 ``get`` 的快速路径时，只有一个
        真正 build，另一个直接拿缓存；失败也只会被记录一次。
        """
        with self._lock:
            if self._adapter is not None:
                return self._adapter
            if self._error is not None:
                raise DesktopError("FEATURE_DISABLED", self._error)
            try:
                built = self._factory()
            except DesktopError as exc:
                self._error = exc.message
                raise
            except Exception as exc:  # noqa: BLE001 - 任何 build 异常都等于"没有后端"
                self._error = f"{type(exc).__name__}: {exc}"
                raise DesktopError("FEATURE_DISABLED", self._error) from None
            if built is None:
                self._error = "desktop backend factory returned no adapter"
                raise DesktopError("FEATURE_DISABLED", self._error)
            self._adapter = built
            return built

    async def get(self) -> Any:
        """解析 adapter；首次调用把阻塞的 build 丢进 ``asyncio.to_thread``。"""
        if self._adapter is not None:
            return self._adapter
        if self._error is not None:
            raise DesktopError("FEATURE_DISABLED", self._error)
        return await asyncio.to_thread(self._build)


class _AdapterProxy:
    """鸭子类型的 ``DesktopAdapter``：每次调用时才解析真 adapter。

    为什么需要这层：``DesktopService.validate`` 不碰 adapter，但 ``execute`` 需要
    一个 adapter 实例。用代理先构造 service，就能让能力/哈希/审批校验在任何后端
    build 之前完成——客户端错误保持 403/409，而不是被"没有 X11"的 503 盖掉。
    """

    def __init__(self, provider: DesktopAdapterProvider) -> None:
        self._provider = provider

    async def execute(self, action: dict[str, Any]) -> dict[str, Any]:
        adapter = await self._provider.get()
        return await adapter.execute(action)

    async def observe(self) -> dict[str, Any]:
        adapter = await self._provider.get()
        return await adapter.observe()

    async def screenshot(self) -> dict[str, Any]:
        adapter = await self._provider.get()
        return await adapter.screenshot()


# --------------------------------------------------------------------------
# 请求 DTO（字段名/必填性与 contracts/schemas/desktop-action.schema.json 一致）
# --------------------------------------------------------------------------


class _Body(BaseModel):
    # 冻结契约是 additionalProperties: false；静默丢弃多余字段会让 action_sha256
    # 与客户端算的哈希对不上（变成莫名其妙的 409），所以直接 422 拒掉。
    model_config = ConfigDict(extra="forbid")


class DesktopTargetModel(_Body):
    backend: Literal["atspi_xtest", "xdg_portal"]
    window_id: str
    element_id: str | None


class DesktopPrincipalModel(_Body):
    principal_id: str
    kind: Literal["user", "service", "channel"]
    scopes: list[str]


class DesktopApprovalRefModel(_Body):
    approval_id: str
    workspace_id: str
    action_sha256: str
    approved_by: str
    approved_at: str
    expires_at: str


class DesktopActionModel(_Body):
    """DesktopAction 的最小契约投影：字段名与冻结 schema 逐字一致。

    这里只校验"形状/必填/枚举"，不校验 request_id/run_id 之类的 id 正则：
    那些是 gateway/契约测试的门禁，本 face 只需要保证 service 能安全算哈希。
    ``action_sha256`` 例外——它就是审批绑定键，格式错必须是 422 而不是 409。
    """

    action_id: str = Field(pattern=_ACTION_ID_PATTERN)
    request_id: str
    run_id: str
    workspace_id: str
    principal: DesktopPrincipalModel
    desktop_session_id: str = Field(pattern=_SESSION_ID_PATTERN)
    target: DesktopTargetModel
    kind: Literal[
        "click", "double_click", "type", "key", "scroll", "screenshot", "launch", "wait"
    ]
    arguments: dict[str, Any]
    action_sha256: str = Field(pattern=_SHA256_PATTERN)
    approval_ref: DesktopApprovalRefModel | None
    idempotency_key: str
    deadline_at: str


class DesktopActionBody(_Body):
    """``POST /internal/v1/desktop/actions`` 的包装体。

    包装层的 ``approval_ref`` 优先（显式意图）；没给就回落到 DesktopAction 内嵌的
    ``approval_ref``——契约里它本身就是必填字段（可为 null），两条路都是"调用方给的
    审批"，本模块只做选择，从不生成。
    """

    action: DesktopActionModel
    approval_ref: DesktopApprovalRefModel | None = None


# --------------------------------------------------------------------------
# 请求/结果辅助
# --------------------------------------------------------------------------


async def _read_json(request: Request) -> Any:
    raw = await request.body()
    if not raw:
        raise DesktopError("INVALID_ARGUMENT", "request body must be a JSON object")
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise DesktopError("INVALID_ARGUMENT", "request body must be valid JSON") from None


def _validation_message(exc: ValidationError) -> str:
    """把 pydantic 的字段错误压进 message（统一包络里只有 code/message/retryable）。"""
    parts: list[str] = []
    for error in exc.errors()[:5]:
        location = ".".join(str(part) for part in error.get("loc", ())) or "(body)"
        parts.append(f"{location}: {error.get('msg', 'invalid')}")
    return "invalid DesktopAction request: " + "; ".join(parts)


def _parse_action_body(data: Any) -> DesktopActionBody:
    if not isinstance(data, dict):
        raise DesktopError("INVALID_ARGUMENT", "request body must be a JSON object")
    try:
        return DesktopActionBody.model_validate(data)
    except ValidationError as exc:
        raise DesktopError("INVALID_ARGUMENT", _validation_message(exc)) from None


def _desktop_result(result: Any, action_id: str) -> dict[str, Any]:
    """原样返回 DesktopResult，只补齐 adapter 漏掉的键（不改 status/语义）。

    为什么失败也是 HTTP 200：契约把失败放进 ``DesktopResult.error``，而 ``status``
    才是真相（``indeterminate`` 表示副作用未知，绝不能重试）。router 不把 status
    翻译成 HTTP 码，也不重算任何字段。
    """
    payload = dict(result) if isinstance(result, dict) else {}
    identity = payload.get("action_id")
    if not isinstance(identity, str) or not identity:
        payload["action_id"] = action_id
    for key in _RESULT_KEYS:
        if key != "action_id":
            payload.setdefault(key, {} if key == "observation" else None)
    return payload


def _screenshot_path(payload: Any) -> str | None:
    """从 adapter 的 screenshot 返回值里找声明的 PNG 路径。

    Protocol 只说返回 dict：真 X11 后端直接返回 ``{path, width, height, sha256}``，
    而 DesktopResult 形状的 adapter 会把它放在 ``observation.path`` 下。两种都接受，
    找不到就是没有——绝不猜路径。
    """
    if not isinstance(payload, dict):
        return None
    for candidate in (payload, payload.get("observation")):
        if isinstance(candidate, dict):
            path = candidate.get("path")
            if isinstance(path, str) and path.strip():
                return path
    return None


# --------------------------------------------------------------------------
# 路由工厂
# --------------------------------------------------------------------------


def create_router(
    adapter: Any | None = None,
    *,
    adapter_factory: Callable[[], Any] | None = None,
    provider: DesktopAdapterProvider | None = None,
    platform_name: str | None = None,
    session_type: str | None = None,
    environ: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> APIRouter:
    """Desktop 属主路由（内部面 ``/internal/v1/desktop`` + ``GET /health``）。

    注入缝（都是为了测试与组合，不改变生产默认）：
    - ``adapter`` / ``adapter_factory`` / ``provider``：假 adapter 或懒加载工厂；
      默认 ``build_x11_adapter``。
    - ``platform_name`` / ``session_type``：None 表示"运行时探测"（``platform.system()``
      与 ``infer_session(environ)``）；显式值优先。
    - ``environ``：session 推断用的环境快照（测试传合成 dict）。
    - ``timeout``：执行墙钟上限（秒），None 表示不设上限；超时由 service 层转成
      ``status=indeterminate`` + DEADLINE_EXCEEDED，router 原样透传。
    """
    if provider is None:
        provider = DesktopAdapterProvider(adapter=adapter, factory=adapter_factory)
    elif adapter is not None or adapter_factory is not None:
        raise TypeError("pass either provider or adapter/adapter_factory, not both")

    proxy = _AdapterProxy(provider)
    # 默认能力表（capabilities=None）+ 默认审批策略（approval_policy=None）：
    # policy 类动作因此必须带 approval_ref —— 本模块不做任何自动批准。
    service = DesktopService(proxy, capabilities=None, approval_policy=None)

    fixed_platform = platform_name
    fixed_session = session_type

    def _platform() -> str:
        return fixed_platform if fixed_platform is not None else platform.system()

    def _session() -> str | None:
        return fixed_session if fixed_session is not None else infer_session(environ)

    router = APIRouter()

    # ------------------------------------------------------------------ health
    @router.get("/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "owner": OWNER, "version": VERSION}

    @router.get("/health/live")
    async def live() -> dict[str, Any]:
        """Liveness alias: every composed unit is probed on ``/health/live``."""
        return {"ok": True, "owner": OWNER, "version": VERSION}

    # ---------------------------------------------------------- capabilities
    @router.get("/internal/v1/desktop/capabilities")
    async def capabilities() -> Response:
        owner_platform = _platform()
        session = _session()
        try:
            backend = select_backend(owner_platform, session)
        except DesktopError as exc:
            # 推不出 display server / 平台不支持：宁可不声明能力，也不猜 X11。
            return _error_response(exc)
        available, error = await _backend_availability(provider, backend)
        payload: dict[str, Any] = {
            "platform": owner_platform,
            "session": session,
            "backend": backend,
            "capabilities": sorted(desktop_capabilities(backend)),
            "backend_available": available,
        }
        if error is not None:
            payload["error"] = error
        return JSONResponse(content=payload)

    # --------------------------------------------------------------- observe
    @router.get("/internal/v1/desktop/observe")
    async def observe() -> Response:
        try:
            return JSONResponse(content=await proxy.observe())
        except DesktopError as exc:
            return _error_response(exc)
        except Exception as exc:  # noqa: BLE001 - 后端异常不能变成未处理的 500 栈
            return _error_response(DesktopError("INTERNAL", f"{type(exc).__name__}: {exc}"))

    # --------------------------------------------------------------- actions
    @router.post("/internal/v1/desktop/actions")
    async def create_action(request: Request) -> Response:
        try:
            body = _parse_action_body(await _read_json(request))
        except DesktopError as exc:
            return _error_response(exc)

        action = body.action.model_dump(mode="json")
        # 包装层优先；没给（或显式 null）才回落到 action 内嵌的 approval_ref。
        approval_ref = (
            body.approval_ref.model_dump(mode="json")
            if body.approval_ref is not None
            else action.get("approval_ref")
        )
        try:
            result = await service.execute(action, approval_ref, timeout=timeout)
        except DesktopError as exc:
            return _error_response(exc)
        except Exception as exc:  # noqa: BLE001 - service 之外的意外一律结构化
            return _error_response(DesktopError("INTERNAL", f"{type(exc).__name__}: {exc}"))
        return JSONResponse(content=_desktop_result(result, action["action_id"]))

    # ------------------------------------------------------------ screenshot
    @router.get("/internal/v1/desktop/screenshot")
    async def screenshot() -> Response:
        try:
            payload = await proxy.screenshot()
        except DesktopError as exc:
            return _error_response(exc)
        except Exception as exc:  # noqa: BLE001
            return _error_response(DesktopError("CAPTURE_FAILED", f"{type(exc).__name__}: {exc}"))

        path = _screenshot_path(payload)
        if path is None:
            reason = "desktop backend returned no screenshot path"
            error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(error, dict) and error.get("message"):
                reason = f"{reason}: {error['message']}"
            return _error_response(DesktopError("SCREENSHOT_UNAVAILABLE", reason))
        try:
            data = await asyncio.to_thread(Path(path).read_bytes)
        except OSError as exc:
            return _error_response(
                DesktopError("CAPTURE_FAILED", f"cannot read screenshot {path!r}: {exc}")
            )
        return Response(content=data, media_type="image/png")

    return router


async def _backend_availability(
    provider: DesktopAdapterProvider, backend: str
) -> tuple[bool, dict[str, Any] | None]:
    """当前主机是否真的能执行这个 backend（如实报，不假装）。"""
    if backend not in _BUILDABLE_BACKENDS:
        return False, {
            "code": "FEATURE_DISABLED",
            "message": f"no real desktop backend implemented for {backend!r} on this host",
            "retryable": False,
        }
    try:
        await provider.get()
    except DesktopError as exc:
        return False, {"code": exc.code, "message": exc.message, "retryable": bool(exc.retryable)}
    return True, None