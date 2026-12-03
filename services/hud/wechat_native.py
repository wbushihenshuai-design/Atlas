"""Unified cross-platform NATIVE WeChat takeover driver — official client ONLY.

Safety contract (NEVER violated):
* Zero memory injection, zero DLL patching, zero database cracking. Everything goes
  through OS-native accessibility APIs: Windows UI Automation (`uiautomation`),
  macOS Accessibility (`osascript` + System Events), Linux AT-SPI2 (`gi.Atspi`).
* Forbidden system recipients are hard-blocked; a single module-level
  `threading.Lock` guarantees two commands never race on the WeChat window.
* Honest login check BEFORE every read/write: NOT_INSTALLED / NOT_RUNNING /
  HEADLESS_SERVER / ACCESSIBILITY_DENIED / NEEDS_QR_LOGIN return structured
  `{"ok": False, "code": ..., "message": ...}` immediately — never a fake success.
* G3: `send_message` / `voice_call` / `video_call` verify the active chat header
  title matches `to` (exact / stripped) BEFORE pressing Send or Call; a mismatch
  aborts with `proof="TITLE_MISMATCH"`.
* G5: message text is NEVER shell-interpolated — it travels via the clipboard
  (Win32 `SetClipboardData(CF_UNICODETEXT)` / `pbcopy` stdin). After Enter, the
  latest visible bubble is read back: `PROOF_OK` only on confirmed readback,
  otherwise `WEAK_OR_UNCONFIRMED` and NEVER an automatic resend.
* Calls only ever report `CALL_INITIATED_G3_VERIFIED` (ringing), never "answered".

All three backends normalize their accessibility tree into the same node shape
`{role, name, value, list_id}` so the G3 title / G5 readback heuristics are shared:
`list_id` is None outside list containers, otherwise the index of the enclosing
list/table (session list = first, message list = last).
"""
from __future__ import annotations

import os
import platform
import re
import subprocess
import threading
import time
from typing import Any

from services.hud import wechat_driver

FORBIDDEN_RECIPIENTS = frozenset({
    "weixin", "newsapp", "fmessage", "medianote", "floatbottle", "notifymessage",
})

NATIVE_ACTIONS = frozenset({
    "status", "launch", "list_chats", "read_messages",
    "send_message", "add_friend", "voice_call", "video_call",
})

# Existing `wechat_ops` action names (slim_plugins.py) mapped onto the native set.
ACTION_ALIASES = {
    "recent_chats": "list_chats",
    "sessions": "list_chats",
    "chat_history": "read_messages",
    "read_chat": "read_messages",
    "call_dry_run": "read_messages",  # read-only: open chat + G3 title check, never dials
}

# DB-backed legacy actions cannot be honored without cracking the message store —
# the native driver answers honestly instead of pretending.
UNSUPPORTED_NATIVE = {
    "recent_messages": "原生辅助功能模式不读取消息数据库（零破解）。请用 sessions 列会话、read_chat 读指定会话。",
    "find_messages": "原生辅助功能模式不做数据库全文检索（零破解）。请用 read_chat 读取指定会话后人工查找。",
    "contacts": "原生辅助功能模式不读取通讯录数据库（零破解）。请用 sessions 列会话，或 add_friend 按微信号直接添加。",
}

# Single-operation lock: two commands must never race on the same WeChat window.
_UI_LOCK = threading.Lock()

_CHROME_NAMES = frozenset({
    "搜索", "微信", "WeChat", "Weixin", "聊天信息", "消息", "发送", "粘贴", "表情",
    "截图", "文件", "语音输入文字", "朋友圈", "收藏", "视频号", "小程序面板", "手机",
    "设置", "更多", "登录", "扫码登录", "进入微信", "切换账号", "搜一搜", "关闭",
    "清空", "添加朋友", "通讯录管理", "语音输入文字(按住Ctrl+Super)",
})
_LOGIN_MARKERS = ("扫码登录", "进入微信", "登录微信", "二维码登录", "扫一扫登录")
_CALL_MARKERS = ("正在呼叫", "等待接听", "呼叫中", "通话时长", "对方已取消", "邀请你语音通话", "邀请你视频通话")
_DENIED_MARKERS = ("-1719", "-25211", "not allowed assistive access")

_MAC_AX_DENIED_MSG = "请在 macOS「系统设置 → 隐私与安全性 → 辅助功能」中勾选当前终端/Python 后重试"
_WIN_DEP_MSG = "请先在本机执行 pip install uiautomation 后重试"


def _err(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message, **extra}


def _sleep(seconds: float) -> None:
    """Test seam: monkeypatch to no-op for fast offline tests."""
    time.sleep(seconds)


def _subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """Test seam for osascript / pbcopy (never used with shell=True)."""
    return subprocess.run(cmd, **kwargs)


def _import_uiautomation() -> Any:
    import uiautomation  # lazy: Linux/macOS must never fail on import
    return uiautomation


def _os_name() -> str:
    return {"Windows": "windows", "Darwin": "macos"}.get(platform.system(), "linux")


def _has_desktop() -> bool:
    if _os_name() != "linux":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def native_local_available() -> bool:
    """Cheap availability probe (no UI calls): desktop OS + official client installed."""
    if not _has_desktop():
        return False
    os_name = _os_name()
    if os_name == "windows":
        return bool(wechat_driver._find_windows_install())
    if os_name == "macos":
        return bool(wechat_driver._find_macos_install())
    return bool(wechat_driver._find_linux_install())


def _title_matches(title: str, to: str) -> bool:
    """G3: exact or stripped match (group member-count suffix tolerated)."""
    t = (title or "").strip()
    target = (to or "").strip()
    if not t or not target:
        return False
    if t == target or t.casefold() == target.casefold():
        return True
    return re.sub(r"[（(]\d+[)）]$", "", t).strip().casefold() == target.casefold()


def _norm_text(text: str) -> str:
    return " ".join((text or "").split())


# --------------------------------------------------------------------------- shared node heuristics
def _chats_from_nodes(nodes: list[dict], limit: int) -> list[str]:
    list_ids = [n["list_id"] for n in nodes if n["list_id"] is not None]
    if not list_ids:
        return []
    first = min(list_ids)
    names: list[str] = []
    for n in nodes:
        if n["list_id"] == first and n["role"] in ("listitem", "text"):
            name = (n["name"] or n["value"] or "").strip()
            if name and name not in _CHROME_NAMES and name not in names:
                names.append(name)
    return names[:limit]


def _title_from_nodes(nodes: list[dict]) -> str:
    """Chat header title = first non-chrome text node OUTSIDE any list container."""
    for n in nodes:
        if n["role"] == "text" and n["list_id"] is None:
            name = (n["name"] or n["value"] or "").strip()
            if name and name not in _CHROME_NAMES:
                return name
    return ""


def _messages_from_nodes(nodes: list[dict], limit: int) -> list[str]:
    list_ids = [n["list_id"] for n in nodes if n["list_id"] is not None]
    if not list_ids:
        return []
    last = max(list_ids)
    texts: list[str] = []
    for n in nodes:
        if n["list_id"] == last and n["role"] in ("text", "listitem"):
            val = (n["value"] or n["name"] or "").strip()
            if val and val not in _CHROME_NAMES:
                texts.append(val)
    return texts[-limit:]


def _login_visible(nodes: list[dict]) -> bool:
    joined = " ".join((n["name"] or "") + " " + (n["value"] or "") for n in nodes)
    return any(marker in joined for marker in _LOGIN_MARKERS)


def _call_popup_visible(nodes: list[dict]) -> bool:
    joined = " ".join((n["name"] or "") + " " + (n["value"] or "") for n in nodes)
    return any(marker in joined for marker in _CALL_MARKERS)


def _find_node(nodes: list[dict], role: str, names: tuple[str, ...]) -> int:
    for i, n in enumerate(nodes):
        if n["role"] == role and (n["name"] or "").strip() in names:
            return i
    return -1


def _contains_node(nodes: list[dict], needles: tuple[str, ...]) -> bool:
    joined = " ".join((n["name"] or "") + " " + (n["value"] or "") for n in nodes)
    return any(needle in joined for needle in needles)


# --------------------------------------------------------------------------- Windows UI Automation
def _win_set_clipboard(text: str) -> bool:
    """UTF-16-safe Win32 clipboard write via ctypes — zero shell escaping issues."""
    import ctypes

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    data = text.encode("utf-16-le") + b"\x00\x00"
    if not user32.OpenClipboard(None):
        return False
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            return False
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            kernel32.GlobalFree(handle)
            return False
        ctypes.memmove(pointer, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            kernel32.GlobalFree(handle)
            return False
        return True
    finally:
        user32.CloseClipboard()


class WindowsUIADriver:
    """WeChat 3.x (WeChatMainWndForPC) + 4.x (Qt51514QWindowIcon / 微信 / WeChat)."""

    os_name = "windows"

    # -- window discovery ----------------------------------------------------
    def _find_main_window(self, auto: Any) -> Any:
        win = auto.WindowControl(searchDepth=1, ClassName="WeChatMainWndForPC")
        if win.Exists(maxSearchSeconds=0.4):
            return win
        for title in ("微信", "WeChat", "Weixin"):
            win = auto.WindowControl(searchDepth=1, ClassName="Qt51514QWindowIcon", Name=title)
            if win.Exists(maxSearchSeconds=0.4):
                return win
        return None

    def _find_login_window(self, auto: Any) -> Any:
        win = auto.WindowControl(searchDepth=1, ClassName="WeChatLoginWndForPC")
        if win.Exists(maxSearchSeconds=0.3):
            return win
        win = auto.WindowControl(searchDepth=1, ClassName="Qt51514QWindowIcon")
        if win.Exists(maxSearchSeconds=0.3):
            nodes = self._scan_nodes(win)
            if _login_visible(nodes):
                return win
        return None

    # -- normalized accessibility snapshot -----------------------------------
    def _scan(self, win: Any, depth: int = 14) -> tuple[list[Any], list[dict]]:
        ctrls: list[Any] = []
        nodes: list[dict] = []
        list_counter = 0
        queue: list[tuple[Any, int, int | None]] = [(win, 0, None)]
        while queue and len(nodes) < 4000:
            ctrl, d, list_id = queue.pop(0)
            try:
                ctype = str(ctrl.ControlTypeName or "")
                name = str(ctrl.Name or "")
            except Exception:
                ctype, name = "", ""
            role = {
                "TextControl": "text", "ListItemControl": "listitem", "ListControl": "list",
                "EditControl": "edit", "ButtonControl": "button", "TreeControl": "list",
                "DataGridControl": "list", "DocumentControl": "text",
            }.get(ctype, "other")
            if role == "list":
                list_counter += 1
                list_id = list_counter
            nodes.append({"role": role, "name": name, "value": "", "list_id": list_id})
            ctrls.append(ctrl)
            if d < depth:
                try:
                    children = ctrl.GetChildren() or []
                except Exception:
                    children = []
                queue.extend((child, d + 1, list_id) for child in children)
        return ctrls, nodes

    def _scan_nodes(self, win: Any, depth: int = 14) -> list[dict]:
        return self._scan(win, depth)[1]

    # -- honest pre-flight ----------------------------------------------------
    def _guard(self) -> tuple[Any, dict | None]:
        running = wechat_driver._process_running(("WeChat.exe", "Weixin.exe"))
        if not running:
            if not wechat_driver._find_windows_install():
                return None, _err("NOT_INSTALLED", "未检测到官方微信客户端，请先安装 Windows 版微信（WeChat / Weixin）。")
            return None, _err("NOT_RUNNING", "官方微信客户端未运行，请先启动微信并扫码登录。")
        try:
            auto = _import_uiautomation()
        except ImportError:
            return None, _err("DEPENDENCY_MISSING", _WIN_DEP_MSG)
        if self._find_login_window(auto) is not None:
            return None, _err("NEEDS_QR_LOGIN", "微信待扫码登录：请在客户端窗口用手机微信扫码后重试。")
        win = self._find_main_window(auto)
        if win is None:
            return None, _err("WINDOW_NOT_FOUND", "微信进程在运行但未找到主窗口（可能最小化到托盘），请先点开微信主窗口。")
        return win, None

    def status(self) -> dict[str, Any]:
        installed = bool(wechat_driver._find_windows_install())
        running = wechat_driver._process_running(("WeChat.exe", "Weixin.exe"))
        base = {"os": self.os_name, "desktop": True, "installed": installed or running,
                "running": running, "ui_automation_ready": False}
        if not running:
            code = "NOT_RUNNING" if installed else "NOT_INSTALLED"
            return {**base, "ok": False, "code": code, "login_state": "not_running" if installed else "not_installed",
                    "message": "官方微信客户端未运行，请先启动微信并扫码登录。" if installed else "未检测到官方微信客户端，请先安装。"}
        try:
            auto = _import_uiautomation()
        except ImportError:
            return {**base, "ok": False, "code": "DEPENDENCY_MISSING", "message": _WIN_DEP_MSG,
                    "login_state": "running_unverified"}
        base["ui_automation_ready"] = True
        if self._find_login_window(auto) is not None:
            return {**base, "ok": False, "code": "NEEDS_QR_LOGIN", "login_state": "needs_qr_login",
                    "message": "微信待扫码登录：请在客户端窗口用手机微信扫码。"}
        if self._find_main_window(auto) is not None:
            return {**base, "ok": True, "login_state": "logged_in", "message": "已检测到登录后的微信主窗口。"}
        return {**base, "ok": False, "code": "WINDOW_NOT_FOUND", "login_state": "running_unverified",
                "message": "微信进程已在运行，登录状态请在客户端窗口确认。"}

    def launch(self) -> dict[str, Any]:
        return wechat_driver.launch_local_wechat()

    # -- chat navigation + G3 --------------------------------------------------
    def _open_chat(self, win: Any, to: str) -> dict | None:
        try:
            win.SetActiveWindow()
        except Exception:
            pass
        win.SetFocus()
        win.SendKeys("{Ctrl}f")
        _sleep(0.35)
        if not _win_set_clipboard(to):
            return _err("CLIPBOARD_FAILED", "写入系统剪贴板失败，本次未操作微信。")
        win.SendKeys("{Ctrl}v")
        _sleep(0.25)
        win.SendKeys("{Enter}")
        _sleep(0.9)
        return None

    def _g3_title(self, win: Any, to: str) -> tuple[str, dict | None]:
        _, nodes = self._scan(win)
        title = _title_from_nodes(nodes)
        if not _title_matches(title, to):
            return title, _err("TITLE_MISMATCH", "G3 聊天窗标题身份校验未通过，已安全中止（未发送/未拨号）。",
                               proof="TITLE_MISMATCH", expected=to, actual=title)
        return title, None

    # -- read actions -----------------------------------------------------------
    def list_chats(self, limit: int = 20) -> dict[str, Any]:
        win, err = self._guard()
        if err:
            return err
        _, nodes = self._scan(win)
        chats = _chats_from_nodes(nodes, max(1, min(50, int(limit))))
        return {"ok": True, "count": len(chats), "chats": chats}

    def read_messages(self, chat: str = "", limit: int = 20) -> dict[str, Any]:
        chat = str(chat or "").strip()
        if not chat:
            return _err("INVALID_ARGS", "read_messages 需要提供会话标识 chat（或 to）。")
        win, err = self._guard()
        if err:
            return err
        err = self._open_chat(win, chat)
        if err:
            return err
        title, err = self._g3_title(win, chat)
        if err:
            return err
        _, nodes = self._scan(win)
        messages = _messages_from_nodes(nodes, max(1, min(50, int(limit))))
        return {"ok": True, "chat": chat, "title": title, "count": len(messages), "messages": messages}

    # -- write actions (G3 + G5) -------------------------------------------------
    def send_message(self, to: str = "", text: str = "") -> dict[str, Any]:
        to, text = str(to or "").strip(), str(text or "")
        if not to or not text.strip():
            return _err("INVALID_ARGS", "send_message 必须同时提供收件人 to 与正文 text。")
        if to.lower() in FORBIDDEN_RECIPIENTS or to.lower().startswith("gh_"):
            return _err("FORBIDDEN_RECIPIENT", f"禁止向系统号或公众号 ({to}) 自动发消息。")
        win, err = self._guard()
        if err:
            return err
        err = self._open_chat(win, to)
        if err:
            return err
        _, err = self._g3_title(win, to)
        if err:
            return err  # abort BEFORE any paste / Enter
        ctrls, nodes = self._scan(win)
        # Message input = last EditControl that is not the search box (tree order heuristic).
        edits = [i for i, n in enumerate(nodes) if n["role"] == "edit" and n["name"].strip() != "搜索"]
        if not edits:
            return _err("INPUT_NOT_FOUND", "未找到微信输入框，本次未发送。")
        try:
            ctrls[edits[-1]].SetFocus()
        except Exception:
            pass
        if not _win_set_clipboard(text):
            return _err("CLIPBOARD_FAILED", "写入系统剪贴板失败，本次未发送。")
        win.SendKeys("{Ctrl}v")
        _sleep(0.25)
        win.SendKeys("{Enter}")
        _sleep(0.9)
        _, nodes = self._scan(win)
        bubbles = _messages_from_nodes(nodes, 3)
        readback = bubbles[-1] if bubbles else ""
        if readback and _norm_text(readback) == _norm_text(text):
            return {"ok": True, "proof": "PROOF_OK", "to": to, "text": text, "readback": readback}
        return _err("WEAK_OR_UNCONFIRMED", "未获可见气泡回读自证，严禁自动重发！请稍后 read_chat 核对或如实告知主人未确认。",
                    proof="WEAK_OR_UNCONFIRMED", to=to, text=text, readback=readback)

    def add_friend(self, account: str = "", greeting: str = "") -> dict[str, Any]:
        account = str(account or "").strip()
        greeting = str(greeting or "").strip()
        if not re.match(r"^[A-Za-z0-9_+\-]{4,40}$", account):
            return _err("INVALID_ARGS", "add_friend 需要提供合法的微信号或手机号（4-40 位字母数字下划线）。")
        win, err = self._guard()
        if err:
            return err
        try:
            win.SetFocus()
            win.SendKeys("{Ctrl}f")
            _sleep(0.35)
            if not _win_set_clipboard(account):
                return _err("CLIPBOARD_FAILED", "写入系统剪贴板失败，本次未操作。")
            win.SendKeys("{Ctrl}v")
            _sleep(0.25)
            win.SendKeys("{Enter}")
            _sleep(1.0)
            ctrls, nodes = self._scan(win)
            if _contains_node(nodes, ("无法找到该用户", "该用户不存在", "操作过于频繁", "状态异常")):
                return _err("USER_NOT_FOUND_OR_RESTRICTED", "微信返回无法找到该用户、帐号状态异常或操作受限。",
                            proof="USER_NOT_FOUND_OR_RESTRICTED", to=account)
            idx = _find_node(nodes, "button", ("发消息",))
            if idx >= 0:
                return {"ok": True, "proof": "ALREADY_FRIEND", "to": account}
            idx = _find_node(nodes, "text", ("等待验证",))
            if idx >= 0:
                return {"ok": True, "proof": "ALREADY_PENDING_VERIFY", "to": account}
            idx = next((i for i, n in enumerate(nodes)
                        if "网络查找微信号" in n["name"] or "网络查找手机" in n["name"]), -1)
            if idx < 0:
                return _err("NET_LOOKUP_NOT_FOUND", "搜索下拉层未找到『网络查找微信号』项，已安全中止。",
                            proof="NET_LOOKUP_NOT_FOUND", to=account)
            ctrls[idx].Click()
            _sleep(1.0)
            ctrls, nodes = self._scan(win)
            idx = _find_node(nodes, "button", ("添加到通讯录",))
            if idx < 0:
                return _err("ADD_BUTTON_NOT_FOUND", "未找到『添加到通讯录』按钮，本次未发出申请。",
                            proof="ADD_BUTTON_NOT_FOUND", to=account)
            ctrls[idx].Click()
            _sleep(1.0)
            ctrls, nodes = self._scan(win)
            confirm = _find_node(nodes, "button", ("确定", "发送"))
            if confirm >= 0:
                if greeting:
                    edits = [i for i, n in enumerate(nodes) if n["role"] == "edit"]
                    if edits:
                        try:
                            ctrls[edits[-1]].SetFocus()
                        except Exception:
                            pass
                        if _win_set_clipboard(greeting):
                            win.SendKeys("{Ctrl}v")
                            _sleep(0.25)
                ctrls[confirm].Click()
                _sleep(1.2)
            _, nodes = self._scan(win)
            if _find_node(nodes, "text", ("等待验证",)) >= 0 or _find_node(nodes, "button", ("等待验证",)) >= 0:
                return {"ok": True, "proof": "FRIEND_REQUEST_SENT_WAITING_VERIFY", "to": account, "greeting": greeting}
            if _find_node(nodes, "button", ("发消息",)) >= 0:
                return {"ok": True, "proof": "FRIEND_ADDED_DIRECTLY", "to": account}
            return _err("UNCONFIRMED_NO_WAIT_VERIFY_STATE", "已点击申请但未观测到『等待验证』或『发消息』，按铁律不谎报成功。",
                        proof="UNCONFIRMED_NO_WAIT_VERIFY_STATE", to=account)
        finally:
            try:
                win.SendKeys("{Esc}")  # close the search / add-friend overlay only
            except Exception:
                pass

    def _call(self, to: str, kind: str) -> dict[str, Any]:
        to = str(to or "").strip()
        if not to:
            return _err("INVALID_ARGS", f"{kind}_call 必须提供目标联系人 to。")
        if to.lower() in FORBIDDEN_RECIPIENTS or to.lower().startswith("gh_"):
            return _err("FORBIDDEN_RECIPIENT", f"禁止向系统号或公众号 ({to}) 发起通话。")
        win, err = self._guard()
        if err:
            return err
        err = self._open_chat(win, to)
        if err:
            return err
        _, err = self._g3_title(win, to)
        if err:
            return err
        ctrls, nodes = self._scan(win)
        label = "语音通话" if kind == "voice" else "视频通话"
        idx = _find_node(nodes, "button", (label, "语音聊天" if kind == "voice" else "视频聊天"))
        if idx < 0:
            return _err("CALL_BUTTON_NOT_FOUND", f"未找到『{label}』按钮，本次未拨出。", proof="CALL_BUTTON_NOT_FOUND", to=to)
        ctrls[idx].Click()
        _sleep(1.4)
        _, nodes = self._scan(win)
        if _call_popup_visible(nodes):
            return {"ok": True, "proof": "CALL_INITIATED_G3_VERIFIED", "call_type": kind, "to": to,
                    "note": "已通过 G3 标题校验并发起呼叫（响铃中）。绝不可谎称对方已接听。"}
        return _err("CALL_UNCONFIRMED", "点击通话按钮后未观测到呼叫弹窗，按铁律不谎报已拨出。",
                    proof="CALL_UNCONFIRMED", to=to, call_type=kind)

    def voice_call(self, to: str = "") -> dict[str, Any]:
        return self._call(to, "voice")

    def video_call(self, to: str = "") -> dict[str, Any]:
        return self._call(to, "video")


# --------------------------------------------------------------------------- macOS Accessibility
_MAC_SNAPSHOT_JXA = """
ObjC.import('stdlib');
function run() {
  var depth = parseInt($.getenv('ATLAS_WX_DEPTH') || '14', 10);
  var se = Application('System Events');
  if (!se.processes['WeChat'].exists()) { return JSON.stringify({error: 'NO_PROCESS'}); }
  var proc = se.processes['WeChat'];
  var out = [], listCounter = 0;
  function walk(el, d, listId) {
    if (d > depth || out.length > 4000) { return; }
    var role = '', name = '', value = '';
    try { role = String(el.role() || ''); } catch (e) {}
    try { name = String(el.name() || ''); } catch (e) {}
    try { value = String(el.value() || '').slice(0, 500); } catch (e) {}
    var short = role.replace(/^AX/, '');
    var isList = (short === 'List' || short === 'Table' || short === 'Outline');
    if (isList) { listCounter += 1; listId = listCounter; }
    var norm = {text: 'text', statictext: 'text', row: 'listitem', cell: 'listitem',
                listitem: 'listitem', textarea: 'edit', textfield: 'edit', button: 'button',
                list: 'list', table: 'list', outline: 'list'}[short.toLowerCase()] || 'other';
    out.push({role: norm, name: name, value: value, list_id: listId});
    var kids = [];
    try { kids = el.uiElements(); } catch (e) {}
    for (var i = 0; i < kids.length; i++) { walk(kids[i], d + 1, listId); }
  }
  var wins = proc.windows();
  for (var w = 0; w < wins.length; w++) { walk(wins[w], 0, null); }
  return JSON.stringify({nodes: out});
}
"""

_MAC_PRESS_JXA = """
ObjC.import('stdlib');
function run() {
  var target = String($.getenv('ATLAS_WX_TARGET') || '');
  var se = Application('System Events');
  if (!se.processes['WeChat'].exists()) { return 'NO_PROCESS'; }
  var proc = se.processes['WeChat'];
  var found = null;
  function walk(el, d) {
    if (found || d > 16) { return; }
    var name = '';
    try { name = String(el.name() || ''); } catch (e) {}
    if (name === target) { found = el; return; }
    var kids = [];
    try { kids = el.uiElements(); } catch (e) {}
    for (var i = 0; i < kids.length; i++) { walk(kids[i], d + 1); }
  }
  var wins = proc.windows();
  for (var w = 0; w < wins.length && !found; w++) { walk(wins[w], 0); }
  if (!found) { return 'NOT_FOUND'; }
  try { found.actions['AXPress'].perform(); return 'PRESSED'; } catch (e) {}
  try { found.attributes['AXFocused'].value = true; return 'FOCUSED'; } catch (e) {}
  return 'NOT_PRESSABLE';
}
"""

_MAC_FOCUS_INPUT_JXA = """
function run() {
  var se = Application('System Events');
  if (!se.processes['WeChat'].exists()) { return 'NO_PROCESS'; }
  var proc = se.processes['WeChat'];
  var found = null, fallback = null;
  function walk(el, d) {
    if (found || d > 16) { return; }
    var role = '';
    try { role = String(el.role() || ''); } catch (e) {}
    if (role === 'AXTextArea') { found = el; return; }
    if (role === 'AXTextField' && !fallback) { fallback = el; }
    var kids = [];
    try { kids = el.uiElements(); } catch (e) {}
    for (var i = 0; i < kids.length; i++) { walk(kids[i], d + 1); }
  }
  var wins = proc.windows();
  for (var w = 0; w < wins.length && !found; w++) { walk(wins[w], 0); }
  if (!found) { found = fallback; }
  if (!found) { return 'NOT_FOUND'; }
  try { found.attributes['AXFocused'].value = true; return 'FOCUSED'; } catch (e) {}
  try { found.actions['AXPress'].perform(); return 'FOCUSED'; } catch (e) {}
  return 'NOT_FOCUSABLE';
}
"""


def _mac_keys_script(keys_body: str) -> str:
    """Static AppleScript; user data NEVER interpolates into it (env / clipboard only)."""
    return (
        'tell application "System Events"\n'
        '  set frontmost of process "WeChat" to true\n'
        '  delay 0.2\n'
        f'  {keys_body}\n'
        'end tell\n'
    )


class MacOSAXDriver:
    """macOS via stdlib subprocess: /usr/bin/osascript (System Events AX) + pbcopy.

    Zero extra pip packages. All recipient/message data travels through env vars
    (`system attribute` / $.getenv) or pbcopy stdin — never into the script text.
    """

    os_name = "macos"

    def _osascript(self, script: str, data: dict[str, str] | None = None,
                   timeout: float = 25.0) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        for key, val in (data or {}).items():
            env[f"ATLAS_WX_{key}"] = str(val)
        return _subprocess_run(["/usr/bin/osascript", "-"], input=script, env=env,
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=timeout)

    def _pbcopy(self, text: str) -> bool:
        proc = _subprocess_run(["pbcopy"], input=text.encode("utf-8"), capture_output=True, timeout=10)
        return proc.returncode == 0

    @staticmethod
    def _denied(proc: subprocess.CompletedProcess) -> bool:
        stderr = proc.stderr or ""
        return any(marker in stderr for marker in _DENIED_MARKERS)

    def _snapshot(self) -> tuple[list[dict], dict | None]:
        import json

        proc = self._osascript(_MAC_SNAPSHOT_JXA, {"DEPTH": "14"})
        if self._denied(proc):
            return [], _err("ACCESSIBILITY_DENIED", _MAC_AX_DENIED_MSG)
        if proc.returncode != 0:
            return [], _err("AX_READ_FAILED", f"读取微信辅助功能树失败：{(proc.stderr or '').strip()[:200]}")
        try:
            payload = json.loads((proc.stdout or "").strip() or "{}")
        except ValueError:
            return [], _err("AX_READ_FAILED", "微信辅助功能树返回了无法解析的内容。")
        if payload.get("error") == "NO_PROCESS":
            return [], _err("NOT_RUNNING", "官方微信客户端未运行，请先启动微信并扫码登录。")
        return payload.get("nodes") or [], None

    def _press(self, target: str) -> tuple[bool, dict | None]:
        proc = self._osascript(_MAC_PRESS_JXA, {"TARGET": target})
        if self._denied(proc):
            return False, _err("ACCESSIBILITY_DENIED", _MAC_AX_DENIED_MSG)
        out = (proc.stdout or "").strip()
        if out in ("PRESSED", "FOCUSED"):
            return True, None
        return False, _err("BUTTON_NOT_FOUND", f"未找到可点击的『{target}』元素，本次未操作。", detail=out)

    def _guard(self) -> tuple[list[dict], dict | None]:
        installed = bool(wechat_driver._find_macos_install())
        running = wechat_driver._process_running(("WeChat",))
        if not running:
            if not installed:
                return [], _err("NOT_INSTALLED", "未检测到官方微信客户端，请先从 App Store 或微信官网安装 macOS 版微信。")
            return [], _err("NOT_RUNNING", "官方微信客户端未运行，请先启动微信并扫码登录。")
        nodes, err = self._snapshot()
        if err:
            return [], err
        if _login_visible(nodes):
            return [], _err("NEEDS_QR_LOGIN", "微信待扫码登录：请在客户端窗口用手机微信扫码后重试。")
        if not nodes:
            return [], _err("WINDOW_NOT_FOUND", "微信进程在运行但未找到窗口，请先点开微信主窗口。")
        return nodes, None

    def status(self) -> dict[str, Any]:
        installed = bool(wechat_driver._find_macos_install())
        running = wechat_driver._process_running(("WeChat",))
        base = {"os": self.os_name, "desktop": True, "installed": installed or running,
                "running": running, "ui_automation_ready": False}
        if not running:
            code = "NOT_RUNNING" if installed else "NOT_INSTALLED"
            return {**base, "ok": False, "code": code,
                    "login_state": "not_running" if installed else "not_installed",
                    "message": "官方微信客户端未运行，请先启动微信并扫码登录。" if installed else "未检测到官方微信客户端，请先安装。"}
        nodes, err = self._snapshot()
        if err:
            login_state = "needs_qr_login" if err.get("code") == "NEEDS_QR_LOGIN" else "running_unverified"
            return {**base, "ok": False, "code": err["code"], "message": err["message"], "login_state": login_state}
        base["ui_automation_ready"] = True
        if _login_visible(nodes):
            return {**base, "ok": False, "code": "NEEDS_QR_LOGIN", "login_state": "needs_qr_login",
                    "message": "微信待扫码登录：请在客户端窗口用手机微信扫码。"}
        return {**base, "ok": True, "login_state": "logged_in", "message": "已检测到登录后的微信主窗口。"}

    def launch(self) -> dict[str, Any]:
        return wechat_driver.launch_local_wechat()

    def _open_chat(self, to: str) -> dict | None:
        proc = self._osascript(_mac_keys_script('keystroke "f" using command down'))
        if self._denied(proc):
            return _err("ACCESSIBILITY_DENIED", _MAC_AX_DENIED_MSG)
        _sleep(0.35)
        if not self._pbcopy(to):
            return _err("CLIPBOARD_FAILED", "写入系统剪贴板失败，本次未操作微信。")
        self._osascript(_mac_keys_script('keystroke "v" using command down'))
        _sleep(0.25)
        self._osascript(_mac_keys_script("key code 36"))
        _sleep(0.9)
        return None

    def _g3_title(self, to: str) -> tuple[str, dict | None]:
        nodes, err = self._snapshot()
        if err:
            return "", err
        title = _title_from_nodes(nodes)
        if not _title_matches(title, to):
            return title, _err("TITLE_MISMATCH", "G3 聊天窗标题身份校验未通过，已安全中止（未发送/未拨号）。",
                               proof="TITLE_MISMATCH", expected=to, actual=title)
        return title, None

    def list_chats(self, limit: int = 20) -> dict[str, Any]:
        nodes, err = self._guard()
        if err:
            return err
        chats = _chats_from_nodes(nodes, max(1, min(50, int(limit))))
        return {"ok": True, "count": len(chats), "chats": chats}

    def read_messages(self, chat: str = "", limit: int = 20) -> dict[str, Any]:
        chat = str(chat or "").strip()
        if not chat:
            return _err("INVALID_ARGS", "read_messages 需要提供会话标识 chat（或 to）。")
        _, err = self._guard()
        if err:
            return err
        err = self._open_chat(chat)
        if err:
            return err
        title, err = self._g3_title(chat)
        if err:
            return err
        nodes, err = self._snapshot()
        if err:
            return err
        messages = _messages_from_nodes(nodes, max(1, min(50, int(limit))))
        return {"ok": True, "chat": chat, "title": title, "count": len(messages), "messages": messages}

    def send_message(self, to: str = "", text: str = "") -> dict[str, Any]:
        to, text = str(to or "").strip(), str(text or "")
        if not to or not text.strip():
            return _err("INVALID_ARGS", "send_message 必须同时提供收件人 to 与正文 text。")
        if to.lower() in FORBIDDEN_RECIPIENTS or to.lower().startswith("gh_"):
            return _err("FORBIDDEN_RECIPIENT", f"禁止向系统号或公众号 ({to}) 自动发消息。")
        _, err = self._guard()
        if err:
            return err
        err = self._open_chat(to)
        if err:
            return err
        _, err = self._g3_title(to)
        if err:
            return err  # abort BEFORE any paste / Return
        proc = self._osascript(_MAC_FOCUS_INPUT_JXA)
        if self._denied(proc):
            return _err("ACCESSIBILITY_DENIED", _MAC_AX_DENIED_MSG)
        if (proc.stdout or "").strip() not in ("FOCUSED",):
            return _err("INPUT_NOT_FOUND", "未找到微信输入框，本次未发送。")
        if not self._pbcopy(text):
            return _err("CLIPBOARD_FAILED", "写入系统剪贴板失败，本次未发送。")
        self._osascript(_mac_keys_script('keystroke "v" using command down'))
        _sleep(0.25)
        self._osascript(_mac_keys_script("key code 36"))
        _sleep(0.9)
        nodes, err = self._snapshot()
        if err:
            return err
        bubbles = _messages_from_nodes(nodes, 3)
        readback = bubbles[-1] if bubbles else ""
        if readback and _norm_text(readback) == _norm_text(text):
            return {"ok": True, "proof": "PROOF_OK", "to": to, "text": text, "readback": readback}
        return _err("WEAK_OR_UNCONFIRMED", "未获可见气泡回读自证，严禁自动重发！请稍后 read_chat 核对或如实告知主人未确认。",
                    proof="WEAK_OR_UNCONFIRMED", to=to, text=text, readback=readback)

    def add_friend(self, account: str = "", greeting: str = "") -> dict[str, Any]:
        account = str(account or "").strip()
        greeting = str(greeting or "").strip()
        if not re.match(r"^[A-Za-z0-9_+\-]{4,40}$", account):
            return _err("INVALID_ARGS", "add_friend 需要提供合法的微信号或手机号（4-40 位字母数字下划线）。")
        _, err = self._guard()
        if err:
            return err
        err = self._open_chat(account)  # Cmd+F search works for accounts too
        if err:
            return err
        nodes, err = self._snapshot()
        if err:
            return err
        if _contains_node(nodes, ("无法找到该用户", "该用户不存在", "操作过于频繁", "状态异常")):
            return _err("USER_NOT_FOUND_OR_RESTRICTED", "微信返回无法找到该用户、帐号状态异常或操作受限。",
                        proof="USER_NOT_FOUND_OR_RESTRICTED", to=account)
        if _find_node(nodes, "button", ("发消息",)) >= 0:
            return {"ok": True, "proof": "ALREADY_FRIEND", "to": account}
        target = next((n["name"] for n in nodes if "网络查找微信号" in n["name"] or "网络查找手机" in n["name"]), "")
        if not target:
            return _err("NET_LOOKUP_NOT_FOUND", "搜索下拉层未找到『网络查找微信号』项，已安全中止。",
                        proof="NET_LOOKUP_NOT_FOUND", to=account)
        ok, err = self._press(target)
        if not ok:
            return err
        _sleep(1.0)
        ok, err = self._press("添加到通讯录")
        if not ok:
            return _err("ADD_BUTTON_NOT_FOUND", "未找到『添加到通讯录』按钮，本次未发出申请。",
                        proof="ADD_BUTTON_NOT_FOUND", to=account)
        _sleep(1.0)
        if greeting:
            proc = self._osascript(_MAC_FOCUS_INPUT_JXA)
            if not self._denied(proc) and (proc.stdout or "").strip() == "FOCUSED" and self._pbcopy(greeting):
                self._osascript(_mac_keys_script('keystroke "v" using command down'))
                _sleep(0.25)
        for confirm in ("确定", "发送"):
            ok, _ = self._press(confirm)
            if ok:
                break
        _sleep(1.2)
        nodes, err = self._snapshot()
        if err:
            return err
        if _contains_node(nodes, ("等待验证",)):
            return {"ok": True, "proof": "FRIEND_REQUEST_SENT_WAITING_VERIFY", "to": account, "greeting": greeting}
        if _find_node(nodes, "button", ("发消息",)) >= 0:
            return {"ok": True, "proof": "FRIEND_ADDED_DIRECTLY", "to": account}
        return _err("UNCONFIRMED_NO_WAIT_VERIFY_STATE", "已点击申请但未观测到『等待验证』或『发消息』，按铁律不谎报成功。",
                    proof="UNCONFIRMED_NO_WAIT_VERIFY_STATE", to=account)

    def _call(self, to: str, kind: str) -> dict[str, Any]:
        to = str(to or "").strip()
        if not to:
            return _err("INVALID_ARGS", f"{kind}_call 必须提供目标联系人 to。")
        if to.lower() in FORBIDDEN_RECIPIENTS or to.lower().startswith("gh_"):
            return _err("FORBIDDEN_RECIPIENT", f"禁止向系统号或公众号 ({to}) 发起通话。")
        _, err = self._guard()
        if err:
            return err
        err = self._open_chat(to)
        if err:
            return err
        _, err = self._g3_title(to)
        if err:
            return err
        label = "语音通话" if kind == "voice" else "视频通话"
        ok, err = self._press(label)
        if not ok:
            return _err("CALL_BUTTON_NOT_FOUND", f"未找到『{label}』按钮，本次未拨出。", proof="CALL_BUTTON_NOT_FOUND", to=to)
        _sleep(1.4)
        nodes, err = self._snapshot()
        if err:
            return err
        if _call_popup_visible(nodes):
            return {"ok": True, "proof": "CALL_INITIATED_G3_VERIFIED", "call_type": kind, "to": to,
                    "note": "已通过 G3 标题校验并发起呼叫（响铃中）。绝不可谎称对方已接听。"}
        return _err("CALL_UNCONFIRMED", "点击通话按钮后未观测到呼叫弹窗，按铁律不谎报已拨出。",
                    proof="CALL_UNCONFIRMED", to=to, call_type=kind)

    def voice_call(self, to: str = "") -> dict[str, Any]:
        return self._call(to, "voice")

    def video_call(self, to: str = "") -> dict[str, Any]:
        return self._call(to, "video")


# --------------------------------------------------------------------------- Linux AT-SPI2
class LinuxATSPI2Driver:
    """Linux desktop reads via AT-SPI2; writes honestly defer to the legacy helpers.

    shortcut: write actions need the proven wxread/wechat-send-to flock helpers —
    upgrade to pure AT-SPI writes only after real-desktop verification.
    """

    os_name = "linux"

    def _load_atspi(self) -> Any:
        try:
            import gi

            gi.require_version("Atspi", "2.0")
            from gi.repository import Atspi

            return Atspi
        except Exception:
            return None

    def _desktop_err(self) -> dict | None:
        if not _has_desktop():
            return _err("HEADLESS_SERVER", "当前是无桌面 Linux 服务器：个人微信需要一台带桌面的本机客户端，或使用桌面伴侣/远程桥接。")
        return None

    def _helper_missing(self) -> dict:
        return _err("HELPER_MISSING",
                    "Linux 原生写操作需要 wxread + wechat-send-to 辅助脚本（单驱动 flock 锁）。"
                    "请安装辅助脚本，或在带桌面的 Win11/Mac 上使用桌面伴侣。")

    def _walk_atspi(self, atspi: Any) -> list[dict]:
        nodes: list[dict] = []
        list_counter = 0

        def visit(acc: Any, depth: int, list_id: int | None) -> None:
            nonlocal list_counter
            if acc is None or depth > 14 or len(nodes) > 4000:
                return
            try:
                role = str(acc.get_role_name() or "")
                name = str(acc.get_name() or "")
            except Exception:
                return
            is_list = role in ("list", "table", "tree", "list box")
            if is_list:
                list_counter += 1
                list_id = list_counter
            norm = {"text": "text", "label": "text", "list item": "listitem", "table cell": "listitem",
                    "tree item": "listitem", "push button": "button", "entry": "edit",
                    "password text": "edit", "list": "list", "table": "list", "tree": "list"}.get(role, "other")
            value = ""
            if norm == "text":
                try:
                    text_iface = acc.get_text_iface()
                    value = str(text_iface.get_text(0, min(500, text_iface.get_character_count())) or "")
                except Exception:
                    value = ""
            nodes.append({"role": norm, "name": name, "value": value, "list_id": list_id})
            try:
                count = acc.get_child_count()
            except Exception:
                count = 0
            for i in range(count):
                try:
                    visit(acc.get_child_at_index(i), depth + 1, list_id)
                except Exception:
                    continue

        desktop = atspi.get_desktop(0)
        for i in range(desktop.get_child_count()):
            app = desktop.get_child_at_index(i)
            if app is None:
                continue
            name = (app.get_name() or "").lower()
            if not any(key in name for key in ("wechat", "weixin", "微信")):
                continue
            for j in range(app.get_child_count()):
                visit(app.get_child_at_index(j), 0, None)
        return nodes

    def _guard(self) -> tuple[list[dict], dict | None]:
        err = self._desktop_err()
        if err:
            return [], err
        if not wechat_driver._find_linux_install() and not wechat_driver._process_running(("wechat", "weixin", "WeChatAppEx")):
            return [], _err("NOT_INSTALLED", "未检测到官方微信 Linux 客户端，请先安装后再试。")
        atspi = self._load_atspi()
        if atspi is None:
            return [], _err("DEPENDENCY_MISSING", "请先安装 AT-SPI2（gir1.2-atspi-2.0 / python3-gi）后重试。")
        nodes = self._walk_atspi(atspi)
        if not nodes:
            if not wechat_driver._process_running(("wechat", "weixin", "WeChatAppEx")):
                return [], _err("NOT_RUNNING", "官方微信客户端未运行，请先启动微信并扫码登录。")
            return [], _err("WINDOW_NOT_FOUND", "微信进程在运行但未找到可访问窗口，请先点开微信主窗口。")
        if _login_visible(nodes):
            return [], _err("NEEDS_QR_LOGIN", "微信待扫码登录：请在客户端窗口用手机微信扫码后重试。")
        return nodes, None

    def status(self) -> dict[str, Any]:
        env = wechat_driver.detect_wechat_environment()
        ok = env.get("login_state") == "logged_in"
        payload = {"os": self.os_name, "desktop": env.get("desktop", False),
                   "installed": env.get("installed", False), "running": env.get("running", False),
                   "ui_automation_ready": env.get("ui_automation_ready", False),
                   "login_state": env.get("login_state", "unknown"),
                   "message": env.get("message", ""), "ok": ok}
        if not ok:
            code = {"headless_server": "HEADLESS_SERVER", "not_installed": "NOT_INSTALLED",
                    "needs_qr_login": "NEEDS_QR_LOGIN"}.get(env.get("login_state"), "NOT_RUNNING")
            payload["code"] = code
        return payload

    def launch(self) -> dict[str, Any]:
        return wechat_driver.launch_local_wechat()

    def list_chats(self, limit: int = 20) -> dict[str, Any]:
        nodes, err = self._guard()
        if err:
            return err
        chats = _chats_from_nodes(nodes, max(1, min(50, int(limit))))
        return {"ok": True, "count": len(chats), "chats": chats}

    def read_messages(self, chat: str = "", limit: int = 20) -> dict[str, Any]:
        chat = str(chat or "").strip()
        if not chat:
            return _err("INVALID_ARGS", "read_messages 需要提供会话标识 chat（或 to）。")
        nodes, err = self._guard()
        if err:
            return err
        # Select the target session row via AT-SPI action, then re-read the message list.
        atspi = self._load_atspi()
        selected = False
        if atspi is not None:
            desktop = atspi.get_desktop(0)
            for i in range(desktop.get_child_count()):
                app = desktop.get_child_at_index(i)
                if app is None or not any(k in (app.get_name() or "").lower() for k in ("wechat", "weixin", "微信")):
                    continue
                stack = [app]
                while stack:
                    acc = stack.pop()
                    try:
                        if (acc.get_name() or "").strip() == chat and acc.get_role_name() in ("list item", "table cell", "tree item"):
                            try:
                                action = acc.get_action_iface()
                                if action and action.get_n_actions() > 0:
                                    action.do_action(0)
                                    selected = True
                            except Exception:
                                pass
                        if not selected:
                            for j in range(acc.get_child_count()):
                                stack.append(acc.get_child_at_index(j))
                    except Exception:
                        continue
                    if selected:
                        break
                if selected:
                    break
        if not selected:
            return _err("CHAT_NOT_FOUND", f"未在会话列表找到『{chat}』，本次未读取。", chat=chat)
        _sleep(0.8)
        nodes, err = self._guard()
        if err:
            return err
        title = _title_from_nodes(nodes)
        if title and not _title_matches(title, chat):
            return _err("TITLE_MISMATCH", "G3 聊天窗标题身份校验未通过，已安全中止。",
                        proof="TITLE_MISMATCH", expected=chat, actual=title)
        messages = _messages_from_nodes(nodes, max(1, min(50, int(limit))))
        return {"ok": True, "chat": chat, "title": title or chat, "count": len(messages), "messages": messages}

    def send_message(self, to: str = "", text: str = "") -> dict[str, Any]:
        err = self._desktop_err()
        return err or self._helper_missing()

    def add_friend(self, account: str = "", greeting: str = "") -> dict[str, Any]:
        err = self._desktop_err()
        return err or self._helper_missing()

    def voice_call(self, to: str = "") -> dict[str, Any]:
        err = self._desktop_err()
        return err or self._helper_missing()

    def video_call(self, to: str = "") -> dict[str, Any]:
        err = self._desktop_err()
        return err or self._helper_missing()


# --------------------------------------------------------------------------- facade
class NativeWeChatDriver:
    """Whitelisted facade over the OS-specific native backend.

    `execute(action, args)` accepts the native action set plus every existing
    `wechat_ops` alias from slim_plugins.py; anything else is an honest error.
    """

    def __init__(self, backend: Any = None) -> None:
        if backend is not None:
            self.backend = backend
        else:
            os_name = _os_name()
            self.backend = {
                "windows": WindowsUIADriver,
                "macos": MacOSAXDriver,
            }.get(os_name, LinuxATSPI2Driver)()

    def execute(self, action: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        act = str(action or "").strip()
        args = dict(args or {})
        if act in UNSUPPORTED_NATIVE:
            return _err("UNSUPPORTED_NATIVE", UNSUPPORTED_NATIVE[act], action=act)
        act = ACTION_ALIASES.get(act, act)
        if act not in NATIVE_ACTIONS:
            return _err("UNKNOWN_ACTION", f"未知的原生微信动作: {act}", action=act)
        dry_run = str(action or "").strip() == "call_dry_run"
        to = str(args.get("to") or args.get("account") or args.get("chat") or "").strip()
        if act in ("send_message", "add_friend", "voice_call", "video_call") and to:
            if to.lower() in FORBIDDEN_RECIPIENTS or (act != "add_friend" and to.lower().startswith("gh_")):
                return _err("FORBIDDEN_RECIPIENT", f"禁止向系统号或公众号 ({to}) 执行 {act}。")
        if not _UI_LOCK.acquire(blocking=False):
            return _err("UI_LOCK_BUSY", "微信单驱动锁正忙（另一项微信操作正在执行），请几秒后再试。")
        try:
            limit = max(1, min(50, int(args.get("limit") or 20)))
            if act == "status":
                result = self.backend.status()
            elif act == "launch":
                result = self.backend.launch()
            elif act == "list_chats":
                result = self.backend.list_chats(limit)
            elif act == "read_messages":
                chat = str(args.get("chat") or args.get("to") or args.get("query") or "").strip()
                result = self.backend.read_messages(chat, 1 if dry_run else limit)
                if dry_run and result.get("ok"):
                    result = {**result, "dry_run": True,
                              "note": "拨号预检：仅打开会话并通过 G3 标题校验，未发起任何呼叫。"}
            elif act == "send_message":
                result = self.backend.send_message(to, str(args.get("text") or ""))
            elif act == "add_friend":
                account = str(args.get("account") or args.get("to") or "").strip()
                greeting = str(args.get("greeting") or args.get("text") or "").strip()
                result = self.backend.add_friend(account, greeting)
            elif act == "voice_call":
                result = self.backend.voice_call(to)
            else:
                result = self.backend.video_call(to)
            if not isinstance(result, dict):
                return _err("DRIVER_ERROR", "原生驱动返回了非结构化结果，按铁律不谎报成功。")
            return result
        except Exception as exc:
            return _err("DRIVER_ERROR", f"原生驱动异常：{type(exc).__name__}: {exc}")
        finally:
            _UI_LOCK.release()