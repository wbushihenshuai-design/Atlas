"""Voice turn coordinator: one turn, legal states, barge-in generations.

Subject: ``services/voice/turn.py`` — an additive async driver over the frozen
``VoicePipeline`` seams (ASR / run_creator / TTS / state machine). No real
audio, no network, no model: every stage is the deterministic
``engines.FakeAsr`` / ``engines.FakeTts`` or a small test double, and the "run"
is an injected callable.

Evidence strategy:
- A ``RecordingMachine`` subclass records the actual transition sequence, so
  "legal cycle" means the machine itself accepted each edge (an illegal edge
  would raise ILLEGAL_TRANSITION and fail the test).
- Probe fakes record the coordinator state AT the stage boundary, proving the
  turn is in listening while ASR runs, thinking while the run runs, speaking
  while TTS runs, and idle afterwards.
- Barge-in is tested by interrupting a *gated* TTS thread and a *parked* async
  run task, proving the generation counter invalidates stale output (the mouth
  ran, its audio is dropped) and that the parked run is actually cancelled.
"""
from __future__ import annotations

import asyncio
import dataclasses
import sys
import threading
import time

import pytest

import services.voice.turn as turn
from services.voice.engines import FakeAsr, FakeTts
from services.voice.pipeline import VoiceError, VoicePipeline, VoiceState, VoiceStateMachine
from services.voice.turn import DEFAULT_SAMPLE_RATE, TurnResult, VoiceTurnCoordinator

AUDIO = b"\x00\x01" * 160  # fake PCM16 placeholder — never played or decoded
_HEAVY = ("sherpa_onnx", "faster_whisper", "piper", "torch", "onnxruntime", "edge_tts")


# ---------------------------------------------------------------------------
# Test doubles and helpers
# ---------------------------------------------------------------------------

class RecordingMachine(VoiceStateMachine):
    """Real machine + history of accepted edges (illegal edges still raise)."""

    def __init__(self) -> None:
        super().__init__()
        self.history: list[str] = []

    def transition(self, to):
        reached = super().transition(to)
        self.history.append(reached.value)
        return reached


class StepClock:
    """Fake clock: every call advances one step (stable ``duration_ms``)."""

    def __init__(self, start: float = 100.0, step: float = 0.25) -> None:
        self.value = start
        self.step = step
        self.calls = 0

    def __call__(self) -> float:
        self.calls += 1
        now = self.value
        self.value += self.step
        return now


class ClockObject:
    """Clock seam as an object exposing ``monotonic()`` instead of __call__."""

    def __init__(self) -> None:
        self.calls = 0

    def monotonic(self) -> float:
        self.calls += 1
        return 50.0 + self.calls


class GatedTts(FakeTts):
    """FakeTts whose synthesize parks on a threading gate (barge-in window)."""

    def __init__(self, gate: threading.Event, audio: bytes = b"STALE-PCM",
                 sample_rate: int = 24000) -> None:
        super().__init__(audio, sample_rate)
        self.gate = gate
        self.entered = threading.Event()

    def synthesize(self, text: str) -> tuple[bytes, int]:
        self.calls.append(text)
        self.entered.set()
        if not self.gate.wait(5.0):
            raise RuntimeError("TTS gate was never released")
        return self.audio, self.sample_rate


def _pipeline(asr, tts) -> tuple[VoicePipeline, RecordingMachine]:
    p = VoicePipeline(asr=asr, tts=tts)
    machine = RecordingMachine()
    p.machine = machine  # the coordinator reads pipeline.machine dynamically
    return p, machine


def _probe_asr(states: list, state_of, text: str = "开灯") -> FakeAsr:
    """FakeAsr that records the coordinator state at its call boundary."""

    class ProbeAsr(FakeAsr):
        def transcribe(self, audio, sample_rate=DEFAULT_SAMPLE_RATE):
            states.append(("asr", state_of().value))
            return super().transcribe(audio, sample_rate)

    return ProbeAsr(text)


def _probe_tts(states: list, state_of) -> FakeTts:
    class ProbeTts(FakeTts):
        def synthesize(self, text: str) -> tuple[bytes, int]:
            states.append(("tts", state_of().value))
            return super().synthesize(text)

    return ProbeTts()


def _probe_creator(states: list, state_of, reply: str = "好的，已开灯"):
    def create_run(text: str) -> str:
        states.append(("run", state_of().value))
        return reply

    return create_run


async def _await_until(predicate, label: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"timed out waiting for {label}")


# ---------------------------------------------------------------------------
# The happy path: idle -> listening -> thinking -> speaking -> idle
# ---------------------------------------------------------------------------

def test_full_turn_runs_the_legal_state_cycle_with_fakes():
    states: list = []
    holder: dict = {}
    machine = RecordingMachine()
    p = VoicePipeline(
        asr=_probe_asr(states, lambda: holder["coord"].state),
        tts=_probe_tts(states, lambda: holder["coord"].state),
    )
    p.machine = machine
    clock = StepClock()
    coord = VoiceTurnCoordinator(
        p, _probe_creator(states, lambda: holder["coord"].state), clock)
    holder["coord"] = coord

    result = asyncio.run(coord.run_turn(AUDIO))

    # The machine only recorded edges it accepted: exactly the Jarvis cycle.
    assert machine.history == ["listening", "thinking", "speaking", "idle"]
    assert p.state is VoiceState.IDLE
    # Stage-time states prove the cycle, not just the endpoints.
    assert states == [("asr", "listening"), ("run", "thinking"), ("tts", "speaking")]
    # Stage seams were actually exercised with the frozen call shapes.
    assert p.asr.calls == [(AUDIO, DEFAULT_SAMPLE_RATE)]
    assert p.tts.calls == ["好的，已开灯"]
    # Turn payload.
    assert isinstance(result, TurnResult)
    assert result.text == "开灯"
    assert result.reply == "好的，已开灯"
    assert result.audio_out == b"FAKEAUDIO"
    assert result.sample_rate == 24000
    assert result.interrupted is False
    assert result.generation == 1
    assert result.turn_id == "turn_0001"
    assert result.duration_ms == 250.0  # two StepClock calls, 0.25 s apart
    assert coord.turn_count == 1
    assert coord.in_turn is False


def test_turn_result_is_frozen_and_shaped_additively():
    result = TurnResult(text="t", reply="r", audio_out=b"A", interrupted=False)
    assert result.generation == 0 and result.sample_rate == 0
    assert result.duration_ms == 0.0 and result.turn_id == ""
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.reply = "mutated"  # type: ignore[misc]


def test_each_turn_takes_a_fresh_generation():
    p, machine = _pipeline(FakeAsr("开灯"), FakeTts())
    coord = VoiceTurnCoordinator(p, lambda text: "好的", StepClock())

    first = asyncio.run(coord.run_turn(AUDIO))
    second = asyncio.run(coord.run_turn(AUDIO))

    assert (first.generation, second.generation) == (1, 2)
    assert coord.generation == 2
    assert coord.turn_count == 2
    assert machine.history == ["listening", "thinking", "speaking", "idle"] * 2
    assert p.state is VoiceState.IDLE


def test_clock_seam_accepts_a_monotonic_object():
    clock = ClockObject()
    p, _ = _pipeline(FakeAsr("开灯"), FakeTts())
    coord = VoiceTurnCoordinator(p, lambda text: "好的", clock)

    result = asyncio.run(coord.run_turn(AUDIO))

    assert clock.calls == 2  # start + finish
    assert result.duration_ms > 0
    assert result.audio_out == b"FAKEAUDIO"


# ---------------------------------------------------------------------------
# Barge-in / interrupt
# ---------------------------------------------------------------------------

def test_barge_in_during_tts_drops_the_generated_audio():
    gate = threading.Event()
    tts = GatedTts(gate)
    p, machine = _pipeline(FakeAsr("开灯"), tts)

    async def scenario():
        coord = VoiceTurnCoordinator(p, lambda text: "好的，已开灯", StepClock())
        task = asyncio.create_task(coord.run_turn(AUDIO))
        await _await_until(
            lambda: tts.entered.is_set() and coord.state is VoiceState.SPEAKING,
            "TTS")
        assert coord.in_turn is True
        assert coord.interrupt() is True
        assert coord.state is VoiceState.LISTENING  # back to listening at once
        gate.set()
        return await task, coord

    result, coord = asyncio.run(scenario())

    assert result.interrupted is True
    assert result.audio_out == b""      # stale TTS audio is dropped
    assert result.text == "" and result.reply == ""
    # The mouth really ran (it produced b"STALE-PCM"); the coordinator threw it
    # away because the generation had moved on.
    assert tts.calls == ["好的，已开灯"]
    assert result.generation == 1
    assert coord.generation == 2        # barge-in advanced the generation
    assert machine.history == ["listening", "thinking", "speaking", "listening"]
    assert p.state is VoiceState.LISTENING


def test_barge_in_during_thinking_cancels_the_run_and_skips_tts():
    tts = FakeTts()
    p, machine = _pipeline(FakeAsr("开灯"), tts)
    run_calls: list[str] = []
    run_cancelled: list[bool] = []

    async def parked_creator(text: str) -> str:
        run_calls.append(text)
        try:
            await asyncio.Event().wait()  # parked: only a cancel gets us out
        except asyncio.CancelledError:
            run_cancelled.append(True)
            raise
        return "unreachable"

    async def scenario():
        coord = VoiceTurnCoordinator(p, parked_creator, StepClock())
        task = asyncio.create_task(coord.run_turn(AUDIO))
        await _await_until(lambda: run_calls, "run creator")
        assert coord.state is VoiceState.THINKING
        assert coord.interrupt() is True
        return await task, coord

    result, coord = asyncio.run(scenario())

    assert result.interrupted is True
    assert (result.text, result.reply, result.audio_out) == ("", "", b"")
    assert run_calls == ["开灯"]        # the run did start...
    assert run_cancelled == [True]      # ...and its task was cancelled
    assert tts.calls == []              # the mouth never ran
    assert machine.history == ["listening", "thinking", "listening"]
    assert coord.state is VoiceState.LISTENING


def test_barge_in_cancels_a_known_run_id_and_drops_the_stale_reply():
    gate = threading.Event()
    p, _ = _pipeline(FakeAsr("开灯"), GatedTts(gate))
    cancel_calls: list[str] = []

    def creator(text: str) -> dict:
        return {"run_id": "run_test_1", "state": "succeeded", "reply": "好消息"}

    async def scenario():
        coord = VoiceTurnCoordinator(
            p, creator, StepClock(), cancel_run=lambda run_id: cancel_calls.append(run_id))
        task = asyncio.create_task(coord.run_turn(AUDIO))
        await _await_until(lambda: p.tts.entered.is_set(), "TTS")
        coord.interrupt()
        gate.set()
        return await task

    result = asyncio.run(scenario())

    assert result.interrupted is True
    assert (result.reply, result.audio_out) == ("", b"")  # stale reply+audio gone
    assert cancel_calls == ["run_test_1"]                 # upstream run cancelled


def test_barge_in_during_asr_drops_the_stale_transcript():
    gate = threading.Event()
    p, machine = _pipeline(FakeAsr("迟到的转写"), FakeTts())
    run_calls: list[str] = []

    class GatedAsr(FakeAsr):
        def transcribe(self, audio, sample_rate=DEFAULT_SAMPLE_RATE):
            self.calls.append((audio, sample_rate))
            if not gate.wait(5.0):
                raise RuntimeError("ASR gate was never released")
            return self.text

    p.asr = GatedAsr()

    async def scenario():
        coord = VoiceTurnCoordinator(
            p, lambda text: run_calls.append(text) or "不应被调用", StepClock())
        task = asyncio.create_task(coord.run_turn(AUDIO))
        await _await_until(lambda: p.asr.calls, "ASR")
        assert coord.state is VoiceState.LISTENING
        assert coord.interrupt() is True
        gate.set()
        return await task, coord

    result, coord = asyncio.run(scenario())

    assert result.interrupted is True
    assert result.text == ""                     # stale transcript dropped
    assert run_calls == []                       # the brain was never asked
    assert machine.history == ["listening"]      # never advanced past ears
    assert coord.state is VoiceState.LISTENING
    assert coord.generation == 2


def test_interrupt_is_safe_from_another_thread():
    p, _ = _pipeline(FakeAsr("开灯"), FakeTts())
    run_calls: list[str] = []
    run_cancelled: list[bool] = []

    async def parked_creator(text: str) -> str:
        run_calls.append(text)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            run_cancelled.append(True)
            raise
        return "unreachable"

    async def scenario():
        coord = VoiceTurnCoordinator(p, parked_creator, StepClock())
        task = asyncio.create_task(coord.run_turn(AUDIO))
        await _await_until(lambda: run_calls, "run creator")
        # A WS reader thread (or a stage worker) may own the barge-in call:
        # interrupt() must be usable off the loop thread.
        worker = threading.Thread(target=coord.interrupt)
        worker.start()
        worker.join(5.0)
        assert not worker.is_alive()
        return await task, coord

    result, coord = asyncio.run(scenario())

    assert result.interrupted is True
    assert run_cancelled == [True]
    assert coord.state is VoiceState.LISTENING


def test_interrupt_with_no_turn_in_flight_returns_false():
    p, machine = _pipeline(FakeAsr("开灯"), FakeTts())
    coord = VoiceTurnCoordinator(p, lambda text: "好的", StepClock())

    assert coord.interrupt() is False
    assert coord.state is VoiceState.IDLE
    assert machine.history == []
    # A later turn still runs (generation is monotonic, nothing is poisoned).
    result = asyncio.run(coord.run_turn(AUDIO))
    assert result.interrupted is False
    assert result.reply == "好的"


# ---------------------------------------------------------------------------
# Fail closed: missing stages / illegal states / concurrent turns
# ---------------------------------------------------------------------------

def test_missing_tts_stage_fails_closed_before_any_work():
    asr = FakeAsr("开灯")
    p = VoicePipeline(asr=asr)  # no mouth injected
    coord = VoiceTurnCoordinator(p, lambda text: "好的", StepClock())

    with pytest.raises(VoiceError) as ei:
        asyncio.run(coord.run_turn(AUDIO))

    err = ei.value
    assert err.code == "MISSING_STAGE"
    assert err.details == {"stage": "tts", "method": "synthesize"}
    assert err.to_dict()["code"] == "MISSING_STAGE"
    assert asr.calls == []              # fail closed before touching the ears
    assert p.state is VoiceState.IDLE
    assert coord.generation == 0 and coord.turn_count == 0


def test_missing_asr_stage_fails_closed():
    p = VoicePipeline(tts=FakeTts())
    coord = VoiceTurnCoordinator(p, lambda text: "好的", StepClock())

    with pytest.raises(VoiceError) as ei:
        asyncio.run(coord.run_turn(AUDIO))

    assert ei.value.code == "MISSING_STAGE"
    assert ei.value.details == {"stage": "asr", "method": "transcribe"}
    assert p.state is VoiceState.IDLE


def test_stage_object_without_the_frozen_method_is_rejected():
    p = VoicePipeline(asr=object(), tts=FakeTts())  # shape is not enough
    coord = VoiceTurnCoordinator(p, lambda text: "好的", StepClock())

    with pytest.raises(VoiceError) as ei:
        asyncio.run(coord.run_turn(AUDIO))

    assert ei.value.code == "MISSING_STAGE"
    assert ei.value.details["stage"] == "asr"


def test_pipeline_without_a_state_machine_fails_closed():
    class BareStages:
        asr = FakeAsr()
        tts = FakeTts()

    coord = VoiceTurnCoordinator(BareStages(), lambda text: "好的", StepClock())
    with pytest.raises(VoiceError) as ei:
        asyncio.run(coord.run_turn(AUDIO))

    assert ei.value.code == "MISSING_STAGE"
    assert ei.value.details == {"stage": "state_machine"}


@pytest.mark.parametrize("path", [
    ("listening", "thinking"),
    ("listening", "thinking", "speaking"),
])
def test_turn_from_a_busy_machine_is_rejected(path):
    asr = FakeAsr("开灯")
    p, machine = _pipeline(asr, FakeTts())
    for step in path:
        machine.transition(step)
    coord = VoiceTurnCoordinator(p, lambda text: "好的", StepClock())

    with pytest.raises(VoiceError) as ei:
        asyncio.run(coord.run_turn(AUDIO))

    err = ei.value
    assert err.code == "ILLEGAL_STATE"
    assert err.details["state"] == path[-1]
    assert "idle or listening" in err.message
    assert asr.calls == []                       # no ASR on a rejected turn
    assert machine.state.value == path[-1]       # a rejected turn moves nothing


def test_a_second_concurrent_turn_is_rejected():
    entered = threading.Event()
    gate = threading.Event()

    def blocking_creator(text: str) -> str:
        entered.set()
        if not gate.wait(5.0):
            raise RuntimeError("creator gate was never released")
        return "稍后回复"

    p, machine = _pipeline(FakeAsr("开灯"), FakeTts())

    async def scenario():
        coord = VoiceTurnCoordinator(p, blocking_creator, StepClock())
        first = asyncio.create_task(coord.run_turn(AUDIO))
        await _await_until(lambda: entered.is_set(), "blocking run creator")
        assert coord.state is VoiceState.THINKING
        with pytest.raises(VoiceError) as ei:
            await coord.run_turn(AUDIO)          # a turn is already in flight
        gate.set()
        return await first, coord, ei.value

    result, coord, err = asyncio.run(scenario())

    assert err.code == "TURN_IN_PROGRESS"
    assert err.details["state"] == "thinking"
    assert result.interrupted is False and result.reply == "稍后回复"
    assert machine.history == ["listening", "thinking", "speaking", "idle"]
    assert p.asr.calls == [(AUDIO, DEFAULT_SAMPLE_RATE)]  # the 2nd turn ran nothing
    assert coord.turn_count == 1


# ---------------------------------------------------------------------------
# Fail closed: empty / failing stages recover the machine to idle
# ---------------------------------------------------------------------------

def test_empty_transcript_fails_closed_and_recovers_to_idle():
    tts = FakeTts()
    p, machine = _pipeline(FakeAsr("   "), tts)
    coord = VoiceTurnCoordinator(p, lambda text: "不应被调用", StepClock())

    with pytest.raises(VoiceError) as ei:
        asyncio.run(coord.run_turn(AUDIO))

    assert ei.value.code == "EMPTY_TRANSCRIPT"
    assert tts.calls == []
    # ASR runs in listening (the frozen cycle), so empty speech never entered
    # thinking: the failed turn recovers listening -> idle.
    assert machine.history == ["listening", "idle"]
    assert p.state is VoiceState.IDLE
    assert coord.in_turn is False


def test_asr_failure_maps_to_a_structured_error_and_recovers():
    class BoomAsr:
        def transcribe(self, audio, sample_rate=DEFAULT_SAMPLE_RATE):
            raise RuntimeError("mic died")

    p, machine = _pipeline(BoomAsr(), FakeTts())
    coord = VoiceTurnCoordinator(p, lambda text: "好的", StepClock())

    with pytest.raises(VoiceError) as ei:
        asyncio.run(coord.run_turn(AUDIO))

    err = ei.value
    assert err.code == "ASR_FAILED"
    assert "mic died" in err.details["cause"]
    assert err.details["turn_id"] == "turn_0001"
    assert machine.history == ["listening", "idle"]
    assert p.state is VoiceState.IDLE


def test_tts_failure_maps_to_a_structured_error_and_recovers():
    class BoomTts:
        def synthesize(self, text):
            raise RuntimeError("vocoder died")

    p, machine = _pipeline(FakeAsr("开灯"), BoomTts())
    coord = VoiceTurnCoordinator(p, lambda text: "好的", StepClock())

    with pytest.raises(VoiceError) as ei:
        asyncio.run(coord.run_turn(AUDIO))

    assert ei.value.code == "TTS_FAILED"
    assert "vocoder died" in ei.value.details["cause"]
    assert machine.history == ["listening", "thinking", "speaking", "idle"]
    assert p.state is VoiceState.IDLE


def test_run_failure_maps_to_run_failed():
    def broken_creator(text: str) -> str:
        raise RuntimeError("gateway unreachable")

    p, machine = _pipeline(FakeAsr("开灯"), FakeTts())
    coord = VoiceTurnCoordinator(p, broken_creator, StepClock())

    with pytest.raises(VoiceError) as ei:
        asyncio.run(coord.run_turn(AUDIO))

    assert ei.value.code == "RUN_FAILED"
    assert "gateway unreachable" in ei.value.details["cause"]
    assert machine.history == ["listening", "thinking", "idle"]


def test_run_error_mapping_is_surfaced_as_run_failed():
    p, _ = _pipeline(FakeAsr("开灯"), FakeTts())
    coord = VoiceTurnCoordinator(
        p, lambda text: {"run_id": "r1", "error": {"message": "budget exceeded"}},
        StepClock())

    with pytest.raises(VoiceError) as ei:
        asyncio.run(coord.run_turn(AUDIO))

    assert ei.value.code == "RUN_FAILED"
    assert "budget exceeded" in ei.value.message
    assert ei.value.details["error"] == {"message": "budget exceeded"}


def test_an_upstream_cancelled_run_is_an_interrupted_turn_not_an_error():
    tts = FakeTts()
    p, machine = _pipeline(FakeAsr("开灯"), tts)
    coord = VoiceTurnCoordinator(
        p, lambda text: {"run_id": "r1", "state": "cancelled", "reply": ""},
        StepClock())

    result = asyncio.run(coord.run_turn(AUDIO))

    assert result.interrupted is True
    assert (result.reply, result.audio_out) == ("", b"")
    assert tts.calls == []
    assert machine.history == ["listening", "thinking", "listening"]
    assert p.state is VoiceState.LISTENING


def test_empty_reply_fails_closed_before_the_mouth():
    tts = FakeTts()
    p, machine = _pipeline(FakeAsr("开灯"), tts)
    coord = VoiceTurnCoordinator(p, lambda text: "   ", StepClock())

    with pytest.raises(VoiceError) as ei:
        asyncio.run(coord.run_turn(AUDIO))

    assert ei.value.code == "EMPTY_REPLY"
    assert tts.calls == []
    assert p.state is VoiceState.IDLE


# ---------------------------------------------------------------------------
# run_creator shapes (str / mapping / async / weird) and TTS result validation
# ---------------------------------------------------------------------------

def test_run_creator_accepts_a_mapping_with_a_nested_output():
    p, _ = _pipeline(FakeAsr("开灯"), FakeTts())
    coord = VoiceTurnCoordinator(
        p, lambda text: {"run_id": "r1", "output": {"content": "嵌套回复"}}, StepClock())

    result = asyncio.run(coord.run_turn(AUDIO))

    assert result.reply == "嵌套回复"
    assert result.audio_out == b"FAKEAUDIO"


def test_run_creator_may_be_async():
    async def creator(text: str) -> str:
        await asyncio.sleep(0)
        return "异步回复"

    p, _ = _pipeline(FakeAsr("开灯"), FakeTts())
    coord = VoiceTurnCoordinator(p, creator, StepClock())

    result = asyncio.run(coord.run_turn(AUDIO))

    assert result.reply == "异步回复"
    assert result.interrupted is False


def test_run_creator_returning_an_unsupported_type_fails_closed():
    p, _ = _pipeline(FakeAsr("开灯"), FakeTts())
    coord = VoiceTurnCoordinator(p, lambda text: 42, StepClock())

    with pytest.raises(VoiceError) as ei:
        asyncio.run(coord.run_turn(AUDIO))

    assert ei.value.code == "RUN_FAILED"
    assert ei.value.details["type"] == "int"


@pytest.mark.parametrize("bad_result", [
    b"not-a-tuple",
    (b"PCM",),
    (b"PCM", 24000, "extra"),
    (b"PCM", 0),
    (b"PCM", "not-a-rate"),
    ("PCM-as-text", 24000),
])
def test_malformed_tts_results_fail_closed(bad_result):
    class BadTts:
        def synthesize(self, text):
            return bad_result

    p, _ = _pipeline(FakeAsr("开灯"), BadTts())
    coord = VoiceTurnCoordinator(p, lambda text: "好的", StepClock())

    with pytest.raises(VoiceError) as ei:
        asyncio.run(coord.run_turn(AUDIO))

    assert ei.value.code == "TTS_FAILED"
    assert p.state is VoiceState.IDLE


# ---------------------------------------------------------------------------
# Constructor validation + package exports + import posture
# ---------------------------------------------------------------------------

def test_constructor_rejects_bad_injections():
    p = VoicePipeline()
    with pytest.raises(TypeError):
        VoiceTurnCoordinator(None, lambda text: "好的")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        VoiceTurnCoordinator(p, "not-callable")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        VoiceTurnCoordinator(p, lambda text: "好的", cancel_run="nope")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        VoiceTurnCoordinator(p, lambda text: "好的", clock=object())
    with pytest.raises(ValueError):
        VoiceTurnCoordinator(p, lambda text: "好的", sample_rate=0)


def test_run_turn_requires_bytes_like_audio():
    p, _ = _pipeline(FakeAsr("开灯"), FakeTts())
    coord = VoiceTurnCoordinator(p, lambda text: "好的", StepClock())

    with pytest.raises(TypeError):
        asyncio.run(coord.run_turn("not-bytes"))  # type: ignore[arg-type]
    assert p.state is VoiceState.IDLE


def test_package_reexports_the_turn_coordinator_additively():
    import services.voice as pkg

    assert pkg.VoiceTurnCoordinator is turn.VoiceTurnCoordinator
    assert pkg.TurnResult is turn.TurnResult
    assert pkg.DEFAULT_SAMPLE_RATE == turn.DEFAULT_SAMPLE_RATE == 16000
    # Frozen contracts untouched.
    assert pkg.VoicePipeline is VoicePipeline
    assert pkg.VoiceStateMachine is VoiceStateMachine


def test_importing_the_coordinator_stays_stdlib_only():
    assert [mod for mod in _HEAVY if mod in sys.modules] == []
    # No audio device, socket or model was opened by the suite either.
    assert turn.DEFAULT_SAMPLE_RATE == DEFAULT_SAMPLE_RATE