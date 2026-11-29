from __future__ import annotations

import asyncio
import base64
from contextlib import closing
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from services.gateway.dto import RunSpecModel
from services.hud import hologram, schedule_weather
from services.hud.bridge import HudBridge


def _basic_auth(password: str) -> str:
    raw = base64.b64encode(f"jarvis:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {raw}"


def test_hologram_catalog_lists_bundled_demo_and_cloud_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Public repo bundles only the lightweight demo; the 6 high-precision models stay
    # listed as cloud-unlock entries (locked until downloaded after WeChat activation).
    monkeypatch.setenv("ATLAS_HOLO_CACHE_DIR", str(tmp_path / "empty-cache"))
    items = hologram.catalog()
    assert len(items) == 7
    stems = {it["file"] for it in items}
    assert {"raptor-engine", "car-engine", "aircraft-turbofan", "gearbox",
            "gas-turbine", "electric-motor", "centrifugal-pump"} <= stems
    pump = next(it for it in items if it["file"] == "centrifugal-pump")
    assert pump["bundled"] is True and pump["locked"] is False and pump["src"] == "内置"
    assert pump["parts"] >= 8
    assert pump["thumb"].startswith("M")
    raptor = next(it for it in items if it["file"] == "raptor-engine")
    assert raptor["bundled"] is False and raptor["locked"] is True and raptor["src"] == "云端"
    assert raptor["parts"] >= 8


def test_hologram_spoken_command_cloud_locked_then_cached_projection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ATLAS_HOLO_CACHE_DIR", str(tmp_path / "cache"))
    emitted: list[dict] = []
    # Not unlocked yet: the voice command guides to WeChat activation instead of projecting.
    reply = hologram.match_spoken_command("拆解猛禽发动机给我看看", emitted.append)
    assert reply is not None and "狮宝网络" in reply
    assert len(emitted) == 1
    assert emitted[0]["type"] == "holo_locked" and emitted[0]["file"] == "raptor-engine"
    # After the cloud point cloud is cached, the same command projects it immediately.
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "raptor-engine.holo.json").write_text(json.dumps({
        "format": "holo-points-v1", "scale": 0.1, "pieces": ["nozzle", "chamber"],
        "moves": {"nozzle": [0, 0, 0], "chamber": [0, 0, 10]}, "count": 0, "points": "",
    }), encoding="utf-8")
    emitted.clear()
    reply = hologram.match_spoken_command("拆解猛禽发动机给我看看", emitted.append)
    assert reply is not None and "RAPTOR" in reply
    assert len(emitted) == 1
    assert emitted[0]["type"] == "machine"
    assert emitted[0]["action"] == "show"
    assert "cloud" in emitted[0]


def test_schedule_store_and_natural_commands(tmp_path: Path):
    store = schedule_weather.HudScheduleStore(tmp_path / "schedule.json")
    ok, reply = schedule_weather.try_handle_schedule_command("今天下午3:30安排系统联调评审", store)
    assert ok is True and "15:30" in reply

    ok2, _ = schedule_weather.try_handle_schedule_command("添加待办：验证深脑滑窗审批", store)
    assert ok2 is True

    items = store.list_today()
    assert len(items) == 2
    assert items[0]["start"] == "15:30"
    assert items[1]["done"] is False

    ok3, _ = schedule_weather.try_handle_schedule_command("完成待办：验证深脑滑窗审批", store)
    assert ok3 is True
    assert store.list_today()[1]["done"] is True


def test_brain_window_sse_stream_and_online_approval_contract(tmp_path: Path):
    """Proves HudBridge sends a contract-valid RunSpec, relays SSE tool/approval/delta, and posts :approve."""
    recorded_requests: list[tuple[str, str, Any]] = []
    apr_id = "apr_019b0000-0000-7000-8000-000000000099"
    call_id = "call_019b0000-0000-7000-8000-000000000088"
    captured_run_id = ""

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal captured_run_id
        path = req.url.path
        if path == "/internal/v1/tools":
            return httpx.Response(200, json={"tools": [{"name": "read_file"}, {"name": "write_file"}]})
        if path == "/api/v1/runs" and req.method == "POST":
            body = json.loads(req.content.decode("utf-8"))
            # Must pass Gateway's strict Pydantic RunSpecModel validation!
            validated = RunSpecModel.model_validate(body)
            captured_run_id = validated.run_id
            recorded_requests.append((req.method, path, body))
            return httpx.Response(201, json={"run_id": captured_run_id, "state": "queued"})
        if path.endswith("/events") and req.method == "GET":
            sse_lines = [
                f'event: run.tool.call\ndata: {json.dumps({"type": "run.tool.call", "payload": {"call_id": call_id, "name": "write_file", "arguments": {"path": "note.md"}, "attempt": 1}})}\n\n',
                f'event: run.approval.required\ndata: {json.dumps({"type": "run.approval.required", "payload": {"approval_id": apr_id, "call_id": call_id, "name": "write_file", "arguments": {"path": "note.md"}, "action_sha256": "a" * 64, "expires_at": "2026-12-01T00:00:00Z"}})}\n\n',
                f'event: run.output.delta\ndata: {json.dumps({"type": "run.output.delta", "payload": {"message_id": "m1", "content_delta": "已写入文件。", "reasoning_content_delta": "先检查路径", "attempt": 1}})}\n\n',
                f'event: run.succeeded\ndata: {json.dumps({"type": "run.succeeded", "payload": {"state": "succeeded", "last_seq": 4, "error": None}})}\n\n',
            ]
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="".join(sse_lines).encode("utf-8"))
        if path.startswith("/api/v1/runs/") and req.method == "GET":
            return httpx.Response(200, json={
                "run_id": captured_run_id,
                "state": "succeeded",
                "output": {"content": "已写入文件。", "artifacts": []},
                "usage": {"input_tokens": 120, "output_tokens": 30, "reasoning_tokens": 10, "cost_microusd": 250},
            })
        if path == f"/api/v1/tool-approvals/{apr_id}:approve" and req.method == "POST":
            recorded_requests.append((req.method, path, req.content.decode("utf-8")))
            return httpx.Response(200, json={"status": "approved"})
        return httpx.Response(200, json={"status": "ok"})

    bridge = HudBridge(
        gateway_url="http://127.0.0.1:8101",
        gateway_token="secret-token",
        schedule_store=schedule_weather.HudScheduleStore(tmp_path / "sched.json"),
        transport_factory=lambda: httpx.MockTransport(handler),
    )
    broadcasted: list[dict[str, Any]] = []

    async def capture_broadcast(msg: dict[str, Any]) -> None:
        broadcasted.append(msg)

    bridge.broadcast = capture_broadcast  # type: ignore[method-assign]

    async def scenario():
        ans = await bridge.execute_brain_run("tab_test", "帮我写一份备忘录")
        assert ans == "已写入文件。"
        await bridge.handle_brain_answer(apr_id, True)

    asyncio.run(scenario())

    brain_kinds = [m.get("kind") for m in broadcasted if m.get("type") == "brain"]
    assert "tool" in brain_kinds
    assert "ask" in brain_kinds
    assert "think" in brain_kinds
    assert "say" in brain_kinds
    assert "usage_stats" in brain_kinds
    assert "answered" in brain_kinds
    assert any(m == "POST" and p.endswith(":approve") for m, p, _ in recorded_requests)


def test_workbench_mounts_hud_and_enforces_ws_auth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from deploy.compose import serve_workbench as module

    dist = tmp_path / "web-dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>workbench</title>", encoding="utf-8")
    monkeypatch.setattr(module, "TOKEN", "hud-secret-token")
    monkeypatch.setattr(module, "DIST", dist)
    monkeypatch.delenv("ATLAS_WORKBENCH_TRUST_SUBNETS", raising=False)

    app = module.create_app()
    with closing(TestClient(app)) as client:
        assert client.get("/hud/").status_code == 401
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/ws/hud"):
                pass
        assert exc_info.value.code == 4401

        hud_page = client.get("/hud/", headers={"Authorization": _basic_auth("hud-secret-token")})
        assert hud_page.status_code == 200
        assert "J.A.R.V.I.S" in hud_page.text
        # Zero-404 manifest endpoints
        assert client.get("/hud/media/starship/manifest.json", headers={"Authorization": _basic_auth("hud-secret-token")}).status_code == 200
        assert client.get("/hud/media/roadster/manifest.json", headers={"Authorization": _basic_auth("hud-secret-token")}).status_code == 200

        with client.websocket_connect("/ws/hud", headers={"Authorization": _basic_auth("hud-secret-token")}) as ws:
            seen_types: set[str] = set()
            ws.send_json({"type": "holo_list"})
            for _ in range(14):
                msg = ws.receive_json()
                seen_types.add(msg.get("type", ""))
                if msg.get("type") == "holo_list":
                    assert len(msg["items"]) >= 7
                    break
            assert {"listen", "brain", "llm", "agents", "schedule", "holo_list"} <= seen_types


def test_workbench_trust_subnets_allows_lan_and_blocks_public(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from deploy.compose import serve_workbench as module

    dist = tmp_path / "web-dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>workbench</title>", encoding="utf-8")
    monkeypatch.setattr(module, "TOKEN", "hud-secret-token")
    monkeypatch.setattr(module, "DIST", dist)
    monkeypatch.setenv("ATLAS_WORKBENCH_TRUST_SUBNETS", "192.168.1.0/24,100.64.0.0/10")

    app = module.create_app()
    with closing(TestClient(app, client=("192.168.1.10", 51000))) as lan_client:
        assert lan_client.get("/hud/").status_code == 200
    with closing(TestClient(app, client=("203.0.113.99", 51000))) as pub_client:
        assert pub_client.get("/hud/").status_code == 401


def test_hud_voice_audio_transcribes_and_normalizes_streaming_wav_header(tmp_path: Path):
    import struct
    from services.hud.bridge import _normalize_wav_header

    # Simulate DashScope streaming WAV with 0x7fffffbf placeholder sizes + 100 bytes PCM
    fake_pcm = b"\x00\x01" * 50
    streaming_wav = (
        b"RIFF"
        + struct.pack("<I", 0x7FFFFFBF)
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, 24000, 48000, 2, 16)
        + b"data"
        + struct.pack("<I", 0x7FFFFFBF)
        + fake_pcm
    )
    fixed, mime = _normalize_wav_header(streaming_wav)
    assert mime == "audio/wav"
    assert struct.unpack_from("<I", fixed, 4)[0] == len(fixed) - 8
    assert struct.unpack_from("<I", fixed, 40)[0] == len(fake_pcm)

    bridge = HudBridge(
        gateway_url="http://127.0.0.1:8101",
        gateway_token="secret-token",
        schedule_store=schedule_weather.HudScheduleStore(tmp_path / "sched_voice.json"),
        asr_fn=lambda pcm, sr: "添加待办：手机语音联调测试",
        tts_fn=lambda txt: (streaming_wav, 24000),
    )
    emitted: list[dict[str, Any]] = []

    async def capture(m: dict[str, Any]) -> None:
        emitted.append(m)

    bridge.broadcast = capture  # type: ignore[method-assign]

    class DummyWs:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        async def send_text(self, raw: str) -> None:
            self.sent.append(json.loads(raw))

    ws = DummyWs()
    pcm_in = base64.b64encode(b"\x10\x00" * 2000).decode("ascii")
    asyncio.run(bridge.handle_voice_audio(ws, {"type": "voice_audio", "audio_b64": pcm_in, "sample_rate": 16000}))  # type: ignore[arg-type]

    assert any(m.get("type") == "you" and "手机语音联调测试" in m.get("text", "") for m in emitted)
    assert any(m.get("type") == "tts_audio" and m.get("mime") == "audio/wav" for m in ws.sent)
    assert bridge.schedule_store.list_today()[0]["title"] == "手机语音联调测试"

    # Continuous mode silently drops empty/hallucinated ambient noise without nagging
    emitted.clear()
    ws.sent.clear()
    noisy_bridge = HudBridge(
        gateway_url="http://127.0.0.1:8101",
        gateway_token="secret-token",
        schedule_store=schedule_weather.HudScheduleStore(tmp_path / "sched_noise.json"),
        asr_fn=lambda pcm, sr: "谢谢观看。",
        tts_fn=lambda txt: (streaming_wav, 24000),
    )
    noisy_bridge.broadcast = capture  # type: ignore[method-assign]
    asyncio.run(noisy_bridge.handle_voice_audio(ws, {"type": "voice_audio", "audio_b64": pcm_in, "sample_rate": 16000, "continuous": True}))  # type: ignore[arg-type]
    assert not any(m.get("type") == "jarvis" for m in ws.sent)
    assert any(m.get("type") == "state" and m.get("state") == "idle" for m in emitted)


def test_brain_hud_bar_streams_subtitles_and_sentence_tts_chunks(tmp_path: Path):
    """Proves LLM SSE deltas stream live to HUD subtitles AND trigger sentence-by-sentence TTS before run ends."""
    synthesized_clauses: list[str] = []
    fake_wav = (
        b"RIFF" + (36 + 20).to_bytes(4, "little") + b"WAVEfmt "
        + b"\x10\x00\x00\x00\x01\x00\x01\x00\xc0]\x00\x00\x80\xbb\x00\x00\x02\x00\x10\x00"
        + b"data" + (20).to_bytes(4, "little") + (b"\x01\x00" * 10)
    )

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/internal/v1/tools":
            return httpx.Response(200, json={"tools": []})
        if path == "/api/v1/runs" and req.method == "POST":
            return httpx.Response(201, json={"run_id": "run_stream_tts_1", "state": "queued"})
        if path.endswith("/events") and req.method == "GET":
            sse_lines = [
                f'event: run.output.delta\ndata: {json.dumps({"type": "run.output.delta", "payload": {"message_id": "m1", "content_delta": "没问题，我马上帮你查。"}})}\n\n',
                f'event: run.output.delta\ndata: {json.dumps({"type": "run.output.delta", "payload": {"message_id": "m1", "content_delta": "今天广州晴转多云，气温二十三度。"}})}\n\n',
                f'event: run.output.delta\ndata: {json.dumps({"type": "run.output.delta", "payload": {"message_id": "m1", "content_delta": "晚上风大记得添件外套！"}})}\n\n',
                f'event: run.succeeded\ndata: {json.dumps({"type": "run.succeeded", "payload": {"state": "succeeded", "last_seq": 4, "error": None}})}\n\n',
            ]
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="".join(sse_lines).encode("utf-8"))
        return httpx.Response(200, json={
            "run_id": "run_stream_tts_1",
            "state": "succeeded",
            "output": {"content": "没问题，我马上帮你查。今天广州晴转多云，气温二十三度。晚上风大记得添件外套！", "artifacts": []},
            "usage": {"input_tokens": 50, "output_tokens": 40, "reasoning_tokens": 0, "cost_microusd": 100},
        })

    def track_tts(txt: str) -> tuple[bytes, int]:
        synthesized_clauses.append(txt)
        return fake_wav, 24000

    bridge = HudBridge(
        gateway_url="http://127.0.0.1:8101",
        gateway_token="secret-token",
        schedule_store=schedule_weather.HudScheduleStore(tmp_path / "sched_st.json"),
        transport_factory=lambda: httpx.MockTransport(handler),
        tts_fn=track_tts,
    )
    broadcasted: list[dict[str, Any]] = []

    async def capture(m: dict[str, Any]) -> None:
        broadcasted.append(m)

    bridge.broadcast = capture  # type: ignore[method-assign]

    class DummyWs:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        async def send_text(self, raw: str) -> None:
            self.sent.append(json.loads(raw))

    ws = DummyWs()
    ans = asyncio.run(bridge.handle_user_text("广州今天天气怎么样", speak_audio=True, target_ws=ws, voice_gen=bridge._voice_gen))  # type: ignore[arg-type]
    assert "二十三度" in ans
    # Must split into >= 3 sentence-level chunks instead of 1 giant end-of-turn block!
    assert len(synthesized_clauses) >= 3, synthesized_clauses
    audio_msgs = [m for m in ws.sent if m.get("type") == "tts_audio"]
    assert [m["seq"] for m in audio_msgs] == list(range(len(audio_msgs)))
    done_msgs = [m for m in ws.sent if m.get("type") == "tts_done"]
    assert len(done_msgs) == 1 and done_msgs[0]["count"] == len(audio_msgs)
    stream_deltas = [m for m in broadcasted if m.get("type") == "jarvis_stream"]
    assert len(stream_deltas) >= 4 and stream_deltas[-1]["done"] is True


def test_workbench_html_login_form_and_cookie_websocket_auth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from deploy.compose import serve_workbench as module

    dist = tmp_path / "web-dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>workbench</title>", encoding="utf-8")
    monkeypatch.setattr(module, "TOKEN", "hud-secret-token")
    monkeypatch.setattr(module, "WEB_USER", "jarvis")
    monkeypatch.setattr(module, "WEB_PASS", "TestPass-2026!")
    monkeypatch.setattr(module, "DIST", dist)
    monkeypatch.delenv("ATLAS_WORKBENCH_TRUST_SUBNETS", raising=False)
    module._LOGIN_FAILURES.clear()

    app = module.create_app()
    with closing(TestClient(app)) as client:
        # 1. Browser HTML navigation redirects to /login instead of 302 external auth or raw JSON
        r_redir = client.get("/hud/", headers={"Accept": "text/html"}, follow_redirects=False)
        assert r_redir.status_code == 302
        assert r_redir.headers["location"].startswith("/login?")

        # 2. Login page renders cleanly
        r_page = client.get("/login")
        assert r_page.status_code == 200 and "进入贾维斯" in r_page.text

        # 3. Wrong password rejected with 401
        r_bad = client.post("/login", data={"username": "jarvis", "password": "wrong", "next": "/hud/"}, follow_redirects=False)
        assert r_bad.status_code == 401

        # 4. Valid username + password issues signed HttpOnly cookie and unlocks both /hud/ and /ws/hud
        r_ok = client.post("/login", data={"username": "jarvis", "password": "TestPass-2026!", "next": "/hud/"}, follow_redirects=False)
        assert r_ok.status_code == 303
        assert r_ok.headers["location"] == "/hud/"
        assert "jarvis_session=" in r_ok.headers.get("set-cookie", "")

        assert client.get("/hud/", headers={"Accept": "text/html"}).status_code == 200
        with client.websocket_connect("/ws/hud") as ws:
            first = ws.receive_json()
            assert "type" in first

    # 5. Even when trust_subnets includes client IP, reverse-proxied / domain requests MUST NOT bypass /login
    monkeypatch.setenv("ATLAS_WORKBENCH_TRUST_SUBNETS", "192.168.1.0/24,127.0.0.0/8")
    app_trusted = module.create_app()
    with closing(TestClient(app_trusted, client=("192.168.1.10", 51234))) as lan_client:
        # Direct IP host on LAN -> allowed
        assert lan_client.get("/hud/", headers={"Host": "192.168.1.20:8109", "Accept": "text/html"}, follow_redirects=False).status_code == 200
        # Domain host or X-Forwarded-Proto (public Nginx / hairpin NAT) -> MUST redirect 302 to /login
        r_dom = lan_client.get(
            "/hud/",
            headers={"Host": "jarvis.example.com", "X-Forwarded-Proto": "https", "Accept": "text/html"},
            follow_redirects=False,
        )
        assert r_dom.status_code == 302 and r_dom.headers["location"].startswith("/login?")


