"""Voice turn SERVICE (additive): the service-level utterance -> TurnResult seam.

``services/voice/turn.py`` drives ONE coordinated turn; ``services/voice/
service.py`` owns the FastAPI/WS edge, the proven legacy utterance path and the
real ``Brain``; ``engines.py`` supplies the stage seams + deterministic fakes.
This module is the missing wiring between them and is strictly ADDITIVE:

- ``service.py``'s legacy ``utterance`` / ``barge_in`` / ``ping`` handling is
  byte-identical for legacy clients; the coordinator path is reached only
  through NEW entry points (``VoiceTurnService.run_utterance`` /
  ``handle_utterance`` and the NEW WS message types ``utterance_turn`` /
  ``turn_interrupt``).
- ``pipeline.py`` / ``engines.py`` / ``turn.py`` are not modified at all.

What a service-level turn does:

    utterance (mono PCM16 bytes, or already-transcribed text)
        -> VoiceTurnCoordinator.run_turn over the injected VoicePipeline
           (ASR -> run_creator -> TTS, the frozen idle/listening/thinking/
           speaking machine) -> TurnResult

- ``run_creator`` is injectable (tests) and DEFAULTS to the Brain: transcripts
  go through ``brain.create_run`` (the frozen RunSpec/gateway path) and replies
  come from ``brain.wait_reply``. A barge-in flips a cooperative stop predicate
  so a parked poll returns immediately, and the run is cancelled upstream
  (``brain.cancel``) when a barge-in invalidates it. ``brain.remember`` keeps
  the rolling context exactly like the legacy WS path (opt-out via
  ``remember=False``).
- ``interrupt()`` is the barge-in seam: it bumps the coordinator generation,
  cancels the awaited run, drops stale transcripts/replies/TTS audio (the
  coordinator returns ``TurnResult(interrupted=True)`` with empty payloads) and
  returns the machine to listening. It is synchronous and never raises, so a WS
  message handler or a stage thread may call it.
- Text utterances do not touch the ASR engine: the frozen transcript is
  replayed through ``UtteranceAsr`` (typed input, tests). Audio utterances are
  forwarded to the injected ``AsrEngine`` with the per-utterance sample rate;
  ``audio_bytes`` is the frozen audio-stream format (mono PCM16 LE), never a
  real recording in tests.

Concurrency: one coordinator owns one voice state machine, so a service runs at
most one coordinated turn at a time (``TURN_IN_PROGRESS`` is the coordinator's
own invariant). A NEW utterance therefore barges in on an in-flight turn —
exactly like the legacy WS path where "a new utterance supersedes in-flight
work" — instead of failing: it calls ``interrupt()`` and waits (bounded) for the
non-preemptible stage to unwind. If a stage thread never returns within
``barge_in_timeout`` the new utterance fails closed with ``TURN_IN_PROGRESS``
instead of corrupting the shared machine.

No audio I/O, no microphone/speaker, no model download, no network at import or
construction time: importing this module is stdlib-only (engines/pipeline/turn
are stdlib too), and nothing runs until ``run_utterance`` is awaited. The Brain
is only asked when a turn actually reaches the thinking stage.

Known limitations (deliberate, same foundation scope as turn.py):
- A blocking stage runs via ``asyncio.to_thread`` and is NOT preemptible: a
  barge-in cancels the awaiting turn immediately (the TurnResult is interrupted,
  stale audio dropped) but the worker thread finishes in the background. A new
  utterance that needs that turn to unwind first fails closed with
  ``TURN_IN_PROGRESS`` after ``barge_in_timeout``.
- A barge-in that lands while ``brain.create_run``'s HTTP POST is still in
  flight cannot cancel that specific run: the id is not known yet. Everything
  after ``create_run`` returns is cancelled (poll stop predicate + cancel hook).
- The poll stop is cooperative: the real Brain re-checks it between polls
  (~0.4 s), so a parked turn observes a barge-in with that granularity. The
  ``cancel_run`` hook (``brain.cancel``) is best effort by contract.
- One service instance owns one coordinator and therefore one voice state
  machine: turns are serialized, and two WS clients sharing one service barge
  each other out (a single desktop microphone/voice device is the assumption).
- The read-only HTTP face (``router.py``: status/models projections) is
  untouched; the turn is reached through the Python method and the additive WS
  message types only.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import os
import threading
import weakref
from collections.abc import Callable, Mapping

from services.voice.pipeline import VoiceError, VoiceState
from services.voice.turn import DEFAULT_SAMPLE_RATE, TurnResult, VoiceTurnCoordinator

__all__ = [
    "CallableAsr",
    "CallableTts",
    "UtteranceAsr",
    "VoiceTurnService",
    "parse_utterance",
]

_DISABLED_VALUES = frozenset({"", "0", "false", "no", "off"})

# One utterance, never a stream: 4 MiB of mono PCM16 ~ 131 s at 16 kHz, well
# under the legacy WS frame budget and far above any spoken turn.
_MAX_AUDIO_BYTES = 4 * 1024 * 1024

_PCM16_TYPES = (bytes, bytearray, memoryview)


def _resolve_enabled(enabled: bool | None) -> bool:
    """Operator switch; an explicit value wins over ``ATLAS_VOICE_TURN_COORDINATOR``."""
    if enabled is not None:
        return bool(enabled)
    value = os.environ.get("ATLAS_VOICE_TURN_COORDINATOR", "1").strip().lower()
    return value not in _DISABLED_VALUES


def parse_utterance(payload: Mapping, *,
                    max_audio_bytes: int = _MAX_AUDIO_BYTES,
                    ) -> tuple[bytes | None, str | None, int | None]:
    """Validate one utterance payload: ``(audio, text, sample_rate)``.

    Exactly one of ``audio_b64`` (base64 of mono PCM16 LE) or ``text`` (an
    already-transcribed utterance) must be present. Audio answers
    ``(audio, None, sample_rate)``; text answers ``(None, text, None)``.
    Every problem is a structured ``VoiceError(VALIDATION_FAILED)`` — no bare
    ``ValueError``/``binascii.Error`` ever leaks out of the edge.
    """
    if not isinstance(payload, Mapping):
        raise VoiceError(
            "VALIDATION_FAILED", "an utterance payload must be a mapping",
            details={"type": type(payload).__name__})
    has_audio = payload.get("audio_b64") is not None
    has_text = payload.get("text") is not None
    if has_audio and has_text:
        raise VoiceError(
            "VALIDATION_FAILED", "an utterance takes audio_b64 or text, not both",
            details={"fields": ["audio_b64", "text"]})
    if not has_audio and not has_text:
        raise VoiceError(
            "VALIDATION_FAILED", "an utterance needs audio_b64 or text",
            details={"fields": ["audio_b64", "text"]})

    if has_text:
        text = payload.get("text")
        if not isinstance(text, str):
            raise VoiceError(
                "VALIDATION_FAILED", "utterance text must be a string",
                details={"type": type(text).__name__})
        return None, text, None

    encoded = payload.get("audio_b64")
    if isinstance(encoded, str):
        try:
            raw = encoded.encode("ascii")
        except UnicodeEncodeError:
            raise VoiceError(
                "VALIDATION_FAILED", "audio_b64 must be ASCII base64 text",
                details={"type": "str"}) from None
    elif isinstance(encoded, (bytes, bytearray)):
        raw = bytes(encoded)
    else:
        raise VoiceError(
            "VALIDATION_FAILED", "audio_b64 must be base64 text",
            details={"type": type(encoded).__name__})
    try:
        audio = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise VoiceError(
            "VALIDATION_FAILED", "audio_b64 is not valid base64",
            details={"cause": repr(exc)}) from exc
    if len(audio) > max_audio_bytes:
        raise VoiceError(
            "VALIDATION_FAILED", "utterance audio is too large for one turn",
            details={"bytes": len(audio), "max_bytes": max_audio_bytes})

    sample_rate = payload.get("sample_rate", DEFAULT_SAMPLE_RATE)
    try:
        rate = int(sample_rate)
    except (TypeError, ValueError):
        raise VoiceError(
            "VALIDATION_FAILED", "sample_rate must be an integer",
            details={"sample_rate": sample_rate}) from None
    if rate <= 0:
        raise VoiceError(
            "VALIDATION_FAILED", "sample_rate must be positive",
            details={"sample_rate": rate})
    return audio, None, rate


class UtteranceAsr:
    """Per-turn ASR seam: replay a text utterance, else use the audio stage.

    A text utterance is already a final transcript, so it is replayed instead
    of being fed to a speech engine. The service resets this seam for every
    turn (under its turn lock), so replay state can never leak into a later
    audio turn; an empty transcript still fails closed as
    ``EMPTY_TRANSCRIPT`` in the coordinator.
    """

    def __init__(self, audio_stage: object | None = None) -> None:
        self._audio_stage = audio_stage
        self._pending: str | None = None
        self._pending_rate: int | None = None
        self._lock = threading.Lock()

    def reset(self, text: str | None = None,
              sample_rate: int | None = None) -> None:
        """Arm the seam for the next turn (``text=None`` = audio turn)."""
        with self._lock:
            self._pending = text
            self._pending_rate = sample_rate

    def transcribe(self, audio: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE) -> str:
        with self._lock:
            text, rate = self._pending, self._pending_rate
            self._pending, self._pending_rate = None, None
        if text is not None:
            return text
        stage = self._audio_stage
        method = getattr(stage, "transcribe", None)
        if not callable(method):
            raise VoiceError(
                "MISSING_STAGE",
                "no ASR stage is wired for audio utterances",
                details={"stage": "asr", "method": "transcribe"})
        return method(audio, sample_rate if rate is None else rate)  # type: ignore[no-any-return]


class CallableAsr:
    """``AsrEngine`` seam over a ``transcribe_fn(audio, sample_rate)`` callable.

    Lets the FastAPI edge wire its existing ``Asr`` policy (cloud ASR first,
    local whisper fallback) into the coordinator without changing asr.py.
    """

    def __init__(self, transcribe_fn: Callable[[bytes, int], object]) -> None:
        if not callable(transcribe_fn):
            raise TypeError("transcribe_fn must be callable")
        self._fn = transcribe_fn

    def transcribe(self, audio: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE) -> str:
        return self._fn(audio, sample_rate)  # type: ignore[return-value]


class CallableTts:
    """``TtsEngine`` seam over a ``synth_fn(text) -> (audio, rate)`` callable.

    Lets the edge wire ``Tts.synth`` (edge / piper / dashscope fallback) into
    the coordinator without changing tts.py; the coordinator validates the
    ``(bytes, positive rate)`` shape.
    """

    def __init__(self, synth_fn: Callable[[str], object]) -> None:
        if not callable(synth_fn):
            raise TypeError("synth_fn must be callable")
        self._fn = synth_fn

    def synthesize(self, text: str) -> tuple[bytes, int]:
        return self._fn(text)  # type: ignore[return-value]


class _ServicePipeline:
    """Stage view over the injected pipeline with a service-owned ASR seam.

    The coordinator only reads ``asr`` / ``tts`` / ``machine`` (plus the
    optional ``wake`` / ``verifier`` / ``manifest`` for introspection), so a
    view keeps the injected ``VoicePipeline`` — and its frozen manifest and
    state machine — untouched while the ASR slot gains text replay.
    """

    def __init__(self, base: object, asr: object) -> None:
        self._base = base
        self.asr = asr
        self.tts = getattr(base, "tts", None)
        self.wake = getattr(base, "wake", None)
        self.verifier = getattr(base, "verifier", None)
        self.manifest = getattr(base, "manifest", ())
        self.machine = getattr(base, "machine", None)

    @property
    def state(self) -> VoiceState:
        machine = self.machine
        if machine is None:
            raise VoiceError(
                "MISSING_STAGE", "voice pipeline exposes no voice state machine",
                details={"stage": "state_machine"})
        state = machine.state
        return state if isinstance(state, VoiceState) else VoiceState(state)


class VoiceTurnService:
    """Service-level utterance handler over a ``VoiceTurnCoordinator`` (additive).

    ``pipeline`` supplies the stage seams + the frozen machine (defaults to
    ``engines.build_pipeline()``, which builds lazily and never downloads).
    ``run_creator`` is the injected reply seam (sync or async; ``str`` or a
    mapping like the brain's ``{"run_id", "state", "reply", "error"}``); when it
    is omitted, a ``brain`` must be supplied and transcripts run through
    ``brain.create_run`` / ``brain.wait_reply`` / ``brain.cancel``.

    ``enabled`` (default from ``ATLAS_VOICE_TURN_COORDINATOR``, on) is the
    opt-in/opt-out switch: a disabled service fails closed with
    ``FEATURE_DISABLED`` and never touches a stage.
    """

    def __init__(
        self,
        pipeline: object = None,
        run_creator: Callable[[str], object] | None = None,
        *,
        brain: object = None,
        clock: object = None,
        cancel_run: Callable[[str], object] | None = None,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        allowed_tools: object = None,
        timeout_sec: float = 120,
        remember: bool = True,
        enabled: bool | None = None,
        barge_in_timeout: float = 5.0,
    ) -> None:
        if pipeline is None:
            # Lazy by construction: gated default manifest, no engine imported.
            from services.voice.engines import build_pipeline

            pipeline = build_pipeline()
        if run_creator is None and brain is None:
            raise TypeError("VoiceTurnService needs a run_creator or a brain")
        if run_creator is not None and not callable(run_creator):
            raise TypeError("run_creator must be callable")
        if cancel_run is not None and not callable(cancel_run):
            raise TypeError("cancel_run must be callable when provided")
        if remember and brain is None:
            remember = False  # nothing to remember into; not an error
        if allowed_tools is not None and not isinstance(allowed_tools, (list, tuple, set, frozenset)):
            raise TypeError("allowed_tools must be a sequence when provided")
        try:
            timeout = float(timeout_sec)
            barge_timeout = float(barge_in_timeout)
        except (TypeError, ValueError):
            raise TypeError("timeout_sec/barge_in_timeout must be numbers") from None
        if timeout <= 0:
            raise ValueError("timeout_sec must be positive")
        if barge_timeout <= 0:
            raise ValueError("barge_in_timeout must be positive")

        self._pipeline = pipeline
        self._brain = brain
        self._remember = bool(remember)
        self._allowed_tools = tuple(allowed_tools or ())
        self._timeout_sec = timeout
        self._barge_in_timeout = barge_timeout
        self._enabled = _resolve_enabled(enabled)
        self._sample_rate = int(sample_rate)
        self._state_lock = threading.Lock()
        self._active_run_id: str | None = None
        self._turns = 0  # awaited service-level turns (accepted utterances)
        self._locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

        if cancel_run is None and brain is not None:
            cancel = getattr(brain, "cancel", None)
            cancel_run = cancel if callable(cancel) else None

        self._asr = UtteranceAsr(getattr(pipeline, "asr", None))
        self._view = _ServicePipeline(pipeline, self._asr)
        self._coordinator = VoiceTurnCoordinator(
            self._view,  # type: ignore[arg-type]
            run_creator if run_creator is not None else self._brain_turn,
            clock,
            cancel_run=cancel_run,
            sample_rate=self._sample_rate,
        )

    # -- introspection (read-only, additive) -------------------------------

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def pipeline(self) -> object:
        """The injected pipeline (the coordinator sees a stage view over it)."""
        return self._pipeline

    @property
    def coordinator(self) -> VoiceTurnCoordinator:
        return self._coordinator

    @property
    def state(self) -> VoiceState:
        return self._coordinator.state

    @property
    def generation(self) -> int:
        return self._coordinator.generation

    @property
    def in_turn(self) -> bool:
        return self._coordinator.in_turn

    @property
    def turn_count(self) -> int:
        """Coordinated turns actually run (a rejected utterance is not one)."""
        return self._coordinator.turn_count

    @property
    def accepted_turns(self) -> int:
        with self._state_lock:
            return self._turns

    @property
    def active_run_id(self) -> str | None:
        with self._state_lock:
            return self._active_run_id

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    # -- barge-in ----------------------------------------------------------

    def interrupt(self) -> bool:
        """Barge-in: invalidate the in-flight turn and return to listening.

        Synchronous and never raises (a WS handler or a stage worker may call
        it): the coordinator bumps its generation, cancels the awaited run and
        drops stale transcripts/replies/TTS audio. Returns True iff a turn was
        actually in flight. A brain-backed poll stops cooperatively and its run
        is cancelled upstream; a non-preemptible stage thread finishes in the
        background (the turn itself already returned as interrupted).
        """
        return self._coordinator.interrupt()

    # -- the service-level turn -------------------------------------------

    async def run_utterance(self, audio_bytes: object = None, *, text: object = None,
                            sample_rate: int | None = None) -> TurnResult:
        """Run one service-level turn from audio bytes OR a text utterance.

        Returns the coordinator's frozen ``TurnResult`` (text, reply,
        audio_out, interrupted, generation, sample_rate, duration_ms,
        turn_id). A new utterance barges in on an in-flight turn (the legacy
        WS "a new utterance supersedes in-flight work" rule) instead of
        failing with ``TURN_IN_PROGRESS``; only a stage that cannot unwind
        within ``barge_in_timeout`` makes the new turn fail closed.
        ``sample_rate`` describes the audio bytes of an audio utterance; a
        text utterance is already a transcript and ignores it.

        Raises ``TypeError`` for a wrong Python type and structured
        ``VoiceError`` for everything else (``FEATURE_DISABLED``,
        ``VALIDATION_FAILED``, ``MISSING_STAGE``, ``EMPTY_TRANSCRIPT``,
        ``RUN_FAILED``, ``TTS_FAILED``, ...).
        """
        if not self._enabled:
            raise VoiceError(
                "FEATURE_DISABLED",
                "voice turn handling is disabled by configuration",
                details={"env": "ATLAS_VOICE_TURN_COORDINATOR"})
        if audio_bytes is not None and not isinstance(audio_bytes, _PCM16_TYPES):
            raise TypeError(
                f"audio_bytes must be bytes-like, got {type(audio_bytes).__name__}")
        if text is not None and not isinstance(text, str):
            raise TypeError(f"text must be a str, got {type(text).__name__}")
        if (audio_bytes is None) == (text is None):
            raise VoiceError(
                "VALIDATION_FAILED",
                "a turn needs exactly one of audio_bytes or text",
                details={"audio_given": audio_bytes is not None,
                         "text_given": text is not None})
        if audio_bytes is not None and sample_rate is not None:
            try:
                rate = int(sample_rate)
            except (TypeError, ValueError):
                raise VoiceError(
                    "VALIDATION_FAILED", "sample_rate must be an integer",
                    details={"sample_rate": sample_rate}) from None
            if rate <= 0:
                raise VoiceError(
                    "VALIDATION_FAILED", "sample_rate must be positive",
                    details={"sample_rate": rate})
        else:
            rate = self._sample_rate

        await self._supersede_in_flight_turn()
        async with self._turn_lock():
            # A turn may have started between the check and the lock: the
            # newest utterance wins, so barge it in rather than fail.
            await self._supersede_in_flight_turn()
            with self._state_lock:
                self._turns += 1
            self._asr.reset(text, rate if audio_bytes is not None else None)
            try:
                result = await self._coordinator.run_turn(
                    b"" if audio_bytes is None else audio_bytes)  # type: ignore[arg-type]
            finally:
                self._asr.reset()
        self._remember_turn(result)
        return result

    async def handle_utterance(self, payload: Mapping) -> TurnResult:
        """Run one turn from a WS/HTTP payload (``audio_b64`` or ``text``)."""
        audio, text, rate = parse_utterance(payload)
        if audio is not None:
            return await self.run_utterance(audio, sample_rate=rate)
        return await self.run_utterance(text=text)

    # -- brain-backed run_creator -----------------------------------------

    def _brain_turn(self, text: str) -> object:
        """Default run_creator: transcript -> brain run -> reply mapping.

        Runs in a worker thread (``asyncio.to_thread`` in the coordinator).
        ``create_run`` returns the run id immediately (the frozen brain shape),
        the poll lives in ``wait_reply`` with a cooperative stop predicate, and
        a barge-in that ends the poll as ``interrupted`` cancels the run
        upstream instead of leaving it burning on the gateway.
        """
        brain = self._brain
        created = brain.create_run(text, allowed_tools=list(self._allowed_tools))
        if not isinstance(created, Mapping):
            raise VoiceError(
                "RUN_FAILED",
                f"brain.create_run returned {type(created).__name__}, expected a mapping",
                details={"type": type(created).__name__})
        run_id = created.get("run_id")
        if created.get("error"):
            return {"run_id": run_id, "state": "failed", "reply": "",
                    "error": created.get("error")}
        self._note_run(run_id)
        try:
            result = brain.wait_reply(run_id, self._timeout_sec, self._stale_watch())
        finally:
            self._clear_run(run_id)
        if isinstance(result, Mapping) and str(result.get("state")) == "interrupted":
            self._cancel_upstream(run_id)
        return result

    def _stale_watch(self) -> Callable[[], bool]:
        """Cooperative stop predicate for a parked brain poll.

        Snapshot the coordinator generation when the run starts: every
        ``interrupt()`` (service or WS barge-in) bumps it, and a superseded
        turn leaves ``in_turn``, so the poll returns "interrupted" at once
        instead of polling a dead turn to its budget deadline.
        """
        coordinator = self._coordinator
        generation = coordinator.generation

        def stopped() -> bool:
            return (not coordinator.in_turn) or coordinator.generation != generation

        return stopped

    def _cancel_upstream(self, run_id: object) -> None:
        """Best-effort upstream cancel; never masks the turn that triggered it."""
        if not run_id or self._brain is None:
            return
        cancel = getattr(self._brain, "cancel", None)
        if not callable(cancel):
            return
        try:
            cancel(str(run_id))
        except Exception:  # noqa: BLE001 - barge-in cleanup is best effort
            pass

    def _remember_turn(self, result: TurnResult) -> None:
        """Keep the rolling context on a completed spoken turn (legacy parity)."""
        if not self._remember or self._brain is None:
            return
        if result.interrupted or not result.text or not result.reply:
            return
        remember = getattr(self._brain, "remember", None)
        if not callable(remember):
            return
        try:
            remember(result.text, result.reply)
        except Exception:  # noqa: BLE001 - memory is a side effect of a finished turn
            pass

    def _note_run(self, run_id: object) -> None:
        """Track the run a brain-backed turn is waiting on (observability)."""
        with self._state_lock:
            self._active_run_id = str(run_id) if run_id else None

    def _clear_run(self, run_id: object) -> None:
        """Clear the tracked run, unless a newer turn already replaced it."""
        with self._state_lock:
            if self._active_run_id == (str(run_id) if run_id else None):
                self._active_run_id = None

    # -- turn serialization / barge-in helpers ----------------------------

    def _turn_lock(self) -> asyncio.Lock:
        """Per-event-loop turn lock (a service may be reused across loops)."""
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[loop] = lock
        return lock

    async def _supersede_in_flight_turn(self) -> None:
        if not self._coordinator.in_turn:
            return
        self.interrupt()
        await self._await_turn_clear()

    async def _await_turn_clear(self) -> None:
        """Wait (bounded) for an interrupted turn to unwind its non-preemptible stage."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._barge_in_timeout
        while self._coordinator.in_turn:
            if loop.time() >= deadline:
                raise VoiceError(
                    "TURN_IN_PROGRESS",
                    "the interrupted turn is still unwinding; retry when its stage returns",
                    details={"state": self._coordinator.state.value,
                             "timeout_s": self._barge_in_timeout})
            await asyncio.sleep(0.005)