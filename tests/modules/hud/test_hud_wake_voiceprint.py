"""Unit tests for HUD Wake-Word ('贾维斯'), Owner Voiceprint Biometrics, and `hud_ui` Screen Control."""
from __future__ import annotations

import base64
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from services.hud.bridge import HudBridge
from services.hud.slim_core import SlimAgentCore
from services.hud.slim_memory import SlimStore
from services.voice.speaker import VoiceprintStore


def _synth_voice_pcm(f0_hz: float, formant1_hz: float, formant2_hz: float, duration_sec: float = 1.2, sr: int = 16000) -> bytes:
    """Synthesize a realistic harmonic glottal + two-formant voiced signal for deterministic speaker tests."""
    t = np.arange(int(sr * duration_sec), dtype=np.float32) / float(sr)
    sig = np.zeros_like(t)
    for h in range(1, 18):
        freq = f0_hz * h
        if freq >= sr * 0.45:
            break
        g1 = math.exp(-0.5 * ((freq - formant1_hz) / 180.0) ** 2)
        g2 = 0.75 * math.exp(-0.5 * ((freq - formant2_hz) / 260.0) ** 2)
        amp = (0.25 + g1 + g2) / (h ** 0.75)
        sig += amp * np.sin(2.0 * math.pi * freq * t + h * 0.31)
    # Natural amplitude envelope
    env = 0.75 + 0.25 * np.sin(2.0 * math.pi * 3.2 * t)
    sig = sig * env
    sig = sig / max(float(np.max(np.abs(sig))), 1e-4) * 0.65
    pcm16 = np.clip(sig * 32767.0, -32768, 32767).astype(np.int16)
    return pcm16.tobytes()


class _FakeWs:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_text(self, raw: str) -> None:
        self.sent.append(json.loads(raw))


def test_voiceprint_enroll_persist_and_speaker_discrimination(tmp_path: Path) -> None:
    vp_file = tmp_path / "owner_voiceprint.json"
    store = VoiceprintStore(path=vp_file)
    assert not store.is_enrolled

    # Too-short clip rejected
    short_res = store.add_enrollment_audio(b"\x00\x00" * 1000, 16000)
    assert short_res["ok"] is False
    assert short_res["short"] is True

    # Enroll owner (deep male baritone: F0 ~ 122 Hz, formants 520 / 1480 Hz)
    store.start_enrollment()
    r1 = store.add_enrollment_audio(_synth_voice_pcm(122.0, 520.0, 1480.0, 1.1), 16000)
    r2 = store.add_enrollment_audio(_synth_voice_pcm(125.0, 535.0, 1500.0, 1.2), 16000)
    r3 = store.add_enrollment_audio(_synth_voice_pcm(120.0, 510.0, 1460.0, 1.15), 16000)
    assert r1["ok"] and r1["got"] == 1 and not r1["done"]
    assert r2["ok"] and r2["got"] == 2 and not r2["done"]
    assert r3["ok"] and r3["got"] == 3 and r3["done"] is True
    assert store.is_enrolled
    assert vp_file.is_file()

    # Reload from disk and verify owner vs stranger
    reloaded = VoiceprintStore(path=vp_file)
    assert reloaded.is_enrolled
    ok_owner, sim_owner = reloaded.verify(_synth_voice_pcm(123.0, 525.0, 1490.0, 1.0), 16000)
    ok_other, sim_other = reloaded.verify(_synth_voice_pcm(242.0, 880.0, 2450.0, 1.0), 16000)
    assert ok_owner is True and sim_owner >= 0.85
    assert ok_other is False and sim_other < reloaded.threshold


@pytest.mark.asyncio
async def test_sleep_wake_word_and_voiceprint_gate_and_hud_ui(tmp_path: Path) -> None:
    mem_store = SlimStore(db_path=tmp_path / "slim.db")
    mem_store.save_memory("主人喜欢深色液态玻璃质感界面", "preference")
    core = SlimAgentCore(store=mem_store)

    heard_queue: list[str] = []
    bridge = HudBridge(
        gateway_url="http://127.0.0.1:8101",
        gateway_token="t",
        slim_core=core,
        slim_mode=True,
        asr_fn=lambda _pcm, _sr: heard_queue.pop(0),
        tts_fn=lambda _txt: (b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80>\x00\x00\x00}\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00", 16000),
    )
    bridge.voiceprint = VoiceprintStore(path=tmp_path / "vp.json")

    ws = _FakeWs()
    bridge.clients.add(ws)  # type: ignore[arg-type]

    owner_pcm = _synth_voice_pcm(122.0, 520.0, 1480.0, 1.0)
    stranger_pcm = _synth_voice_pcm(245.0, 890.0, 2480.0, 1.0)

    # 1. Sleeping + room chatter without wake word -> ignored silently
    heard_queue.append("今天晚饭吃什么好呢")
    await bridge.handle_voice_audio(
        ws,  # type: ignore[arg-type]
        {"audio_b64": base64.b64encode(owner_pcm).decode(), "sample_rate": 16000, "continuous": True, "sleeping": True},
    )
    assert any(m.get("type") == "wake_ack" and m.get("woke") is False for m in ws.sent)
    assert not any(m.get("type") == "jarvis" for m in ws.sent)

    # 2. Sleeping + wake word "贾维斯" -> wakes up and replies "我在，请吩咐。"
    ws.sent.clear()
    heard_queue.append("贾维斯")
    await bridge.handle_voice_audio(
        ws,  # type: ignore[arg-type]
        {"audio_b64": base64.b64encode(owner_pcm).decode(), "sample_rate": 16000, "continuous": True, "sleeping": True},
    )
    assert any(m.get("type") == "wake_ack" and m.get("woke") is True for m in ws.sent)
    assert any(m.get("type") == "jarvis" and "我在" in m.get("text", "") for m in ws.sent)

    # 3. Enroll owner voiceprint, then verify stranger saying "贾维斯" is rejected!
    bridge.voiceprint.start_enrollment()
    for f0 in (121.0, 124.0, 122.0):
        bridge.voiceprint.add_enrollment_audio(_synth_voice_pcm(f0, 520.0, 1480.0, 1.1), 16000)
    assert bridge.voiceprint.is_enrolled

    ws.sent.clear()
    heard_queue.append("贾维斯")
    await bridge.handle_voice_audio(
        ws,  # type: ignore[arg-type]
        {"audio_b64": base64.b64encode(stranger_pcm).decode(), "sample_rate": 16000, "continuous": True, "sleeping": True},
    )
    assert any(m.get("type") == "not_you" for m in ws.sent)
    assert any(m.get("type") == "wake_ack" and m.get("woke") is False and m.get("not_you") is True for m in ws.sent)

    # 4. `hud_ui` tool directly opens Memory Card on owner's HUD screen with real memory items
    ws.sent.clear()
    out = await core.tools.execute("hud_ui", {"action": "open_memory_card"})
    assert "open_memory_card" in out
    assert any(m.get("type") == "memory_hub" and m.get("open") is True for m in ws.sent)
    assert any(m.get("type") == "hud_ui" and m.get("action") == "open_memory_card" for m in ws.sent)


@pytest.mark.asyncio
async def test_wechat_ops_voice_call_and_policy(tmp_path: Path, monkeypatch) -> None:
    from services.hud.slim_plugins import SlimPluginHub

    fake_wxread = tmp_path / "wxread"
    fake_wxread.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    fake_send_to = tmp_path / "wechat-send-to"
    fake_send_to.write_text(
        "#!/usr/bin/env bash\n"
        "echo \"opened    : header verified for demo_owner_wx\"\n"
        "echo \"step 2    : CLICKING '语音通话' at screen (900,200)\"\n"
        "echo \"  t=+2s  state=CHANGED (strip RMSE vs t0=0.12)  windows=[0x1 0x2]\"\n"
        "echo \"  t=+4s  state=CHANGED (strip RMSE vs t0=0.14)  windows=[0x1 0x2]\"\n",
        encoding="utf-8",
    )
    hub = SlimPluginHub(
        wxread_bin=str(fake_wxread),
        wxsend_to_bin=str(fake_send_to),
        wxsend_script=str(fake_send_to),
    )
    from services.hud import setup_store
    monkeypatch.setenv("ATLAS_SETUP_FILE", str(tmp_path / "setup.json"))
    setup_store.update({"wechat_permissions": {"read": True, "send": True, "call": True, "add_friend": True}})
    assert hub.local_wechat_available()
    defs = hub.tool_definitions()
    wx_def = next(d for d in defs if d["function"]["name"] == "wechat_ops")
    actions = wx_def["function"]["parameters"]["properties"]["action"]["enum"]
    assert "voice_call" in actions and "video_call" in actions
    assert {"add_friend", "sessions", "read_chat", "find_messages"}.issubset(set(actions))

    assert hub.check_policy("wechat_ops", {"action": "voice_call", "to": "demo_owner_wx"})[0] == "allow"
    assert hub.check_policy("wechat_ops", {"action": "add_friend", "to": "demo_friend_wx"})[0] == "allow"
    assert hub.check_policy("wechat_ops", {"action": "add_friend", "to": "bad id;rm"})[0] == "block"
    assert hub.check_policy("wechat_ops", {"action": "voice_call", "to": "weixin"})[0] == "block"
    assert hub.check_policy("wechat_ops", {"action": "voice_call", "to": ""})[0] == "block"

