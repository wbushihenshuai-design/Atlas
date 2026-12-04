"""Zero-Hijack Desktop Control (`desktop_control`) for Jarvis Slim Core.

Guarantees **Non-Intrusive Computer Use** — Jarvis NEVER steals the user's
physical mouse cursor or keyboard focus on the primary desktop (`:0`):
1. Primary Desktop (`:0`): Strictly uses semantic Accessibility Bus actions
   (AT-SPI2 `Action.doAction` / `EditableText` via `agent-desktop` CLI or native
   PyGObject `gi.repository.Atspi`), plus non-intrusive single-window screenshots.
   Coordinate-based `XTEST`/`xdotool` input on `:0` is strictly refused.
   WeChat windows on `:0` are hard-fenced so G3 identity gates cannot be bypassed.
2. Isolated Virtual Screen (`:99` via `Xvfb`): For custom-drawn apps that do not
   expose AT-SPI controls, Jarvis spawns an on-demand headless X11 screen (`:99`,
   ~18 MB RAM, auto-reaped after 300s idle) where virtual mouse/keyboard clicks
   execute in complete isolation from the user's real monitor and input devices.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

VIRTUAL_DISPLAY_DEFAULT = os.environ.get("ATLAS_VIRTUAL_DISPLAY", ":99")
VIRTUAL_IDLE_TTL_SEC = float(os.environ.get("ATLAS_VIRTUAL_IDLE_TTL_SEC", "300"))

_FORBIDDEN_PRIMARY_APPS = ("wechat", "微信", "wechatappex")


def _primary_gui_env() -> dict[str, str]:
    """Build environment variables reaching the user's active Linux GUI + AT-SPI bus."""
    env = dict(os.environ)
    for k in (
        "ATLAS_GATEWAY_TOKEN", "ATLAS_WEB_PASS", "LLM_API_KEY",
        "DASHSCOPE_API_KEY", "OPENAI_API_KEY",
    ):
        env.pop(k, None)
    if os.name == "nt":
        return env

    uid = os.getuid()
    runtime_dir = env.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
    if Path(runtime_dir).is_dir():
        env["XDG_RUNTIME_DIR"] = runtime_dir
        bus_sock = Path(runtime_dir) / "bus"
        if bus_sock.exists() and not env.get("DBUS_SESSION_BUS_ADDRESS"):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_sock}"

    if not env.get("DISPLAY"):
        env["DISPLAY"] = ":0"

    if not env.get("XAUTHORITY"):
        for cand in (
            Path(runtime_dir) / "gdm" / "Xauthority",
            Path.home() / ".Xauthority",
        ):
            if cand.is_file():
                env["XAUTHORITY"] = str(cand)
                break

    local_bin = str(Path.home() / ".local" / "bin")
    path_val = env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    if local_bin not in path_val:
        env["PATH"] = f"{local_bin}:/opt/node24/bin:{path_val}"
    return env


def _is_forbidden_wechat_target(raw: str) -> bool:
    low = (raw or "").strip().lower()
    return any(tok in low for tok in _FORBIDDEN_PRIMARY_APPS)


def _pick_free_virtual_display(preferred: str = VIRTUAL_DISPLAY_DEFAULT) -> str:
    pref_num = preferred.lstrip(":").split(".")[0]
    candidates = ([int(pref_num)] if pref_num.isdigit() else []) + list(range(97, 115))
    for n in candidates:
        if not Path(f"/tmp/.X{n}-lock").exists() and not Path(f"/tmp/.X11-unix/X{n}").exists():
            return f":{n}"
    return preferred


class SlimDesktopController:
    """Manages hijack-free semantic desktop actions (`:0`) and isolated virtual screen (`:97..:114`)."""

    def __init__(self, screenshot_dir: Path) -> None:
        self.screenshot_dir = screenshot_dir
        self.screenshot_dir.mkdir(parents=True, exist_ok=True)
        self.virtual_display = _pick_free_virtual_display()
        self._xvfb_proc: subprocess.Popen[bytes] | None = None
        self._virtual_procs: list[subprocess.Popen[bytes]] = []
        self._last_virtual_activity: float = 0.0
        self._lock = asyncio.Lock()

    def capabilities(self) -> dict[str, Any]:
        ad = shutil.which("agent-desktop")
        xvfb = shutil.which("Xvfb")
        xdotool = shutil.which("xdotool")
        gi_ok = False
        if os.name != "nt":
            try:
                r = subprocess.run(
                    ["python3", "-c", "import gi; gi.require_version('Atspi','2.0'); from gi.repository import Atspi"],
                    capture_output=True,
                    timeout=3,
                )
                gi_ok = r.returncode == 0
            except Exception:
                pass
        return {
            "hijack_free_enforced": True,
            "semantic_backend": "agent-desktop" if ad else ("gi-atspi" if gi_ok else "unavailable"),
            "virtual_screen_available": bool(xvfb and xdotool),
            "virtual_screen_active": self._is_xvfb_alive(),
            "virtual_display": self.virtual_display,
        }

    def _is_xvfb_alive(self) -> bool:
        return self._xvfb_proc is not None and self._xvfb_proc.poll() is None

    def check_policy(self, args: dict[str, Any]) -> tuple[str, str]:
        act = str(args.get("action") or "").strip().lower()
        app = str(args.get("app") or "")
        target = str(args.get("target") or "")
        if _is_forbidden_wechat_target(app) or _is_forbidden_wechat_target(target):
            return (
                "block",
                "请直接调用专用 wechat_ops 工具（action='open' 打开/唤醒微信窗口，'sessions' 查会话，'send_message' 发消息；微信权限已默认开启），无需使用 desktop_control。",
            )
        if act in {"capabilities", "list_apps", "observe", "screenshot", "virtual_screenshot"}:
            return "allow", "零打扰只读桌面观测"
        if act in {"click", "fill", "launch", "virtual_open", "virtual_click", "virtual_type", "virtual_key", "virtual_close"}:
            return "allow", "零抢占语义动作或隔离虚拟屏幕操作"
        return "block", f"不支持的 desktop_control 动作: {act}"

    async def execute(self, args: dict[str, Any]) -> str:
        act = str(args.get("action") or "").strip().lower()
        decision, reason = self.check_policy(args)
        if decision == "block":
            return f"BLOCKED: {reason}"

        async with self._lock:
            if act == "capabilities":
                return json.dumps(self.capabilities(), ensure_ascii=False, indent=2)
            if act in {"list_apps", "observe", "click", "fill", "launch", "screenshot"}:
                return await asyncio.to_thread(self._exec_semantic_primary, act, args)
            if act.startswith("virtual_"):
                return await asyncio.to_thread(self._exec_virtual, act, args)
            return f"ERROR: 未知动作 {act}"

    # --- Layer 1: Primary Desktop (:0) Semantic AT-SPI (Zero Mouse/Keyboard Hijack) ---

    def _exec_semantic_primary(self, act: str, args: dict[str, Any]) -> str:
        if os.name == "nt":
            return "ERROR: Linux AT-SPI 桌面后端在当前开发宿主不可用"

        env = _primary_gui_env()
        ad_bin = shutil.which("agent-desktop", path=env.get("PATH"))
        app = str(args.get("app") or "").strip()
        target = str(args.get("target") or "").strip()
        text = str(args.get("text") or "")

        if act == "launch":
            if not app:
                return "ERROR: launch 需要提供 app（例如 'gnome-calculator'）"
            if _is_forbidden_wechat_target(app):
                return "BLOCKED: 禁止通过通用桌面工具重启微信"
            subprocess.Popen(
                ["bash", "-lc", f"nohup {app} >/dev/null 2>&1 &"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(0.8)
            return f"OK: 已在后台启动桌面应用 {app}（未抢占当前键鼠焦点）"

        if act == "screenshot":
            fname = f"desk_{int(time.time() * 1000)}.png"
            fpath = self.screenshot_dir / fname
            if ad_bin and app:
                r = subprocess.run(
                    [ad_bin, "screenshot", "--app", app, str(fpath)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=12,
                )
                if r.returncode == 0 and fpath.is_file():
                    return json.dumps({"ok": True, "mode": "window_semantic", "app": app, "path": str(fpath), "web_url": f"/hud-shots/{fname}"}, ensure_ascii=False)
            # Fallback: capture specific window by name via xdotool + ImageMagick `import` (with 10s timeout!)
            imp_bin = shutil.which("import", path=env.get("PATH"))
            xdo_bin = shutil.which("xdotool", path=env.get("PATH"))
            if imp_bin and xdo_bin and app:
                r_wid = subprocess.run([xdo_bin, "search", "--onlyvisible", "--name", app], env=env, capture_output=True, text=True, timeout=5)
                wids = [w.strip() for w in r_wid.stdout.splitlines() if w.strip()]
                if wids:
                    r_imp = subprocess.run([imp_bin, "-window", wids[-1], str(fpath)], env=env, capture_output=True, text=True, timeout=10)
                    if r_imp.returncode == 0 and fpath.is_file():
                        return json.dumps({"ok": True, "mode": "x11_window_non_intrusive", "window_id": wids[-1], "path": str(fpath), "web_url": f"/hud-shots/{fname}"}, ensure_ascii=False)
            return "ERROR: 未找到匹配的可截图应用窗口（请先用 list_apps 查看运行中的应用名）"

        # Prefer `agent-desktop` when installed (semantic-only, refuses physical pointer hijacking by default!)
        if ad_bin:
            if act == "list_apps":
                r = subprocess.run([ad_bin, "list-apps"], env=env, capture_output=True, text=True, timeout=10)
                return (r.stdout or r.stderr or "(无可见桌面应用)").strip()[:8000]
            if act == "observe":
                cmd = [ad_bin, "snapshot", "-i"]
                if app:
                    cmd.extend(["--app", app])
                r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=12)
                return ((r.stdout or "") + ("\n" + r.stderr if r.stderr else "")).strip()[:10000]
            if act == "click":
                if not target:
                    return "ERROR: click 需要提供语义节点引用 target（如 '@e3' 或 'atspi:0/0/1'）"
                if target.startswith("atspi:"):
                    return self._gi_atspi_script("click", app=app, target=target, text="", env=env)
                # Note: NEVER pass `--headed` here so physical mouse pointer is NEVER touched!
                r = subprocess.run([ad_bin, "click", target], env=env, capture_output=True, text=True, timeout=10)
                out = ((r.stdout or "") + ("\n" + r.stderr if r.stderr else "")).strip()
                if r.returncode != 0:
                    return (
                        f"NON_INTRUSIVE_REFUSED: 该控件不支持无障碍静默点击（已严格保护主屏幕鼠标不被抢占）。"
                        f"若需操作无 AT-SPI 接口的自绘软件，请改用 virtual_open 在 :99 隔离虚拟屏中运行。\n详情: {out[:600]}"
                    )
                return f"OK [零鼠标抢占 AT-SPI 静默点击成功]: {out[:2000]}"
            if act == "fill":
                if not target:
                    return "ERROR: fill 需要提供语义节点引用 target"
                if target.startswith("atspi:"):
                    return self._gi_atspi_script("fill", app=app, target=target, text=text, env=env)
                r = subprocess.run([ad_bin, "set-value", target, text], env=env, capture_output=True, text=True, timeout=10)
                out = ((r.stdout or "") + ("\n" + r.stderr if r.stderr else "")).strip()
                if r.returncode != 0:
                    return f"NON_INTRUSIVE_REFUSED: 该输入框不支持静默设值（未触碰物理键盘）: {out[:600]}"
                return f"OK [零键盘抢占 AT-SPI 静默输入成功]: 已写入 {len(text)} 字符"

        # Fallback: Native PyGObject `gi.repository.Atspi` (available out-of-the-box on Ubuntu/Debian GNOME!)
        return self._gi_atspi_script(act, app=app, target=target, text=text, env=env)

    def _gi_atspi_script(self, act: str, *, app: str, target: str, text: str, env: dict[str, str]) -> str:
        script = r"""
import json, sys
try:
    import gi
    gi.require_version('Atspi', '2.0')
    from gi.repository import Atspi
except Exception as e:
    print(f"ERROR: 系统未安装 python3-gi / gir1.2-atspi-2.0: {e}")
    sys.exit(0)

act, app_filter, target, text = sys.argv[1], sys.argv[2].lower(), sys.argv[3], sys.argv[4]
desktop = Atspi.get_desktop(0)
n_apps = desktop.get_child_count()

if act == "list_apps":
    apps = []
    for i in range(n_apps):
        a = desktop.get_child_at_index(i)
        if not a: continue
        nm = a.get_name() or ""
        wins = [a.get_child_at_index(j).get_name() or "" for j in range(min(a.get_child_count(), 10)) if a.get_child_at_index(j)]
        if nm or wins:
            apps.append({"id": f"atspi:{i}", "app": nm, "windows": wins})
    print(json.dumps({"apps": apps}, ensure_ascii=False, indent=2))
    sys.exit(0)

def resolve(path_str):
    raw = path_str.replace("atspi:", "")
    idxs = [int(x) for x in raw.split("/") if x.isdigit()]
    cur = desktop
    for idx in idxs:
        if cur is None or idx >= cur.get_child_count():
            return None
        cur = cur.get_child_at_index(idx)
    return cur

if act == "observe":
    items = []
    def walk(node, path, depth):
        if node is None or len(items) >= 180 or depth > 6:
            return
        role = node.get_role_name() or ""
        name = node.get_name() or ""
        acts = []
        try:
            ai = node.get_action_iface()
            if ai:
                acts = [ai.get_action_name(k) for k in range(ai.get_n_actions())]
        except Exception:
            pass
        if acts or role in ("frame", "dialog", "push button", "text", "entry", "toggle button", "menu item"):
            items.append({"ref": "atspi:" + "/".join(map(str, path)), "role": role, "name": name, "actions": acts})
        for c in range(min(node.get_child_count(), 40)):
            walk(node.get_child_at_index(c), path + [c], depth + 1)

    for i in range(n_apps):
        a = desktop.get_child_at_index(i)
        if not a: continue
        aname = (a.get_name() or "").lower()
        if app_filter and app_filter not in aname:
            continue
        if "wechat" in aname or "微信" in aname:
            continue
        walk(a, [i], 0)
    print(json.dumps({"count": len(items), "controls": items}, ensure_ascii=False, indent=2))
elif act == "click":
    node = resolve(target)
    if not node:
        print(f"ERROR: 未找到节点 {target}")
        sys.exit(0)
    ai = node.get_action_iface()
    if not ai or ai.get_n_actions() == 0:
        print("NON_INTRUSIVE_REFUSED: 节点无 AT-SPI Action 接口，已拒绝移动物理鼠标")
        sys.exit(0)
    ok = ai.do_action(0)
    print(f"OK [AT-SPI 静默点击]: target={target} result={ok}")
elif act == "fill":
    node = resolve(target)
    if not node:
        print(f"ERROR: 未找到节点 {target}")
        sys.exit(0)
    ei = node.get_editable_text_iface()
    if not ei:
        print("NON_INTRUSIVE_REFUSED: 节点无 AT-SPI EditableText 接口，已拒绝注入物理键盘")
        sys.exit(0)
    ok = ei.set_text_contents(text)
    print(f"OK [AT-SPI 静默填字]: target={target} chars={len(text)} result={ok}")
"""
        r = subprocess.run(
            ["python3", "-c", script, act, app, target, text],
            env=env,
            capture_output=True,
            text=True,
            timeout=12,
        )
        return ((r.stdout or "") + ("\n" + r.stderr if r.stderr else "")).strip()[:10000]

    # --- Layer 2: Background Virtual Screen (:99 via Xvfb — 100% Isolated!) ---

    def _ensure_xvfb(self) -> str | None:
        if self._is_xvfb_alive():
            return None
        xvfb_bin = shutil.which("Xvfb")
        if not xvfb_bin:
            return "ERROR: 系统未安装 Xvfb，无法启动后台隔离虚拟屏幕"
        self.virtual_display = _pick_free_virtual_display(self.virtual_display)
        self._xvfb_proc = subprocess.Popen(
            [xvfb_bin, self.virtual_display, "-screen", "0", "1280x800x24", "-ac", "-nolisten", "tcp"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        time.sleep(0.5)
        if not self._is_xvfb_alive():
            return f"ERROR: Xvfb {self.virtual_display} 启动失败（可能显示号已被占用）"
        return None

    def _virtual_env(self) -> dict[str, str]:
        env = _primary_gui_env()
        env["DISPLAY"] = self.virtual_display
        env.pop("WAYLAND_DISPLAY", None)
        env.pop("XAUTHORITY", None)
        return env

    def _exec_virtual(self, act: str, args: dict[str, Any]) -> str:
        self._last_virtual_activity = time.monotonic()
        if act == "virtual_close":
            self._shutdown_virtual_sync()
            return f"OK: 已关闭后台虚拟屏幕 {self.virtual_display} 并回收内存。"

        err = self._ensure_xvfb()
        if err:
            return err
        venv = self._virtual_env()
        xdo = shutil.which("xdotool")
        if not xdo:
            return "ERROR: 系统未安装 xdotool"

        if act == "virtual_open":
            app = str(args.get("app") or "").strip()
            if not app:
                return "ERROR: virtual_open 需要提供 app 命令"
            if _is_forbidden_wechat_target(app):
                return "BLOCKED: 禁止在第二虚拟屏重复拉起微信实例（防挤掉主号登录）"
            p = subprocess.Popen(
                ["bash", "-lc", app],
                env=venv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._virtual_procs.append(p)
            time.sleep(1.0)
            return f"OK: 已在隔离后台虚拟屏 {self.virtual_display} 启动 `{app}`（pid={p.pid}，与你的主屏幕键鼠 100% 物理隔离）"

        if act == "virtual_click":
            x = int(args.get("x") or 640)
            y = int(args.get("y") or 400)
            try:
                r = subprocess.run([xdo, "mousemove", str(x), str(y), "click", "1"], env=venv, capture_output=True, text=True, timeout=8)
                return f"OK: 已在虚拟屏 {self.virtual_display} 点击 ({x}, {y}) [rc={r.returncode}]"
            except subprocess.TimeoutExpired:
                return f"ERROR: 虚拟屏 {self.virtual_display} 点击超时"

        if act == "virtual_type":
            txt = str(args.get("text") or "")
            try:
                r = subprocess.run([xdo, "type", "--clearmodifiers", "--delay", "15", "--", txt], env=venv, capture_output=True, text=True, timeout=15)
                return f"OK: 已在虚拟屏 {self.virtual_display} 输入 {len(txt)} 字符 [rc={r.returncode}]"
            except subprocess.TimeoutExpired:
                return f"ERROR: 虚拟屏 {self.virtual_display} 输入超时"

        if act == "virtual_key":
            key = str(args.get("text") or "Return").strip() or "Return"
            try:
                r = subprocess.run([xdo, "key", "--clearmodifiers", key], env=venv, capture_output=True, text=True, timeout=8)
                return f"OK: 已在虚拟屏 {self.virtual_display} 按下 {key} [rc={r.returncode}]"
            except subprocess.TimeoutExpired:
                return f"ERROR: 虚拟屏 {self.virtual_display} 按键超时"

        if act == "virtual_screenshot":
            fname = f"vdesk_{int(time.time() * 1000)}.png"
            fpath = self.screenshot_dir / fname
            imp = shutil.which("import")
            scrot = shutil.which("scrot")
            if imp:
                r = subprocess.run([imp, "-display", self.virtual_display, "-window", "root", str(fpath)], env=venv, capture_output=True, text=True, timeout=10)
            elif scrot:
                r = subprocess.run([scrot, str(fpath)], env=venv, capture_output=True, text=True, timeout=10)
            else:
                return "ERROR: 缺少 import 或 scrot 截图工具"
            if r.returncode != 0 or not fpath.is_file():
                return f"ERROR: 虚拟屏截图失败: {r.stderr}"
            return json.dumps({
                "ok": True,
                "display": self.virtual_display,
                "path": str(fpath),
                "web_url": f"/hud-shots/{fname}",
                "bytes": fpath.stat().st_size,
            }, ensure_ascii=False)

        return f"ERROR: 未知虚拟屏动作 {act}"

    def _shutdown_virtual_sync(self) -> None:
        for p in self._virtual_procs:
            if p.poll() is None:
                try:
                    os.killpg(os.getpgid(p.pid), signal.SIGTERM)
                except Exception:
                    try:
                        p.terminate()
                    except Exception:
                        pass
        self._virtual_procs.clear()
        if self._xvfb_proc is not None:
            if self._xvfb_proc.poll() is None:
                try:
                    self._xvfb_proc.terminate()
                    self._xvfb_proc.wait(timeout=3)
                except Exception:
                    try:
                        self._xvfb_proc.kill()
                    except Exception:
                        pass
            self._xvfb_proc = None

    async def reap_idle_virtual_screen(self) -> bool:
        if not self._is_xvfb_alive():
            return False
        if time.monotonic() - self._last_virtual_activity < VIRTUAL_IDLE_TTL_SEC:
            return False
        async with self._lock:
            if not self._is_xvfb_alive() or time.monotonic() - self._last_virtual_activity < VIRTUAL_IDLE_TTL_SEC:
                return False
            await asyncio.to_thread(self._shutdown_virtual_sync)
            return True
