"""Linux X11 真后端：AT-SPI2 读控件 + XTEST 注入输入 + 单窗口截图（atspi_xtest）。

为什么要有这一层：``adapter.py`` 只有 Protocol 与能力声明，``service.py`` 只做审批/
哈希/能力校验，``capability.py`` 只有门禁。真桌面控制必须落在独立 IO 层，而且必须
能在没有 X 服务器、没有 pyatspi 的机器（Windows 开发机、纯容器）上被 import —— 所以
本模块**顶层不 import Xlib/pyatspi/PIL**，全部在 ``build_x11_adapter`` 与调用点按需
import；缺依赖统一抛 ``DesktopError("FEATURE_DISABLED")``，绝不假装成功。

为什么所有 X/AT-SPI 调用都套 ``asyncio.to_thread``：Xlib 与 pyatspi 是同步阻塞 API，
一次桌面遍历、一次 XGetImage 可能几十毫秒到几秒，直接在事件循环里跑会卡死同一进程里
的其它会话（工具调用/语音/网关都在同一个 event loop）。

为什么失败返回 ``status=failed`` 而不抛异常：契约要求 DesktopResult 携带 error 且
注入的输入无法回滚，抛异常会让 service 丢失 action_id 与"副作用可能已发生"的上下文。
只有"这个后端根本不该被使用"的前置错误（缺模块 → FEATURE_DISABLED、未知 kind）才抛，
由上层承接。观测（observe）是只读的，任何后端异常都降级成空列表 + meta.errors。

模块表面（供依赖注入缝 ``modules`` 使用，也是测试里的假模块要满足的最小契约）：
- ``Xlib``：``.display.Display(name=None)`` 连 X；``.ext.xtest.fake_input(dpy, event_type,
  detail=0, **kwargs)`` 注入事件。连接对象需有 ``screen().root``、``keysym_to_keycode``、
  ``create_resource_object``、``sync``；窗口对象需有 ``id``、``get_geometry``、
  ``query_tree``、``get_image``、可选 ``get_wm_name``/``get_attributes``。
- ``pyatspi``：``.Registry.getDesktop(0)``；节点需有 ``name``/``getRoleName``/
  ``childCount``+``getChildAtIndex``/``getExtents``/``queryAction``/``queryEditableText``/
  ``getState``；以及常量 ``STATE_FOCUSED``。
- ``PIL``：``PIL.Image`` 模块（``frombytes(mode, size, data, "raw", "BGRX")``）。
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import math
import os
import subprocess
import tempfile
import threading
import time
from typing import Any

from services.desktop import x11_keys
from services.desktop.capability import DesktopError

BACKEND = "atspi_xtest"

# 枚举上限：桌面树在真机上可以无限深/无限宽（浏览器 a11y 树动辄上千节点），
# 无上限等于一次 observe 把会话拖死。深度含应用/窗口层。
MAX_DEPTH = 3
MAX_NODES = 500
MAX_APPS = 64
MAX_WINDOWS_PER_APP = 64
MAX_X11_WINDOWS = 64

SCROLL_UNIT = 100
SCROLL_MAX_STEPS = 20
WAIT_MAX_MS = 10000
DOUBLE_CLICK_GAP_S = 0.04
LAUNCH_MAX_ARGS = 64

# X11 协议事件码（X.h）与图像格式码（Xlib），冻结常量，只喂给 XTEST/XGetImage。
# 不依赖注入模块里的 ``X`` 命名空间，假模块因此可以很小。
_EV_KEY_PRESS = 2
_EV_KEY_RELEASE = 3
_EV_BUTTON_PRESS = 4
_EV_BUTTON_RELEASE = 5
_EV_MOTION = 6
_ZPIXMAP = 2
_PLANE_MASK_ALL = 0xFFFFFFFF

BUTTON_LEFT = 1
BUTTON_WHEEL_UP = 4
BUTTON_WHEEL_DOWN = 5
BUTTON_WHEEL_LEFT = 6
BUTTON_WHEEL_RIGHT = 7

ATSPI_PREFIX = "atspi:"
X11_PREFIX = "x:"

_PREFERRED_ACTIONS = ("click", "press", "activate", "open", "push")

# 可在测试里替换的 sleep（wait 动作的上限验证不需要真睡 10 秒）。
_sleep = asyncio.sleep

_IMPORT_NAMES = {"Xlib": "Xlib", "pyatspi": "pyatspi", "PIL": "PIL.Image"}

__all__ = [
    "BACKEND",
    "MAX_DEPTH",
    "MAX_NODES",
    "SCROLL_MAX_STEPS",
    "WAIT_MAX_MS",
    "X11DesktopAdapter",
    "build_x11_adapter",
]


class _Failure(Exception):
    """内部失败信号：execute 捕获后转成 status=failed 的 DesktopResult。

    用它而不是到处 return 失败字典，是因为分派逻辑里还有 ``_key``/``_type`` 之类的
    私有步骤要在中途失败（并且要保证 finally 释放按键）；异常传播 + finally 是最不容
    易漏释放的写法。
    """

    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


# --------------------------------------------------------------------------
# 依赖解析（lazy import + 注入缝）
# --------------------------------------------------------------------------


def _import_module(name: str) -> Any:
    """真模块入口；独立成函数是为了让测试能替换成"必然失败"的探针。"""
    return importlib.import_module(name)


def _module_surface_problems(modules: dict[str, Any]) -> list[str]:
    xlib = modules.get("Xlib")
    display_module = getattr(xlib, "display", None)
    xtest_module = getattr(getattr(xlib, "ext", None), "xtest", None)
    problems: list[str] = []
    if not callable(getattr(display_module, "Display", None)):
        problems.append("Xlib.display.Display")
    if not callable(getattr(xtest_module, "fake_input", None)):
        problems.append("Xlib.ext.xtest.fake_input")
    if getattr(modules.get("pyatspi"), "Registry", None) is None:
        problems.append("pyatspi.Registry")
    if not callable(getattr(modules.get("PIL"), "frombytes", None)):
        problems.append("PIL.Image.frombytes")
    return problems


def _resolve_modules(modules: dict | None) -> dict[str, Any]:
    """解析 Xlib/pyatspi/PIL：注入优先，None 走真 import，缺了就 FEATURE_DISABLED。

    在 build 阶段而不是第一次点击时才解析，是为了让"这台机器根本没有 X11 后端"
    在构造期就暴露，而不是等用户点了确定才发现输入没落地。
    """
    injected = modules or {}
    resolved: dict[str, Any] = {}
    for key, module_name in _IMPORT_NAMES.items():
        module = injected.get(key)
        if module is None:
            try:
                module = _import_module(module_name)
                if key == "Xlib":
                    # Xlib 的 display / ext.xtest 是子模块，必须显式 import 才会挂到包上。
                    _import_module("Xlib.display")
                    _import_module("Xlib.ext.xtest")
            except Exception as exc:  # ImportError / OSError（缺 libX11）都算不可用
                raise DesktopError(
                    "FEATURE_DISABLED",
                    f"X11 backend unavailable: cannot import {module_name}: {exc}",
                ) from exc
        resolved[key] = module
    problems = _module_surface_problems(resolved)
    if problems:
        raise DesktopError(
            "FEATURE_DISABLED",
            "X11 backend unavailable: missing " + ", ".join(problems),
        )
    return resolved


# --------------------------------------------------------------------------
# AT-SPI 节点读取（全部防御式：读不到就退化成默认值，不让 observe 崩）
# --------------------------------------------------------------------------


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _child_count(node: Any) -> int:
    value = getattr(node, "childCount", None)
    if isinstance(value, int):
        return max(value, 0)
    if callable(value):
        try:
            return max(_as_int(value()), 0)
        except Exception:
            return 0
    getter = getattr(node, "getChildCount", None)
    if callable(getter):
        try:
            return max(_as_int(getter()), 0)
        except Exception:
            return 0
    return 0


def _child_at(node: Any, index: int) -> Any:
    getter = getattr(node, "getChildAtIndex", None)
    if not callable(getter):
        return None
    try:
        return getter(index)
    except Exception:
        return None


def _node_name(node: Any) -> str:
    value = getattr(node, "name", None)
    if isinstance(value, str):
        return value
    getter = getattr(node, "getName", None)
    if callable(getter):
        try:
            name = getter()
        except Exception:
            return ""
        if isinstance(name, str):
            return name
    return ""


def _node_role(node: Any) -> str:
    getter = getattr(node, "getRoleName", None)
    if callable(getter):
        try:
            role = getter()
        except Exception:
            role = None
        if isinstance(role, str):
            return role
    role = getattr(node, "role", None)
    if role is None:
        return ""
    return str(getattr(role, "name", role))


def _node_extents(node: Any) -> dict[str, int]:
    getter = getattr(node, "getExtents", None)
    empty = {"x": 0, "y": 0, "w": 0, "h": 0}
    if not callable(getter):
        return empty
    try:
        extents = getter(0)  # 0 = DESKTOP_COORDS：屏幕绝对坐标，XTEST 点击直接可用
    except Exception:
        return empty
    return {
        "x": _as_int(getattr(extents, "x", 0)),
        "y": _as_int(getattr(extents, "y", 0)),
        "w": _as_int(getattr(extents, "width", 0)),
        "h": _as_int(getattr(extents, "height", 0)),
    }


def _node_actions(node: Any) -> list[str]:
    query = getattr(node, "queryAction", None)
    if not callable(query):
        return []
    try:
        actions = query()
    except Exception:
        return []
    if actions is None:
        return []
    getter = getattr(actions, "getName", None)
    names: list[str] = []
    for index in range(max(_as_int(getattr(actions, "nActions", 0)), 0)):
        if not callable(getter):
            break
        try:
            name = getter(index)
        except Exception:
            continue
        if isinstance(name, str) and name:
            names.append(name)
    return names


def _node_editable(node: Any) -> bool:
    query = getattr(node, "queryEditableText", None)
    if not callable(query):
        return False
    try:
        return query() is not None
    except Exception:
        return False


def _node_focused(node: Any, pyatspi: Any) -> bool:
    getter = getattr(node, "getState", None)
    if not callable(getter):
        return False
    flag = getattr(pyatspi, "STATE_FOCUSED", 1 << 12)
    try:
        state = getter()
    except Exception:
        return False
    contains = getattr(state, "contains", None)
    if callable(contains):
        try:
            return bool(contains(flag))
        except Exception:
            return False
    return bool(getattr(state, "focused", False))


def _editable_setter(node: Any):
    """拿到 EditableText.setTextContents 之类的 setter；不可编辑返回 None。"""
    query = getattr(node, "queryEditableText", None)
    if not callable(query):
        return None
    try:
        interface = query()
    except Exception:
        return None
    if interface is None:
        return None
    for attribute in ("setTextContents", "set_text_contents", "setTextContent"):
        setter = getattr(interface, attribute, None)
        if callable(setter):
            return setter
    return None


def _do_atspi_action(node: Any, index: int) -> bool:
    query = getattr(node, "queryAction", None)
    if not callable(query):
        return False
    try:
        actions = query()
        doer = getattr(actions, "doAction", None)
        if not callable(doer):
            return False
        result = doer(index)
    except Exception:
        return False
    return result is not False


def _choose_action_index(names: list[str], requested: Any) -> tuple[int, str]:
    """选要触发的 AT-SPI 动作下标；用户显式指定的动作不存在时直接失败。

    显式指定却悄悄换成别的动作（比如把 "activate" 换成 "click"）会改变副作用语义，
    所以宁可 failed(ACTION_UNAVAILABLE) 也不猜。
    """
    if isinstance(requested, str) and requested.strip():
        wanted = requested.strip().lower()
        for index, name in enumerate(names):
            if name.lower() == wanted:
                return index, name
        raise _Failure(
            "ACTION_UNAVAILABLE",
            f"element has no action named {requested!r}; available: {names}",
        )
    for preferred in _PREFERRED_ACTIONS:
        for index, name in enumerate(names):
            if preferred in name.lower():
                return index, name
    return 0, names[0]


def _extents_center(extents: dict[str, int]) -> tuple[int, int] | None:
    width = _as_int(extents.get("w"))
    height = _as_int(extents.get("h"))
    if width <= 0 or height <= 0:
        return None
    return _as_int(extents.get("x")) + width // 2, _as_int(extents.get("y")) + height // 2


def _node_id(path: list[int]) -> str:
    return ATSPI_PREFIX + "/".join(str(index) for index in path)


def _window_id_of(window: Any) -> str:
    return f"{X11_PREFIX}0x{_as_int(getattr(window, 'id', 0)):x}"


def _parse_window_id(value: Any) -> int | None:
    """解析 target.window_id：``x:0x3a00007`` / ``0x...`` / 十进制 / ``root``。

    空串与 None 返回 None（调用方自行决定是"根窗口"还是"没有窗口"）。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise _Failure("WINDOW_NOT_FOUND", f"invalid window_id {value!r}")
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return None
    lowered = text.lower()
    if lowered == "root":
        return 0
    if lowered.startswith(X11_PREFIX):
        text = text[len(X11_PREFIX):]
    try:
        return int(text, 0)
    except ValueError as exc:
        raise _Failure("WINDOW_NOT_FOUND", f"invalid window_id {value!r}") from exc


def _window_mapped(window: Any) -> bool:
    getter = getattr(window, "get_attributes", None)
    if not callable(getter):
        return True
    try:
        return _as_int(getattr(getter(), "map_state", 2)) == 2  # X.IsViewable
    except Exception:
        return True


def _window_name(window: Any) -> str:
    getter = getattr(window, "get_wm_name", None)
    if callable(getter):
        try:
            name = getter()
        except Exception:
            name = None
        if isinstance(name, str):
            return name
    return ""


def _scroll_steps(delta: float) -> int:
    """滚动量 → 滚轮格数：每 100 单位一格，不足一格也算一格，单轴上限 20 格。

    向上取整是因为"滚 30 单位"在语义上仍然需要发一次滚轮事件；上限 20 格是为了
    防止 arguments 里塞个大数把整条事件流刷爆（真机上是几秒的焦点漂移）。
    """
    magnitude = abs(delta)
    if magnitude <= 0:
        return 0
    return min(SCROLL_MAX_STEPS, max(1, math.ceil(magnitude / SCROLL_UNIT)))


def _number_argument(value: Any, name: str) -> float:
    if value is None:
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Failure("INVALID_ARGUMENT", f"scroll argument {name} must be a number")
    return float(value)


# --------------------------------------------------------------------------
# 适配器
# --------------------------------------------------------------------------


class X11DesktopAdapter:
    """AT-SPI2 观测 + XTEST 注入的 Linux X11 桌面适配器。

    只被 ``DesktopService`` 调用：审批/哈希/能力门禁都不在这里重复做（属主边界）。
    X 连接懒建立并加锁复用：pyatspi 与 Xlib 都会从多个 to_thread 线程进来。
    """

    def __init__(self, *, display_name: str | None, xlib: Any, pyatspi: Any, pil_image: Any):
        self._display_name = display_name
        self._xlib = xlib
        self._pyatspi = pyatspi
        self._pil = pil_image
        self._connection_lock = threading.Lock()
        self._connection: Any = None

    # -- 连接与注入原语 ----------------------------------------------------

    def _x11(self) -> Any:
        with self._connection_lock:
            if self._connection is None:
                factory = self._xlib.display.Display
                try:
                    self._connection = (
                        factory(self._display_name) if self._display_name else factory()
                    )
                except Exception as exc:
                    raise _Failure(
                        "X11_UNAVAILABLE",
                        f"cannot open X display {self._display_name or '(default)'}: {exc}",
                    ) from exc
            return self._connection

    def _fake_input(self, dpy: Any, event_type: int, detail: int = 0, **kwargs: Any) -> None:
        self._xlib.ext.xtest.fake_input(dpy, event_type, detail, **kwargs)

    def _sync(self, dpy: Any) -> None:
        sync = getattr(dpy, "sync", None)
        if callable(sync):
            try:
                sync()
            except Exception:
                pass

    def _keycode(self, dpy: Any, keysym: int) -> int:
        try:
            code = _as_int(dpy.keysym_to_keycode(keysym))
        except Exception as exc:
            raise _Failure(
                "UNSUPPORTED_KEY", f"cannot map keysym 0x{keysym:04x}: {exc}"
            ) from exc
        if code <= 0:
            raise _Failure("UNSUPPORTED_KEY", f"no keycode maps to keysym 0x{keysym:04x}")
        return code

    def _x11_window(self, dpy: Any, window_id: int | None) -> Any:
        if not window_id:
            return dpy.screen().root
        try:
            return dpy.create_resource_object("window", int(window_id))
        except Exception as exc:
            raise _Failure(
                "WINDOW_NOT_FOUND", f"cannot resolve X window {window_id}: {exc}"
            ) from exc

    # -- 结果构造 ----------------------------------------------------------

    @staticmethod
    def _result(
        action: dict[str, Any],
        status: str,
        observation: dict[str, Any],
        error: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return {
            "action_id": action.get("action_id", ""),
            "status": status,
            "observation": observation,
            "screenshot": None,  # ArtifactRef 由上层桌面属主生成，这里绝不伪造
            "error": error,
        }

    def _ok(self, action: dict[str, Any], observation: dict[str, Any]) -> dict[str, Any]:
        return self._result(action, "succeeded", observation, None)

    def _failed(
        self, action: dict[str, Any], code: str, message: str, *, retryable: bool = False
    ) -> dict[str, Any]:
        return self._result(
            action,
            "failed",
            {"backend": BACKEND},
            {"code": code, "message": message, "retryable": retryable},
        )

    # -- observe -----------------------------------------------------------

    async def observe(self) -> dict[str, Any]:
        """枚举桌面 → 应用 → 顶层窗口 → 递归子节点（深度 ≤3，节点 ≤500）。

        窗口来自两处：Xlib 根窗口子窗（能拿到真实 X window id，可直接截图/坐标点击）
        与 AT-SPI frame（能拿到 a11y 名字与控件树）——两者都要有，因为它们不是同一
        组东西（很多应用的 x11 窗口数远多于 a11y frame 数，反之亦然）。
        """
        return await asyncio.to_thread(self._observe_sync)

    def _observe_sync(self) -> dict[str, Any]:
        nodes: list[dict[str, Any]] = []
        meta: dict[str, Any] = {
            "backend": BACKEND,
            "atspi_available": True,
            "x11_available": True,
            "max_depth": MAX_DEPTH,
            "max_nodes": MAX_NODES,
            "max_apps": MAX_APPS,
            "max_windows_per_app": MAX_WINDOWS_PER_APP,
            "max_x11_windows": MAX_X11_WINDOWS,
            "node_count": 0,
            "window_count": 0,
            "x11_window_count": 0,
            "atspi_window_count": 0,
            "truncated": False,
            "errors": [],
        }
        x11_windows: list[dict[str, Any]] = []
        try:
            x11_windows = self._x11_windows(meta)
        except Exception as exc:  # 观测是只读的，读不到窗口不该让整个 observe 崩
            meta["x11_available"] = False
            meta["errors"].append(f"xlib: {type(exc).__name__}: {exc}")
        atspi_windows: list[dict[str, Any]] = []
        try:
            atspi_windows = self._walk_atspi(nodes, meta)
        except Exception as exc:
            meta["atspi_available"] = False
            meta["errors"].append(f"atspi: {type(exc).__name__}: {exc}")
        meta["node_count"] = len(nodes)
        meta["x11_window_count"] = len(x11_windows)
        meta["atspi_window_count"] = len(atspi_windows)
        meta["window_count"] = len(x11_windows) + len(atspi_windows)
        return {
            "backend": BACKEND,
            "controls": nodes,
            "windows": x11_windows + atspi_windows,
            "meta": meta,
        }

    def _x11_windows(self, meta: dict[str, Any]) -> list[dict[str, Any]]:
        dpy = self._x11()
        root = dpy.screen().root
        tree = root.query_tree()
        children = list(getattr(tree, "children", None) or [])
        if len(children) > MAX_X11_WINDOWS:
            meta["truncated"] = True
            children = children[:MAX_X11_WINDOWS]
        windows: list[dict[str, Any]] = []
        for window in children:
            try:
                geometry = window.get_geometry()
            except Exception:
                continue
            windows.append(
                {
                    "window_id": _window_id_of(window),
                    "source": "xlib",
                    "name": _window_name(window),
                    "extents": {
                        "x": _as_int(getattr(geometry, "x", 0)),
                        "y": _as_int(getattr(geometry, "y", 0)),
                        "w": _as_int(getattr(geometry, "width", 0)),
                        "h": _as_int(getattr(geometry, "height", 0)),
                    },
                    "mapped": _window_mapped(window),
                }
            )
        return windows

    def _walk_atspi(
        self, nodes: list[dict[str, Any]], meta: dict[str, Any]
    ) -> list[dict[str, Any]]:
        desktop = self._pyatspi.Registry.getDesktop(0)
        app_count = _child_count(desktop)
        if app_count > MAX_APPS:
            meta["truncated"] = True
        frames: list[dict[str, Any]] = []
        for app_index in range(min(app_count, MAX_APPS)):
            if len(nodes) >= MAX_NODES:
                meta["truncated"] = True
                break
            app = _child_at(desktop, app_index)
            if app is None:
                continue
            app_path = [app_index]
            nodes.append(self._node_payload(app, app_path, window_id=""))
            window_count = _child_count(app)
            if window_count > MAX_WINDOWS_PER_APP:
                meta["truncated"] = True
            for window_index in range(min(window_count, MAX_WINDOWS_PER_APP)):
                if len(nodes) >= MAX_NODES:
                    meta["truncated"] = True
                    return frames
                window = _child_at(app, window_index)
                if window is None:
                    continue
                window_path = [app_index, window_index]
                window_id = _node_id(window_path)  # AT-SPI frame 的稳定 id
                payload = self._node_payload(window, window_path, window_id=window_id)
                nodes.append(payload)
                frames.append(
                    {
                        "window_id": window_id,
                        "source": "atspi",
                        "name": payload["name"],
                        "extents": payload["extents"],
                        "mapped": True,
                    }
                )
                self._walk_children(window, window_path, 1, window_id, nodes, meta)
        return frames

    def _walk_children(
        self,
        node: Any,
        path: list[int],
        depth: int,
        window_id: str,
        nodes: list[dict[str, Any]],
        meta: dict[str, Any],
    ) -> None:
        if depth >= MAX_DEPTH:
            return
        count = _child_count(node)
        for index in range(count):
            if len(nodes) >= MAX_NODES:
                meta["truncated"] = True
                return
            child = _child_at(node, index)
            if child is None:
                continue
            child_path = path + [index]
            nodes.append(self._node_payload(child, child_path, window_id=window_id))
            self._walk_children(child, child_path, depth + 1, window_id, nodes, meta)

    def _node_payload(self, node: Any, path: list[int], *, window_id: str) -> dict[str, Any]:
        return {
            "node_id": _node_id(path),
            "name": _node_name(node),
            "role": _node_role(node),
            "extents": _node_extents(node),
            "actions": _node_actions(node),
            "editable": _node_editable(node),
            "focused": _node_focused(node, self._pyatspi),
            "window_id": window_id,
        }

    def _resolve_node(self, element_id: Any) -> Any:
        """按 node_id 的索引路径重新走一遍树（不复用上次 observe 的缓存）。

        重走一遍会多花一次遍历，但换来的是"元素已经被应用重建"时不会点到旧对象上；
        找不到就返回 None，交给坐标回退/失败，绝不猜。
        """
        if not isinstance(element_id, str) or not element_id.startswith(ATSPI_PREFIX):
            return None
        raw = element_id[len(ATSPI_PREFIX):]
        try:
            path = [int(part) for part in raw.split("/") if part != ""]
        except ValueError:
            return None
        if not path:
            return None
        try:
            desktop = self._pyatspi.Registry.getDesktop(0)
        except Exception:
            return None
        node = _child_at(desktop, path[0])
        for index in path[1:]:
            if node is None:
                return None
            node = _child_at(node, index)
        return node

    # -- execute -----------------------------------------------------------

    async def execute(self, action: dict[str, Any]) -> dict[str, Any]:
        """按 kind 分派；同步阻塞的 X/AT-SPI 调用全部丢进线程。

        返回 DesktopResult 形状；仅 FEATURE_DISABLED（未知 kind、后端不可用）向上抛。
        """
        action = action if isinstance(action, dict) else {}
        kind = action.get("kind")
        arguments = action.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return self._failed(action, "INVALID_ARGUMENT", "arguments must be an object")
        try:
            if kind in ("click", "double_click"):
                return await asyncio.to_thread(self._click, action, kind == "double_click")
            if kind == "type":
                return await asyncio.to_thread(self._type, action)
            if kind == "key":
                return await asyncio.to_thread(self._key, action)
            if kind == "scroll":
                return await asyncio.to_thread(self._scroll, action)
            if kind == "screenshot":
                return await asyncio.to_thread(self._screenshot, action)
            if kind == "launch":
                return await asyncio.to_thread(self._launch, action)
            if kind == "wait":
                return await self._wait(action)
        except _Failure as exc:
            return self._failed(action, exc.code, exc.message, retryable=exc.retryable)
        except DesktopError:
            raise
        except Exception as exc:  # 真后端异常 → failed，不把异常抛回 service
            return self._failed(action, "X11_ERROR", f"{type(exc).__name__}: {exc}")
        raise DesktopError(
            "FEATURE_DISABLED", f"x11 backend cannot execute action kind: {kind!r}"
        )

    async def screenshot(self) -> dict[str, Any]:
        """Protocol 兼容入口（无参）：截根窗口到临时 PNG。

        返回 {path,width,height,sha256}；ArtifactRef 由上层桌面属主生成，这里不伪造。
        """
        path = os.path.join(
            tempfile.gettempdir(), f"desktop-shot-root-{int(time.time() * 1000)}.png"
        )
        action = {
            "action_id": "act_screenshot",
            "target": {"window_id": ""},
            "arguments": {"output_path": path},
        }
        try:
            result = await asyncio.to_thread(self._screenshot, action)
        except _Failure as exc:
            return {
                "backend": BACKEND,
                "error": {"code": exc.code, "message": exc.message, "retryable": exc.retryable},
            }
        except Exception as exc:
            return {
                "backend": BACKEND,
                "error": {"code": "X11_ERROR", "message": f"{type(exc).__name__}: {exc}",
                          "retryable": False},
            }
        if result["status"] == "succeeded":
            return result["observation"]
        return {"backend": BACKEND, "error": result["error"]}

    # -- click / double_click ---------------------------------------------

    def _click(self, action: dict[str, Any], double: bool) -> dict[str, Any]:
        target = action.get("target") or {}
        arguments = action.get("arguments") or {}
        element_id = target.get("element_id")
        window_id = target.get("window_id") or ""
        observation: dict[str, Any] = {"backend": BACKEND, "window_id": window_id}

        node = self._resolve_node(element_id) if element_id else None
        clicked_via_atspi = False
        if node is not None:
            names = _node_actions(node)
            if names:
                index, name = _choose_action_index(names, arguments.get("action"))
                if _do_atspi_action(node, index):
                    clicked_via_atspi = True
                    observation.update(
                        {"via": "atspi", "element_id": element_id, "action": name}
                    )

        if clicked_via_atspi:
            return self._ok(action, observation)

        point = self._click_point(node, element_id, arguments, window_id)
        dpy = self._x11()
        self._fake_input(dpy, _EV_MOTION, 0, x=point[0], y=point[1])
        clicks = 2 if double else 1
        for attempt in range(clicks):
            if attempt:
                time.sleep(DOUBLE_CLICK_GAP_S)  # 契约要求的 40ms 双击间隔
            self._fake_input(dpy, _EV_BUTTON_PRESS, BUTTON_LEFT)
            self._fake_input(dpy, _EV_BUTTON_RELEASE, BUTTON_LEFT)
        self._sync(dpy)
        observation.update(
            {
                "via": "xtest",
                "x": point[0],
                "y": point[1],
                "button": BUTTON_LEFT,
                "clicks": clicks,
                "element_id": element_id,
            }
        )
        return self._ok(action, observation)

    def _click_point(
        self,
        node: Any,
        element_id: Any,
        arguments: dict[str, Any],
        window_id: str,
    ) -> tuple[int, int]:
        """算出要点的屏幕坐标。

        优先级：元素 extents 中心 → arguments 显式 x/y → 目标窗口中心。
        元素存在但 extents 不可用（0×0，常见于被折叠/离屏控件）时直接失败，不退回
        窗口中心：那会把"点这个按钮"变成"点窗口中间"，属于静默改变语义。
        """
        if node is not None:
            center = _extents_center(_node_extents(node))
            if center is None:
                raise _Failure(
                    "ELEMENT_NOT_FOUND",
                    f"element {element_id!r} has no usable extents; refusing to guess coordinates",
                )
            return center
        x, y = arguments.get("x"), arguments.get("y")
        if isinstance(x, int) and not isinstance(x, bool) and isinstance(y, int) and not isinstance(y, bool):
            return x, y
        parsed = _parse_window_id(window_id)
        if parsed is None:
            raise _Failure(
                "ELEMENT_NOT_FOUND",
                f"element {element_id!r} not found and no coordinates requested",
            )
        dpy = self._x11()
        geometry = self._x11_window(dpy, parsed).get_geometry()
        width = _as_int(getattr(geometry, "width", 0))
        height = _as_int(getattr(geometry, "height", 0))
        if width <= 0 or height <= 0:
            raise _Failure("WINDOW_NOT_FOUND", f"window {window_id!r} has no usable geometry")
        return (
            _as_int(getattr(geometry, "x", 0)) + width // 2,
            _as_int(getattr(geometry, "y", 0)) + height // 2,
        )

    # -- type --------------------------------------------------------------

    def _type(self, action: dict[str, Any]) -> dict[str, Any]:
        arguments = action.get("arguments") or {}
        text = arguments.get("text")
        if not isinstance(text, str):
            raise _Failure("INVALID_ARGUMENT", "type requires string arguments.text")
        if not text:
            return self._ok(action, {"backend": BACKEND, "via": "none", "chars": 0})

        element_id = (action.get("target") or {}).get("element_id")
        node = self._resolve_node(element_id) if element_id else None
        setter = _editable_setter(node) if node is not None else None
        if setter is not None:
            try:
                applied = setter(text)  # EditableText 支持任意 Unicode（含中文）
            except Exception:
                applied = False
            if applied is not False:
                return self._ok(
                    action,
                    {
                        "backend": BACKEND,
                        "via": "atspi",
                        "chars": len(text),
                        "element_id": element_id,
                    },
                )

        # XTEST 回退：先把整段文本翻译成 keysym 计划，任何字符翻译失败都在按键前失败，
        # 绝不"打一半再报错"（那等于静默丢了前半段输入语义）。
        plan: list[list[int]] = []
        for char in text:
            keysyms = x11_keys.keysyms_for_char(char)
            if keysyms is None:
                raise _Failure(
                    "UNSUPPORTED_TEXT",
                    f"character {char!r} (U+{ord(char):04X}) cannot be typed over XTEST; "
                    "no clipboard path by design — target an AT-SPI editable element instead",
                )
            plan.append(keysyms)

        dpy = self._x11()
        keycodes = [[self._keycode(dpy, keysym) for keysym in keysyms] for keysyms in plan]
        pressed: list[int] = []
        try:
            for codes in keycodes:
                for code in codes:
                    self._fake_input(dpy, _EV_KEY_PRESS, code)
                    pressed.append(code)
                for code in reversed(codes):
                    self._fake_input(dpy, _EV_KEY_RELEASE, code)
                    pressed.pop()
        finally:
            for code in reversed(pressed):
                try:
                    self._fake_input(dpy, _EV_KEY_RELEASE, code)
                except Exception:
                    pass
        self._sync(dpy)
        return self._ok(
            action, {"backend": BACKEND, "via": "xtest", "chars": len(text)}
        )

    # -- key ---------------------------------------------------------------

    def _key(self, action: dict[str, Any]) -> dict[str, Any]:
        arguments = action.get("arguments") or {}
        try:
            chords = x11_keys.chords_from(arguments.get("keys"))
        except ValueError as exc:
            raise _Failure("INVALID_ARGUMENT", f"key: {exc}") from exc

        # 先解析成 keysym 序列：解析失败时一粒键都不按，避免"按了一半卡住"。
        plans: list[list[int]] = []
        for tokens in chords:
            lowered = {token.strip().lower() for token in tokens}
            keysyms: list[int] = []
            for token in tokens:
                keysym = x11_keys.keysym_for_token(token)
                if keysym is None:
                    raise _Failure("UNSUPPORTED_KEY", f"unknown key name {token!r}")
                keysyms.append(keysym)
            explicit_shift = bool(
                lowered & {"shift", "lshift", "rshift"}
            )
            uppercase_char = any(len(token) == 1 and token.isupper() for token in tokens)
            if uppercase_char and not explicit_shift:
                keysyms.insert(0, x11_keys.SHIFT_KEYSYM)  # ctrl+S 隐含 Shift
            plans.append(keysyms)

        dpy = self._x11()
        code_plans = [[self._keycode(dpy, keysym) for keysym in plan] for plan in plans]
        pressed: list[int] = []
        try:
            for codes in code_plans:
                for code in codes:
                    self._fake_input(dpy, _EV_KEY_PRESS, code)
                    pressed.append(code)
                for code in reversed(codes):
                    self._fake_input(dpy, _EV_KEY_RELEASE, code)
                    pressed.pop()
        finally:
            # 异常/取消也必须全部释放：卡住的修饰键（Ctrl/Alt）会污染后续所有输入。
            for code in reversed(pressed):
                try:
                    self._fake_input(dpy, _EV_KEY_RELEASE, code)
                except Exception:
                    pass
        self._sync(dpy)
        return self._ok(
            action,
            {
                "backend": BACKEND,
                "via": "xtest",
                "chords": len(plans),
                "keys": [len(plan) for plan in plans],
            },
        )

    # -- scroll ------------------------------------------------------------

    def _scroll(self, action: dict[str, Any]) -> dict[str, Any]:
        arguments = action.get("arguments") or {}
        dx = _number_argument(arguments.get("dx"), "dx")
        dy = _number_argument(arguments.get("dy"), "dy")
        vertical_steps = _scroll_steps(dy)
        horizontal_steps = _scroll_steps(dx)
        dpy = self._x11()
        events: list[dict[str, Any]] = []
        if vertical_steps:
            button = BUTTON_WHEEL_DOWN if dy > 0 else BUTTON_WHEEL_UP
            for _ in range(vertical_steps):
                self._fake_input(dpy, _EV_BUTTON_PRESS, button)
                self._fake_input(dpy, _EV_BUTTON_RELEASE, button)
            events.append({"axis": "vertical", "button": button, "steps": vertical_steps})
        if horizontal_steps:
            button = BUTTON_WHEEL_RIGHT if dx > 0 else BUTTON_WHEEL_LEFT
            for _ in range(horizontal_steps):
                self._fake_input(dpy, _EV_BUTTON_PRESS, button)
                self._fake_input(dpy, _EV_BUTTON_RELEASE, button)
            events.append({"axis": "horizontal", "button": button, "steps": horizontal_steps})
        self._sync(dpy)
        return self._ok(
            action,
            {
                "backend": BACKEND,
                "via": "xtest",
                "dx": dx,
                "dy": dy,
                "vertical_steps": vertical_steps,
                "horizontal_steps": horizontal_steps,
                "events": events,
                "capped": vertical_steps == SCROLL_MAX_STEPS or horizontal_steps == SCROLL_MAX_STEPS,
            },
        )

    # -- screenshot --------------------------------------------------------

    def _screenshot(self, action: dict[str, Any]) -> dict[str, Any]:
        arguments = action.get("arguments") or {}
        target = action.get("target") or {}
        action_id = action.get("action_id") or "unknown"
        output_path = arguments.get("output_path")
        path = (
            output_path
            if isinstance(output_path, str) and output_path.strip()
            else os.path.join(".", f"desktop-shot-{action_id}.png")
        )
        requested_window = target.get("window_id")
        requested_text = requested_window if isinstance(requested_window, str) else ""
        # An AT-SPI frame id ("atspi:1/0") is NOT an X window id, so a single-window
        # capture is impossible for it. Capturing the root window and saying so in
        # the observation is honest; pretending we captured that frame is not.
        # This check runs BEFORE parsing: the parser fails closed on unknown ids,
        # which would turn an honest whole-screen capture into a hard error.
        if requested_text.startswith(ATSPI_PREFIX):
            window_id = None
            captured = "root"
        else:
            window_id = _parse_window_id(requested_window)
            captured = "window" if window_id is not None else "root"
        dpy = self._x11()
        window = self._x11_window(dpy, window_id)  # None → 根窗口
        geometry = window.get_geometry()
        width = _as_int(getattr(geometry, "width", 0))
        height = _as_int(getattr(geometry, "height", 0))
        if width <= 0 or height <= 0:
            raise _Failure(
                "CAPTURE_FAILED",
                f"window {target.get('window_id')!r} has no drawable area ({width}x{height})",
            )
        try:
            raw = window.get_image(0, 0, width, height, _ZPIXMAP, _PLANE_MASK_ALL)
            data = bytes(getattr(raw, "data", raw))
        except Exception as exc:
            raise _Failure("CAPTURE_FAILED", f"XGetImage failed: {exc}") from exc
        try:
            image = self._pil.frombytes("RGB", (width, height), data, "raw", "BGRX")
        except Exception as exc:
            raise _Failure("CAPTURE_FAILED", f"pixel decode failed: {exc}") from exc
        directory = os.path.dirname(os.path.abspath(path))
        if directory:
            try:
                os.makedirs(directory, exist_ok=True)
            except OSError as exc:
                raise _Failure("CAPTURE_FAILED", f"cannot create {directory}: {exc}") from exc
        try:
            image.save(path, "PNG")
        except Exception as exc:
            raise _Failure("CAPTURE_FAILED", f"PNG save failed: {exc}") from exc
        try:
            with open(path, "rb") as handle:  # 哈希落盘后的真实字节，而不是内存猜测
                digest = hashlib.sha256(handle.read()).hexdigest()
        except OSError as exc:
            raise _Failure("CAPTURE_FAILED", f"cannot read back {path}: {exc}") from exc
        return self._ok(
            action,
            {
                "backend": BACKEND,
                "path": os.path.abspath(path),
                "width": width,
                "height": height,
                "sha256": digest,
                "window_id": target.get("window_id") or "root",
                # "root" here means: the caller asked for something we cannot turn
                # into an X drawable (an AT-SPI frame id), so the whole screen was
                # captured. The caller can pass an x11: id to frame one window.
                "captured": captured,
                "requested_window_id": requested_text or None,
            },
        )

    # -- launch ------------------------------------------------------------

    def _launch(self, action: dict[str, Any]) -> dict[str, Any]:
        arguments = action.get("arguments") or {}
        command = arguments.get("command")
        if not isinstance(command, (list, tuple)) or not command:
            raise _Failure(
                "INVALID_ARGUMENT", "launch requires a non-empty argv array in arguments.command"
            )
        if not all(isinstance(item, str) and item.strip() for item in command):
            raise _Failure(
                "INVALID_ARGUMENT", "launch arguments.command must contain non-empty strings"
            )
        if len(command) > LAUNCH_MAX_ARGS:
            raise _Failure(
                "INVALID_ARGUMENT", f"launch arguments.command has more than {LAUNCH_MAX_ARGS} items"
            )
        argv = list(command)
        try:
            process = subprocess.Popen(
                argv,
                start_new_session=True,  # 脱离本进程会话：助手进程退出不该带走被拉起的应用
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
        except OSError as exc:
            raise _Failure("LAUNCH_FAILED", f"cannot launch {argv!r}: {exc}") from exc
        return self._ok(action, {"backend": BACKEND, "pid": process.pid, "command": argv})

    # -- wait --------------------------------------------------------------

    async def _wait(self, action: dict[str, Any]) -> dict[str, Any]:
        arguments = action.get("arguments") or {}
        ms = arguments.get("ms")
        if isinstance(ms, bool) or not isinstance(ms, (int, float)):
            raise _Failure("INVALID_ARGUMENT", "wait requires numeric arguments.ms")
        requested = float(ms)
        slept = min(max(requested, 0.0), float(WAIT_MAX_MS))
        await _sleep(slept / 1000.0)
        return self._ok(
            action,
            {
                "backend": BACKEND,
                "ms": slept,
                "requested_ms": requested,
                "capped": slept != requested,
            },
        )


def build_x11_adapter(display: str | None = None, *, modules: dict | None = None) -> X11DesktopAdapter:
    """构造 X11 真后端。

    ``modules`` 是依赖注入缝：键 ``"Xlib"``/``"pyatspi"``/``"PIL"``（值分别是
    ``Xlib`` 包、``pyatspi`` 模块、``PIL.Image`` 模块），测试传完全假的模块即可在
    Windows 上验证全部路径；生产传 None，按需 import 真模块。

    模块缺失或不满足最小表面 → ``DesktopError("FEATURE_DISABLED")``：在构造期暴露，
    而不是等到第一次点击才发现输入没落地。
    """
    resolved = _resolve_modules(modules)
    return X11DesktopAdapter(
        display_name=display,
        xlib=resolved["Xlib"],
        pyatspi=resolved["pyatspi"],
        pil_image=resolved["PIL"],
    )