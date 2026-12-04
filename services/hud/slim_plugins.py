"""Pluggable Host Extensions (`wechat_ops`, `home_printer`) for Jarvis Slim Core.

Open-source clean & zero personal hardcoding:
- Extensions auto-activate when their underlying local adapters exist on disk
  OR when a private Tailscale/LAN WeChat bridge node is configured via `ATLAS_WECHAT_REMOTE_URL`.
- `wechat_ops` strictly honors the single-driver `flock` lock, G3 title identity
  verification, G5 SQLite `PROOF OK` readback contract for messages, and two-step
  `xwininfo + PID` popup verification for `voice_call` / `video_call`:
  * Never interpolates message text into a shell string (pipes UTF-8 via `stdin`);
  * Never claims a message was sent unless exit code is 0 AND `PROOF OK` is present;
  * Never auto-resends on `exit 8` / `WEAK-PROOF` (prevents duplicate messages);
  * Never claims a voice/video call was answered — only reports `CALL_INITIATED_G3_VERIFIED`.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from services.hud.wechat_companion import WeChatCompanionHub


def resolve_wechat_recipient_alias(raw_to: str) -> str:
    """Resolve generic role titles ('主人'/'女主人') via host env vars without hardcoding personal IDs."""
    t = (raw_to or "").strip()
    if not t:
        return t
    custom_raw = os.environ.get("ATLAS_WECHAT_ALIASES_JSON", "").strip()
    if custom_raw:
        try:
            cmap = json.loads(custom_raw)
            if isinstance(cmap, dict) and t in cmap and str(cmap[t]).strip():
                return str(cmap[t]).strip()
        except Exception:
            pass
    owner_id = os.environ.get("ATLAS_WECHAT_OWNER_ID", "").strip()
    if owner_id and t in ("主人", "我", "我自己", "本人", "机主", "owner"):
        return owner_id
    hostess_id = os.environ.get("ATLAS_WECHAT_HOSTESS_ID", "").strip()
    if hostess_id and t in ("女主人", "老婆", "夫人", "太太", "媳妇", "hostess"):
        return hostess_id
    return t

_FORBIDDEN_WX_RECIPIENTS = frozenset({
    "weixin", "newsapp", "fmessage", "medianote", "floatbottle", "notifymessage",
})


def _clean_env() -> dict[str, str]:
    env = dict(os.environ)
    for k in (
        "ATLAS_GATEWAY_TOKEN", "ATLAS_WEB_PASS", "LLM_API_KEY",
        "DASHSCOPE_API_KEY", "OPENAI_API_KEY",
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
        "http_proxy", "https_proxy", "all_proxy",
    ):
        env.pop(k, None)
    if os.name != "nt":
        uid = os.getuid()
        rdir = env.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
        if Path(rdir).is_dir():
            env["XDG_RUNTIME_DIR"] = rdir
            env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={rdir}/bus")
        env.setdefault("DISPLAY", ":0")
        for xauth in (Path(rdir) / "gdm" / "Xauthority", Path.home() / ".Xauthority"):
            if xauth.is_file():
                env.setdefault("XAUTHORITY", str(xauth))
                break
    return env


class SlimPluginHub:
    """Auto-discovers and executes optional local or Tailscale-bridged host plugins (WeChat, Printer)."""

    def __init__(
        self,
        *,
        wxread_bin: str | None = None,
        wxkeys_file: str | None = None,
        wxsend_script: str | None = None,
        wxsend_to_bin: str | None = None,
        wechat_remote_url: str | None = None,
        wechat_remote_token: str | None = None,
        homeprinter_bin: str | None = None,
        companion_hub: "WeChatCompanionHub | None" = None,
    ) -> None:
        home = Path.home()
        self.wxread_bin = Path(wxread_bin or os.environ.get("ATLAS_WXREAD_BIN") or (home / "bin" / "wxread"))
        self.wxkeys_file = Path(wxkeys_file or os.environ.get("ATLAS_WXKEYS_FILE") or (home / ".homehub" / "wxread" / "keys.json"))
        self.wxsend_script = Path(wxsend_script or os.environ.get("ATLAS_WXSEND_SCRIPT") or (home / ".homehub" / "wechat-send-simple.sh"))
        self.wxsend_to_bin = Path(wxsend_to_bin or os.environ.get("ATLAS_WXSEND_TO_BIN") or (home / ".homehub" / "wechat-send-to"))
        self.wechat_remote_url = (
            wechat_remote_url if wechat_remote_url is not None else os.environ.get("ATLAS_WECHAT_REMOTE_URL", "")
        ).strip().rstrip("/")
        self.wechat_remote_token = (
            wechat_remote_token if wechat_remote_token is not None else os.environ.get("ATLAS_WECHAT_REMOTE_TOKEN", "")
        ).strip()
        self.homeprinter_bin = Path(homeprinter_bin or os.environ.get("ATLAS_HOMEPRINTER_BIN") or (home / "bin" / "homeprinter"))
        self.companion_hub = companion_hub
        self.hud_emit: Any = None
        self.screenshot_dir: Path | None = None
        self.pending_qr_action: dict[str, Any] | None = None
        self.awaiting_qr_confirm: bool = False

    def refresh_setup_connection(self) -> None:
        from services.hud.setup_store import read
        connection = read().get('wechat_connection')
        if connection:
            self.wechat_remote_url = connection.get('url', '') if connection.get('mode') == 'bridge' else ''
            self.wechat_remote_token = connection.get('token', '') if connection.get('mode') == 'bridge' else ''

    def local_wechat_available(self) -> bool:
        return self.wxread_bin.is_file() and (self.wxsend_script.is_file() or self.wxsend_to_bin.is_file())

    def native_local_available(self) -> bool:
        """Desktop host (Win11/macOS/Linux desktop) with the official client installed."""
        try:
            from services.hud.wechat_native import native_local_available
            return native_local_available()
        except Exception:
            return False

    def wechat_available(self) -> bool:
        self.refresh_setup_connection()
        flag = os.environ.get("ATLAS_WECHAT_ENABLED", "auto").strip().lower()
        if flag in ("0", "false", "no", "off"):
            return False
        if flag in ("1", "true", "yes", "on"):
            return True
        if self.companion_hub is not None and self.companion_hub.is_connected:
            return True
        return self.local_wechat_available() or bool(self.wechat_remote_url) or self.native_local_available()

    def printer_available(self) -> bool:
        flag = os.environ.get("ATLAS_PRINTER_ENABLED", "auto").strip().lower()
        if flag in ("0", "false", "no", "off"):
            return False
        if flag in ("1", "true", "yes", "on"):
            return True
        return self.homeprinter_bin.is_file()

    def tool_definitions(self) -> list[dict[str, Any]]:
        defs: list[dict[str, Any]] = []
        if self.wechat_available():
            defs.append({
                "type": "function",
                "function": {
                    "name": "wechat_ops",
                    "description": (
                        "全量安全操控微信客户端（查最近消息流、列会话列表、读指定会话完整聊天记录、全文检索历史消息、"
                        "查通讯录好友、按微信号/手机号主动添加微信好友、发文字消息、发起微信语音通话或视频通话；"
                        "全部操作严格遵循单驱动 flock 锁、G3 聊天窗头像标题身份强校验、G5 数据库落盘自证与 AT-SPI 证据核验）。"
                        "铁律：1) send_message 必须见 PROOF_OK 才算发出，WEAK_OR_UNCONFIRMED 严禁重发；"
                        "2) voice_call / video_call 见 CALL_INITIATED_G3_VERIFIED 仅汇报已发起呼叫响铃，绝不谎称已接听；"
                        "3) add_friend 必须见 FRIEND_REQUEST_SENT_WAITING_VERIFY 或 FRIEND_ADDED_DIRECTLY 才算成功发出申请。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "action": {
                                "type": "string",
                                "enum": [
                                    "open",
                                    "status",
                                    "show_qr",
                                    "recent_messages",
                                    "sessions",
                                    "read_chat",
                                    "find_messages",
                                    "contacts",
                                    "add_friend",
                                    "send_message",
                                    "voice_call",
                                    "video_call",
                                    "call_dry_run",
                                ],
                                "description": (
                                    "open=打开/唤醒本机微信窗口并检查连接状态；status=检查微信登录态与最近会话概览；recent_messages=查最近消息流；sessions=列当前会话与未读摘要；read_chat=读某好友/群聊天记录；"
                                    "find_messages=按关键词搜历史消息；contacts=查好友列表；add_friend=按微信号/手机号加好友；"
                                    "send_message=发文字微信；voice_call=打微信语音；video_call=打微信视频；call_dry_run=拨号预检"
                                ),
                            },
                            "to": {
                                "type": "string",
                                "description": "目标微信号/username、手机号、备注或昵称（用于 read_chat / add_friend / send_message / voice_call / video_call）",
                            },
                            "text": {"type": "string", "description": "send_message 正文，或 add_friend 的好友验证申请语（可选）"},
                            "query": {"type": "string", "description": "contacts / recent_messages / find_messages 的搜索关键词"},
                            "since_minutes": {"type": "integer", "minimum": 1, "maximum": 10080, "description": "recent_messages 回溯分钟数，默认 120"},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "返回条数上限，默认 20"},
                        },
                        "required": ["action"],
                    },
                },
            })
        if self.printer_available():
            defs.append({
                "type": "function",
                "function": {
                    "name": "home_printer",
                    "description": "查询局域网打印机状态（纸张/墨量/在线）或执行文档打印预检与打印。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "action": {
                                "type": "string",
                                "enum": ["status", "dry_run", "print"],
                                "description": "status=查状态；dry_run=打印前校验预检；print=正式打印",
                            },
                            "file_path": {"type": "string", "description": "待打印文档路径"},
                            "md5": {"type": "string", "description": "可选文件 MD5 校验值"},
                        },
                        "required": ["action"],
                    },
                },
            })
        return defs

    def check_policy(self, tool_name: str, args: dict[str, Any], *, interactive_hud: bool = True) -> tuple[str, str]:
        if tool_name == "wechat_ops":
            from services.hud.setup_store import wechat_policy
            act = str(args.get("action") or "").strip()
            grant, grant_reason = wechat_policy(act, interactive_hud=interactive_hud)
            if grant == "block":
                return grant, grant_reason
            if act in ("open", "status", "show_qr", "recent_messages", "sessions", "read_chat", "find_messages", "contacts", "call_dry_run"):
                return "allow", "只读查阅微信消息库/会话/通讯录或拨号预检"
            if act == "add_friend":
                to = str(args.get("to") or "").strip()
                if not to or not re.match(r"^[A-Za-z0-9_+\-]{4,40}$", to):
                    return "block", "add_friend 需要提供合法的微信号或手机号 to（4-40 位字母数字下划线）"
                from services.hud.slim_tools import policy_mode

                if interactive_hud and policy_mode() == "strict":
                    return "ask", f"向微信号 {to} 发送好友申请需确认"
                return grant, grant_reason
            if act == "send_message":
                to = str(args.get("to") or "").strip()
                txt = str(args.get("text") or "").strip()
                if not to or not txt:
                    return "block", "send_message 必须同时提供收件人 to 与正文 text"
                if to.lower() in _FORBIDDEN_WX_RECIPIENTS or to.lower().startswith("gh_"):
                    return "block", f"禁止向系统号或公众号 ({to}) 自动发消息"
                from services.hud.slim_tools import check_sensitive_redline, policy_mode

                hit_sens, sens_reason = check_sensitive_redline(txt)
                if hit_sens:
                    return "ask", f"向外发送微信内容触及敏感信息（{sens_reason}）"
                if interactive_hud and policy_mode() == "strict":
                    return "ask", f"向微信联系人 {to} 发送消息需确认"
                return grant, grant_reason
            if act in ("voice_call", "video_call"):
                to = str(args.get("to") or "").strip()
                if not to:
                    return "block", f"{act} 必须提供目标联系人微信号或备注 to"
                if to.lower() in _FORBIDDEN_WX_RECIPIENTS or to.lower().startswith("gh_"):
                    return "block", f"禁止向系统号或公众号 ({to}) 发起通话"
                from services.hud.slim_tools import policy_mode

                if interactive_hud and policy_mode() == "strict":
                    return "ask", f"向微信联系人 {to} 发起{'语音' if act == 'voice_call' else '视频'}通话需确认"
                return grant, grant_reason
            return "block", f"未知的 wechat_ops 动作: {act}"

        if tool_name == "home_printer":
            act = str(args.get("action") or "").strip()
            if act in ("status", "dry_run"):
                return "allow", "打印机只读检查/预检"
            if act == "print":
                from services.hud.slim_tools import check_sensitive_redline, policy_mode

                hit_sens, sens_reason = check_sensitive_redline(str(args.get("file_path") or ""))
                if hit_sens:
                    return "ask", sens_reason
                if interactive_hud and policy_mode() == "strict":
                    return "ask", "正式启动物理打印机出纸需确认"
                return "allow", "主人授权打印直通"
            return "block", f"未知的 home_printer 动作: {act}"

        return "block", f"未知插件工具: {tool_name}"

    async def execute(self, tool_name: str, args: dict[str, Any]) -> str:
        self.refresh_setup_connection()
        if tool_name == "wechat_ops":
            from services.hud.setup_store import read
            mode = read().get('wechat_connection', {}).get('mode', 'local')
            act = str(args.get("action") or "").strip()
            hub = self.companion_hub
            # Routing priority: explicit companion mode > connected companion (no local
            # adapters) > explicit/configured remote bridge > legacy Linux helpers > native.
            if mode == "companion":
                if hub is None:
                    return json.dumps({
                        "ok": False, "code": "COMPANION_DISCONNECTED",
                        "message": "桌面伴侣未连接：请在你的 Win11/Mac 电脑运行伴侣脚本，或在 HUD 第 5 步重新配对。",
                    }, ensure_ascii=False)
                return await hub.execute(act, args)
            if (hub is not None and hub.is_connected and not self.local_wechat_available()
                    and not (mode == "bridge" and self.wechat_remote_url)):
                return await hub.execute(act, args)
            if self.wechat_remote_url and (mode == "bridge" or not self.local_wechat_available()):
                return await self._exec_remote_wechat(args)
            if self.local_wechat_available():
                return await asyncio.to_thread(self._exec_wechat, args, asyncio.get_running_loop())
            from services.hud.wechat_native import NativeWeChatDriver
            result = await asyncio.to_thread(NativeWeChatDriver().execute, act, args)
            return json.dumps(result, ensure_ascii=False)
        if tool_name == "home_printer":
            return await asyncio.to_thread(self._exec_printer, args)
        return f"ERROR: 未知插件 {tool_name}"

    async def _exec_remote_wechat(self, args: dict[str, Any]) -> str:
        headers: dict[str, str] = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.wechat_remote_token:
            b64 = base64.b64encode(f"jarvis:{self.wechat_remote_token}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {b64}"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(115.0, connect=6.0), trust_env=False) as client:
                resp = await client.post(
                    f"{self.wechat_remote_url}/api/v1/slim/wechat-ops",
                    headers=headers,
                    json=args,
                )
            if resp.status_code != 200:
                return json.dumps({
                    "ok": False,
                    "error": f"远端微信主机 ({self.wechat_remote_url}) 返回 HTTP {resp.status_code}",
                    "detail": resp.text[:400],
                }, ensure_ascii=False)
            body = resp.json()
            return str(body.get("output") or json.dumps(body, ensure_ascii=False))
        except Exception as exc:
            return json.dumps({
                "ok": False,
                "error": f"连接远端微信主机 ({self.wechat_remote_url}) 失败: {type(exc).__name__}: {exc}",
            }, ensure_ascii=False)

    def _parse_json_lines(self, raw: str) -> list[Any]:
        parsed: list[Any] = []
        for ln in (raw or "").splitlines():
            s = ln.strip()
            if not s or not (s.startswith("{") or s.startswith("[")):
                continue
            try:
                val = json.loads(s)
                if isinstance(val, list):
                    parsed.extend(val)
                else:
                    parsed.append(val)
            except json.JSONDecodeError:
                continue
        return parsed

    @staticmethod
    def describe_wechat_task(args: dict[str, Any]) -> str:
        act = str(args.get("action") or "")
        to = str(args.get("to") or "")
        txt = str(args.get("text") or "")
        if act == "send_message":
            return f"发微信给 {to}：「{txt[:28]}」"
        if act in ("voice_call", "video_call"):
            return f"给 {to} 拨打微信{'视频' if act == 'video_call' else '语音'}电话"
        if act == "add_friend":
            return f"添加微信好友 {to}"
        if act in ("recent_messages", "read_chat", "sessions"):
            return "读取最新微信消息与会话"
        return "打开并接管本机微信"

    def _emit_hud_sync(self, payload: dict[str, Any], loop: asyncio.AbstractEventLoop | None = None) -> None:
        if self.hud_emit is None:
            return
        try:
            res = self.hud_emit(payload)
            if asyncio.iscoroutine(res):
                if loop is not None:
                    asyncio.run_coroutine_threadsafe(res, loop)
                else:
                    res.close()
        except Exception:
            pass

    def _ask_owner_to_scan_qr(self, args: dict[str, Any], loop: asyncio.AbstractEventLoop | None = None) -> str:
        """Stage 1: Save pending WeChat task, show center Ask card, and have Jarvis ask whether to scan now."""
        desc = self.describe_wechat_task(args)
        if str(args.get("action") or "") not in ("status", "show_qr"):
            self.pending_qr_action = {"args": dict(args), "desc": desc, "ts": time.time()}
        self.awaiting_qr_confirm = True
        self._emit_hud_sync({
            "type": "hud_wechat_qr",
            "stage": "ask",
            "pending_desc": self.pending_qr_action["desc"] if self.pending_qr_action else desc,
        }, loop)
        return json.dumps({
            "ok": False,
            "code": "ASK_OWNER_SCAN_QR_FIRST",
            "pending_task_saved": True,
            "pending_summary": desc,
            "instruction": (
                "本机微信当前退回了登录界面。系统已暂存主人刚才的微信任务并在屏幕中央弹出询问卡！"
                "请用自然简短的一句话询问主人（严禁只说发不出去或不行）："
                "『主人，检测到本机微信退回登录页了，是否现在扫码登录？您说一声“现在扫”或点屏幕中间按钮，我马上弹出二维码，您扫完我自动加载接管并把刚才的事接着办完！』"
            ),
        }, ensure_ascii=False)

    def _exec_wechat_call(self, to: str, call_kind: str, *, dry_run: bool = False) -> str:
        if not self.wxsend_to_bin.is_file():
            return json.dumps({
                "ok": False,
                "proof": "MISSING_WXSEND_TO",
                "error": f"微信拨号驱动不存在: {self.wxsend_to_bin}",
            }, ensure_ascii=False)
        env = _clean_env()
        cmd = ["bash", str(self.wxsend_to_bin), "--to", to, "--call", call_kind]
        if self.wxkeys_file.is_file():
            cmd.extend(["--keys-file", str(self.wxkeys_file)])
        if dry_run:
            cmd.append("--dry-run")
            try:
                r = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=50)
            except subprocess.TimeoutExpired:
                return json.dumps({"ok": False, "proof": "DRY_RUN_TIMEOUT", "to": to}, ensure_ascii=False)
            combined = ((r.stdout or "") + ("\n" + r.stderr if r.stderr else "")).strip()
            ok = (r.returncode == 0 and "DRY-RUN" in combined)
            return json.dumps({
                "ok": ok,
                "proof": "DRY_RUN_G3_AND_MENU_OK" if ok else "DRY_RUN_FAILED",
                "exit_code": r.returncode,
                "to": to,
                "call_type": call_kind,
                "detail": combined[-600:],
            }, ensure_ascii=False)

        # Live call: stream stdout line-by-line; return immediately (~9s) once G3 + menu click + initial
        # post-click state sample (`t=+4s`) succeed, while letting `wechat-send-to` finish its 60s stamp/lock
        # cycle cleanly in a background reaper thread!
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        lines: list[str] = []
        clicked = False
        post_samples = 0
        start_t = time.monotonic()

        assert proc.stdout is not None
        while True:
            if time.monotonic() - start_t > 55.0:
                break
            ln = proc.stdout.readline()
            if not ln:
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
                continue
            s = ln.rstrip("\r\n")
            lines.append(s)
            if "CLICKING '" in s:
                clicked = True
            elif clicked and s.strip().startswith("t=+"):
                post_samples += 1
                if post_samples >= 2:
                    # ~4s after click: call is actively ringing on peer's WeChat! Let script finish cleanly in bg.
                    def _reap_cleanly(p: subprocess.Popen[str]) -> None:
                        try:
                            if p.stdout:
                                for _ in p.stdout:
                                    pass
                            p.wait(timeout=85)
                        except Exception:
                            try:
                                p.terminate()
                            except Exception:
                                pass

                    threading.Thread(target=_reap_cleanly, args=(proc,), daemon=True).start()
                    return json.dumps({
                        "ok": True,
                        "proof": "CALL_INITIATED_G3_VERIFIED",
                        "call_type": call_kind,
                        "to": to,
                        "note": (
                            f"已通过 G3 聊天头身份强校验并点击『{'语音通话' if call_kind == 'audio' else '视频通话'}』发起呼叫。"
                            "请如实向主人汇报“已发起微信语音/视频呼叫，请留意手机振铃”，绝不可谎称对方已接听。"
                        ),
                        "detail": "\n".join(lines[-12:])[-600:],
                    }, ensure_ascii=False)

        rc = proc.wait(timeout=10)
        combined = "\n".join(lines).strip()
        if rc == 0 and ("CALL LIKELY PLACED" in combined or "CALL-BUTTON CLICKED" in combined or clicked):
            return json.dumps({
                "ok": True,
                "proof": "CALL_INITIATED_G3_VERIFIED",
                "call_type": call_kind,
                "to": to,
                "detail": combined[-600:],
            }, ensure_ascii=False)
        reason_map = {
            3: "未找到匹配的微信好友",
            4: "匹配到多个同名好友，请提供精确微信号 username",
            5: "目标不是微信好友",
            6: "本机微信已退回登录界面（待扫码）",
            7: "G3 聊天窗标题头校验未通过（可能尚未对首次联系人执行 --learn 录入头像头图参照，或窗口被遮挡）",
            10: "微信单驱动锁正忙（另一项微信操作正在执行），请几秒后再试",
            12: "防骚扰冷却中（距上次呼叫同一联系人不足 120 秒）",
            15: "Linux 微信当前处于『已被锁定』状态，请先在手机微信解锁桌面端",
            16: "点击语音按钮后未弹出 210x126 通话菜单，本次未拨出",
        }
        return json.dumps({
            "ok": False,
            "proof": "CALL_FAILED",
            "exit_code": rc,
            "to": to,
            "call_type": call_kind,
            "reason": reason_map.get(rc, f"微信拨号脚本退出码 {rc}"),
            "detail": combined[-600:],
        }, ensure_ascii=False)

    def _exec_wechat(self, args: dict[str, Any], loop: asyncio.AbstractEventLoop | None = None) -> str:
        from services.hud import wechat_driver
        act = str(args.get("action") or "").strip()
        env = _clean_env()
        if env.get("DISPLAY"):
            os.environ.setdefault("DISPLAY", env["DISPLAY"])

        if act == "show_qr":
            self.awaiting_qr_confirm = False
            self._emit_hud_sync({
                "type": "hud_wechat_qr",
                "stage": "qr",
                "qr_url": f"/api/atlas/setup/wechat/qr.png?_t={int(time.time() * 1000)}",
                "pending_desc": self.pending_qr_action["desc"] if self.pending_qr_action else "",
            }, loop)
            return json.dumps({
                "ok": True,
                "stage": "qr_popup_shown",
                "note": "二维码已弹出到屏幕正中央并开启后台扫码监听，主人手机扫码确认后系统将自动加载接管并继续执行刚才的任务。",
            }, ensure_ascii=False)

        # Upfront live login check for read/open actions in interactive HUD (send/call also catch exit 6 below)
        det: dict[str, Any] = {}
        if act in ("open", "status", "recent_messages", "read_chat", "sessions", "contacts") and (self.hud_emit is not None or act in ("open", "status")):
            det = wechat_driver.detect_wechat_environment()
            if det.get("installed") and det.get("login_state") == "needs_qr_login":
                if not det.get("running"):
                    wechat_driver.launch_local_wechat()
                    time.sleep(1.2)
                return self._ask_owner_to_scan_qr(args, loop)

        if act in ("open", "status"):
            launch_res = wechat_driver.launch_local_wechat() if act == "open" else {"ok": True}
            sessions_preview: list[str] = []
            if self.wxread_bin.is_file():
                cmd = [str(self.wxread_bin), "sessions"]
                if self.wxkeys_file.is_file():
                    cmd.extend(["--keys-file", str(self.wxkeys_file)])
                try:
                    r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=12)
                    sessions_preview = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip() and not ln.startswith(("keys :", "scan:"))][:8]
                except Exception:
                    pass
            return json.dumps({
                "ok": True,
                "action": act,
                "launched": launch_res,
                "wechat_status": det,
                "recent_sessions_preview": sessions_preview,
                "note": "本机微信已登录且全套权限已生效，可直接查消息、发消息、加好友或发起通话。",
            }, ensure_ascii=False)

        if act == "recent_messages":
            if not self.wxread_bin.is_file():
                return f"ERROR: wxread 未安装在 {self.wxread_bin}"
            mins = max(1, min(10080, int(args.get("since_minutes") or 120)))
            lim = max(1, min(50, int(args.get("limit") or 20)))
            q = str(args.get("query") or "").strip().lower()
            since_ts = int(time.time()) - mins * 60
            cmd = [str(self.wxread_bin), "feed", "--since", str(since_ts), "--json"]
            if self.wxkeys_file.is_file():
                cmd[2:2] = ["--keys-file", str(self.wxkeys_file)]
            r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=20)
            items = self._parse_json_lines(r.stdout)
            if q:
                items = [
                    it for it in items
                    if q in json.dumps(it, ensure_ascii=False).lower()
                ]
            return json.dumps({"count": len(items[-lim:]), "messages": items[-lim:]}, ensure_ascii=False, indent=2)

        if act == "contacts":
            if not self.wxread_bin.is_file():
                return f"ERROR: wxread 未安装在 {self.wxread_bin}"
            lim = max(1, min(50, int(args.get("limit") or 25)))
            q = str(args.get("query") or args.get("to") or "").strip()
            cmd = [str(self.wxread_bin), "contacts", "--limit", str(lim)]
            if self.wxkeys_file.is_file():
                cmd[2:2] = ["--keys-file", str(self.wxkeys_file)]
            if q:
                cmd.extend(["--grep", q])
            r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=20)
            lines = [
                ln for ln in (r.stdout or "").splitlines()
                if ln.strip() and not ln.startswith(("keys :", "scan:"))
            ]
            return "\n".join(lines[: lim + 5]) or "(无匹配联系人)"

        if act == "sessions":
            if not self.wxread_bin.is_file():
                return f"ERROR: wxread 未安装在 {self.wxread_bin}"
            lim = max(1, min(50, int(args.get("limit") or 25)))
            cmd = [str(self.wxread_bin), "sessions"]
            if self.wxkeys_file.is_file():
                cmd.extend(["--keys-file", str(self.wxkeys_file)])
            r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=20)
            lines = [ln for ln in (r.stdout or "").splitlines() if ln.strip() and not ln.startswith("keys :")]
            return "\n".join(lines[: lim + 3]) or "(无会话记录)"

        if act == "read_chat":
            if not self.wxread_bin.is_file():
                return f"ERROR: wxread 未安装在 {self.wxread_bin}"
            user = resolve_wechat_recipient_alias(str(args.get("to") or args.get("query") or "").strip())
            if not user:
                return "ERROR: read_chat 需要提供联系人或群会话标识 to"
            lim = max(1, min(50, int(args.get("limit") or 20)))
            cmd = [str(self.wxread_bin), "read", "--user", user, "--limit", str(lim), "--full"]
            if self.wxkeys_file.is_file():
                cmd[2:2] = ["--keys-file", str(self.wxkeys_file)]
            r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=20)
            lines = [ln for ln in (r.stdout or "").splitlines() if not ln.startswith(("keys :", "scan:"))]
            return "\n".join(lines).strip()[-8000:] or f"(未查到与 {user} 的消息记录)"

        if act == "find_messages":
            if not self.wxread_bin.is_file():
                return f"ERROR: wxread 未安装在 {self.wxread_bin}"
            q = str(args.get("query") or args.get("text") or "").strip()
            if not q:
                return "ERROR: find_messages 需要提供搜索词 query"
            lim = max(10, min(300, int(args.get("limit") or 50) * 4))
            cmd = [str(self.wxread_bin), "find", "--text", q, "--scan", str(lim), "--full"]
            if self.wxkeys_file.is_file():
                cmd[2:2] = ["--keys-file", str(self.wxkeys_file)]
            r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=25)
            lines = [ln for ln in (r.stdout or "").splitlines() if not ln.startswith(("keys :", "scan:"))]
            return "\n".join(lines).strip()[-8000:] or f"(未搜索到包含 '{q}' 的消息)"

        if act == "add_friend":
            to = str(args.get("to") or "").strip()
            greeting = str(args.get("text") or "").strip() or os.environ.get("ATLAS_WECHAT_GREETING") or "您好，我是AI助手贾维斯"
            return self._exec_wechat_add_friend(to, greeting, env)

        if act in ("voice_call", "video_call", "call_dry_run"):
            to = resolve_wechat_recipient_alias(str(args.get("to") or "").strip())
            if not to:
                return "ERROR: 必须提供目标联系人微信号或备注 to"
            kind = "video" if act == "video_call" else "audio"
            call_res = self._exec_wechat_call(to, kind, dry_run=(act == "call_dry_run"))
            if '"exit_code": 6' in call_res and act != "call_dry_run":
                return self._ask_owner_to_scan_qr(args, loop)
            return call_res

        if act == "send_message":
            if not self.wxsend_script.is_file():
                return f"ERROR: 微信发送脚本不存在: {self.wxsend_script}"
            to = resolve_wechat_recipient_alias(str(args.get("to") or "").strip())
            raw_txt = str(args.get("text") or "").strip()
            clean_txt = re.sub(r"\s*\n+\s*", " ", raw_txt).strip()
            if not to or not clean_txt:
                return "ERROR: 收件人与正文不能为空"
            try:
                proc = subprocess.run(
                    ["bash", str(self.wxsend_script), to],
                    input=clean_txt,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=95,
                )
            except subprocess.TimeoutExpired:
                return json.dumps({
                    "ok": False,
                    "proof": "TIMEOUT_DO_NOT_BLIND_RESEND",
                    "to": to,
                    "warning": "发送超过 95s 安全阀已中止，请先用 recent_messages 检查是否已落库，勿盲目重发。",
                }, ensure_ascii=False)

            combined = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
            # Auto-learn G4 header reference once if sending to a newly added friend whose ref doesn't exist yet
            if proc.returncode == 7 and "no reference for" in combined and self.wxsend_to_bin.is_file():
                lrn = subprocess.run(
                    ["bash", str(self.wxsend_to_bin), "--to", to, "--learn", "--first-open-ok"],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=65,
                )
                if lrn.returncode == 0 and "LEARNED" in (lrn.stdout or ""):
                    proc = subprocess.run(
                        ["bash", str(self.wxsend_script), to],
                        input=clean_txt, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=95,
                    )
                    combined = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
            if proc.returncode == 6:
                return self._ask_owner_to_scan_qr(args, loop)
            if proc.returncode == 0 and "PROOF OK" in combined:
                return json.dumps({
                    "ok": True,
                    "proof": "PROOF_OK",
                    "to": to,
                    "text": clean_txt,
                    "detail": combined[-400:],
                }, ensure_ascii=False)
            if proc.returncode in (8, 11) or "WEAK-PROOF" in combined:
                return json.dumps({
                    "ok": False,
                    "proof": "WEAK_OR_UNCONFIRMED_DO_NOT_RESEND",
                    "exit_code": proc.returncode,
                    "to": to,
                    "warning": "未获强落库自证（可能 WAL 延迟），严禁自动重发！请稍后查库或如实告知主人未确认。",
                    "detail": combined[-400:],
                }, ensure_ascii=False)
            if proc.returncode == 10:
                return json.dumps({
                    "ok": False,
                    "proof": "UI_LOCK_BUSY",
                    "exit_code": 10,
                    "to": to,
                    "warning": "微信单驱动锁正忙（另一条回复进行中），本次未发出。",
                }, ensure_ascii=False)
            return json.dumps({
                "ok": False,
                "proof": "FAILED",
                "exit_code": proc.returncode,
                "to": to,
                "detail": combined[-500:],
            }, ensure_ascii=False)

        return f"ERROR: 不支持的动作 {act}"

    def _exec_wechat_add_friend(self, wxid: str, greeting: str, env: dict[str, str]) -> str:
        """Add a WeChat friend by ID/phone using the proven single-driver flock + AT-SPI verification sequence."""
        if os.name == "nt":
            return json.dumps({"ok": False, "error": "add_friend requires Linux WeChat host"}, ensure_ascii=False)
        import fcntl

        # Check if already a friend in contacts DB first
        if self.wxread_bin.is_file():
            chk = [str(self.wxread_bin), "contacts", "--grep", wxid]
            if self.wxkeys_file.is_file():
                chk[2:2] = ["--keys-file", str(self.wxkeys_file)]
            rc_c = subprocess.run(chk, env=env, capture_output=True, text=True, timeout=15)
            if "matches=0" not in (rc_c.stdout or "") and wxid.lower() in (rc_c.stdout or "").lower():
                return json.dumps({
                    "ok": True,
                    "proof": "ALREADY_FRIEND",
                    "to": wxid,
                    "detail": (rc_c.stdout or "").strip()[-400:],
                }, ensure_ascii=False)

        lock_path = self.wxkeys_file.parent.parent / ".wechat-ui.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lf = open(lock_path, "w")
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lf.close()
            return json.dumps({
                "ok": False,
                "proof": "UI_LOCK_BUSY",
                "to": wxid,
                "warning": "微信单驱动锁正忙，请几秒后重试。",
            }, ensure_ascii=False)

        def _ad(ad_args: list[str], timeout: float = 12.0) -> dict[str, Any]:
            p = subprocess.run(["agent-desktop", *ad_args], env=env, capture_output=True, text=True, timeout=timeout)
            for ln in reversed((p.stdout or "").splitlines()):
                s = ln.strip()
                if s.startswith("{"):
                    try:
                        return json.loads(s)
                    except Exception:
                        pass
            return {"ok": False, "raw": (p.stdout or "") + (p.stderr or "")}

        def _list_wx_windows() -> list[dict[str, Any]]:
            wins = _ad(["list-windows", "--app", "wechat"], timeout=8.0)
            raw = wins.get("data")
            if isinstance(raw, list):
                return [w for w in raw if isinstance(w, dict)]
            if isinstance(raw, dict):
                wlist = raw.get("windows")
                if isinstance(wlist, list):
                    return [w for w in wlist if isinstance(w, dict)]
            return []

        def _walk_nodes(node: Any, out: list[dict[str, Any]]) -> None:
            if isinstance(node, dict):
                if "hidden" in (node.get("states") or []):
                    return
                out.append(node)
                for ch in node.get("children") or []:
                    _walk_nodes(ch, out)
            elif isinstance(node, list):
                for ch in node:
                    _walk_nodes(ch, out)

        def _snap_window(win_id: str) -> list[dict[str, Any]]:
            res = _ad(["snapshot", "--window-id", win_id], timeout=10.0)
            nodes: list[dict[str, Any]] = []
            tree = (res.get("data") or {}).get("tree") if isinstance(res.get("data"), dict) else None
            if tree:
                _walk_nodes(tree, nodes)
            return nodes

        def _snap_all_windows() -> list[dict[str, Any]]:
            wlist = _list_wx_windows()
            if not wlist:
                res = _ad(["snapshot", "--app", "wechat"], timeout=10.0)
                nodes: list[dict[str, Any]] = []
                tree = (res.get("data") or {}).get("tree") if isinstance(res.get("data"), dict) else None
                if tree:
                    _walk_nodes(tree, nodes)
                return nodes
            all_nodes: list[dict[str, Any]] = []
            for w in wlist:
                wid_s = str(w.get("id") or "")
                if wid_s:
                    all_nodes.extend(_snap_window(wid_s))
            return all_nodes

        def _click_ref_center(ref_id: str) -> tuple[bool, str]:
            b = _ad(["get", "--property", "bounds", ref_id], timeout=8.0)
            data = b.get("data") if isinstance(b.get("data"), dict) else {}
            val = data.get("value") or data.get("bounds") or data
            if isinstance(val, dict) and "x" in val and "width" in val:
                w_val = float(val.get("width") or 0)
                h_val = float(val.get("height") or 0)
                if w_val <= 0 or h_val <= 0:
                    return False, f"zero_bounds:{val}"
                cx = int(round(float(val["x"]) + w_val * 0.5))
                cy = int(round(float(val["y"]) + h_val * 0.5))
                subprocess.run(["agent-desktop", "--headed", "mouse-click", "--xy", f"{cx},{cy}"], env=env, timeout=8)
                return True, f"{cx},{cy}"
            return False, str(b)[:220]

        def _ensure_main_geo() -> tuple[str, int, int] | None:
            # Find WeChat's main >=500px window (even if unmapped to tray) and ensure it is mapped/viewable
            tree_out = subprocess.run(["xwininfo", "-root", "-tree"], env=env, capture_output=True, text=True).stdout
            cand_ids: list[str] = []
            for ln in tree_out.splitlines():
                if '"wechat"' in ln.lower() and '"微信"' in ln:
                    m = re.search(r"(0x[0-9a-fA-F]+)", ln)
                    if m:
                        cand_ids.append(m.group(1))
            cand_ids.extend(subprocess.run(["xdotool", "search", "--name", "微信"], env=env, capture_output=True, text=True).stdout.splitlines())
            seen: set[str] = set()
            best = None
            for wid in cand_ids:
                wid = wid.strip()
                if not wid or wid in seen:
                    continue
                seen.add(wid)
                inf = subprocess.run(["xwininfo", "-id", wid], env=env, capture_output=True, text=True).stdout
                gm = re.search(r"-geometry\s+(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", inf)
                if not gm:
                    continue
                w, h = int(gm.group(1)), int(gm.group(2))
                if w < 500 or h < 400:
                    continue
                if "IsUnMapped" in inf:
                    subprocess.run(["xdotool", "windowmap", wid], env=env, timeout=5, check=False)
                    time.sleep(0.35)
                    inf = subprocess.run(["xwininfo", "-id", wid], env=env, capture_output=True, text=True).stdout
                if "IsViewable" not in inf:
                    continue
                g = subprocess.run(["xdotool", "getwindowgeometry", "--shell", wid], env=env, capture_output=True, text=True).stdout
                kv = dict(l.split("=", 1) for l in g.splitlines() if "=" in l)
                x = int(kv.get("X", gm.group(3)))
                y = int(kv.get("Y", gm.group(4)))
                if best is None or w * h > best[0]:
                    best = (w * h, wid, x, y)
            return (best[1], best[2], best[3]) if best else None

        def _close_aux_windows(*, keep_add_friend: bool = False) -> None:
            # Safely close auxiliary WeChat windows via their '关闭' button — NEVER send Escape to main '微信' window!
            for _ in range(3):
                closed_any = False
                for w in _list_wx_windows():
                    title = str(w.get("title") or "").strip()
                    if not title or title == "微信":
                        continue
                    if keep_add_friend and title == "添加朋友":
                        continue
                    if not w.get("visible", True):
                        continue
                    wid_aux = str(w.get("id") or "")
                    if not wid_aux:
                        continue
                    wnodes = _snap_window(wid_aux)
                    close_btn = next(
                        (n for n in wnodes if str(n.get("role") or "") == "button" and str(n.get("name") or "").strip() == "关闭" and n.get("ref_id")),
                        None,
                    )
                    if close_btn:
                        ok_c, _ = _click_ref_center(str(close_btn["ref_id"]))
                        if ok_c:
                            closed_any = True
                            time.sleep(0.3)
                if not closed_any:
                    break

        try:
            mg = _ensure_main_geo()
            if not mg:
                return json.dumps({"ok": False, "proof": "NO_MAIN_WINDOW", "to": wxid}, ensure_ascii=False)

            init_nodes = _snap_all_windows()
            if any("Linux 微信已被锁定" in str(n.get("name") or "") for n in init_nodes):
                return json.dumps({
                    "ok": False,
                    "proof": "WECHAT_LOCKED",
                    "to": wxid,
                    "reason": "Linux 微信当前处于已被锁定状态，请先在手机微信解锁桌面端。",
                }, ensure_ascii=False)

            # Close non-main overlays like '通讯录管理' / '搜一搜', keeping '添加朋友' if already open
            _close_aux_windows(keep_add_friend=True)

            def _find_add_friend_win() -> str:
                for w in _list_wx_windows():
                    if str(w.get("title") or "").strip() == "添加朋友" and w.get("visible", True) and w.get("id"):
                        return str(w["id"])
                return ""

            add_win_id = _find_add_friend_win()
            if add_win_id:
                # Direct fast-path: '添加朋友' window is already open — clear any stale card first, then search wxid!
                anodes = _snap_window(add_win_id)
                clr_btn = next((n for n in anodes if str(n.get("role") or "") == "button" and str(n.get("name") or "").strip() == "清空" and n.get("ref_id")), None)
                if clr_btn:
                    _click_ref_center(str(clr_btn["ref_id"]))
                    time.sleep(0.45)
                    anodes = _snap_window(add_win_id)
                stale_card = any(
                    str(n.get("role") or "") == "button" and str(n.get("name") or "").strip() in ("发消息", "添加到通讯录", "等待验证")
                    for n in anodes
                )
                search_tf = next((n for n in anodes if str(n.get("role") or "") == "textfield" and str(n.get("name") or "").strip() == "搜索" and n.get("ref_id")), None)
                if search_tf and not stale_card:
                    _ad(["set-value", str(search_tf["ref_id"]), wxid], timeout=6.0)
                    time.sleep(0.3)
                    anodes = _snap_window(add_win_id)
                    search_btn = next((n for n in anodes if str(n.get("role") or "") == "button" and str(n.get("name") or "").strip() == "搜索" and n.get("ref_id")), None)
                    if search_btn:
                        _click_ref_center(str(search_btn["ref_id"]))
                    else:
                        _click_ref_center(str(search_tf["ref_id"]))
                        time.sleep(0.15)
                        subprocess.run(["xdotool", "key", "--clearmodifiers", "Return"], env=env, check=False)
                    time.sleep(0.8)
                else:
                    _close_aux_windows(keep_add_friend=False)
                    add_win_id = ""

            if not add_win_id:
                wid, mx, my = mg
                subprocess.run(["xdotool", "windowactivate", "--sync", wid], env=env, timeout=5, check=False)
                time.sleep(0.2)

                # Step 1: Clear search box (272,57), focus search box (160,56), type wxid
                subprocess.run(["xdotool", "mousemove", str(mx + 272), str(my + 57)], env=env, check=True)
                time.sleep(0.12)
                subprocess.run(["xdotool", "click", "1"], env=env, check=True)
                time.sleep(0.25)
                subprocess.run(["xdotool", "mousemove", str(mx + 160), str(my + 56)], env=env, check=True)
                time.sleep(0.12)
                subprocess.run(["xdotool", "click", "1"], env=env, check=True)
                time.sleep(0.25)
                subprocess.run(["xdotool", "key", "--clearmodifiers", "ctrl+a", "BackSpace"], env=env, check=True)
                time.sleep(0.2)
                subprocess.run(["xdotool", "type", "--delay", "75", "--", wxid], env=env, check=True)
                time.sleep(1.1)

                # Step 2: Use Down arrow to focus '网络查找微信号' / '网络查找手机' item in ghost search overlay
                matched_net_lookup = False
                focused_seen: list[str] = []
                for _step in range(7):
                    nodes = _snap_all_windows()
                    for n in nodes:
                        nm = str(n.get("name") or "")
                        sts = n.get("states") or []
                        if "focused" in sts or "selected" in sts:
                            if nm:
                                focused_seen.append(nm)
                            if "网络查找微信号" in nm or "网络查找手机" in nm or ("网络查找" in nm and "搜索网络结果" not in nm):
                                matched_net_lookup = True
                                break
                    if matched_net_lookup:
                        break
                    subprocess.run(["xdotool", "key", "--clearmodifiers", "Down"], env=env, check=True)
                    time.sleep(0.45)

                if not matched_net_lookup:
                    nodes = _snap_all_windows()
                    net_node = next(
                        (n for n in nodes if ("网络查找微信号" in str(n.get("name") or "") or "网络查找手机" in str(n.get("name") or "")) and n.get("ref_id")),
                        None,
                    )
                    if net_node:
                        _ad(["focus", str(net_node["ref_id"])], timeout=5.0)
                        matched_net_lookup = True
                    else:
                        return json.dumps({
                            "ok": False,
                            "proof": "NET_LOOKUP_ITEM_NOT_FOUND",
                            "to": wxid,
                            "focused_seen": focused_seen[-8:],
                            "reason": "搜索下拉层未找到『网络查找微信号』项，已安全中止（避免误触搜一搜网页）。",
                        }, ensure_ascii=False)

                # Step 3: Press Return -> opens '添加朋友' (360x560) real window
                subprocess.run(["xdotool", "key", "--clearmodifiers", "Return"], env=env, check=True)

            # Poll specifically inside '添加朋友' window so main window nodes never pollute card state!
            add_btn_ref = ""
            profile_texts: list[str] = []
            _ui_chrome = {"添加朋友", "清空", "搜索", "关闭", "语音输入文字(按住Ctrl+Super)"}
            for _w in range(14):
                time.sleep(0.55)
                add_win_id = _find_add_friend_win()
                if not add_win_id:
                    continue
                anodes = _snap_window(add_win_id)
                names = [str(n.get("name") or "").strip() for n in anodes if str(n.get("name") or "").strip()]
                card_texts = [x for x in names if x not in _ui_chrome]
                profile_texts = card_texts
                if any(("无法找到该用户" in x or "该用户不存在" in x or "状态异常" in x or "操作过于频繁" in x) for x in names):
                    return json.dumps({
                        "ok": False,
                        "proof": "USER_NOT_FOUND_OR_RESTRICTED",
                        "to": wxid,
                        "reason": "微信返回无法找到该用户、帐号状态异常或操作受限。",
                        "texts": card_texts[:15],
                    }, ensure_ascii=False)
                btn = next((n for n in anodes if str(n.get("role") or "") == "button" and str(n.get("name") or "").strip() == "添加到通讯录" and n.get("ref_id")), None)
                if btn:
                    add_btn_ref = str(btn["ref_id"])
                    break
                wait_btn = next((n for n in anodes if str(n.get("role") or "") == "button" and str(n.get("name") or "").strip() == "等待验证"), None)
                if wait_btn:
                    return json.dumps({
                        "ok": True,
                        "proof": "ALREADY_PENDING_VERIFY",
                        "to": wxid,
                        "note": "该微信号已处于『等待验证』状态。",
                        "profile": card_texts[:12],
                    }, ensure_ascii=False)
                send_msg_btn = next((n for n in anodes if str(n.get("role") or "") == "button" and str(n.get("name") or "").strip() == "发消息" and n.get("ref_id")), None)
                if send_msg_btn:
                    return json.dumps({
                        "ok": True,
                        "proof": "ALREADY_FRIEND",
                        "to": wxid,
                        "note": "该微信号已经是您的微信好友。",
                        "profile": card_texts[:12],
                    }, ensure_ascii=False)

            if not add_btn_ref:
                return json.dumps({
                    "ok": False,
                    "proof": "ADD_BUTTON_NOT_FOUND",
                    "to": wxid,
                    "texts": profile_texts[:18],
                }, ensure_ascii=False)

            # Step 4: Click '添加到通讯录' center via bounds
            ok_clk, xy_info = _click_ref_center(add_btn_ref)
            if not ok_clk:
                return json.dumps({"ok": False, "proof": "CLICK_ADD_BTN_FAILED", "to": wxid, "detail": xy_info}, ensure_ascii=False)
            time.sleep(1.2)

            # Step 5 & 6: Handle '申请添加朋友' verification dialog (either separate dialog window or modal inside 添加朋友)
            all_nodes = _snap_all_windows()
            confirm_btn = next(
                (n for n in all_nodes if str(n.get("role") or "") == "button" and str(n.get("name") or "").strip() in ("确定", "发送") and n.get("ref_id")),
                None,
            )
            greeting_verified = ""
            if confirm_btn:
                txt_fields = [
                    n for n in all_nodes
                    if str(n.get("role") or "").lower() in ("textfield", "text", "entry", "textbox", "editbar", "documenttext")
                    and str(n.get("name") or "").strip() != "搜索"
                    and n.get("ref_id")
                ]
                if txt_fields and greeting:
                    msg_ref = str(txt_fields[0]["ref_id"])
                    _ad(["set-value", msg_ref, greeting], timeout=6.0)
                    time.sleep(0.25)
                    rb = _ad(["get", "--property", "value", msg_ref], timeout=5.0)
                    greeting_verified = str(((rb.get("data") or {}) if isinstance(rb.get("data"), dict) else {}).get("value") or "")
                _click_ref_center(str(confirm_btn["ref_id"]))
                time.sleep(1.2)

            # Step 7: Hard Proof Check — button inside '添加朋友' window MUST become '等待验证' or '发消息'!
            for _p in range(12):
                add_win_id = _find_add_friend_win()
                anodes = _snap_window(add_win_id) if add_win_id else _snap_all_windows()
                names = [str(n.get("name") or "").strip() for n in anodes if str(n.get("name") or "").strip()]
                card_info = [x for x in names if x not in _ui_chrome][:12]
                wait_node = next((n for n in anodes if str(n.get("name") or "").strip() == "等待验证"), None)
                if wait_node:
                    return json.dumps({
                        "ok": True,
                        "proof": "FRIEND_REQUEST_SENT_WAITING_VERIFY",
                        "to": wxid,
                        "greeting": greeting_verified or greeting,
                        "profile": card_info,
                    }, ensure_ascii=False)
                still_add = any(str(n.get("name") or "").strip() == "添加到通讯录" for n in anodes)
                if not still_add and any(str(n.get("role") or "") == "button" and str(n.get("name") or "").strip() == "发消息" for n in anodes):
                    return json.dumps({
                        "ok": True,
                        "proof": "FRIEND_ADDED_DIRECTLY",
                        "to": wxid,
                        "profile": card_info,
                    }, ensure_ascii=False)
                time.sleep(0.5)

            return json.dumps({
                "ok": False,
                "proof": "UNCONFIRMED_NO_WAIT_VERIFY_STATE",
                "to": wxid,
                "warning": "已点击申请但未观测到按钮变为『等待验证』或『发消息』，按铁律不谎报成功。",
            }, ensure_ascii=False)
        finally:
            # Step 8: Cleanly close auxiliary windows via '关闭' button (NEVER Escape on main!) & reset chat tab
            try:
                _close_aux_windows(keep_add_friend=False)
                mg2 = _ensure_main_geo()
                if mg2:
                    wid2, mx2, my2 = mg2
                    subprocess.run(["xdotool", "windowactivate", "--sync", wid2], env=env, timeout=4, check=False)
                    subprocess.run(["xdotool", "mousemove", str(mx2 + 272), str(my2 + 57)], env=env, check=False)
                    time.sleep(0.12)
                    subprocess.run(["xdotool", "click", "1"], env=env, check=False)
                    time.sleep(0.2)
                    subprocess.run(["xdotool", "mousemove", str(mx2 + 29), str(my2 + 117)], env=env, check=False)
                    time.sleep(0.12)
                    subprocess.run(["xdotool", "click", "1"], env=env, check=False)
            except Exception:
                pass
            lf.close()

    def _exec_printer(self, args: dict[str, Any]) -> str:
        act = str(args.get("action") or "").strip()
        if not self.homeprinter_bin.is_file():
            return f"ERROR: homeprinter 未安装在 {self.homeprinter_bin}"
        env = _clean_env()
        if act == "status":
            try:
                r = subprocess.run([str(self.homeprinter_bin), "status"], env=env, capture_output=True, text=True, timeout=8)
                return ((r.stdout or "") + ("\n" + r.stderr if r.stderr else "")).strip() or "(无输出)"
            except subprocess.TimeoutExpired:
                return "PRINTER_OFFLINE: 局域网打印机当前未响应（可能处于关机或深度休眠状态，8s 连接超时）。"
        fpath = str(args.get("file_path") or "").strip()
        md5 = str(args.get("md5") or "").strip()
        if not fpath:
            return "ERROR: 需要提供 file_path"
        cmd = [str(self.homeprinter_bin), "print-docx"]
        if act == "dry_run":
            cmd.append("--dry-run")
        if md5:
            cmd.extend(["--md5", md5])
        cmd.append(fpath)
        try:
            r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
            return f"[exit={r.returncode}]\n" + ((r.stdout or "") + ("\n" + r.stderr if r.stderr else "")).strip()
        except subprocess.TimeoutExpired:
            return "PRINTER_OFFLINE: 打印命令超时（打印机可能关机或离线）。"
