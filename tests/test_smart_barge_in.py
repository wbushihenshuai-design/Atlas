"""3-Layer Noise-Resilient Smart Barge-In: backend verification gates (all offline, isolated tmp files).

A provisional barge-in (`provisional_barge=True`) must NEVER touch the running LLM turn until every
check passes: owner voiceprint -> SenseVoice transcript (noise/filler filter) -> strict-mode keyword
gate -> pure-stop shortcut -> real spoken interruption. Rejected verdicts leave `_voice_gen` and the
active run 100% untouched; accepted ones cancel with partial context preserved for the next turn.
"""
from __future__ import annotations

import asyncio
import base64
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from services.hud import schedule_weather
from services.hud.bridge import HudBridge, _barge_clean, _is_barge_noise_or_filler, _STOP_ONLY_RE
from services.hud.slim_core import SlimAgentCore
from services.hud.slim_memory import SlimStore
from services.hud.slim_tools import SlimToolExecutor
from services.model.gateway import ProviderConfig
from services.voice.speaker import VoiceprintStore

TEST_PROVIDER = ProviderConfig(
    provider_id="test", base_url="https://api.example.com/v1", model="test-model", api_key="test-key"
)

PCM_SILENCE = b"\x00\x00" * 16000  # 1.0s @16kHz; real acoustic content is faked at the ASR seam


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ATLAS_SETUP_FILE", str(tmp_path / "setup.json"))
    monkeypatch.setenv("ATLAS_DATA_SERVICES_ROOT", str(tmp_path / "data-services"))
    for key in (
        "ATLAS_TTS_ENGINE", "ATLAS_TTS_VOICE", "ATLAS_DASHSCOPE_VOICE", "ATLAS_DUMATE_TTS_VOICE",
        "ATLAS_ASR_INITIAL_PROMPT", "LLM_API_KEY", "DASHSCOPE_API_KEY", "ATLAS_DUMATE_API_KEY",
        "ATLAS_TTS_API_KEY", "OPENVIKING_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / "home").mkdir()
    return tmp_path


def _synth_voice_pcm(f0_hz: float, formant1_hz: float, formant2_hz: float, duration_sec: float = 1.0, sr: int = 16000) -> bytes:
    """Deterministic harmonic glottal + two-formant voiced signal (same recipe as the voiceprint tests)."""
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
    env = 0.75 + 0.25 * np.sin(2.0 * math.pi * 3.2 * t)
    sig = sig * env
    sig = sig / max(float(np.max(np.abs(sig))), 1e-4) * 0.65
    return np.clip(sig * 32767.0, -32768, 32767).astype(np.int16).tobytes()


class _FakeWs:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_text(self, raw: str) -> None:
        self.sent.append(json.loads(raw))


class SlowInterruptGateway:
    """'讲讲火星计划' streams a partial answer then hangs until cancelled; every later prompt answers fast."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.seen: list[list[dict[str, Any]]] = []
        self.calls = 0

    async def stream_chat(self, config, messages, tools, *, temperature=0.25):
        self.seen.append(list(messages))
        self.calls += 1
        user = str(messages[-1]["content"])
        if "讲讲火星计划" in user:
            yield {"type": "delta", "text": "火星计划分三步。"}
            yield {"type": "delta", "text": "第一步是轨道勘测，"}
            self.started.set()
            for _ in range(400):
                await asyncio.sleep(0.02)
                yield {"type": "delta", "text": "后续内容。"}
            return
        yield {"type": "delta", "text": "好的，明白。"}
        yield {"type": "finish", "reason": "stop"}


def _make_bridge(root: Path, gw: SlowInterruptGateway, heard: list[str]):
    store = SlimStore(root / "barge.db", legacy_memory_db=None, home_dir=root / "home", enable_background_embed=False)
    core = SlimAgentCore(store=store, tools=SlimToolExecutor(store), model_gateway=gw, provider=TEST_PROVIDER)  # type: ignore[arg-type]
    bridge = HudBridge(
        "http://127.0.0.1:8101", "tok", slim_core=core, slim_mode=True,
        schedule_store=schedule_weather.HudScheduleStore(root / "sched.json"),
        asr_fn=lambda _pcm, _sr: heard.pop(0),
        tts_fn=lambda _txt: (b"", 24000),
    )
    bridge.voiceprint = VoiceprintStore(path=root / "vp.json")
    return bridge, store, core


def _provisional_msg(pcm: bytes, mode: str = "smart") -> dict[str, Any]:
    return {
        "type": "voice_audio",
        "audio_b64": base64.b64encode(pcm).decode(),
        "sample_rate": 16000,
        "continuous": True,
        "sleeping": False,
        "provisional_barge": True,
        "barge_mode": mode,
        "target_gen": 1,
    }


def _verdicts(ws: _FakeWs) -> list[dict[str, Any]]:
    return [m for m in ws.sent if m.get("type") == "barge_verdict"]


# ---------------------------------------------------------------- module-level helpers


def test_barge_noise_or_filler_helper() -> None:
    for noise in ("", "   ", "。。。", "!", "谢谢观看", "感谢观看", "嗯", "咳咳", "哈哈", "喂", "um", "HMM", "呃呃"):
        assert _is_barge_noise_or_filler(noise) is True, noise
    for real in ("不对，展开讲第二点", "停一下", "贾维斯", "今天天气真不错", "换个女声", "帮我查一下明天的日程"):
        assert _is_barge_noise_or_filler(real) is False, real


def test_stop_only_regex_fullmatch() -> None:
    for stop in ("停", "停一下", "停下", "暂停", "闭嘴", "别说了", "不用说了", "先别说了", "别讲了", "打断",
                 "等一下", "等等", "先等等", "算了", "停止", "安静", "安静点", "stop", "Cancel", "QUIET", "shutup"):
        assert _STOP_ONLY_RE.fullmatch(_barge_clean(stop)), stop
    for not_stop in ("停一下然后继续", "不对展开讲第二点", "今天天气真不错", "停下来想想再说", "别说了那么多废话"):
        assert not _STOP_ONLY_RE.fullmatch(_barge_clean(not_stop)), not_stop


# ---------------------------------------------------------------- rejected verdicts: turn untouched


@pytest.mark.parametrize("transcript", ["", "谢谢观看", "嗯", "咳咳", "。。。"])
def test_provisional_noise_and_fillers_never_touch_active_turn(isolated_env: Path, transcript: str) -> None:
    async def scenario() -> None:
        gw = SlowInterruptGateway()
        heard = [transcript]
        bridge, store, core = _make_bridge(isolated_env, gw, heard)
        ws = _FakeWs()
        bridge.clients.add(ws)  # type: ignore[arg-type]
        task = asyncio.create_task(
            bridge.handle_user_text("给我讲讲火星计划", speak_audio=True, target_ws=ws, voice_gen=bridge._voice_gen)
        )
        try:
            await asyncio.wait_for(gw.started.wait(), 3)
            gen_before = bridge._voice_gen
            ws.sent.clear()

            await bridge.handle_voice_audio(ws, _provisional_msg(PCM_SILENCE))  # type: ignore[arg-type]

            v = _verdicts(ws)
            assert len(v) == 1 and v[0]["accepted"] is False and v[0]["reason"] == "noise"
            if transcript:
                assert v[0].get("heard") == transcript
            # The active LLM turn, its generation and its cancel flag are 100% untouched.
            assert bridge._voice_gen == gen_before
            assert not task.done()
            assert not core._cancel_flags["default"].is_set()
            assert not any(m.get("type") in ("stop", "you", "jarvis") for m in ws.sent)
            assert heard == []  # transcription consumed exactly the one fake transcript
        finally:
            core.request_cancel("default")
            await asyncio.wait_for(task, 3)
            store.close()

    asyncio.run(scenario())


def test_provisional_stranger_voiceprint_rejected_before_transcription(isolated_env: Path) -> None:
    async def scenario() -> None:
        gw = SlowInterruptGateway()
        heard = ["不对，展开讲第二点"]
        bridge, store, core = _make_bridge(isolated_env, gw, heard)
        ws = _FakeWs()
        bridge.clients.add(ws)  # type: ignore[arg-type]

        # Enroll the owner (deep baritone), then a stranger (high pitch) tries to barge in.
        bridge.voiceprint.start_enrollment()
        for f0 in (121.0, 124.0, 122.0):
            bridge.voiceprint.add_enrollment_audio(_synth_voice_pcm(f0, 520.0, 1480.0, 1.1), 16000)
        assert bridge.voiceprint.is_enrolled

        task = asyncio.create_task(
            bridge.handle_user_text("给我讲讲火星计划", speak_audio=True, target_ws=ws, voice_gen=bridge._voice_gen)
        )
        try:
            await asyncio.wait_for(gw.started.wait(), 3)
            gen_before = bridge._voice_gen
            ws.sent.clear()

            stranger_pcm = _synth_voice_pcm(245.0, 890.0, 2480.0, 1.0)
            await bridge.handle_voice_audio(ws, _provisional_msg(stranger_pcm))  # type: ignore[arg-type]

            v = _verdicts(ws)
            assert len(v) == 1 and v[0]["accepted"] is False and v[0]["reason"] == "not_owner"
            assert bridge._voice_gen == gen_before
            assert not task.done()
            assert not core._cancel_flags["default"].is_set()
            assert heard == ["不对，展开讲第二点"]  # Check 1 short-circuits BEFORE any ASR work
        finally:
            core.request_cancel("default")
            await asyncio.wait_for(task, 3)
            store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("transcript", ["今天天气真不错", "我们出去走走吧"])
def test_provisional_strict_mode_requires_keyword(isolated_env: Path, transcript: str) -> None:
    async def scenario() -> None:
        gw = SlowInterruptGateway()
        heard = [transcript]
        bridge, store, core = _make_bridge(isolated_env, gw, heard)
        ws = _FakeWs()
        bridge.clients.add(ws)  # type: ignore[arg-type]
        task = asyncio.create_task(
            bridge.handle_user_text("给我讲讲火星计划", speak_audio=True, target_ws=ws, voice_gen=bridge._voice_gen)
        )
        try:
            await asyncio.wait_for(gw.started.wait(), 3)
            gen_before = bridge._voice_gen
            ws.sent.clear()

            await bridge.handle_voice_audio(ws, _provisional_msg(PCM_SILENCE, mode="strict"))  # type: ignore[arg-type]

            v = _verdicts(ws)
            assert len(v) == 1 and v[0]["accepted"] is False and v[0]["reason"] == "need_keyword"
            assert v[0].get("heard") == transcript
            assert bridge._voice_gen == gen_before
            assert not task.done()
            assert not core._cancel_flags["default"].is_set()
        finally:
            core.request_cancel("default")
            await asyncio.wait_for(task, 3)
            store.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------- accepted: pure stop (no LLM call)


@pytest.mark.parametrize("transcript,mode", [
    ("停一下", "smart"),
    ("别说了", "smart"),
    ("贾维斯，停一下", "strict"),
    ("stop", "smart"),
])
def test_provisional_pure_stop_cancels_without_llm(isolated_env: Path, transcript: str, mode: str) -> None:
    async def scenario() -> None:
        gw = SlowInterruptGateway()
        heard = [transcript]
        bridge, store, core = _make_bridge(isolated_env, gw, heard)
        ws = _FakeWs()
        bridge.clients.add(ws)  # type: ignore[arg-type]
        task = asyncio.create_task(
            bridge.handle_user_text("给我讲讲火星计划", speak_audio=True, target_ws=ws, voice_gen=bridge._voice_gen)
        )
        try:
            await asyncio.wait_for(gw.started.wait(), 3)
            gen_before = bridge._voice_gen
            ws.sent.clear()

            await bridge.handle_voice_audio(ws, _provisional_msg(PCM_SILENCE, mode=mode))  # type: ignore[arg-type]

            v = _verdicts(ws)
            assert len(v) == 1 and v[0]["accepted"] is True and v[0]["stop_only"] is True
            assert v[0].get("heard") == transcript
            assert bridge._voice_gen == gen_before + 1
            reply = await asyncio.wait_for(task, 3)
            assert "轨道勘测" in reply  # the partial answer streamed before the interruption
            assert any(
                m.get("type") == "brain" and m.get("kind") == "status" and m.get("stop") == "cancelled"
                for m in ws.sent
            )
            assert gw.calls == 1  # ZERO wasted LLM calls for a pure stop command
            types = [m.get("type") for m in ws.sent]
            assert "stop" in types and "you" in types and "jarvis" in types
            assert any(m.get("type") == "jarvis" and m.get("text") == "好的，已暂停播报。" for m in ws.sent)
            assert any(m.get("type") == "state" and m.get("state") == "idle" for m in ws.sent)
            # The interrupted partial answer stays in session history for follow-ups.
            hist = json.dumps(store.recent_messages(bridge._tab("default").session_id), ensure_ascii=False)
            assert "轨道勘测" in hist and "[回复到此处被用户语音打断]" in hist
        finally:
            if not task.done():
                core.request_cancel("default")
                await asyncio.wait_for(task, 3)
            store.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------- accepted: real spoken interruption


def test_provisional_smart_real_speech_dispatches_new_turn(isolated_env: Path) -> None:
    async def scenario() -> None:
        gw = SlowInterruptGateway()
        heard = ["不对，展开讲第二点"]
        bridge, store, core = _make_bridge(isolated_env, gw, heard)
        ws = _FakeWs()
        bridge.clients.add(ws)  # type: ignore[arg-type]
        task = asyncio.create_task(
            bridge.handle_user_text("给我讲讲火星计划", speak_audio=True, target_ws=ws, voice_gen=bridge._voice_gen)
        )
        try:
            await asyncio.wait_for(gw.started.wait(), 3)
            gen_before = bridge._voice_gen
            ws.sent.clear()

            await bridge.handle_voice_audio(ws, _provisional_msg(PCM_SILENCE, mode="smart"))  # type: ignore[arg-type]

            v = _verdicts(ws)
            assert len(v) == 1 and v[0]["accepted"] is True and v[0]["stop_only"] is False
            assert v[0].get("heard") == "不对，展开讲第二点"
            assert bridge._voice_gen == gen_before + 1
            reply = await asyncio.wait_for(task, 3)
            assert "轨道勘测" in reply  # the partial answer streamed before the interruption
            assert any(
                m.get("type") == "brain" and m.get("kind") == "status" and m.get("stop") == "cancelled"
                for m in ws.sent
            )
            # Old turn cancelled with partial context preserved, new turn dispatched to the LLM.
            assert gw.calls == 2
            assert str(gw.seen[-1][-1]["content"]) == "不对，展开讲第二点"
            hist = json.dumps(store.recent_messages(bridge._tab("default").session_id), ensure_ascii=False)
            assert "轨道勘测" in hist and "[回复到此处被用户语音打断]" in hist
            assert "不对，展开讲第二点" in hist
            assert any(m.get("type") == "stop" for m in ws.sent)
            assert any(m.get("type") == "you" and m.get("text") == "不对，展开讲第二点" for m in ws.sent)
        finally:
            if not task.done():
                core.request_cancel("default")
                await asyncio.wait_for(task, 3)
            store.close()

    asyncio.run(scenario())


def test_provisional_strict_wake_word_speech_dispatches_stripped_command(isolated_env: Path) -> None:
    async def scenario() -> None:
        gw = SlowInterruptGateway()
        heard = ["贾维斯换个女声"]
        bridge, store, core = _make_bridge(isolated_env, gw, heard)
        ws = _FakeWs()
        bridge.clients.add(ws)  # type: ignore[arg-type]
        task = asyncio.create_task(
            bridge.handle_user_text("给我讲讲火星计划", speak_audio=True, target_ws=ws, voice_gen=bridge._voice_gen)
        )
        try:
            await asyncio.wait_for(gw.started.wait(), 3)
            gen_before = bridge._voice_gen
            ws.sent.clear()

            await bridge.handle_voice_audio(ws, _provisional_msg(PCM_SILENCE, mode="strict"))  # type: ignore[arg-type]

            v = _verdicts(ws)
            assert len(v) == 1 and v[0]["accepted"] is True and v[0]["stop_only"] is False
            assert bridge._voice_gen == gen_before + 1
            reply = await asyncio.wait_for(task, 3)
            assert "轨道勘测" in reply  # the partial answer streamed before the interruption
            assert any(
                m.get("type") == "brain" and m.get("kind") == "status" and m.get("stop") == "cancelled"
                for m in ws.sent
            )
            # Wake word stripped: the LLM receives the bare command, not "贾维斯换个女声".
            assert gw.calls == 2
            assert str(gw.seen[-1][-1]["content"]) == "换个女声"
            hist = json.dumps(store.recent_messages(bridge._tab("default").session_id), ensure_ascii=False)
            assert "[回复到此处被用户语音打断]" in hist
        finally:
            if not task.done():
                core.request_cancel("default")
                await asyncio.wait_for(task, 3)
            store.close()

    asyncio.run(scenario())


def test_provisional_bare_wake_word_answers_locally(isolated_env: Path) -> None:
    async def scenario() -> None:
        gw = SlowInterruptGateway()
        heard = ["贾维斯"]
        bridge, store, core = _make_bridge(isolated_env, gw, heard)
        ws = _FakeWs()
        bridge.clients.add(ws)  # type: ignore[arg-type]
        task = asyncio.create_task(
            bridge.handle_user_text("给我讲讲火星计划", speak_audio=True, target_ws=ws, voice_gen=bridge._voice_gen)
        )
        try:
            await asyncio.wait_for(gw.started.wait(), 3)
            ws.sent.clear()

            await bridge.handle_voice_audio(ws, _provisional_msg(PCM_SILENCE, mode="strict"))  # type: ignore[arg-type]

            v = _verdicts(ws)
            assert len(v) == 1 and v[0]["accepted"] is True and v[0]["stop_only"] is False
            await asyncio.wait_for(task, 3)
            assert gw.calls == 1  # bare wake word -> local "我在，请讲。", no LLM round-trip
            assert any(m.get("type") == "jarvis" and "我在" in m.get("text", "") for m in ws.sent)
        finally:
            if not task.done():
                core.request_cancel("default")
                await asyncio.wait_for(task, 3)
            store.close()

    asyncio.run(scenario())


def test_non_provisional_voice_audio_keeps_legacy_hard_path(isolated_env: Path) -> None:
    """Without provisional_barge the awake path still cancels first (backwards compatibility)."""
    async def scenario() -> None:
        gw = SlowInterruptGateway()
        heard = ["谢谢观看"]
        bridge, store, core = _make_bridge(isolated_env, gw, heard)
        ws = _FakeWs()
        bridge.clients.add(ws)  # type: ignore[arg-type]
        task = asyncio.create_task(
            bridge.handle_user_text("给我讲讲火星计划", speak_audio=True, target_ws=ws, voice_gen=bridge._voice_gen)
        )
        try:
            await asyncio.wait_for(gw.started.wait(), 3)
            gen_before = bridge._voice_gen
            msg = _provisional_msg(PCM_SILENCE)
            del msg["provisional_barge"]
            await bridge.handle_voice_audio(ws, msg)  # type: ignore[arg-type]
            assert bridge._voice_gen == gen_before + 1  # legacy path bumps BEFORE verification
            reply = await asyncio.wait_for(task, 3)
            assert "轨道勘测" in reply  # the partial answer streamed before the interruption
            assert any(
                m.get("type") == "brain" and m.get("kind") == "status" and m.get("stop") == "cancelled"
                for m in ws.sent
            )
            assert not _verdicts(ws)  # no barge_verdict on the legacy path
        finally:
            if not task.done():
                core.request_cancel("default")
                await asyncio.wait_for(task, 3)
            store.close()

    asyncio.run(scenario())
