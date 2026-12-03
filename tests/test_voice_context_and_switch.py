"""Voice-conversation UX regressions (all offline, isolated tmp setup/data files).

Covers the four live :8119 root causes:
1. Barge-in (`voice_barge_in`) and quick commands must stay in session context for the next LLM turn;
2. Whisper must never parrot its own `initial_prompt` back as a transcript (noise/echo filtering);
3. `voice_settings` must REALLY switch the persisted voice and hot-swap the live streaming TTS
   within the very same turn (no spoken "已切换" claim without a real tool call);
4. Prompt hardening: no hardcoded male-voice claim, explicit follow-up context & anti-hallucination rules.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from services.hud import schedule_weather, setup_store
from services.hud.bridge import HudBridge, _is_continuous_noise
from services.hud.slim_core import SlimAgentCore, _engineer_prompt, _spoken_prompt
from services.hud.slim_memory import SlimStore
from services.hud.slim_tools import SlimToolExecutor
from services.model.gateway import ProviderConfig
from services.voice.asr import Asr
from services.voice.tts import VOICE_CATALOG, Tts, resolve_voice_request, saved_selection

TEST_PROVIDER = ProviderConfig(
    provider_id="test", base_url="https://api.example.com/v1", model="test-model", api_key="test-key"
)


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


def _make_store(root: Path, name: str) -> SlimStore:
    return SlimStore(root / name, legacy_memory_db=None, home_dir=root / "home", enable_background_embed=False)


# ---------------------------------------------------------------- FIX 1: barge-in context


class BargeInGateway:
    """Streams partial speech (or pure reasoning) slowly enough to be cancelled mid-turn."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.seen: list[list[dict[str, Any]]] = []

    async def stream_chat(self, config, messages, tools, *, temperature=0.25):
        self.seen.append(list(messages))
        user = str(messages[-1]["content"])
        if "讲讲火星计划" in user:
            yield {"type": "delta", "text": "火星计划分三步。"}
            yield {"type": "delta", "text": "第一步是轨道勘测，"}
            self.started.set()
            for _ in range(200):
                await asyncio.sleep(0.02)
                yield {"type": "delta", "text": "后续内容。"}
            return
        if "继续说第二步" in user:
            self.started.set()
            for _ in range(200):
                await asyncio.sleep(0.02)
                yield {"type": "reasoning", "text": "思考中"}
            return
        yield {"type": "delta", "text": "好的，接着刚才被打断的地方说。"}
        yield {"type": "finish", "reason": "stop"}


def test_barge_in_turns_preserved_for_next_turn_context(isolated_env: Path):
    store = _make_store(isolated_env, "barge.db")
    gw = BargeInGateway()
    core = SlimAgentCore(store=store, tools=SlimToolExecutor(store), model_gateway=gw, provider=TEST_PROVIDER)  # type: ignore[arg-type]

    async def scenario() -> None:
        # Turn 1: interrupted mid-speech AFTER partial text was already spoken.
        gw.started.clear()
        t1 = asyncio.create_task(core.run_turn(tab_id="tab", session_id="ses_voice", prompt="给我讲讲火星计划", spoken_mode=True))
        await asyncio.wait_for(gw.started.wait(), 3)
        core.request_cancel("tab")
        text1, reason1 = await asyncio.wait_for(t1, 3)
        assert reason1 == "cancelled" and "轨道勘测" in text1

        # Turn 2: interrupted while still thinking/tool-calling (zero deltas).
        gw.started.clear()
        t2 = asyncio.create_task(core.run_turn(tab_id="tab", session_id="ses_voice", prompt="继续说第二步", spoken_mode=True))
        await asyncio.wait_for(gw.started.wait(), 3)
        core.request_cancel("tab")
        text2, reason2 = await asyncio.wait_for(t2, 3)
        assert reason2 == "cancelled" and text2 == ""

        # Turn 3: a normal follow-up must receive BOTH interrupted turns in its LLM payload.
        await core.run_turn(tab_id="tab", session_id="ses_voice", prompt="刚才说到哪了？", spoken_mode=True)

    asyncio.run(scenario())
    try:
        hist = store.recent_messages("ses_voice", max_turns=16)
        assert [m["role"] for m in hist] == ["user", "assistant"] * 3
        assert hist[0]["content"] == "给我讲讲火星计划"
        assert "轨道勘测" in hist[1]["content"] and "[回复到此处被用户语音打断]" in hist[1]["content"]
        assert hist[2]["content"] == "继续说第二步"
        assert hist[3]["content"] == "[思考阶段被用户语音打断]"

        last_payload = json.dumps(gw.seen[-1], ensure_ascii=False)
        assert "给我讲讲火星计划" in last_payload and "[回复到此处被用户语音打断]" in last_payload
        assert "继续说第二步" in last_payload and "[思考阶段被用户语音打断]" in last_payload

        # Cancelled turns must NOT pollute long-term memory (extract_memory=False).
        mem_texts = [m["text"] for m in store.search_memory("", limit=50)]
        assert not any("火星计划" in t or "继续说第二步" in t for t in mem_texts)
    finally:
        store.close()


class SlowThinkGateway:
    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def stream_chat(self, config, messages, tools, *, temperature=0.25):
        self.started.set()
        for _ in range(200):
            await asyncio.sleep(0.02)
            yield {"type": "reasoning", "text": "思考中"}


def test_cancelled_wechat_and_guest_turns_not_saved(isolated_env: Path):
    store = _make_store(isolated_env, "wechat_guest.db")
    gw = SlowThinkGateway()
    core = SlimAgentCore(store=store, tools=SlimToolExecutor(store), model_gateway=gw, provider=TEST_PROVIDER)  # type: ignore[arg-type]

    async def scenario() -> None:
        for kwargs in ({"channel": "wechat", "role": "owner"}, {"channel": "hud", "role": "guest"}):
            gw.started.clear()
            task = asyncio.create_task(core.run_turn(tab_id="tab", session_id="ses_x", prompt="你好呀朋友", **kwargs))
            await asyncio.wait_for(gw.started.wait(), 3)
            core.request_cancel("tab")
            _, reason = await asyncio.wait_for(task, 3)
            assert reason == "cancelled"

    asyncio.run(scenario())
    try:
        assert store.recent_messages("ses_x") == []
    finally:
        store.close()


# ---------------------------------------------------------------- FIX 1: quick-command context


class RecordingGateway:
    def __init__(self) -> None:
        self.seen: list[list[dict[str, Any]]] = []

    async def stream_chat(self, config, messages, tools, *, temperature=0.25):
        self.seen.append(list(messages))
        yield {"type": "delta", "text": "好的，明白。"}
        yield {"type": "finish", "reason": "stop"}


def test_quick_commands_recorded_into_session_history(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    async def no_weather() -> None:
        return None

    monkeypatch.setattr(schedule_weather, "fetch_live_weather", no_weather)

    store = _make_store(isolated_env, "quick.db")
    gw = RecordingGateway()
    core = SlimAgentCore(store=store, tools=SlimToolExecutor(store), model_gateway=gw, provider=TEST_PROVIDER)  # type: ignore[arg-type]
    bridge = HudBridge(
        "http://127.0.0.1:8101", "tok", slim_core=core, slim_mode=True,
        schedule_store=schedule_weather.HudScheduleStore(isolated_env / "sched.json"),
        tts_fn=lambda txt: (b"", 24000),
    )

    async def scenario() -> None:
        r1 = await bridge.handle_user_text("添加待办：验证语音上下文")
        r2 = await bridge.handle_user_text("沉睡吧")
        r3 = await bridge.handle_user_text("收起全息投影")
        assert "验证语音上下文" in r1 and "沉睡" in r2 and "全息" in r3
        # Follow-up goes through the LLM and must see every quick command above.
        await bridge.handle_user_text("刚才那个待办是什么？")

    asyncio.run(scenario())
    try:
        sid = bridge._tab("default").session_id
        hist = json.dumps(store.recent_messages(sid, max_turns=16), ensure_ascii=False)
        assert "添加待办：验证语音上下文" in hist and "沉睡吧" in hist and "收起全息投影" in hist
        payload = json.dumps(gw.seen[-1], ensure_ascii=False)
        assert "添加待办：验证语音上下文" in payload and "沉睡吧" in payload and "收起全息投影" in payload
    finally:
        store.close()


def test_recent_messages_window_bumped(isolated_env: Path):
    store = _make_store(isolated_env, "cap.db")
    try:
        for i in range(30):
            store.append_turn("ses_cap", f"问题{i}", f"回答{i}", extract_memory=False)
        assert store.memory_count() == 0  # extract_memory=False skips long-term extraction
        assert len(store.recent_messages("ses_cap", max_turns=16)) == 32
        assert len(store.recent_messages("ses_cap", max_turns=30)) == 60  # cap raised 40 -> 64
        assert store.recent_messages("ses_cap", max_turns=16)[-1]["content"] == "回答29"
    finally:
        store.close()


# ---------------------------------------------------------------- FIX 2: Whisper hallucinations


class FakeWhisperModel:
    def __init__(self, segments: list[Any]) -> None:
        self.segments = segments
        self.kwargs: dict[str, Any] | None = None

    def transcribe(self, audio, **kwargs):
        self.kwargs = kwargs
        return iter(self.segments), {}


def _seg(text: str, no_speech: float = 0.1, logprob: float = -0.3) -> SimpleNamespace:
    return SimpleNamespace(text=text, no_speech_prob=no_speech, avg_logprob=logprob)


PCM = b"\x00\x00" * 3200  # 0.2s; real acoustic content is faked at the model seam


def test_whisper_filters_prompt_echoes_and_noise(isolated_env: Path):
    asr = Asr(str(isolated_env / "no-model"))

    # Real short speech passes; repetition loops disabled; default prompt is a neutral vocabulary bias.
    model = FakeWhisperModel([_seg("换个女声")])
    asr._model = model
    assert asr.transcribe_pcm16(PCM) == "换个女声"
    assert model.kwargs is not None
    assert model.kwargs["condition_on_previous_text"] is False
    assert "请用简体中文转写" not in model.kwargs["initial_prompt"]
    assert "贾维斯" in model.kwargs["initial_prompt"]

    # High no_speech_prob segments are dropped even when they carry text.
    asr._model = FakeWhisperModel([_seg("请用简体中文转写。", no_speech=0.9)])
    assert asr.transcribe_pcm16(PCM) == ""
    # Mixed noise tail + real speech keeps only the real part.
    asr._model = FakeWhisperModel([_seg("谢谢观看", no_speech=0.8), _seg("你好")])
    assert asr.transcribe_pcm16(PCM) == "你好"
    # Borderline confidence: 0.55 < no_speech <= 0.72 with very low logprob dropped; decent logprob kept.
    asr._model = FakeWhisperModel([_seg("嗯", no_speech=0.6, logprob=-1.3)])
    assert asr.transcribe_pcm16(PCM) == ""
    asr._model = FakeWhisperModel([_seg("你好", no_speech=0.6, logprob=-0.5)])
    assert asr.transcribe_pcm16(PCM) == "你好"

    # Prompt echoes are rejected even when segment confidence looks fine.
    for echo in (
        "请用简体中文转写。",
        "以下是简体中文的普通话对话",
        "以下是简体中文普通话唤醒对话",
        "以下是简体中文的普通话对话，请用简体中文转写。",
    ):
        asr._model = FakeWhisperModel([_seg(echo)])
        assert asr.transcribe_pcm16(PCM) == "", echo

    # Short real commands that happen to be vocabulary inside the bias prompt must NOT be eaten.
    for real in ("切换声音", "打开记忆卡片", "贾维斯", "你好"):
        asr._model = FakeWhisperModel([_seg(real)])
        assert asr.transcribe_pcm16(PCM) == real


def test_whisper_initial_prompt_env_override(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    asr = Asr(str(isolated_env / "no-model"))

    monkeypatch.setenv("ATLAS_ASR_INITIAL_PROMPT", "")
    model = FakeWhisperModel([_seg("你好")])
    asr._model = model
    assert asr.transcribe_pcm16(PCM) == "你好"
    assert model.kwargs is not None and "initial_prompt" not in model.kwargs

    # Custom long prompt: a full parrot of it is rejected, real speech still passes.
    custom = "请把接下来的语音全部转写成简体中文不要输出繁体字"
    monkeypatch.setenv("ATLAS_ASR_INITIAL_PROMPT", custom)
    asr._model = FakeWhisperModel([_seg(custom)])
    assert asr.transcribe_pcm16(PCM) == ""
    asr._model = FakeWhisperModel([_seg("换个女声")])
    assert asr.transcribe_pcm16(PCM) == "换个女声"


def test_bridge_continuous_noise_catches_prompt_leaks():
    for leak in (
        "请用简体中文转写。",
        "以下是简体中文的普通话对话",
        "以下是简体中文普通话唤醒对话",
        "以下是简体中文",
        "普通话对话",
        "请用简体中文",
        "以下是简体中文的普通话对话，请用简体中文转写。",
        "以下是简体中文普通话唤醒对话：贾维斯，你好贾维斯，嗨贾维斯。",
        "谢谢观看",
        "",
    ):
        assert _is_continuous_noise(leak) is True, leak
    for real in ("换个女声", "你好", "打开记忆卡片", "切换声音", "今天天气怎么样"):
        assert _is_continuous_noise(real) is False, real


# ---------------------------------------------------------------- FIX 3: real voice switching


def test_resolve_voice_request_exact_gender_and_cycle():
    # Exact names / ids win (case-insensitive).
    assert resolve_voice_request(query="晓晓")["id"] == "zh-CN-XiaoxiaoNeural"
    assert resolve_voice_request(query="云希")["id"] == "zh-CN-YunxiNeural"
    assert resolve_voice_request(voice_id="zh-CN-XiaoxiaoNeural")["gender"] == "female"
    assert resolve_voice_request(query="ethan")["engine"] == "dashscope"
    assert resolve_voice_request(query="Nova")["id"] == "nova"

    # Gender hints (param or natural language).
    assert resolve_voice_request(query="女声", current_voice_id="zh-CN-YunyangNeural")["id"] == "zh-CN-XiaoxiaoNeural"
    assert resolve_voice_request(query="男声", current_voice_id="zh-CN-XiaoxiaoNeural")["id"] == "zh-CN-YunyangNeural"
    assert resolve_voice_request(query="小姐姐")["gender"] == "female"
    assert resolve_voice_request(query="小哥哥")["gender"] == "male"
    assert resolve_voice_request(gender="female", engine="dashscope", current_voice_id="Ethan")["id"] == "Cherry"

    # Repeated "再换个女声" cycles 晓晓 -> 晓伊 -> 晓北 -> 晓晓 deterministically.
    cur = "zh-CN-XiaoxiaoNeural"
    seen = []
    for _ in range(3):
        nxt = resolve_voice_request(query="再换个女声", current_voice_id=cur)
        seen.append(nxt["id"])
        cur = nxt["id"]
    assert seen == ["zh-CN-XiaoyiNeural", "zh-CN-liaoning-XiaobeiNeural", "zh-CN-XiaoxiaoNeural"]

    # Generic switch NEVER no-ops on any edge voice.
    for v in VOICE_CATALOG["edge"]:
        nxt = resolve_voice_request(query="换个声音", current_voice_id=v["id"])
        assert nxt["id"] != v["id"] and nxt["engine"] == "edge"
    assert resolve_voice_request(current_voice_id="zh-CN-YunyangNeural")["id"] == "zh-CN-YunxiNeural"
    # A configured paid engine keeps cycling its own catalog.
    assert resolve_voice_request(query="下一个", current_voice_id="Ethan")["engine"] == "dashscope"


def test_voice_settings_set_persists_switches_and_emits(isolated_env: Path):
    store = _make_store(isolated_env, "tools.db")
    executor = SlimToolExecutor(store)
    cb_calls: list[dict] = []
    events: list[dict] = []
    executor.voice_changed_cb = lambda: cb_calls.append(saved_selection())
    executor.hud_emit = lambda payload: events.append(payload)
    try:
        assert executor.check_policy("voice_settings", {"action": "set", "gender": "female"})[0] == "allow"

        out = asyncio.run(executor.execute("voice_settings", {"action": "set", "gender": "female"}))
        assert out.startswith("VOICE_SWITCHED:") and "晓晓" in out and "本轮回复将立即使用新音色播报" in out
        assert setup_store.read()["voice_id"] == "zh-CN-XiaoxiaoNeural"
        assert setup_store.read()["voice_engine"] == "edge"
        assert saved_selection() == {"engine": "edge", "voice_id": "zh-CN-XiaoxiaoNeural"}
        # Callback fired BEFORE the tool returned, already seeing the persisted new voice.
        assert len(cb_calls) == 1 and cb_calls[0]["voice_id"] == "zh-CN-XiaoxiaoNeural"
        assert events == [{
            "type": "voice_changed", "engine": "edge", "voice_id": "zh-CN-XiaoxiaoNeural",
            "name": "晓晓", "style": "温暖自然女声",
        }]

        # Tts hot-swap reflects the new voice immediately (no stale cache).
        tts = Tts(str(isolated_env / "dummy.onnx"))
        assert tts.engine == "edge" and tts._edge_voice == "zh-CN-XiaoxiaoNeural"
        tts.apply_selection(saved_selection())
        assert tts._edge_voice == "zh-CN-XiaoxiaoNeural"

        # list returns the current voice + full catalog with genders and free edge highlights.
        listing = json.loads(asyncio.run(executor.execute("voice_settings", {"action": "list"})))
        assert listing["current"]["id"] == "zh-CN-XiaoxiaoNeural"
        assert len(listing["voices"]) == 14
        assert all("gender" in v for v in listing["voices"])
        assert any(v["free"] and v["name"] == "云扬" and v["gender"] == "male" for v in listing["voices"])

        # A second request cycles to the NEXT female voice, persisted through the same path.
        out2 = asyncio.run(executor.execute("voice_settings", {"action": "set", "query": "再换个女声"}))
        assert "晓伊" in out2 and saved_selection()["voice_id"] == "zh-CN-XiaoyiNeural"
    finally:
        store.close()


def test_voice_switch_applies_to_same_turn_streaming_tts(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    """The confirmation clause of the VERY turn that called voice_settings is spoken in the NEW voice."""
    store = _make_store(isolated_env, "live.db")
    executor = SlimToolExecutor(store)

    class VoiceSwitchGateway:
        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, config, messages, tools, *, temperature=0.25):
            self.calls += 1
            if self.calls == 1:
                yield {"type": "delta", "text": "好的，"}
                yield {"type": "tool_call_start", "index": 0, "id": "c1", "name": "voice_settings"}
                yield {"type": "tool_call_delta", "index": 0, "arguments": json.dumps({"action": "set", "gender": "female"})}
                yield {"type": "finish", "reason": "tool_calls"}
            else:
                yield {"type": "delta", "text": "已切换为晓晓，本轮回复就用新音色播报。"}
                yield {"type": "finish", "reason": "stop"}

    core = SlimAgentCore(store=store, tools=executor, model_gateway=VoiceSwitchGateway(), provider=TEST_PROVIDER)  # type: ignore[arg-type]
    bridge = HudBridge(
        "http://127.0.0.1:8101", "tok", slim_core=core, slim_mode=True,
        schedule_store=schedule_weather.HudScheduleStore(isolated_env / "sched.json"),
    )
    # Lazy TTS already exists from an earlier turn (free male default) — the hot-swap path must update it.
    bridge._lazy_tts = Tts(str(isolated_env / "dummy.onnx"))
    assert bridge._lazy_tts._edge_voice == "zh-CN-YunyangNeural"
    assert executor.voice_changed_cb == bridge.refresh_voice_selection  # wired in HudBridge.__init__

    timeline: list[tuple] = []
    orig_cb = executor.voice_changed_cb

    def spy_cb() -> None:
        timeline.append(("switch", saved_selection()["voice_id"]))
        orig_cb()

    executor.voice_changed_cb = spy_cb

    def fake_edge(self_tts: Tts, text: str) -> bytes:
        timeline.append(("synth", self_tts._edge_voice, text))
        return b"ID3fake-mp3"

    monkeypatch.setattr(Tts, "_edge", fake_edge)

    bcast: list[dict] = []
    orig_broadcast = bridge.broadcast

    async def spy_broadcast(msg: dict) -> None:
        bcast.append(msg)
        await orig_broadcast(msg)

    bridge.broadcast = spy_broadcast  # type: ignore[method-assign]

    class DummyWs:
        def __init__(self) -> None:
            self.sent: list[dict] = []

        async def send_text(self, raw: str) -> None:
            self.sent.append(json.loads(raw))

    ws = DummyWs()
    reply = asyncio.run(bridge.handle_user_text("换个女声", speak_audio=True, target_ws=ws, voice_gen=bridge._voice_gen))  # type: ignore[arg-type]
    try:
        assert "晓晓" in reply
        assert saved_selection()["voice_id"] == "zh-CN-XiaoxiaoNeural"
        assert bridge._lazy_tts._edge_voice == "zh-CN-XiaoxiaoNeural"

        # The confirmation clause was synthesized AFTER the switch and used the NEW voice.
        switch_idx = next(i for i, e in enumerate(timeline) if e[0] == "switch")
        assert timeline[switch_idx][1] == "zh-CN-XiaoxiaoNeural"
        final_synths = [e for e in timeline[switch_idx + 1:] if e[0] == "synth" and "已切换为晓晓" in e[2]]
        assert final_synths and all(e[1] == "zh-CN-XiaoxiaoNeural" for e in final_synths)

        assert any(m.get("type") == "tts_audio" for m in ws.sent)
        assert any(m.get("type") == "voice_changed" and m.get("voice_id") == "zh-CN-XiaoxiaoNeural" for m in bcast)
        # The turn (with its voice-switch confirmation) landed in session history for follow-ups.
        hist = json.dumps(store.recent_messages(bridge._tab("default").session_id), ensure_ascii=False)
        assert "换个女声" in hist and "晓晓" in hist
    finally:
        store.close()


# ---------------------------------------------------------------- FIX 1/3: prompt hardening


def test_spoken_and_engineer_prompts_hardened():
    spoken = _spoken_prompt()
    assert "男声播报" not in spoken
    assert "语音播报并在字幕卡展示" in spoken
    assert "voice_settings" in spoken and "绝不允许未调用工具就口头说" in spoken
    assert "[回复到此处被用户语音打断]" in spoken
    assert "2–4 句" in spoken
    engineer = _engineer_prompt()
    assert "voice_settings" in engineer and "绝不允许未调用工具就口头声称" in engineer
