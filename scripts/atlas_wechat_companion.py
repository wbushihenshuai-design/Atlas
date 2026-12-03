#!/usr/bin/env python3
"""Atlas WeChat Desktop Companion — zero-SSH reverse connection to your Atlas server.

Run this SINGLE file on the Windows 11 / macOS / Linux desktop where your official
WeChat client is installed. It dials OUT to Atlas over WSS (no SSH, no inbound
ports on your machine) and executes whitelisted WeChat actions through OS-native
accessibility APIs ONLY — zero memory injection, zero DLL patching, zero DB cracking.

First-time pairing (code comes from Atlas HUD Step 5 «连接个人微信», valid 10 minutes):

    python atlas_wechat_companion.py --server https://YOUR-ATLAS-HOST:8119 --code ATLS-XXXX-XXXX

Self-signed LAN certificate (e.g. ATLAS_TLS_SELF_SIGNED=1 preview):

    python atlas_wechat_companion.py --server https://YOUR-ATLAS-HOST:8119 --code ATLS-XXXX-XXXX --insecure

Later runs reuse the saved token (~/.atlas/wechat_companion.json, 0600):

    python atlas_wechat_companion.py --server https://YOUR-ATLAS-HOST:8119

Local detection only (no network, exits immediately):

    python atlas_wechat_companion.py --status

Dependencies: Python 3.10+ and `websockets` (Windows also needs `uiautomation`):

    pip install websockets uiautomation      # Windows 11/10
    pip install websockets                   # macOS / Linux desktop

Inside a full Atlas checkout the companion imports the repo's
`services.hud.wechat_native.NativeWeChatDriver`; anywhere else it uses the compact
built-in fallback below (same G3 title / G5 readback safety contracts), so this one
downloaded file works out of the box on a fresh laptop.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

TOKEN_FILE = Path.home() / ".atlas" / "wechat_companion.json"
FORBIDDEN = frozenset({"weixin", "newsapp", "fmessage", "medianote", "floatbottle", "notifymessage"})
ALIASES = {"recent_chats": "list_chats", "sessions": "list_chats",
           "chat_history": "read_messages", "read_chat": "read_messages", "call_dry_run": "read_messages"}
UNSUPPORTED = {
    "recent_messages": "原生辅助功能模式不读取消息数据库（零破解）。请用 sessions / read_chat。",
    "find_messages": "原生辅助功能模式不做数据库全文检索（零破解）。请用 read_chat。",
    "contacts": "原生辅助功能模式不读取通讯录数据库（零破解）。请用 sessions 或 add_friend。",
}
CHROME = frozenset({"搜索", "微信", "WeChat", "Weixin", "聊天信息", "消息", "发送", "粘贴", "表情", "截图",
                    "文件", "朋友圈", "收藏", "视频号", "手机", "设置", "更多", "登录", "扫码登录",
                    "进入微信", "切换账号", "搜一搜", "关闭", "清空", "添加朋友", "通讯录管理"})
LOGIN_MARKERS = ("扫码登录", "进入微信", "登录微信", "二维码登录", "扫一扫登录")
CALL_MARKERS = ("正在呼叫", "等待接听", "呼叫中", "通话时长", "对方已取消", "邀请你语音通话", "邀请你视频通话")
AX_DENIED = ("-1719", "-25211", "not allowed assistive access")
AX_DENIED_MSG = "请在 macOS「系统设置 → 隐私与安全性 → 辅助功能」中勾选当前终端/Python 后重试"


def _err(code, message, **extra):
    return {"ok": False, "code": code, "message": message, **extra}


def _os_name():
    return {"Windows": "windows", "Darwin": "macos"}.get(platform.system(), "linux")


def _title_matches(title, to):
    t, target = (title or "").strip(), (to or "").strip()
    if not t or not target:
        return False
    return t.casefold() == target.casefold() or re.sub(r"[（(]\d+[)）]$", "", t).strip().casefold() == target.casefold()


def _norm(text):
    return " ".join((text or "").split())


def _nodes_title(nodes):
    for n in nodes:
        if n["role"] == "text" and n["list_id"] is None:
            name = (n["name"] or n["value"] or "").strip()
            if name and name not in CHROME:
                return name
    return ""


def _nodes_chats(nodes, limit):
    ids = [n["list_id"] for n in nodes if n["list_id"] is not None]
    if not ids:
        return []
    first, out = min(ids), []
    for n in nodes:
        if n["list_id"] == first and n["role"] in ("listitem", "text"):
            name = (n["name"] or n["value"] or "").strip()
            if name and name not in CHROME and name not in out:
                out.append(name)
    return out[:limit]


def _nodes_messages(nodes, limit):
    ids = [n["list_id"] for n in nodes if n["list_id"] is not None]
    if not ids:
        return []
    last, out = max(ids), []
    for n in nodes:
        if n["list_id"] == last and n["role"] in ("text", "listitem"):
            val = (n["value"] or n["name"] or "").strip()
            if val and val not in CHROME:
                out.append(val)
    return out[-limit:]


def _joined(nodes):
    return " ".join((n["name"] or "") + " " + (n["value"] or "") for n in nodes)


# --------------------------------------------------------------------------- embedded fallback
class _EmbeddedDriver:
    """Compact built-in native driver (Win11 UIA / macOS AX) — same contracts as the repo driver.

    shortcut: heuristics mirror services/hud/wechat_native.py; upgrade by running
    inside an Atlas checkout, which imports the full driver automatically.
    """

    def __init__(self):
        self.os_name = _os_name()
        self._lock = threading.Lock()
        self._ctrls = []
        self._nodes_cache = []
        self._win = None

    # -- Windows primitives ---------------------------------------------------
    @staticmethod
    def _win_uia():
        import uiautomation
        return uiautomation

    @staticmethod
    def _win_clip(text):
        import ctypes
        data = text.encode("utf-16-le") + b"\x00\x00"
        u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
        if not u32.OpenClipboard(None):
            return False
        try:
            u32.EmptyClipboard()
            h = k32.GlobalAlloc(0x0002, len(data))
            if not h:
                return False
            p = k32.GlobalLock(h)
            if not p:
                k32.GlobalFree(h)
                return False
            ctypes.memmove(p, data, len(data))
            k32.GlobalUnlock(h)
            if not u32.SetClipboardData(13, h):
                k32.GlobalFree(h)
                return False
            return True
        finally:
            u32.CloseClipboard()

    @staticmethod
    def _win_install():
        for key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "LOCALAPPDATA"):
            base = os.environ.get(key, "")
            if base:
                for cand in (Path(base) / "Tencent" / "WeChat" / "WeChat.exe",
                             Path(base) / "Tencent" / "Weixin" / "Weixin.exe"):
                    if cand.is_file():
                        return str(cand)
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Tencent\WeChat") as k:
                p = Path(winreg.QueryValueEx(k, "InstallPath")[0]) / "WeChat.exe"
                if p.is_file():
                    return str(p)
        except (OSError, ImportError):
            pass
        return ""

    def _win_main(self, auto):
        w = auto.WindowControl(searchDepth=1, ClassName="WeChatMainWndForPC")
        if w.Exists(maxSearchSeconds=0.4):
            return w
        for title in ("微信", "WeChat", "Weixin"):
            w = auto.WindowControl(searchDepth=1, ClassName="Qt51514QWindowIcon", Name=title)
            if w.Exists(maxSearchSeconds=0.4):
                return w
        return None

    def _win_login(self, auto):
        w = auto.WindowControl(searchDepth=1, ClassName="WeChatLoginWndForPC")
        if w.Exists(maxSearchSeconds=0.3):
            return w
        w = auto.WindowControl(searchDepth=1, ClassName="Qt51514QWindowIcon")
        if w.Exists(maxSearchSeconds=0.3):
            _, nodes = self._win_scan(w)
            if any(m in _joined(nodes) for m in LOGIN_MARKERS):
                return w
        return None

    def _win_scan(self, win, depth=14):
        ctrls, nodes, counter = [], [], 0
        queue = [(win, 0, None)]
        roles = {"TextControl": "text", "ListItemControl": "listitem", "ListControl": "list",
                 "EditControl": "edit", "ButtonControl": "button", "TreeControl": "list",
                 "DataGridControl": "list", "DocumentControl": "text"}
        while queue and len(nodes) < 4000:
            ctrl, d, lid = queue.pop(0)
            try:
                ctype, name = str(ctrl.ControlTypeName or ""), str(ctrl.Name or "")
            except Exception:
                ctype, name = "", ""
            role = roles.get(ctype, "other")
            if role == "list":
                counter += 1
                lid = counter
            nodes.append({"role": role, "name": name, "value": "", "list_id": lid})
            ctrls.append(ctrl)
            if d < depth:
                try:
                    kids = ctrl.GetChildren() or []
                except Exception:
                    kids = []
                queue.extend((k, d + 1, lid) for k in kids)
        return ctrls, nodes

    # -- macOS primitives -------------------------------------------------------
    _MAC_SNAPSHOT = """
ObjC.import('stdlib');
function run() {
  var depth = parseInt($.getenv('ATLAS_WX_DEPTH') || '14', 10);
  var se = Application('System Events');
  if (!se.processes['WeChat'].exists()) { return JSON.stringify({error:'NO_PROCESS'}); }
  var proc = se.processes['WeChat'], out = [], counter = 0;
  function walk(el, d, lid) {
    if (d > depth || out.length > 4000) { return; }
    var role='', name='', value='';
    try { role = String(el.role()||''); } catch(e){}
    try { name = String(el.name()||''); } catch(e){}
    try { value = String(el.value()||'').slice(0,500); } catch(e){}
    var s = role.replace(/^AX/,'');
    if (s==='List'||s==='Table'||s==='Outline') { counter+=1; lid=counter; }
    var norm = {text:'text',statictext:'text',row:'listitem',cell:'listitem',listitem:'listitem',
                textarea:'edit',textfield:'edit',button:'button',list:'list',table:'list',outline:'list'}[s.toLowerCase()]||'other';
    out.push({role:norm,name:name,value:value,list_id:lid});
    var kids=[]; try { kids = el.uiElements(); } catch(e){}
    for (var i=0;i<kids.length;i++) { walk(kids[i],d+1,lid); }
  }
  var wins = proc.windows();
  for (var w=0;w<wins.length;w++) { walk(wins[w],0,null); }
  return JSON.stringify({nodes:out});
}
"""
    _MAC_PRESS = """
ObjC.import('stdlib');
function run() {
  var target = String($.getenv('ATLAS_WX_TARGET')||'');
  var se = Application('System Events');
  if (!se.processes['WeChat'].exists()) { return 'NO_PROCESS'; }
  var proc = se.processes['WeChat'], found = null;
  function walk(el,d){ if(found||d>16){return;}
    var name=''; try{name=String(el.name()||'');}catch(e){}
    if(name===target){found=el;return;}
    var kids=[]; try{kids=el.uiElements();}catch(e){}
    for(var i=0;i<kids.length;i++){walk(kids[i],d+1);} }
  var wins=proc.windows();
  for(var w=0;w<wins.length&&!found;w++){walk(wins[w],0);}
  if(!found){return 'NOT_FOUND';}
  try{found.actions['AXPress'].perform();return 'PRESSED';}catch(e){}
  try{found.attributes['AXFocused'].value=true;return 'FOCUSED';}catch(e){}
  return 'NOT_PRESSABLE';
}
"""
    _MAC_FOCUS = """
function run() {
  var se = Application('System Events');
  if (!se.processes['WeChat'].exists()) { return 'NO_PROCESS'; }
  var proc = se.processes['WeChat'], found = null, fallback = null;
  function walk(el,d){ if(found||d>16){return;}
    var role=''; try{role=String(el.role()||'');}catch(e){}
    if(role==='AXTextArea'){found=el;return;}
    if(role==='AXTextField'&&!fallback){fallback=el;}
    var kids=[]; try{kids=el.uiElements();}catch(e){}
    for(var i=0;i<kids.length;i++){walk(kids[i],d+1);} }
  var wins=proc.windows();
  for(var w=0;w<wins.length&&!found;w++){walk(wins[w],0);}
  if(!found){found=fallback;}
  if(!found){return 'NOT_FOUND';}
  try{found.attributes['AXFocused'].value=true;return 'FOCUSED';}catch(e){}
  try{found.actions['AXPress'].perform();return 'FOCUSED';}catch(e){}
  return 'NOT_FOCUSABLE';
}
"""

    @staticmethod
    def _mac_run(script, data=None, timeout=25):
        env = dict(os.environ)
        for k, v in (data or {}).items():
            env["ATLAS_WX_" + k] = str(v)
        return subprocess.run(["/usr/bin/osascript", "-"], input=script, env=env,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)

    @staticmethod
    def _mac_denied(proc):
        return any(m in (proc.stderr or "") for m in AX_DENIED)

    @staticmethod
    def _mac_keys(body):
        return ('tell application "System Events"\n  set frontmost of process "WeChat" to true\n'
                '  delay 0.2\n  ' + body + '\nend tell\n')

    @staticmethod
    def _mac_pbcopy(text):
        return subprocess.run(["pbcopy"], input=text.encode("utf-8"), capture_output=True, timeout=10).returncode == 0

    @staticmethod
    def _mac_install():
        for app in (Path("/Applications/WeChat.app"), Path.home() / "Applications" / "WeChat.app"):
            if app.is_dir():
                return str(app)
        return ""

    @staticmethod
    def _running(names):
        try:
            if _os_name() == "windows":
                out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=8).stdout.lower()
                return any(n.lower() in out for n in names)
            for n in names:
                if shutil.which("pgrep") and subprocess.run(["pgrep", "-x", n], capture_output=True, timeout=8).returncode == 0:
                    return True
            out = subprocess.run(["ps", "-eo", "comm="], capture_output=True, text=True, timeout=8).stdout.lower()
            return any(n.lower() in out for n in names)
        except (OSError, subprocess.SubprocessError):
            return False

    # -- unified snapshot / actions ----------------------------------------------
    def _snapshot(self):
        if self.os_name == "windows":
            try:
                auto = self._win_uia()
            except ImportError:
                return [], _err("DEPENDENCY_MISSING", "请先在本机执行 pip install uiautomation 后重试")
            if not self._running(("WeChat.exe", "Weixin.exe")):
                code = "NOT_RUNNING" if self._win_install() else "NOT_INSTALLED"
                return [], _err(code, "官方微信客户端未运行，请先启动微信并扫码登录。" if code == "NOT_RUNNING" else "未检测到官方微信客户端，请先安装。")
            if self._win_login(auto) is not None:
                return [], _err("NEEDS_QR_LOGIN", "微信待扫码登录：请在客户端窗口用手机微信扫码后重试。")
            win = self._win_main(auto)
            if win is None:
                return [], _err("WINDOW_NOT_FOUND", "微信进程在运行但未找到主窗口，请先点开微信主窗口。")
            self._win = win
            self._ctrls, nodes = self._win_scan(win)
            return nodes, None
        if self.os_name == "macos":
            if not self._running(("WeChat",)):
                code = "NOT_RUNNING" if self._mac_install() else "NOT_INSTALLED"
                return [], _err(code, "官方微信客户端未运行，请先启动微信并扫码登录。" if code == "NOT_RUNNING" else "未检测到官方微信客户端，请先安装。")
            proc = self._mac_run(self._MAC_SNAPSHOT, {"DEPTH": "14"})
            if self._mac_denied(proc):
                return [], _err("ACCESSIBILITY_DENIED", AX_DENIED_MSG)
            if proc.returncode != 0:
                return [], _err("AX_READ_FAILED", "读取微信辅助功能树失败：" + (proc.stderr or "").strip()[:200])
            try:
                payload = json.loads((proc.stdout or "").strip() or "{}")
            except ValueError:
                return [], _err("AX_READ_FAILED", "微信辅助功能树返回了无法解析的内容。")
            if payload.get("error") == "NO_PROCESS":
                return [], _err("NOT_RUNNING", "官方微信客户端未运行，请先启动微信并扫码登录。")
            nodes = payload.get("nodes") or []
            if any(m in _joined(nodes) for m in LOGIN_MARKERS):
                return [], _err("NEEDS_QR_LOGIN", "微信待扫码登录：请在客户端窗口用手机微信扫码后重试。")
            if not nodes:
                return [], _err("WINDOW_NOT_FOUND", "微信进程在运行但未找到窗口，请先点开微信主窗口。")
            return nodes, None
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return [], _err("HEADLESS_SERVER", "当前是无桌面 Linux 服务器：请在带桌面的本机运行伴侣。")
        return [], _err("HELPER_MISSING", "Linux 桌面写操作需要 wxread + wechat-send-to 辅助脚本，或在 Win11/Mac 上运行伴侣。")

    def _press(self, name):
        if self.os_name == "windows":
            for i, n in enumerate(self._nodes_cache):
                if n["role"] == "button" and (n["name"] or "").strip() == name:
                    self._ctrls[i].Click()
                    return None
            return _err("BUTTON_NOT_FOUND", f"未找到『{name}』按钮，本次未操作。")
        proc = self._mac_run(self._MAC_PRESS, {"TARGET": name})
        if self._mac_denied(proc):
            return _err("ACCESSIBILITY_DENIED", AX_DENIED_MSG)
        if (proc.stdout or "").strip() in ("PRESSED", "FOCUSED"):
            return None
        return _err("BUTTON_NOT_FOUND", f"未找到可点击的『{name}』元素，本次未操作。")

    def _paste(self, text):
        if self.os_name == "windows":
            if not self._win_clip(text):
                return _err("CLIPBOARD_FAILED", "写入系统剪贴板失败，本次未操作。")
            self._win.SendKeys("{Ctrl}v")
            return None
        if not self._mac_pbcopy(text):
            return _err("CLIPBOARD_FAILED", "写入系统剪贴板失败，本次未操作。")
        self._mac_run(self._mac_keys('keystroke "v" using command down'))
        return None

    def _enter(self):
        if self.os_name == "windows":
            self._win.SendKeys("{Enter}")
        else:
            self._mac_run(self._mac_keys("key code 36"))

    def _open_chat(self, to):
        if self.os_name == "windows":
            try:
                self._win.SetActiveWindow()
            except Exception:
                pass
            self._win.SetFocus()
            self._win.SendKeys("{Ctrl}f")
        else:
            proc = self._mac_run(self._mac_keys('keystroke "f" using command down'))
            if self._mac_denied(proc):
                return _err("ACCESSIBILITY_DENIED", AX_DENIED_MSG)
        time.sleep(0.35)
        err = self._paste(to)
        if err:
            return err
        time.sleep(0.25)
        self._enter()
        time.sleep(0.9)
        return None

    def _g3(self, to):
        nodes, err = self._snapshot()
        if err:
            return err
        self._nodes_cache = nodes
        title = _nodes_title(nodes)
        if not _title_matches(title, to):
            return _err("TITLE_MISMATCH", "G3 聊天窗标题身份校验未通过，已安全中止（未发送/未拨号）。",
                        proof="TITLE_MISMATCH", expected=to, actual=title)
        return None

    def _focus_input(self):
        if self.os_name == "windows":
            edits = [i for i, n in enumerate(self._nodes_cache)
                     if n["role"] == "edit" and (n["name"] or "").strip() != "搜索"]
            if edits:
                try:
                    self._ctrls[edits[-1]].SetFocus()
                except Exception:
                    pass
                return None
            return _err("INPUT_NOT_FOUND", "未找到微信输入框，本次未发送。")
        proc = self._mac_run(self._MAC_FOCUS)
        if self._mac_denied(proc):
            return _err("ACCESSIBILITY_DENIED", AX_DENIED_MSG)
        if (proc.stdout or "").strip() == "FOCUSED":
            return None
        return _err("INPUT_NOT_FOUND", "未找到微信输入框，本次未发送。")

    # -- public actions -------------------------------------------------------------
    def status(self):
        if self.os_name == "linux":
            desktop = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
            installed = bool(shutil.which("wechat") or shutil.which("weixin"))
            if not desktop:
                return {"os": "linux", "desktop": False, "installed": installed, "running": False,
                        "ui_automation_ready": False, "login_state": "headless_server", "ok": False,
                        "code": "HEADLESS_SERVER", "message": "当前是无桌面 Linux 服务器：个人微信需要一台带桌面的本机客户端。"}
            running = self._running(("wechat", "weixin", "WeChatAppEx"))
            return {"os": "linux", "desktop": True, "installed": installed, "running": running,
                    "ui_automation_ready": False, "login_state": "running_unverified" if running else "needs_qr_login",
                    "ok": False, "code": "NOT_RUNNING" if not running else "WINDOW_NOT_FOUND",
                    "message": "Linux 桌面请配合 wxread/wechat-send-to 辅助脚本使用。"}
        nodes, err = self._snapshot()
        installed = bool(self._win_install() if self.os_name == "windows" else self._mac_install())
        running = self._running(("WeChat.exe", "Weixin.exe") if self.os_name == "windows" else ("WeChat",))
        base = {"os": self.os_name, "desktop": True, "installed": installed or running, "running": running,
                "ui_automation_ready": err is None or err.get("code") not in ("DEPENDENCY_MISSING", "ACCESSIBILITY_DENIED")}
        if err:
            state = {"NEEDS_QR_LOGIN": "needs_qr_login", "NOT_INSTALLED": "not_installed",
                     "NOT_RUNNING": "not_running"}.get(err.get("code"), "running_unverified")
            return {**base, "ok": False, "code": err["code"], "message": err["message"], "login_state": state}
        return {**base, "ok": True, "login_state": "logged_in", "message": "已检测到登录后的微信主窗口。"}

    def launch(self):
        if self.os_name == "windows":
            path = self._win_install()
            if not path:
                return _err("NOT_INSTALLED", "未检测到官方微信客户端，请先安装。")
            if self._running(("WeChat.exe", "Weixin.exe")):
                return {"ok": True, "launched": False, "message": "微信已在运行，请在桌面查看客户端窗口。"}
            os.startfile(path)  # noqa: S606 - official binary only
            return {"ok": True, "launched": True, "message": "已拉起官方微信窗口，请用手机微信扫码登录。"}
        if self.os_name == "macos":
            if not self._mac_install():
                return _err("NOT_INSTALLED", "未检测到官方微信客户端，请先安装。")
            if self._running(("WeChat",)):
                return {"ok": True, "launched": False, "message": "微信已在运行，请在桌面查看客户端窗口。"}
            subprocess.Popen(["open", "-a", "WeChat"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"ok": True, "launched": True, "message": "已拉起官方微信窗口，请用手机微信扫码登录。"}
        return _err("HEADLESS_SERVER", "无桌面服务器无法拉起个人微信。")

    def list_chats(self, limit=20):
        nodes, err = self._snapshot()
        if err:
            return err
        chats = _nodes_chats(nodes, max(1, min(50, int(limit))))
        return {"ok": True, "count": len(chats), "chats": chats}

    def read_messages(self, chat="", limit=20):
        chat = str(chat or "").strip()
        if not chat:
            return _err("INVALID_ARGS", "read_messages 需要提供会话标识 chat（或 to）。")
        _, err = self._snapshot()
        if err:
            return err
        err = self._open_chat(chat) or self._g3(chat)
        if err:
            return err
        messages = _nodes_messages(self._nodes_cache, max(1, min(50, int(limit))))
        return {"ok": True, "chat": chat, "title": _nodes_title(self._nodes_cache), "count": len(messages), "messages": messages}

    def send_message(self, to="", text=""):
        to, text = str(to or "").strip(), str(text or "")
        if not to or not text.strip():
            return _err("INVALID_ARGS", "send_message 必须同时提供收件人 to 与正文 text。")
        if to.lower() in FORBIDDEN or to.lower().startswith("gh_"):
            return _err("FORBIDDEN_RECIPIENT", f"禁止向系统号或公众号 ({to}) 自动发消息。")
        _, err = self._snapshot()
        if err:
            return err
        err = self._open_chat(to) or self._g3(to)
        if err:
            return err
        err = self._focus_input()
        if err:
            return err
        err = self._paste(text)
        if err:
            return err
        time.sleep(0.25)
        self._enter()
        time.sleep(0.9)
        nodes, err = self._snapshot()
        if err:
            return err
        bubbles = _nodes_messages(nodes, 3)
        readback = bubbles[-1] if bubbles else ""
        if readback and _norm(readback) == _norm(text):
            return {"ok": True, "proof": "PROOF_OK", "to": to, "text": text, "readback": readback}
        return _err("WEAK_OR_UNCONFIRMED", "未获可见气泡回读自证，严禁自动重发！请稍后 read_chat 核对。",
                    proof="WEAK_OR_UNCONFIRMED", to=to, text=text, readback=readback)

    def add_friend(self, account="", greeting=""):
        account, greeting = str(account or "").strip(), str(greeting or "").strip()
        if not re.match(r"^[A-Za-z0-9_+\-]{4,40}$", account):
            return _err("INVALID_ARGS", "add_friend 需要提供合法的微信号或手机号（4-40 位字母数字下划线）。")
        _, err = self._snapshot()
        if err:
            return err
        err = self._open_chat(account)
        if err:
            return err
        nodes, err = self._snapshot()
        if err:
            return err
        self._nodes_cache = nodes
        if any(k in _joined(nodes) for k in ("无法找到该用户", "该用户不存在", "操作过于频繁", "状态异常")):
            return _err("USER_NOT_FOUND_OR_RESTRICTED", "微信返回无法找到该用户或操作受限。", to=account)
        if any(n["role"] == "button" and n["name"] == "发消息" for n in nodes):
            return {"ok": True, "proof": "ALREADY_FRIEND", "to": account}
        target = next((n["name"] for n in nodes if "网络查找微信号" in n["name"] or "网络查找手机" in n["name"]), "")
        if not target:
            return _err("NET_LOOKUP_NOT_FOUND", "未找到『网络查找微信号』项，已安全中止。", to=account)
        err = self._press(target)
        if err:
            return err
        time.sleep(1.0)
        nodes, err = self._snapshot()
        if err:
            return err
        self._nodes_cache = nodes
        err = self._press("添加到通讯录")
        if err:
            return _err("ADD_BUTTON_NOT_FOUND", "未找到『添加到通讯录』按钮，本次未发出申请。", to=account)
        time.sleep(1.0)
        if greeting:
            if not self._focus_input() and not self._paste(greeting):
                time.sleep(0.25)
        for confirm in ("确定", "发送"):
            if not self._press(confirm):
                break
        time.sleep(1.2)
        nodes, err = self._snapshot()
        if err:
            return err
        if "等待验证" in _joined(nodes):
            return {"ok": True, "proof": "FRIEND_REQUEST_SENT_WAITING_VERIFY", "to": account, "greeting": greeting}
        if any(n["role"] == "button" and n["name"] == "发消息" for n in nodes):
            return {"ok": True, "proof": "FRIEND_ADDED_DIRECTLY", "to": account}
        return _err("UNCONFIRMED_NO_WAIT_VERIFY_STATE", "未观测到『等待验证』或『发消息』，不谎报成功。", to=account)

    def _call(self, to, kind):
        to = str(to or "").strip()
        if not to:
            return _err("INVALID_ARGS", f"{kind}_call 必须提供目标联系人 to。")
        if to.lower() in FORBIDDEN or to.lower().startswith("gh_"):
            return _err("FORBIDDEN_RECIPIENT", f"禁止向系统号或公众号 ({to}) 发起通话。")
        _, err = self._snapshot()
        if err:
            return err
        err = self._open_chat(to) or self._g3(to)
        if err:
            return err
        label = "语音通话" if kind == "voice" else "视频通话"
        err = self._press(label)
        if err:
            return _err("CALL_BUTTON_NOT_FOUND", f"未找到『{label}』按钮，本次未拨出。", to=to)
        time.sleep(1.4)
        nodes, err = self._snapshot()
        if err:
            return err
        if any(m in _joined(nodes) for m in CALL_MARKERS):
            return {"ok": True, "proof": "CALL_INITIATED_G3_VERIFIED", "call_type": kind, "to": to,
                    "note": "已发起呼叫（响铃中）。绝不可谎称对方已接听。"}
        return _err("CALL_UNCONFIRMED", "未观测到呼叫弹窗，不谎报已拨出。", to=to, call_type=kind)

    def voice_call(self, to=""):
        return self._call(to, "voice")

    def video_call(self, to=""):
        return self._call(to, "video")

    def execute(self, action, args=None):
        act = str(action or "").strip()
        args = dict(args or {})
        if act in UNSUPPORTED:
            return _err("UNSUPPORTED_NATIVE", UNSUPPORTED[act], action=act)
        act = ALIASES.get(act, act)
        if act not in ("status", "launch", "list_chats", "read_messages", "send_message", "add_friend", "voice_call", "video_call"):
            return _err("UNKNOWN_ACTION", f"未知的原生微信动作: {act}", action=act)
        to = str(args.get("to") or args.get("account") or args.get("chat") or "").strip()
        if act in ("send_message", "voice_call", "video_call") and to and (to.lower() in FORBIDDEN or to.lower().startswith("gh_")):
            return _err("FORBIDDEN_RECIPIENT", f"禁止向系统号或公众号 ({to}) 执行 {act}。")
        if not self._lock.acquire(blocking=False):
            return _err("UI_LOCK_BUSY", "微信单驱动锁正忙，请几秒后再试。")
        try:
            limit = max(1, min(50, int(args.get("limit") or 20)))
            if act == "status":
                return self.status()
            if act == "launch":
                return self.launch()
            if act == "list_chats":
                return self.list_chats(limit)
            if act == "read_messages":
                return self.read_messages(str(args.get("chat") or args.get("to") or args.get("query") or ""), limit)
            if act == "send_message":
                return self.send_message(to, str(args.get("text") or ""))
            if act == "add_friend":
                return self.add_friend(str(args.get("account") or args.get("to") or ""), str(args.get("greeting") or args.get("text") or ""))
            if act == "voice_call":
                return self.voice_call(to)
            return self.video_call(to)
        except Exception as exc:
            return _err("DRIVER_ERROR", f"原生驱动异常：{type(exc).__name__}: {exc}")
        finally:
            self._lock.release()


def _load_driver():
    """Prefer the full repo driver when running inside an Atlas checkout."""
    try:
        repo_root = Path(__file__).resolve().parents[1]
        if (repo_root / "services" / "hud" / "wechat_native.py").is_file():
            if str(repo_root) not in sys.path:
                sys.path.insert(0, str(repo_root))
            from services.hud.wechat_native import NativeWeChatDriver
            return NativeWeChatDriver()
    except Exception:
        pass
    return _EmbeddedDriver()


# --------------------------------------------------------------------------- pairing & token storage
def _device_id() -> str:
    raw = f"{socket.gethostname()}:{platform.system()}:{platform.machine()}"
    return "dev-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _ssl_context(insecure: bool) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _save_token(server: str, token: str, device_id: str) -> None:
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"server": server.rstrip("/"), "token": token, "device_id": device_id}, ensure_ascii=False)
    fd = os.open(str(TOKEN_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload.encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(str(TOKEN_FILE), 0o600)
    except OSError:
        pass


def _load_token() -> dict:
    try:
        return json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _pair(server: str, code: str, insecure: bool) -> dict:
    body = json.dumps({"code": code, "device_id": _device_id(),
                       "os": platform.system(), "hostname": socket.gethostname()}).encode("utf-8")
    req = urllib.request.Request(server.rstrip("/") + "/api/atlas/wechat-companion/pair",
                                 data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=25, context=_ssl_context(insecure)) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not data.get("ok") or not data.get("token"):
        raise RuntimeError(data.get("message") or "配对失败：服务器未返回令牌")
    return data


# --------------------------------------------------------------------------- reverse WSS session
def _status_payload(driver, device_id: str) -> dict:
    result = driver.execute("status", {})
    return {
        "device_id": device_id,
        "os": result.get("os", _os_name()),
        "hostname": socket.gethostname(),
        "installed": result.get("installed") is True,
        "running": result.get("running") is True,
        "login_state": result.get("login_state", "unknown"),
        "ui_automation_ready": result.get("ui_automation_ready") is True,
        "message": result.get("message", ""),
    }


async def _heartbeat(ws, driver, device_id: str) -> None:
    while True:
        await asyncio.sleep(15)
        payload = await asyncio.to_thread(_status_payload, driver, device_id)
        await ws.send(json.dumps({"type": "status", **payload}, ensure_ascii=False))


async def _serve(ws, driver, device_id: str) -> None:
    payload = await asyncio.to_thread(_status_payload, driver, device_id)
    await ws.send(json.dumps({"type": "hello", **payload}, ensure_ascii=False))
    print(f"[atlas-companion] 已连接 · 本机状态：{payload.get('login_state')} · {payload.get('message')}", flush=True)
    hb = asyncio.create_task(_heartbeat(ws, driver, device_id))
    try:
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(msg, dict) or msg.get("type") != "exec":
                continue
            req_id = str(msg.get("req_id") or "")
            action = str(msg.get("action") or "")
            args = msg.get("args") if isinstance(msg.get("args"), dict) else {}
            print(f"[atlas-companion] 执行 {action} {json.dumps(args, ensure_ascii=False)[:180]}", flush=True)
            result = await asyncio.to_thread(driver.execute, action, args)
            print(f"[atlas-companion] 结果 ok={result.get('ok')} proof={result.get('proof', '')} code={result.get('code', '')}", flush=True)
            await ws.send(json.dumps({"type": "result", "req_id": req_id,
                                      "output": json.dumps(result, ensure_ascii=False)}, ensure_ascii=False))
            if action == "launch":
                fresh = await asyncio.to_thread(_status_payload, driver, device_id)
                await ws.send(json.dumps({"type": "status", **fresh}, ensure_ascii=False))
    finally:
        hb.cancel()


async def _run(server: str, token: str, device_id: str, insecure: bool, driver) -> int:
    import websockets
    from websockets.exceptions import ConnectionClosed, InvalidStatus

    url = server.rstrip("/")
    url = ("wss://" + url[len("https://"):]) if url.startswith("https://") else \
          ("ws://" + url[len("http://"):]) if url.startswith("http://") else url
    url += "/ws/wechat-companion"
    backoff = 1.0
    while True:
        kwargs = {"additional_headers": {"Authorization": f"Bearer {token}"},
                  "ping_interval": 20, "close_timeout": 5, "max_size": 4 * 1024 * 1024}
        if url.startswith("wss://"):
            kwargs["ssl"] = _ssl_context(insecure)
        try:
            try:
                ws = await websockets.connect(url, **kwargs)
            except TypeError:  # websockets < 14 legacy keyword
                kwargs["extra_headers"] = kwargs.pop("additional_headers")
                ws = await websockets.connect(url, **kwargs)
        except InvalidStatus as exc:
            if exc.response.status_code in (401, 403):
                print("[atlas-companion] 服务器拒绝了令牌（可能已吊销）。请在 HUD 第 5 步重新生成配对码。", flush=True)
                return 1
            print(f"[atlas-companion] 握手失败 HTTP {exc.response.status_code}，{backoff:.0f}s 后重试…", flush=True)
            await asyncio.sleep(backoff)
            backoff = min(60.0, backoff * 2)
            continue
        except (OSError, ssl.SSLError) as exc:
            print(f"[atlas-companion] 连接失败：{type(exc).__name__}: {exc} · {backoff:.0f}s 后重试…", flush=True)
            await asyncio.sleep(backoff)
            backoff = min(60.0, backoff * 2)
            continue
        try:
            async with ws:
                backoff = 1.0
                await _serve(ws, driver, device_id)
        except ConnectionClosed as exc:
            code = exc.rcvd.code if exc.rcvd else None
            if code in (4401, 4403):
                print(f"[atlas-companion] 配对已被服务器吊销（close {code}），干净退出。请重新配对。", flush=True)
                return 0
            print(f"[atlas-companion] 连接断开（close {code}），{backoff:.0f}s 后自动重连…", flush=True)
        except (OSError, ssl.SSLError) as exc:
            print(f"[atlas-companion] 连接异常：{type(exc).__name__}: {exc} · {backoff:.0f}s 后自动重连…", flush=True)
        await asyncio.sleep(backoff)
        backoff = min(60.0, backoff * 2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Atlas WeChat Desktop Companion（免 SSH 反向连接，仅官方客户端辅助功能）")
    parser.add_argument("--server", help="Atlas 服务器地址，例如 https://YOUR-ATLAS-HOST:8119")
    parser.add_argument("--code", help="HUD 第 5 步生成的一次性配对码 ATLS-XXXX-XXXX")
    parser.add_argument("--insecure", action="store_true", help="允许自签名 HTTPS 证书（局域网预览）")
    parser.add_argument("--status", action="store_true", help="只打印本机微信检测状态后退出（不联网）")
    args = parser.parse_args(argv)

    driver = _load_driver()
    if args.status:
        print(json.dumps(driver.execute("status", {}), ensure_ascii=False, indent=2))
        return 0

    try:
        import websockets  # noqa: F401
    except ImportError:
        extra = " uiautomation" if _os_name() == "windows" else ""
        print("缺少依赖 websockets。请先在本机执行：\n\n"
              f"    pip install websockets{extra}\n\n"
              "然后重新运行本脚本。", flush=True)
        return 1

    saved = _load_token()
    server = (args.server or saved.get("server") or "").rstrip("/")
    if args.code:
        if not server:
            print("首次配对需要 --server，例如：--server https://YOUR-ATLAS-HOST:8119", flush=True)
            return 1
        try:
            data = _pair(server, args.code, args.insecure)
        except Exception as exc:
            print(f"配对失败：{exc}\n请确认配对码未过期（10 分钟有效、一次性），或加 --insecure 信任自签证书。", flush=True)
            return 1
        _save_token(server, data["token"], data.get("device_id") or _device_id())
        print(f"[atlas-companion] 配对成功 · device_id={data.get('device_id')} · 令牌已保存到 {TOKEN_FILE}（0600）", flush=True)
        saved = _load_token()
    token = saved.get("token", "")
    server = server or saved.get("server", "")
    if not token or not server:
        print("尚未配对。请在 Atlas HUD 第 5 步「连接个人微信」生成配对码，然后运行：\n\n"
              "    python atlas_wechat_companion.py --server https://YOUR-ATLAS-HOST:8119 --code ATLS-XXXX-XXXX\n", flush=True)
        return 1
    device_id = saved.get("device_id") or _device_id()
    print(f"[atlas-companion] 反向连接 {server} （免 SSH，仅出站 WSS）· Ctrl+C 退出", flush=True)
    try:
        return asyncio.run(_run(server, token, device_id, args.insecure, driver))
    except KeyboardInterrupt:
        print("\n[atlas-companion] 已手动退出。", flush=True)
        return 0


if __name__ == "__main__":
    sys.exit(main())