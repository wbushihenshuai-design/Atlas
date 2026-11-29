"""X11 真后端（atspi_xtest）单测：完全假的 Xlib / pyatspi / PIL，无需真 X 服务器。

为什么全 fake：真后端要在 Linux X11 上跑，而 CI/开发机可能是 Windows；把依赖从
``build_x11_adapter(modules=...)`` 注入假模块，才能在无 X 的机器上验证"递归/上限/
注入顺序/释放/降级"这些真机才可能暴露的逻辑。真 Xvfb 验收仍待单独一轮（见报告）。
"""
from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.desktop import x11 as x11_backend
from services.desktop.adapter import DesktopAdapter
from services.desktop.capability import DesktopError

BACKEND = "atspi_xtest"
ACTION_ID = "act_test"
NODE_FIELDS = {
    "node_id",
    "name",
    "role",
    "extents",
    "actions",
    "editable",
    "focused",
    "window_id",
}


# --------------------------------------------------------------------------
# 假模块（最小表面，见 services/desktop/x11.py 模块文档）
# --------------------------------------------------------------------------


class FakeNode:
    """假 AT-SPI 节点；queryAction/queryEditableText/getState 都可按需关掉。"""

    def __init__(
        self,
        name,
        *,
        role="unknown",
        children=None,
        actions=None,
        editable=False,
        focused=False,
        extents=None,
        action_result=True,
    ):
        self.name = name
        self.role = role
        self.action_result = action_result
        self.action_calls = []
        self.text_calls = []
        self._children = list(children or [])
        self.childCount = len(self._children)
        self._actions = list(actions or [])
        self._editable = editable
        self._focused = focused
        self._extents = extents

    def getChildAtIndex(self, index):
        if 0 <= index < len(self._children):
            return self._children[index]
        return None

    def getRoleName(self):
        return self.role

    def getExtents(self, coord):
        if self._extents is None:
            raise RuntimeError("extents unavailable")
        x, y, width, height = self._extents
        return SimpleNamespace(x=x, y=y, width=width, height=height)

    def queryAction(self):
        if not self._actions:
            return None
        return SimpleNamespace(
            nActions=len(self._actions),
            getName=lambda index: self._actions[index],
            doAction=self._do_action,
        )

    def _do_action(self, index):
        self.action_calls.append(self._actions[index])
        return self.action_result

    def queryEditableText(self):
        if not self._editable:
            return None
        return SimpleNamespace(setTextContents=self._set_text)

    def _set_text(self, text):
        self.text_calls.append(text)
        return True

    def getState(self):
        focused = self._focused
        return SimpleNamespace(contains=lambda flag: focused)


class FakePyatspi:
    STATE_FOCUSED = 1 << 12

    def __init__(self, apps):
        self.desktop = FakeNode("desktop", role="desktop frame", children=apps)
        self.Registry = SimpleNamespace(getDesktop=lambda index: self.desktop)


class FakeWindow:
    def __init__(self, window_id=0x100, *, x=0, y=0, width=200, height=100, name="", children=()):
        self.id = window_id
        self.geometry = SimpleNamespace(x=x, y=y, width=width, height=height, depth=24)
        self.children = list(children)
        self.name = name
        self.image_request = None

    def get_geometry(self):
        return self.geometry

    def query_tree(self):
        return SimpleNamespace(children=list(self.children))

    def get_wm_name(self):
        return self.name

    def get_image(self, x, y, width, height, image_format, plane_mask):
        self.image_request = (x, y, width, height, image_format, plane_mask)
        return SimpleNamespace(data=bytes([1, 2, 3, 255]) * (width * height))


class FakeXConnection:
    def __init__(self, root):
        self.root = root
        self.windows = {root.id: root}
        for child in root.children:
            self.windows[child.id] = child
        self.keysym_requests = []
        self.keycode_requests = []
        self.codes = {}
        self.syncs = 0

    def screen(self):
        return SimpleNamespace(root=self.root)

    def keysym_to_keycode(self, keysym):
        self.keysym_requests.append(keysym)
        code = self.codes.get(keysym)
        if code is None:
            code = 8 + len(self.codes)
            self.codes[keysym] = code
        self.keycode_requests.append(code)
        return code

    def create_resource_object(self, kind, window_id):
        return self.windows[window_id]  # KeyError → 后端转 WINDOW_NOT_FOUND

    def sync(self):
        self.syncs += 1


def default_root():
    """根窗口 + 一个顶层子窗（Xlib 侧的"窗口"是根窗口的 children）。"""
    child = FakeWindow(0x101, x=0, y=0, width=200, height=100, name="top")
    return FakeWindow(0x100, x=0, y=0, width=200, height=100, children=[child])


class FakeXlib:
    def __init__(self, root=None):
        self.root = root if root is not None else default_root()
        self.connection = FakeXConnection(self.root)
        self.events = []
        self.display_names = []
        self.display = SimpleNamespace(Display=self._display)
        self.ext = SimpleNamespace(xtest=SimpleNamespace(fake_input=self._fake_input))

    def _display(self, name=None):
        self.display_names.append(name)
        return self.connection

    def _fake_input(self, display, event_type, detail=0, **kwargs):
        self.events.append({"type": event_type, "detail": detail, **kwargs})


class ExplodingXlib(FakeXlib):
    """第 N 次 KeyPress 时炸掉，用来验证 finally 仍会释放已按下的键。"""

    def __init__(self, root=None, *, raise_on_press=2):
        super().__init__(root)
        self._press_count = 0
        self.raise_on_press = raise_on_press
        self.ext.xtest.fake_input = self._exploding_input

    def _exploding_input(self, display, event_type, detail=0, **kwargs):
        super()._fake_input(display, event_type, detail, **kwargs)
        if event_type == 2:
            self._press_count += 1
            if self._press_count >= self.raise_on_press:
                raise RuntimeError("injected XTEST failure")


class FakePILImage:
    def __init__(self, mode, size, data, rawmode):
        self.mode = mode
        self.size = size
        self.data = data
        self.rawmode = rawmode
        self.saved = None

    def save(self, path, image_format):
        self.saved = (str(path), image_format)
        Path(path).write_bytes(b"\x89PNG-fake" + self.data[:8])


class FakePIL:
    def __init__(self):
        self.calls = []
        self.images = []

    def frombytes(self, mode, size, data, decoder="raw", rawmode=None):
        image = FakePILImage(mode, size, data, rawmode)
        self.calls.append(
            {"mode": mode, "size": size, "bytes": len(data), "decoder": decoder, "rawmode": rawmode}
        )
        self.images.append(image)
        return image


# --------------------------------------------------------------------------
# 辅助
# --------------------------------------------------------------------------


def build(*, apps=None, root=None, xlib=None, pyatspi=None, pil=None, display=":0"):
    xlib = xlib if xlib is not None else FakeXlib(root)
    pyatspi = pyatspi if pyatspi is not None else FakePyatspi(apps or [])
    pil = pil if pil is not None else FakePIL()
    adapter = x11_backend.build_x11_adapter(
        display, modules={"Xlib": xlib, "pyatspi": pyatspi, "PIL": pil}
    )
    return adapter, xlib, pyatspi, pil


def make_action(kind, *, arguments=None, window_id="", element_id=None):
    return {
        "action_id": ACTION_ID,
        "kind": kind,
        "arguments": {} if arguments is None else arguments,
        "target": {"backend": BACKEND, "window_id": window_id, "element_id": element_id},
    }


def run(coro):
    return asyncio.run(coro)


def single_window_tree(children, *, window_name="main", window_extents=(0, 0, 300, 200)):
    window = FakeNode(window_name, role="frame", children=children, extents=window_extents)
    app = FakeNode("app", role="application", children=[window])
    return app, window


def node_named(controls, name):
    for control in controls:
        if control["name"] == name:
            return control
    raise AssertionError(f"no control named {name!r}; have {[c['name'] for c in controls]}")


def assert_result_shape(result):
    assert set(result) == {"action_id", "status", "observation", "screenshot", "error"}
    assert result["action_id"] == ACTION_ID
    assert result["status"] in {"succeeded", "failed", "cancelled", "indeterminate"}
    assert isinstance(result["observation"], dict)
    assert result["observation"]["backend"] == BACKEND
    assert result["screenshot"] is None  # artifact 由上层属主接管，后端不伪造
    if result["status"] == "succeeded":
        assert result["error"] is None
    else:
        assert set(result["error"]) == {"code", "message", "retryable"}
        assert isinstance(result["error"]["retryable"], bool)


def assert_balanced(events):
    """所有按下（KeyPress/ButtonPress）都有配对的抬起，且顺序是栈式释放。"""
    stack = []
    for event in events:
        if event["type"] in (2, 4):
            stack.append(event["detail"])
        elif event["type"] in (3, 5):
            assert stack, f"release without press: {event}"
            assert stack[-1] == event["detail"], f"unbalanced release: {event} vs {stack}"
            stack.pop()
    assert stack == [], f"keys/buttons left pressed: {stack}"


# --------------------------------------------------------------------------
# observe
# --------------------------------------------------------------------------


def test_observe_reports_nodes_windows_and_meta():
    element = FakeNode("OK", role="push button", actions=["click"], extents=(10, 10, 40, 20))
    app, window = single_window_tree([element])
    adapter, *_ = build(apps=[app])

    result = run(adapter.observe())

    assert result["backend"] == BACKEND
    controls = result["controls"]
    assert [control["name"] for control in controls] == ["app", "main", "OK"]
    for control in controls:
        assert set(control) == NODE_FIELDS
    assert controls[2]["role"] == "push button"
    assert controls[2]["actions"] == ["click"]
    assert controls[2]["extents"] == {"x": 10, "y": 10, "w": 40, "h": 20}
    # 窗口内的节点挂在所属 frame 的 node_id 上
    assert controls[2]["window_id"] == controls[1]["node_id"]
    assert controls[1]["window_id"] == controls[1]["node_id"]
    assert controls[0]["window_id"] == ""
    assert {window_entry["source"] for window_entry in result["windows"]} == {"xlib", "atspi"}
    meta = result["meta"]
    assert meta["node_count"] == 3
    assert meta["window_count"] == 2
    assert meta["x11_window_count"] == 1
    assert meta["atspi_window_count"] == 1
    assert meta["max_depth"] == x11_backend.MAX_DEPTH == 3
    assert meta["max_nodes"] == x11_backend.MAX_NODES == 500
    assert meta["truncated"] is False
    assert meta["errors"] == []


def test_observe_empty_desktop_returns_empty_lists_without_error():
    adapter, *_ = build(apps=[])

    result = run(adapter.observe())

    assert result["controls"] == []
    assert [entry["source"] for entry in result["windows"]] == ["xlib"]
    assert result["meta"]["node_count"] == 0
    assert result["meta"]["errors"] == []


def test_observe_respects_depth_limit():
    d4 = FakeNode("d4")
    d3 = FakeNode("d3", children=[d4])
    d2 = FakeNode("d2", children=[d3])
    d1 = FakeNode("d1", children=[d2])
    app, _ = single_window_tree([d1])
    adapter, *_ = build(apps=[app])

    names = [control["name"] for control in run(adapter.observe())["controls"]]

    assert {"app", "main", "d1", "d2"} <= set(names)  # app=0, window=1, d1=2, d2=3
    assert "d3" not in names and "d4" not in names


def test_observe_respects_node_cap():
    leaves = [FakeNode(f"n{index}") for index in range(700)]
    app, _ = single_window_tree(leaves)
    adapter, *_ = build(apps=[app])

    result = run(adapter.observe())

    assert len(result["controls"]) == x11_backend.MAX_NODES == 500
    assert result["meta"]["node_count"] == 500
    assert result["meta"]["truncated"] is True


def test_observe_flags_editable_and_focused():
    field = FakeNode("search", role="text", editable=True, focused=True, extents=(0, 0, 80, 24))
    plain = FakeNode("hint", role="label", extents=(0, 40, 80, 24))
    app, _ = single_window_tree([field, plain])
    adapter, *_ = build(apps=[app])

    controls = run(adapter.observe())["controls"]

    assert node_named(controls, "search")["editable"] is True
    assert node_named(controls, "search")["focused"] is True
    assert node_named(controls, "hint")["editable"] is False
    assert node_named(controls, "hint")["focused"] is False


# --------------------------------------------------------------------------
# click / double_click
# --------------------------------------------------------------------------


def test_click_prefers_atspi_action():
    button = FakeNode("OK", role="push button", actions=["click"], extents=(10, 10, 40, 20))
    app, _ = single_window_tree([button])
    adapter, xlib, *_ = build(apps=[app])
    element_id = node_named(run(adapter.observe())["controls"], "OK")["node_id"]

    result = run(adapter.execute(make_action("click", element_id=element_id, window_id="x:0x100")))

    assert_result_shape(result)
    assert result["status"] == "succeeded"
    assert result["observation"]["via"] == "atspi"
    assert result["observation"]["action"] == "click"
    assert button.action_calls == ["click"]
    assert xlib.events == []  # 走 AT-SPI 就不该再注入 XTEST 事件


def test_click_falls_back_to_xtest_element_center():
    label = FakeNode("label", role="label", extents=(10, 20, 30, 40))  # 没有任何 action
    app, _ = single_window_tree([label])
    adapter, xlib, *_ = build(apps=[app])
    element_id = node_named(run(adapter.observe())["controls"], "label")["node_id"]

    result = run(adapter.execute(make_action("click", element_id=element_id)))

    assert_result_shape(result)
    assert result["status"] == "succeeded"
    assert result["observation"] == {
        "backend": BACKEND,
        "window_id": "",
        "via": "xtest",
        "x": 25,
        "y": 40,
        "button": 1,
        "clicks": 1,
        "element_id": element_id,
    }
    assert xlib.events == [
        {"type": 6, "detail": 0, "x": 25, "y": 40},  # MotionNotify 先移动指针
        {"type": 4, "detail": 1},
        {"type": 5, "detail": 1},
    ]


def test_double_click_presses_twice_with_gap():
    label = FakeNode("label", role="label", extents=(0, 0, 20, 20))
    app, _ = single_window_tree([label])
    adapter, xlib, *_ = build(apps=[app])
    element_id = node_named(run(adapter.observe())["controls"], "label")["node_id"]

    result = run(
        adapter.execute(make_action("double_click", element_id=element_id))
    )

    assert result["status"] == "succeeded"
    assert result["observation"]["clicks"] == 2
    assert [event["type"] for event in xlib.events] == [6, 4, 5, 4, 5]
    assert_balanced(xlib.events)


def test_click_without_element_uses_target_window_center():
    target = FakeWindow(0x200, x=10, y=10, width=200, height=100, name="tool")
    root = FakeWindow(0x100, x=0, y=0, width=400, height=300, children=[target])
    adapter, xlib, *_ = build(root=root)

    result = run(adapter.execute(make_action("click", window_id="x:0x200")))

    assert result["status"] == "succeeded"
    assert result["observation"]["via"] == "xtest"
    assert (result["observation"]["x"], result["observation"]["y"]) == (110, 60)
    assert result["observation"]["window_id"] == "x:0x200"
    assert_balanced(xlib.events)


def test_click_without_element_or_coordinates_fails_without_touching_x():
    adapter, xlib, *_ = build()

    result = run(adapter.execute(make_action("click", element_id="atspi:9/9/9")))

    assert_result_shape(result)
    assert result["status"] == "failed"
    assert result["error"]["code"] == "ELEMENT_NOT_FOUND"
    assert result["error"]["retryable"] is False
    assert xlib.events == []


def test_click_refuses_to_guess_when_element_has_no_extents():
    ghost = FakeNode("ghost", role="push button", extents=None)  # extents 不可用
    app, _ = single_window_tree([ghost])
    adapter, xlib, *_ = build(apps=[app])
    element_id = node_named(run(adapter.observe())["controls"], "ghost")["node_id"]

    result = run(adapter.execute(make_action("click", element_id=element_id, window_id="x:0x100")))

    assert result["status"] == "failed"
    assert result["error"]["code"] == "ELEMENT_NOT_FOUND"
    assert result["observation"] == {"backend": BACKEND}
    assert xlib.events == []  # 绝不退化成"点窗口中心"


def test_click_explicit_missing_action_is_failed_not_swapped_for_another():
    button = FakeNode("OK", actions=["click"], extents=(0, 0, 20, 20))
    app, _ = single_window_tree([button])
    adapter, xlib, *_ = build(apps=[app])
    element_id = node_named(run(adapter.observe())["controls"], "OK")["node_id"]

    result = run(
        adapter.execute(make_action("click", arguments={"action": "activate"}, element_id=element_id))
    )

    assert result["status"] == "failed"
    assert result["error"]["code"] == "ACTION_UNAVAILABLE"
    assert button.action_calls == []
    assert xlib.events == []


# --------------------------------------------------------------------------
# type
# --------------------------------------------------------------------------


def test_type_ascii_uses_keysym_mapping_and_shift():
    form = FakeNode("form", role="panel")  # 不可编辑 → 必须走 XTEST
    app, _ = single_window_tree([form])
    adapter, xlib, *_ = build(apps=[app])
    element_id = node_named(run(adapter.observe())["controls"], "form")["node_id"]

    result = run(adapter.execute(make_action("type", arguments={"text": "aA1"}, element_id=element_id)))

    assert_result_shape(result)
    assert result["status"] == "succeeded"
    assert result["observation"]["via"] == "xtest"
    assert result["observation"]["chars"] == 3
    # 'a' → 0x61；'A' → Shift + 小写键码；'1' → 0x31
    assert xlib.connection.keysym_requests == [0x61, 0xFFE1, 0x61, 0x31]
    assert len(xlib.events) == 8
    assert_balanced(xlib.events)


def test_type_non_ascii_without_editable_is_unsupported_text_and_types_nothing():
    form = FakeNode("form", role="panel")
    app, _ = single_window_tree([form])
    adapter, xlib, *_ = build(apps=[app])
    element_id = node_named(run(adapter.observe())["controls"], "form")["node_id"]

    result = run(adapter.execute(make_action("type", arguments={"text": "a你"}, element_id=element_id)))

    assert_result_shape(result)
    assert result["status"] == "failed"
    assert result["error"]["code"] == "UNSUPPORTED_TEXT"
    assert result["error"]["retryable"] is False
    assert "U+4F60" in result["error"]["message"]
    assert xlib.events == []  # 先翻译后按键：不允许打一半再报错


def test_type_uses_atspi_editable_text_for_unicode():
    field = FakeNode("query", role="text", editable=True, extents=(0, 0, 100, 24))
    app, _ = single_window_tree([field])
    adapter, xlib, *_ = build(apps=[app])
    element_id = node_named(run(adapter.observe())["controls"], "query")["node_id"]

    result = run(
        adapter.execute(make_action("type", arguments={"text": "你好，世界"}, element_id=element_id))
    )

    assert result["status"] == "succeeded"
    assert result["observation"]["via"] == "atspi"
    assert result["observation"]["chars"] == 5
    assert field.text_calls == ["你好，世界"]
    assert xlib.events == []


def test_type_requires_text_argument():
    adapter, xlib, *_ = build()

    result = run(adapter.execute(make_action("type", arguments={})))

    assert result["status"] == "failed"
    assert result["error"]["code"] == "INVALID_ARGUMENT"
    assert xlib.events == []


# --------------------------------------------------------------------------
# key
# --------------------------------------------------------------------------


def test_key_chord_press_release_pairing():
    adapter, xlib, *_ = build()

    result = run(adapter.execute(make_action("key", arguments={"keys": "ctrl+s"})))

    assert_result_shape(result)
    assert result["status"] == "succeeded"
    assert result["observation"]["chords"] == 1
    codes = xlib.connection.codes
    ctrl, s = codes[0xFFE3], codes[0x73]
    assert [(event["type"], event["detail"]) for event in xlib.events] == [
        (2, ctrl),
        (2, s),
        (3, s),
        (3, ctrl),
    ]
    assert_balanced(xlib.events)


def test_key_array_forms_one_chord_and_a_sequence():
    adapter, xlib, *_ = build()

    one_chord = run(adapter.execute(make_action("key", arguments={"keys": ["alt", "tab"]})))
    assert one_chord["status"] == "succeeded"
    assert one_chord["observation"]["chords"] == 1
    assert_balanced(xlib.events)

    second_adapter, second_xlib, *_ = build()
    sequence = run(
        second_adapter.execute(make_action("key", arguments={"keys": ["ctrl+s", "ctrl+w"]}))
    )
    assert sequence["status"] == "succeeded"
    assert sequence["observation"]["chords"] == 2
    assert second_xlib.connection.keysym_requests.count(0xFFE3) == 2  # 每个 chord 各按一次 Ctrl
    assert_balanced(second_xlib.events)

    third_adapter, third_xlib, *_ = build()
    uppercase = run(third_adapter.execute(make_action("key", arguments={"keys": "ctrl+S"})))
    assert uppercase["status"] == "succeeded"
    assert 0xFFE1 in third_xlib.connection.keysym_requests  # 大写 token 自动补 Shift
    assert_balanced(third_xlib.events)


def test_key_releases_everything_when_injection_explodes():
    xlib = ExplodingXlib(raise_on_press=2)
    adapter, *_ = build(xlib=xlib)

    result = run(adapter.execute(make_action("key", arguments={"keys": "ctrl+s"})))

    assert_result_shape(result)
    assert result["status"] == "failed"
    assert result["error"]["code"] == "X11_ERROR"
    codes = xlib.connection.codes
    ctrl, s = codes[0xFFE3], codes[0x73]
    # 第二下 KeyPress 炸掉后，finally 仍要把已按下的 Ctrl 抬起来
    assert [(event["type"], event["detail"]) for event in xlib.events] == [
        (2, ctrl),
        (2, s),
        (3, ctrl),
    ]


def test_key_unknown_name_fails_before_pressing_anything():
    adapter, xlib, *_ = build()

    result = run(adapter.execute(make_action("key", arguments={"keys": "ctrl+nope"})))

    assert result["status"] == "failed"
    assert result["error"]["code"] == "UNSUPPORTED_KEY"
    assert xlib.events == []


def test_key_without_keycode_fails_before_pressing_anything():
    class ZeroCodeConnection(FakeXConnection):
        def keysym_to_keycode(self, keysym):
            super().keysym_to_keycode(keysym)
            return 0

    class ZeroCodeXlib(FakeXlib):
        def __init__(self):
            super().__init__()
            self.connection = ZeroCodeConnection(self.root)
            self.display = SimpleNamespace(Display=lambda name=None: self.connection)

    adapter, *_ = build(xlib=ZeroCodeXlib())

    result = run(adapter.execute(make_action("key", arguments={"keys": "ctrl+s"})))

    assert result["status"] == "failed"
    assert result["error"]["code"] == "UNSUPPORTED_KEY"


def test_key_rejects_bad_argument_shapes():
    adapter, xlib, *_ = build()

    for keys in (None, "", [], [1, 2], {"a": "b"}):
        result = run(adapter.execute(make_action("key", arguments={"keys": keys})))
        assert result["status"] == "failed"
        assert result["error"]["code"] == "INVALID_ARGUMENT"
    assert xlib.events == []


# --------------------------------------------------------------------------
# scroll
# --------------------------------------------------------------------------


def test_scroll_caps_steps_and_maps_wheel_buttons():
    adapter, xlib, *_ = build()

    result = run(adapter.execute(make_action("scroll", arguments={"dx": -150, "dy": 5000})))

    assert_result_shape(result)
    assert result["status"] == "succeeded"
    observation = result["observation"]
    assert observation["vertical_steps"] == x11_backend.SCROLL_MAX_STEPS == 20
    assert observation["horizontal_steps"] == 2
    assert observation["capped"] is True
    presses = [event["detail"] for event in xlib.events if event["type"] == 4]
    assert presses == [5] * 20 + [6] * 2  # dy>0 → 5(向下)，dx<0 → 6(向左)
    assert_balanced(xlib.events)

    other, other_xlib, *_ = build()
    up = run(other.execute(make_action("scroll", arguments={"dy": -1})))
    assert up["observation"]["vertical_steps"] == 1  # 不足一格也算一格
    assert [event["detail"] for event in other_xlib.events if event["type"] == 4] == [4]

    still, still_xlib, *_ = build()
    nothing = run(still.execute(make_action("scroll", arguments={})))
    assert nothing["status"] == "succeeded"
    assert nothing["observation"]["vertical_steps"] == 0
    assert still_xlib.events == []


# --------------------------------------------------------------------------
# screenshot
# --------------------------------------------------------------------------


def test_screenshot_writes_png_and_reports_sha256(tmp_path):
    target = FakeWindow(0x200, x=0, y=0, width=64, height=32, name="tool")
    root = FakeWindow(0x100, x=0, y=0, width=200, height=100, children=[target])
    adapter, xlib, _, pil = build(root=root)
    path = tmp_path / "shot.png"

    result = run(
        adapter.execute(
            make_action(
                "screenshot",
                arguments={"output_path": str(path)},
                window_id="x:0x200",
            )
        )
    )

    assert_result_shape(result)
    assert result["status"] == "succeeded"
    assert result["screenshot"] is None
    data = path.read_bytes()
    assert data
    observation = result["observation"]
    assert observation["path"] == os.path.abspath(str(path))
    assert (observation["width"], observation["height"]) == (64, 32)
    assert observation["sha256"] == hashlib.sha256(data).hexdigest()
    assert target.image_request == (0, 0, 64, 32, 2, 0xFFFFFFFF)
    assert pil.calls[-1]["bytes"] == 64 * 32 * 4
    assert pil.calls[-1]["rawmode"] == "BGRX"


def test_screenshot_default_path_uses_action_id(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    adapter, *_ = build()

    result = run(adapter.execute(make_action("screenshot")))

    assert result["status"] == "succeeded"
    expected = tmp_path / f"desktop-shot-{ACTION_ID}.png"
    assert expected.exists()
    assert result["observation"]["path"] == os.path.abspath(str(expected))


def test_screenshot_unknown_window_fails_without_writing(tmp_path):
    adapter, *_ = build()
    path = tmp_path / "missing.png"

    result = run(adapter.execute(make_action("screenshot", arguments={"output_path": str(path)}, window_id="x:0x999")))

    assert result["status"] == "failed"
    assert result["error"]["code"] == "WINDOW_NOT_FOUND"
    assert not path.exists()


def test_screenshot_with_atspi_window_id_captures_root_and_says_so(tmp_path):
    """AT-SPI frame ids are not X drawables: capture root, label it, never fake it.

    Regression for the VM202 acceptance run, where a screenshot action targeting an
    ``atspi:1/0`` frame returned WINDOW_NOT_FOUND while the plain ``/screenshot``
    route worked — the caller deserved an honest whole-screen capture instead.
    """
    adapter, *_ = build()
    path = tmp_path / "root.png"

    result = run(adapter.execute(make_action(
        "screenshot", arguments={"output_path": str(path)}, window_id="atspi:1/0")))

    assert result["status"] == "succeeded"
    observation = result["observation"]
    assert observation["captured"] == "root"
    assert observation["requested_window_id"] == "atspi:1/0"
    assert observation["sha256"] and observation["width"] > 0
    assert path.exists()


# --------------------------------------------------------------------------
# launch
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"command": ""},
        {"command": []},
        {"command": ["true", ""]},
        {"command": ["ok", 3]},
        {"command": "ls -l"},
    ],
)
def test_launch_rejects_bad_argv(arguments):
    adapter, *_ = build()

    result = run(adapter.execute(make_action("launch", arguments=arguments)))

    assert result["status"] == "failed"
    assert result["error"]["code"] == "INVALID_ARGUMENT"


def test_launch_spawns_detached_and_returns_pid(monkeypatch):
    calls = []

    class FakeProcess:
        pid = 4242

    def fake_popen(argv, **kwargs):
        calls.append((argv, kwargs))
        return FakeProcess()

    monkeypatch.setattr(
        x11_backend, "subprocess", SimpleNamespace(Popen=fake_popen, DEVNULL=-3)
    )
    adapter, *_ = build()

    result = run(adapter.execute(make_action("launch", arguments={"command": ["/bin/true", "--x"]})))

    assert_result_shape(result)
    assert result["status"] == "succeeded"
    assert result["observation"]["pid"] == 4242
    assert result["observation"]["command"] == ["/bin/true", "--x"]
    argv, kwargs = calls[0]
    assert argv == ["/bin/true", "--x"]
    assert kwargs["start_new_session"] is True


# --------------------------------------------------------------------------
# wait
# --------------------------------------------------------------------------


def test_wait_caps_at_ten_seconds(monkeypatch):
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(x11_backend, "_sleep", fake_sleep)
    adapter, *_ = build()

    result = run(adapter.execute(make_action("wait", arguments={"ms": 999999})))

    assert_result_shape(result)
    assert result["status"] == "succeeded"
    assert slept == [10.0]
    assert result["observation"]["ms"] == 10000.0
    assert result["observation"]["capped"] is True

    small = run(adapter.execute(make_action("wait", arguments={"ms": 5})))
    assert small["status"] == "succeeded"
    assert slept[-1] == 0.005
    assert small["observation"]["capped"] is False


def test_wait_requires_numeric_ms():
    adapter, *_ = build()

    for ms in (None, "soon", True):
        result = run(adapter.execute(make_action("wait", arguments={"ms": ms})))
        assert result["status"] == "failed"
        assert result["error"]["code"] == "INVALID_ARGUMENT"


# --------------------------------------------------------------------------
# 分派 / 依赖注入 / 契约形状
# --------------------------------------------------------------------------


def test_unknown_kind_is_feature_disabled_not_failed():
    adapter, *_ = build()

    with pytest.raises(DesktopError) as exc:
        run(adapter.execute(make_action("enumerate")))
    assert exc.value.code == "FEATURE_DISABLED"


def test_bad_arguments_shape_is_failed_not_raised():
    adapter, xlib, *_ = build()

    result = run(adapter.execute(make_action("click", arguments=["not", "a", "dict"])))

    assert result["status"] == "failed"
    assert result["error"]["code"] == "INVALID_ARGUMENT"
    assert xlib.events == []


def test_missing_modules_raise_feature_disabled(monkeypatch):
    def boom(name):
        raise ModuleNotFoundError(f"No module named {name!r}")

    monkeypatch.setattr(x11_backend, "_import_module", boom)

    with pytest.raises(DesktopError) as exc:
        x11_backend.build_x11_adapter()
    assert exc.value.code == "FEATURE_DISABLED"
    assert "unavailable" in exc.value.message


def test_broken_module_surface_raises_feature_disabled():
    with pytest.raises(DesktopError) as exc:
        x11_backend.build_x11_adapter(
            modules={
                "Xlib": SimpleNamespace(),  # 没有 display/ext.xtest
                "pyatspi": FakePyatspi([]),
                "PIL": FakePIL(),
            }
        )
    assert exc.value.code == "FEATURE_DISABLED"
    assert "Xlib.display.Display" in exc.value.message


def test_real_dependencies_are_not_bound_at_import_time():
    assert getattr(x11_backend, "pyatspi", None) is None
    assert getattr(x11_backend, "PIL", None) is None
    assert getattr(x11_backend, "Xlib", None) is None


def test_adapter_conforms_to_desktop_adapter_protocol():
    adapter, *_ = build()
    assert isinstance(adapter, DesktopAdapter)


def test_display_name_is_passed_to_xlib_and_connection_is_reused():
    adapter, xlib, *_ = build(display=":99")

    run(adapter.execute(make_action("key", arguments={"keys": "tab"})))
    run(adapter.execute(make_action("key", arguments={"keys": "tab"})))

    assert xlib.display_names == [":99"]  # 连接只建一次
    assert xlib.connection.syncs == 2