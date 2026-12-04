"""WebSocket & live state bridge connecting `GDDXX-Jarvis` 3D HUD to `atlas` owners.

Mounted at `/ws/hud` inside `deploy/compose/serve_workbench.py` (behind `BasicAuthGate`).
Provides:
1. Real-time multi-tab `Brain Window` (`brain_*` <-> `/api/v1/runs` + SSE `/events` +
   online tool approvals `/api/v1/tool-approvals/{id}:approve|:deny` + cancel + skills).
2. Live daily schedule & completion report (`HudScheduleStore` + `scheduler :8107`)
   and zero-key live weather (`Open-Meteo`).
3. Host CPU/MEM/NET telemetry, 14-unit agent cards, Bluetooth wake-word state sync,
   and 7 holographic machine teardowns (1 bundled demo + 6 cloud-unlock via WeChat activation).
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import datetime as dt
import json
import os
import re
import struct
import subprocess
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable

import httpx
from fastapi import WebSocket, WebSocketDisconnect

from services.gateway.sse import SseParser
from services.hud import hologram, schedule_weather, sysmon, setup_store
from services.hud.slim_core import SlimAgentCore
from services.hud.slim_tools import HOST_LABEL
from services.hud.wechat_companion import WeChatCompanionHub
from services.voice.bt_wake_loop import split_wake
from services.hud.jev_router import AgentJevRouter
from services.voice.speaker import VoiceprintStore

REPO_ROOT = Path(__file__).resolve().parents[2]
RUN_DIR = Path(os.environ.get("ATLAS_BT_RUN_DIR", str(REPO_ROOT / "run")))
BT_STATE_FILE = RUN_DIR / "bt-wake-state.json"
BT_MUTE_FLAG = RUN_DIR / "bt-wake-muted"

WORKSPACE_ID = os.environ.get("ATLAS_GATEWAY_WORKSPACE_ID", "ws_019b0000-0000-7000-8000-000000000002")
DEFAULT_PRINCIPAL = {
    "principal_id": "usr_019b0000-0000-7000-8000-000000000005",
    "kind": "user",
    "scopes": [
        "run:write",
        "run:read",
        "tools:execute",
        "memory:read",
        "memory:write",
        "artifacts:read",
        "artifacts:write",
        "approval:write",
    ],
}
FALLBACK_TOOLS = ["read_file", "write_file", "edit_file", "list_dir", "search_files"]

PRESETS = [
    {"id": "openai", "name": "OpenAI 兼容接口", "base_url": "https://api.openai.com/v1", "model": "gpt-4.1", "key": True},
    {"id": "custom", "name": "自定义中转 / 本地网关", "base_url": "http://127.0.0.1:8686/v1", "model": "deepseek-chat", "key": True},
    {"id": "deepseek", "name": "DeepSeek", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat", "key": True, "key_url": "https://platform.deepseek.com/api_keys"},
    {"id": "qwen", "name": "通义百炼", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "model": "qwen-plus", "key": True, "key_url": "https://bailian.console.aliyun.com/"},
    {"id": "kimi", "name": "Kimi", "base_url": "https://api.moonshot.cn/v1", "model": "kimi-k2-0711-preview", "key": True},
    {"id": "ollama", "name": "本地 Ollama", "base_url": "http://127.0.0.1:11434/v1", "model": "qwen2.5:7b", "key": False, "key_url": "https://ollama.com"},
]

_EFFORT_TO_REASONING: dict[str, str] = {
    "low": "low",
    "high": "medium",  # Brain Window button '中' carries data-effort="high"
    "max": "high",     # Brain Window button '高' carries data-effort="max"
}

_CONTINUOUS_NOISE_HALLUCINATIONS = {
    "谢谢观看",
    "感谢观看",
    "谢谢大家",
    "请不吝点赞",
    "字幕by索兰娅",
    "字幕",
    "amaraorg",
    "thankyou",
    "thankyouforwatching",
    "请用简体中文转写",
    "以下是简体中文的普通话对话",
    "以下是简体中文",
    "普通话对话",
    "以下是简体中文普通话唤醒对话",
    "请用简体中文",
}

# Whisper prompt-echo leaks: imperative transcription phrases that never occur in real voice commands.
_PROMPT_ECHO_LEAKS = ("请用简体中文", "以下是简体中文", "普通话对话")


def _is_continuous_noise(text: str) -> bool:
    stripped = re.sub(r"[\s\W_]+", "", text or "", flags=re.UNICODE).lower()
    if not stripped:
        return True
    if stripped in _CONTINUOUS_NOISE_HALLUCINATIONS:
        return True
    return any(leak in stripped for leak in _PROMPT_ECHO_LEAKS)


# Meaningless short vocal fillers / coughs that must NEVER interrupt a running turn.
_BARGE_FILLERS = {
    "嗯", "啊", "哦", "呃", "额", "唉", "哎", "喂", "哈", "哈哈", "哈哈哈", "咳", "咳咳",
    "嗯嗯", "啊啊", "哦哦", "呵呵", "嘿", "哼", "唔", "呜", "呃呃", "啧",
    "um", "uh", "ah", "oh", "hm", "hmm",
}

# Pure stop/interrupt commands: cancel the turn WITHOUT spending an LLM call.
_STOP_ONLY_RE = re.compile(
    r"停|停一下|停下|暂停|闭嘴|别说了|不用说了|先别说了|别讲了|打断|等一下|等等|先等等|算了|停止|安静|安静点"
    r"|stop|cancel|quiet|shutup"
)

# Strict anti-noise mode: only a wake word (split_wake) or one of these explicit cues may barge in.
_STRICT_BARGE_KEYWORD_RE = re.compile(
    r"停一下|停下|暂停|闭嘴|别说了|不用说了|打断|等一下|等等|停止|换一个|算了|stop|cancel"
)


def _barge_clean(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", text or "", flags=re.UNICODE).lower()


def _is_barge_noise_or_filler(text: str) -> bool:
    """Empty / punctuation-only / ASR hallucination / meaningless filler -> not a real interruption."""
    if _is_continuous_noise(text):
        return True
    stripped = _barge_clean(text)
    return not stripped or stripped in _BARGE_FILLERS


_STRONG_STOP_RE = re.compile(r"[。！？!?；;\n]")
_CLAUSE_STOP_RE = re.compile(r"[，,：:、]")


def _pop_tts_clause(buf: str, *, is_first: bool) -> tuple[str | None, str]:
    """Pop a speakable clause as early as safe on chunk 0, and on natural sentences thereafter."""
    if not buf:
        return None, ""
    if is_first:
        m = _STRONG_STOP_RE.search(buf)
        if m and m.end() >= 4:
            return buf[: m.end()], buf[m.end() :]
        if len(buf) >= 10:
            mc = _CLAUSE_STOP_RE.search(buf, 7)
            if mc:
                return buf[: mc.end()], buf[mc.end() :]
        if len(buf) >= 36:
            return buf[:36], buf[36:]
        return None, buf

    if len(buf) >= 12:
        last_strong = None
        for m in _STRONG_STOP_RE.finditer(buf):
            if m.end() >= 8:
                last_strong = m
        if last_strong:
            return buf[: last_strong.end()], buf[last_strong.end() :]
    if len(buf) >= 44:
        last_clause = None
        for mc in _CLAUSE_STOP_RE.finditer(buf):
            if mc.end() >= 18:
                last_clause = mc
        if last_clause:
            return buf[: last_clause.end()], buf[last_clause.end() :]
    if len(buf) >= 72:
        return buf[:72], buf[72:]
    return None, buf


_SPOKEN_HUD_SYSTEM_PROMPT = (
    "你是贾维斯（J.A.R.V.I.S / Atlas），主人的专属全息智能管家（严禁提及 OpenAI、GPT、Claude、Qwen 等底层模型或厂商名，严禁自称“由某某公司训练的 AI 助手”）。当前回答会实时逐句合成为语音播报并在极简字幕卡展示："
    "请用自然、干脆的中文口语直接作答，不要使用 **加粗** 或 Markdown 列表符号；"
    "除非主人要求详细展开，一般一到三句话说清重点；需要查系统、文件、记忆或执行操作时正常调用工具。"
)


@dataclass
class BrainTabState:
    tab_id: str
    session_id: str = field(default_factory=lambda: f"ses_{uuid.uuid4()}")
    effort: str = "high"
    active_run_id: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cost_microusd: int = 0

    def usage_msg(self) -> dict[str, Any]:
        total = self.input_tokens + self.output_tokens + self.reasoning_tokens
        return {
            "type": "brain",
            "kind": "usage_stats",
            "tab": self.tab_id,
            "tokens": total,
            "input": self.input_tokens,
            "cacheRead": 0,
            "output": self.output_tokens + self.reasoning_tokens,
            "cost": round(self.cost_microusd / 1_000_000.0, 4),
            "currency": "USD",
        }


def _format_tool_output(result_obj: Any) -> str:
    if not isinstance(result_obj, dict):
        return str(result_obj)[:1200]
    txt = result_obj.get("text")
    if isinstance(txt, str) and txt.strip():
        return txt.strip()[:1200]
    out = result_obj.get("output")
    if out is not None:
        return (out if isinstance(out, str) else json.dumps(out, ensure_ascii=False))[:1200]
    err = result_obj.get("error")
    if err:
        return json.dumps(err, ensure_ascii=False)[:1200]
    return json.dumps(result_obj, ensure_ascii=False)[:1200]


def _normalize_wav_header(audio_bytes: bytes) -> tuple[bytes, str]:
    """Fix streaming RIFF 0x7fffffff size placeholders so iOS Safari & Chrome decode cleanly."""
    if len(audio_bytes) > 44 and audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE":
        idx = audio_bytes.find(b"data", 12, 128)
        if idx > 0 and idx + 8 <= len(audio_bytes):
            pcm_len = len(audio_bytes) - (idx + 8)
            riff_len = len(audio_bytes) - 8
            buf = bytearray(audio_bytes)
            struct.pack_into("<I", buf, 4, riff_len)
            struct.pack_into("<I", buf, idx + 4, pcm_len)
            return bytes(buf), "audio/wav"
    if audio_bytes[:3] == b"ID3" or (len(audio_bytes) > 2 and audio_bytes[0] == 0xFF and (audio_bytes[1] & 0xE0) == 0xE0):
        return audio_bytes, "audio/mpeg"
    return audio_bytes, "audio/wav"


class _SseHudClient:
    """Queue-backed HUD client with the same `send_text` surface as a WebSocket.

    Lets SSE fallback clients (`GET /api/hud/stream`) share 100% of the WebSocket
    dispatch/broadcast behavior. Enqueue never blocks: when the queue is full the
    oldest frame is dropped so one slow reader can never stall a broadcast.
    """

    def __init__(self, maxsize: int = 512) -> None:
        self.client_id = uuid.uuid4().hex
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=maxsize)

    async def send_text(self, text: str) -> None:
        if self.queue.full():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self.queue.put_nowait(text)


HudClient = WebSocket | _SseHudClient


class HudBridge:
    """Manages connected HUD WebSockets, Brain Window SSE runs, approvals, schedule & telemetry."""

    def __init__(
        self,
        gateway_url: str,
        gateway_token: str,
        model_url: str = "http://127.0.0.1:8111",
        scheduler_url: str = "http://127.0.0.1:8107",
        schedule_store: schedule_weather.HudScheduleStore | None = None,
        transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
        asr_fn: Callable[[bytes, int], str] | None = None,
        tts_fn: Callable[[str], tuple[bytes, int]] | None = None,
        slim_core: SlimAgentCore | None = None,
        slim_mode: bool | None = None,
    ) -> None:
        self.gateway_url = gateway_url.rstrip("/")
        self.gateway_token = gateway_token
        self.model_url = model_url.rstrip("/")
        self.scheduler_url = scheduler_url.rstrip("/")
        self.schedule_store = schedule_store or schedule_weather.HudScheduleStore()
        self.transport_factory = transport_factory
        self._asr_fn = asr_fn
        self._tts_fn = tts_fn
        if slim_mode is None:
            self.slim_mode = (slim_core is not None) or (
                transport_factory is None and os.environ.get("ATLAS_SLIM_MODE", "1").strip() != "0"
            )
        else:
            self.slim_mode = bool(slim_mode)
        self.slim_core: SlimAgentCore | None = slim_core or (SlimAgentCore() if self.slim_mode else None)
        self.voiceprint = VoiceprintStore()
        self.jev_router = (
            self.slim_core.jev_router
            if (self.slim_core is not None and hasattr(self.slim_core, "jev_router"))
            else AgentJevRouter()
        )
        self._active_spoken_text: str = ""
        self._enrolling: bool = False
        self._wx_qr_watch_task: asyncio.Task[Any] | None = None
        if self.slim_mode and self.slim_core is not None:
            self.slim_core.tools.hud_emit = self._handle_hud_ui_from_tool
            self.slim_core.tools.voice_changed_cb = self.refresh_voice_selection
        # Zero-SSH reverse-connected desktop companion (paired from HUD Step 5).
        self.wechat_companion = WeChatCompanionHub()
        if self.slim_mode and self.slim_core is not None and hasattr(self.slim_core.tools, "plugins"):
            self.slim_core.tools.plugins.companion_hub = self.wechat_companion
        self._lazy_asr: Any = None
        self._lazy_wake_asr: Any = None
        self._lazy_tts: Any = None
        self._voice_gen: int = 1
        self.clients: set[HudClient] = set()
        self._sse_clients: dict[str, _SseHudClient] = {}
        default_sid = (
            self.slim_core.store.get_or_create_active_session("default")
            if (self.slim_mode and self.slim_core is not None)
            else f"ses_{uuid.uuid4()}"
        )
        self.tabs: dict[str, BrainTabState] = {"default": BrainTabState(tab_id="default", session_id=default_sid)}
        self._pending_approvals: dict[str, str] = {}  # approval_id -> tab_id
        self._cached_tools: list[str] | None = None
        self._cached_model_name: str = os.environ.get("LLM_MODEL", "gpt-5.6")
        self._pump_task: asyncio.Task[None] | None = None
        self._last_bt_ts = 0.0
        self._last_bt_heard = ""
        self._last_bt_reply = ""

    def _client(self, timeout: float | httpx.Timeout = 10.0) -> httpx.AsyncClient:
        transport = self.transport_factory() if self.transport_factory else None
        return httpx.AsyncClient(timeout=timeout, trust_env=False, transport=transport)

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.gateway_token:
            h["Authorization"] = f"Bearer {self.gateway_token}"
        return h

    def _tab(self, tab_id: str | None) -> BrainTabState:
        tid = (tab_id or "default").strip() or "default"
        if tid not in self.tabs:
            sid = (
                self.slim_core.store.get_or_create_active_session(tid)
                if (self.slim_mode and self.slim_core is not None)
                else f"ses_{uuid.uuid4()}"
            )
            self.tabs[tid] = BrainTabState(tab_id=tid, session_id=sid)
        return self.tabs[tid]

    async def broadcast(self, msg: dict[str, Any]) -> None:
        if not self.clients:
            return
        raw = json.dumps(msg, ensure_ascii=False)
        dead: list[HudClient] = []
        for ws in list(self.clients):
            try:
                await ws.send_text(raw)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    def broadcast_sync(self, msg: dict[str, Any], loop: asyncio.AbstractEventLoop) -> None:
        asyncio.run_coroutine_threadsafe(self.broadcast(msg), loop)

    def register_sse_client(self) -> _SseHudClient:
        client = _SseHudClient()
        self._sse_clients[client.client_id] = client
        self.clients.add(client)
        return client

    def unregister_sse_client(self, client_id: str) -> None:
        client = self._sse_clients.pop(client_id, None)
        if client is not None:
            self.clients.discard(client)

    async def _discover_allowed_tools(self, client: httpx.AsyncClient) -> list[str]:
        if self._cached_tools:
            return self._cached_tools
        try:
            r = await client.get(f"{self.gateway_url}/internal/v1/tools", headers=self._headers())
            if r.status_code == 200:
                body = r.json()
                raw_list = body.get("tools") if isinstance(body, dict) else body
                if isinstance(raw_list, list):
                    names = [str(t["name"]) for t in raw_list if isinstance(t, dict) and t.get("name")]
                    if names:
                        self._cached_tools = list(dict.fromkeys(names))
                        return self._cached_tools
        except Exception:
            pass
        return list(FALLBACK_TOOLS)

    async def fetch_llm_status(self) -> dict[str, Any]:
        if self.slim_mode and self.slim_core is not None:
            cfg = self.slim_core.provider_config()
            self._cached_model_name = cfg.model or self._cached_model_name
            return {
                "type": "llm",
                "kind": "status",
                "configured": setup_store.configured(cfg),
                "has_key": bool(cfg.api_key),
                "provider": cfg.provider_id or "sb2",
                "base_url": cfg.base_url,
                "model": cfg.model,
                "name": "先生",
                "presets": PRESETS,
            }
        configured = False
        base_url = ""
        model = self._cached_model_name
        has_key = False
        try:
            async with self._client(timeout=2.5) as client:
                r = await client.get(f"{self.model_url}/api/v1/provider")
                if r.status_code == 200:
                    data = r.json()
                    has_key = bool(data.get("has_key"))
                    base_url = str(data.get("base_url") or "")
                    model = str(data.get("model") or model)
                    self._cached_model_name = model
                    configured = has_key or bool(base_url)
        except Exception:
            configured = True
        return {
            "type": "llm",
            "kind": "status",
            "configured": configured,
            "has_key": has_key,
            "provider": "dumate",
            "base_url": base_url,
            "model": model,
            "name": "先生",
            "presets": PRESETS,
        }

    async def fetch_agents_snapshot(self) -> dict[str, Any]:
        busy_tabs = [t for t in self.tabs.values() if t.active_run_id]
        pending_count = (
            len(self.slim_core.pending_approvals)
            if (self.slim_mode and self.slim_core is not None)
            else len(self._pending_approvals)
        )
        brain_item: dict[str, Any] = {
            "id": "brain", "name": "BRAIN", "zh": "核心大脑",
            "state": "run" if busy_tabs else "idle",
            "desc": f"执行中 · {busy_tabs[0].active_run_id[:12]}" if busy_tabs else (
                f"Slim 单核直连 · {self._cached_model_name}" if self.slim_mode else "Gateway 14 单元在线"
            ),
        }
        if pending_count:
            brain_item["state"] = "warn"
            brain_item["desc"] = f"{pending_count} 项操作待你批准"

        if self.slim_mode and self.slim_core is not None:
            b_open = self.slim_core.tools._browser_open
            wx_ok = self.slim_core.tools.plugins.wechat_available()
            jobs_item = {
                "id": "jobs", "name": "SYSTEM", "zh": f"{HOST_LABEL} 系统",
                "state": "idle",
                "desc": "分级 Shell + 微信桥在线" if wx_ok else "分级 Shell · 零打扰桌面就绪",
            }
            learn_item = {
                "id": "learn", "name": "BROWSER", "zh": "极速浏览器",
                "state": "run" if b_open else "idle",
                "desc": "Rust agent-browser · 会话活跃" if b_open else "agent-browser · 按需唤醒 (0MB)",
            }
        else:
            jobs_item = {"id": "jobs", "name": "EMPLOYEES", "zh": "员工与任务", "state": "idle", "desc": "多角色员工待命"}
            learn_item = {"id": "learn", "name": "SKILLS", "zh": "技能与工具", "state": "idle", "desc": "17 核心工具已挂载"}
        bt_item: dict[str, Any] = {"id": "review", "name": "VOICE", "zh": "蓝牙耳麦", "state": "idle", "desc": "离线 Whisper 零费唤醒"}

        if not self.slim_mode:
            try:
                async with self._client(timeout=2.0) as client:
                    r_ready = await client.get(f"{self.gateway_url}/health/ready")
                    if r_ready.status_code != 200 and not self._pending_approvals:
                        brain_item = {"id": "brain", "name": "BRAIN", "zh": "核心大脑", "state": "warn", "desc": f"网关状态 HTTP {r_ready.status_code}"}

                    r_emp = await client.get(f"{self.gateway_url}/api/v1/employees/cards", headers=self._headers())
                    if r_emp.status_code == 200:
                        cards = r_emp.json().get("items") or r_emp.json().get("cards") or []
                        jobs_item["desc"] = f"{len(cards)} 名专职员工在岗"

                    r_sk = await client.get(f"{self.gateway_url}/api/v1/skills", headers=self._headers())
                    if r_sk.status_code == 200:
                        sks = r_sk.json().get("items") or r_sk.json().get("skills") or []
                        enabled = sum(1 for s in sks if isinstance(s, dict) and s.get("enabled"))
                        unconfirmed = sum(1 for s in sks if isinstance(s, dict) and s.get("needs_confirmation"))
                        if unconfirmed:
                            learn_item["state"] = "warn"
                            learn_item["desc"] = f"{unconfirmed} 项技能待确认 · 已启用 {enabled}"
                        else:
                            learn_item["desc"] = f"已启用 {enabled}/{len(sks)} 技能 · 17 工具"
            except Exception:
                pass

        if BT_MUTE_FLAG.exists():
            bt_item["state"] = "off"
            bt_item["desc"] = "已暂停聆听（按 M 恢复）"
        elif BT_STATE_FILE.is_file():
            try:
                bt = json.loads(BT_STATE_FILE.read_text(encoding="utf-8"))
                age = time.time() - float(bt.get("updated_at") or 0)
                if age < 30:
                    st = bt.get("state", "idle")
                    if st in ("thinking", "speaking", "listening", "active"):
                        bt_item["state"] = "run"
                        bt_item["desc"] = f"对话中 · {bt.get('heard') or '10s 免唤醒窗口'}"
                    else:
                        bt_item["state"] = "idle"
                        bt_item["desc"] = f"蓝牙待命 · {bt.get('wake_asr', 'local')} 唤醒"
            except Exception:
                pass

        return {"type": "agents", "items": [brain_item, jobs_item, learn_item, bt_item]}

    async def push_schedule_and_weather(self, ws: HudClient | None = None) -> None:
        eff_sched_url = "" if self.slim_mode else self.scheduler_url
        sched_msg = await schedule_weather.build_merged_schedule_msg(self.schedule_store, eff_sched_url)
        if ws is not None:
            await ws.send_text(json.dumps(sched_msg, ensure_ascii=False))
        else:
            await self.broadcast(sched_msg)

        wx_msg = await schedule_weather.fetch_live_weather()
        if wx_msg:
            if ws is not None:
                await ws.send_text(json.dumps(wx_msg, ensure_ascii=False))
            else:
                await self.broadcast(wx_msg)

    async def execute_brain_run(
        self,
        tab_id: str,
        prompt: str,
        *,
        from_hud_bar: bool = False,
        speak_audio: bool = False,
        target_ws: HudClient | None = None,
        voice_gen: int | None = None,
    ) -> str:
        """Create a contract-valid `/api/v1/runs` run and stream live SSE + sentence-level TTS."""
        tab = self._tab(tab_id)
        q = (prompt or "").strip()
        if not q:
            return ""

        request_id = f"req_{uuid.uuid4()}"
        run_id = f"run_{uuid.uuid4()}"
        idem_key = f"hud.{uuid.uuid4()}"
        deadline = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
        clean_q = re.sub(r"[\s\W_]+", "", q, flags=re.UNICODE)
        is_tiny_greeting = len(clean_q) <= 4 and clean_q in {"你好", "您好", "在吗", "嗨", "哈喽", "早", "早上好", "晚上好"}
        reasoning = (
            "low"
            if (from_hud_bar and speak_audio and is_tiny_greeting and tab.effort != "max")
            else _EFFORT_TO_REASONING.get(tab.effort, "medium")
        )
        gen = voice_gen if voice_gen is not None else self._voice_gen

        await self.broadcast({"type": "brain", "kind": "status", "tab": tab.tab_id, "state": "working", "effort": tab.effort})
        if from_hud_bar:
            await self.broadcast({"type": "state", "state": "thinking"})

        streamed_chunks: list[str] = []
        final_answer = ""
        stop_reason = "end_turn"
        opened_drawer = False
        hud_stream_started = False
        hud_stream_id = f"s_{uuid.uuid4().hex[:10]}"

        tts_q: asyncio.Queue[str | None] = asyncio.Queue()
        tts_buf = ""
        in_code_fence = False
        fence_tail = ""
        queued_tts_chunks = 0
        queued_tts_chars = 0
        sent_tts_chunks = 0

        async def _send_ws_or_all(payload: dict[str, Any]) -> None:
            if target_ws is not None:
                await target_ws.send_text(json.dumps(payload, ensure_ascii=False))
            else:
                await self.broadcast(payload)

        async def _tts_stream_worker() -> None:
            nonlocal sent_tts_chunks
            seq = 0
            while True:
                clause = await tts_q.get()
                if clause is None:
                    break
                if gen != self._voice_gen:
                    continue
                try:
                    audio_bytes, mime = await asyncio.to_thread(self._synthesize_chunk, clause)
                    if audio_bytes and gen == self._voice_gen:
                        await _send_ws_or_all({
                            "type": "tts_audio",
                            "audio_b64": base64.b64encode(audio_bytes).decode("ascii"),
                            "mime": mime,
                            "generation": gen,
                            "seq": seq,
                        })
                        seq += 1
                        sent_tts_chunks += 1
                except Exception:
                    pass

        tts_worker_task = asyncio.create_task(_tts_stream_worker()) if speak_audio else None

        def _feed_tts_delta(delta_txt: str, *, flush: bool = False) -> None:
            nonlocal tts_buf, in_code_fence, fence_tail, queued_tts_chunks, queued_tts_chars
            if tts_worker_task is None or gen != self._voice_gen:
                return
            combined = fence_tail + delta_txt
            fence_tail = ""
            while "```" in combined:
                before, _, after = combined.partition("```")
                if not in_code_fence:
                    tts_buf += before
                in_code_fence = not in_code_fence
                combined = after
            if not flush and len(combined) >= 1 and combined.endswith(("`", "``")):
                keep = 2 if combined.endswith("``") else 1
                if not in_code_fence:
                    tts_buf += combined[:-keep]
                fence_tail = combined[-keep:]
            else:
                if not in_code_fence:
                    tts_buf += combined

            while queued_tts_chunks < 8 and queued_tts_chars < 320:
                popped, rest = _pop_tts_clause(tts_buf, is_first=(queued_tts_chunks == 0))
                if popped is None:
                    break
                tts_buf = rest
                clean_check = re.sub(r"[\s\W_]+", "", popped, flags=re.UNICODE)
                if len(clean_check) >= 2:
                    tts_q.put_nowait(popped)
                    queued_tts_chunks += 1
                    queued_tts_chars += len(clean_check)

            if flush and tts_buf.strip() and queued_tts_chunks < 8 and queued_tts_chars < 320:
                rem = tts_buf.strip()
                tts_buf = ""
                if len(re.sub(r"[\s\W_]+", "", rem, flags=re.UNICODE)) >= 1:
                    tts_q.put_nowait(rem)
                    queued_tts_chunks += 1

        try:
            await self.fetch_llm_status()
            if self.slim_mode and self.slim_core is not None:
                tab.active_run_id = run_id

                async def _on_reasoning(mid: str, txt: str) -> None:
                    await self.broadcast({"type": "brain", "kind": "think", "tab": tab.tab_id, "id": mid, "text": txt})

                async def _on_delta(mid: str, txt: str) -> None:
                    nonlocal hud_stream_started
                    streamed_chunks.append(txt)
                    await self.broadcast({"type": "brain", "kind": "say", "tab": tab.tab_id, "id": mid, "text": txt})
                    if from_hud_bar and gen == self._voice_gen:
                        if not hud_stream_started and txt.strip():
                            hud_stream_started = True
                            await self.broadcast({"type": "state", "state": "speaking"})
                        if hud_stream_started:
                            await self.broadcast({"type": "jarvis_stream", "id": hud_stream_id, "delta": txt, "done": False})
                        _feed_tts_delta(txt, flush=False)

                async def _on_tool_start(cid: str, tname: str, args_json: str) -> None:
                    await self.broadcast({
                        "type": "brain", "kind": "tool", "tab": tab.tab_id,
                        "id": cid, "title": tname, "input": args_json, "status": "in_progress",
                    })

                async def _on_tool_end(cid: str, tname: str, out_text: str, ui_st: str) -> None:
                    await self.broadcast({
                        "type": "brain", "kind": "tool", "tab": tab.tab_id,
                        "id": cid, "title": tname, "output": out_text[:1800], "status": ui_st,
                    })

                async def _on_ask(apr_id: str, cid: str, title_sha: str, args_json: str) -> None:
                    await self.broadcast({
                        "type": "brain", "kind": "tool", "tab": tab.tab_id,
                        "id": cid, "title": title_sha, "input": args_json, "status": "in_progress",
                    })
                    await self.broadcast({
                        "type": "brain", "kind": "ask", "tab": tab.tab_id,
                        "ask": apr_id, "tool": cid,
                    })
                    await self.broadcast(await self.fetch_agents_snapshot())

                async def _on_usage(in_tok: int, out_tok: int, r_tok: int) -> None:
                    tab.input_tokens += in_tok
                    tab.output_tokens += out_tok
                    tab.reasoning_tokens += r_tok
                    await self.broadcast(tab.usage_msg())

                final_answer, stop_reason = await self.slim_core.run_turn(
                    tab_id=tab.tab_id,
                    session_id=tab.session_id,
                    prompt=q,
                    reasoning_effort=reasoning,
                    spoken_mode=bool(from_hud_bar and speak_audio),
                    on_reasoning=_on_reasoning,
                    on_text_delta=_on_delta,
                    on_tool_start=_on_tool_start,
                    on_tool_end=_on_tool_end,
                    on_approval_ask=_on_ask,
                    on_usage=_on_usage,
                )
            else:
                async with self._client(timeout=httpx.Timeout(180.0, connect=5.0)) as client:
                    allowed_tools = await self._discover_allowed_tools(client)
                    run_messages = (
                        [{"role": "system", "content": _SPOKEN_HUD_SYSTEM_PROMPT}, {"role": "user", "content": q}]
                        if (from_hud_bar and speak_audio)
                        else [{"role": "user", "content": q}]
                    )
                    spec = {
                        "spec_version": "1.0",
                        "request_id": request_id,
                        "workspace_id": WORKSPACE_ID,
                        "principal": DEFAULT_PRINCIPAL,
                        "run_id": run_id,
                        "parent_run_id": None,
                        "session_id": tab.session_id,
                        "messages": run_messages,
                        "model": {"name": self._cached_model_name, "reasoning_effort": reasoning, "temperature": 0.2},
                        "tool_policy": {"allowed_tools": allowed_tools, "approval_policy": "default"},
                        "budget": {
                            "deadline_at": deadline,
                            "max_elapsed_ms": 600_000,
                            "max_steps": 12,
                            "max_tool_calls": 20,
                            "max_input_tokens": 64_000,
                            "max_output_tokens": 4_096,
                        },
                        "idempotency_key": idem_key,
                        "feature_flags": {
                            "reasoning.raw_internal": False,
                            "voice.realtime": False,
                            "desktop.control": False,
                            "context.session_history": True,
                            "context.memory_recall": True,
                            "context.skills": True,
                        },
                        "client": {"name": "jarvis-hud", "version": "1.0.0", "channel": "hud"},
                    }
                    create_headers = {**self._headers(), "Idempotency-Key": idem_key, "X-Request-ID": request_id}
                    r_create = await client.post(f"{self.gateway_url}/api/v1/runs", headers=create_headers, json=spec)
                    if r_create.status_code not in (200, 201, 202):
                        # Fallback to legacy `/api/chat` if `/api/v1/runs` is unconfigured
                        reply = await self._fallback_legacy_chat(client, q, tab.session_id)
                        await self.broadcast({"type": "brain", "kind": "say", "tab": tab.tab_id, "id": f"m_{uuid.uuid4().hex[:8]}", "text": reply})
                        await self.broadcast({"type": "brain", "kind": "status", "tab": tab.tab_id, "state": "idle", "effort": tab.effort, "stop": "end_turn"})
                        if from_hud_bar and reply:
                            await self.broadcast({"type": "state", "state": "speaking"})
                            await self.broadcast({"type": "jarvis_stream", "id": hud_stream_id, "delta": reply, "done": True})
                            hud_stream_started = True
                            _feed_tts_delta(reply, flush=True)
                        return reply

                    created = r_create.json()
                    actual_run_id = str(created.get("run_id") or run_id)
                    tab.active_run_id = actual_run_id

                    # Stream durable SSE events live
                    sse_headers = {**self._headers(), "Accept": "text/event-stream"}
                    parser = SseParser()
                    async with client.stream("GET", f"{self.gateway_url}/api/v1/runs/{actual_run_id}/events", headers=sse_headers) as sse_resp:
                        if sse_resp.status_code == 200:
                            async for raw_chunk in sse_resp.aiter_bytes():
                                for ev in parser.feed(raw_chunk):
                                    if not ev.data:
                                        continue
                                    try:
                                        env = json.loads(ev.data)
                                    except Exception:
                                        continue
                                    etype = str(env.get("type") or "")
                                    payload = env.get("payload") or {}
                                    if etype == "run.output.delta":
                                        mid = str(payload.get("message_id") or "msg")
                                        r_delta = str(payload.get("reasoning_content_delta") or "")
                                        c_delta = str(payload.get("content_delta") or "")
                                        if r_delta:
                                            await self.broadcast({"type": "brain", "kind": "think", "tab": tab.tab_id, "id": mid, "text": r_delta})
                                        if c_delta:
                                            streamed_chunks.append(c_delta)
                                            await self.broadcast({"type": "brain", "kind": "say", "tab": tab.tab_id, "id": mid, "text": c_delta})
                                            if from_hud_bar:
                                                if not hud_stream_started:
                                                    hud_stream_started = True
                                                    await self.broadcast({"type": "state", "state": "speaking"})
                                                await self.broadcast({"type": "jarvis_stream", "id": hud_stream_id, "delta": c_delta, "done": False})
                                                _feed_tts_delta(c_delta, flush=False)
                                    elif etype == "run.tool.call":
                                        if from_hud_bar and not opened_drawer:
                                            opened_drawer = True
                                            await self.broadcast({"type": "brain", "kind": "open", "tab": tab.tab_id})
                                        cid = str(payload.get("call_id") or "")
                                        tname = str(payload.get("name") or "tool")
                                        args_json = json.dumps(payload.get("arguments") or {}, ensure_ascii=False)
                                        await self.broadcast({
                                            "type": "brain", "kind": "tool", "tab": tab.tab_id,
                                            "id": cid, "title": tname, "input": args_json, "status": "in_progress",
                                        })
                                    elif etype == "run.tool.result":
                                        cid = str(payload.get("call_id") or "")
                                        tname = str(payload.get("name") or "tool")
                                        raw_st = str(payload.get("status") or "")
                                        ui_st = "completed" if raw_st == "succeeded" else ("failed" if raw_st == "failed" else "in_progress")
                                        out_text = _format_tool_output(payload.get("result"))
                                        await self.broadcast({
                                            "type": "brain", "kind": "tool", "tab": tab.tab_id,
                                            "id": cid, "title": tname, "output": out_text, "status": ui_st,
                                        })
                                    elif etype == "run.approval.required":
                                        apr_id = str(payload.get("approval_id") or "")
                                        cid = str(payload.get("call_id") or f"call_{apr_id}")
                                        tname = str(payload.get("name") or "高风险操作")
                                        sha_short = str(payload.get("action_sha256") or "")[:12]
                                        args_json = json.dumps(payload.get("arguments") or {}, ensure_ascii=False, indent=2)
                                        self._pending_approvals[apr_id] = tab.tab_id
                                        await self.broadcast({
                                            "type": "brain", "kind": "tool", "tab": tab.tab_id,
                                            "id": cid, "title": f"{tname} [sha256:{sha_short}]",
                                            "input": args_json, "status": "in_progress",
                                        })
                                        await self.broadcast({
                                            "type": "brain", "kind": "ask", "tab": tab.tab_id,
                                            "ask": apr_id, "tool": cid,
                                        })
                                        await self.broadcast(await self.fetch_agents_snapshot())
                                    elif etype in ("run.succeeded", "run.failed", "run.cancelled"):
                                        if etype == "run.cancelled":
                                            stop_reason = "cancelled"
                                        elif etype == "run.failed":
                                            stop_reason = "failed"
                                        break

                    # Fetch final RunResult snapshot for authoritative content & token accounting
                    r_snap = await client.get(f"{self.gateway_url}/api/v1/runs/{actual_run_id}", headers=self._headers())
                    if r_snap.status_code == 200:
                        snap = r_snap.json()
                        usage = snap.get("usage") or {}
                        tab.input_tokens += int(usage.get("input_tokens") or 0)
                        tab.output_tokens += int(usage.get("output_tokens") or 0)
                        tab.reasoning_tokens += int(usage.get("reasoning_tokens") or 0)
                        tab.cost_microusd += int(usage.get("cost_microusd") or 0)
                        await self.broadcast(tab.usage_msg())

                        out = snap.get("output") or {}
                        snap_content = str(out.get("content") or "") if isinstance(out, dict) else ""
                        if snap_content and not streamed_chunks:
                            await self.broadcast({
                                "type": "brain", "kind": "say", "tab": tab.tab_id,
                                "id": f"final_{actual_run_id}", "text": snap_content,
                            })
                            if from_hud_bar:
                                hud_stream_started = True
                                await self.broadcast({"type": "state", "state": "speaking"})
                                await self.broadcast({"type": "jarvis_stream", "id": hud_stream_id, "delta": snap_content, "done": False})
                                _feed_tts_delta(snap_content, flush=False)
                        final_answer = "".join(streamed_chunks).strip() or snap_content.strip()

                        if snap.get("state") == "failed" or stop_reason == "failed":
                            err = snap.get("error") or {}
                            err_msg = err.get("message") if isinstance(err, dict) else str(err or "运行失败")
                            await self.broadcast({"type": "brain", "kind": "error", "tab": tab.tab_id, "text": str(err_msg)})
                            final_answer = final_answer or f"任务执行失败：{err_msg}"

            out_reply = final_answer or ("已停止。" if stop_reason == "cancelled" else "已完成。")
            if from_hud_bar and gen == self._voice_gen:
                if hud_stream_started:
                    await self.broadcast({"type": "jarvis_stream", "id": hud_stream_id, "delta": "", "done": True})
                else:
                    await self.broadcast({"type": "state", "state": "speaking"})
                    await self.broadcast({"type": "jarvis_stream", "id": hud_stream_id, "delta": out_reply, "done": True})
                    _feed_tts_delta(out_reply, flush=False)

            await self.broadcast({
                "type": "brain", "kind": "status", "tab": tab.tab_id,
                "state": "idle", "effort": tab.effort, "stop": stop_reason,
            })
            return out_reply
        except Exception as exc:
            err_txt = f"{type(exc).__name__}: {exc}"
            await self.broadcast({"type": "brain", "kind": "error", "tab": tab.tab_id, "text": err_txt})
            await self.broadcast({"type": "brain", "kind": "status", "tab": tab.tab_id, "state": "idle", "effort": tab.effort})
            fallback_err = f"连接大脑异常：{type(exc).__name__}"
            if from_hud_bar and gen == self._voice_gen:
                err_delta = fallback_err if not hud_stream_started else f"\n{fallback_err}"
                await self.broadcast({"type": "jarvis_stream", "id": hud_stream_id, "delta": err_delta, "done": True})
            return fallback_err
        finally:
            if tts_worker_task is not None:
                _feed_tts_delta("", flush=True)
                tts_q.put_nowait(None)
                try:
                    await tts_worker_task
                except Exception:
                    pass
                if gen == self._voice_gen:
                    try:
                        await _send_ws_or_all({"type": "tts_done", "generation": gen, "count": sent_tts_chunks})
                    except Exception:
                        pass
                    if sent_tts_chunks == 0:
                        await self.broadcast({"type": "state", "state": "idle"})
            elif from_hud_bar and gen == self._voice_gen:
                await asyncio.sleep(0.25)
                await self.broadcast({"type": "state", "state": "idle"})
            tab.active_run_id = None
            await self.broadcast(await self.fetch_agents_snapshot())

    async def _handle_hud_ui_from_tool(self, payload: dict[str, Any]) -> None:
        if payload.get("type") == "hud_wechat_qr" and payload.get("stage") == "qr":
            await self.start_wechat_qr_takeover(speak_audio=False)
            return
        act = str(payload.get("action") or "").strip().lower()
        if act == "start_voiceprint":
            self._enrolling = True
            await self.broadcast(self.voiceprint.start_enrollment())
            return
        if act == "show_hologram":
            stem = str(payload.get("hologram") or "earth").strip().lower()
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None,
                hologram.show_by_stem,
                stem,
                lambda m: self.broadcast_sync(m, loop),
            )
            return
        if act == "hide_hologram":
            await self.broadcast({"type": "machine", "action": "hide"})
            await self.broadcast({"type": "earth", "action": "hide"})
        await self.broadcast(payload)

    async def _handle_browser_interact(self, msg: dict[str, Any]) -> None:
        """Execute one interactive gesture from the HUD phone window (WS or SSE+POST).

        Safety: every action reuses SlimToolExecutor._exec_browser, which runs
        check_url_safe on `open` (http/https only, no loopback/metadata SSRF).
        """
        act = str(msg.get("action") or "").strip().lower()
        if act not in {"open", "click_xy", "scroll", "back", "forward", "reload", "set_mode", "close", "type_text", "key_press"}:
            return
        if not (self.slim_mode and self.slim_core is not None):
            return
        args: dict[str, Any] = {"action": act, "from_ui": True}
        if act == "open":
            url = str(msg.get("url") or "").strip()
            if not url:
                return
            if not urllib.parse.urlsplit(url).scheme:
                url = "https://" + url  # "baidu.com" typed in the phone URL bar
            args["url"] = url
        elif act == "click_xy":
            try:
                args["x"] = float(msg.get("x"))  # type: ignore[arg-type]
                args["y"] = float(msg.get("y"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return
        elif act == "scroll":
            try:
                args["delta_y"] = float(msg.get("delta_y", 300))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return
        elif act == "set_mode":
            mode = str(msg.get("mode") or "").strip().lower()
            if mode not in ("mobile", "desktop"):
                return
            args["mode"] = mode
        elif act == "type_text":
            args["text"] = str(msg.get("text") or "")[:200]
        elif act == "key_press":
            args["key"] = str(msg.get("key") or "Enter")[:32]
        try:
            await self.slim_core.tools.execute("browser_control", args)
        except Exception:  # noqa: BLE001 - a failed gesture must never kill the bridge
            pass

    async def start_wechat_qr_takeover(
        self,
        *,
        speak_audio: bool = True,
        target_ws: HudClient | None = None,
        voice_gen: int | None = None,
    ) -> str:
        """Stage 2 & 3: Pop live WeChat QR to center of HUD, watch scan, reload DB/window takeover, and auto-resume pending task!"""
        if not (self.slim_mode and self.slim_core is not None):
            return ""
        plugins = self.slim_core.tools.plugins
        plugins.awaiting_qr_confirm = False
        pending = plugins.pending_qr_action
        pending_desc = pending["desc"] if pending else ""

        if self._wx_qr_watch_task and not self._wx_qr_watch_task.done():
            self._wx_qr_watch_task.cancel()

        from services.hud import wechat_driver
        det = await asyncio.to_thread(wechat_driver.detect_wechat_environment)
        if det.get("installed") and not det.get("running"):
            await asyncio.to_thread(wechat_driver.launch_local_wechat)
            await asyncio.sleep(1.2)

        import hashlib as _hashlib

        init_bytes, init_scanned = await asyncio.to_thread(wechat_driver.capture_linux_wechat_qr_state)
        last_digest = _hashlib.sha256(init_bytes).hexdigest()[:16] if init_bytes else ""
        init_payload: dict[str, Any] = {
            "type": "hud_wechat_qr",
            "stage": "qr",
            "scanned": init_scanned,
            "pending_desc": pending_desc,
        }
        if init_bytes:
            init_payload["qr_data_url"] = "data:image/png;base64," + base64.b64encode(init_bytes).decode("ascii")
        else:
            init_payload["qr_url"] = f"/api/atlas/setup/wechat/qr.png?_t={int(time.time() * 1000)}"
        await self.broadcast(init_payload)

        prompt_spoken = "好，二维码已弹到屏幕正中央，请用手机微信扫码确认，登上去后我会自动加载接管并接着办完。"
        await self._emit_reply_and_optional_tts(
            prompt_spoken, speak_audio=speak_audio, target_ws=target_ws, voice_gen=voice_gen
        )

        async def _watcher() -> None:
            nonlocal last_digest
            last_scanned = init_scanned
            try:
                deadline = time.monotonic() + 180.0
                logged_in = False
                while time.monotonic() < deadline:
                    await asyncio.sleep(1.0)
                    st = await asyncio.to_thread(wechat_driver.detect_wechat_environment)
                    if st.get("login_state") == "logged_in":
                        logged_in = True
                        break
                    # Real-time QR change push: auto-clicks expired QR & pushes new cropped QR immediately on change!
                    cur_bytes, cur_scanned = await asyncio.to_thread(wechat_driver.capture_linux_wechat_qr_state)
                    if cur_bytes:
                        cur_digest = _hashlib.sha256(cur_bytes).hexdigest()[:16]
                        if cur_digest != last_digest or cur_scanned != last_scanned:
                            last_digest = cur_digest
                            last_scanned = cur_scanned
                            await self.broadcast({
                                "type": "hud_wechat_qr",
                                "stage": "qr",
                                "qr_data_url": "data:image/png;base64," + base64.b64encode(cur_bytes).decode("ascii"),
                                "scanned": cur_scanned,
                                "pending_desc": pending_desc,
                            })
                if not logged_in:
                    await self.broadcast({"type": "hud_wechat_qr", "stage": "hide"})
                    return

                await self.broadcast({
                    "type": "hud_wechat_qr",
                    "stage": "taking_over",
                    "text": "检测到手机已确认登录，正在同步微信数据库密钥并接管聊天主窗口…",
                    "pending_desc": pending_desc,
                })
                # Let WeChat 4.x finish mounting chat list + SQLite WAL, then verify/reload wxread keys
                await asyncio.sleep(2.4)
                if plugins.wxread_bin.is_file():
                    def _sync_keys() -> None:
                        env = dict(os.environ)
                        env.setdefault("DISPLAY", ":0")
                        chk = subprocess.run(
                            [str(plugins.wxread_bin), "sessions"] + (["--keys-file", str(plugins.wxkeys_file)] if plugins.wxkeys_file.is_file() else []),
                            env=env, capture_output=True, text=True, timeout=12,
                        )
                        if chk.returncode != 0:
                            plugins.wxkeys_file.parent.mkdir(parents=True, exist_ok=True)
                            subprocess.run(
                                [str(plugins.wxread_bin), "keys", "-keys-file", str(plugins.wxkeys_file)],
                                env=env, capture_output=True, text=True, timeout=25,
                            )
                    try:
                        await asyncio.to_thread(_sync_keys)
                    except Exception:
                        pass

                await self.broadcast({
                    "type": "hud_wechat_qr",
                    "stage": "done",
                    "text": "微信主窗口与消息库已成功接管！",
                })

                # Stage 3: Automatically resume and finish the owner's saved WeChat task!
                saved = plugins.pending_qr_action
                plugins.pending_qr_action = None
                self._voice_gen += 1
                gen_now = self._voice_gen
                if saved and isinstance(saved.get("args"), dict):
                    p_args = saved["args"]
                    await self.broadcast({"type": "state", "state": "thinking"})
                    raw_res = await plugins.execute("wechat_ops", p_args)
                    act_name = str(p_args.get("action") or "")
                    if act_name == "send_message":
                        try:
                            rj = json.loads(raw_res)
                        except Exception:
                            rj = {}
                        if rj.get("ok") and rj.get("proof") == "PROOF_OK":
                            done_msg = f"主人，微信已加载接管完毕，刚才交代的消息「{p_args.get('text', '')}」已经成功发出去了。"
                        else:
                            done_msg = f"主人，微信已登录接管，但刚才那条消息未能确认落盘（{rj.get('reason') or rj.get('proof') or '请再试一次'}）。"
                        self._record_quick_turn(f"[扫码接管后自动续发] {saved.get('desc', '')}", done_msg)
                        await self._emit_reply_and_optional_tts(done_msg, speak_audio=True, voice_gen=gen_now)
                    elif act_name in ("voice_call", "video_call"):
                        try:
                            rj = json.loads(raw_res)
                        except Exception:
                            rj = {}
                        done_msg = (
                            f"主人，微信已加载接管，已为您向 {p_args.get('to', '')} 发起微信{'视频' if act_name == 'video_call' else '语音'}呼叫，请留意响铃。"
                            if rj.get("ok")
                            else f"主人，微信已接管，但发起通话未成功：{rj.get('reason') or '请检查联系人备注'}。"
                        )
                        self._record_quick_turn(f"[扫码接管后自动续拨] {saved.get('desc', '')}", done_msg)
                        await self._emit_reply_and_optional_tts(done_msg, speak_audio=True, voice_gen=gen_now)
                    else:
                        # Let LLM summarize read_chat / recent_messages / contacts naturally!
                        await self.execute_brain_run(
                            "default",
                            f"微信刚刚扫码登录并接管成功，这是刚才主人要求的微信操作结果，请用两句干脆中文口语直接汇报给主人：\n{raw_res[:3500]}",
                            from_hud_bar=True,
                            speak_audio=True,
                            voice_gen=gen_now,
                        )
                else:
                    done_msg = "主人，微信已成功加载并接管，随时可以帮您收发消息或拨打语音。"
                    await self._emit_reply_and_optional_tts(done_msg, speak_audio=True, voice_gen=gen_now)
            except asyncio.CancelledError:
                return
            except Exception:
                pass

        self._wx_qr_watch_task = asyncio.create_task(_watcher())
        return prompt_spoken

    async def cancel_wechat_qr_takeover(self, *, speak_ack: bool = False, target_ws: HudClient | None = None) -> None:
        if self.slim_mode and self.slim_core is not None:
            self.slim_core.tools.plugins.awaiting_qr_confirm = False
        if self._wx_qr_watch_task and not self._wx_qr_watch_task.done():
            self._wx_qr_watch_task.cancel()
        await self.broadcast({"type": "hud_wechat_qr", "stage": "hide"})
        if speak_ack:
            await self._emit_reply_and_optional_tts("好的主人，暂不扫码，需要时随时吩咐我。", speak_audio=True, target_ws=target_ws)

    async def start_voiceprint_enrollment(
        self,
        *,
        speak_intro: bool = False,
        target_ws: HudClient | None = None,
        voice_gen: int | None = None,
    ) -> str:
        self._enrolling = True
        msg = self.voiceprint.start_enrollment()
        await self.broadcast(msg)
        intro = "请按屏幕提示读出三句话，我来记住您的专属声线。"
        if speak_intro:
            await self._emit_reply_and_optional_tts(
                intro, speak_audio=True, target_ws=target_ws, voice_gen=voice_gen
            )
        return intro

    def _transcribe_sleep_wake(self, pcm: bytes, sample_rate: int) -> str:
        """Zero-cost offline wake-word transcription (SenseVoiceSmall by default)."""
        if self._asr_fn is not None:
            return self._asr_fn(pcm, sample_rate)
        from services.voice.asr import Asr, default_local_asr

        if self._lazy_wake_asr is None:
            self._lazy_wake_asr = default_local_asr(REPO_ROOT)
        try:
            if isinstance(self._lazy_wake_asr, Asr):
                # Legacy faster-whisper only when explicitly opted in: bias its prompt.
                old_prompt = os.environ.get("ATLAS_ASR_INITIAL_PROMPT")
                os.environ["ATLAS_ASR_INITIAL_PROMPT"] = "以下是简体中文普通话唤醒对话：贾维斯，你好贾维斯，嗨贾维斯。"
                try:
                    return self._lazy_wake_asr.transcribe_pcm16(pcm, sample_rate, "zh")
                finally:
                    if old_prompt is None:
                        os.environ.pop("ATLAS_ASR_INITIAL_PROMPT", None)
                    else:
                        os.environ["ATLAS_ASR_INITIAL_PROMPT"] = old_prompt
            return self._lazy_wake_asr.transcribe_pcm16(pcm, sample_rate, "zh")
        except Exception:
            return self._transcribe_audio(pcm, sample_rate)

    def _transcribe_audio(self, pcm: bytes, sample_rate: int) -> str:
        if self._asr_fn is not None:
            return self._asr_fn(pcm, sample_rate)
        from services.voice.asr import default_local_asr
        from services.voice.service import transcribe_pcm

        if self._lazy_asr is None:
            self._lazy_asr = default_local_asr(REPO_ROOT)
        return transcribe_pcm(self._lazy_asr, pcm, sample_rate)

    def refresh_voice_selection(self) -> None:
        """Apply the persisted picker voice to the live TTS immediately (no restart needed)."""
        if self._tts_fn is not None:
            return  # injected synthesis seam owns its voice
        if self._lazy_tts is not None:
            from services.voice.tts import saved_selection

            self._lazy_tts.apply_selection(saved_selection())

    def _synthesize_chunk(self, text: str) -> tuple[bytes, str]:
        from services.voice.service import clean_for_speech

        clean = clean_for_speech(text)
        if len(re.sub(r"[\s\W_]+", "", clean, flags=re.UNICODE)) < 1:
            return b"", "audio/wav"
        if self._tts_fn is not None:
            raw, _sr = self._tts_fn(clean)
        else:
            from services.voice.tts import Tts

            if self._lazy_tts is None:
                self._lazy_tts = Tts(str(REPO_ROOT / "models" / "piper" / "zh_CN-huayan-medium.onnx"))
            raw, _sr = self._lazy_tts.synth(clean)
        if not raw:
            return b"", "audio/wav"
        return _normalize_wav_header(raw)

    def _synthesize_speech(self, text: str) -> tuple[bytes, str]:
        from services.voice.service import clean_for_speech, speech_excerpt

        clean = speech_excerpt(clean_for_speech(text), max_sentences=3)
        if not clean:
            return b"", "audio/wav"
        return self._synthesize_chunk(clean)

    async def _emit_reply_and_optional_tts(
        self,
        reply_text: str,
        *,
        speak_audio: bool = False,
        target_ws: HudClient | None = None,
        voice_gen: int | None = None,
    ) -> None:
        self._active_spoken_text = reply_text
        await self.broadcast({"type": "state", "state": "speaking"})
        await self.broadcast({"type": "jarvis", "text": reply_text})
        sent_audio = False
        if speak_audio and reply_text.strip():
            gen = voice_gen if voice_gen is not None else self._voice_gen
            try:
                audio_bytes, mime = await asyncio.to_thread(self._synthesize_speech, reply_text)
                if audio_bytes and gen == self._voice_gen:
                    payload = {
                        "type": "tts_audio",
                        "audio_b64": base64.b64encode(audio_bytes).decode("ascii"),
                        "mime": mime,
                        "generation": gen,
                        "seq": 0,
                    }
                    done_payload = {"type": "tts_done", "generation": gen, "count": 1}
                    if target_ws is not None:
                        await target_ws.send_text(json.dumps(payload, ensure_ascii=False))
                        await target_ws.send_text(json.dumps(done_payload, ensure_ascii=False))
                    else:
                        await self.broadcast(payload)
                        await self.broadcast(done_payload)
                    sent_audio = True
            except Exception:
                pass
        if not sent_audio:
            await asyncio.sleep(0.35)
            await self.broadcast({"type": "state", "state": "idle"})

    def _record_quick_turn(self, user_text: str, reply: str) -> None:
        """Quick commands bypass the LLM but must stay in session history so follow-ups ("刚才那个模型放大一点") have context."""
        if self.slim_mode and self.slim_core is not None:
            self.slim_core.store.append_turn(self._tab("default").session_id, user_text, reply)

    async def handle_user_text(
        self,
        text: str,
        *,
        speak_audio: bool = False,
        target_ws: HudClient | None = None,
        voice_gen: int | None = None,
    ) -> str:
        """Handle HUD bottom-bar or mobile mic input: quick schedule/hologram or streaming Brain SSE + TTS."""
        q = (text or "").strip()
        if not q:
            return ""

        # 0. Quick voiceprint / sleep natural commands
        if re.search(r"(?:录入|采集|绑定|记录|记住).{0,4}(?:声线|声纹|声音)|^(?:声线录入|声纹录入)$", q):
            intro = await self.start_voiceprint_enrollment(
                speak_intro=speak_audio, target_ws=target_ws, voice_gen=voice_gen
            )
            self._record_quick_turn(q, intro)
            return intro
        if re.search(r"(?:清除|删除|重置|取消).{0,4}(?:声线|声纹)", q):
            self._enrolling = False
            st = self.voiceprint.clear()
            await self.broadcast({"type": "voiceprint_status", **st})
            reply_clr = "已清除主人声纹记录，现在说贾维斯即可直接唤醒。"
            self._record_quick_turn(q, reply_clr)
            await self._emit_reply_and_optional_tts(
                reply_clr, speak_audio=speak_audio, target_ws=target_ws, voice_gen=voice_gen
            )
            return reply_clr
        if re.search(r"^(?:进入沉睡|去沉睡|沉睡吧|休息吧|退下吧|去休息吧|待命吧)[。！!~～]*$", q):
            await self.broadcast({"type": "hud_ui", "action": "sleep"})
            reply_slp = "好的，我先进入沉睡待命，需要时叫一声贾维斯即可。"
            self._record_quick_turn(q, reply_slp)
            await self._emit_reply_and_optional_tts(
                reply_slp, speak_audio=speak_audio, target_ws=target_ws, voice_gen=voice_gen
            )
            return reply_slp

        # 0. Interactive WeChat QR scan confirmation ('好 / 现在扫 / 可以 / 弹出来' vs '算了 / 稍后 / 不用')
        if self.slim_mode and self.slim_core is not None and self.slim_core.tools.plugins.awaiting_qr_confirm:
            q_norm = re.sub(r"[\s\W_]+", "", q, flags=re.UNICODE)
            if re.search(r"^(?:好|好的|好呀|好啊|可以|行|嗯|嗯嗯|要|来吧|扫|扫码|现在扫|现在扫码|弹出来|弹出二维码|确认|打开二维码|马上扫)$", q_norm) or (
                len(q_norm) <= 14 and any(tok in q_norm for tok in ("现在扫", "弹出二维码", "把码弹", "扫码吧", "扫一下")) and "不" not in q_norm
            ):
                return await self.start_wechat_qr_takeover(
                    speak_audio=speak_audio, target_ws=target_ws, voice_gen=voice_gen
                )
            if re.search(r"^(?:不用|不用了|不要|算了|稍后|取消|先不扫|不扫|暂不)$", q_norm):
                await self.cancel_wechat_qr_takeover(speak_ack=speak_audio, target_ws=target_ws)
                return "好的主人，暂不扫码。"

        # 1. Quick schedule / todo natural command
        handled_sched, sched_reply = schedule_weather.try_handle_schedule_command(q, self.schedule_store)
        if handled_sched:
            self._record_quick_turn(q, sched_reply)
            await self.push_schedule_and_weather()
            await self._emit_reply_and_optional_tts(
                sched_reply, speak_audio=speak_audio, target_ws=target_ws, voice_gen=voice_gen,
            )
            return sched_reply

        # 2. Direct 3D hologram / scene projection
        loop = asyncio.get_running_loop()
        scene_reply = hologram.match_spoken_command(q, lambda m: self.broadcast_sync(m, loop))
        if scene_reply is not None:
            self._record_quick_turn(q, scene_reply)
            await self._emit_reply_and_optional_tts(
                scene_reply, speak_audio=speak_audio, target_ws=target_ws, voice_gen=voice_gen,
            )
            return scene_reply

        # 3. Full Gateway Run streamed live to HUD subtitle + sentence-by-sentence streaming TTS
        return await self.execute_brain_run(
            "default",
            q,
            from_hud_bar=True,
            speak_audio=speak_audio,
            target_ws=target_ws,
            voice_gen=voice_gen,
        )


    async def stop_host_mic_for_client(self, client: Any) -> None:
        tasks = getattr(self, "_host_mic_tasks", None)
        if not tasks:
            return
        t = tasks.pop(client, None)
        if t and not t.done():
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass

    async def start_host_mic_for_client(self, client: Any) -> None:
        import array
        import math
        import shutil as _shutil

        if not hasattr(self, "_host_mic_tasks"):
            self._host_mic_tasks = {}
        await self.stop_host_mic_for_client(client)

        cmd: list[str] | None = None
        if _shutil.which("pw-record"):
            cmd = ["pw-record", "--format", "s16", "--rate", "16000", "--channels", "1", "-"]
        elif _shutil.which("parecord"):
            cmd = ["parecord", "--raw", "--format=s16le", "--rate=16000", "--channels=1"]
        if not cmd:
            try:
                await client.send_text(json.dumps({"type": "host_mic_status", "active": False}, ensure_ascii=False))
            except Exception:
                pass
            return

        async def _runner() -> None:
            proc: asyncio.subprocess.Process | None = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                assert proc.stdout is not None
                try:
                    first = await asyncio.wait_for(proc.stdout.readexactly(3200), timeout=1.2)
                except Exception:
                    await client.send_text(json.dumps({"type": "host_mic_status", "active": False}, ensure_ascii=False))
                    return
                await client.send_text(json.dumps({"type": "host_mic_status", "active": True}, ensure_ascii=False))

                pre_roll: list[bytes] = [first]
                utt: list[bytes] = []
                active = False
                onset = 0
                speech_ms = 0
                silence_ms = 0
                utt_ms = 0
                noise_floor = 0.005

                while client in self.clients:
                    chunk = await proc.stdout.readexactly(3200)  # 100ms @ 16kHz s16le mono
                    samples = array.array("h")
                    samples.frombytes(chunk)
                    if not samples:
                        continue
                    acc = 0.0
                    for s in samples:
                        v = s / 32768.0
                        acc += v * v
                    rms = math.sqrt(acc / len(samples))

                    speaking_self = getattr(self, "_last_state", "") == "speaking"
                    thr = max(0.014, noise_floor * 2.8) * (3.2 if speaking_self else 1.0)

                    if not active:
                        pre_roll.append(chunk)
                        if len(pre_roll) > 4:
                            pre_roll.pop(0)
                        if rms >= thr:
                            onset += 100
                            if onset >= 200:
                                active = True
                                utt = list(pre_roll)
                                pre_roll.clear()
                                speech_ms = onset
                                silence_ms = 0
                                utt_ms = len(utt) * 100
                                await client.send_text(
                                    json.dumps({"type": "host_mic_level", "speaking": True, "rms": round(rms, 4)}, ensure_ascii=False)
                                )
                        else:
                            onset = 0
                            noise_floor = max(0.002, min(0.025, noise_floor * 0.985 + rms * 0.015))
                        continue

                    utt.append(chunk)
                    utt_ms += 100
                    if rms >= max(0.010, noise_floor * 2.1):
                        speech_ms += 100
                        silence_ms = 0
                    else:
                        silence_ms += 100

                    if silence_ms >= 800 or utt_ms >= 16000:
                        pcm_all = b"".join(utt)
                        utt.clear()
                        active = False
                        onset = 0
                        ok_speech = speech_ms >= 300
                        speech_ms = 0
                        silence_ms = 0
                        utt_ms = 0
                        await client.send_text(
                            json.dumps({"type": "host_mic_level", "speaking": False, "rms": 0}, ensure_ascii=False)
                        )
                        if ok_speech:
                            asyncio.create_task(
                                self.handle_voice_audio(
                                    client,
                                    {
                                        "audio_b64": base64.b64encode(pcm_all).decode("ascii"),
                                        "sample_rate": 16000,
                                        "continuous": True,
                                        "sleeping": False,
                                    },
                                )
                            )
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            finally:
                if proc is not None and proc.returncode is None:
                    try:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass

        self._host_mic_tasks[client] = asyncio.create_task(_runner())


    def _touch_user_activity(self) -> None:
        self._last_user_activity = time.monotonic()
        ev = getattr(self, "_dream_cancel_ev", None)
        if ev is not None and not ev.is_set():
            ev.set()

    def _ensure_dream_watchdog(self) -> None:
        if getattr(self, "_dream_watchdog_started", False):
            return
        self._dream_watchdog_started = True
        self._last_user_activity = time.monotonic()

        async def _watchdog() -> None:
            while True:
                await asyncio.sleep(60.0)
                if not (self.slim_mode and self.slim_core is not None):
                    continue
                if getattr(self, "_dream_running", False):
                    continue
                idle_sec = time.monotonic() - getattr(self, "_last_user_activity", time.monotonic())
                # Trigger automatic REM Dream after 25 minutes of quiet idle when >= 4 dialogues await consolidation
                if idle_sec >= 1500.0 and self.slim_core.store.unconsolidated_dialogue_count() >= 4:
                    await self.trigger_memory_dream(manual=False)

        try:
            asyncio.get_running_loop().create_task(_watchdog())
        except RuntimeError:
            pass

    async def trigger_memory_dream(self, *, manual: bool = False, target_ws: Any = None) -> dict[str, Any]:
        if not (self.slim_mode and self.slim_core is not None):
            return {"ok": False}
        if getattr(self, "_dream_running", False):
            return {"ok": False, "busy": True}
        from services.hud.dream_engine import run_dream_cycle

        self._dream_running = True
        cancel_ev = asyncio.Event()
        self._dream_cancel_ev = cancel_ev
        try:
            res = await run_dream_cycle(self.slim_core, cancel_event=cancel_ev, manual=manual)
            snap = await asyncio.to_thread(self.slim_core.store.hub.hub_snapshot, rescan=False)
            snap["recent_memories"] = self.slim_core.store.search_memory("", limit=10)
            payload = {"type": "memory_hub", "status": snap, "dream_result": res}
            if target_ws is not None:
                await target_ws.send_text(json.dumps(payload, ensure_ascii=False))
            else:
                await self.broadcast(payload)
            return res
        finally:
            self._dream_running = False

    async def handle_voice_audio(self, ws: HudClient, msg: dict[str, Any]) -> None:
        """Handle browser PCM16 audio: voiceprint enrollment, sleep wake-word ('贾维斯'), speaker verify, & 10s dialog."""
        is_sleeping = bool(msg.get("sleeping")) and not self._enrolling
        b64_data = str(msg.get("audio_b64") or "").strip()
        sample_rate = int(msg.get("sample_rate") or 16000)
        if not b64_data:
            if not is_sleeping:
                await ws.send_text(json.dumps({"type": "state", "state": "idle"}, ensure_ascii=False))
            return
        try:
            pcm = base64.b64decode(b64_data)
        except Exception:
            if not is_sleeping:
                await ws.send_text(json.dumps({"type": "state", "state": "idle"}, ensure_ascii=False))
            return
        if len(pcm) < 1600:
            if not is_sleeping:
                await ws.send_text(json.dumps({"type": "state", "state": "idle"}, ensure_ascii=False))
            return

        # 1. Voiceprint Enrollment Mode (3 guided sentences)
        if self._enrolling:
            ev = await asyncio.to_thread(self.voiceprint.add_enrollment_audio, pcm, sample_rate)
            await self.broadcast(ev)
            if ev.get("done"):
                self._enrolling = False
                self._voice_gen += 1
                gen = self._voice_gen
                await self.broadcast({"type": "voiceprint_status", **self.voiceprint.status_dict()})
                await self._emit_reply_and_optional_tts(
                    "专属声线录入完成。以后只有您的声音呼唤贾维斯，我才会唤醒。",
                    speak_audio=True,
                    target_ws=ws,
                    voice_gen=gen,
                )
            else:
                await ws.send_text(json.dumps({"type": "state", "state": "idle"}, ensure_ascii=False))
            return

        # 2. Provisional Smart Barge-In: verify voiceprint + transcript + mode BEFORE touching the
        #    running turn — a cough / door slam / bystander must never cancel the active response.
        if bool(msg.get("provisional_barge")) and not is_sleeping:
            await self._handle_provisional_barge(ws, pcm, sample_rate, msg)
            return

        # 3. Sleep Standby Mode: ONLY wake on '贾维斯' / 'Jarvis' (+ owner voiceprint verify if enrolled!)
        if is_sleeping:
            try:
                wake_txt = (await asyncio.to_thread(self._transcribe_sleep_wake, pcm, sample_rate)).strip()
            except Exception:
                return
            if not wake_txt or _is_continuous_noise(wake_txt):
                await ws.send_text(json.dumps({"type": "wake_ack", "woke": False, "heard": ""}, ensure_ascii=False))
                return
            woke, cmd = split_wake(wake_txt)
            if not woke:
                await ws.send_text(json.dumps({"type": "wake_ack", "woke": False, "heard": wake_txt}, ensure_ascii=False))
                return
            if self.voiceprint.is_enrolled:
                ok_spk, sim = await asyncio.to_thread(self.voiceprint.verify, pcm, sample_rate)
                if not ok_spk:
                    await ws.send_text(json.dumps({"type": "not_you", "score": sim}, ensure_ascii=False))
                    await ws.send_text(json.dumps({"type": "wake_ack", "woke": False, "not_you": True, "score": sim}, ensure_ascii=False))
                    return

            self._voice_gen += 1
            gen = self._voice_gen
            await self.handle_brain_cancel("default")
            await self.broadcast({"type": "wake_ack", "woke": True, "heard": wake_txt, "command": cmd})

            clean_cmd = re.sub(r"[\s\W_]+", "", cmd, flags=re.UNICODE)
            if not clean_cmd or clean_cmd in {"在吗", "在不在", "你好", "您好", "嗨", "醒醒", "出来", "在", "听到吗"}:
                await self.broadcast({"type": "you", "text": wake_txt})
                await self._emit_reply_and_optional_tts(
                    "我在，请吩咐。", speak_audio=True, target_ws=ws, voice_gen=gen
                )
                return

            # One-breath wake + command (e.g. "贾维斯，打开记忆卡片"): refine with primary ASR if different
            await self.broadcast({"type": "state", "state": "thinking"})
            try:
                refined_full = (await asyncio.to_thread(self._transcribe_audio, pcm, sample_rate)).strip()
            except Exception:
                refined_full = wake_txt
            if gen != self._voice_gen:
                return
            _, refined_cmd = split_wake(refined_full)
            eff_cmd = (refined_cmd or cmd).strip()
            await self.broadcast({"type": "you", "text": refined_full or wake_txt})
            await self.handle_user_text(eff_cmd, speak_audio=True, target_ws=ws, voice_gen=gen)
            return

        # 4. Awake Mode (inside 10-second active conversation window)
        self._voice_gen += 1
        gen = self._voice_gen
        await self.handle_brain_cancel("default")
        if self.voiceprint.is_enrolled and len(pcm) >= int(sample_rate * 2 * 0.85):
            ok_spk, sim = await asyncio.to_thread(self.voiceprint.verify, pcm, sample_rate, relax=0.06)
            if not ok_spk:
                await ws.send_text(json.dumps({"type": "not_you", "score": sim}, ensure_ascii=False))
                await self.broadcast({"type": "state", "state": "idle"})
                return

        await self.broadcast({"type": "state", "state": "thinking"})
        try:
            transcript = (await asyncio.to_thread(self._transcribe_audio, pcm, sample_rate)).strip()
        except Exception as exc:
            await ws.send_text(json.dumps({"type": "jarvis", "text": f"语音识别异常：{type(exc).__name__}"}, ensure_ascii=False))
            await self.broadcast({"type": "state", "state": "idle"})
            return

        if gen != self._voice_gen:
            return
        is_cont = bool(msg.get("continuous"))
        if not transcript or (is_cont and _is_continuous_noise(transcript)):
            if not is_cont:
                await ws.send_text(json.dumps({"type": "jarvis", "text": "没听清，可以再说一遍吗？"}, ensure_ascii=False))
            await self.broadcast({"type": "state", "state": "idle"})
            return

        await self.broadcast({"type": "you", "text": transcript})
        woke_inline, stripped_cmd = split_wake(transcript)
        if woke_inline:
            clean_in = re.sub(r"[\s\W_]+", "", stripped_cmd, flags=re.UNICODE)
            if not clean_in or clean_in in {"在吗", "在不在", "你好", "您好", "嗨"}:
                await self._emit_reply_and_optional_tts(
                    "我在，请讲。", speak_audio=True, target_ws=ws, voice_gen=gen
                )
                return
            transcript = stripped_cmd
        await self.handle_user_text(transcript, speak_audio=True, target_ws=ws, voice_gen=gen)

    async def _handle_provisional_barge(
        self, ws: HudClient, pcm: bytes, sample_rate: int, msg: dict[str, Any]
    ) -> None:
        """Noise-resilient barge-in verification: `_voice_gen` / brain cancel happen ONLY after all checks pass."""
        barge_mode = str(msg.get("barge_mode") or "smart").strip().lower()

        async def _reject(reason: str, heard: str = "") -> None:
            payload: dict[str, Any] = {"type": "barge_verdict", "accepted": False, "reason": reason}
            if heard:
                payload["heard"] = heard
            await ws.send_text(json.dumps(payload, ensure_ascii=False))

        # Check 1 — owner voiceprint: a stranger's voice must never interrupt the owner's turn.
        if self.voiceprint.is_enrolled and len(pcm) >= int(sample_rate * 2 * 0.75):
            ok_spk, _sim = await asyncio.to_thread(self.voiceprint.verify, pcm, sample_rate, relax=0.06)
            if not ok_spk:
                await _reject("not_owner")
                return

        # Check 2 — fast SenseVoiceSmall transcription; ASR noise hallucinations & fillers are dropped.
        try:
            transcript = (await asyncio.to_thread(self._transcribe_audio, pcm, sample_rate)).strip()
        except Exception:
            transcript = ""
        if _is_barge_noise_or_filler(transcript):
            await _reject("noise", transcript)
            return

        clean_txt = _barge_clean(transcript)
        woke_in, stripped = split_wake(transcript)

        # Check 3 — strict anti-noise mode demands a wake word or an explicit stop/interrupt cue.
        if barge_mode == "strict" and not woke_in and not _STRICT_BARGE_KEYWORD_RE.search(clean_txt):
            await _reject("need_keyword", transcript)
            return

        # Check 4 — pure stop command (both modes): cancel now, answer locally, zero wasted LLM call.
        clean_cmd = _barge_clean(stripped) if woke_in else ""
        if _STOP_ONLY_RE.fullmatch(clean_txt) or (woke_in and _STOP_ONLY_RE.fullmatch(clean_cmd)):
            self._voice_gen += 1
            await self.handle_brain_cancel("default")
            await ws.send_text(json.dumps(
                {"type": "barge_verdict", "accepted": True, "stop_only": True, "heard": transcript},
                ensure_ascii=False,
            ))
            await self.broadcast({"type": "stop"})
            await self.broadcast({"type": "you", "text": transcript})
            await self.broadcast({"type": "jarvis", "text": "好的，已暂停播报。"})
            await self.broadcast({"type": "state", "state": "idle"})
            return

        # Check 4.5 — System-1 Semantic Referee (AgentJev-0.6B): when no explicit wake/stop keyword
        # was spoken in smart mode, distinguish genuine questions/commands from backchannel ("嗯嗯原来如此")
        # or side-talk to another person in the room.
        if (
            barge_mode == "smart"
            and not woke_in
            and not _STRICT_BARGE_KEYWORD_RE.search(clean_txt)
            and getattr(self, "jev_router", None) is not None
        ):
            verdict = await self.jev_router.decide_barge_in(
                transcript=transcript,
                assistant_speaking=getattr(self, "_active_spoken_text", ""),
            )
            if verdict.used_jev and not verdict.should_interrupt:
                await _reject("backchannel", transcript)
                return

        # Check 5 — real spoken interruption: cancel the old turn (partial context preserved by
        # SlimAgentCore) and dispatch the new one under the SAME fresh generation.
        self._voice_gen += 1
        gen = self._voice_gen
        await self.handle_brain_cancel("default")
        await ws.send_text(json.dumps(
            {"type": "barge_verdict", "accepted": True, "stop_only": False, "heard": transcript},
            ensure_ascii=False,
        ))
        await self.broadcast({"type": "stop"})
        await self.broadcast({"type": "you", "text": transcript})
        eff_cmd = transcript
        if woke_in:
            if not clean_cmd or clean_cmd in {"在吗", "在不在", "你好", "您好", "嗨"}:
                await self._emit_reply_and_optional_tts(
                    "我在，请讲。", speak_audio=True, target_ws=ws, voice_gen=gen
                )
                return
            eff_cmd = stripped
        await self.handle_user_text(eff_cmd, speak_audio=True, target_ws=ws, voice_gen=gen)

    async def handle_brain_answer(self, approval_id: str, allow: bool) -> None:
        apr = (approval_id or "").strip()
        if not apr.startswith("apr_"):
            return
        if self.slim_mode and self.slim_core is not None:
            resolved_tab = self.slim_core.resolve_approval(apr, allow) or "default"
            await self.broadcast({"type": "brain", "kind": "answered", "tab": resolved_tab, "ask": apr, "allow": allow})
            await self.broadcast(await self.fetch_agents_snapshot())
            return
        tab_id = self._pending_approvals.pop(apr, "default")
        action = "approve" if allow else "deny"
        try:
            async with self._client(timeout=15.0) as client:
                await client.post(
                    f"{self.gateway_url}/api/v1/tool-approvals/{apr}:{action}",
                    headers=self._headers(),
                    content=b"{}",
                )
        except Exception:
            pass
        await self.broadcast({"type": "brain", "kind": "answered", "tab": tab_id, "ask": apr, "allow": allow})
        await self.broadcast(await self.fetch_agents_snapshot())

    async def handle_brain_cancel(self, tab_id: str) -> None:
        tab = self._tab(tab_id)
        if self.slim_mode and self.slim_core is not None:
            self.slim_core.request_cancel(tab.tab_id)
            return
        if not tab.active_run_id:
            return
        try:
            async with self._client(timeout=10.0) as client:
                await client.post(
                    f"{self.gateway_url}/api/v1/runs/{tab.active_run_id}/cancel",
                    headers=self._headers(),
                    json={"reason": "用户在全息大脑窗点击停止"},
                )
        except Exception:
            pass

    async def handle_brain_abilities(self, ws: HudClient | None = None) -> None:
        installed: list[dict[str, Any]] = []
        trial: list[dict[str, Any]] = []
        if self.slim_mode and self.slim_core is not None:
            installed = [
                {"folder": "vm_shell", "name": "VM202 分级系统运维 [内置已启用]", "description": "只读巡检免批秒回，写操作/重启服务支持在线一键审批", "changed": "slim"},
                {"folder": "agent_browser", "name": "Rust agent-browser 极速浏览器 [内置已启用]", "description": "基于 Chromium CDP + @e1 无障碍树动态网页交互、填表、点击与截图（闲置自动回收内存）", "changed": "0.45.0"},
                {"folder": "slim_memory", "name": "SQLite FTS5 全文记忆库 [内置已启用]", "description": f"零常驻内存长期记忆检索（已存 {self.slim_core.store.memory_count()} 条）", "changed": "fts5"},
            ]
        else:
            try:
                async with self._client(timeout=5.0) as client:
                    r = await client.get(f"{self.gateway_url}/api/v1/skills", headers=self._headers())
                    if r.status_code == 200:
                        body = r.json()
                        items = body.get("skills") or body.get("items") or (body if isinstance(body, list) else [])
                        for sk in items:
                            if not isinstance(sk, dict):
                                continue
                            name = str(sk.get("name") or sk.get("id") or "")
                            desc = str(sk.get("description") or "本地已安装技能")
                            enabled = bool(sk.get("enabled"))
                            entry = {
                                "folder": name,
                                "name": f"{name} {'[已启用]' if enabled else '[已停用]'}",
                                "description": desc,
                                "changed": str(sk.get("version") or ""),
                            }
                            if sk.get("needs_confirmation") or not sk.get("confirmed", True):
                                trial.append(entry)
                            else:
                                installed.append(entry)
            except Exception:
                pass
        payload = {"type": "brain", "kind": "abilities", "ideas": [], "trial": trial, "learning": [], "installed": installed}
        if ws is not None:
            await ws.send_text(json.dumps(payload, ensure_ascii=False))
        else:
            await self.broadcast(payload)

    async def handle_skill_action(self, ws: HudClient, name: str, confirm_first: bool = False) -> None:
        skill_path = "/".join(urllib.parse.quote(seg, safe="") for seg in (name or "").split("/") if seg)
        if not skill_path:
            return
        try:
            async with self._client(timeout=8.0) as client:
                if confirm_first:
                    await client.post(f"{self.gateway_url}/api/v1/skills/{skill_path}/confirm", headers=self._headers(), content=b"{}")
                await client.post(f"{self.gateway_url}/api/v1/skills/{skill_path}/toggle", headers=self._headers(), json={})
                await self.broadcast({"type": "brain", "kind": "installed", "ok": True})
        except Exception as exc:
            await ws.send_text(json.dumps({"type": "brain", "kind": "installed", "ok": False, "error": str(exc)}, ensure_ascii=False))
        await self.handle_brain_abilities()

    async def _fallback_legacy_chat(self, client: httpx.AsyncClient, prompt: str, session_id: str) -> str:
        deltas: list[str] = []
        async with client.stream(
            "POST",
            f"{self.gateway_url}/api/chat",
            headers=self._headers(),
            json={"message": prompt, "session_id": session_id},
        ) as resp:
            if resp.status_code != 200:
                return f"网关返回 HTTP {resp.status_code}"
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if not raw:
                    continue
                try:
                    ev = json.loads(raw)
                except Exception:
                    continue
                if ev.get("type") == "delta" and ev.get("text"):
                    deltas.append(str(ev["text"]))
        return "".join(deltas).strip() or "我在。"

    async def handle_llm_test(self, ws: HudClient, msg: dict[str, Any]) -> None:
        payload: dict[str, Any] = {
            "base_url": str(msg.get("base_url") or "").strip(),
            "api_key": str(msg.get("api_key") or "").strip(),
            "model": str(msg.get("model") or "").strip(),
        }
        if self.slim_mode and self.slim_core is not None:
            try:
                probe = await self.slim_core.probe_provider(payload)
                data = probe.as_dict()
                ok = bool(data.get("ok") or data.get("chat_ok"))
                await ws.send_text(json.dumps({
                    "type": "llm",
                    "kind": "test",
                    "ok": ok,
                    "tools": bool(data.get("tools_ok")),
                    "ms": int(data.get("latency_ms") or 500),
                    "error": str(data.get("error") or ""),
                    "warning": "" if data.get("tools_ok") else "该模型未返回工具调用能力",
                }, ensure_ascii=False))
            except Exception as exc:
                await ws.send_text(json.dumps({
                    "type": "llm", "kind": "test", "ok": False, "error": f"{type(exc).__name__}: {exc}",
                }, ensure_ascii=False))
            return
        try:
            async with self._client(timeout=25.0) as client:
                r = await client.post(
                    f"{self.gateway_url}/api/v1/model/test-connection",
                    headers=self._headers(),
                    json=payload,
                )
                data = r.json()
                ok = bool(data.get("ok") or data.get("chat_ok"))
                await ws.send_text(json.dumps({
                    "type": "llm",
                    "kind": "test",
                    "ok": ok,
                    "tools": bool(data.get("tools_ok")),
                    "ms": int(data.get("latency_ms") or 500),
                    "error": str(data.get("error") or ""),
                    "warning": "" if data.get("tools_ok") else "该模型未返回工具调用能力",
                }, ensure_ascii=False))
        except Exception as exc:
            await ws.send_text(json.dumps({
                "type": "llm", "kind": "test", "ok": False, "error": f"{type(exc).__name__}: {exc}",
            }, ensure_ascii=False))

    def set_listening(self, on: bool) -> None:
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        if on:
            BT_MUTE_FLAG.unlink(missing_ok=True)
        else:
            BT_MUTE_FLAG.write_text("muted\n", encoding="utf-8")

    async def _pump_loop(self) -> None:
        tick = 0
        while self.clients:
            await asyncio.sleep(1.5)
            tick += 1
            st = sysmon.sample()
            if st:
                await self.broadcast({"type": "sys", **st})

            if BT_STATE_FILE.is_file():
                try:
                    bt = json.loads(BT_STATE_FILE.read_text(encoding="utf-8"))
                    ts = float(bt.get("updated_at") or 0.0)
                    if ts > self._last_bt_ts:
                        self._last_bt_ts = ts
                        await self.broadcast({
                            "type": "level",
                            "mic": float(bt.get("mic") or 0.0),
                            "wake": float(bt.get("wake") or 0.0),
                        })
                        heard = str(bt.get("heard") or "")
                        if heard and heard != self._last_bt_heard:
                            self._last_bt_heard = heard
                            await self.broadcast({"type": "heard", "text": heard})
                            if bt.get("woke"):
                                await self.broadcast({"type": "you", "text": heard})
                            else:
                                await self.broadcast({"type": "rejected"})
                        reply = str(bt.get("reply") or "")
                        if reply and reply != self._last_bt_reply:
                            self._last_bt_reply = reply
                            self._active_spoken_text = reply
                            await self.broadcast({"type": "jarvis", "text": reply})
                        bstate = str(bt.get("state") or "idle")
                        if bstate in ("listening", "thinking", "speaking"):
                            await self.broadcast({"type": "state", "state": bstate})
                except Exception:
                    pass

            if tick % 4 == 0:
                await self.broadcast(await self.fetch_agents_snapshot())
            if tick % 10 == 0 and self.slim_mode and self.slim_core is not None:
                await self.slim_core.tools.reap_idle_browser()
            if tick % 20 == 0:
                await self.push_schedule_and_weather()

    async def handle_bt_voice_ws(self, ws: WebSocket) -> None:
        """Direct `/ws/voice-media` endpoint for VM202 `bt_wake_loop.py` (replaces standalone :8120)."""
        await ws.accept()
        gen = 1
        await ws.send_text(json.dumps({"type": "hello", "generation": gen}))
        try:
            while True:
                raw = await ws.receive_text()
                msg = json.loads(raw)
                kind = msg.get("type")
                if kind == "ping":
                    await ws.send_text(json.dumps({"type": "pong"}))
                    continue
                if kind == "turn_interrupt":
                    gen += 1
                    self._voice_gen += 1
                    await self.handle_brain_cancel("default")
                    await ws.send_text(json.dumps({"type": "turn_interrupt", "interrupted": True, "generation": gen}))
                    continue
                if kind != "utterance_turn":
                    continue

                await ws.send_text(json.dumps({"type": "state", "state": "thinking"}))
                text = str(msg.get("text") or "").strip()
                if not text and msg.get("audio_b64"):
                    pcm = base64.b64decode(str(msg["audio_b64"]))
                    sr = int(msg.get("sample_rate") or 16000)
                    text = (await asyncio.to_thread(self._transcribe_audio, pcm, sr)).strip()
                    await ws.send_text(json.dumps({"type": "stt", "text": text}, ensure_ascii=False))
                if not text:
                    await ws.send_text(json.dumps({"type": "turn_result", "interrupted": False, "generation": gen}))
                    await ws.send_text(json.dumps({"type": "state", "state": "idle", "generation": gen}))
                    continue

                await self.broadcast({"type": "you", "text": text})
                reply = await self.handle_user_text(text, speak_audio=False)
                await ws.send_text(json.dumps({"type": "reply", "text": reply}, ensure_ascii=False))
                audio_bytes, _mime = await asyncio.to_thread(self._synthesize_speech, reply)
                if audio_bytes:
                    await ws.send_text(json.dumps({
                        "type": "audio",
                        "data_b64": base64.b64encode(audio_bytes).decode("ascii"),
                    }))
                await ws.send_text(json.dumps({"type": "turn_result", "interrupted": False, "generation": gen}))
                await ws.send_text(json.dumps({"type": "state", "state": "idle", "generation": gen}))
        except WebSocketDisconnect:
            pass
        except Exception:
            pass

    async def send_initial_state(self, client: HudClient) -> None:
        """Initial handshake shared verbatim by WebSocket and SSE fallback clients."""
        default_tab = self._tab("default")
        await client.send_text(json.dumps({"type": "listen", "on": not BT_MUTE_FLAG.exists()}, ensure_ascii=False))
        await client.send_text(json.dumps({"type": "voiceprint_status", **self.voiceprint.status_dict()}, ensure_ascii=False))
        if self.slim_mode and self.slim_core is not None:
            hist_items = self.slim_core.store.recent_subtitle_items(default_tab.session_id, limit=40)
            if hist_items:
                await client.send_text(json.dumps({"type": "history", "items": hist_items}, ensure_ascii=False))
            mem_snap = await asyncio.to_thread(self.slim_core.store.hub.hub_snapshot)
            mem_snap["recent_memories"] = self.slim_core.store.search_memory("", limit=10)
            await client.send_text(json.dumps({"type": "memory_hub", "status": mem_snap}, ensure_ascii=False))
        await client.send_text(json.dumps({
            "type": "brain", "kind": "status", "tab": "default",
            "state": "working" if default_tab.active_run_id else "idle", "effort": default_tab.effort,
        }, ensure_ascii=False))
        st = sysmon.sample()
        if st:
            await client.send_text(json.dumps({"type": "sys", **st}, ensure_ascii=False))
        await client.send_text(json.dumps(await self.fetch_llm_status(), ensure_ascii=False))
        await client.send_text(json.dumps(await self.fetch_agents_snapshot(), ensure_ascii=False))
        # Push real schedule immediately; weather fetched asynchronously so connect stays snappy
        sched_msg = await schedule_weather.build_merged_schedule_msg(
            self.schedule_store, "" if self.slim_mode else self.scheduler_url
        )
        await client.send_text(json.dumps(sched_msg, ensure_ascii=False))
        asyncio.create_task(self.push_schedule_and_weather(client))

        if self._pump_task is None or self._pump_task.done():
            self._pump_task = asyncio.create_task(self._pump_loop())

    async def handle_client_message(self, client: HudClient, msg: dict[str, Any]) -> None:
        """One inbound HUD message, dispatched identically for WebSocket and SSE clients."""
        loop = asyncio.get_running_loop()
        self._ensure_dream_watchdog()
        mtype = str(msg.get("type") or "")
        if mtype in ("text", "voice_audio", "brain_prompt", "voice_barge_in"):
            self._touch_user_activity()
        if mtype == "text":
            self._voice_gen += 1
            gen = self._voice_gen
            await self.handle_brain_cancel("default")
            asyncio.create_task(
                self.handle_user_text(
                    str(msg.get("text") or ""),
                    speak_audio=bool(msg.get("tts")),
                    target_ws=client,
                    voice_gen=gen,
                )
            )
        elif mtype == "voice_audio":
            asyncio.create_task(self.handle_voice_audio(client, msg))
        elif mtype == "host_mic_toggle":
            if bool(msg.get("enable")):
                asyncio.create_task(self.start_host_mic_for_client(client))
            else:
                asyncio.create_task(self.stop_host_mic_for_client(client))
        elif mtype == "voice_barge_in":
            self._voice_gen += 1
            await self.handle_brain_cancel("default")
            await self.broadcast({"type": "stop"})
            await self.broadcast({"type": "state", "state": "idle"})
        elif mtype == "brain_prompt":
            tab_id = str(msg.get("tab") or "default")
            want_tts = bool(msg.get("tts"))
            gen = None
            if want_tts:
                self._voice_gen += 1
                gen = self._voice_gen
            asyncio.create_task(
                self.execute_brain_run(
                    tab_id,
                    str(msg.get("text") or ""),
                    from_hud_bar=False,
                    speak_audio=want_tts,
                    target_ws=client,
                    voice_gen=gen,
                )
            )
        elif mtype == "brain_new":
            tab_id = str(msg.get("tab") or "default")
            await self.handle_brain_cancel(tab_id)
            new_sid = (
                self.slim_core.store.rotate_active_session(tab_id)
                if (self.slim_mode and self.slim_core is not None)
                else f"ses_{uuid.uuid4()}"
            )
            self.tabs[tab_id] = BrainTabState(tab_id=tab_id, session_id=new_sid)
            await client.send_text(json.dumps({"type": "brain", "kind": "status", "tab": tab_id, "state": "idle", "fresh": True}, ensure_ascii=False))
        elif mtype == "brain_close":
            tab_id = str(msg.get("tab") or "")
            if tab_id and tab_id != "default":
                await self.handle_brain_cancel(tab_id)
                self.tabs.pop(tab_id, None)
        elif mtype == "brain_effort":
            tab = self._tab(str(msg.get("tab") or "default"))
            lvl = str(msg.get("level") or "high")
            if lvl in ("low", "high", "max"):
                tab.effort = lvl
            await client.send_text(json.dumps({"type": "brain", "kind": "effort", "tab": tab.tab_id, "level": tab.effort, "ok": True}, ensure_ascii=False))
        elif mtype == "brain_usage":
            tab = self._tab(str(msg.get("tab") or "default"))
            await client.send_text(json.dumps(tab.usage_msg(), ensure_ascii=False))
            await client.send_text(json.dumps({
                "type": "brain", "kind": "status", "tab": tab.tab_id,
                "state": "working" if tab.active_run_id else "idle", "effort": tab.effort,
            }, ensure_ascii=False))
        elif mtype == "brain_answer":
            asyncio.create_task(self.handle_brain_answer(str(msg.get("ask") or ""), bool(msg.get("allow"))))
        elif mtype == "brain_cancel":
            asyncio.create_task(self.handle_brain_cancel(str(msg.get("tab") or "default")))
        elif mtype == "brain_abilities":
            asyncio.create_task(self.handle_brain_abilities(client))
        elif mtype == "brain_install":
            asyncio.create_task(self.handle_skill_action(client, str(msg.get("name") or ""), confirm_first=True))
        elif mtype == "brain_manage":
            asyncio.create_task(self.handle_skill_action(client, str(msg.get("name") or ""), confirm_first=False))
        elif mtype == "holo_list":
            items = await loop.run_in_executor(None, hologram.catalog)
            await client.send_text(json.dumps({"type": "holo_list", "items": items}, ensure_ascii=False))
        elif mtype == "holo_show":
            stem = str(msg.get("file") or "")
            res = await loop.run_in_executor(
                None,
                hologram.show_by_stem,
                stem,
                lambda m: self.broadcast_sync(m, loop),
            )
            if isinstance(res, dict) and res.get("locked"):
                await client.send_text(json.dumps(
                    {"type": "holo_locked", "file": stem, "title": res.get("title", "")},
                    ensure_ascii=False))
        elif mtype == "listen":
            on = bool(msg.get("on"))
            self.set_listening(on)
            await self.broadcast({"type": "listen", "on": on})
        elif mtype == "llm_status":
            await client.send_text(json.dumps(await self.fetch_llm_status(), ensure_ascii=False))
        elif mtype == "llm_test":
            asyncio.create_task(self.handle_llm_test(client, msg))
        elif mtype == "memory_dream_now" and self.slim_mode and self.slim_core is not None:
            asyncio.create_task(self.trigger_memory_dream(manual=True, target_ws=client))
        elif mtype == "memory_hub_status" and self.slim_mode and self.slim_core is not None:
            rescan = bool(msg.get("rescan"))
            snap = await asyncio.to_thread(self.slim_core.store.hub.hub_snapshot, rescan=rescan)
            snap["recent_memories"] = self.slim_core.store.search_memory("", limit=10)
            await client.send_text(json.dumps({"type": "memory_hub", "status": snap}, ensure_ascii=False))
        elif mtype == "voiceprint_start":
            asyncio.create_task(self.start_voiceprint_enrollment(speak_intro=bool(msg.get("tts")), target_ws=client))
        elif mtype == "voiceprint_cancel":
            self._enrolling = False
            self.voiceprint.cancel_enrollment()
            await self.broadcast({"type": "enroll", "cancelled": True})
        elif mtype == "voiceprint_clear":
            self._enrolling = False
            st = self.voiceprint.clear()
            await self.broadcast({"type": "voiceprint_status", **st})
        elif mtype == "memory_hub_consent" and self.slim_mode and self.slim_core is not None:
            raw_ids = msg.get("source_ids") or ([msg["source_id"]] if msg.get("source_id") else [])
            sids = [str(x) for x in raw_ids if x]
            allow = bool(msg.get("allow"))
            res = await asyncio.to_thread(self.slim_core.store.hub.set_bulk_consent, sids, allow)
            await self.broadcast({"type": "memory_hub", "status": res["status"]})
        elif mtype == "wechat_qr_confirm":
            if bool(msg.get("confirm")):
                self._voice_gen += 1
                asyncio.create_task(self.start_wechat_qr_takeover(speak_audio=True, target_ws=client, voice_gen=self._voice_gen))
            else:
                asyncio.create_task(self.cancel_wechat_qr_takeover(speak_ack=False, target_ws=client))
        elif mtype == "wechat_qr_refresh":
            async def _push_fresh() -> None:
                from services.hud import wechat_driver
                b_png, sc = await asyncio.to_thread(wechat_driver.capture_linux_wechat_qr_state, force_refresh=True)
                if b_png:
                    await self.broadcast({
                        "type": "hud_wechat_qr",
                        "stage": "qr",
                        "qr_data_url": "data:image/png;base64," + base64.b64encode(b_png).decode("ascii"),
                        "scanned": sc,
                    })
            asyncio.create_task(_push_fresh())
        elif mtype == "browser_interact":
            # Live iPhone 13 Pro Max HUD browser window: taps / wheel / URL bar / nav.
            # Spawned as a task so the dispatch loop never stalls on headless Chromium.
            asyncio.create_task(self._handle_browser_interact(msg))
        elif mtype == "interrupt":
            self._voice_gen += 1
            await self.handle_brain_cancel("default")
            await self.broadcast({"type": "stop"})
            await self.broadcast({"type": "state", "state": "idle"})

    async def handle_ws(self, ws: WebSocket) -> None:
        await ws.accept()
        self.clients.add(ws)
        try:
            await self.send_initial_state(ws)
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                await self.handle_client_message(ws, msg)
        except WebSocketDisconnect:
            pass
        finally:
            self.clients.discard(ws)
            await self.stop_host_mic_for_client(ws)
