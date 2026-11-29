"""Service-level voice turn (services/voice/turn_service.py).

Subject: ``VoiceTurnService`` — the additive seam that lets the voice service
(and its WS edge) run one utterance through ``turn.py``'s
``VoiceTurnCoordinator`` over the frozen ``VoicePipeline`` seams, with a
Brain-backed ``run_creator`` and a synchronous ``interrupt()`` for barge-in.

Evidence strategy:
- Every stage is a deterministic fake (``engines.FakeAsr`` / ``FakeTts`` or a
  small Recording double) and the reply is an injected ``run_creator``; the
  Brain path is exercised with a ``FakeBrain`` that records create_run /
  wait_reply / cancel / remember. No audio device, network, socket or model is
  ever touched (asserted, and no heavy module is imported).
- Barge-in uses *parked* stages (threading gate / cooperative stop predicate),
  so the generation invalidation is proven instead of raced.
- The message-level backward compatibility of service.py's legacy WS path is
  covered in ``test_service_turn_edge.py``.
"""
from __future__ import annotations

import asyncio
import dataclasses
import os
import subprocess
import sys
import threading
import time

import pytest

import services.voice.turn_service as turn_service
from services.voice.engines import FakeAsr, FakeTts
from services.voice.pipeline import (
    VoiceError,
    VoicePipeline,
    VoiceState,
    VoiceStateMachine,
)
from services.voice.turn import TurnResult
from services.voice.turn_service import (
    CallableAsr,
    CallableTts,
    UtteranceAsr,
    VoiceTurnService,
    parse_utterance,
)

AUDIO = b"\x00\x01" * 160  # fake PCM16 placeholder — never decoded or played
_HEAVY = ("sherpa_onnx", "faster_whisper", "piper", "torch", "onnxruntime", "edge_tts")
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------

class StepClock:
    """Fake clock: every call advances one step (stable ``duration_ms``)."""

    def __init__(self, start: float = 10.0, step: float = 0.25) -> None:
        self.value = start
        self.step = step
        self.calls = 0

    def __call__(self) -> float:
        self.calls += 1
        now = self.value
        self.value += self.step
        return now


class RecordingMachine(VoiceStateMachine):
    """Real machine + the history of accepted edges (illegal edges still raise)."""

    def __init__(self) -> None:
        super().__init__()
        self.history: list[str] = []

    def transition(self, to):
        reached = super().transition(to)
        self.history.append(reached.value)
        return reached


class GatedTts(FakeTts):
    """FakeTts parked on a threading gate (barge-in window during the mouth)."""

    def __init__(self, audio: bytes = b"STALE-PCM", sample_rate: int = 24000) -> None:
        super().__init__(audio, sample_rate)
        self.gate = threading.Event()
        self.entered = threading.Event()

    def synthesize(self, text: str) -> tuple[bytes, int]:
        self.calls.append(text)
        self.entered.set()
        if not self.gate.wait(5.0):
            raise RuntimeError("TTS gate was never released")
        return self.audio, self.sample_rate


class FakeBrain:
    """Recording stand-in for ``services/voice/brain.py``'s Brain.

    ``block_until_stopped`` makes ``wait_reply`` behave like the real poll: it
    keeps polling the coordinator's cooperative stop predicate (a barge-in
    flips it) instead of sleeping a fixed budget.
    """

    def __init__(self, reply: str = "好的，已开灯", state: str = "succeeded",
                 create_error: dict | None = None,
                 block_until_stopped: bool = False) -> None:
        self.reply = reply
        self.state = state
        self.create_error = create_error
        self.block_until_stopped = block_until_stopped
        self.created: list[dict] = []
        self.waited: list[dict] = []
        self.remembered: list[tuple[str, str]] = []
        self.cancelled: list[str] = []
        self.entered = threading.Event()
        self.gate: threading.Event | None = None

    def create_run(self, transcript: str, *, allowed_tools=None) -> dict:
        self.created.append({"transcript": transcript,
                             "allowed_tools": list(allowed_tools or [])})
        if self.create_error is not None:
            return {"run_id": "run_failed", "error": self.create_error}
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
        if self.gate is not None and not self.gate.wait(5.0):
            raise RuntimeError("brain gate was never released")
        if self.state in ("interrupted", "cancelled", "failed", "timeout"):
            return {"run_id": run_id, "state": self.state, "reply": "",
                    "error": None}
        return {"run_id": run_id, "state": self.state, "reply": self.reply,
                "error": None}

    def remember(self, user_text: str, reply: str) -> None:
        self.remembered.append((user_text, reply))

    def cancel(self, run_id: str) -> None:
        self.cancelled.append(run_id)


class FakeServiceAsr:
    """Service-level Asr stand-in (the legacy ``transcribe_pcm16`` shape)."""

    def __init__(self, text: str = "开灯") -> None:
        self.text = text
        self.calls: list[tuple[bytes, int, str]] = []

    def transcribe_pcm16(self, pcm: bytes, sample_rate: int = 16000,
                         language: str = "zh") -> str:
        self.calls.append((pcm, sample_rate, language))
        return self.text


class FakeServiceTts:
    """Service-level Tts stand-in (``synth`` / ``synth_wav`` + engine flag)."""

    def __init__(self, audio: bytes = b"WAV-BYTES", sample_rate: int = 24000) -> None:
        self.audio = audio
        self.sample_rate = sample_rate
        self.engine = "local"
        self.synth_calls: list[str] = []

    def synth(self, text: str) -> tuple[bytes, int]:
        self.synth_calls.append(text)
        return self.audio, self.sample_rate

    def synth_wav(self, text: str) -> tuple[bytes, int]:
        return self.synth(text)


async def _await_until(predicate, label: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"timed out waiting for {label}")


def _pipeline(asr=None, tts=None) -> VoicePipeline:
    return VoicePipeline(asr=FakeAsr("开灯") if asr is None else asr,
                         tts=FakeTts() if tts is None else tts)


def _service(creator=None, *, asr=None, tts=None, pipeline=None, **kwargs):
    """Service over fake stages + an injected reply callable (or a fake brain)."""
    p = pipeline if pipeline is not None else _pipeline(asr, tts)
    if creator is None and "brain" not in kwargs:
        creator = lambda text: "好的"  # noqa: E731 - tiny test seam
    return VoiceTurnService(p, creator, **kwargs), p


# ---------------------------------------------------------------------------
# The happy path: audio bytes and text utterances -> TurnResult
# ---------------------------------------------------------------------------

def test_audio_utterance_returns_a_turn_result_with_fake_stages():
    tts = FakeTts()
    service, pipeline = _service(lambda text: {"run_id": "r1", "state": "succeeded",
                                               "reply": "好的，已开灯"}, tts=tts)

    result = asyncio.run(service.run_utterance(AUDIO))

    assert isinstance(result, TurnResult)
    assert (result.text, result.reply) == ("开灯", "好的，已开灯")
    assert result.audio_out == b"FAKEAUDIO" and result.sample_rate == 24000
    assert result.interrupted is False
    assert result.generation == 1 and result.turn_id == "turn_0001"
    assert pipeline.asr.calls == [(AUDIO, 16000)]
    assert tts.calls == ["好的，已开灯"]
    assert service.state is VoiceState.IDLE
    assert service.turn_count == 1 and service.accepted_turns == 1
    assert service.in_turn is False


def test_service_drives_the_frozen_state_cycle_on_the_injected_pipeline():
    machine = RecordingMachine()
    pipeline = _pipeline()
    pipeline.machine = machine  # the service reads pipeline.machine dynamically
    service, _ = _service(pipeline=pipeline, clock=StepClock())

    result = asyncio.run(service.run_utterance(AUDIO))

    assert machine.history == ["listening", "thinking", "speaking", "idle"]
    assert pipeline.state is VoiceState.IDLE
    assert result.duration_ms == 250.0  # two fake-clock calls, 0.25 s apart
    assert result.generation == 1


def test_text_utterance_never_touches_the_audio_asr_engine():
    asr = FakeAsr("不应被识别")
    service, pipeline = _service(asr=asr)

    result = asyncio.run(service.run_utterance(text="  主人回来了  "))

    assert result.text == "主人回来了"          # transcript is the text, stripped
    assert result.reply == "好的"
    assert asr.calls == []                      # no speech engine was asked
    assert pipeline.asr.calls == []
    assert service.state is VoiceState.IDLE


def test_audio_utterance_forwards_the_per_utterance_sample_rate():
    asr = FakeAsr("开灯")
    service, _ = _service(asr=asr)

    asyncio.run(service.run_utterance(AUDIO, sample_rate=8000))

    assert asr.calls == [(AUDIO, 8000)]


def test_sequential_turns_keep_a_monotonic_generation_and_turn_ids():
    service, _ = _service()

    results = [asyncio.run(service.run_utterance(AUDIO)) for _ in range(3)]

    assert [r.generation for r in results] == [1, 2, 3]
    assert [r.turn_id for r in results] == ["turn_0001", "turn_0002", "turn_0003"]
    assert service.turn_count == 3 and service.accepted_turns == 3
    assert service.state is VoiceState.IDLE


def test_handle_utterance_accepts_a_ws_payload_for_text_and_audio():
    asr = FakeAsr("开灯")
    service, _ = _service(asr=asr)

    text_result = asyncio.run(service.handle_utterance({"text": "你好"}))
    audio_result = asyncio.run(
        service.handle_utterance({"audio_b64": "AAEC", "sample_rate": 8000}))

    assert text_result.text == "你好" and text_result.reply == "好的"
    assert audio_result.text == "开灯"
    assert asr.calls == [(b"\x00\x01\x02", 8000)]


# ---------------------------------------------------------------------------
# Barge-in: interrupt() drops the in-flight turn
# ---------------------------------------------------------------------------

def test_interrupt_with_nothing_in_flight_returns_false_and_keeps_state():
    service, pipeline = _service()

    assert service.interrupt() is False
    assert service.state is VoiceState.IDLE
    # A later turn still runs, unaffected by the idle barge-in.
    result = asyncio.run(service.run_utterance(AUDIO))
    assert result.interrupted is False and result.reply == "好的"


def test_barge_in_during_thinking_returns_an_interrupted_turn():
    entered = threading.Event()
    release = threading.Event()

    def parked_creator(text: str) -> str:
        entered.set()
        if not release.wait(5.0):
            raise RuntimeError("creator gate was never released")
        return "迟到的回复"

    tts = FakeTts()
    service, pipeline = _service(parked_creator, tts=tts)

    async def scenario():
        task = asyncio.create_task(service.run_utterance(AUDIO))
        await _await_until(entered.is_set, "run creator")
        assert service.in_turn is True and service.state is VoiceState.THINKING
        assert service.interrupt() is True
        assert service.state is VoiceState.LISTENING  # barge-in resting state
        release.set()
        return await task

    result = asyncio.run(scenario())

    assert result.interrupted is True
    assert (result.text, result.reply, result.audio_out) == ("", "", b"")
    assert tts.calls == []                     # the mouth never ran
    assert service.state is VoiceState.LISTENING
    assert pipeline.state is VoiceState.LISTENING


def test_barge_in_during_speaking_drops_the_generated_audio():
    tts = GatedTts()
    service, pipeline = _service(lambda text: "好的，已开灯", tts=tts)

    async def scenario():
        task = asyncio.create_task(service.run_utterance(AUDIO))
        await _await_until(tts.entered.is_set, "TTS")
        assert service.state is VoiceState.SPEAKING
        assert service.interrupt() is True
        tts.gate.set()
        return await task

    result = asyncio.run(scenario())

    assert result.interrupted is True
    assert result.audio_out == b""             # stale TTS audio is dropped
    assert tts.calls == ["好的，已开灯"]        # the mouth really ran
    assert service.state is VoiceState.LISTENING
    assert pipeline.state is VoiceState.LISTENING


def test_a_new_utterance_barges_in_on_a_parked_turn_instead_of_failing():
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []
    calls_lock = threading.Lock()

    def creator(text: str) -> str:
        with calls_lock:
            calls.append(text)
            first = len(calls) == 1
        if first:
            entered.set()
            if not release.wait(5.0):
                raise RuntimeError("creator gate was never released")
            return "旧的回复"
        return "新的回复"

    service, _ = _service(creator)

    async def scenario():
        first = asyncio.create_task(service.run_utterance(AUDIO))
        await _await_until(entered.is_set, "first run creator")
        second = asyncio.create_task(service.run_utterance(text="第二句"))
        await asyncio.sleep(0.02)  # let the newest utterance barge in
        release.set()
        return await first, await second

    first, second = asyncio.run(scenario())

    assert first.interrupted is True and first.reply == ""
    assert second.interrupted is False and second.reply == "新的回复"
    assert second.text == "第二句"
    assert calls == ["开灯", "第二句"]         # the new transcript really ran
    assert service.state is VoiceState.IDLE
    assert service.accepted_turns == 2


def test_a_turn_that_cannot_unwind_makes_the_next_utterance_fail_closed():
    tts = GatedTts()
    service, pipeline = _service(tts=tts, barge_in_timeout=0.05)

    async def scenario():
        task = asyncio.create_task(service.run_utterance(AUDIO))
        await _await_until(tts.entered.is_set, "TTS")
        with pytest.raises(VoiceError) as ei:
            await service.run_utterance(AUDIO)  # the old stage is non-preemptible
        tts.gate.set()
        result = await task
        return ei.value, result

    error, result = asyncio.run(scenario())

    assert error.code == "TURN_IN_PROGRESS"
    assert error.details["timeout_s"] == 0.05
    assert result.interrupted is True
    assert tts.calls == ["好的"]          # the rejected utterance never reached TTS
    assert service.accepted_turns == 1
    assert pipeline.state is VoiceState.LISTENING


def test_interrupt_is_safe_from_another_thread():
    entered = threading.Event()
    release = threading.Event()

    def creator(text: str) -> str:
        entered.set()
        if not release.wait(5.0):
            raise RuntimeError("creator gate was never released")
        return "迟到"

    service, _ = _service(creator)

    async def scenario():
        task = asyncio.create_task(service.run_utterance(AUDIO))
        await _await_until(entered.is_set, "run creator")
        worker = threading.Thread(target=service.interrupt)
        worker.start()
        worker.join(5.0)
        assert not worker.is_alive()
        release.set()
        return await task

    result = asyncio.run(scenario())
    assert result.interrupted is True


def test_barge_in_calls_the_injected_cancel_hook_when_a_run_id_is_known():
    tts = GatedTts()
    cancelled: list[str] = []
    service, _ = _service(
        lambda text: {"run_id": "run_42", "state": "succeeded", "reply": "好消息"},
        tts=tts, cancel_run=lambda run_id: cancelled.append(run_id))

    async def scenario():
        task = asyncio.create_task(service.run_utterance(AUDIO))
        await _await_until(tts.entered.is_set, "TTS")
        service.interrupt()
        tts.gate.set()
        return await task

    result = asyncio.run(scenario())

    assert result.interrupted is True
    assert cancelled == ["run_42"]             # upstream run cancelled


# ---------------------------------------------------------------------------
# Brain-backed run_creator (the default the voice service uses)
# ---------------------------------------------------------------------------

def test_brain_backed_turn_creates_waits_remembers_and_speaks():
    brain = FakeBrain("好的，灯开了")
    tts = FakeTts()
    service, pipeline = _service(tts=tts, brain=brain, allowed_tools=["memory_search"])

    result = asyncio.run(service.run_utterance(AUDIO))

    assert result.text == "开灯" and result.reply == "好的，灯开了"
    assert brain.created == [{"transcript": "开灯", "allowed_tools": ["memory_search"]}]
    assert brain.waited == [{"run_id": "run_1", "timeout_sec": 120.0}]
    assert brain.remembered == [("开灯", "好的，灯开了")]
    assert brain.cancelled == []
    assert tts.calls == ["好的，灯开了"]
    assert service.active_run_id is None


def test_brain_create_run_error_is_a_structured_run_failure():
    brain = FakeBrain(create_error={"message": "budget exceeded"})
    service, pipeline = _service(brain=brain)

    with pytest.raises(VoiceError) as ei:
        asyncio.run(service.run_utterance(AUDIO))

    assert ei.value.code == "RUN_FAILED"
    assert "budget exceeded" in ei.value.message
    assert brain.remembered == []
    assert pipeline.state is VoiceState.IDLE  # failed turn recovers


def test_brain_upstream_cancelled_run_is_an_interrupted_turn():
    brain = FakeBrain(state="cancelled")
    service, _ = _service(brain=brain)

    result = asyncio.run(service.run_utterance(AUDIO))

    assert result.interrupted is True
    assert (result.reply, result.audio_out) == ("", b"")
    # The upstream run already ended cancelled; no second cancel is issued.
    assert brain.cancelled == []
    assert brain.remembered == []


def test_brain_poll_is_stopped_by_a_barge_in_and_the_run_is_cancelled():
    brain = FakeBrain(block_until_stopped=True)
    tts = FakeTts()
    service, _ = _service(tts=tts, brain=brain)

    async def scenario():
        task = asyncio.create_task(service.run_utterance(AUDIO))
        await _await_until(brain.entered.is_set, "brain wait_reply")
        assert service.active_run_id == "run_1"   # the run the turn is waiting on
        assert service.interrupt() is True
        dropped = await task
        # The worker thread observes the stop predicate and cancels the run.
        await _await_until(lambda: brain.cancelled, "upstream cancel")
        return dropped

    result = asyncio.run(scenario())

    assert result.interrupted is True
    assert brain.cancelled == ["run_1"]        # barge-in cancelled the gateway run
    assert tts.calls == []                     # nothing was spoken
    assert service.active_run_id is None
    assert brain.remembered == []
    assert service.state is VoiceState.LISTENING


def test_brain_cancel_is_the_default_cancel_hook_for_a_stale_tts_turn():
    tts = GatedTts()
    brain = FakeBrain("好消息")
    service, _ = _service(tts=tts, brain=brain)

    async def scenario():
        task = asyncio.create_task(service.run_utterance(AUDIO))
        await _await_until(tts.entered.is_set, "TTS")
        service.interrupt()
        tts.gate.set()
        return await task

    result = asyncio.run(scenario())

    assert result.interrupted is True
    assert brain.cancelled == ["run_1"]        # coordinator's cancel_run = brain.cancel


def test_remember_can_be_opted_out():
    brain = FakeBrain()
    service, _ = _service(brain=brain, remember=False)

    asyncio.run(service.run_utterance(AUDIO))

    assert brain.remembered == []


def test_a_failing_brain_remember_never_breaks_a_finished_turn():
    class ForgetfulBrain(FakeBrain):
        def remember(self, user_text: str, reply: str) -> None:
            raise RuntimeError("memory store down")

    service, _ = _service(brain=ForgetfulBrain())

    result = asyncio.run(service.run_utterance(AUDIO))

    assert result.reply == "好的，已开灯"
    assert result.interrupted is False


# ---------------------------------------------------------------------------
# Payload parsing / validation (structured VoiceError, never a bare exception)
# ---------------------------------------------------------------------------

def test_parse_utterance_reads_text_and_audio_payloads():
    assert parse_utterance({"text": "你好"}) == (None, "你好", None)
    assert parse_utterance({"audio_b64": "AAEC", "sample_rate": 8000}) == (
        b"\x00\x01\x02", None, 8000)
    assert parse_utterance({"audio_b64": "AAEC"}) == (b"\x00\x01\x02", None, 16000)


@pytest.mark.parametrize("payload", [
    {},                                      # neither field
    {"text": "你好", "audio_b64": "AAEC"},   # both fields
    {"text": 42},                            # wrong type
    {"audio_b64": "not-base64!!"},           # invalid base64
    {"audio_b64": 42},                       # wrong type
    {"audio_b64": "\u00e9"},                 # non-ASCII base64
    {"audio_b64": "AAEC", "sample_rate": 0},  # non-positive rate
    {"audio_b64": "AAEC", "sample_rate": "fast"},  # non-integer rate
    "not-a-mapping",                         # not a mapping
])
def test_parse_utterance_fails_closed_with_validation_failed(payload):
    with pytest.raises(VoiceError) as ei:
        parse_utterance(payload)  # type: ignore[arg-type]
    assert ei.value.code == "VALIDATION_FAILED"
    assert ei.value.message


def test_parse_utterance_rejects_oversized_audio():
    with pytest.raises(VoiceError) as ei:
        parse_utterance({"audio_b64": "AAAA"}, max_audio_bytes=2)
    assert ei.value.code == "VALIDATION_FAILED"
    assert ei.value.details == {"bytes": 3, "max_bytes": 2}


def test_run_utterance_requires_exactly_one_input():
    service, _ = _service()

    with pytest.raises(VoiceError) as both:
        asyncio.run(service.run_utterance(AUDIO, text="also text"))
    with pytest.raises(VoiceError) as neither:
        asyncio.run(service.run_utterance())

    assert both.value.code == "VALIDATION_FAILED"
    assert neither.value.code == "VALIDATION_FAILED"
    assert service.turn_count == 0


def test_run_utterance_rejects_wrong_python_types_as_type_error():
    service, _ = _service()

    with pytest.raises(TypeError):
        asyncio.run(service.run_utterance("not-bytes"))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        asyncio.run(service.run_utterance(text=42))  # type: ignore[arg-type]
    assert service.state is VoiceState.IDLE
    assert service.turn_count == 0


def test_run_utterance_rejects_a_bad_per_utterance_sample_rate():
    service, _ = _service()

    with pytest.raises(VoiceError) as ei:
        asyncio.run(service.run_utterance(AUDIO, sample_rate=0))
    assert ei.value.code == "VALIDATION_FAILED"

    with pytest.raises(VoiceError):
        asyncio.run(service.run_utterance(AUDIO, sample_rate="fast"))  # type: ignore[arg-type]


def test_empty_text_utterance_fails_closed_and_recovers():
    tts = FakeTts()
    service, pipeline = _service(tts=tts)

    with pytest.raises(VoiceError) as ei:
        asyncio.run(service.run_utterance(text="   "))

    assert ei.value.code == "EMPTY_TRANSCRIPT"
    assert tts.calls == []
    assert pipeline.state is VoiceState.IDLE
    assert service.in_turn is False


def test_a_missing_asr_stage_fails_closed_for_audio_only():
    service, _ = _service(pipeline=VoicePipeline(tts=FakeTts()))

    with pytest.raises(VoiceError) as ei:
        asyncio.run(service.run_utterance(AUDIO))
    assert ei.value.code == "MISSING_STAGE"
    assert ei.value.details == {"stage": "asr", "method": "transcribe"}

    # A text utterance never needs the ears, so it still runs.
    result = asyncio.run(service.run_utterance(text="你好"))
    assert result.text == "你好"


# ---------------------------------------------------------------------------
# Opt-in switch, constructor validation, exports, import posture
# ---------------------------------------------------------------------------

def test_service_is_enabled_by_default_and_can_be_switched_off(monkeypatch):
    monkeypatch.delenv("ATLAS_VOICE_TURN_COORDINATOR", raising=False)
    enabled_service, _ = _service()
    assert enabled_service.enabled is True

    monkeypatch.setenv("ATLAS_VOICE_TURN_COORDINATOR", "0")
    disabled, pipeline = _service()
    assert disabled.enabled is False
    with pytest.raises(VoiceError) as ei:
        asyncio.run(disabled.run_utterance(AUDIO))
    assert ei.value.code == "FEATURE_DISABLED"
    assert pipeline.asr.calls == []  # a disabled service never touches a stage

    monkeypatch.setenv("ATLAS_VOICE_TURN_COORDINATOR", "0")
    forced, _ = _service(enabled=True)
    assert forced.enabled is True


def test_constructor_requires_a_reply_seam_and_rejects_bad_injections():
    pipeline = _pipeline()
    with pytest.raises(TypeError):
        VoiceTurnService(pipeline)  # no run_creator and no brain
    with pytest.raises(TypeError):
        VoiceTurnService(pipeline, "not-callable")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        VoiceTurnService(pipeline, lambda text: "好的", cancel_run="nope")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        VoiceTurnService(pipeline, lambda text: "好的", allowed_tools="memory")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        VoiceTurnService(pipeline, lambda text: "好的", timeout_sec="soon")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        VoiceTurnService(pipeline, lambda text: "好的", timeout_sec=0)
    with pytest.raises(ValueError):
        VoiceTurnService(pipeline, lambda text: "好的", barge_in_timeout=0)
    with pytest.raises(ValueError):
        VoiceTurnService(pipeline, lambda text: "好的", sample_rate=0)


def test_service_defaults_to_the_gated_lazy_pipeline_without_loading_engines():
    service = VoiceTurnService(brain=FakeBrain())

    assert isinstance(service.pipeline, VoicePipeline)
    assert service.pipeline.manifest  # rights-clean default manifest projection
    assert service.enabled is True
    assert [m for m in _HEAVY if m in sys.modules] == []
    with pytest.raises(VoiceError) as ei:
        asyncio.run(service.run_utterance(AUDIO))  # no provisioned model: fail closed
    assert ei.value.code in ("MODEL_NOT_PROVISIONED", "ENGINE_UNAVAILABLE")


def test_turn_result_stays_frozen_for_service_callers():
    service, _ = _service()
    result = asyncio.run(service.run_utterance(AUDIO))

    with pytest.raises(dataclasses.FrozenInstanceError):
        result.reply = "mutated"  # type: ignore[misc]


def test_utterance_asr_replay_and_audio_fallback_are_explicit():
    asr = FakeAsr("开灯")
    seam = UtteranceAsr(asr)

    seam.reset("主人说的")
    assert seam.transcribe(AUDIO, 16000) == "主人说的"
    assert asr.calls == []                      # replay never hits the engine
    assert seam.transcribe(AUDIO, 16000) == "开灯"  # next call falls back to audio
    seam.reset()
    assert seam.transcribe(AUDIO, 8000) == "开灯"
    assert asr.calls[-1] == (AUDIO, 8000)       # the per-utterance rate is forwarded

    bare = UtteranceAsr()
    with pytest.raises(VoiceError) as ei:
        bare.transcribe(AUDIO)
    assert ei.value.code == "MISSING_STAGE"
    assert ei.value.details == {"stage": "asr", "method": "transcribe"}


def test_callable_adapters_wire_foreign_stages_into_the_frozen_seams():
    asr = CallableAsr(lambda audio, rate: f"{len(audio)}@{rate}")
    tts = CallableTts(lambda text: (b"PCM", 24000))

    assert asr.transcribe(b"\x00\x01", 8000) == "2@8000"
    assert tts.synthesize("你好") == (b"PCM", 24000)
    with pytest.raises(TypeError):
        CallableAsr("nope")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        CallableTts("nope")  # type: ignore[arg-type]


def test_package_reexports_the_turn_service_additively():
    import services.voice as pkg

    assert pkg.VoiceTurnService is turn_service.VoiceTurnService
    assert pkg.parse_utterance is turn_service.parse_utterance
    assert pkg.TurnResult is TurnResult


def test_importing_the_turn_service_is_stdlib_only():
    code = "\n".join([
        "import sys",
        "import services.voice.turn_service",
        "names = ['fastapi', 'numpy', 'sherpa_onnx', 'faster_whisper', 'piper', 'torch']",
        "print(' '.join(n for n in names if n in sys.modules))",
    ])
    env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
    proc = subprocess.run([sys.executable, "-c", code], cwd=_REPO_ROOT,
                          capture_output=True, text=True, timeout=120, env=env)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == ""


def test_the_offline_suite_has_no_ambient_proxy_variables():
    # tests/modules/voice/conftest.py strips these in-process, so no voice test
    # can accidentally reach the network through an ambient proxy.
    proxies = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
               "http_proxy", "https_proxy", "all_proxy", "no_proxy")
    assert [name for name in proxies if name in os.environ] == []