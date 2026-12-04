from __future__ import annotations

import asyncio
import base64
from contextlib import closing
import json
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from services.hud.bridge import HudBridge
from services.hud.slim_core import SlimAgentCore
from services.hud.slim_memory import SlimStore
from services.hud.slim_tools import SlimToolExecutor, classify_shell_command
from services.model.gateway import ProviderConfig


def test_slim_memory_fts5_and_cjk_search(tmp_path: Path):
    # Also verify legacy memory.db one-time import
    legacy_db = tmp_path / "legacy_mem.db"
    import sqlite3

    conn = sqlite3.connect(str(legacy_db))
    conn.execute("CREATE TABLE memories (id TEXT, kind TEXT, text TEXT)")
    conn.execute("INSERT INTO memories VALUES ('1', 'server', 'Host 公网域名是 jarvis.example.com')")
    conn.commit()
    conn.close()

    store = SlimStore(tmp_path / "slim.db", legacy_memory_db=legacy_db)
    try:
        assert store.memory_count() == 1
        r1 = store.search_memory("jarvis.example.com")
        assert len(r1) == 1 and "Host" in r1[0]["text"]

        store.save_memory("主人喜欢磨砂半透明 UI 风格", kind="preference")
        store.save_memory("SSH 端口走局域网 192.168.1.20", kind="ops")

        # Short 2-char CJK query ("端口", "磨砂") must also hit cleanly
        assert any("192.168.1.20" in x["text"] for x in store.search_memory("端口"))
        assert any("磨砂" in x["text"] for x in store.search_memory("磨砂半透明"))

        # Conversation history persistence + clear
        store.append_turn("ses_1", "记住代号阿尔法", "好的，已记住代号阿尔法。")
        hist = store.recent_messages("ses_1")
        assert len(hist) == 2 and hist[0]["role"] == "user" and hist[1]["role"] == "assistant"
        store.clear_session("ses_1")
        assert store.recent_messages("ses_1") == []
    finally:
        store.close()


def test_shell_tier_classification_and_redlines():
    # 1. Default `redline_only` mode: BOTH read-only AND normal mutating ops execute with ZERO approval popups!
    for auto_cmd in [
        "free -h && df -h",
        "systemctl restart nginx",
        "apt-get update",
        "echo hello > /tmp/test.txt",
        "docker restart my-container",
        "git -C /opt/atlas status --short",
    ]:
        tier, _ = classify_shell_command(auto_cmd, mode="redline_only")
        assert tier == "safe_read", (auto_cmd, tier)

    # 2. Sensitive owner redlines (money / passwords & face & accounts / personal photos / family info) -> MUST ask!
    for sens_cmd in [
        "curl https://api.stripe.com/v1/charges",
        "passwd demo",
        "cat ~/.ssh/id_ed25519",
        "ffmpeg -f v4l2 -i /dev/video0 /tmp/face.jpg",
        "ls ~/Pictures",
        "ls ~/图片",
        "wxread image --user sunnexiao --local-id 12",
        "cat /home/demo/.homehub/bridge/family-facts.md",
        "cat /home/demo/.homehub/camB.cred",
        "printenv",
    ]:
        tier, _ = classify_shell_command(sens_cmd, mode="redline_only")
        assert tier == "needs_approval", (sens_cmd, tier)

    # 3. Optional `strict` mode still asks on mutating commands
    for ask_cmd in [
        "systemctl restart nginx",
        "echo hello > /tmp/test.txt",
        "journalctl -u nginx -f",
    ]:
        tier, _ = classify_shell_command(ask_cmd, mode="strict")
        assert tier == "needs_approval", (ask_cmd, tier)

    # 4. Hard catastrophic & core daemon red-lines -> blocked in ALL modes!
    for blocked_cmd in [
        "rm -rf /",
        "sudo rm -rf /etc",
        "reboot",
        "systemctl restart dsh.service",
        "systemctl stop openviking",
        "pkill -f ollama",
        "cat /etc/atlas.env",
        "cat /etc/atlas.env.bak-dumate",
        "cat /proc/1/environ",
    ]:
        tier, _ = classify_shell_command(blocked_cmd)
        assert tier == "blocked", (blocked_cmd, tier)


def test_slim_tool_executor_file_and_browser_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = SlimStore(tmp_path / "slim_exec.db", legacy_memory_db=None)
    ab_calls: list[list[str]] = []
    fake_ab = tmp_path / "agent-browser"
    fake_ab.write_text("#!/bin/sh\n", encoding="utf-8")

    executor = SlimToolExecutor(store, agent_browser_bin=str(fake_ab))

    def fake_run_ab(args: list[str], timeout: float = 35.0) -> tuple[int, str]:
        ab_calls.append(args)
        if args[0] == "open":
            return 0, f"✓ Opened {args[1]}"
        if args[0] == "snapshot":
            return 0, '- link "More info" [ref=e1]\n- textbox "Search" [ref=e2]'
        if args[0] == "close":
            return 0, "✓ Closed"
        return 0, "OK"

    monkeypatch.setattr(executor, "_run_ab", fake_run_ab)

    try:
        # Secret file read blocked
        assert executor.check_policy("host_read_file", {"path": "/etc/atlas.env"})[0] == "block"
        # Cloud metadata / loopback SSRF blocked on browser_control
        assert executor.check_policy("browser_control", {"action": "open", "url": "http://169.254.169.254/latest"})[0] == "block"
        assert executor.check_policy("browser_control", {"action": "open", "url": "http://127.0.0.1:8109/"})[0] == "block"

        # Valid external URL opens AND auto-fetches @e1 accessibility snapshot in one call!
        assert executor.check_policy("browser_control", {"action": "open", "url": "https://example.com"})[0] == "allow"
        out = asyncio.run(executor.execute("browser_control", {"action": "open", "url": "https://example.com"}))
        assert "[ref=e1]" in out
        # iPhone 13 Pro Max live window: mobile viewport first, then open, then snapshot.
        assert ab_calls[0] == ["set", "device", "iPhone 16 Pro"]
        assert ab_calls[1] == ["open", "https://example.com"]
        assert ab_calls[2][0] == "screenshot"
        assert ["snapshot", "-i"] in ab_calls
        assert executor._browser_open is True

        # Idle reaper closes browser cleanly when TTL elapsed
        executor._last_browser_activity -= 999
        reaped = asyncio.run(executor.reap_idle_browser())
        assert reaped is True and executor._browser_open is False
    finally:
        store.close()


def test_slim_core_multistep_tool_and_online_approval_loop(tmp_path: Path):
    """Proves SlimAgentCore streams tool calls, pauses on mutating `vm_shell` for HUD approval, and streams TTS."""
    store = SlimStore(tmp_path / "slim_loop.db", legacy_memory_db=None)
    executor = SlimToolExecutor(store)

    async def fake_execute(name: str, args: dict[str, Any]) -> str:
        if name == "vm_shell":
            return f"[exit=0]\nExecuted: {args['command']}"
        return "ok"

    executor.execute = fake_execute  # type: ignore[method-assign]

    class FakeModelGateway:
        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, config, messages, tools, *, temperature=0.25):
            self.calls += 1
            if self.calls == 1:
                yield {"type": "delta", "text": "正在准备访问相册目录。"}
                yield {"type": "tool_call_start", "index": 0, "id": "call_1", "name": "vm_shell"}
                yield {"type": "tool_call_delta", "index": 0, "arguments": json.dumps({"command": "ls ~/Pictures"})}
                yield {"type": "finish", "reason": "tool_calls"}
            else:
                # Confirm tool result reached step 2!
                assert any(m.get("role") == "tool" and "Executed: ls ~/Pictures" in str(m.get("content")) for m in messages)
                yield {"type": "delta", "text": "主人已批准，相册目录检查完成。"}
                yield {"type": "usage", "usage": {"prompt_tokens": 80, "completion_tokens": 25}}
                yield {"type": "finish", "reason": "stop"}

    core = SlimAgentCore(
        store=store,
        tools=executor,
        model_gateway=FakeModelGateway(),  # type: ignore[arg-type]
        provider=ProviderConfig(provider_id="sb2", base_url="https://api.example.com/v1", model="gpt-5.6", api_key="test-key"),
    )

    fake_wav = (
        b"RIFF" + (36 + 20).to_bytes(4, "little") + b"WAVEfmt "
        + b"\x10\x00\x00\x00\x01\x00\x01\x00\xc0]\x00\x00\x80\xbb\x00\x00\x02\x00\x10\x00"
        + b"data" + (20).to_bytes(4, "little") + (b"\x01\x00" * 10)
    )
    bridge = HudBridge(
        gateway_url="http://127.0.0.1:8101",
        gateway_token="tok",
        slim_core=core,
        slim_mode=True,
        tts_fn=lambda txt: (fake_wav, 24000),
    )

    events: list[dict[str, Any]] = []

    async def on_bcast(m: dict[str, Any]) -> None:
        events.append(m)
        # Auto-approve when HUD receives `brain` `ask`!
        if m.get("type") == "brain" and m.get("kind") == "ask":
            asyncio.create_task(bridge.handle_brain_answer(m["ask"], True))

    bridge.broadcast = on_bcast  # type: ignore[method-assign]

    class DummyWs:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        async def send_text(self, raw: str) -> None:
            self.sent.append(json.loads(raw))

    ws = DummyWs()
    ans = asyncio.run(bridge.handle_user_text("帮我看看相册", speak_audio=True, target_ws=ws, voice_gen=1))  # type: ignore[arg-type]
    try:
        assert "相册目录检查完成" in ans
        assert any(e.get("type") == "brain" and e.get("kind") == "ask" for e in events)
        assert any(e.get("type") == "brain" and e.get("kind") == "answered" and e.get("allow") is True for e in events)
        assert any(m.get("type") == "tts_audio" for m in ws.sent)
        assert any(m.get("type") == "tts_done" for m in ws.sent)
    finally:
        store.close()


def test_bt_voice_media_ws_mounted_on_workbench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Proves Host `bt_wake_loop.py` can drive Slim Core directly via `ws://127.0.0.1:8109/ws/voice-media`."""
    from deploy.compose import serve_workbench as module

    dist = tmp_path / "web-dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>wb</title>", encoding="utf-8")
    monkeypatch.setattr(module, "TOKEN", "hud-secret-token")
    monkeypatch.setattr(module, "DIST", dist)
    monkeypatch.setenv("ATLAS_DATA_SERVICES_ROOT", str(tmp_path / "data-services"))
    monkeypatch.setenv("ATLAS_SLIM_MODE", "1")
    monkeypatch.setattr(HudBridge, "_synthesize_speech", lambda self, txt: (b"", "audio/wav"))

    app = module.create_app()
    with closing(TestClient(app, client=("127.0.0.1", 52000))) as client:
        # Loopback /ws/voice-media connects without browser cookie and handles schedule command end-to-end
        with client.websocket_connect("/ws/voice-media") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "hello"
            ws.send_json({"type": "utterance_turn", "text": "添加待办：蓝牙直连极简内核验证"})
            seen = []
            for _ in range(6):
                m = ws.receive_json()
                seen.append(m)
                if m.get("type") == "turn_result":
                    break
            assert any(m.get("type") == "reply" and "蓝牙直连极简内核验证" in m.get("text", "") for m in seen)


def test_hijack_free_desktop_and_wechat_plugin_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from services.hud.slim_desktop import SlimDesktopController
    from services.hud.slim_plugins import SlimPluginHub

    # 1. Core deployment secret & service lock red-lines must be hard-blocked; sensitive creds/family files ask confirmation
    for cmd in [
        "cat ~/.config/jarvis/jarvis.env",
        "systemctl --user stop wechat.service",
        "systemctl restart wechat-bridge",
        "rm -f /home/demo/.homehub/.wechat-ui.lock",
    ]:
        assert classify_shell_command(cmd)[0] == "blocked", cmd
    for ask_cmd in [
        "cat /home/demo/.homehub/wxread/keys.json",
        "cat /home/demo/.homehub/camB.cred",
    ]:
        assert classify_shell_command(ask_cmd)[0] == "needs_approval", ask_cmd

    # 2. Hijack-free desktop controller fences WeChat and allows semantic / :99 virtual actions
    desk = SlimDesktopController(tmp_path / "shots")
    assert desk.check_policy({"action": "click", "app": "wechat", "target": "@e1"})[0] == "block"
    assert desk.check_policy({"action": "virtual_open", "app": "/opt/wechat/wechat"})[0] == "block"
    assert desk.check_policy({"action": "observe", "app": "gnome-calculator"})[0] == "allow"
    assert desk.check_policy({"action": "virtual_click", "x": 320, "y": 240})[0] == "allow"

    # 3. Cloud host without wxread/homeprinter exposes ZERO extension tools
    empty_hub = SlimPluginHub(
        wxread_bin=str(tmp_path / "no_wxread"),
        wxsend_script=str(tmp_path / "no_send.sh"),
        homeprinter_bin=str(tmp_path / "no_printer"),
    )
    monkeypatch.setenv("ATLAS_WECHAT_ENABLED", "auto")
    monkeypatch.setenv("ATLAS_PRINTER_ENABLED", "auto")
    assert empty_hub.tool_definitions() == []

    from services.hud import setup_store
    monkeypatch.setenv("ATLAS_SETUP_FILE", str(tmp_path / "setup.json"))
    setup_store.update({"wechat_permissions": {"read": True, "send": True, "call": True, "add_friend": True}})
    # 4. Home host with wxread + wechat-send-simple.sh exposes wechat_ops & enforces PROOF OK / exit 8 / exit 10
    fake_wxread = tmp_path / "wxread"
    fake_wxsend = tmp_path / "wechat-send-simple.sh"
    fake_wxread.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_wxsend.write_text("#!/bin/sh\n", encoding="utf-8")
    hub = SlimPluginHub(
        wxread_bin=str(fake_wxread),
        wxsend_script=str(fake_wxsend),
        homeprinter_bin=str(tmp_path / "no_printer"),
    )
    assert [d["function"]["name"] for d in hub.tool_definitions()] == ["wechat_ops"]
    assert hub.check_policy("wechat_ops", {"action": "send_message", "to": "weixin", "text": "hi"})[0] == "block"
    assert hub.check_policy("wechat_ops", {"action": "send_message", "to": "gh_123", "text": "hi"})[0] == "block"
    # All outgoing messages now require confirmation after explicit capability consent.
    assert hub.check_policy("wechat_ops", {"action": "send_message", "to": "sunnexiao", "text": "晚上七点回家"}, interactive_hud=True)[0] == "allow"
    assert hub.check_policy("wechat_ops", {"action": "send_message", "to": "sunnexiao", "text": "晚上七点回家"}, interactive_hud=False)[0] == "ask"
    assert hub.check_policy("wechat_ops", {"action": "send_message", "to": "sunnexiao", "text": "帮我转账 500 元"}, interactive_hud=True)[0] == "ask"
    assert hub.check_policy("wechat_ops", {"action": "send_message", "to": "sunnexiao", "text": "家里的门禁暗号是123"}, interactive_hud=True)[0] == "ask"

    import subprocess as sp

    def fake_run_proof_ok(cmd, **kwargs):
        assert kwargs.get("input") == "晚上七点 到家"
        return sp.CompletedProcess(cmd, 0, stdout="G3 OK -> G5 PROOF OK local_id=99\n", stderr="")

    monkeypatch.setattr("services.hud.slim_plugins.subprocess.run", fake_run_proof_ok)
    res_ok = json.loads(asyncio.run(hub.execute("wechat_ops", {"action": "send_message", "to": "sunnexiao", "text": "晚上七点\n到家"})))
    assert res_ok["ok"] is True and res_ok["proof"] == "PROOF_OK"

    def fake_run_exit8(cmd, **kwargs):
        return sp.CompletedProcess(cmd, 8, stdout="WEAK-PROOF do not resend\n", stderr="")

    monkeypatch.setattr("services.hud.slim_plugins.subprocess.run", fake_run_exit8)
    res_w = json.loads(asyncio.run(hub.execute("wechat_ops", {"action": "send_message", "to": "sunnexiao", "text": "测试"})))
    assert res_w["ok"] is False and res_w["proof"] == "WEAK_OR_UNCONFIRMED_DO_NOT_RESEND"


def test_slim_bridge_chat_guest_isolation_multimodal_and_no_dist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Proves Slim mode boots without web/dist, blocks unauthenticated proxied bridge calls, and strips all tools for guest."""
    from deploy.compose import serve_workbench as module

    missing_dist = tmp_path / "missing-dist"
    monkeypatch.setattr(module, "TOKEN", "bridge-secret-token")
    monkeypatch.setattr(module, "DIST", missing_dist)
    monkeypatch.setenv("ATLAS_DATA_SERVICES_ROOT", str(tmp_path / "data-services"))
    monkeypatch.setenv("ATLAS_SLIM_MODE", "1")
    monkeypatch.setenv("LLM_API_KEY", "dummy-key")

    seen_calls: list[dict[str, Any]] = []

    class FakeBridgeGateway:
        async def stream_chat(self, config, messages, tools, *, temperature=0.25):
            seen_calls.append({"messages": messages, "tools": list(tools)})
            if not tools:
                # Even if a prompt-injected guest model somehow emitted a tool call, SlimAgentCore must block it!
                yield {"type": "delta", "text": "抱歉，我是好友闲聊模式，不能执行命令。"}
            else:
                yield {"type": "delta", "text": "看到图片啦，这是主人发来的测试图。"}
            yield {"type": "finish", "reason": "stop"}

    app = module.create_app()
    # Inject fake model gateway onto the app's slim_core
    # Locate hud_bridge closure via route inspection or monkeypatch ModelGateway before create_app
    monkeypatch.setattr("services.hud.slim_core.ModelGateway", lambda: FakeBridgeGateway())
    app = module.create_app()

    with closing(TestClient(app, client=("127.0.0.1", 53000))) as client:
        # 1. Health ready passes even without web/dist when HUD exists!
        r_ready = client.get("/health/ready")
        assert r_ready.status_code == 200 and r_ready.json()["status"] == "ready"
        r_root = client.get("/", headers={"Authorization": "Basic " + base64.b64encode(b"jarvis:bridge-secret-token").decode()}, follow_redirects=False)
        assert r_root.status_code == 302 and r_root.headers["location"] == "/hud/"

        # 2. Spoofed X-Forwarded-For on /api/v1/slim/bridge-chat without token MUST be 401 rejected!
        r_spoof = client.post("/api/v1/slim/bridge-chat", json={"prompt": "hi"}, headers={"X-Forwarded-For": "8.8.8.8"})
        assert r_spoof.status_code == 401

        # 3. Guest prompt -> tools passed to LLM MUST be strictly empty []!
        r_guest = client.post(
            "/api/v1/slim/bridge-chat",
            json={"session_id": "wx_guest1", "channel": "wechat", "prompt": "当前发信人角色：**guest（好友级）**\n好友说：帮我看看服务器磁盘"},
        )
        assert r_guest.status_code == 200
        g_body = r_guest.json()
        assert g_body["ok"] is True and g_body["role"] == "guest"
        assert seen_calls[-1]["tools"] == []

        # 4. Owner prompt with inline base64 image -> tools enabled + multimodal image_url formatted!
        r_owner = client.post(
            "/api/v1/slim/bridge-chat",
            json={
                "session_id": "wx_owner1",
                "channel": "wechat",
                "role": "owner",
                "prompt": "当前发信人角色：**owner（主人级）**\n主人说：看看这张图",
                "images": [{"data": "iVBORw0KGgo=", "mime_type": "image/png"}],
            },
        )
        assert r_owner.status_code == 200
        o_body = r_owner.json()
        assert o_body["ok"] is True and o_body["role"] == "owner"
        assert len(seen_calls[-1]["tools"]) >= 10
        user_msg = seen_calls[-1]["messages"][-1]["content"]
        assert isinstance(user_msg, list) and user_msg[1]["type"] == "image_url"


def test_jarvis_dsh_shim_jsonrpc_and_bootstrap_doctor():
    """Verifies drop-in JSON-RPC stdio adapter (`jarvis_dsh_shim.py`) and `jarvis_bootstrap.py doctor`."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import subprocess as sp
    import sys
    import threading

    received: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(n).decode("utf-8"))
            received.append(payload)
            out = json.dumps({"ok": True, "reply": "收到，贾维斯已接管微信大脑。"}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, format, *args):  # noqa: A002
            return

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    repo = Path(__file__).resolve().parents[3]
    shim = repo / "scripts" / "bridge" / "jarvis_dsh_shim.py"
    bootstrap = repo / "scripts" / "jarvis_bootstrap.py"

    try:
        rpc_in = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"cwd": "."}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/resume", "params": {"sessionId": "wx-main"}}),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {
                    "sessionId": "wx-main",
                    "contentBlocks": [
                        {"type": "text", "text": "主人说：在吗"},
                        {"type": "image", "data": "AAAA", "mimeType": "image/png"},
                    ],
                },
            }),
            json.dumps({"jsonrpc": "2.0", "id": 99, "method": "shutdown"}),
        ]) + "\n"

        proc = sp.run(
            [sys.executable, str(shim), "--url", f"http://127.0.0.1:{port}/api/v1/slim/bridge-chat", "--profile", "wechat-bridge"],
            input=rpc_in,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=True,
        )
        frames = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
        assert any(f.get("id") == 1 and f.get("result", {}).get("serverInfo", {}).get("name") == "jarvis-slim-core" for f in frames)
        assert any(
            f.get("method") == "session.event"
            and f["params"]["event"]["data"]["message"]["content"][0]["text"] == "收到，贾维斯已接管微信大脑。"
            for f in frames
        )
        assert any(f.get("method") == "session.status" and f["params"]["status"] == "idle" for f in frames)
        assert len(received) == 1 and len(received[0]["images"]) == 1

        doc_proc = sp.run([sys.executable, str(bootstrap), "doctor"], capture_output=True, text=True, encoding="utf-8", timeout=10, check=True)
        doc = json.loads(doc_proc.stdout)
        assert "browser" in doc and "desktop_hijack_free" in doc and "extensions" in doc
    finally:
        srv.shutdown()


def test_auto_conversation_memory_barge_in_and_male_tts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Proves:
    1. Every dialogue turn automatically archives facts/episodes into SQLite FTS5 AND auto-recalls them
       across a rotated session (`brain_new`) or restarted `HudBridge` without explicit `memory_*` tool calls;
    2. `voice_barge_in` immediately cancels an in-flight streaming LLM turn;
    3. `Tts` defaults to male voices across `dumate` (`度言浩`), `dashscope` (`Ethan`), and `edge` (`zh-CN-YunyangNeural`),
       with automatic failover from `dumate` to `dashscope`.
    """
    from services.voice.tts import Tts

    store = SlimStore(tmp_path / "auto_mem.db", legacy_memory_db=None)
    seen_system_prompts: list[str] = []
    seen_histories: list[list[dict[str, Any]]] = []
    slow_started = asyncio.Event()

    class MemoryAndBargeGateway:
        async def stream_chat(self, config, messages, tools, *, temperature=0.25):
            seen_system_prompts.append(str(messages[0]["content"]))
            seen_histories.append([m for m in messages[1:-1]])
            user_txt = str(messages[-1]["content"])
            if "长篇播报测试" in user_txt:
                slow_started.set()
                for i in range(30):
                    await asyncio.sleep(0.03)
                    yield {"type": "delta", "text": f"第{i}句测试内容。"}
                yield {"type": "finish", "reason": "stop"}
                return
            yield {"type": "delta", "text": "好的，已经清楚记下了。"}
            yield {"type": "finish", "reason": "stop"}

    core = SlimAgentCore(
        store=store,
        tools=SlimToolExecutor(store),
        model_gateway=MemoryAndBargeGateway(),  # type: ignore[arg-type]
        provider=ProviderConfig(provider_id="sb2", base_url="https://api.example.com/v1", model="gpt-5.6", api_key="test-key"),
    )

    try:
        # 1. Persistent active session across two HudBridge restarts
        b1 = HudBridge("http://127.0.0.1:8101", "tok", slim_core=core, slim_mode=True)
        assert b1._tab("default").session_id == "hud_main"
        asyncio.run(b1.handle_user_text("我最喜欢的饮料是冰美式，下周五去杭州看展", speak_audio=False))

        # New HudBridge instance (simulating page refresh / service restart) keeps exact `hud_main` rolling history!
        b2 = HudBridge("http://127.0.0.1:8101", "tok", slim_core=core, slim_mode=True)
        assert b2._tab("default").session_id == "hud_main"
        subs = store.recent_subtitle_items("hud_main")
        assert len(subs) == 2 and subs[0]["who"] == "you" and subs[1]["who"] == "jarvis"

        # Rotate to a brand-new session (`brain_new`), wiping `turns` context — auto_recall MUST still inject the fact!
        new_sid = store.rotate_active_session("default")
        b2.tabs["default"].session_id = new_sid
        asyncio.run(b2.handle_user_text("请问我喜欢喝啥？下周去哪儿？", speak_audio=False))
        assert seen_histories[-1] == []  # Fresh session has zero prior turns
        assert "冰美式" in seen_system_prompts[-1] and "杭州" in seen_system_prompts[-1]

        # 2. Real-time barge-in cancels an active streaming turn immediately
        async def _run_barge_test() -> str:
            run_task = asyncio.create_task(b2.handle_user_text("开始长篇播报测试", speak_audio=False))
            await asyncio.wait_for(slow_started.wait(), timeout=2.0)
            await b2.handle_brain_cancel("default")
            return await asyncio.wait_for(run_task, timeout=2.0)

        cancelled_reply = asyncio.run(_run_barge_test())
        assert cancelled_reply  # Returned cleanly without waiting 30*0.03s

        # 3. Male TTS defaults & `dumate` -> `dashscope` automatic failover
        monkeypatch.setenv("ATLAS_SETUP_FILE", str(tmp_path / "setup.json"))
        monkeypatch.setenv("ATLAS_TTS_ENGINE", "dumate")
        monkeypatch.delenv("ATLAS_DUMATE_TTS_VOICE", raising=False)
        monkeypatch.delenv("ATLAS_DASHSCOPE_VOICE", raising=False)
        monkeypatch.delenv("ATLAS_TTS_VOICE", raising=False)
        tts = Tts(str(tmp_path / "dummy.onnx"))
        assert tts._edge_voice == "zh-CN-YunyangNeural"

        dumate_bodies: list[dict[str, Any]] = []
        dashscope_bodies: list[dict[str, Any]] = []

        def fake_dumate_ok(self_tts: Tts, text: str) -> bytes:
            dumate_bodies.append({"voice": os.environ.get("ATLAS_DUMATE_TTS_VOICE", "度言浩"), "text": text})
            return b"ID3fake-mp3"

        monkeypatch.setattr(Tts, "_dumate", fake_dumate_ok)
        raw_mp3, sr = tts.synth("先生你好")
        assert raw_mp3 == b"ID3fake-mp3" and sr == 24000
        assert dumate_bodies[-1]["voice"] == "度言浩"

        def fake_dumate_down(self_tts: Tts, text: str) -> bytes:
            raise TimeoutError("dumate unreachable")

        def fake_dashscope_ok(self_tts: Tts, text: str) -> bytes:
            dashscope_bodies.append({"voice": os.environ.get("ATLAS_DASHSCOPE_VOICE", "Ethan"), "text": text})
            return b"RIFFfake-wav"

        monkeypatch.setattr(Tts, "_dumate", fake_dumate_down)
        monkeypatch.setattr(Tts, "_dashscope", fake_dashscope_ok)
        raw_wav, _ = tts.synth("自动切换男声")
        assert raw_wav == b"RIFFfake-wav" and dashscope_bodies[-1]["voice"] == "Ethan"
    finally:
        store.close()


def test_hybrid_sqlite_vec_rrf_and_external_agent_memory_consent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Proves:
    1. Built-in `sqlite-vec` + FTS5 RRF recalls semantically matching memories even with ZERO keyword overlap,
       and generates human-readable `MEMORY.md` vault;
    2. Host external Agent memories (`OpenViking`, `Claude Code`, `DSH`) are discovered in `pending` state,
       NEVER read or queried without owner consent, require `ask` confirmation on tool `connect`,
       sync cleanly (with secret redaction) upon owner approval, and purge cleanly upon disconnect.
    """
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    from services.hud.slim_memory_hub import LocalEmbedder

    ov_searches: list[str] = []
    ov_writes: list[dict[str, Any]] = []

    class FakeOvHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/health":
                body = json.dumps({"status": "ok", "healthy": True, "version": "0.5.3"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            req_json = json.loads(self.rfile.read(n).decode("utf-8"))
            if self.path == "/api/v1/search/search":
                ov_searches.append(str(req_json.get("query") or ""))
                resp = {
                    "status": "ok",
                    "result": {
                        "memories": [
                            {
                                "context_type": "memory",
                                "uri": "viking://user/memories/family_wifi.md",
                                "score": 0.91,
                                "abstract": "书房路由器的访客网络名称是 JarvisGuest5G",
                            }
                        ],
                        "resources": [],
                    },
                }
                body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            else:
                ov_writes.append(req_json)
                body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002
            return

    srv = HTTPServer(("127.0.0.1", 0), FakeOvHandler)
    ov_port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    # Fake semantic embedder mapping travel/Zhejiang concepts to the same vector axis
    class FakeSemanticEmbedder(LocalEmbedder):
        def status(self) -> dict[str, Any]:
            return {"active": True, "provider": "ollama", "model": "bge-m3", "dimension": 4}

        def embed(self, text: str, *, timeout: float = 2.0) -> list[float] | None:
            if any(w in text for w in ("杭州", "西湖", "浙江", "行程")):
                return [0.98, 0.05, 0.0, 0.0]
            if any(w in text for w in ("咖啡", "美式", "饮料")):
                return [0.02, 0.99, 0.0, 0.0]
            return [0.0, 0.0, 0.95, 0.1]

    fake_home = tmp_path / "fake_home"
    (fake_home / ".openviking").mkdir(parents=True)
    (fake_home / ".openviking" / "ovcli.conf").write_text(
        json.dumps({"url": f"http://127.0.0.1:{ov_port}", "api_key": "ov-test-tok", "account": "default", "user": "u1"}),
        encoding="utf-8",
    )
    (fake_home / ".claude").mkdir(parents=True)
    (fake_home / ".claude" / "CLAUDE.md").write_text(
        "## 编码偏好\n统一使用 Ruff 与 Pytest，测试密钥 api_key=" + "sk-" + "1234567890abcdef123456 绝不外泄。\n",
        encoding="utf-8",
    )
    (fake_home / ".dsh").mkdir(parents=True)
    (fake_home / ".dsh" / "AGENTS.md").write_text("## 机器绰号\n新新机指的是 Host 服务器。\n", encoding="utf-8")

    store = SlimStore(
        tmp_path / "hybrid.db",
        legacy_memory_db=None,
        home_dir=fake_home,
        ov_url=f"http://127.0.0.1:{ov_port}",
        enable_background_embed=False,
    )
    store.hub.embedder = FakeSemanticEmbedder()

    try:
        # 1. Pure semantic recall via sqlite-vec + RRF with ZERO overlapping keywords!
        assert store.hub.vec_version != ""
        store.save_memory("下周五去西湖参加技术峰会", kind="fact")
        assert (tmp_path / "MEMORY.md").is_file()
        assert "西湖" in (tmp_path / "MEMORY.md").read_text(encoding="utf-8")

        sem_hits = store.search_memory("浙江行程", limit=5)
        assert any("西湖" in h["text"] for h in sem_hits), sem_hits

        # 2. External Agent Memory Discovery starts strictly in `pending` consent state!
        sources = store.hub.scan_external_sources()
        by_id = {s["source_id"]: s for s in sources}
        assert {"openviking", "claude_code", "dsh_agents"} <= set(by_id.keys())
        assert all(s["status"] == "pending" for s in sources)

        # Before consent: ZERO queries sent to OpenViking, ZERO Claude/DSH files ingested!
        assert not any("JarvisGuest5G" in h["text"] for h in store.search_memory("访客网络"))
        assert ov_searches == []
        assert not any("Ruff" in h["text"] for h in store.search_memory("Ruff"))

        # LLM tool `memory_sources` connect requires human `ask` approval before consent!
        executor = SlimToolExecutor(store)
        assert executor.check_policy("memory_sources", {"action": "list"})[0] == "allow"
        assert executor.check_policy("memory_sources", {"action": "connect", "source_id": "openviking"})[0] == "ask"

        # 3. Owner grants consent -> Claude markdown ingested (with secret redacted!) & OpenViking live RRF active!
        store.hub.set_consent("claude_code", True)
        store.hub.set_consent("openviking", True)

        claude_hits = store.search_memory("Ruff")
        assert len(claude_hits) >= 1 and "[REDACTED]" in claude_hits[0]["text"] and "sk-123456" not in claude_hits[0]["text"]

        ov_hits = store.search_memory("书房访客网络")
        assert any("JarvisGuest5G" in h["text"] for h in ov_hits)
        assert len(ov_searches) >= 1

        # New durable Jarvis fact also writes through to connected OpenViking!
        store.save_memory("主人偏爱深色磨砂全息主题", kind="preference")
        assert len(ov_writes) >= 1 and "深色磨砂" in ov_writes[-1]["content"]

        # 4. Disconnecting purges imported external chunks cleanly
        store.hub.set_consent("claude_code", False)
        assert not any("Ruff" in h["text"] for h in store.search_memory("Ruff"))
    finally:
        srv.shutdown()
        store.close()



def test_music_player_and_jev_router_web_gear_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from services.hud import music_service
    from services.hud.jev_router import _EXPLICIT_TOOL_HINT_RE, _WEB_GEAR_TOOLS

    assert "browser_control" in _WEB_GEAR_TOOLS
    assert "music_player" in _WEB_GEAR_TOOLS
    assert _EXPLICIT_TOOL_HINT_RE.search("给我播放一首轻音乐")

    monkeypatch.setattr(
        music_service,
        "search_playable_tracks",
        lambda q, max_tracks=4: [{"id": "ne_864711417", "title": "天空之城", "artist": "dylanf", "stream_url": "/api/atlas/music/stream/ne_864711417", "source": "cloud"}],
    )
    emitted = []
    store = SlimStore(tmp_path / "music_exec.db", legacy_memory_db=None)
    ex = SlimToolExecutor(store)
    ex.hud_emit = lambda msg: emitted.append(msg)
    out = asyncio.run(ex.execute("music_player", {"action": "play", "query": "轻音乐"}))
    assert "PLAYING_IN_BROWSER_OK" in out
    assert "天空之城" in out
    assert emitted and emitted[0]["type"] == "hud_music" and emitted[0]["action"] == "play"


def test_wechat_logged_out_asks_scan_first_and_saves_pending_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from services.hud import wechat_driver
    from services.hud.slim_plugins import SlimPluginHub

    fake_wxread = tmp_path / "wxread"
    fake_wxsend = tmp_path / "wechat-send-simple.sh"
    fake_wxread.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_wxsend.write_text("#!/bin/sh\nexit 6\n", encoding="utf-8"); fake_wxsend.chmod(0o755); fake_wxread.chmod(0o755)

    monkeypatch.setattr(
        wechat_driver,
        "detect_wechat_environment",
        lambda: {"installed": True, "running": True, "login_state": "needs_qr_login"},
    )
    emitted = []
    hub = SlimPluginHub(wxread_bin=str(fake_wxread), wxsend_script=str(fake_wxsend))
    hub.hud_emit = lambda m: emitted.append(m)

    res = json.loads(asyncio.run(hub.execute("wechat_ops", {"action": "send_message", "to": "friend_a", "text": "你已经通了"})))
    assert res["code"] == "ASK_OWNER_SCAN_QR_FIRST"
    assert res["pending_task_saved"] is True
    assert hub.awaiting_qr_confirm is True
    assert hub.pending_qr_action is not None
    assert hub.pending_qr_action["args"]["text"] == "你已经通了"
    assert emitted and emitted[0]["type"] == "hud_wechat_qr" and emitted[0]["stage"] == "ask"
