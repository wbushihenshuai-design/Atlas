"""Pluggable AgentJev-0.6B System-1 Local Decision Router & Barge-In Semantic Referee.

Talks to a local loopback `jev_service.server` (`http://127.0.0.1:8149` by default) which
evaluates Qwen3-0.6B + permutation-equivariant decision heads in a single forward pass with
zero output-token decoding.

Fail-open design:
- If `AgentJev` is not installed or offline on an open-source user's machine, a fast
  circuit-breaker (15s backoff after connection failure) skips network waits in <1ms and
  falls back cleanly to Atlas's built-in deterministic heuristics.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any

DEFAULT_JEV_URL = "http://127.0.0.1:8149"

# Guardrail: never strip tools to `[]` if the user explicitly mentions an action/tool domain
_EXPLICIT_TOOL_HINT_RE = re.compile(
    r"(微信|发.{0,6}(?:消息|信息|微信|信|话|条|个)|给.{1,12}(?:发|说|讲|带话|带句话|留言)|"
    r"告诉|转告|转达|回(?:条|个|句|复|消息|信息|信)|打.{0,6}(?:电话|语音|视频)|拨打|语音通话|视频通话|"
    r"加好友|加微信|联系人|通讯录|会话|聊天记录|新消息|最近消息|朋友圈|"
    r"搜索|搜一下|查一下|上网|网页|打开|浏览器|天气|新闻|股价|汇率|"
    r"音乐|放歌|听歌|唱歌|来首歌|播放|暂停|继续播|停止播|切歌|下一首|换一首|音量|钢琴|古典|爵士|轻音乐|纯音乐|"
    r"记忆|记住|备忘|声音|音色|换个男声|换个女声|声纹|文件|目录|命令|终端|运行|脚本|桌面|截图|全息|打印)",
    re.IGNORECASE,
)

_DEEP_HINT_RE = re.compile(
    r"(架构|算法|分布式|并发|源码|重构|排障|调试|证明|推导|完整代码|单元测试|深度调研|设计方案)",
    re.IGNORECASE,
)

# Tool-name allowlist for `web_search` gear so irrelevant desktop/wechat tools don't clutter context
_WEB_GEAR_TOOLS = frozenset({
    "browser",
    "browser_control",
    "browser_interact",
    "web_search",
    "fetch_url",
    "http_fetch",
    "music_player",
    "wechat_ops",
    "memory_search",
    "memory_save",
    "hud_ui",
    "voice_settings",
})


@dataclass(frozen=True)
class TurnRouteDecision:
    gear: str  # "casual_chat" | "web_search" | "local_action" | "deep_reasoning" | "fallback"
    probability: float
    margin: float
    complexity_level: int  # 0..3
    wall_ms: float
    used_jev: bool


@dataclass(frozen=True)
class BargeRefereeDecision:
    should_interrupt: bool
    prob_interrupt: float
    wall_ms: float
    used_jev: bool


class AgentJevRouter:
    """Async fail-open client for local AgentJev-0.6B (`/api/evaluate`)."""

    def __init__(self, endpoint: str | None = None, timeout: float = 1.45) -> None:
        raw = (endpoint if endpoint is not None else os.environ.get("ATLAS_JEV_URL", DEFAULT_JEV_URL)).strip()
        self.enabled = os.environ.get("ATLAS_JEV_ENABLED", "1").strip().lower() not in ("0", "false", "off", "no")
        self.endpoint = raw.rstrip("/")
        self.eval_url = f"{self.endpoint}/api/evaluate"
        self.info_url = f"{self.endpoint}/api/info"
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._offline_until: float = 0.0
        self.last_route: TurnRouteDecision | None = None

    def is_tripped(self) -> bool:
        return (not self.enabled) or (not self.endpoint) or (time.monotonic() < self._offline_until)

    def _post_sync(self, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        req = urllib.request.Request(
            self.eval_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with self._opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    async def probe_status(self) -> dict[str, Any]:
        """Return health & model info for diagnostics/HUD status."""
        if not self.enabled or not self.endpoint:
            return {"enabled": False, "online": False}

        def _get() -> dict[str, Any]:
            req = urllib.request.Request(self.info_url)
            with self._opener.open(req, timeout=0.6) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            info = await asyncio.to_thread(_get)
            self._offline_until = 0.0
            return {"enabled": True, "online": True, "endpoint": self.endpoint, **info}
        except Exception as exc:
            return {"enabled": True, "online": False, "endpoint": self.endpoint, "error": str(exc)}

    async def decide_barge_in(
        self,
        *,
        transcript: str,
        assistant_speaking: str = "",
    ) -> BargeRefereeDecision:
        """Semantic referee for voice barge-in (tuned to ~65 trie tokens -> ~490ms on Intel N95 CPU):
        distinguishes genuine questions/commands from polite backchannel ('嗯嗯', '好的明白', '原来如此')."""
        if self.is_tripped():
            return BargeRefereeDecision(True, 1.0, 0.0, False)

        state = {
            "speaking": (assistant_speaking or "")[-140:],
            "heard": transcript[:140],
        }
        questions = [
            {
                "id": "barge",
                "type": "choice",
                "question": "What is the user doing while the assistant is speaking?",
                "options": {
                    "interrupt": "Asking a new question or giving a new command.",
                    "backchannel": "Brief listening acknowledgment like uh-huh, ok, I see.",
                },
            }
        ]
        t0 = time.perf_counter()
        try:
            data = await asyncio.to_thread(self._post_sync, {"state": state, "questions": questions}, min(self.timeout, 1.15))
            wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            ans = data["results"][0]["answers"][0]
            dist = ans.get("distribution") or {}
            p_int = float(dist.get("interrupt", 0.5))
            p_back = float(dist.get("backchannel", 1.0 - p_int))
            should_int = not (p_back >= 0.68)
            return BargeRefereeDecision(should_int, round(p_int, 4), wall_ms, True)
        except Exception:
            self._offline_until = time.monotonic() + 15.0
            return BargeRefereeDecision(True, 1.0, 0.0, False)

    async def route_turn(
        self,
        *,
        prompt: str,
        recent_turns: list[dict[str, Any]] | None = None,
        channel: str = "hud",
    ) -> TurnRouteDecision:
        """Single-pass 4-gear System-1 routing (~80 trie tokens -> ~650ms on Intel N95 CPU, 0 decoded tokens)."""
        if self.is_tripped():
            return TurnRouteDecision("fallback", 0.0, 0.0, 1, 0.0, False)

        ctx_tail = ""
        for msg in (recent_turns or [])[-1:]:
            if isinstance(msg.get("content"), str):
                ctx_tail = msg["content"][:100]

        state: Any = prompt[:360] if not ctx_tail else {"prev": ctx_tail, "request": prompt[:360]}
        questions = [
            {
                "id": "gear",
                "type": "choice",
                "question": "Which execution route best matches the user's request?",
                "options": {
                    "casual_chat": "Greeting, small talk, or general Q&A needing no external tools.",
                    "web_search": "Live internet search, current news/weather/stocks, or browsing URLs.",
                    "local_action": "Operating local tools: WeChat messages, saving memory, voice switch, or local files.",
                    "deep_reasoning": "Complex multi-step coding, architecture design, or deep debugging.",
                },
            }
        ]
        t0 = time.perf_counter()
        try:
            data = await asyncio.to_thread(self._post_sync, {"state": state, "questions": questions}, self.timeout)
            wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            gear_ans = data["results"][0]["answers"][0]
            dist: dict[str, float] = gear_ans.get("distribution") or {}
            ranked = sorted(dist.items(), key=lambda kv: kv[1], reverse=True)
            top_gear, top_prob = ranked[0] if ranked else ("fallback", 0.0)
            second_prob = ranked[1][1] if len(ranked) > 1 else 0.0
            margin = round(float(top_prob - second_prob), 4)

            if top_gear == "casual_chat":
                if _EXPLICIT_TOOL_HINT_RE.search(prompt):
                    top_gear = "local_action"
                elif ctx_tail and any(k in ctx_tail for k in ("微信", "消息", "会话", "通话", "音乐")) and len(prompt.strip()) >= 5:
                    top_gear = "local_action"
            level = 3 if (top_gear == "deep_reasoning" or _DEEP_HINT_RE.search(prompt)) else (0 if top_gear == "casual_chat" else 1)

            decision = TurnRouteDecision(
                gear=top_gear,
                probability=round(float(top_prob), 4),
                margin=margin,
                complexity_level=level,
                wall_ms=wall_ms,
                used_jev=True,
            )
            self.last_route = decision
            return decision
        except Exception:
            self._offline_until = time.monotonic() + 15.0
            return TurnRouteDecision("fallback", 0.0, 0.0, 1, 0.0, False)

    @staticmethod
    def select_tools(all_tools: list[dict[str, Any]], decision: TurnRouteDecision) -> list[dict[str, Any]]:
        """Prune tool schemas according to System-1 route to save tokens and sharpen accuracy."""
        if not decision.used_jev or decision.gear == "fallback":
            return all_tools
        if decision.gear == "casual_chat" and decision.probability >= 0.44 and decision.margin >= 0.12:
            return []
        if decision.gear == "web_search" and decision.probability >= 0.50:
            filtered = [
                t for t in all_tools
                if (t.get("function", {}).get("name") or t.get("name") or "") in _WEB_GEAR_TOOLS
            ]
            return filtered or all_tools
        return all_tools
