"""Offline unit tests: SenseVoiceSmall default ASR + iPhone 13 Pro Max HUD browser window.

Covers (no network, no real model, no real browser):
1. SenseVoiceAsr: metadata-tag cleanup, 16kHz resampling, <0.1s guard, lazy int8 load;
2. default_local_asr engine routing (SenseVoice over whisper, explicit opt-out, hint);
3. voice service transcribe_pcm policy (dashscope only with a key; sensevoice straight local);
4. scripts/download_sensevoice.py target layout + skip-if-present;
5. SlimToolExecutor._exec_browser: mobile 428×926 viewport, loading/frame hud_browser
   emissions, screenshot pruning (<=15), click_xy/scroll/back/reload/set_mode/close;
6. HudBridge.handle_client_message browser_interact dispatch (WS + SSE twin) & safety;
7. hud_ui open_browser_view / close_browser_view support.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import services.voice.asr as asr_mod
from services.hud import slim_tools
from services.hud.bridge import HudBridge, _SseHudClient
from services.hud.slim_memory import SlimStore
from services.hud.slim_tools import SlimToolExecutor, build_openai_tools
from services.voice.asr import Asr, SenseVoiceAsr, default_local_asr

REPO = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- SenseVoiceAsr


class _FakeStream:
    def __init__(self) -> None:
        self.result = SimpleNamespace(text="")
        self.rate: int | None = None
        self.samples: np.ndarray | None = None

    def accept_waveform(self, rate: int, samples) -> None:
        self.rate = rate
        self.samples = np.asarray(samples, dtype=np.float32)


class _FakeRec:
    def __init__(self, text: str) -> None:
        self._text = text
        self.streams: list[_FakeStream] = []

    def create_stream(self) -> _FakeStream:
        s = _FakeStream()
        self.streams.append(s)
        return s

    def decode_stream(self, stream: _FakeStream) -> None:
        stream.result.text = self._text


def _pcm(seconds: float, rate: int = 16000, freq: float = 220.0) -> bytes:
    t = np.arange(int(seconds * rate)) / rate
    return (np.sin(2 * np.pi * freq * t) * 12000).astype(np.int16).tobytes()


def test_sensevoice_strips_metadata_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    a = SenseVoiceAsr("/nonexistent")
    raw = "<|zh|><|NEUTRAL|><|Speech|><|withitn|>你好贾维斯，打开浏览器访问百度。"
    rec = _FakeRec(raw)
    monkeypatch.setattr(a, "_ensure", lambda: rec)
    assert a.transcribe_pcm16(_pcm(0.5)) == "你好贾维斯，打开浏览器访问百度。"
    # other languages / emotions / ITN-off variants are stripped too
    rec._text = "<|en|><|ANGRY|><|Speech|><|woitn|>  hello jarvis  "
    assert a.transcribe_pcm16(_pcm(0.5)) == "hello jarvis"
    rec._text = "<|zh|><|EMO_UNKNOWN|><|BGM|><|withitn|>"
    assert a.transcribe_pcm16(_pcm(0.5)) == ""


def test_sensevoice_resamples_to_16k_float32(monkeypatch: pytest.MonkeyPatch) -> None:
    a = SenseVoiceAsr("/nonexistent")
    rec = _FakeRec("测试")
    monkeypatch.setattr(a, "_ensure", lambda: rec)
    a.transcribe_pcm16(_pcm(0.4, rate=8000), 8000)
    s = rec.streams[-1]
    assert s.rate == 16000
    assert abs(len(s.samples) - 6400) <= 2
    assert s.samples.dtype == np.float32
    assert float(np.max(np.abs(s.samples))) <= 1.0
    a.transcribe_pcm16(_pcm(0.3, rate=48000), 48000)
    assert abs(len(rec.streams[-1].samples) - 4800) <= 2


def test_sensevoice_short_audio_guard_stays_lazy(monkeypatch: pytest.MonkeyPatch) -> None:
    a = SenseVoiceAsr("/nonexistent")

    def _boom():
        raise AssertionError("model must not load for <0.1s audio")

    monkeypatch.setattr(a, "_ensure", _boom)
    assert a.transcribe_pcm16(np.zeros(1599, dtype=np.int16).tobytes()) == ""
    assert a.transcribe_pcm16(b"") == ""
    # 0.05s @8kHz resamples to 800 samples (<1600): still guarded, model stays lazy
    assert a.transcribe_pcm16(_pcm(0.05, rate=8000), 8000) == ""


def test_sensevoice_lazy_load_prefers_int8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = tmp_path / "sv"
    d.mkdir()
    (d / "model.int8.onnx").write_bytes(b"int8")
    (d / "model.onnx").write_bytes(b"fp32")
    (d / "tokens.txt").write_text("a\n", encoding="utf-8")
    captured: dict = {}

    class _Factory:
        @staticmethod
        def from_sense_voice(**kw):
            captured.update(kw)
            return _FakeRec("ok")

    monkeypatch.setitem(sys.modules, "sherpa_onnx", SimpleNamespace(OfflineRecognizer=_Factory))
    a = SenseVoiceAsr(str(d), num_threads=2)
    a._ensure()
    assert captured["model"].endswith("model.int8.onnx")
    assert captured["tokens"].endswith("tokens.txt")
    assert captured["language"] == "auto" and captured["use_itn"] is True
    assert captured["provider"] == "cpu" and captured["debug"] is False
    assert captured["num_threads"] == 2
    # fp32 fallback when int8 is absent
    (d / "model.int8.onnx").unlink()
    b = SenseVoiceAsr(str(d))
    b._ensure()
    assert captured["model"].endswith("model.onnx")


# ---------------------------------------------------------------- engine routing


@pytest.fixture(autouse=True)
def _clean_asr_env(monkeypatch: pytest.MonkeyPatch):
    for key in ("ATLAS_ASR_ENGINE", "ATLAS_SENSEVOICE_DIR", "DASHSCOPE_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(asr_mod, "_SENSEVOICE_HINT_SHOWN", False)
    yield


def test_default_local_asr_prefers_sensevoice(tmp_path: Path) -> None:
    (tmp_path / "models" / "sense-voice-small").mkdir(parents=True)
    (tmp_path / "models" / "faster-whisper-small").mkdir(parents=True)
    eng = default_local_asr(tmp_path)
    assert isinstance(eng, SenseVoiceAsr)
    assert eng._model_dir == str(tmp_path / "models" / "sense-voice-small")


def test_default_local_asr_whisper_explicit_optin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "models" / "sense-voice-small").mkdir(parents=True)
    (tmp_path / "models" / "faster-whisper-small").mkdir(parents=True)
    monkeypatch.setenv("ATLAS_ASR_ENGINE", "whisper")
    assert isinstance(default_local_asr(tmp_path), Asr)


def test_default_local_asr_falls_back_with_one_time_hint(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    (tmp_path / "models" / "faster-whisper-small").mkdir(parents=True)
    assert isinstance(default_local_asr(tmp_path), Asr)
    out = capsys.readouterr().out
    assert "download_sensevoice.py" in out
    default_local_asr(tmp_path)
    assert capsys.readouterr().out == ""  # hint printed exactly once


def test_default_local_asr_env_dir_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom = tmp_path / "elsewhere" / "sv"
    custom.mkdir(parents=True)
    monkeypatch.setenv("ATLAS_SENSEVOICE_DIR", str(custom))
    eng = default_local_asr(tmp_path)
    assert isinstance(eng, SenseVoiceAsr) and eng._model_dir == str(custom)


def test_default_local_asr_missing_both_defaults_sensevoice(tmp_path: Path) -> None:
    eng = default_local_asr(tmp_path)
    assert isinstance(eng, SenseVoiceAsr)  # lazy load raises a helpful error later


def test_transcribe_pcm_sensevoice_engine_skips_dashscope(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.voice import service

    monkeypatch.setenv("ATLAS_ASR_ENGINE", "sensevoice")
    monkeypatch.setattr(service, "_read_key", lambda: "unit-test-key")
    cloud_calls: list[int] = []
    monkeypatch.setattr(service, "dashscope_transcribe", lambda *a: cloud_calls.append(1) or "cloud")
    fake = SimpleNamespace(transcribe_pcm16=lambda pcm, sr, lang: "local")
    assert service.transcribe_pcm(fake, b"", 16000) == "local"
    assert cloud_calls == []


def test_transcribe_pcm_dashscope_only_when_key_present(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.voice import service

    monkeypatch.delenv("ATLAS_ASR_ENGINE", raising=False)  # default "dashscope"
    fake = SimpleNamespace(transcribe_pcm16=lambda pcm, sr, lang: "local")
    monkeypatch.setattr(service, "_read_key", lambda: "")
    assert service.transcribe_pcm(fake, b"", 16000) == "local"  # no key -> no cloud attempt
    monkeypatch.setattr(service, "_read_key", lambda: "unit-test-key")
    monkeypatch.setattr(service, "dashscope_transcribe", lambda *a: "cloud")
    assert service.transcribe_pcm(fake, b"", 16000) == "cloud"

    def _boom(*a):
        raise RuntimeError("cloud down")

    monkeypatch.setattr(service, "dashscope_transcribe", _boom)
    assert service.transcribe_pcm(fake, b"", 16000) == "local"  # seamless local fallback


# ---------------------------------------------------------------- downloader layout


def _load_downloader():
    path = REPO / "scripts" / "download_sensevoice.py"
    spec = importlib.util.spec_from_file_location("download_sensevoice", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_downloader_target_layout_and_skip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_downloader()
    monkeypatch.setenv("ATLAS_SENSEVOICE_DIR", str(tmp_path / "custom"))
    assert mod._default_dest() == tmp_path / "custom"
    monkeypatch.delenv("ATLAS_SENSEVOICE_DIR")
    assert mod._default_dest() == mod.REPO_ROOT / "models" / "sense-voice-small"
    assert set(mod.WANTED) == {"model.int8.onnx", "tokens.txt"}
    assert mod.GITHUB_TARBALL.startswith("https://github.com/k2-fsa/sherpa-onnx/releases/")
    assert any("hf-mirror.com" in u for u in mod.FILE_MIRRORS)

    d = tmp_path / "dest"
    d.mkdir()
    for name in mod.WANTED:  # sparse files meeting the non-empty minimums
        with open(d / name, "wb") as fh:
            fh.truncate(mod.MIN_BYTES[name] + 16)
    assert mod._present(d)
    assert mod.main(["--dest", str(d)]) == 0  # already present -> zero network
    (d / "tokens.txt").unlink()
    assert not mod._present(d)


# ---------------------------------------------------------------- browser executor


@pytest.fixture
def browser_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ATLAS_SETUP_FILE", str(tmp_path / "setup.json"))
    monkeypatch.setenv("ATLAS_DATA_SERVICES_ROOT", str(tmp_path / "data-services"))
    (tmp_path / "home").mkdir()
    shots = tmp_path / "shots"
    shots.mkdir()
    monkeypatch.setattr(slim_tools, "SCREENSHOT_DIR", shots)
    store = SlimStore(tmp_path / "slim.db", legacy_memory_db=None,
                      home_dir=tmp_path / "home", enable_background_embed=False)
    fake_ab = tmp_path / "agent-browser"
    fake_ab.write_text("#!/bin/sh\n", encoding="utf-8")
    executor = SlimToolExecutor(store, agent_browser_bin=str(fake_ab))
    calls: list[list[str]] = []

    def fake_run_ab(args: list[str], timeout: float = 35.0) -> tuple[int, str]:
        calls.append(list(args))
        if args[0] == "screenshot":
            Path(args[-1]).write_bytes(b"\xff\xd8fake-jpeg-bytes")
            return 0, f"saved {args[-1]}"
        if args[0] == "get" and args[1] == "url":
            return 0, "https://www.baidu.com/"
        if args[0] == "get" and args[1] == "title":
            return 0, "百度一下，你就知道"
        if args[0] == "open":
            return 0, "✓ Opened"
        if args[0] == "snapshot":
            return 0, '- textbox "搜索" [ref=e1]'
        return 0, "OK"

    monkeypatch.setattr(executor, "_run_ab", fake_run_ab)
    events: list[dict] = []
    executor.hud_emit = lambda payload: events.append(payload)
    yield SimpleNamespace(executor=executor, calls=calls, events=events, shots=shots, store=store)
    store.close()


def _frames(events: list[dict]) -> list[dict]:
    return [e for e in events if e.get("type") == "hud_browser" and e.get("action") == "frame"]


def test_browser_open_mobile_viewport_loading_and_frame(browser_env) -> None:
    ex, calls, events = browser_env.executor, browser_env.calls, browser_env.events
    out = asyncio.run(ex.execute("browser_control", {"action": "open", "url": "https://www.baidu.com"}))
    assert "[ref=e1]" in out
    # mobile viewport applied BEFORE open (iPhone 13 Pro Max 428×926 @2x) + iPhone UA
    assert calls[0] == ["set", "viewport", "428", "926", "2"]
    assert calls[1][0:2] == ["set", "headers"] and "iPhone" in calls[1][2]
    assert calls[2] == ["open", "https://www.baidu.com"]
    # loading shimmer emitted first, then the live frame
    assert events[0] == {"type": "hud_browser", "action": "loading",
                         "url": "https://www.baidu.com", "mode": "mobile"}
    frames = _frames(events)
    assert len(frames) == 1
    f = frames[0]
    assert f["url"] == "https://www.baidu.com/" and f["title"] == "百度一下，你就知道"
    assert f["viewport"] == {"width": 428, "height": 926}
    assert f["mode"] == "mobile" and f["loading"] is False
    assert f["image_url"].startswith("/hud-shots/browser_") and f["image_url"].endswith(".jpg")
    assert (browser_env.shots / Path(f["image_url"]).name).is_file()


def test_browser_frame_pruning_keeps_15(browser_env) -> None:
    shots = browser_env.shots
    for i in range(20):
        p = shots / f"browser_{1000 + i}.jpg"
        p.write_bytes(b"x")
        os.utime(p, (1000 + i, 1000 + i))
    asyncio.run(browser_env.executor.execute("browser_control", {"action": "open", "url": "https://example.com"}))
    remaining = list(shots.glob("browser_*"))
    assert len(remaining) <= 15
    assert all(int(p.stem.split("_")[1]) >= 1006 for p in remaining)  # newest kept


def test_browser_click_xy_scroll_back_reload(browser_env) -> None:
    ex, calls, events = browser_env.executor, browser_env.calls, browser_env.events
    asyncio.run(ex.execute("browser_control", {"action": "open", "url": "https://example.com"}))
    calls.clear()
    events.clear()

    out = asyncio.run(ex.execute("browser_control", {"action": "click_xy", "x": 214, "y": 300}))
    assert "214" in out and "(214, 300)" in out
    assert ["mouse", "move", "214.0", "300.0"] in calls
    assert ["mouse", "down"] in calls and ["mouse", "up"] in calls
    assert len(_frames(events)) == 1

    calls.clear()
    asyncio.run(ex.execute("browser_control", {"action": "scroll", "delta_y": -300}))
    assert ["scroll", "up", "300"] in calls

    events.clear()
    asyncio.run(ex.execute("browser_control", {"action": "back"}))
    assert events[0]["action"] == "loading" and len(_frames(events)) == 1
    assert ["back"] in calls

    events.clear()
    asyncio.run(ex.execute("browser_control", {"action": "reload"}))
    assert events[0]["action"] == "loading" and len(_frames(events)) == 1
    assert ["reload"] in calls

    # invalid coordinates are rejected without touching the browser
    calls.clear()
    bad = asyncio.run(ex.execute("browser_control", {"action": "click_xy", "x": "abc", "y": 1}))
    assert bad.startswith("ERROR") and calls == []


def test_browser_set_mode_and_close(browser_env) -> None:
    ex, calls, events = browser_env.executor, browser_env.calls, browser_env.events
    asyncio.run(ex.execute("browser_control", {"action": "open", "url": "https://example.com"}))
    calls.clear()
    events.clear()

    out = asyncio.run(ex.execute("browser_control", {"action": "set_mode", "mode": "desktop"}))
    assert "1280×800" in out
    assert ["set", "viewport", "1280", "800", "1"] in calls
    assert calls[1] == ["set", "headers", "{}"]  # desktop clears the mobile UA
    f = _frames(events)[-1]
    assert f["mode"] == "desktop" and f["viewport"] == {"width": 1280, "height": 800}

    bad = asyncio.run(ex.execute("browser_control", {"action": "set_mode", "mode": "tablet"}))
    assert bad.startswith("ERROR")

    events.clear()
    asyncio.run(ex.execute("browser_control", {"action": "close"}))
    assert {"type": "hud_browser", "action": "close"} in events
    assert ex._browser_open is False and ex._viewport_applied is None


def test_browser_open_ssrf_blocked(browser_env) -> None:
    ex, calls = browser_env.executor, browser_env.calls
    for url in ("http://169.254.169.254/latest", "http://127.0.0.1:8109/", "file:///etc/passwd"):
        out = asyncio.run(ex.execute("browser_control", {"action": "open", "url": url}))
        assert out.startswith("ERROR"), url
    assert not any(c[0] == "open" for c in calls)


def test_browser_async_hud_emit_from_worker_thread(browser_env) -> None:
    """hud_emit may be a coroutine (the real bridge): it must be scheduled back on the loop."""
    ex = browser_env.executor
    got: list[dict] = []

    async def emit(payload):
        got.append(payload)

    ex.hud_emit = emit

    async def scenario():
        await ex.execute("browser_control", {"action": "open", "url": "https://example.com"})
        await asyncio.sleep(0.05)  # let run_coroutine_threadsafe land

    asyncio.run(scenario())
    assert any(e.get("action") == "loading" for e in got)
    assert any(e.get("action") == "frame" for e in got)


def test_hud_ui_browser_view_actions_and_tool_enums(browser_env) -> None:
    ex, events = browser_env.executor, browser_env.events
    out = asyncio.run(ex.execute("hud_ui", {"action": "open_browser_view"}))
    assert "open_browser_view" in out
    assert {"type": "hud_ui", "action": "open_browser_view"} in events
    asyncio.run(ex.execute("hud_ui", {"action": "close_browser_view"}))
    assert {"type": "hud_ui", "action": "close_browser_view"} in events

    tools = {t["function"]["name"]: t["function"] for t in build_openai_tools()}
    hud_actions = tools["hud_ui"]["parameters"]["properties"]["action"]["enum"]
    assert "open_browser_view" in hud_actions and "close_browser_view" in hud_actions
    browser_actions = tools["browser_control"]["parameters"]["properties"]["action"]["enum"]
    for act in ("click_xy", "set_mode", "back", "forward", "reload", "type"):
        assert act in browser_actions
    props = tools["browser_control"]["parameters"]["properties"]
    assert "x" in props and "y" in props and "mode" in props and "delta_y" in props


# ---------------------------------------------------------------- bridge dispatch


@pytest.fixture
def bridge_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ATLAS_SETUP_FILE", str(tmp_path / "setup.json"))
    monkeypatch.setenv("ATLAS_DATA_SERVICES_ROOT", str(tmp_path / "data-services"))
    (tmp_path / "home").mkdir()
    executed: list[tuple[str, dict]] = []

    async def fake_execute(name: str, args: dict) -> str:
        executed.append((name, args))
        return "ok"

    stub_core = SimpleNamespace(
        tools=SimpleNamespace(execute=fake_execute),
        store=SimpleNamespace(get_or_create_active_session=lambda tid: "ses_test"),
    )
    bridge = HudBridge("http://127.0.0.1:9", "tok", slim_core=stub_core, slim_mode=True)
    yield SimpleNamespace(bridge=bridge, executed=executed)


async def _dispatch(bridge: HudBridge, msg: dict) -> None:
    await bridge.handle_client_message(_SseHudClient(), msg)
    await asyncio.sleep(0.03)  # let the spawned task run


def test_bridge_browser_interact_open_prefixes_https(bridge_env) -> None:
    asyncio.run(_dispatch(bridge_env.bridge, {"type": "browser_interact", "action": "open", "url": "baidu.com"}))
    assert bridge_env.executed == [("browser_control", {"action": "open", "url": "https://baidu.com"})]


def test_bridge_browser_interact_gestures(bridge_env) -> None:
    b, ex = bridge_env.bridge, bridge_env.executed
    asyncio.run(_dispatch(b, {"type": "browser_interact", "action": "click_xy", "x": "214.5", "y": 300}))
    asyncio.run(_dispatch(b, {"type": "browser_interact", "action": "scroll", "delta_y": 420}))
    asyncio.run(_dispatch(b, {"type": "browser_interact", "action": "back"}))
    asyncio.run(_dispatch(b, {"type": "browser_interact", "action": "forward"}))
    asyncio.run(_dispatch(b, {"type": "browser_interact", "action": "reload"}))
    asyncio.run(_dispatch(b, {"type": "browser_interact", "action": "set_mode", "mode": "desktop"}))
    asyncio.run(_dispatch(b, {"type": "browser_interact", "action": "close"}))
    assert [a["action"] for _, a in ex] == ["click_xy", "scroll", "back", "forward", "reload", "set_mode", "close"]
    assert ex[0][1]["x"] == 214.5 and ex[0][1]["y"] == 300.0
    assert ex[1][1]["delta_y"] == 420.0


def test_bridge_browser_interact_rejects_unsafe_and_invalid(bridge_env) -> None:
    b, ex = bridge_env.bridge, bridge_env.executed
    asyncio.run(_dispatch(b, {"type": "browser_interact", "action": "rm_rf"}))
    asyncio.run(_dispatch(b, {"type": "browser_interact", "action": "click_xy", "x": "abc", "y": 1}))
    asyncio.run(_dispatch(b, {"type": "browser_interact", "action": "set_mode", "mode": "tablet"}))
    asyncio.run(_dispatch(b, {"type": "browser_interact", "action": "open", "url": ""}))
    assert ex == []


def test_bridge_browser_interact_ssrf_blocked_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real executor behind the bridge: loopback/metadata URLs never reach agent-browser."""
    monkeypatch.setenv("ATLAS_SETUP_FILE", str(tmp_path / "setup.json"))
    monkeypatch.setenv("ATLAS_DATA_SERVICES_ROOT", str(tmp_path / "data-services"))
    (tmp_path / "home").mkdir()
    shots = tmp_path / "shots"
    shots.mkdir()
    monkeypatch.setattr(slim_tools, "SCREENSHOT_DIR", shots)
    store = SlimStore(tmp_path / "slim.db", legacy_memory_db=None,
                      home_dir=tmp_path / "home", enable_background_embed=False)
    fake_ab = tmp_path / "agent-browser"
    fake_ab.write_text("#!/bin/sh\n", encoding="utf-8")
    executor = SlimToolExecutor(store, agent_browser_bin=str(fake_ab))
    calls: list[list[str]] = []
    monkeypatch.setattr(executor, "_run_ab", lambda args, timeout=35.0: (calls.append(list(args)) or (0, "OK")))
    stub_core = SimpleNamespace(tools=executor,
                                store=SimpleNamespace(get_or_create_active_session=lambda tid: "ses_test"))
    bridge = HudBridge("http://127.0.0.1:9", "tok", slim_core=stub_core, slim_mode=True)
    try:
        asyncio.run(_dispatch(bridge, {"type": "browser_interact", "action": "open", "url": "http://127.0.0.1:8109/"}))
        asyncio.run(_dispatch(bridge, {"type": "browser_interact", "action": "open", "url": "http://169.254.169.254/"}))
        assert not any(c[0] == "open" for c in calls)
    finally:
        store.close()


def test_bridge_browser_interact_ignored_outside_slim_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLAS_SETUP_FILE", str(tmp_path / "setup.json"))
    monkeypatch.setenv("ATLAS_DATA_SERVICES_ROOT", str(tmp_path / "data-services"))
    bridge = HudBridge("http://127.0.0.1:9", "tok", slim_mode=False)
    asyncio.run(_dispatch(bridge, {"type": "browser_interact", "action": "open", "url": "https://example.com"}))
    # no slim core -> nothing executed, nothing raised