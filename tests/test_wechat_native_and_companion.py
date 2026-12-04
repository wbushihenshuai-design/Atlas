"""Offline unit + integration tests for the native WeChat driver and the zero-SSH companion.

Everything is mocked at the OS seam (fake `uiautomation` module, fake `osascript`/`pbcopy`
subprocess, fake AT-SPI2 accessible tree) or runs in-process via FastAPI TestClient —
no real WeChat, no network, no display server required.
"""
from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from services.hud import setup_store, wechat_driver, wechat_native
from services.hud.setup_api import create_companion_router, create_router
from services.hud.slim_plugins import SlimPluginHub
from services.hud.wechat_companion import WeChatCompanionHub
from services.hud.wechat_native import NativeWeChatDriver
from services.model.gateway import ProviderConfig

REPO = Path(__file__).resolve().parents[1]
TEXT = '晚上七点回家 "quoted" \\ $HOME `cmd`'


@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch):
    monkeypatch.setattr(wechat_native, "_sleep", lambda s: None)


# --------------------------------------------------------------------------- fake Windows UIA
class FakeCtrl:
    def __init__(self, ctype, name="", children=None, class_name=None, exists=True):
        self.ControlTypeName = ctype
        self.ClassName = class_name or ctype
        self.Name = name
        self.children = list(children or [])
        self._exists = exists
        self.clicks = 0
        self.on_click = None
        self.on_keys = None

    def GetChildren(self):
        return list(self.children)

    def Exists(self, maxSearchSeconds=0, **kw):
        return self._exists

    def SetActiveWindow(self):
        pass

    def SetFocus(self):
        pass

    def Click(self):
        self.clicks += 1
        if self.on_click:
            self.on_click(self)

    def SendKeys(self, keys):
        if self.on_keys:
            self.on_keys(keys)


class FakeAuto:
    def __init__(self, windows):
        self._windows = windows

    def WindowControl(self, searchDepth=1, ClassName=None, Name=None):
        for w in self._windows:
            if w.ClassName == ClassName and (Name is None or w.Name == Name):
                return w
        return FakeCtrl("WindowControl", "", exists=False)


def make_main_win(title="张三", bubbles=("你好",)):
    search = FakeCtrl("EditControl", "搜索")
    sessions = FakeCtrl("ListControl", "", [FakeCtrl("ListItemControl", "张三"), FakeCtrl("ListItemControl", "李四")])
    header = FakeCtrl("TextControl", title)
    msgs = FakeCtrl("ListControl", "", [FakeCtrl("ListItemControl", "", [FakeCtrl("TextControl", b)]) for b in bubbles])
    input_edit = FakeCtrl("EditControl", "")
    win = FakeCtrl("WindowControl", "微信", [search, sessions, header, msgs, input_edit],
                   class_name="WeChatMainWndForPC")
    return win, msgs, header


@pytest.fixture
def win_env(monkeypatch):
    """Windows seams: installed + running + fake uiautomation + recording clipboard."""
    clip: list[str] = []
    monkeypatch.setattr(wechat_driver, "_find_windows_install", lambda: r"C:\Program Files\Tencent\WeChat\WeChat.exe")
    monkeypatch.setattr(wechat_driver, "_process_running", lambda names: True)
    monkeypatch.setattr(wechat_native, "_win_set_clipboard", lambda text: clip.append(text) or True)
    win, msgs, header = make_main_win()
    fake = types.ModuleType("uiautomation")
    fake.WindowControl = FakeAuto([win]).WindowControl
    monkeypatch.setitem(sys.modules, "uiautomation", fake)
    return SimpleNamespace(win=win, msgs=msgs, header=header, clip=clip, fake=fake, monkeypatch=monkeypatch)


def win_driver():
    return NativeWeChatDriver(backend=wechat_native.WindowsUIADriver())


def test_windows_status_logged_in(win_env):
    result = win_driver().execute("status", {})
    assert result["ok"] is True and result["login_state"] == "logged_in"
    assert result["os"] == "windows" and result["ui_automation_ready"] is True


def test_windows_needs_qr_login_3x_and_4x(win_env):
    login = FakeCtrl("WindowControl", "微信", class_name="WeChatLoginWndForPC")
    win_env.fake.WindowControl = FakeAuto([login]).WindowControl
    result = win_driver().execute("read_messages", {"chat": "张三"})
    assert result["ok"] is False and result["code"] == "NEEDS_QR_LOGIN"
    # 4.x: Qt window showing login markers
    qt_login = FakeCtrl("WindowControl", "微信", [FakeCtrl("TextControl", "扫码登录")], class_name="Qt51514QWindowIcon")
    win_env.fake.WindowControl = FakeAuto([qt_login]).WindowControl
    assert win_driver().execute("status", {})["code"] == "NEEDS_QR_LOGIN"


def test_windows_dependency_missing_honest(monkeypatch):
    monkeypatch.setattr(wechat_driver, "_find_windows_install", lambda: r"C:\WeChat\WeChat.exe")
    monkeypatch.setattr(wechat_driver, "_process_running", lambda names: True)

    def _no_uia():
        raise ImportError("No module named 'uiautomation'")

    monkeypatch.setattr(wechat_native, "_import_uiautomation", _no_uia)
    result = win_driver().execute("send_message", {"to": "张三", "text": "hi"})
    assert result == {"ok": False, "code": "DEPENDENCY_MISSING", "message": "请先在本机执行 pip install uiautomation 后重试"}


def test_windows_not_running_and_not_installed(monkeypatch):
    monkeypatch.setattr(wechat_driver, "_process_running", lambda names: False)
    monkeypatch.setattr(wechat_driver, "_find_windows_install", lambda: "")
    assert win_driver().execute("status", {})["code"] == "NOT_INSTALLED"
    monkeypatch.setattr(wechat_driver, "_find_windows_install", lambda: r"C:\WeChat\WeChat.exe")
    assert win_driver().execute("list_chats", {})["code"] == "NOT_RUNNING"


def test_windows_list_chats_and_read_messages(win_env):
    result = win_driver().execute("sessions", {"limit": 5})
    assert result["ok"] is True and result["chats"] == ["张三", "李四"]
    result = win_driver().execute("read_chat", {"to": "张三", "limit": 10})
    assert result["ok"] is True and result["title"] == "张三" and result["messages"] == ["你好"]


def test_windows_send_g3_title_mismatch_aborts_before_send(win_env):
    win_env.header.Name = "李四"  # active chat is NOT the target
    result = win_driver().execute("send_message", {"to": "张三", "text": TEXT})
    assert result["ok"] is False and result["proof"] == "TITLE_MISMATCH"
    assert result["expected"] == "张三" and result["actual"] == "李四"
    assert win_env.clip == ["张三"]  # message text never reached the clipboard


def test_windows_send_proof_ok_with_readback(win_env):
    def on_keys(keys):
        if keys == "{Enter}" and win_env.clip and win_env.clip[-1] == TEXT:
            win_env.msgs.children.append(FakeCtrl("ListItemControl", "", [FakeCtrl("TextControl", TEXT)]))

    win_env.win.on_keys = on_keys
    result = win_driver().execute("send_message", {"to": "张三", "text": TEXT})
    assert result["ok"] is True and result["proof"] == "PROOF_OK"
    assert result["readback"] == TEXT
    assert win_env.clip == ["张三", TEXT]  # clipboard paste, never shell interpolation


def test_windows_send_weak_proof_never_auto_resends(win_env):
    enters = []
    win_env.win.on_keys = lambda keys: enters.append(keys) if keys == "{Enter}" else None
    # No echo bubble appears -> unconfirmed.
    result = win_driver().execute("send_message", {"to": "张三", "text": TEXT})
    assert result["ok"] is False and result["proof"] == "WEAK_OR_UNCONFIRMED"
    assert enters.count("{Enter}") == 2  # search-open + ONE send; never a blind resend
    assert win_env.clip == ["张三", TEXT]


def test_windows_forbidden_system_recipients_blocked(win_env):
    for name in ("weixin", "newsapp", "fmessage", "medianote", "floatbottle", "notifymessage", "gh_12345"):
        for action in ("send_message", "voice_call", "video_call"):
            result = win_driver().execute(action, {"to": name, "text": "hi"})
            assert result["ok"] is False and result["code"] == "FORBIDDEN_RECIPIENT", (name, action)
    assert win_env.clip == []


def test_windows_voice_video_call_g3_verified(win_env):
    for kind, label in (("voice_call", "语音通话"), ("video_call", "视频通话")):
        popup = FakeCtrl("TextControl", "正在呼叫 张三…")
        btn = FakeCtrl("ButtonControl", label)
        btn.on_click = lambda ctrl: win_env.win.children.append(popup)
        win_env.win.children.append(btn)
        result = win_driver().execute(kind, {"to": "张三"})
        assert result["ok"] is True and result["proof"] == "CALL_INITIATED_G3_VERIFIED"
        assert "接听" in result["note"]  # explicitly never claims answered
        win_env.win.children.remove(btn)
        win_env.win.children.remove(popup)


def test_windows_call_unconfirmed_without_popup(win_env):
    btn = FakeCtrl("ButtonControl", "语音通话")
    win_env.win.children.append(btn)
    result = win_driver().execute("voice_call", {"to": "张三"})
    assert result["ok"] is False and result["proof"] == "CALL_UNCONFIRMED"
    assert btn.clicks == 1


def test_windows_call_title_mismatch_aborts_before_click(win_env):
    win_env.header.Name = "李四"
    btn = FakeCtrl("ButtonControl", "视频通话")
    win_env.win.children.append(btn)
    result = win_driver().execute("video_call", {"to": "张三"})
    assert result["proof"] == "TITLE_MISMATCH" and btn.clicks == 0


def test_windows_add_friend_waiting_verify_proof(win_env):
    account = "test_account_1"
    net = FakeCtrl("TextControl", f"网络查找微信号：{account}")
    add_btn = FakeCtrl("ButtonControl", "添加到通讯录")
    confirm = FakeCtrl("ButtonControl", "确定")
    net.on_click = lambda ctrl: win_env.win.children.append(add_btn)
    add_btn.on_click = lambda ctrl: win_env.win.children.extend([confirm, FakeCtrl("EditControl", "")])
    confirm.on_click = lambda ctrl: win_env.win.children.append(FakeCtrl("TextControl", "等待验证"))

    def on_keys(keys):
        if keys == "{Enter}" and win_env.clip and win_env.clip[-1] == account:
            win_env.win.children.append(net)

    win_env.win.on_keys = on_keys
    result = win_driver().execute("add_friend", {"to": account, "text": "你好，我是 Atlas"})
    assert result["ok"] is True and result["proof"] == "FRIEND_REQUEST_SENT_WAITING_VERIFY"
    assert add_btn.clicks == 1 and confirm.clicks == 1


# --------------------------------------------------------------------------- fake macOS AX
def mac_nodes(title="张三", bubbles=("你好",), extra=()):
    return [
        {"role": "other", "name": "微信", "value": "", "list_id": None},
        {"role": "edit", "name": "搜索", "value": "", "list_id": None},
        {"role": "list", "name": "", "value": "", "list_id": 1},
        {"role": "listitem", "name": "张三", "value": "", "list_id": 1},
        {"role": "listitem", "name": "李四", "value": "", "list_id": 1},
        {"role": "text", "name": title, "value": "", "list_id": None},
        {"role": "list", "name": "", "value": "", "list_id": 2},
        *[{"role": "text", "name": b, "value": "", "list_id": 2} for b in bubbles],
        {"role": "edit", "name": "", "value": "", "list_id": None},
        *extra,
    ]


@pytest.fixture
def mac_env(monkeypatch):
    state = {"nodes": mac_nodes(), "denied": False}
    clip: list[str] = []
    pressed: list[str] = []
    monkeypatch.setattr(wechat_driver, "_find_macos_install", lambda: "/Applications/WeChat.app")
    monkeypatch.setattr(wechat_driver, "_process_running", lambda names: True)

    def fake_run(cmd, **kw):
        if cmd[0] == "pbcopy":
            clip.append(kw["input"].decode("utf-8"))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        script = kw.get("input", "")
        env = kw.get("env", {})
        if state["denied"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="execution error: not allowed assistive access. (-1719)")
        if "ATLAS_WX_DEPTH" in script:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"nodes": state["nodes"]}), stderr="")
        if "AXTextArea" in script:
            return subprocess.CompletedProcess(cmd, 0, stdout="FOCUSED", stderr="")
        if "AXPress" in script:
            target = env.get("ATLAS_WX_TARGET", "")
            pressed.append(target)
            if state.get("on_press"):
                state["on_press"](target)
            return subprocess.CompletedProcess(cmd, 0, stdout="PRESSED", stderr="")
        if "key code 36" in script and state.get("on_enter"):
            state["on_enter"]()
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(wechat_native, "_subprocess_run", fake_run)
    return SimpleNamespace(state=state, clip=clip, pressed=pressed, monkeypatch=monkeypatch)


def mac_driver():
    return NativeWeChatDriver(backend=wechat_native.MacOSAXDriver())


def test_macos_status_and_list_and_read(mac_env):
    assert mac_driver().execute("status", {})["login_state"] == "logged_in"
    assert mac_driver().execute("list_chats", {"limit": 5})["chats"] == ["张三", "李四"]
    read = mac_driver().execute("chat_history", {"to": "张三"})
    assert read["ok"] is True and read["messages"] == ["你好"]


def test_macos_accessibility_denied_is_honest(mac_env):
    mac_env.state["denied"] = True
    for action, args in (("status", {}), ("send_message", {"to": "张三", "text": "hi"}), ("list_chats", {})):
        result = mac_driver().execute(action, args)
        assert result["ok"] is False and result["code"] == "ACCESSIBILITY_DENIED"
        assert result["message"] == "请在 macOS「系统设置 → 隐私与安全性 → 辅助功能」中勾选当前终端/Python 后重试"


def test_macos_needs_qr_login(mac_env):
    mac_env.state["nodes"] = mac_nodes(extra=[{"role": "text", "name": "扫码登录", "value": "", "list_id": None}])
    assert mac_driver().execute("read_messages", {"chat": "张三"})["code"] == "NEEDS_QR_LOGIN"


def test_macos_send_g3_mismatch_and_proof_ok_and_weak(mac_env):
    # mismatch aborts before paste
    mac_env.state["nodes"] = mac_nodes(title="李四")
    result = mac_driver().execute("send_message", {"to": "张三", "text": TEXT})
    assert result["proof"] == "TITLE_MISMATCH" and mac_env.clip == ["张三"]
    # confirmed readback
    mac_env.state["nodes"] = mac_nodes()

    def on_enter():
        if mac_env.clip and mac_env.clip[-1] == TEXT:
            mac_env.state["nodes"].append({"role": "text", "name": TEXT, "value": "", "list_id": 2})

    mac_env.state["on_enter"] = on_enter
    result = mac_driver().execute("send_message", {"to": "张三", "text": TEXT})
    assert result["ok"] is True and result["proof"] == "PROOF_OK"
    assert mac_env.clip == ["张三", "张三", TEXT]  # search paste twice (two attempts), message once
    # weak proof: fresh nodes without echo, never auto-resend
    mac_env.state["nodes"] = mac_nodes()
    mac_env.state["on_enter"] = None
    result = mac_driver().execute("send_message", {"to": "张三", "text": "另一条消息"})
    assert result["ok"] is False and result["proof"] == "WEAK_OR_UNCONFIRMED"
    assert mac_env.clip.count("另一条消息") == 1


def test_macos_call_initiated_g3_verified(mac_env):
    mac_env.state["nodes"] = mac_nodes(extra=[{"role": "button", "name": "语音通话", "value": "", "list_id": None}])

    def on_press(target):
        if target == "语音通话":
            mac_env.state["nodes"].append({"role": "text", "name": "正在呼叫…", "value": "", "list_id": None})

    mac_env.state["on_press"] = on_press
    result = mac_driver().execute("voice_call", {"to": "张三"})
    assert result["ok"] is True and result["proof"] == "CALL_INITIATED_G3_VERIFIED"
    assert mac_env.pressed == ["语音通话"]


def test_macos_text_never_interpolated_into_script(mac_env):
    captured = []
    real_run = wechat_native._subprocess_run

    def spy(cmd, **kw):
        if cmd[0] == "/usr/bin/osascript":
            captured.append(kw.get("input", ""))
        return real_run(cmd, **kw)

    mac_env.monkeypatch.setattr(wechat_native, "_subprocess_run", spy)
    mac_env.state["on_enter"] = lambda: mac_env.state["nodes"].append(
        {"role": "text", "name": TEXT, "value": "", "list_id": 2}) if mac_env.clip and mac_env.clip[-1] == TEXT else None
    mac_driver().execute("send_message", {"to": "张三", "text": TEXT})
    assert captured and all(TEXT not in script for script in captured)
    assert TEXT in mac_env.clip  # traveled via pbcopy stdin only


# --------------------------------------------------------------------------- fake Linux AT-SPI2
class FakeAcc:
    def __init__(self, role, name, children=(), text=""):
        self.role, self.name, self.text = role, name, text
        self.children = list(children)
        self.actions_done: list[int] = []

    def get_role_name(self):
        return self.role

    def get_name(self):
        return self.name

    def get_child_count(self):
        return len(self.children)

    def get_child_at_index(self, i):
        return self.children[i]

    def get_text_iface(self):
        if not self.text:
            raise AttributeError("no text interface")
        return SimpleNamespace(get_character_count=lambda: len(self.text),
                               get_text=lambda a, b: self.text[a:b])

    def get_action_iface(self):
        acc = self

        class _Action:
            def get_n_actions(self):
                return 1

            def do_action(self, i):
                acc.actions_done.append(i)

        return _Action()


@pytest.fixture
def linux_env(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(wechat_driver, "_find_linux_install", lambda: "/usr/bin/wechat")
    monkeypatch.setattr(wechat_driver, "_process_running", lambda names: True)
    header = FakeAcc("text", "张三")
    sessions = FakeAcc("list", "", [FakeAcc("list item", "张三"), FakeAcc("list item", "李四")])
    messages = FakeAcc("list", "", [FakeAcc("text", "", text="你好")])
    frame = FakeAcc("frame", "微信", [sessions, header, messages])
    app = FakeAcc("application", "wechat", [frame])
    desktop = FakeAcc("desktop", "", [app])
    fake_atspi = SimpleNamespace(get_desktop=lambda i: desktop)
    monkeypatch.setattr(wechat_native.LinuxATSPI2Driver, "_load_atspi", lambda self: fake_atspi)
    return SimpleNamespace(app=app, sessions=sessions, header=header, monkeypatch=monkeypatch)


def linux_driver():
    return NativeWeChatDriver(backend=wechat_native.LinuxATSPI2Driver())


def test_linux_headless_server_is_honest(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    result = linux_driver().execute("status", {})
    assert result["ok"] is False and result["code"] == "HEADLESS_SERVER"
    assert linux_driver().execute("send_message", {"to": "张三", "text": "hi"})["code"] == "HEADLESS_SERVER"


def test_linux_list_and_read_via_atspi(linux_env):
    assert linux_driver().execute("list_chats", {})["chats"] == ["张三", "李四"]
    read = linux_driver().execute("read_messages", {"chat": "张三"})
    assert read["ok"] is True and read["messages"] == ["你好"]
    assert linux_env.sessions.children[0].actions_done == [0]  # selected via AT-SPI action


def test_linux_write_actions_honest_helper_fallback(linux_env):
    for action, args in (("send_message", {"to": "张三", "text": "hi"}),
                         ("add_friend", {"account": "test_account"}),
                         ("voice_call", {"to": "张三"}), ("video_call", {"to": "张三"})):
        result = linux_driver().execute(action, args)
        assert result["ok"] is False and result["code"] == "HELPER_MISSING"


def test_linux_atspi_missing_dependency(linux_env):
    linux_env.monkeypatch.setattr(wechat_native.LinuxATSPI2Driver, "_load_atspi", lambda self: None)
    assert linux_driver().execute("list_chats", {})["code"] == "DEPENDENCY_MISSING"


# --------------------------------------------------------------------------- facade contracts
class RecordingBackend:
    def __init__(self):
        self.calls = []

    def status(self):
        self.calls.append(("status",))
        return {"ok": True}

    def launch(self):
        self.calls.append(("launch",))
        return {"ok": True, "launched": True}

    def list_chats(self, limit):
        self.calls.append(("list_chats", limit))
        return {"ok": True, "chats": []}

    def read_messages(self, chat, limit):
        self.calls.append(("read_messages", chat, limit))
        return {"ok": True, "chat": chat, "messages": []}

    def send_message(self, to, text):
        self.calls.append(("send_message", to, text))
        return {"ok": True, "proof": "PROOF_OK"}

    def add_friend(self, account, greeting):
        self.calls.append(("add_friend", account, greeting))
        return {"ok": True}

    def voice_call(self, to):
        self.calls.append(("voice_call", to))
        return {"ok": True}

    def video_call(self, to):
        self.calls.append(("video_call", to))
        return {"ok": True}


def test_facade_maps_every_legacy_action_name():
    backend = RecordingBackend()
    driver = NativeWeChatDriver(backend=backend)
    assert driver.execute("recent_chats", {"limit": 7})["ok"] is True
    assert backend.calls[-1] == ("list_chats", 7)
    assert driver.execute("sessions", {})["ok"] is True
    assert driver.execute("chat_history", {"to": "张三"})["ok"] is True
    assert backend.calls[-1] == ("read_messages", "张三", 20)
    assert driver.execute("read_chat", {"to": "张三"})["ok"] is True
    dry = driver.execute("call_dry_run", {"to": "张三"})
    assert dry["dry_run"] is True and backend.calls[-1] == ("read_messages", "张三", 1)
    assert driver.execute("add_friend", {"to": "test_account", "text": "你好"})["ok"] is True
    assert backend.calls[-1] == ("add_friend", "test_account", "你好")
    assert driver.execute("launch", {})["launched"] is True


def test_facade_unsupported_db_actions_are_honest():
    backend = RecordingBackend()
    driver = NativeWeChatDriver(backend=backend)
    for action in ("recent_messages", "find_messages", "contacts"):
        result = driver.execute(action, {})
        assert result["ok"] is False and result["code"] == "UNSUPPORTED_NATIVE"
    assert backend.calls == []
    assert driver.execute("rm_rf", {})["code"] == "UNKNOWN_ACTION"


def test_facade_single_operation_lock():
    driver = NativeWeChatDriver(backend=RecordingBackend())
    with wechat_native._UI_LOCK:
        result = driver.execute("status", {})
    assert result["ok"] is False and result["code"] == "UI_LOCK_BUSY"
    assert driver.execute("status", {})["ok"] is True  # released afterwards


def test_detect_reports_native_driver_ready(monkeypatch):
    monkeypatch.setattr(wechat_driver, "_os_name", lambda: "windows")
    monkeypatch.setattr(wechat_driver, "_has_desktop", lambda: True)
    monkeypatch.setattr(wechat_driver, "_find_windows_install", lambda: r"C:\WeChat\WeChat.exe")
    monkeypatch.setattr(wechat_driver, "_process_running", lambda names: True)
    monkeypatch.setattr(wechat_driver, "_ui_automation_ready", lambda os_name: True)
    env = wechat_driver.detect_wechat_environment()
    assert env["native_driver_ready"] is True
    monkeypatch.setattr(wechat_driver, "_ui_automation_ready", lambda os_name: False)
    assert wechat_driver.detect_wechat_environment()["native_driver_ready"] is False


# --------------------------------------------------------------------------- companion hub E2E
class Core:
    def __init__(self, plugins):
        self.tools = SimpleNamespace(plugins=plugins)

    def provider_config(self):
        return ProviderConfig("custom", "https://example.test/v1", "example", "")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_SETUP_FILE", str(tmp_path / "setup.json"))
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setenv("ATLAS_WECHAT_ENABLED", "auto")
    hub = WeChatCompanionHub()
    plugins = SlimPluginHub(
        wxread_bin=str(tmp_path / "no_wxread"), wxsend_script=str(tmp_path / "no_send.sh"),
        wxsend_to_bin=str(tmp_path / "no_send_to"), wechat_remote_url="", wechat_remote_token="",
        companion_hub=hub,
    )
    bridge = SimpleNamespace(slim_core=Core(plugins), wechat_companion=hub,
                             voiceprint=SimpleNamespace(status_dict=lambda: {"enrolled": False}))
    app = FastAPI()
    app.include_router(create_router(bridge))
    app.include_router(create_companion_router(bridge))

    @app.websocket("/ws/wechat-companion")
    async def companion_ws(websocket: WebSocket):
        await hub.handle_ws(websocket)

    with TestClient(app) as client:
        yield SimpleNamespace(client=client, hub=hub, plugins=plugins, bridge=bridge, tmp_path=tmp_path)


def _pair(env, os_name="Windows", hostname="DESKTOP-TEST"):
    code = env.client.post("/api/atlas/setup/wechat/pair-code", json={}).json()
    assert code["ok"] is True and re.fullmatch(r"ATLS-[A-Z0-9]{4}-[A-Z0-9]{4}", code["code"])
    assert code["expires_in"] == 600 and code["code"] in code["command"]
    assert code["download_url"] == "/api/atlas/setup/wechat/companion.py"
    paired = env.client.post("/api/atlas/wechat-companion/pair",
                             json={"code": code["code"], "os": os_name, "hostname": hostname})
    assert paired.status_code == 200 and paired.json()["ok"] is True
    return code, paired.json()["token"]


HELLO = {"type": "hello", "os": "Windows", "hostname": "DESKTOP-TEST", "installed": True,
         "running": True, "login_state": "logged_in", "ui_automation_ready": True, "message": "已登录"}


def test_pair_code_single_use_and_hash_only_storage(env):
    code, token = _pair(env)
    replay = env.client.post("/api/atlas/wechat-companion/pair", json={"code": code["code"]})
    assert replay.status_code == 401 and replay.json()["code"] == "INVALID_CODE"
    stored = setup_store.read()["wechat_companion"]
    assert token not in json.dumps(stored)  # plaintext token never persisted server-side
    assert re.fullmatch(r"[0-9a-f]{64}", stored["token_hash"])
    assert stored["os"] == "Windows" and stored["hostname"] == "DESKTOP-TEST" and stored["paired_at"]
    status = env.hub.status_dict()
    assert status["paired"] is True and status["connected"] is False
    assert "token_hash" not in status and "token" not in status
    assert env.hub.verify_token(token) is True and env.hub.verify_token("wrong") is False


def test_pair_exchange_rate_limited(env):
    for _ in range(10):
        assert env.client.post("/api/atlas/wechat-companion/pair", json={"code": "ATLS-AAAA-AAAA"}).status_code == 401
    limited = env.client.post("/api/atlas/wechat-companion/pair", json={"code": "ATLS-AAAA-AAAA"})
    assert limited.status_code == 429 and limited.json()["code"] == "RATE_LIMITED"


def test_pair_code_cap_and_expiry(env):
    codes = [env.hub.create_pair_code()["code"] for _ in range(6)]
    assert env.hub.exchange_pair_code(codes[0], {})["ok"] is False  # oldest evicted
    assert env.hub.exchange_pair_code(codes[-1], {})["ok"] is True
    expired = env.hub.create_pair_code(ttl_sec=30)
    env.hub._codes[expired["code"]] = 0.0  # force expiry
    assert env.hub.exchange_pair_code(expired["code"], {})["code"] == "INVALID_CODE"


def test_ws_invalid_token_closes_4401(env):
    _pair(env)
    with env.client.websocket_connect("/ws/wechat-companion",
                                      headers={"Authorization": "Bearer invalid-token"}) as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 4401
    assert env.hub.is_connected is False


def test_ws_missing_header_closes_4401(env):
    _pair(env)
    with env.client.websocket_connect("/ws/wechat-companion") as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 4401


def test_full_companion_dispatch_and_status_and_revoke(env):
    _, token = _pair(env)
    assert env.plugins.wechat_available() is False  # headless host, nothing connected yet
    with env.client.websocket_connect("/ws/wechat-companion",
                                      headers={"Authorization": f"Bearer {token}"}) as ws:
        ws.send_json(HELLO)
        assert env.plugins.wechat_available() is True  # companion online exposes wechat_ops
        detected = env.client.get("/api/atlas/setup/wechat/detect").json()
        assert detected["companion"]["connected"] is True
        assert detected["companion"]["login_state"] == "logged_in"
        assert "native_driver_ready" in detected

        # SlimPluginHub.execute routes wechat_ops through the companion WS.
        fut = env.client.portal.start_task_soon(env.plugins.execute, "wechat_ops", {"action": "sessions", "limit": 5})
        exec_msg = ws.receive_json()
        assert exec_msg["type"] == "exec" and exec_msg["action"] == "sessions"
        ws.send_json({"type": "result", "req_id": exec_msg["req_id"],
                      "output": json.dumps({"ok": True, "chats": ["张三"]}, ensure_ascii=False)})
        out = json.loads(fut.result(timeout=10))
        assert out["ok"] is True and out["chats"] == ["张三"]

        # Revoke: active WS closes 4403, token invalidated, dispatch fails honestly.
        revoked = env.client.post("/api/atlas/setup/wechat/companion/revoke", json={})
        assert revoked.status_code == 200 and revoked.json()["ok"] is True
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 4403
    assert env.hub.verify_token(token) is False
    assert env.hub.status_dict()["paired"] is False
    offline = json.loads(asyncio.run(env.hub.execute("sessions", {})))
    assert offline["ok"] is False and offline["code"] == "COMPANION_DISCONNECTED"


def test_write_policy_still_enforced_with_companion_connected(env):
    _, token = _pair(env)
    with env.client.websocket_connect("/ws/wechat-companion",
                                      headers={"Authorization": f"Bearer {token}"}) as ws:
        ws.send_json(HELLO)
        write = {"action": "send_message", "to": "张三", "text": "hi"}
        from services.hud import setup_store
        # Explicitly revoke grants -> hard block even though the companion is online.
        setup_store.update({"wechat_permissions": {"read": False, "send": False, "add_friend": False, "call": False}, "wechat_risk_accepted": False})
        assert env.plugins.check_policy("wechat_ops", write)[0] == "block"
        assert env.client.post("/api/atlas/setup/wechat", json={"send": True}).status_code == 400
        assert env.client.post("/api/atlas/setup/wechat", json={"send": True, "risk_accepted": True}).status_code == 200
        # Default interactive policy allows granted writes; non-interactive background requires ask/policy.
        assert env.plugins.check_policy("wechat_ops", write, interactive_hud=True)[0] == "allow"
        assert env.plugins.check_policy("wechat_ops", write, interactive_hud=False)[0] == "ask"
        assert env.plugins.check_policy("wechat_ops", {"action": "sessions"})[0] == "block"  # read explicitly False
        env.client.post("/api/atlas/setup/wechat", json={"read": True, "risk_accepted": True})
        assert env.plugins.check_policy("wechat_ops", {"action": "sessions"})[0] == "allow"
        # Forbidden recipient stays blocked at the plugin layer too.
        assert env.plugins.check_policy("wechat_ops", write | {"to": "weixin"})[0] == "block"


def test_companion_timeout_is_honest(env):
    _, token = _pair(env)
    with env.client.websocket_connect("/ws/wechat-companion",
                                      headers={"Authorization": f"Bearer {token}"}) as ws:
        ws.send_json(HELLO)
        fut = env.client.portal.start_task_soon(env.hub.execute, "list_chats", {}, 0.3)
        exec_msg = ws.receive_json()
        assert exec_msg["type"] == "exec"  # deliberately never answered
        out = json.loads(fut.result(timeout=10))
        assert out["ok"] is False and out["code"] == "COMPANION_TIMEOUT"
        assert env.hub._pending == {}


def test_companion_replaced_by_new_socket(env):
    _, token = _pair(env)
    headers = {"Authorization": f"Bearer {token}"}
    with env.client.websocket_connect("/ws/wechat-companion", headers=headers) as ws1:
        ws1.send_json(HELLO)
        with env.client.websocket_connect("/ws/wechat-companion", headers=headers) as ws2:
            ws2.send_json(HELLO)
            with pytest.raises(WebSocketDisconnect) as exc:
                ws1.receive_json()
            assert exc.value.code == 4409
            assert env.hub.is_connected is True


def test_companion_launch_route(env):
    # Disconnected -> honest error, no dispatch.
    offline = env.client.post("/api/atlas/setup/wechat/companion/launch", json={}).json()
    assert offline["ok"] is False and offline["code"] == "COMPANION_DISCONNECTED"
    _, token = _pair(env)
    with env.client.websocket_connect("/ws/wechat-companion",
                                      headers={"Authorization": f"Bearer {token}"}) as ws:
        ws.send_json(HELLO)
        results = []
        # The HTTP route awaits the companion answer, so drive it from a worker thread
        # while this thread plays the companion side of the WebSocket.
        worker = threading.Thread(target=lambda: results.append(
            env.client.post("/api/atlas/setup/wechat/companion/launch", json={})))
        worker.start()
        exec_msg = ws.receive_json()
        assert exec_msg["action"] == "launch"
        ws.send_json({"type": "result", "req_id": exec_msg["req_id"],
                      "output": json.dumps({"ok": True, "launched": True, "message": "已拉起官方微信窗口"}, ensure_ascii=False)})
        worker.join(timeout=10)
        assert results and results[0].status_code == 200
        assert results[0].json()["launched"] is True


def test_connection_mode_companion_accepted(env):
    assert env.client.post("/api/atlas/setup/wechat/connection", json={"mode": "companion"}).status_code == 200
    assert setup_store.read()["wechat_connection"]["mode"] == "companion"
    assert env.client.post("/api/atlas/setup/wechat/connection", json={"mode": "bogus"}).status_code == 422
    # Explicit companion mode with no connection -> honest structured error.
    out = json.loads(asyncio.run(env.plugins.execute("wechat_ops", {"action": "sessions"})))
    assert out["ok"] is False and out["code"] == "COMPANION_DISCONNECTED"


def test_companion_script_download_is_valid_python(env):
    resp = env.client.get("/api/atlas/setup/wechat/companion.py")
    assert resp.status_code == 200
    assert 'attachment; filename="atlas_wechat_companion.py"' in resp.headers["content-disposition"]
    ast.parse(resp.text)  # downloadable single file must be valid Python


def test_companion_script_status_runs_cleanly(tmp_path):
    env = dict(os.environ)
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    env["ATLAS_SETUP_FILE"] = str(tmp_path / "setup.json")
    proc = subprocess.run([sys.executable, str(REPO / "scripts" / "atlas_wechat_companion.py"), "--status"],
                          capture_output=True, text=True, timeout=60, cwd=str(REPO), env=env)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert "os" in payload and "login_state" in payload


def test_embedded_fallback_driver_contracts():
    sys.path.insert(0, str(REPO / "scripts"))
    try:
        import importlib
        companion = importlib.import_module("atlas_wechat_companion")
    finally:
        sys.path.pop(0)
    driver = companion._EmbeddedDriver()
    assert driver.execute("bogus", {})["code"] == "UNKNOWN_ACTION"
    assert driver.execute("contacts", {})["code"] == "UNSUPPORTED_NATIVE"
    assert driver.execute("send_message", {"to": "weixin", "text": "x"})["code"] == "FORBIDDEN_RECIPIENT"
    with driver._lock:
        assert driver.execute("status", {})["code"] == "UI_LOCK_BUSY"


# --------------------------------------------------------------------------- workbench gates
@pytest.fixture
def make_workbench(tmp_path, monkeypatch):
    from deploy.compose import serve_workbench as module
    from services.hud import schedule_weather

    dist = tmp_path / "web-dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>workbench</title>", encoding="utf-8")
    monkeypatch.setattr(module, "TOKEN", "companion-gate-test-token")
    monkeypatch.setattr(module, "DIST", dist)
    monkeypatch.delenv("ATLAS_WORKBENCH_TRUST_SUBNETS", raising=False)
    monkeypatch.delenv("ATLAS_WECHAT_REQUIRE_HUD", raising=False)
    monkeypatch.delenv("ATLAS_WECHAT_GATE_ENABLED", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setenv("ATLAS_SLIM_MODE", "1")
    monkeypatch.setenv("ATLAS_SETUP_FILE", str(tmp_path / "setup.json"))
    monkeypatch.setenv("ATLAS_WECHAT_ACTIVATION_FILE", str(tmp_path / "activation.json"))
    monkeypatch.setenv("ATLAS_HOLO_CACHE_DIR", str(tmp_path / "holo-cache"))
    monkeypatch.setenv("ATLAS_DATA_SERVICES_ROOT", str(tmp_path / "data-services"))

    async def _no_weather():
        return None

    monkeypatch.setattr(schedule_weather, "fetch_live_weather", _no_weather)
    clients = []

    def _make(gated=False):
        if gated:
            monkeypatch.setenv("ATLAS_WECHAT_GATE_ENABLED", "1")
            monkeypatch.setenv("ATLAS_WECHAT_REQUIRE_HUD", "1")
        client = TestClient(module.create_app(), raise_server_exceptions=False)
        client.__enter__()
        clients.append(client)
        return client

    yield _make
    for client in clients:
        client.__exit__(None, None, None)


def _basic_auth():
    import base64
    raw = base64.b64encode(b"jarvis:companion-gate-test-token").decode("ascii")
    return {"Authorization": f"Basic {raw}"}


def test_workbench_gates_pass_companion_paths(make_workbench):
    client = make_workbench()
    hub = client.app.state.hud_bridge.wechat_companion
    code = hub.create_pair_code()["code"]
    # No Basic session / cookie at all: the pair exchange authenticates via the one-time code.
    resp = client.post("/api/atlas/wechat-companion/pair", json={"code": code, "os": "Windows", "hostname": "PC"})
    assert resp.status_code == 200 and resp.json()["ok"] is True
    token = resp.json()["token"]
    # The companion WS passes BasicAuthGate and authenticates itself with the Bearer token.
    with client.websocket_connect("/ws/wechat-companion", headers={"Authorization": f"Bearer {token}"}) as ws:
        ws.send_json(HELLO)
        detected = client.get("/api/atlas/setup/wechat/detect", headers=_basic_auth()).json()
        assert detected["companion"]["connected"] is True
    # Invalid token still fail-closes 4401 inside handle_ws (gate let the handshake through).
    with client.websocket_connect("/ws/wechat-companion", headers={"Authorization": "Bearer nope"}) as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 4401


def test_wechat_activation_gate_leaves_companion_paths_untouched(make_workbench):
    client = make_workbench(gated=True)
    # HUD API is activation-gated...
    assert client.get("/api/hud/stream", headers=_basic_auth()).status_code == 403
    hub = client.app.state.hud_bridge.wechat_companion
    code = hub.create_pair_code()["code"]
    # ...but companion pairing + WS keep working so the user can pair without activation.
    resp = client.post("/api/atlas/wechat-companion/pair", json={"code": code})
    assert resp.status_code == 200 and resp.json()["ok"] is True
    with client.websocket_connect("/ws/wechat-companion",
                                  headers={"Authorization": f"Bearer {resp.json()['token']}"}) as ws:
        ws.send_json(HELLO)
        assert hub.is_connected is True