"""Tests for AgentJev-0.6B System-1 Local Decision Router & Barge-In Semantic Referee."""
from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any

import pytest

from services.hud.jev_router import AgentJevRouter


class _MockJevServer:
    def __init__(self) -> None:
        self.next_barge_true = 0.15
        self.next_gear_dist = {
            "casual_chat": 0.78,
            "web_search": 0.10,
            "local_action": 0.08,
            "deep_reasoning": 0.04,
        }
        self.next_level = 0
        self.requests: list[dict[str, Any]] = []

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                body = json.dumps({"status": "ready", "model": "AgentJev-0.6B"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(n).decode())
                outer.requests.append(payload)
                answers = []
                for q in payload["questions"]:
                    if q["id"] == "barge":
                        pt = outer.next_barge_true
                        answers.append({
                            "id": q["id"],
                            "value": "interrupt" if pt >= 0.5 else "backchannel",
                            "distribution": {"interrupt": pt, "backchannel": round(1.0 - pt, 4)},
                        })
                    elif q["type"] == "choice":
                        best = max(outer.next_gear_dist.items(), key=lambda kv: kv[1])[0]
                        answers.append({
                            "id": q["id"],
                            "value": best,
                            "distribution": outer.next_gear_dist,
                        })
                    elif q["type"] == "score":
                        answers.append({
                            "id": q["id"],
                            "level": outer.next_level,
                            "score": float(outer.next_level),
                            "distribution": [1.0 if i == outer.next_level else 0.0 for i in range(len(q["levels"]))],
                        })
                resp = json.dumps({"results": [{"id": "0", "answers": answers}], "usage": {"wall_ms": 12.3}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def test_jev_router_barge_referee_and_four_gears():
    srv = _MockJevServer()
    try:
        router = AgentJevRouter(endpoint=f"http://127.0.0.1:{srv.port}")

        # 1. Backchannel ("嗯嗯原来如此") -> should_interrupt=False so soft-paused TTS resumes!
        srv.next_barge_true = 0.18
        v_ack = asyncio.run(router.decide_barge_in(transcript="嗯嗯原来是这样", assistant_speaking="量子纠缠是指两个粒子..."))
        assert v_ack.used_jev is True
        assert v_ack.should_interrupt is False

        # 2. Real follow-up question -> should_interrupt=True
        srv.next_barge_true = 0.88
        v_int = asyncio.run(router.decide_barge_in(transcript="那明天北京会下雨吗", assistant_speaking="今天天气晴朗..."))
        assert v_int.used_jev is True
        assert v_int.should_interrupt is True

        # 3. Casual chat -> prunes heavy tool schemas to []
        tools = [
            {"type": "function", "function": {"name": "browser"}},
            {"type": "function", "function": {"name": "wechat_send"}},
            {"type": "function", "function": {"name": "run_shell"}},
        ]
        r_chat = asyncio.run(router.route_turn(prompt="晚上好呀，今天心情不错"))
        assert r_chat.gear == "casual_chat"
        assert router.select_tools(tools, r_chat) == []

        # 4. Explicit tool keyword guardrail: even if model says casual_chat, "发消息/微信" keeps tools!
        r_guard = asyncio.run(router.route_turn(prompt="帮我给妈妈发微信问候一下"))
        assert r_guard.gear == "local_action"
        assert len(router.select_tools(tools, r_guard)) == 3

        # 5. Web search gear -> narrows toolset to web/browser tools
        srv.next_gear_dist = {"casual_chat": 0.05, "web_search": 0.76, "local_action": 0.12, "deep_reasoning": 0.07}
        r_web = asyncio.run(router.route_turn(prompt="查一下最新 SpaceX 星舰发射进展"))
        assert r_web.gear == "web_search"
        pruned = router.select_tools(tools, r_web)
        assert [t["function"]["name"] for t in pruned] == ["browser"]
    finally:
        srv.close()


def test_jev_router_fails_open_instantly_when_offline():
    router = AgentJevRouter(endpoint="http://127.0.0.1:19", timeout=0.1)
    v = asyncio.run(router.decide_barge_in(transcript="随便说一句"))
    assert v.used_jev is False and v.should_interrupt is True
    # Circuit breaker now tripped: second call takes <2ms without touching socket
    r = asyncio.run(router.route_turn(prompt="你好"))
    assert r.used_jev is False and r.gear == "fallback"


def test_jev_router_preserves_tools_on_colloquial_message_and_tell_commands(monkeypatch):
    from services.hud.slim_plugins import resolve_wechat_recipient_alias
    srv = _MockJevServer()
    try:
        router = AgentJevRouter(endpoint=f"http://127.0.0.1:{srv.port}")
        tools = [{"type": "function", "function": {"name": "wechat_ops"}}]
        for phrase in [
            "给主人发条消息,告诉他说,你已经通了",
            "帮我给老婆发个信息说晚上七点回",
            "转告张三明天开会改到下午三点",
            "给李四打个语音电话",
        ]:
            dec = asyncio.run(router.route_turn(prompt=phrase))
            assert dec.gear == "local_action", phrase
            assert len(router.select_tools(tools, dec)) == 1, phrase

        monkeypatch.setenv("ATLAS_WECHAT_OWNER_ID", "demo_owner_wxid")
        assert resolve_wechat_recipient_alias("主人") == "demo_owner_wxid"
    finally:
        srv.close()
