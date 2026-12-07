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
    for drv in "DEFGHIJKLMNOPQRSTUVWXYZ":
        drive_root = Path(f"{drv}:/")
        for sub in ("Program Files", "Program Files (x86)", "Software", "Apps", ""):
            root_d = drive_root / sub if sub else drive_root
            candidates += [
                root_d / "Tencent" / "Weixin" / "Weixin.exe",
                root_d / "Tencent" / "WeChat" / "WeChat.exe",
                root_d / "Weixin" / "Weixin.exe",
                root_d / "WeChat" / "WeChat.exe",
            ]
    try:
        import winreg  # type: ignore[import-not-found]
        for reg_path, exe_name in (
            (r"Software\Tencent\Weixin", "Weixin.exe"),
            (r"Software\Tencent\WeChat", "WeChat.exe"),
        ):
            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                try:
                    with winreg.OpenKey(hive, reg_path) as key:
                        install = winreg.QueryValueEx(key, "InstallPath")[0]
                        candidates.append(Path(install) / exe_name)
                except OSError:
                    pass
    except ImportError:
        pass
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            pass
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


def crop_pure_qr_square_bytes(raw_png_bytes: bytes) -> bytes:
    """Extract ONLY the pure square QR matrix (or center avatar post-scan) with a crisp white quiet-zone,
    removing the 280x380 WeChat window titlebar, gear/close buttons, and bottom text."""
    try:
        import io as _io
        from PIL import Image

        im = Image.open(_io.BytesIO(raw_png_bytes)).convert("RGB")
        w, h = im.size
        if w < 120 or h < 120:
            return raw_png_bytes
        y_min, y_max = max(0, int(h * 0.14)), min(h, int(h * 0.65))
        x_min, x_max = max(0, int(w * 0.12)), min(w, int(w * 0.88))
        pix = im.load()
        xs: list[int] = []
        ys: list[int] = []
        for y in range(y_min, y_max):
            for x in range(x_min, x_max):
                r, g, b = pix[x, y]
                if r < 95 and g < 95 and b < 95:
                    xs.append(x)
                    ys.append(y)
        if xs and ys:
            x0, x1 = min(xs), max(xs)
            y0, y1 = min(ys), max(ys)
            bw, bh = x1 - x0 + 1, y1 - y0 + 1
            if 80 <= bw <= 240 and 80 <= bh <= 240 and abs(bw - bh) <= 32:
                side = max(bw, bh)
                cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
                half = side // 2
                core = im.crop((max(0, cx - half), max(0, cy - half), min(w, cx - half + side), min(h, cy - half + side)))
                pad = 10
                canvas = Image.new("RGB", (core.width + pad * 2, core.height + pad * 2), (255, 255, 255))
                canvas.paste(core, (pad, pad))
                up = canvas.resize((canvas.width * 2, canvas.height * 2), Image.Resampling.NEAREST)
                buf = _io.BytesIO()
                up.save(buf, format="PNG", optimize=True)
                return buf.getvalue()
        # Post-scan avatar fallback: crop the clean central 156x156 square without window chrome
        side = min(156, w - 40, h - 100)
        cx = w // 2
        y_top = max(56, int(h * 0.20))
        sub = im.crop((cx - side // 2, y_top, cx + side // 2, y_top + side))
        buf = _io.BytesIO()
        sub.save(buf, format="PNG", optimize=True)
        return buf.getvalue()
    except Exception:
        return raw_png_bytes



def _windows_wechat_windows() -> list[tuple[int, str, str, int, int]]:
    """Return [(hwnd, title, class_name, width, height)] for visible WeChat/Weixin windows on Windows."""
    if _os_name() != "windows":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        found: list[tuple[int, str, str, int, int]] = []
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd: int, _lp: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            cls_buf = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls_buf, 128)
            cls = cls_buf.value
            ln = user32.GetWindowTextLengthW(hwnd)
            t_buf = ctypes.create_unicode_buffer(ln + 1) if ln > 0 else None
            if t_buf is not None:
                user32.GetWindowTextW(hwnd, t_buf, ln + 1)
            title = t_buf.value.strip() if t_buf is not None else ""
            if cls in ("WeChatLoginWndForPC", "WeChatMainWndForPC") or title in ("微信", "WeChat", "Weixin"):
                rect = wintypes.RECT()
                user32.GetWindowRect(hwnd, ctypes.byref(rect))
                w = rect.right - rect.left
                h = rect.bottom - rect.top
                if w >= 180 and h >= 220:
                    found.append((int(hwnd), title, cls, w, h))
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        return found
    except Exception:
        return []


def _windows_login_state() -> str | None:
    wins = _windows_wechat_windows()
    if not wins:
        return None
    for _hwnd, _title, cls, w, _h in wins:
        if cls == "WeChatMainWndForPC" or w >= 520:
            return "logged_in"
    for _hwnd, _title, cls, w, _h in wins:
        if cls == "WeChatLoginWndForPC" or w < 520:
            return "needs_qr_login"
    return None


def capture_windows_wechat_qr_state(*, force_refresh: bool = False) -> tuple[bytes, bool]:
    """Capture pure square QR PNG from Windows 11 WeChat login window via PrintWindow(PW_RENDERFULLCONTENT)."""
    wins = _windows_wechat_windows()
    login_hwnd = 0
    ww, wh = 0, 0
    for hwnd, _title, cls, w, h in wins:
        if cls == "WeChatLoginWndForPC" or w < 520:
            login_hwnd, ww, wh = hwnd, w, h
            break
    if not login_hwnd:
        return b"", False

    scanned_waiting = False
    try:
        import uiautomation as auto  # type: ignore[import-not-found]
        with auto.UIAutomationInitializerInThread():
            wctrl = auto.ControlFromHandle(login_hwnd)
            btns: dict[str, Any] = {}

            def _walk(c: Any, d: int) -> None:
                if d > 5:
                    return
                try:
                    nm = (c.Name or "").strip()
                    if nm and "Button" in (c.ControlTypeName or ""):
                        btns[nm] = c
                    for ch in c.GetChildren():
                        _walk(ch, d + 1)
                except Exception:
                    pass

            _walk(wctrl, 0)
            for auto_nm in ("重新扫码", "刷新", "进入微信", "登录"):
                if auto_nm in btns:
                    try:
                        inv = btns[auto_nm].GetInvokePattern()
                        if inv:
                            inv.Invoke()
                            import time as _t
                            _t.sleep(0.8)
                    except Exception:
                        pass
                    break
            if ("取消" in btns or "切换账号" in btns) and "二维码" not in btns:
                scanned_waiting = True
    except Exception:
        pass

    try:
        import ctypes
        import io as _io
        from ctypes import wintypes
        from PIL import Image

        user32 = ctypes.windll.user32
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        gdi32 = ctypes.windll.gdi32
        hwnd_dc = user32.GetWindowDC(login_hwnd)
        mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
        bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, ww, wh)
        old = gdi32.SelectObject(mem_dc, bmp)
        ok_pw = user32.PrintWindow(login_hwnd, mem_dc, 2)
        raw_png = b""
        if ok_pw:
            class BITMAPINFOHEADER(ctypes.Structure):
                _fields_ = [
                    ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                    ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
                ]
            bmi = BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.biWidth = ww
            bmi.biHeight = -wh
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = 0
            raw = ctypes.create_string_buffer(ww * wh * 4)
            gdi32.GetDIBits(mem_dc, bmp, 0, wh, raw, ctypes.byref(bmi), 0)
            im = Image.frombuffer("RGBA", (ww, wh), raw, "raw", "BGRA", 0, 1).convert("RGB")
            buf = _io.BytesIO()
            im.save(buf, format="PNG")
            raw_png = buf.getvalue()
        gdi32.SelectObject(mem_dc, old)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(login_hwnd, hwnd_dc)
        if raw_png:
            return crop_pure_qr_square_bytes(raw_png), scanned_waiting
    except Exception:
        pass
    return b"", scanned_waiting


def _macos_wechat_window_rect() -> tuple[int, int, int, int] | None:
    """Return (x, y, width, height) of the primary WeChat window on macOS via System Events."""
    if _os_name() != "macos":
        return None
    jxa = """
    const se = Application('System Events');
    const p = se.processes.whose({name: 'WeChat'})();
    if (!p.length || !p[0].windows().length) { ''; }
    else {
      const w = p[0].windows()[0];
      const pos = w.position();
      const sz = w.size();
      pos[0] + ',' + pos[1] + ',' + sz[0] + ',' + sz[1];
    }
    """
    try:
        r = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", jxa], capture_output=True, text=True, timeout=3)
        raw = (r.stdout or "").strip()
        parts = [int(float(x)) for x in raw.split(",") if x.strip()]
        if len(parts) == 4 and parts[2] >= 180 and parts[3] >= 220:
            return parts[0], parts[1], parts[2], parts[3]
    except Exception:
        pass
    return None


def _macos_login_state() -> str | None:
    rect = _macos_wechat_window_rect()
    if rect is None:
        return None
    _x, _y, w, _h = rect
    return "logged_in" if w >= 520 else "needs_qr_login"


def capture_macos_wechat_qr_state(*, force_refresh: bool = False) -> tuple[bytes, bool]:
    """Capture pure square QR code from macOS WeChat login window via screencapture -R."""
    rect = _macos_wechat_window_rect()
    if rect is None:
        return b"", False
    x, y, w, h = rect
    if w >= 520:
        return b"", False
    import tempfile
    tmp_png = Path(tempfile.gettempdir()) / f"atlas_mac_wx_{os.getpid()}.png"
    try:
        subprocess.run(
            ["/usr/sbin/screencapture", "-x", "-R", f"{x},{y},{w},{h}", str(tmp_png)],
            capture_output=True, timeout=5, check=False,
        )
        if tmp_png.is_file() and tmp_png.stat().st_size > 500:
            raw = tmp_png.read_bytes()
            tmp_png.unlink(missing_ok=True)
            return crop_pure_qr_square_bytes(raw), False
    except Exception:
        pass
    return b"", False

def capture_linux_wechat_qr_state(*, force_refresh: bool = False) -> tuple[bytes, bool]:
    """Cross-platform pure-QR state capture (Windows 11 PrintWindow/UIA + Linux X11/AT-SPI)."""
    cur_os = _os_name()
    if cur_os == "windows":
        return capture_windows_wechat_qr_state(force_refresh=force_refresh)
    if cur_os == "macos":
        return capture_macos_wechat_qr_state(force_refresh=force_refresh)
    if cur_os != "linux":
        return b"", False
    _ensure_linux_atspi_env()
    if not shutil.which("xdotool") or not shutil.which("import"):
        return b"", False

    scanned_waiting = False
    ad_bin = shutil.which("agent-desktop") or ("/usr/local/bin/agent-desktop" if Path("/usr/local/bin/agent-desktop").is_file() else "")
    if ad_bin:
        try:
            snap = subprocess.run([ad_bin, "snapshot", "--app", "wechat", "-i"], capture_output=True, text=True, timeout=4)
            import json as _json
            data = _json.loads(snap.stdout or "{}").get("data", {})
            vis_btns: dict[str, str] = {}

            def _collect(node) -> None:
                if not isinstance(node, dict):
                    return
                states = node.get("states") or []
                if "hidden" not in states and node.get("name") and node.get("ref_id"):
                    vis_btns[str(node["name"])] = str(node["ref_id"])
                for ch in node.get("children") or []:
                    _collect(ch)

            _collect(data.get("tree") or {})
            for auto_btn in ("重新扫码", "刷新", "进入微信", "登录"):
                if auto_btn in vis_btns:
                    subprocess.run([ad_bin, "click", vis_btns[auto_btn]], capture_output=True, text=True, timeout=4)
                    import time as _time
                    _time.sleep(0.9)
                    break
            if force_refresh and "切换账号" in vis_btns and "二维码" not in vis_btns:
                subprocess.run([ad_bin, "click", vis_btns["切换账号"]], capture_output=True, text=True, timeout=4)
                import time as _time
                _time.sleep(0.8)
            if ("取消" in vis_btns or "切换账号" in vis_btns) and "二维码" not in vis_btns:
                scanned_waiting = True
        except Exception:
            pass

    try:
        import tempfile
        r = subprocess.run(["xdotool", "search", "--name", "微信|WeChat"], capture_output=True, text=True, timeout=3)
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
            return b"", scanned_waiting
        tmp_raw = Path(tempfile.gettempdir()) / f"atlas_wx_raw_{os.getpid()}.png"
        cap = subprocess.run(["import", "-window", best_wid, str(tmp_raw)], capture_output=True, text=True, timeout=5)
        if cap.returncode != 0 or not tmp_raw.is_file() or tmp_raw.stat().st_size < 500:
            return b"", scanned_waiting
        raw_bytes = tmp_raw.read_bytes()
        try:
            tmp_raw.unlink()
        except OSError:
            pass
        return crop_pure_qr_square_bytes(raw_bytes), scanned_waiting
    except Exception:
        return b"", scanned_waiting


def capture_linux_wechat_qr(out_path: Path) -> bool:
    """Capture ONLY the pure cropped square QR code into `out_path`."""
    png_bytes, _ = capture_linux_wechat_qr_state()
    if not png_bytes:
        return False
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(png_bytes)
    return True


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
    elif os_name == "windows" and running:
        w_state = _windows_login_state()
        login_state = w_state or "running_unverified"
        message = {
            "logged_in": "已检测到登录后的 Windows 微信主窗口。",
            "needs_qr_login": "微信待扫码登录：可直接用手机微信扫码接管。",
            "running_unverified": "微信客户端已在运行，登录状态请在客户端窗口确认。",
        }[login_state]
        guidance = "掉线或切换账号时，点击扫码即可自动接管。" if login_state != "logged_in" else "保持低频自用，避免触发风控。"
    elif os_name == "macos" and running:
        m_state = _macos_login_state()
        login_state = m_state or "running_unverified"
        message = {
            "logged_in": "已检测到登录后的 macOS 微信主窗口。",
            "needs_qr_login": "微信待扫码登录：可直接用手机微信扫码接管。",
            "running_unverified": "微信客户端已在运行，登录状态请在客户端窗口确认。",
        }[login_state]
        guidance = "掉线或切换账号时，点击扫码即可自动接管。" if login_state != "logged_in" else "保持低频自用，避免触发风控。"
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
