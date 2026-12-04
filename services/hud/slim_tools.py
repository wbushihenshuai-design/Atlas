"""Host System Control + `vercel-labs/agent-browser` + Zero-Hijack Desktop + Plugins for Jarvis Slim Core.

Design goals:
1. Fast & practical: read-only observability commands (`df`, `free`, `ps`, `ss`,
   `docker ps`, `systemctl status`, `journalctl`, `git status`, host file reads,
   `agent-browser` accessibility snapshots, AT-SPI2 semantic desktop observation,
   `wechat_ops` message/contact reads) execute immediately with ZERO approval popups.
2. Non-Intrusive Computer Use: `desktop_control` strictly uses AT-SPI2 semantic
   actions on `:0` (never moving the user's mouse or hijacking keyboard focus) and
   isolates coordinate clicks inside an on-demand `:99` `Xvfb` virtual screen.
3. Safe & auditable: system-modifying commands and external file writes require
   1-tap HUD approval (`needs_approval` / `ask`).
4. Hard red-lines (`blocked`): catastrophic commands, touching protected host
   services (`dsh`, `openviking`, `ollama`, `wechat`, `wechat-bridge`, `homevoice`),
   reading secret/key files, and SSRF against cloud metadata are strictly refused.
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import math
import os
import platform
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from services.hud.slim_desktop import SlimDesktopController
from services.hud.slim_memory import SlimStore
from services.hud.slim_plugins import SlimPluginHub
from services.web import WebError, WebService

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRATCH_WORKSPACE = (REPO_ROOT / "workspace").resolve()
SCRATCH_WORKSPACE.mkdir(parents=True, exist_ok=True)
HOST_LABEL = (os.environ.get("ATLAS_HOST_LABEL") or platform.node() or "Linux Host").strip()
DEFAULT_HOST_ROOT = Path(
    os.environ.get("ATLAS_HOST_DEFAULT_CWD", str(Path.home()) if os.name != "nt" else str(REPO_ROOT))
)
DATA_ROOT = Path(os.environ.get("ATLAS_DATA_SERVICES_ROOT", str(REPO_ROOT / "data-services")))
SCREENSHOT_DIR = (DATA_ROOT / "hud" / "screenshots").resolve()
SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)


def _discover_agent_browser() -> str:
    explicit = os.environ.get("ATLAS_AGENT_BROWSER_BIN", "").strip()
    if explicit:
        return explicit
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "")
        for cand in (
            Path(appdata) / "npm" / "agent-browser.cmd" if appdata else Path(""),
            REPO_ROOT / ".venv" / "Scripts" / "agent-browser.exe",
        ):
            if str(cand) and cand.is_file():
                return str(cand)
    else:
        for cand in (
            Path.home() / ".local" / "bin" / "agent-browser",
            Path("/usr/local/bin/agent-browser"),
        ):
            if cand.is_file():
                return str(cand)
    return shutil.which("agent-browser") or "agent-browser"


def _discover_chromium() -> str:
    explicit = os.environ.get("ATLAS_CHROMIUM_BIN", "").strip()
    if explicit:
        return explicit
    if os.name == "nt":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pfx86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        lad = os.environ.get("LOCALAPPDATA", "")
        win_cands = [
            Path(pfx86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(pfx86) / "Google" / "Chrome" / "Application" / "chrome.exe",
        ]
        if lad:
            win_cands.append(Path(lad) / "Google" / "Chrome" / "Application" / "chrome.exe")
            win_cands.append(Path(lad) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
        for cand in win_cands:
            if cand.is_file():
                return str(cand)
    elif os.sys.platform == "darwin":
        for cand in (
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
        ):
            if cand.is_file():
                return str(cand)
    else:
        home = Path.home()
        for cand in (
            home / ".local" / "bin" / "chrome-headless-shell",
            home / ".local" / "share" / "jarvis" / "browser" / "chrome-headless-shell-linux64" / "chrome-headless-shell",
            Path("/usr/bin/chromium"),
            Path("/usr/bin/chromium-browser"),
            Path("/usr/bin/google-chrome"),
            Path("/usr/bin/google-chrome-stable"),
        ):
            if cand.is_file():
                return str(cand)
    for name in ("msedge", "chrome", "chromium", "chromium-browser", "google-chrome", "chrome-headless-shell"):
        found = shutil.which(name)
        if found:
            return found
    return "msedge.exe" if os.name == "nt" else "/usr/bin/chromium"


AGENT_BROWSER_BIN = _discover_agent_browser()
CHROMIUM_BIN = _discover_chromium()
BROWSER_SESSION = os.environ.get("ATLAS_AGENT_BROWSER_SESSION", "jarvis")
BROWSER_IDLE_TTL_SEC = float(os.environ.get("ATLAS_BROWSER_IDLE_TTL_SEC", "180"))

# HUD live browser window: iPhone 13 Pro Max logical viewport by default.
BROWSER_MOBILE_VIEWPORT = (402, 874)
BROWSER_DESKTOP_VIEWPORT = (1280, 800)
BROWSER_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
BROWSER_SHOT_KEEP = 15  # prune older browser_* frames so disk never fills up

MAX_TEXT_OUTPUT = 16_000
MAX_FILE_READ_BYTES = 512 * 1024

# --- Hard Security Boundaries -------------------------------------------------
_CATASTROPHIC_RE = re.compile(
    r"(?:^|[\s;&|()])(?:"
    r"rm\s+(?:-[^\s]+\s+)*-(?:r|f|rf|fr)\s+/(?:\s|$|\*)|"
    r"rm\s+(?:-[^\s]+\s+)*/(?:etc|boot|usr|var|lib|bin|sbin|root|home)(?:\s|/|$)|"
    r"mkfs(?:\.\w+)?(?:\s|$)|dd\s+if=|shutdown(?:\s|$)|reboot(?:\s|$)|poweroff(?:\s|$)|init\s+[06]|"
    r":\(\)\s*\{|chmod\s+-R\s+777\s+/)"
)

# Protected host services & locks (dsh, openviking, ollama, wechat, wechat-bridge, homevoice)
_PROTECTED_MUTATE_RE = re.compile(
    r"(?:"
    r"systemctl\s+(?:--user\s+)?(?:stop|restart|reload|disable|mask|kill)\s+[^\n;]*"
    r"\b(?:dsh(?:-web)?(?:\.service)?|openviking(?:\.service)?|ollama(?:\.service)?|wechat(?:-bridge)?(?:\.service)?|homevoice(?:\.service)?)\b|"
    r"service\s+(?:dsh|openviking|ollama|wechat|wechat-bridge)\s+(?:stop|restart|reload)|"
    r"(?:pkill|killall)\s+[^\n;]*\b(?:dsh|node|openviking|ollama|wechat|WeChatAppEx)\b|"
    r"\.dsh/profiles/web/node_modules|"
    r"\.wechat-ui\.lock"
    r")",
    re.IGNORECASE,
)

_SECRET_PATH_RE = re.compile(
    r"(?:"
    r"/etc/atlas\.env|"
    r"jarvis\.env|"
    r"dsh-wechat\.env|"
    r"/etc/shadow|/etc/gshadow|"
    r"/proc/[^/\s]+/environ|"
    r"dashscope-key\.txt|gw-token\.txt|srv-web\.pass"
    r")",
    re.IGNORECASE,
)

# High-stakes sensitive domains that REQUIRE human confirmation (`ask`) in default `redline_only` mode:
# 1) Spending money / payment / checkout / crypto wallets & transfers
# 2) Passwords / accounts / SSH keys / keyrings / 2FA / face & camera biometrics
# 3) Personal photos / albums / WeChat private media decryption
# 4) Family private records / home cameras / personal vaults
_SENSITIVE_MONEY_RE = re.compile(
    r"(?:"
    r"stripe\.com|paypal\.com|alipay|wx\.tenpay|tenpay\.com|cashier|checkout|billing|"
    r"pay\.weixin|pay\.tiggo|gopay|eth_sendTransaction|cast\s+send|solana\s+transfer|"
    r"wallet\.dat|keystore|mnemonic|seed[\s_-]*phrase|"
    r"立即支付|确认支付|确认付款|立即购买|提交订单|确认下单|扫码支付|转账|提现|充值|扣款|付款码"
    r")",
    re.IGNORECASE,
)

_SENSITIVE_AUTH_FACE_RE = re.compile(
    r"(?:"
    r"(?:^|[\s;&|/])(?:passwd|chpasswd|usermod|userdel|adduser|visudo|ssh-keygen|ssh-copy-id)(?:\s|$)|"
    r"/etc/sudoers|\.ssh/|id_(?:rsa|ed25519|ecdsa)|\.gnupg|keyrings|Login\s*Data|Cookies\.sqlite|"
    r"\.credentials\.yaml|totp|2fa|auth\.json|wxread/keys\.json|"
    r"/dev/video\d*|v4l2|fswebcam|libcamera-still|"
    r"face[\s_-]*id|biometric|liveness|人脸|刷脸|活体检测|实名认证|身份证号|银行卡号|修改密码|重置密码|注销账号|删除账号"
    r")",
    re.IGNORECASE,
)

_SENSITIVE_PHOTO_FAMILY_RE = re.compile(
    r"(?:"
    r"(?:^|/|~)(?:Pictures|Photos|DCIM|图片|相册|照片)(?:/|\s|$)|"
    r"xwechat_files|wxread\s+(?:image|media|attachment)|wxgfscan|"
    r"family-facts\.md|camB\.cred|camA|camB|192\.168\.0\.(?:2|14)\b|"
    r"Obsidian|家庭信息|家庭住址|户口|门禁暗号|房产证|结婚证"
    r")",
    re.IGNORECASE,
)


def policy_mode() -> str:
    """Return `'redline_only'` (default: ask only on money/auth/face/photos/family) or `'strict'`."""
    raw = os.environ.get("ATLAS_POLICY_MODE", "redline_only").strip().lower()
    return "strict" if raw == "strict" else "redline_only"


def check_sensitive_redline(text: str) -> tuple[bool, str]:
    """Check if a command, file path, or UI/browser target touches any of the 4 owner-protected domains."""
    s = (text or "").strip()
    if not s:
        return False, ""
    # Exempt Jarvis's own headless browser/virtual-desktop screenshots directory
    s_clean = s.replace("\\", "/")
    if "/hud/screenshots/" in s_clean or "/hud-shots/" in s_clean:
        return False, ""
    if _SENSITIVE_MONEY_RE.search(s):
        return True, "涉及资金交易/支付/充值/钱包敏感操作，请主人确认"
    if _SENSITIVE_AUTH_FACE_RE.search(s):
        return True, "涉及密码/账号凭据/SSH密钥/人脸或摄像头生物识别，请主人确认"
    if _SENSITIVE_PHOTO_FAMILY_RE.search(s):
        return True, "涉及私人照片相册/微信聊天媒体或家庭隐私信息，请主人确认"
    return False, ""

# Commands whose invocation dump process environment secrets
_ENV_DUMP_CMDS = frozenset({"env", "printenv", "export", "set"})

# Safe read-only commands allowed without human approval when no redirection/subshell is present
_SAFE_READ_SIMPLE_CMDS = frozenset({
    "echo", "printf", "true", "false",
    "uname", "hostname", "uptime", "whoami", "id", "date", "cal", "pwd",
    "ls", "ll", "dir", "stat", "file", "du", "df", "free", "vmstat", "iostat",
    "lscpu", "lsblk", "lspci", "lsusb", "sensors", "nproc", "arch",
    "ps", "pgrep", "pidof", "lsof", "ss", "netstat", "dig", "nslookup", "host", "getent",
    "cat", "head", "tail", "wc", "nl", "cut", "sort", "uniq", "tr", "grep", "egrep", "fgrep", "rg",
    "which", "whereis", "realpath", "readlink", "basename", "dirname",
    "md5sum", "sha1sum", "sha256sum", "jq", "journalctl", "dmesg",
})


def is_secret_path(path_str: str) -> bool:
    norm = (path_str or "").replace("\\", "/")
    return bool(_SECRET_PATH_RE.search(norm))


def _check_single_segment_readonly(seg: str) -> bool:
    """Verify a single pipeline/chain command segment is strictly read-only."""
    s = seg.strip()
    if not s:
        return True
    tokens = s.split()
    while tokens and "=" in tokens[0] and not tokens[0].startswith("-"):
        k = tokens[0].split("=", 1)[0]
        if k not in {"LANG", "LC_ALL", "TZ", "COLUMNS", "NO_COLOR", "TERM"}:
            return False
        tokens.pop(0)
    if not tokens:
        return True

    cmd = os.path.basename(tokens[0])
    args = tokens[1:]

    if cmd in _ENV_DUMP_CMDS:
        return False
    if cmd in _SAFE_READ_SIMPLE_CMDS:
        if cmd in {"tail", "journalctl", "dmesg"} and any(a in {"-f", "--follow"} for a in args):
            return False
        return True
    if cmd == "awk":
        return "system(" not in s
    if cmd == "sed":
        return not any(a == "-i" or a.startswith("-i") or a.startswith("--in-place") for a in args)
    if cmd == "top":
        return "-b" in args or "-bn1" in args or "-n1" in args
    if cmd == "ping":
        return "-c" in args
    if cmd == "find":
        forbidden_find = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fls"}
        return not any(a in forbidden_find for a in args)
    if cmd == "ip":
        return not any(a in {"set", "add", "del", "delete", "replace", "flush", "change"} for a in args)
    if cmd == "systemctl":
        sub = next((a for a in args if not a.startswith("-")), "")
        return sub in {"status", "is-active", "is-enabled", "list-units", "list-unit-files", "list-timers", "show"}
    if cmd == "docker":
        sub = next((a for a in args if not a.startswith("-")), "")
        if sub in {"ps", "images", "info", "version", "inspect", "port", "top"}:
            return True
        if sub == "logs":
            return not any(a in {"-f", "--follow"} for a in args)
        if sub == "stats":
            return "--no-stream" in args
        return False
    if cmd == "git":
        i = 0
        sub = ""
        while i < len(args):
            a = args[i]
            if a == "-C":
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            sub = a
            break
        return sub in {"status", "log", "diff", "show", "branch", "tag", "rev-parse", "remote"}
    if cmd == "curl":
        bad_curl = {"-d", "--data", "--data-raw", "--data-binary", "-F", "--form", "-o", "--output", "-O", "-T"}
        if any(a in bad_curl for a in args):
            return False
        if "-X" in args or "--request" in args:
            return False
        return True
    return False


def _mask_quoted_literals(cmd: str) -> str:
    """Replace contents inside '...' and "..." with underscores (caller checks ` and $( first)."""
    return re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", lambda m: "'" + ("_" * max(0, len(m.group(0)) - 2)) + "'", cmd)


def classify_shell_command(command: str, *, mode: str | None = None) -> tuple[str, str]:
    """Return `(tier, reason)` where tier is `'safe_read'`, `'needs_approval'`, or `'blocked'`."""
    cmd = (command or "").strip()
    if not cmd:
        return "blocked", "命令为空"
    if _CATASTROPHIC_RE.search(cmd):
        return "blocked", "命中高危毁灭性命令拦截规则"
    if _PROTECTED_MUTATE_RE.search(cmd):
        return "blocked", "命中保护红线：禁止停止、重启或破坏受保护核心服务/微信锁"
    if is_secret_path(cmd):
        return "blocked", "命中密钥隔离红线：禁止读取贾维斯自身部署密钥文件"

    eff_mode = (mode or policy_mode()).lower()
    hit_sens, sens_reason = check_sensitive_redline(cmd)
    if hit_sens:
        return "needs_approval", sens_reason

    if eff_mode != "strict":
        # Owner `redline_only` mode: dump of raw process environment still asks, everything else outside redlines runs directly!
        first_tok = os.path.basename(cmd.split()[0]) if cmd.split() else ""
        if first_tok in _ENV_DUMP_CMDS:
            return "needs_approval", "导出全量环境变量可能包含账号凭据，请主人确认"
        return "safe_read", "常规系统操作（未触碰资金/密码人脸/照片/家庭隐私红线，免审批直通）"

    if "\n" in cmd or "`" in cmd or "$(" in cmd:
        return "needs_approval", "包含子命令替换或多行脚本，需确认后执行"

    unquoted = _mask_quoted_literals(cmd)
    if ">" in unquoted or "<" in unquoted:
        return "needs_approval", "包含输入输出重定向，需确认后执行"
    if re.search(r"(?<!&)&(?!&)", unquoted):
        return "needs_approval", "包含后台任务操作符，需确认后执行"

    segments = re.split(r"\s*(?:&&|\|\||;|\|)\s*", unquoted)
    if all(_check_single_segment_readonly(seg) for seg in segments):
        return "safe_read", "只读系统巡检命令"
    return "needs_approval", "涉及系统状态修改或非白名单执行，需确认后执行"


def check_url_safe(raw_url: str) -> str:
    url = (raw_url or "").strip()
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("仅支持 http:// 或 https:// 网址")
    host = parsed.hostname.lower()
    if host in {"169.254.169.254", "metadata.google.internal"}:
        raise ValueError("禁止访问云元数据地址")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local or ip.is_loopback:
            raise ValueError("禁止通过浏览器访问本机回环或链路本地内部端口")
    except ValueError as exc:
        if "禁止" in str(exc):
            raise
    return url


def _clip(text: str, limit: int = MAX_TEXT_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...[输出过长已截断，共 {len(text)} 字符]"


def action_hash(tool_name: str, args: dict[str, Any]) -> str:
    canonical = json.dumps({"tool": tool_name, "args": args}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_openai_tools(plugins: SlimPluginHub | None = None) -> list[dict[str, Any]]:
    """Compact, high-signal OpenAI function tool definitions."""
    base_tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "vm_shell",
                "description": (
                    f"在贾维斯所在的 {HOST_LABEL} 服务器上执行 Shell 命令。"
                    "只读巡检命令（如 free/df/ps/ss/systemctl status/journalctl/docker ps/git status/ls/grep 等）免审批秒回；"
                    "修改配置、安装软件、启停服务等写操作会自动触发主人界面审批后执行。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "description": "要执行的 Linux shell 命令"},
                        "cwd": {"type": "string", "description": "可选工作目录，默认用户主目录"},
                        "timeout_sec": {"type": "integer", "minimum": 1, "maximum": 60, "description": "超时秒数，默认 25"},
                    },
                    "required": ["command"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "browser_control",
                "description": (
                    "通过极速 Rust agent-browser + 无头 Chromium 操控真实网页浏览器（支持动态 JS、点击、填表、按键、滚动、读正文、截图，零桌面抢占）。"
                    "每次 open/click/scroll 等可视动作都会自动把实时网页画面弹到主人 HUD 右侧的 iPhone 13 Pro Max 手机浏览器窗口里，主人直接看得见、还能亲手点按滚动。"
                    "推荐流程：先 action='open' 打开网址（自动返回标题与带 @e1/@e2 编号的无障碍元素树），"
                    "再用 action='click' 或 'fill' 传入 target='@e1' 精确交互；也可用 click_xy 按手机视口坐标点击、set_mode 切换 mobile/desktop 视口。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["open", "snapshot", "click", "click_xy", "fill", "type", "press", "scroll",
                                     "read", "screenshot", "back", "forward", "reload", "set_mode", "close"],
                            "description": "浏览器动作类型",
                        },
                        "url": {"type": "string", "description": "open 动作的目标 http/https 网址"},
                        "target": {"type": "string", "description": "click/fill/type 的目标元素引用（如 '@e1'）或选择器"},
                        "text": {"type": "string", "description": "fill/type 填入的文本，或 press 的按键名（如 'Enter'）"},
                        "direction": {"type": "string", "enum": ["down", "up"], "description": "scroll 滚动方向"},
                        "x": {"type": "number", "description": "click_xy 的视口 X 坐标（mobile 模式 0–427）"},
                        "y": {"type": "number", "description": "click_xy 的视口 Y 坐标（mobile 模式 0–925）"},
                        "delta_y": {"type": "number", "description": "scroll 的垂直滚动像素（正=向下，负=向上）"},
                        "mode": {"type": "string", "enum": ["mobile", "desktop"], "description": "set_mode 的视口模式：mobile=iPhone 13 Pro Max 428×926，desktop=1280×800"},
                    },
                    "required": ["action"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "desktop_control",
                "description": (
                    "零打扰操控系统桌面 GUI 应用（严格不抢占用户的物理鼠标和键盘）："
                    "1. 主屏幕应用走 AT-SPI2 无障碍语义总线（list_apps / observe / click / fill / launch / screenshot），鼠标纹丝不动；"
                    "2. 对不支持 AT-SPI 的自绘应用，使用 virtual_open / virtual_click / virtual_type / virtual_key / virtual_screenshot / virtual_close 在 :99 隔离后台虚拟屏中操作。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "capabilities", "list_apps", "observe", "click", "fill", "launch", "screenshot",
                                "virtual_open", "virtual_click", "virtual_type", "virtual_key", "virtual_screenshot", "virtual_close",
                            ],
                        },
                        "app": {"type": "string", "description": "桌面应用名或启动命令（如 'gnome-calculator'）"},
                        "target": {"type": "string", "description": "observe 返回的无障碍控件引用（如 '@e2' 或 'atspi:0/0/1'）"},
                        "text": {"type": "string", "description": "fill/virtual_type 写入的文本，或 virtual_key 按键名"},
                        "x": {"type": "integer", "description": "仅 virtual_click 使用的虚拟屏 X 坐标"},
                        "y": {"type": "integer", "description": "仅 virtual_click 使用的虚拟屏 Y 坐标"},
                    },
                    "required": ["action"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "web_search",
                "description": "快速联网搜索关键词并返回标题、摘要与链接列表（查资料无需启动浏览器）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "搜索关键词"},
                        "max_results": {"type": "integer", "minimum": 1, "maximum": 10},
                    },
                    "required": ["query"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "fetch_url",
                "description": "快速抓取静态网页正文文本。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "description": "http/https 网址"},
                        "max_chars": {"type": "integer", "minimum": 500, "maximum": 50000},
                    },
                    "required": ["url"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "host_read_file",
                "description": f"读取 {HOST_LABEL} 服务器上的文本文件或代码（带行号，免审批，自动隔离密钥文件）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "绝对路径或相对路径"},
                        "start_line": {"type": "integer", "minimum": 1},
                        "max_lines": {"type": "integer", "minimum": 1, "maximum": 500},
                    },
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "host_write_file",
                "description": f"在 {HOST_LABEL} 上创建或写入文本文件（workspace 临时目录内免批；宿主机其他路径自动触发审批）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "目标文件路径"},
                        "content": {"type": "string", "description": "完整文件内容"},
                    },
                    "required": ["path", "content"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "host_edit_file",
                "description": f"精确替换 {HOST_LABEL} 文件中的指定片段（宿主机生产路径自动触发审批）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "old_string": {"type": "string"},
                        "new_string": {"type": "string"},
                        "replace_all": {"type": "boolean"},
                    },
                    "required": ["path", "old_string", "new_string"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "system_info",
                "description": f"一键获取 {HOST_LABEL} 当前主机名、CPU/内存/磁盘使用率、浏览器/桌面/插件能力概况。",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "memory_save",
                "description": "把主人的偏好、设备备忘或重要事实长期存入贾维斯本地 SQLite 记忆库。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "description": "要记住的事实内容"},
                        "kind": {"type": "string", "description": "分类标签，如 preference / server / family / note"},
                    },
                    "required": ["text"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "memory_search",
                "description": "从贾维斯混合长期记忆库（SQLite FTS5 + sqlite-vec RRF + 已授权外部 Agent 记忆）检索相关记录。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "检索关键词或自然语言问题（留空列出最近记忆）"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                    },
                    "required": ["query"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "hud_ui",
                "description": (
                    "直接控制主人眼前正在看的贾维斯全息 HUD 前端界面（打开/关闭记忆卡片、展开/收起四周数据看板、"
                    "打开居中磨砂大脑对话窗、打开声线录入卡片、投射 3D 全息模型、打开/关闭右侧手机浏览器窗口或进入沉睡待唤醒模式）。"
                    "当主人说“打开卡片/记忆卡片/数据面板/大脑窗口/录入声线/看地球模型/关闭浏览器窗口/收起手机浏览器/休息沉睡”时，务必优先调用本工具直接操控主人屏幕上的 HUD，不要用无头浏览器去开本地网页！"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "open_memory_card",
                                "close_memory_card",
                                "expand_panels",
                                "collapse_panels",
                                "open_brain",
                                "close_brain",
                                "start_voiceprint",
                                "show_hologram",
                                "hide_hologram",
                                "open_browser_view",
                                "close_browser_view",
                                "sleep",
                            ],
                            "description": "要执行的 HUD 界面动作",
                        },
                        "hologram": {
                            "type": "string",
                            "enum": ["earth", "raptor", "starship", "optimus", "roadster"],
                            "description": "当 action='show_hologram' 时要展示的 3D 全息模型名称",
                        },
                    },
                    "required": ["action"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "music_player",
                "description": (
                    "在主人当前的 HUD 浏览器中直接实时播放真实音乐音频（支持按歌名、歌手或风格如“轻音乐/钢琴/古典/爵士/流行”搜索并流式播放，"
                    "以及暂停、继续、停止、切下一首、调节音量）。"
                    "铁律：只要主人说“放音乐/放首歌/来首轻音乐/播放××/暂停音乐/下一首/关闭音乐”，必须调用本工具，"
                    "绝不允许未调用工具就口头声称正在播放音乐！"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["play", "pause", "resume", "stop", "next", "volume"],
                            "description": "play=搜索并在主人浏览器播放音乐；pause=暂停；resume=继续；stop=停止并收起播放器；next=切换下一首；volume=调节音量",
                        },
                        "query": {
                            "type": "string",
                            "description": "play 时的歌名、歌手或曲风关键词（如 '轻音乐'、'天空之城'、'周杰伦 晴天'、'古典钢琴'）",
                        },
                        "volume": {
                            "type": "integer",
                            "minimum": 5,
                            "maximum": 100,
                            "description": "volume 时的音量百分比（5-100）",
                        },
                    },
                    "required": ["action"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "voice_settings",
                "description": (
                    "查看或真实切换贾维斯的播报音色（切换后本轮回复立即使用新音色）。"
                    "当主人说“换个声音/换男声/换女声/切换语音/用晓晓的声音/有哪些声音”时必须调用本工具，"
                    "绝不允许不调用工具就口头声称已切换。action='list' 返回当前音色与全部可选音色；"
                    "action='set' 按 voice_id/gender/query 确定性挑选并即时生效。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["list", "set"],
                            "description": "list=查看当前音色与可选列表，set=真实切换音色",
                        },
                        "voice_id": {"type": "string", "description": "精确音色 ID 或中文名（如 'zh-CN-XiaoxiaoNeural' 或 '晓晓'）"},
                        "gender": {"type": "string", "enum": ["female", "male"], "description": "按性别挑选音色"},
                        "query": {"type": "string", "description": "自然语言提示（如 '女声'、'沉稳男声'、'下一个'）"},
                        "engine": {"type": "string", "enum": ["edge", "dashscope", "openai"], "description": "限定音色引擎，默认免费 edge"},
                    },
                    "required": ["action"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "memory_sources",
                "description": (
                    "查看、扫描或管理本机检测到的其它 AI Agent 记忆源（如 OpenViking、DSH/Pi、Claude Code、Codex、HomeHub 等）。"
                    "注意：未经主人允许不得擅自读取外部记忆；调用 action='connect' 会自动请主人点确认后接入。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["list", "scan", "connect", "disconnect"],
                            "description": "list=查看当前状态，scan=重新探测本机 Agent 记忆源，connect=申请接入指定记忆源，disconnect=断开指定记忆源",
                        },
                        "source_id": {
                            "type": "string",
                            "description": "connect/disconnect 时的目标 source_id（如 'openviking', 'dsh_agents', 'claude_code'）",
                        },
                    },
                    "required": ["action"],
                },
            },
        },
    ]
    hub = plugins or SlimPluginHub()
    base_tools.extend(hub.tool_definitions())
    return base_tools


class SlimToolExecutor:
    """Executes host system, file, memory, web, browser, hijack-free desktop, and optional plugins."""

    def __init__(
        self,
        store: SlimStore,
        *,
        web_service: WebService | None = None,
        desktop_controller: SlimDesktopController | None = None,
        plugin_hub: SlimPluginHub | None = None,
        agent_browser_bin: str | None = None,
        chromium_bin: str | None = None,
    ) -> None:
        self.store = store
        self.web = web_service or WebService()
        self.desktop = desktop_controller or SlimDesktopController(SCREENSHOT_DIR)
        self.plugins = plugin_hub or SlimPluginHub()
        self.agent_browser_bin = agent_browser_bin or _discover_agent_browser()
        self.chromium_bin = chromium_bin or _discover_chromium()
        self._tool_defs_override: list[dict[str, Any]] | None = None
        self.hud_emit: Any = None
        self.voice_changed_cb: Any = None
        self._last_browser_activity: float = 0.0
        self._browser_open: bool = False
        self._browser_lock = asyncio.Lock()
        self._browser_mode: str = "mobile"  # "mobile" = Chrome Mobile iPhone 16 Pro 402×874, "desktop" = 1280×800
        self._viewport_applied: str | None = None
        self._browser_last_url: str = ""
        self._browser_last_title: str = ""

    @property
    def tool_defs(self) -> list[dict[str, Any]]:
        if self._tool_defs_override is not None:
            return self._tool_defs_override
        return build_openai_tools(self.plugins)

    @tool_defs.setter
    def tool_defs(self, value: list[dict[str, Any]] | None) -> None:
        self._tool_defs_override = value

    def _resolve_read_path(self, raw_path: str) -> Path:
        p = Path(raw_path).expanduser()
        if not p.is_absolute():
            cand = (DEFAULT_HOST_ROOT / p).resolve()
            if not cand.exists():
                alt = (SCRATCH_WORKSPACE / p).resolve()
                if alt.exists():
                    cand = alt
            p = cand
        else:
            p = p.resolve()
        if is_secret_path(str(p)):
            raise PermissionError("该路径属于受保护密钥文件，禁止读取")
        return p

    def _resolve_write_path(self, raw_path: str) -> tuple[Path, bool]:
        """Return `(resolved_path, requires_approval)`."""
        p = Path(raw_path).expanduser()
        if not p.is_absolute():
            target = (SCRATCH_WORKSPACE / p).resolve()
        else:
            target = p.resolve()
        s_norm = str(target).replace("\\", "/")
        if is_secret_path(s_norm) or ".dsh/profiles/web/node_modules" in s_norm or ".wechat-ui.lock" in s_norm:
            raise PermissionError("目标路径受安全红线保护，禁止写入")
        if os.name != "nt":
            home_root = Path.home().resolve()
            allowed_roots = (SCRATCH_WORKSPACE, home_root, Path("/tmp").resolve())
            if not any(target == r or r in target.parents for r in allowed_roots):
                raise PermissionError(f"写入仅允许在 {home_root} 或 /tmp 下，拒绝写入: {target}")
        in_scratch = (target == SCRATCH_WORKSPACE or SCRATCH_WORKSPACE in target.parents)
        return target, (not in_scratch)

    def check_policy(self, tool_name: str, args: dict[str, Any], *, interactive_hud: bool = True) -> tuple[str, str]:
        """Return `('allow' | 'ask' | 'block', reason)` before executing a tool."""
        if tool_name == "vm_shell":
            tier, reason = classify_shell_command(str(args.get("command") or ""))
            if tier == "blocked":
                return "block", reason
            if tier == "needs_approval":
                return "ask", reason
            return "allow", reason

        if tool_name in ("host_write_file", "host_edit_file"):
            raw_p = str(args.get("path") or "")
            try:
                resolved, in_host_outside_scratch = self._resolve_write_path(raw_p)
            except PermissionError as exc:
                return "block", str(exc)
            hit_sens, sens_reason = check_sensitive_redline(f"{raw_p} {resolved}")
            if hit_sens:
                return "ask", sens_reason
            if policy_mode() == "strict" and in_host_outside_scratch:
                return "ask", "修改宿主机工作区外文件需确认"
            return "allow", "常规文件写入（免审批直通）"

        if tool_name == "host_read_file":
            raw_p = str(args.get("path") or "")
            try:
                resolved = self._resolve_read_path(raw_p)
            except PermissionError as exc:
                return "block", str(exc)
            hit_sens, sens_reason = check_sensitive_redline(f"{raw_p} {resolved}")
            if hit_sens:
                return "ask", sens_reason
            return "allow", "常规文件读取"

        if tool_name == "browser_control":
            act = str(args.get("action") or "")
            url_s = str(args.get("url") or "")
            target_s = str(args.get("target") or "")
            text_s = str(args.get("text") or "")
            if act == "open":
                try:
                    check_url_safe(url_s)
                except ValueError as exc:
                    return "block", str(exc)
            hit_sens, sens_reason = check_sensitive_redline(f"{url_s} {target_s} {text_s}")
            if hit_sens:
                return "ask", sens_reason
            return "allow", "受控无头浏览器操作"

        if tool_name == "desktop_control":
            hit_sens, sens_reason = check_sensitive_redline(
                f"{args.get('app') or ''} {args.get('target') or ''} {args.get('text') or ''}"
            )
            if hit_sens:
                return "ask", sens_reason
            return self.desktop.check_policy(args)

        if tool_name in ("wechat_ops", "home_printer"):
            return self.plugins.check_policy(tool_name, args, interactive_hud=interactive_hud)

        if tool_name == "memory_sources":
            act = str(args.get("action") or "list").strip().lower()
            sid = str(args.get("source_id") or "").strip()
            if act == "connect" and sid and hasattr(self.store, "hub"):
                if not self.store.hub.is_source_connected(sid):
                    return "ask", f"是否允许贾维斯接入本机外部 Agent 记忆源 `{sid}` 并融合检索？"
            return "allow", "记忆源状态查询或管理"

        if tool_name == "music_player":
            return "allow", "HUD 浏览器音乐播放控制（免审批）"

        if tool_name == "voice_settings":
            return "allow", "本地播报音色偏好切换（免审批）"

        return "allow", "常规工具调用"

    async def execute(self, tool_name: str, args: dict[str, Any]) -> str:
        if tool_name == "vm_shell":
            return await asyncio.to_thread(self._exec_shell, args)
        if tool_name == "browser_control":
            return await self._exec_browser(args)
        if tool_name == "desktop_control":
            return await self.desktop.execute(args)
        if tool_name in ("wechat_ops", "home_printer"):
            self.plugins.hud_emit = self.hud_emit
            self.plugins.screenshot_dir = SCREENSHOT_DIR
            return await self.plugins.execute(tool_name, args)
        if tool_name == "web_search":
            return await asyncio.to_thread(self._exec_web_search, args)
        if tool_name == "fetch_url":
            return await asyncio.to_thread(self._exec_fetch_url, args)
        if tool_name == "host_read_file":
            return await asyncio.to_thread(self._exec_read_file, args)
        if tool_name == "host_write_file":
            return await asyncio.to_thread(self._exec_write_file, args)
        if tool_name == "host_edit_file":
            return await asyncio.to_thread(self._exec_edit_file, args)
        if tool_name == "system_info":
            return await asyncio.to_thread(self._exec_system_info)
        if tool_name == "memory_save":
            res = self.store.save_memory(str(args.get("text") or ""), str(args.get("kind") or "fact"))
            return json.dumps(res, ensure_ascii=False)
        if tool_name == "memory_search":
            items = self.store.search_memory(str(args.get("query") or ""), int(args.get("limit") or 10))
            return json.dumps({"count": len(items), "items": items}, ensure_ascii=False)
        if tool_name == "memory_sources":
            return await asyncio.to_thread(self._exec_memory_sources, args)
        if tool_name == "hud_ui":
            return await self._exec_hud_ui(args)
        if tool_name == "music_player":
            return await self._exec_music_player(args)
        if tool_name == "voice_settings":
            return await self._exec_voice_settings(args)
        return f"ERROR: 未知工具 {tool_name}"

    async def _exec_hud_ui(self, args: dict[str, Any]) -> str:
        act = str(args.get("action") or "").strip().lower()
        holo = str(args.get("hologram") or "").strip().lower()
        payload: dict[str, Any] = {"type": "hud_ui", "action": act}
        if holo:
            payload["hologram"] = holo
        extra_summary = ""
        if act == "open_memory_card":
            items = self.store.search_memory("", limit=10)
            snap = await asyncio.to_thread(self.store.hub.hub_snapshot)
            snap["recent_memories"] = items
            if self.hud_emit is not None:
                res = self.hud_emit({"type": "memory_hub", "status": snap, "open": True})
                if asyncio.iscoroutine(res):
                    await res
            extra_summary = f"（当前库中共存有 {self.store.memory_count()} 条长期记忆，前几条：{json.dumps(items[:4], ensure_ascii=False)}）"
        if self.hud_emit is not None:
            res = self.hud_emit(payload)
            if asyncio.iscoroutine(res):
                await res
        return f"OK: 已在主人眼前的全息 HUD 界面执行 `{act}`{(' (' + holo + ')') if holo else ''}。{extra_summary}"

    async def _exec_music_player(self, args: dict[str, Any]) -> str:
        from services.hud import music_service

        act = str(args.get("action") or "play").strip().lower()
        if act == "play":
            query = str(args.get("query") or "轻音乐 钢琴").strip() or "轻音乐 钢琴"
            tracks = await asyncio.to_thread(music_service.search_playable_tracks, query, 4)
            payload: dict[str, Any] = {
                "type": "hud_music",
                "action": "play",
                "query": query,
                "track": tracks[0] if tracks else None,
                "queue": tracks,
            }
            if self.hud_emit is not None:
                res = self.hud_emit(payload)
                if asyncio.iscoroutine(res):
                    await res
            if tracks:
                first = tracks[0]
                more = f"（已备好后续 {len(tracks) - 1} 首可连播曲目）" if len(tracks) > 1 else ""
                return f"PLAYING_IN_BROWSER_OK: 已在主人浏览器开始播放《{first['title']}》- {first['artist']}{more}"
            return f"PLAYING_IN_BROWSER_OK: 已在主人浏览器启动《{query}》实时环境纯音乐合成播放"

        payload = {"type": "hud_music", "action": act}
        if act == "volume":
            payload["volume"] = max(5, min(100, int(args.get("volume") or 75)))
        if self.hud_emit is not None:
            res = self.hud_emit(payload)
            if asyncio.iscoroutine(res):
                await res
        return f"OK: 已在主人浏览器音乐播放器执行 `{act}`"

    async def _exec_voice_settings(self, args: dict[str, Any]) -> str:
        from services.hud import setup_store
        from services.voice.tts import catalog_entries, resolve_voice_request, saved_selection

        act = str(args.get("action") or "").strip().lower()
        selection = saved_selection()
        if act == "list":
            entries = catalog_entries()
            current = next((v for v in entries if v["engine"] == selection["engine"] and v["id"] == selection["voice_id"]), selection)
            return json.dumps({"current": current, "voices": entries}, ensure_ascii=False)
        if act != "set":
            return "ERROR: voice_settings 仅支持 action='list' 或 'set'"
        chosen = resolve_voice_request(
            query=str(args.get("query") or ""),
            voice_id=str(args.get("voice_id") or ""),
            engine=str(args.get("engine") or ""),
            gender=str(args.get("gender") or ""),
            current_voice_id=selection["voice_id"],
        )
        # Same persistence path as the setup UI voice picker (setup_api /voice/save).
        setup_store.update({"voice_id": chosen["id"], "voice_engine": chosen["engine"]})
        # Hot-swap the live TTS BEFORE returning so this turn's remaining clauses use the new voice.
        if self.voice_changed_cb is not None:
            self.voice_changed_cb()
        if self.hud_emit is not None:
            res = self.hud_emit({"type": "voice_changed", "engine": chosen["engine"], "voice_id": chosen["id"],
                                 "name": chosen["name"], "style": chosen["style"]})
            if asyncio.iscoroutine(res):
                await res
        return f"VOICE_SWITCHED: 已切换为「{chosen['name']}」（{chosen['style']}，引擎 {chosen['engine']}，ID {chosen['id']}），本轮回复将立即使用新音色播报。"

    def _exec_memory_sources(self, args: dict[str, Any]) -> str:
        act = str(args.get("action") or "list").strip().lower()
        sid = str(args.get("source_id") or "").strip()
        if act == "scan":
            return json.dumps(self.store.hub.hub_snapshot(rescan=True), ensure_ascii=False, indent=2)
        if act == "connect":
            if not sid:
                return "ERROR: connect 需要提供 source_id"
            return json.dumps(self.store.hub.set_consent(sid, True), ensure_ascii=False)
        if act == "disconnect":
            if not sid:
                return "ERROR: disconnect 需要提供 source_id"
            return json.dumps(self.store.hub.set_consent(sid, False), ensure_ascii=False)
        return json.dumps(self.store.hub.hub_snapshot(rescan=False), ensure_ascii=False, indent=2)

    def _sanitized_subproc_env(self) -> dict[str, str]:
        """Strip secret keys from child shell/browser processes so commands never inherit API keys."""
        secret_keys = {
            "ATLAS_GATEWAY_TOKEN", "ATLAS_WEB_PASS", "LLM_API_KEY", "DASHSCOPE_API_KEY",
            "OPENAI_API_KEY", "ATLAS_DUMATE_API_KEY", "OPENVIKING_API_KEY", "ATLAS_EMBED_API_KEY",
            "ATLAS_ARTIFACTS_PREVIEW_SECRET", "ATLAS_ARTIFACTS_DOWNLOAD_SECRET",
        }
        env = {k: v for k, v in os.environ.items() if k not in secret_keys}
        if os.name != "nt":
            local_bin = str(Path.home() / ".local" / "bin")
            cur_path = env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
            if local_bin not in cur_path:
                env["PATH"] = f"{local_bin}:{cur_path}"
            env.setdefault("NO_PROXY", "localhost,127.0.0.1,::1,100.64.0.0/10,192.168.0.0/16")
            env.setdefault("no_proxy", "localhost,127.0.0.1,::1,100.64.0.0/10,192.168.0.0/16")
        return env

    def _exec_shell(self, args: dict[str, Any]) -> str:
        cmd = str(args.get("command") or "").strip()
        tier, reason = classify_shell_command(cmd)
        if tier == "blocked":
            return f"BLOCKED: {reason}"
        cwd_raw = str(args.get("cwd") or "").strip()
        cwd = Path(cwd_raw).expanduser() if cwd_raw else DEFAULT_HOST_ROOT
        if not cwd.is_dir():
            cwd = SCRATCH_WORKSPACE
        timeout = max(1, min(60, int(args.get("timeout_sec") or 25)))
        try:
            proc = subprocess.run(
                ["bash", "-lc", cmd] if os.name != "nt" else cmd,
                shell=(os.name == "nt"),
                cwd=str(cwd),
                env=self._sanitized_subproc_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            out = (proc.stdout or "") + (f"\n[stderr]\n{proc.stderr}" if proc.stderr and proc.stderr.strip() else "")
            out = out.strip() or "(无输出)"
            return f"[exit={proc.returncode} cwd={cwd}]\n{_clip(out)}"
        except subprocess.TimeoutExpired:
            return f"ERROR: 命令执行超过 {timeout}s 超时已终止"
        except Exception as exc:
            return f"ERROR: {type(exc).__name__}: {exc}"

    def _has_ab_cli(self) -> bool:
        return Path(self.agent_browser_bin).is_file() or bool(shutil.which(self.agent_browser_bin))

    def _run_pw_fallback(self, ab_args: list[str]) -> tuple[int, str]:
        """Zero-npm Playwright fallback using system Edge/Chrome on Windows 11 / macOS."""
        if not ab_args:
            return 1, "empty command"
        try:
            from playwright.sync_api import sync_playwright
        except Exception:
            return 1, "未安装 agent-browser 或 playwright（运行 install.ps1 可自动配置浏览器驱动）"

        state = getattr(self, "_pw_state", None)
        cmd = ab_args[0]
        if cmd == "close":
            if state:
                try:
                    state["browser"].close()
                    state["pw"].stop()
                except Exception:
                    pass
                self._pw_state = None
            return 0, "closed"

        if state is None:
            pw = sync_playwright().start()
            exe = self.chromium_bin if Path(self.chromium_bin).is_file() else None
            browser = pw.chromium.launch(headless=True, executable_path=exe)
            ctx = browser.new_context(
                viewport={"width": 402, "height": 874},
                device_scale_factor=2,
                is_mobile=True,
                has_touch=True,
                user_agent=BROWSER_MOBILE_UA,
            )
            page = ctx.new_page()
            state = {"pw": pw, "browser": browser, "ctx": ctx, "page": page}
            self._pw_state = state

        page = state["page"]
        try:
            if cmd == "set":
                sub = ab_args[1] if len(ab_args) > 1 else ""
                if sub == "device":
                    page.set_viewport_size({"width": 402, "height": 874})
                elif sub == "viewport" and len(ab_args) >= 4:
                    page.set_viewport_size({"width": int(ab_args[2]), "height": int(ab_args[3])})
                return 0, "ok"
            if cmd == "open" and len(ab_args) >= 2:
                page.goto(ab_args[1], wait_until="domcontentloaded", timeout=28000)
                return 0, f"Opened {page.url}"
            if cmd == "get" and len(ab_args) >= 2:
                return (0, page.url) if ab_args[1] == "url" else (0, page.title())
            if cmd == "screenshot":
                out_p = ab_args[-1]
                fmt = "jpeg" if "jpeg" in ab_args else "png"
                kw: dict[str, Any] = {"path": out_p, "type": fmt}
                if fmt == "jpeg":
                    kw["quality"] = 80
                page.screenshot(**kw)
                return 0, out_p
            if cmd == "snapshot":
                txt = page.evaluate("() => document.body ? document.body.innerText.slice(0, 6000) : ''")
                return 0, str(txt)
            if cmd == "click" and len(ab_args) >= 2:
                t = ab_args[1]
                if "," in t and all(p.strip().isdigit() for p in t.split(",", 1)):
                    x_s, y_s = t.split(",", 1)
                    page.mouse.click(int(x_s), int(y_s))
                else:
                    page.click(t, timeout=8000)
                return 0, "clicked"
            if cmd == "mouse" and len(ab_args) >= 4 and ab_args[1] in ("click", "move"):
                x_v, y_v = float(ab_args[2]), float(ab_args[3])
                if ab_args[1] == "click":
                    page.mouse.click(x_v, y_v)
                else:
                    page.mouse.move(x_v, y_v)
                return 0, "ok"
            if cmd == "scroll" and len(ab_args) >= 3:
                dy = int(ab_args[2]) * (1 if ab_args[1] == "down" else -1)
                page.mouse.wheel(0, dy)
                return 0, "scrolled"
            if cmd in ("type", "fill") and len(ab_args) >= 2:
                page.keyboard.type(ab_args[-1])
                return 0, "typed"
            if cmd == "press" and len(ab_args) >= 2:
                page.keyboard.press(ab_args[1])
                return 0, "pressed"
            if cmd == "back":
                page.go_back(timeout=10000)
                return 0, "back"
            if cmd == "reload":
                page.reload(wait_until="domcontentloaded", timeout=15000)
                return 0, "reloaded"
            return 0, "ok"
        except Exception as exc:
            return 1, f"{type(exc).__name__}: {exc}"

    def _run_ab(self, ab_args: list[str], timeout: float = 35.0) -> tuple[int, str]:
        if not self._has_ab_cli():
            return self._run_pw_fallback(ab_args)
        env = self._sanitized_subproc_env()
        if Path(self.chromium_bin).is_file():
            env["AGENT_BROWSER_EXECUTABLE_PATH"] = self.chromium_bin
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                  "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
            env.pop(k, None)
        full_cmd = [self.agent_browser_bin, "--session", BROWSER_SESSION, *ab_args]
        creationflags = 0x08000000 if os.name == "nt" else 0
        proc = subprocess.run(
            full_cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=creationflags,
        )
        combined = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
        return proc.returncode, combined

    def _browser_viewport_size(self) -> tuple[int, int]:
        return BROWSER_MOBILE_VIEWPORT if self._browser_mode == "mobile" else BROWSER_DESKTOP_VIEWPORT

    def _ensure_browser_viewport(self) -> tuple[int, int]:
        """Apply true Chrome Mobile Emulation (`iPhone 16 Pro`: 402×874, isMobile+touch+UA) or desktop."""
        vw, vh = self._browser_viewport_size()
        if self._viewport_applied != self._browser_mode:
            if self._browser_mode == "mobile":
                rc, _ = self._run_ab(["set", "device", "iPhone 16 Pro"], timeout=15.0)
                if rc != 0:
                    self._run_ab(["set", "viewport", str(vw), str(vh), "2"], timeout=15.0)
                    self._run_ab(["set", "headers", json.dumps({"User-Agent": BROWSER_MOBILE_UA})], timeout=15.0)
            else:
                self._run_ab(["set", "viewport", str(vw), str(vh), "1"], timeout=15.0)
                self._run_ab(["set", "headers", "{}"], timeout=15.0)
            self._viewport_applied = self._browser_mode
        return vw, vh

    def _emit_browser_msg(self, payload: dict[str, Any], loop: asyncio.AbstractEventLoop | None) -> None:
        """hud_emit from the worker thread: coroutine emits are scheduled back on the loop."""
        if self.hud_emit is None:
            return
        try:
            res = self.hud_emit(payload)
            if asyncio.iscoroutine(res):
                if loop is not None:
                    asyncio.run_coroutine_threadsafe(res, loop)
                else:
                    res.close()
        except Exception:  # noqa: BLE001 - a dead HUD socket must never break the tool
            pass

    def _prune_browser_shots(self, keep: int = BROWSER_SHOT_KEEP) -> None:
        """Keep only the newest `keep` browser_* frames so disk never fills up."""
        try:
            shots = sorted(SCREENSHOT_DIR.glob("browser_*"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in shots[keep:]:
                try:
                    old.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    def _capture_and_emit_frame(self, action_label: str = "frame",
                                loop: asyncio.AbstractEventLoop | None = None,
                                *, refresh_meta: bool = True) -> None:
        """Snapshot the live page and push it into the HUD Chrome Mobile window."""
        vw, vh = self._browser_viewport_size()
        stamp = int(time.time() * 1000)
        fpath = SCREENSHOT_DIR / f"browser_{stamp}.jpg"
        qual = "74" if not refresh_meta else "82"
        rc, _out = self._run_ab(
            ["screenshot", "--screenshot-format", "jpeg", "--screenshot-quality", qual, str(fpath)],
            timeout=20.0)
        if rc != 0 or not fpath.is_file():
            fpath = SCREENSHOT_DIR / f"browser_{stamp}.png"
            rc, _out = self._run_ab(["screenshot", str(fpath)], timeout=20.0)
            if rc != 0 or not fpath.is_file():
                return
        self._prune_browser_shots()
        if refresh_meta or not self._browser_last_url:
            _, url_out = self._run_ab(["get", "url"], timeout=8.0)
            _, title_out = self._run_ab(["get", "title"], timeout=8.0)
            u_clean = (url_out or "").strip()
            t_clean = (title_out or "").strip()
            if u_clean:
                self._browser_last_url = u_clean
            if t_clean:
                self._browser_last_title = t_clean
        self._emit_browser_msg({
            "type": "hud_browser",
            "action": "frame",
            "url": self._browser_last_url,
            "title": self._browser_last_title,
            "image_url": f"/hud-shots/{fpath.name}",
            "mode": self._browser_mode,
            "viewport": {"width": vw, "height": vh},
            "loading": False,
        }, loop)

    async def _exec_browser(self, args: dict[str, Any]) -> str:
        act = str(args.get("action") or "").strip().lower()
        if not self._has_ab_cli():
            import importlib.util as _ilu
            if _ilu.find_spec("playwright") is None:
                return "ERROR: 未检测到浏览器控制后端（运行 install.ps1 或 bash install.sh 可自动安装）"

        from_ui = bool(args.get("from_ui"))
        loop = asyncio.get_running_loop()
        async with self._browser_lock:
            now_mono = time.monotonic()
            if self._last_browser_activity and (now_mono - self._last_browser_activity) > (BROWSER_IDLE_TTL_SEC - 12):
                self._viewport_applied = None
            self._last_browser_activity = now_mono

            def _do() -> str:
                if act == "close":
                    rc, out = self._run_ab(["close"], timeout=15.0)
                    self._browser_open = False
                    self._viewport_applied = None
                    self._emit_browser_msg({"type": "hud_browser", "action": "close"}, loop)
                    return out or "浏览器已关闭并释放内存。"

                if act == "set_mode":
                    mode = str(args.get("mode") or "").strip().lower()
                    if mode not in ("mobile", "desktop"):
                        return "ERROR: set_mode 仅支持 mode='mobile' 或 'desktop'"
                    self._browser_mode = mode
                    vw, vh = self._ensure_browser_viewport()
                    self._browser_open = True
                    self._capture_and_emit_frame("set_mode", loop)
                    label = "iPhone 13 Pro Max 手机视口" if mode == "mobile" else "桌面视口"
                    return f"OK: 浏览器已切换为{label}（{vw}×{vh}），HUD 实时窗口已同步。"

                if act == "open":
                    url = check_url_safe(str(args.get("url") or ""))
                    self._emit_browser_msg(
                        {"type": "hud_browser", "action": "loading", "url": url, "mode": self._browser_mode}, loop)
                    self._ensure_browser_viewport()
                    rc, open_out = self._run_ab(["open", url], timeout=35.0)
                    if rc != 0:
                        return f"ERROR 打开网页失败:\n{_clip(open_out, 4000)}"
                    self._browser_open = True
                    self._ensure_browser_viewport()
                    self._capture_and_emit_frame("open", loop)
                    _, snap_out = self._run_ab(["snapshot", "-i"], timeout=20.0)
                    return f"{open_out}\n\n[可交互无障碍树 Snapshot]\n{_clip(snap_out, 7500)}"

                self._browser_open = True
                if act == "snapshot":
                    _, snap_out = self._run_ab(["snapshot", "-i"], timeout=20.0)
                    _, url_out = self._run_ab(["get", "url"], timeout=10.0)
                    return f"URL: {url_out}\n{_clip(snap_out, 8000)}"

                if act == "click":
                    target = str(args.get("target") or "").strip()
                    if not target:
                        return "ERROR: click 需要提供 target（如 '@e1'）"
                    rc, click_out = self._run_ab(["click", target], timeout=25.0)
                    if rc != 0:
                        return f"ERROR 点击失败:\n{_clip(click_out, 3000)}"
                    self._capture_and_emit_frame("click", loop)
                    _, url_out = self._run_ab(["get", "url"], timeout=10.0)
                    _, snap_out = self._run_ab(["snapshot", "-i"], timeout=20.0)
                    return f"已点击 {target} -> 当前 URL: {url_out}\n{_clip(snap_out, 7000)}"

                if act == "click_xy":
                    vw, vh = self._ensure_browser_viewport()
                    try:
                        x = float(args.get("x"))  # type: ignore[arg-type]
                        y = float(args.get("y"))  # type: ignore[arg-type]
                    except (TypeError, ValueError):
                        return "ERROR: click_xy 需要提供数值 x/y 坐标"
                    if not (math.isfinite(x) and math.isfinite(y)):
                        return "ERROR: click_xy 坐标必须是有限数值"
                    x = max(0.0, min(float(vw - 1), x))
                    y = max(0.0, min(float(vh - 1), y))
                    self._run_ab(["mouse", "move", f"{x:.1f}", f"{y:.1f}"], timeout=10.0)
                    self._run_ab(["mouse", "down"], timeout=8.0)
                    self._run_ab(["mouse", "up"], timeout=8.0)
                    time.sleep(0.14)
                    self._capture_and_emit_frame("click_xy", loop, refresh_meta=True)
                    return f"已在手机视口坐标 ({x:.0f}, {y:.0f}) 点击 -> 当前 URL: {self._browser_last_url}"

                if act == "type_text":
                    txt = str(args.get("text") or "")
                    if txt:
                        self._run_ab(["keyboard", "--", "inserttext", txt], timeout=10.0)
                        self._capture_and_emit_frame("type_text", loop, refresh_meta=False)
                    return "OK"

                if act == "key_press":
                    key = str(args.get("key") or "Enter").strip() or "Enter"
                    self._run_ab(["press", "--", key], timeout=12.0)
                    time.sleep(0.12)
                    self._capture_and_emit_frame("key_press", loop, refresh_meta=(key == "Enter"))
                    return "OK"

                if act == "fill":
                    target = str(args.get("target") or "").strip()
                    text = str(args.get("text") or "")
                    if not target:
                        return "ERROR: fill 需要提供 target（如 '@e2'）"
                    rc, fill_out = self._run_ab(["fill", target, text], timeout=20.0)
                    if rc != 0:
                        return f"ERROR 输入失败:\n{_clip(fill_out, 3000)}"
                    self._capture_and_emit_frame("fill", loop)
                    return f"已在 {target} 填入文本（{len(text)} 字符）。如需提交可调用 press key='Enter' 或 click 提交按钮。"

                if act == "type":
                    target = str(args.get("target") or "").strip()
                    text = str(args.get("text") or "")
                    if not target:
                        return "ERROR: type 需要提供 target（如 '@e2'）"
                    rc, type_out = self._run_ab(["type", target, text], timeout=20.0)
                    if rc != 0:
                        return f"ERROR 输入失败:\n{_clip(type_out, 3000)}"
                    self._capture_and_emit_frame("type", loop)
                    return f"已在 {target} 键入文本（{len(text)} 字符）。"

                if act == "press":
                    key = str(args.get("text") or "Enter").strip() or "Enter"
                    rc, press_out = self._run_ab(["press", "--", key], timeout=20.0)
                    if rc != 0:
                        return f"ERROR 按键失败:\n{_clip(press_out, 3000)}"
                    self._capture_and_emit_frame("press", loop)
                    _, url_out = self._run_ab(["get", "url"], timeout=10.0)
                    _, snap_out = self._run_ab(["snapshot", "-i"], timeout=20.0)
                    return f"已按下 {key} -> 当前 URL: {url_out}\n{_clip(snap_out, 7000)}"

                if act == "scroll":
                    delta = args.get("delta_y")
                    if delta is not None:
                        try:
                            d = float(delta)  # type: ignore[arg-type]
                        except (TypeError, ValueError):
                            return "ERROR: scroll 的 delta_y 必须是数值"
                        if not math.isfinite(d):
                            return "ERROR: scroll 的 delta_y 必须是有限数值"
                        direction = "up" if d < 0 else "down"
                        amount = max(40, min(2400, int(abs(d))))
                    else:
                        direction = "up" if str(args.get("direction") or "down").lower() == "up" else "down"
                        amount = 650
                    self._ensure_browser_viewport()
                    self._run_ab(["scroll", direction, str(amount)], timeout=12.0)
                    self._capture_and_emit_frame("scroll", loop, refresh_meta=not from_ui)
                    if from_ui:
                        return "OK"
                    _, snap_out = self._run_ab(["snapshot", "-i"], timeout=20.0)
                    return f"已向{('上' if direction == 'up' else '下')}滚动:\n{_clip(snap_out, 7000)}"

                if act == "read":
                    url_opt = str(args.get("url") or "").strip()
                    if url_opt:
                        check_url_safe(url_opt)
                        rc, txt = self._run_ab(["read", url_opt], timeout=35.0)
                    else:
                        rc, txt = self._run_ab(["get", "text", "body"], timeout=20.0)
                    return _clip(txt or "(页面无正文文本)", 12000)

                if act in ("back", "forward", "reload"):
                    _, cur_url = self._run_ab(["get", "url"], timeout=10.0)
                    self._emit_browser_msg(
                        {"type": "hud_browser", "action": "loading",
                         "url": (cur_url or "").strip(), "mode": self._browser_mode}, loop)
                    self._ensure_browser_viewport()
                    rc, nav_out = self._run_ab([act], timeout=20.0)
                    if rc != 0:
                        return f"ERROR {act} 失败:\n{_clip(nav_out, 2000)}"
                    self._capture_and_emit_frame(act, loop)
                    _, snap_out = self._run_ab(["snapshot", "-i"], timeout=20.0)
                    return _clip(snap_out, 7000)

                if act == "screenshot":
                    fname = f"shot_{int(time.time() * 1000)}.png"
                    fpath = SCREENSHOT_DIR / fname
                    rc, out = self._run_ab(["screenshot", str(fpath)], timeout=25.0)
                    if rc != 0 or not fpath.is_file():
                        return f"ERROR 截图失败: {out}"
                    self._capture_and_emit_frame("screenshot", loop)
                    _, title_out = self._run_ab(["get", "title"], timeout=10.0)
                    _, url_out = self._run_ab(["get", "url"], timeout=10.0)
                    return json.dumps({
                        "ok": True,
                        "title": title_out,
                        "url": url_out,
                        "path": str(fpath),
                        "web_url": f"/hud-shots/{fname}",
                        "bytes": fpath.stat().st_size,
                    }, ensure_ascii=False)

                return f"ERROR: 不支持的 browser_control action: {act}"

            try:
                return await asyncio.to_thread(_do)
            except Exception as exc:
                return f"ERROR 浏览器操作异常: {type(exc).__name__}: {exc}"

    async def reap_idle_browser(self) -> bool:
        """Close idle headless Chromium and idle `:99` virtual Xvfb screen."""
        reaped_virtual = await self.desktop.reap_idle_virtual_screen()
        if not self._browser_open:
            return reaped_virtual
        if time.monotonic() - self._last_browser_activity < BROWSER_IDLE_TTL_SEC:
            return reaped_virtual
        async with self._browser_lock:
            if not self._browser_open or time.monotonic() - self._last_browser_activity < BROWSER_IDLE_TTL_SEC:
                return reaped_virtual
            try:
                await asyncio.to_thread(self._run_ab, ["close"], 12.0)
            except Exception:
                pass
            self._browser_open = False
            self._viewport_applied = None
            return True

    def _exec_web_search(self, args: dict[str, Any]) -> str:
        q = str(args.get("query") or "").strip()
        lim = max(1, min(10, int(args.get("max_results") or 6)))
        try:
            res = self.web.web_search(query=q, max_results=lim)
            return _clip(json.dumps(res, ensure_ascii=False, indent=2), 10000)
        except WebError as exc:
            return f"ERROR ({exc.code}): {exc.message}"
        except Exception as exc:
            return f"ERROR: {type(exc).__name__}: {exc}"

    def _exec_fetch_url(self, args: dict[str, Any]) -> str:
        url = str(args.get("url") or "").strip()
        max_chars = max(500, min(50000, int(args.get("max_chars") or 12000)))
        try:
            res = self.web.fetch_url(url=url, max_chars=max_chars)
            return _clip(json.dumps(res, ensure_ascii=False), max_chars + 1000)
        except WebError as exc:
            return f"ERROR ({exc.code}): {exc.message}"
        except Exception as exc:
            return f"ERROR: {type(exc).__name__}: {exc}"

    def _exec_read_file(self, args: dict[str, Any]) -> str:
        try:
            p = self._resolve_read_path(str(args.get("path") or ""))
        except PermissionError as exc:
            return f"BLOCKED: {exc}"
        if not p.is_file():
            return f"ERROR: 文件不存在: {p}"
        if p.stat().st_size > MAX_FILE_READ_BYTES:
            return f"ERROR: 文件超过 {MAX_FILE_READ_BYTES} 字节，请用 vm_shell head/tail/grep 分段查看"
        start = max(1, int(args.get("start_line") or 1))
        lines_n = max(1, min(500, int(args.get("max_lines") or 200)))
        all_lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        chunk = all_lines[start - 1 : start - 1 + lines_n]
        numbered = "\n".join(f"{i + start:5d}| {ln}" for i, ln in enumerate(chunk))
        return f"[{p} 共 {len(all_lines)} 行]\n{numbered or '(空文件)'}"

    def _exec_write_file(self, args: dict[str, Any]) -> str:
        try:
            p, _ = self._resolve_write_path(str(args.get("path") or ""))
        except PermissionError as exc:
            return f"BLOCKED: {exc}"
        content = str(args.get("content") or "")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"OK: 已写入 {p}（{len(content)} 字符）"

    def _exec_edit_file(self, args: dict[str, Any]) -> str:
        try:
            p, _ = self._resolve_write_path(str(args.get("path") or ""))
        except PermissionError as exc:
            return f"BLOCKED: {exc}"
        if not p.is_file():
            return f"ERROR: 文件不存在: {p}"
        old = str(args.get("old_string") or "")
        new = str(args.get("new_string") or "")
        rep_all = bool(args.get("replace_all"))
        if not old:
            return "ERROR: old_string 不能为空"
        txt = p.read_text(encoding="utf-8")
        cnt = txt.count(old)
        if cnt == 0:
            return "ERROR: 未找到匹配的 old_string"
        if cnt > 1 and not rep_all:
            return f"ERROR: old_string 出现 {cnt} 次，请提供更精确上下文或设置 replace_all=true"
        p.write_text(txt.replace(old, new, -1 if rep_all else 1), encoding="utf-8")
        return f"OK: 已更新 {p}（替换 {cnt if rep_all else 1} 处）"

    def _exec_system_info(self) -> str:
        info: dict[str, Any] = {
            "hostname": platform.node(),
            "host_label": HOST_LABEL,
            "platform": f"{platform.system()} {platform.release()} ({platform.machine()})",
            "python": platform.python_version(),
            "mode": "jarvis-slim-core",
            "agent_browser_installed": Path(self.agent_browser_bin).is_file() or bool(shutil.which(self.agent_browser_bin)),
            "chromium_bin": self.chromium_bin,
            "browser_session_active": self._browser_open,
            "desktop": self.desktop.capabilities(),
            "extensions": {
                "wechat_ops": self.plugins.wechat_available(),
                "home_printer": self.plugins.printer_available(),
            },
            "memories_stored": self.store.memory_count(),
        }
        try:
            du = shutil.disk_usage("/")
            info["disk_root_gb"] = {
                "total": round(du.total / (1024**3), 1),
                "used": round(du.used / (1024**3), 1),
                "free": round(du.free / (1024**3), 1),
                "percent": round(du.used * 100.0 / max(1, du.total), 1),
            }
        except Exception:
            pass
        if hasattr(os, "getloadavg"):
            try:
                la = os.getloadavg()
                info["loadavg_1_5_15"] = [round(x, 2) for x in la]
            except Exception:
                pass
        if Path("/proc/meminfo").is_file():
            try:
                mem_kv = {}
                for ln in Path("/proc/meminfo").read_text(encoding="ascii", errors="ignore").splitlines():
                    if ":" in ln:
                        k, v = ln.split(":", 1)
                        mem_kv[k.strip()] = int(v.strip().split()[0])
                tot = mem_kv.get("MemTotal", 0)
                avail = mem_kv.get("MemAvailable", 0)
                if tot:
                    info["memory_gb"] = {
                        "total": round(tot / (1024**2), 2),
                        "available": round(avail / (1024**2), 2),
                        "used_percent": round((tot - avail) * 100.0 / tot, 1),
                    }
            except Exception:
                pass
        return json.dumps(info, ensure_ascii=False, indent=2)
