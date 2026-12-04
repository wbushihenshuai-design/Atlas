"""Cross-platform local WeChat environment detection & safe launch.

Read-only by design: detects the official desktop client (install path / process),
the OS accessibility automation readiness (Windows UI Automation, macOS Accessibility,
Linux AT-SPI2) and the optional local helper adapters. `launch_local_wechat` only ever
starts the *official* client binary so the user can scan the QR code — it never injects
into memory, patches the client or performs any destructive operation.

Login states are honest: `logged_in` / `needs_qr_login` are only claimed when the
desktop accessibility tree actually shows a main / login window; otherwise a running
client reports `running_unverified`. A Linux host without any display server reports
`headless_server` (personal WeChat needs a desktop client on a machine with a screen).
"""
from __future__ import annotations

import importlib.util
import os
import platform
import shutil
import subprocess
from pathlib import Path


def _os_name() -> str:
    system = platform.system().lower()
    return {"windows": "windows", "darwin": "macos"}.get(system, "linux")


def _has_desktop() -> bool:
    if _os_name() != "linux":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _process_running(names: tuple[str, ...]) -> bool:
    try:
        if _os_name() == "windows":
            out = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=8
            ).stdout.lower()
            return any(name.lower() in out for name in names)
        for name in names:
            if shutil.which("pgrep"):
                if subprocess.run(["pgrep", "-x", name], capture_output=True, timeout=8).returncode == 0:
                    return True
        out = subprocess.run(["ps", "-eo", "comm="], capture_output=True, text=True, timeout=8).stdout.lower()
        return any(name.lower() in out for name in names)
    except (OSError, subprocess.SubprocessError):
        return False


def _find_windows_install() -> str:
    candidates: list[Path] = []
    for env_key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "LOCALAPPDATA"):
        base = os.environ.get(env_key, "")
        if base:
            candidates += [Path(base) / "Tencent" / "WeChat" / "WeChat.exe",
                           Path(base) / "Tencent" / "Weixin" / "Weixin.exe"]
    try:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Tencent\WeChat") as key:
            install = winreg.QueryValueEx(key, "InstallPath")[0]
            candidates.append(Path(install) / "WeChat.exe")
    except (OSError, ImportError):
        pass
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return ""


def _find_macos_install() -> str:
    for app in (Path("/Applications/WeChat.app"), Path.home() / "Applications" / "WeChat.app"):
        if app.is_dir():
            return str(app)
    return ""


def _find_linux_install() -> str:
    for name in ("wechat", "weixin"):
        found = shutil.which(name)
        if found:
            return found
    for cand in ("/usr/bin/wechat", "/usr/local/bin/wechat", "/opt/wechat/wechat",
                 "/opt/apps/com.tencent.wechat/files/wechat"):
        if Path(cand).is_file():
            return cand
    return ""


def _local_helpers() -> bool:
    """Same adapter contract as SlimPluginHub: wxread + a send script (never required)."""
    home = Path.home()
    wxread = Path(os.environ.get("ATLAS_WXREAD_BIN") or (home / "bin" / "wxread"))
    send_script = Path(os.environ.get("ATLAS_WXSEND_SCRIPT") or (home / ".homehub" / "wechat-send-simple.sh"))
    send_to = Path(os.environ.get("ATLAS_WXSEND_TO_BIN") or (home / ".homehub" / "wechat-send-to"))
    return wxread.is_file() and (send_script.is_file() or send_to.is_file())


def _atspi_ready() -> bool:
    try:
        import gi

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi  # noqa: F401

        return True
    except Exception:
        return False


def _ensure_linux_atspi_env() -> None:
    """When DISPLAY is set in a user/systemd service without XDG_RUNTIME_DIR/XAUTHORITY, fill standard paths."""
    if _os_name() != "linux" or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return
    try:
        uid = os.getuid()
    except AttributeError:
        return
    rdir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
    if Path(rdir).is_dir():
        os.environ.setdefault("XDG_RUNTIME_DIR", rdir)
        if (Path(rdir) / "bus").exists():
            os.environ.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={rdir}/bus")
    for xauth in (Path(rdir) / "gdm" / "Xauthority", Path.home() / ".Xauthority"):
        if xauth.is_file():
            os.environ.setdefault("XAUTHORITY", str(xauth))
            break


def _x11_wechat_max_width() -> int:
    """Return max width (px) among X11 WeChat windows, or 0 if unavailable.
    Linux WeChat 4.x QR login window is 280x380 (also titled '微信'), whereas main chat window is >= 680px wide."""
    _ensure_linux_atspi_env()
    if not shutil.which("xdotool") or not shutil.which("xwininfo"):
        return 0
    try:
        r = subprocess.run(["xdotool", "search", "--name", "微信|WeChat"], capture_output=True, text=True, timeout=3)
        max_w = 0
        for wid in (r.stdout or "").splitlines():
            wid = wid.strip()
            if not wid:
                continue
            wi = subprocess.run(["xwininfo", "-id", wid], capture_output=True, text=True, timeout=2)
            out = wi.stdout or ""
            if "IsUnMapped" in out:
                continue
            for ln in out.splitlines():
                if "Width:" in ln:
                    try:
                        max_w = max(max_w, int(ln.split(":", 1)[1].strip()))
                    except ValueError:
                        pass
        return max_w
    except Exception:
        return 0


def _atspi_login_state() -> str | None:
    """Inspect AT-SPI2 visible controls + X11 window width to distinguish 280x380 QR login from main window."""
    _ensure_linux_atspi_env()
    max_w = _x11_wechat_max_width()
    if 0 < max_w < 480:
        return "needs_qr_login"
    if not _atspi_ready():
        return "logged_in" if max_w >= 600 else None
    try:
        from gi.repository import Atspi

        desktop = Atspi.get_desktop(0)
        for i in range(desktop.get_child_count()):
            app = desktop.get_child_at_index(i)
            if app is None:
                continue
            name = (app.get_name() or "").lower()
            if not any(key in name for key in ("wechat", "weixin", "微信")):
                continue
            vis_names: list[str] = []

            def _walk(node, budget: list[int]) -> None:
                if node is None or budget[0] <= 0:
                    return
                budget[0] -= 1
                try:
                    st = node.get_state_set()
                    hidden = st is not None and st.contains(Atspi.StateType.HIDDEN)
                    nm = (node.get_name() or "").strip()
                    if nm and not hidden:
                        vis_names.append(nm)
                    cnt = min(16, node.get_child_count())
                    for k in range(cnt):
                        _walk(node.get_child_at_index(k), budget)
                except Exception:
                    return

            for j in range(app.get_child_count()):
                window = app.get_child_at_index(j)
                title = (window.get_name() or "") if window is not None else ""
                if "登录" in title or "二维码" in title or "login" in title.lower():
                    return "needs_qr_login"
                _walk(window, [90])

            joined = " | ".join(vis_names)
            if any(tok in joined for tok in ("二维码", "扫码登录", "仅传输文件", "重新扫码", "进入微信", "切换账号")):
                return "needs_qr_login"
            if max_w >= 560 or any(tok in joined for tok in ("通讯录", "收藏", "聊天", "搜索")):
                return "logged_in"
            return "needs_qr_login" if max_w > 0 else "logged_in"
    except Exception:
        return "logged_in" if max_w >= 600 else None
    return None


def capture_linux_wechat_qr(out_path: Path) -> bool:
    """Capture the live Linux WeChat login QR window on :0 into `out_path` without killing WeChat."""
    if _os_name() != "linux":
        return False
    _ensure_linux_atspi_env()
    if not shutil.which("xdotool") or not shutil.which("import"):
        return False
    # If QR expired ('重新扫码' visible) or 1-tap '进入微信' is visible, click via agent-desktop if present
    ad_bin = shutil.which("agent-desktop") or ("/usr/local/bin/agent-desktop" if Path("/usr/local/bin/agent-desktop").is_file() else "")
    if ad_bin:
        try:
            snap = subprocess.run([ad_bin, "snapshot", "--app", "wechat", "-i"], capture_output=True, text=True, timeout=5)
            import json as _json
            data = _json.loads(snap.stdout or "{}").get("data", {})

            def _find_visible_btn(node, targets):
                if not isinstance(node, dict):
                    return None
                states = node.get("states") or []
                if "hidden" not in states and node.get("name") in targets and node.get("ref_id"):
                    return (node["name"], node["ref_id"])
                for ch in node.get("children") or []:
                    hit = _find_visible_btn(ch, targets)
                    if hit:
                        return hit
                return None

            hit = _find_visible_btn(data.get("tree") or {}, {"重新扫码", "进入微信", "登录"})
            if hit:
                subprocess.run([ad_bin, "click", hit[1]], capture_output=True, text=True, timeout=5)
                import time as _time
                _time.sleep(1.2)
        except Exception:
            pass
    try:
        r = subprocess.run(["xdotool", "search", "--name", "微信|WeChat"], capture_output=True, text=True, timeout=4)
        best_wid = ""
        for wid in (r.stdout or "").splitlines():
            wid = wid.strip()
            if not wid:
                continue
            wi = subprocess.run(["xwininfo", "-id", wid], capture_output=True, text=True, timeout=2)
            out = wi.stdout or ""
            if "IsViewable" in out and "Width:" in out:
                best_wid = wid
                break
        if not best_wid:
            wids = [w.strip() for w in (r.stdout or "").splitlines() if w.strip()]
            best_wid = wids[0] if wids else ""
        if not best_wid:
            return False
        out_path.parent.mkdir(parents=True, exist_ok=True)
        cap = subprocess.run(["import", "-window", best_wid, str(out_path)], capture_output=True, text=True, timeout=6)
        return cap.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 1000
    except Exception:
        return False


def _ui_automation_ready(os_name: str) -> bool:
    if os_name == "windows":
        return any(importlib.util.find_spec(mod) is not None for mod in ("uiautomation", "pywinauto"))
    if os_name == "linux":
        return _atspi_ready()
    try:
        from ApplicationServices import AXIsProcessTrusted  # type: ignore[import-not-found]

        return bool(AXIsProcessTrusted())
    except Exception:
        return False


def detect_wechat_environment() -> dict:
    """Honest cross-platform snapshot; never touches the client beyond read-only queries."""
    os_name = _os_name()
    desktop = _has_desktop()
    if os_name == "windows":
        install_path = _find_windows_install()
        running = _process_running(("WeChat.exe", "Weixin.exe"))
    elif os_name == "macos":
        install_path = _find_macos_install()
        running = _process_running(("WeChat",))
    else:
        install_path = _find_linux_install()
        running = _process_running(("wechat", "weixin", "WeChatAppEx"))
    installed = bool(install_path)
    helpers = _local_helpers() if os_name == "linux" else False
    automation = _ui_automation_ready(os_name)
    # Consistent with NativeWeChatDriver.status(): a desktop host with the official
    # client installed can be taken over natively (UIA/AX/AT-SPI2, or legacy Linux helpers).
    native_driver_ready = bool(desktop and installed and (automation or helpers))

    if os_name == "linux" and not desktop:
        login_state = "headless_server"
        message = "当前是无桌面 Linux 服务器：个人微信需要一台带桌面的本机客户端。"
        guidance = "可在带桌面的电脑安装微信后使用本机助手，或在「高级选项」配置远程桥接设备。"
    elif not installed and not (helpers and running):
        login_state = "not_installed"
        message = "未检测到官方微信客户端。"
        guidance = {"windows": "请先安装 Windows 版微信（WeChat / Weixin），再回来重新检测。",
                    "macos": "请先从 App Store 或微信官网安装 macOS 版微信，再回来重新检测。",
                    "linux": "请先安装官方微信 Linux 版（或发行版软件源中的 wechat），再回来重新检测。"}[os_name]
    elif os_name == "linux" and installed:
        atspi_state = _atspi_login_state() if automation else None
        if atspi_state:
            login_state = atspi_state
        elif running:
            login_state = "running_unverified"
        else:
            login_state = "needs_qr_login"
        message = {"logged_in": "已检测到登录后的微信主窗口。",
                   "needs_qr_login": "微信待扫码登录：拉起客户端后用手机微信扫码。",
                   "running_unverified": "微信进程已在运行，登录状态请在客户端窗口确认。"}[login_state]
        guidance = "掉线或切换账号时，点击下方按钮重新拉起微信扫码登录。" if login_state != "logged_in" else "保持低频自用，避免触发风控。"
    elif running:
        login_state = "running_unverified"
        message = "微信客户端已在运行，登录状态请在客户端窗口确认。"
        guidance = "若已掉线，请在微信窗口重新扫码登录。"
    else:
        login_state = "needs_qr_login"
        message = "微信待扫码登录：拉起客户端后用手机微信扫码。"
        guidance = "点击下方按钮拉起本机微信窗口。"

    if os_name == "macos":
        guidance += " 首次使用请在「系统设置 → 隐私与安全性 → 辅助功能」中授权本程序。"
    elif os_name == "windows" and not automation:
        guidance += " 如需自动操作，请先安装 Python 库 uiautomation 或 pywinauto。"
    elif os_name == "linux" and desktop and not automation:
        guidance += " 如需自动操作，请安装 AT-SPI2（gir1.2-atspi-2.0 / python3-gi）。"

    return {"ok": True, "os": os_name, "desktop": desktop, "installed": installed,
            "install_path": install_path, "running": running, "ui_automation_ready": automation,
            "native_driver_ready": native_driver_ready,
            "local_helpers": helpers, "login_state": login_state, "message": message, "guidance": guidance}


def launch_local_wechat() -> dict:
    """Safely bring up the official client window for QR login. Never injects or patches."""
    env = detect_wechat_environment()
    if env["login_state"] == "headless_server":
        return {"ok": False, "launched": False,
                "message": "无桌面服务器无法拉起个人微信：请在带桌面的本机安装并登录微信，或使用远程桥接设备。"}
    if not env["installed"]:
        return {"ok": False, "launched": False,
                "message": "未检测到官方微信客户端，请先在本机安装微信后再试。"}
    if env["running"]:
        return {"ok": True, "launched": False,
                "message": "微信已在运行，请在桌面查看客户端窗口；掉线时请在窗口内重新扫码。"}
    try:
        if env["os"] == "windows":
            os.startfile(env["install_path"])  # type: ignore[attr-defined]  # noqa: S606
        elif env["os"] == "macos":
            subprocess.Popen(["open", "-a", "WeChat"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.Popen([env["install_path"]], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "launched": False, "message": f"拉起官方微信失败：{exc}"}
    return {"ok": True, "launched": True,
            "message": "已拉起官方微信窗口，请在客户端用手机微信扫码登录。"}
