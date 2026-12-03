"""Voice WS edge: the additive coordinator path next to the legacy utterance path.

Subject: ``services/voice/service.py``. Two contracts live here:

1. BACKWARD COMPATIBILITY (the point of this file): the legacy ``utterance`` /
   ``barge_in`` / ``ping`` messages still produce exactly the same message
   sequence/state strings as before the additive change, with every seam
   injected (fake ASR/TTS/Brain) so no audio, model, network or socket is real.
2. The NEW opt-in message types ``utterance_turn`` / ``turn_interrupt`` route
   an utterance through ``VoiceTurnService`` (``VoiceTurnCoordinator`` over the
   same seams + the Brain) and emit its frozen ``TurnResult``.

No real audio is ever produced: the client sends base64 of a fake PCM16
placeholder and the fake stages answer fixed text/bytes.
"""
from __future__ import annotations

import base64
import inspect
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

import services.voice.service as voice_service
from services.voice.engines import FakeAsr, FakeTts
from services.voice.pipeline import VoicePipeline
from services.voice.service import create_app
from services.voice.turn_service import VoiceTurnService

AUDIO = b"\x00\x01" * 160  # fake PCM16 placeholder — never decoded or played
AUDIO_B64 = base64.b64encode(AUDIO).decode("ascii")
STRICT_ENV = "ATLAS_ASR_ENGINE"  # keep the legacy ASR policy on the local engine


# ---------------------------------------------------------------------------
# Test doubles (service.py's seams: Asr.transcribe_pcm16 / Tts.synth / Brain)
# ---------------------------------------------------------------------------

class FakeServiceAsr:
    """The edge's Asr seam: fixed transcript, records (pcm, rate, language)."""

    def __init__(self, text: str = "开灯") -> None:
        self.text = text
        self.calls: list[tuple[bytes, int, str]] = []

    def transcribe_pcm16(self, pcm: bytes, sample_rate: int = 16000,
                         language: str = "zh") -> str:
        self.calls.append((pcm, sample_rate, language))
        return self.text


class FakeServiceTts:
    """The edge's Tts seam: fixed audio, records synth/synth_wav calls."""

    def __init__(self, audio: bytes = b"WAV-BYTES", sample_rate: int = 24000) -> None:
        self.audio = audio
        self.sample_rate = sample_rate
        self.engine = "local"  # keeps the edge on the non-streaming branch
        self.synth_calls: list[str] = []
        self.wav_calls: list[str] = []

    def synth(self, text: str) -> tuple[bytes, int]:
        self.synth_calls.append(text)
        return self.audio, self.sample_rate

    def synth_wav(self, text: str) -> tuple[bytes, int]:
        self.wav_calls.append(text)
        return self.audio, self.sample_rate


class FakeBrain:
    """Recording stand-in for brain.Brain (no gateway, no token, no network)."""

    def __init__(self, reply: str = "好的，已开灯", state: str = "succeeded",
                 block_until_stopped: bool = False) -> None:
        self.reply = reply
        self.state = state
        self.block_until_stopped = block_until_stopped
        self.created: list[dict] = []
        self.waited: list[dict] = []
        self.remembered: list[tuple[str, str]] = []
        self.cancelled: list[str] = []
        self.entered = threading.Event()

    def create_run(self, transcript: str, *, allowed_tools=None) -> dict:
        self.created.append({"transcript": transcript,
                             "allowed_tools": list(allowed_tools or [])})
        return {"run_id": "run_1", "error": None}

    def wait_reply(self, run_id: str, timeout_sec: int = 120, should_stop=None) -> dict:
        self.waited.append({"run_id": run_id, "timeout_sec": timeout_sec})
        self.entered.set()
        if self.block_until_stopped:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if should_stop is not None and should_stop():
                    return {"run_id": run_id, "state": "interrupted",
                            "reply": "", "error": None}
                time.sleep(0.002)
            raise AssertionError("wait_reply was never stopped by a barge-in")
        if self.state in ("interrupted", "cancelled", "failed", "timeout"):
            return {"run_id": run_id, "state": self.state, "reply": "", "error": None}
        return {"run_id": run_id, "state": self.state, "reply": self.reply,
                "error": None}

    def remember(self, user_text: str, reply: str) -> None:
        self.remembered.append((user_text, reply))

    def cancel(self, run_id: str) -> None:
        self.cancelled.append(run_id)


# ---------------------------------------------------------------------------
# Helpers (bounded WS receive: a missing message fails fast instead of hanging)
# ---------------------------------------------------------------------------

def _recv(ws, timeout: float = 10.0) -> dict:
    box: dict = {}

    def run() -> None:
        try:
            box["msg"] = ws.receive_json()
        except Exception as exc:  # noqa: BLE001 - reported below
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise AssertionError(f"timed out after {timeout}s waiting for a WS message")
    if "error" in box:
        raise AssertionError(f"WS receive failed: {box['error']!r}")
    return box["msg"]


def _recv_many(ws, count: int) -> list[dict]:
    return [_recv(ws) for _ in range(count)]


def _wait_for(predicate, label: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError(f"timed out waiting for {label}")


def _connect(app: FastAPI) -> TestClient:
    return TestClient(app)


def _open(client: TestClient):
    return client.websocket_connect("/ws/voice-media")


def _edge(**injected):
    """create_app over fake seams; returns (app, asr, tts, brain)."""
    asr = injected.pop("asr", None) or FakeServiceAsr()
    tts = injected.pop("tts", None) or FakeServiceTts()
    brain = injected.pop("brain", None) or FakeBrain()
    return create_app(asr=asr, tts=tts, brain=brain, **injected), asr, tts, brain


def _assert_legacy_sequence(messages: list[dict], asr, tts, brain) -> None:
    """The pre-change legacy utterance wire sequence, byte for byte."""
    assert [m["type"] for m in messages] == [
        "state", "stt", "reply", "state", "audio", "state"]
    assert messages[0]["state"] == "thinking"
    assert messages[0]["generation"] == 1
    assert messages[1] == {"type": "stt", "text": "开灯", "generation": 1}
    assert messages[2] == {"type": "reply", "text": "好的，已开灯", "generation": 1}
    assert messages[3]["state"] == "speaking"
    assert messages[4]["sample_rate"] == 24000
    assert base64.b64decode(messages[4]["audio_b64"]) == b"WAV-BYTES"
    assert messages[5] == {"type": "state", "state": "listening", "generation": 1}
    assert asr.calls == [(AUDIO, 16000, "zh")]
    assert tts.wav_calls == ["好的，已开灯"]  # legacy path keeps using synth_wav
    assert brain.created == [{"transcript": "开灯",
                              "allowed_tools": ["memory_search", "memory_save"]}]
    assert brain.remembered == [("开灯", "好的，已开灯")]


# ---------------------------------------------------------------------------
# Backward compatibility: the app factory and the legacy WS path
# ---------------------------------------------------------------------------

def test_create_app_is_still_a_no_argument_uvicorn_factory():
    signature = inspect.signature(create_app)
    params = signature.parameters
    assert params, "create_app should still accept injectable seams"
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in params.values())
    assert all(p.default is None for p in params.values())
    # Calling it exactly like `uvicorn --factory` does must still work and must
    # not touch a model, a gateway or the network.
    app = create_app()
    assert isinstance(app, FastAPI)
    with TestClient(app) as client:
        assert client.get("/health/live").json() == {"status": "ok", "service": "voice"}
        assert client.get("/health/ready").status_code == 200


def test_legacy_utterance_path_is_unchanged(monkeypatch):
    monkeypatch.setenv(STRICT_ENV, "local")
    app, asr, tts, brain = _edge()
    with _connect(app) as client, _open(client) as ws:
        assert _recv(ws) == {"type": "hello", "generation": 1}
        ws.send_json({"type": "utterance", "audio_b64": AUDIO_B64,
                      "sample_rate": 16000})
        messages = _recv_many(ws, 6)

    _assert_legacy_sequence(messages, asr, tts, brain)


def test_legacy_barge_in_and_ping_messages_are_unchanged(monkeypatch):
    monkeypatch.setenv(STRICT_ENV, "local")
    app, asr, tts, brain = _edge()
    with _connect(app) as client, _open(client) as ws:
        assert _recv(ws) == {"type": "hello", "generation": 1}
        ws.send_json({"type": "barge_in"})
        assert _recv(ws) == {"type": "generation", "value": 2}
        assert _recv(ws) == {"type": "state", "state": "listening", "generation": 2}
        ws.send_json({"type": "ping"})
        assert _recv(ws) == {"type": "pong"}

    assert asr.calls == [] and tts.wav_calls == [] and brain.created == []


def test_legacy_path_still_works_after_a_coordinator_turn_on_the_same_socket(monkeypatch):
    monkeypatch.setenv(STRICT_ENV, "local")
    service = VoiceTurnService(VoicePipeline(asr=FakeAsr("开灯"), tts=FakeTts()),
                               lambda text: "协调器回复")
    app, asr, tts, brain = _edge(turn_service=service)
    with _connect(app) as client, _open(client) as ws:
        assert _recv(ws) == {"type": "hello", "generation": 1}
        # NEW path first: its generation bookkeeping must not leak into the edge.
        ws.send_json({"type": "utterance_turn", "text": "你好"})
        coordinated = _recv_many(ws, 6)
        assert [m["type"] for m in coordinated] == [
            "state", "stt", "reply", "audio", "turn_result", "state"]
        # LEGACY path afterwards: still the exact pre-change sequence (gen 1).
        ws.send_json({"type": "utterance", "audio_b64": AUDIO_B64,
                      "sample_rate": 16000})
        legacy = _recv_many(ws, 6)

    _assert_legacy_sequence(legacy, asr, tts, brain)
    assert service.turn_count == 1


def test_transcribe_pcm_keeps_the_legacy_cloud_first_fallback_policy(monkeypatch):
    """Cloud-first ONLY when a DashScope key is present; otherwise straight to local."""
    asr = FakeServiceAsr("本地转写")
    cloud_calls: list[tuple[bytes, int]] = []

    def cloud_ok(pcm: bytes, sample_rate: int) -> str:
        cloud_calls.append((pcm, sample_rate))
        return "云端转写"

    def cloud_down(pcm: bytes, sample_rate: int) -> str:
        raise RuntimeError("no DASHSCOPE_API_KEY")

    monkeypatch.setenv(STRICT_ENV, "dashscope")
    monkeypatch.setattr(voice_service, "dashscope_transcribe", cloud_ok)
    # No key configured: the cloud is never attempted (zero wasted round-trips).
    monkeypatch.setattr(voice_service, "_read_key", lambda: "")
    assert voice_service.transcribe_pcm(asr, AUDIO, 16000) == "本地转写"
    assert cloud_calls == []
    assert asr.calls == [(AUDIO, 16000, "zh")]

    # Key present: cloud answers first, no local work.
    monkeypatch.setattr(voice_service, "_read_key", lambda: "unit-test-key")
    assert voice_service.transcribe_pcm(asr, AUDIO, 16000) == "云端转写"
    assert cloud_calls == [(AUDIO, 16000)]
    assert len(asr.calls) == 1                   # cloud answered: no extra local work

    monkeypatch.setattr(voice_service, "dashscope_transcribe", cloud_down)
    assert voice_service.transcribe_pcm(asr, AUDIO, 8000) == "本地转写"
    assert asr.calls[-1] == (AUDIO, 8000, "zh")  # seamless offline local fallback

    monkeypatch.setenv(STRICT_ENV, "local")
    assert voice_service.transcribe_pcm(asr, AUDIO, 16000) == "本地转写"
    assert asr.calls[-1] == (AUDIO, 16000, "zh")
    assert len(cloud_calls) == 1                 # local mode never tries the cloud


# ---------------------------------------------------------------------------
# The additive coordinator path: utterance_turn
# ---------------------------------------------------------------------------

def test_utterance_turn_text_emits_the_frozen_turn_result(monkeypatch):
    monkeypatch.setenv(STRICT_ENV, "local")
    tts = FakeTts()
    pipeline = VoicePipeline(asr=FakeAsr("开灯"), tts=tts)
    service = VoiceTurnService(
        pipeline, lambda text: {"run_id": "r1", "state": "succeeded",
                                "reply": "好的，已开灯"})
    app, asr, edge_tts, brain = _edge(turn_service=service)

    with _connect(app) as client, _open(client) as ws:
        assert _recv(ws) == {"type": "hello", "generation": 1}
        ws.send_json({"type": "utterance_turn", "text": "  你好  "})
        messages = _recv_many(ws, 6)

    assert [m["type"] for m in messages] == [
        "state", "stt", "reply", "audio", "turn_result", "state"]
    assert messages[0] == {"type": "state", "state": "thinking"}
    assert messages[1]["text"] == "你好"                  # text utterance = transcript
    assert messages[2]["text"] == "好的，已开灯"
    assert messages[3]["generation"] == 1
    assert messages[3]["sample_rate"] == 24000
    result = messages[4]
    assert result["interrupted"] is False
    assert result["generation"] == 1 and result["turn_id"] == "turn_0001"
    assert result["audio_bytes"] == len(b"FAKEAUDIO")
    assert messages[5] == {"type": "state", "state": "idle", "generation": 1}
    # The legacy seams were not used: the coordinator ran its own pipeline.
    assert asr.calls == [] and edge_tts.wav_calls == [] and brain.created == []
    assert tts.calls == ["好的，已开灯"]
    assert service.turn_count == 1


def test_utterance_turn_audio_uses_the_edge_adapters_and_the_brain(monkeypatch):
    monkeypatch.setenv(STRICT_ENV, "local")
    asr = FakeServiceAsr("开灯")
    tts = FakeServiceTts(b"AUDIO-FROM-SYNTH")
    brain = FakeBrain("灯开了")
    app, _, _, _ = _edge(asr=asr, tts=tts, brain=brain)

    with _connect(app) as client, _open(client) as ws:
        assert _recv(ws) == {"type": "hello", "generation": 1}
        ws.send_json({"type": "utterance_turn", "audio_b64": AUDIO_B64,
                      "sample_rate": 8000})
        messages = _recv_many(ws, 6)

    assert [m["type"] for m in messages] == [
        "state", "stt", "reply", "audio", "turn_result", "state"]
    assert asr.calls == [(AUDIO, 8000, "zh")]  # per-utterance rate forwarded
    assert tts.synth_calls == ["灯开了"]        # coordinator uses Tts.synth
    assert tts.wav_calls == []                  # ...not the legacy synth_wav
    assert base64.b64decode(messages[3]["audio_b64"]) == b"AUDIO-FROM-SYNTH"
    assert messages[4]["generation"] == 1
    # The Brain-backed default run_creator ran the frozen create_run path.
    assert brain.created == [{"transcript": "开灯",
                              "allowed_tools": ["memory_search", "memory_save"]}]
    assert brain.remembered == [("开灯", "灯开了")]


def test_malformed_utterance_turn_payload_fails_closed_on_the_socket(monkeypatch):
    monkeypatch.setenv(STRICT_ENV, "local")
    app, asr, tts, brain = _edge()

    with _connect(app) as client, _open(client) as ws:
        assert _recv(ws) == {"type": "hello", "generation": 1}
        ws.send_json({"type": "utterance_turn"})  # neither audio_b64 nor text
        messages = _recv_many(ws, 3)

    assert [m["type"] for m in messages] == ["state", "error", "state"]
    assert messages[1]["code"] == "VALIDATION_FAILED"
    assert messages[2] == {"type": "state", "state": "idle", "generation": 0}
    assert asr.calls == [] and tts.synth_calls == [] and brain.created == []


def test_the_new_path_can_be_switched_off_without_affecting_legacy(monkeypatch):
    monkeypatch.setenv(STRICT_ENV, "local")
    monkeypatch.setenv("ATLAS_VOICE_TURN_COORDINATOR", "0")
    app, asr, tts, brain = _edge()

    with _connect(app) as client, _open(client) as ws:
        assert _recv(ws) == {"type": "hello", "generation": 1}
        ws.send_json({"type": "utterance_turn", "text": "你好"})
        messages = _recv_many(ws, 3)
        assert messages[1]["code"] == "FEATURE_DISABLED"
        # ...while the legacy utterance path is untouched by the switch.
        ws.send_json({"type": "utterance", "audio_b64": AUDIO_B64,
                      "sample_rate": 16000})
        legacy = _recv_many(ws, 6)

    _assert_legacy_sequence(legacy, asr, tts, brain)


# ---------------------------------------------------------------------------
# The additive barge-in path: turn_interrupt
# ---------------------------------------------------------------------------

def test_turn_interrupt_with_no_turn_in_flight_is_a_safe_noop(monkeypatch):
    monkeypatch.setenv(STRICT_ENV, "local")
    app, asr, tts, brain = _edge()

    with _connect(app) as client, _open(client) as ws:
        assert _recv(ws) == {"type": "hello", "generation": 1}
        ws.send_json({"type": "turn_interrupt"})
        messages = _recv_many(ws, 3)

    assert messages[0] == {"type": "generation", "value": 1}
    assert messages[1] == {"type": "state", "state": "listening", "generation": 1}
    assert messages[2] == {"type": "turn_interrupt", "interrupted": False,
                           "generation": 1}
    assert asr.calls == [] and brain.created == []


def test_turn_interrupt_barges_in_a_brain_backed_turn(monkeypatch):
    monkeypatch.setenv(STRICT_ENV, "local")
    brain = FakeBrain(block_until_stopped=True)
    app, asr, tts, _ = _edge(brain=brain)

    with _connect(app) as client, _open(client) as ws:
        assert _recv(ws) == {"type": "hello", "generation": 1}
        ws.send_json({"type": "utterance_turn", "audio_b64": AUDIO_B64,
                      "sample_rate": 16000})
        assert _recv(ws) == {"type": "state", "state": "thinking"}
        _wait_for(brain.entered.is_set, "the brain run poll")
        ws.send_json({"type": "turn_interrupt"})
        messages = _recv_many(ws, 5)
        _wait_for(lambda: brain.cancelled, "the upstream run cancel")

    by_type: dict[str, list[dict]] = {}
    for message in messages:
        by_type.setdefault(message["type"], []).append(message)

    assert by_type["generation"][0] == {"type": "generation", "value": 2}
    assert by_type["turn_interrupt"][0] == {"type": "turn_interrupt",
                                            "interrupted": True, "generation": 2}
    assert by_type["turn_result"][0]["interrupted"] is True
    assert by_type["turn_result"][0]["generation"] == 1
    assert by_type["turn_result"][0]["audio_bytes"] == 0
    # The coordinator rests in listening after a barge-in; every state message
    # that follows the interrupt reports listening.
    assert {m["state"] for m in by_type["state"]} == {"listening"}
    assert brain.cancelled == ["run_1"]   # barge-in cancelled the gateway run
    assert brain.remembered == []         # nothing was spoken, nothing remembered
    assert tts.synth_calls == []