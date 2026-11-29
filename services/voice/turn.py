"""Voice conversation TURN COORDINATOR (additive): one utterance -> one reply.

``services/voice/pipeline.py`` freezes the four stage Protocols + the
idle/listening/thinking/speaking machine; ``engines.py`` supplies adapters and
deterministic fakes; ``service.py`` (FastAPI/WS edge) and ``brain.py`` (gateway
run) stay untouched. This module is the missing orchestration seam: an async,
fully injectable driver that executes exactly one turn over the frozen seams.

Per-turn legal cycle (the machine enforces every edge)::

    idle -> listening -> thinking -> speaking -> idle
                              ^ ASR transcribe(audio)
    run_creator(text) --------^          TTS synthesize(reply) ----^

Barge-in / interrupt::
    thinking|speaking -> listening   (generation++ ; stale TTS/text/reply dropped)

Contract rules mirrored from service.py's proven WS path:
- The turn owns a generation. Every turn takes a fresh generation and every
  ``interrupt()`` bumps it, so a stage that completes late can only DELIVER if
  its generation is still current; stale transcripts, replies and TTS audio are
  discarded instead of being handed to the caller (contracts/
  channel-audio-desktop.md: stale-generation audio/transcripts are dropped).
- Audio is never real: stages are injectable fakes/adapters. ``audio_bytes`` is
  mono PCM16 little-endian, the frozen audio-stream format; TTS stays the
  ``(audio_bytes, sample_rate)`` seam, so the caller never guesses the rate.
- Fail closed with structured ``VoiceError``: MISSING_STAGE (no asr/tts, or a
  stage object without its method), ILLEGAL_STATE (turn requested from a state
  that is neither idle nor listening), TURN_IN_PROGRESS (concurrent turn),
  EMPTY_TRANSCRIPT / EMPTY_REPLY, ASR_FAILED / RUN_FAILED / TTS_FAILED (stage
  failure; the machine is recovered to idle first), TURN_FAILED (anything else).
  Illegal machine edges keep raising ILLEGAL_TRANSITION from the machine.
- Nothing is downloaded, recorded or inferred here: stdlib only, no network,
  no model, no audio device. ``asyncio.to_thread`` keeps blocking stages off the
  event loop (the same pattern as service.py's ``asyncio.to_thread`` calls).

Known limitations (deliberate, foundation scope):
- ``pipeline.wake`` is NOT consulted: wake is optional/BYO and no rights-clean
  pinned wake model exists, so a coordinated turn starts at ``listening`` — the
  caller decided the wake already fired (exactly like service.py on utterance).
- A sync ``run_creator`` that blocks inside ``asyncio.to_thread`` cannot be
  killed mid-call: ``interrupt()`` cancels the await and drops its result, but
  the worker thread finishes in the background (threads are not preemptible).
- Run cancellation is injectable (``cancel_run``) and best-effort; a run id is
  only known once ``run_creator`` returned it, so a barge-in that lands while
  ``run_creator`` is still in flight cancels the local await, not the remote
  run (pass a run-creating callable that returns promptly — brain.create_run's
  shape — and let wait/poll live inside it, or cancel upstream like service.py).
"""
from __future__ import annotations

import asyncio
import inspect
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from services.voice.pipeline import VoiceError, VoicePipeline, VoiceState

__all__ = [
    "DEFAULT_SAMPLE_RATE",
    "TurnResult",
    "VoiceTurnCoordinator",
]

# Frozen audio-stream default (mono PCM16 LE). The ASR seam takes it as an
# argument so a BYO 8 kHz engine stays usable without touching this module.
DEFAULT_SAMPLE_RATE = 16000

# A turn may start from idle (fresh) or listening (the previous turn was barged
# in and already returned to listening). thinking/speaking without an in-flight
# turn means the machine was moved externally: fail closed.
_START_STATES = frozenset({VoiceState.IDLE, VoiceState.LISTENING})

# A run report that says the run itself was cancelled upstream (brain.wait_reply
# answers state="interrupted"|"cancelled"): not an error, just a dead turn.
_RUN_INTERRUPTED_STATES = frozenset({"interrupted", "cancelled"})

# Accepted reply keys in a run_creator mapping (brain.create_run/wait_reply
# answer {"run_id", "state", "reply", "error"}; the others are tolerated shapes).
_REPLY_KEYS = ("reply", "text", "content")

_STAGE_METHODS = {"asr": "transcribe", "tts": "synthesize"}

_PCM16_TYPES = (bytes, bytearray, memoryview)


@dataclass(frozen=True)
class TurnResult:
    """One finished voice turn (frozen: receivers cannot mutate a turn).

    ``text`` final ASR transcript, ``reply`` run reply text, ``audio_out``
    mono PCM16 TTS audio (``b""`` when interrupted — stale TTS is dropped, not
    returned), ``interrupted`` True iff a barge-in invalidated this turn. The
    additive fields below exist so a caller never has to guess the generation,
    the TTS rate or the turn's measured duration; a turn that never reached the
    mouth reports ``sample_rate=0``.
    """

    text: str
    reply: str
    audio_out: bytes
    interrupted: bool
    generation: int = 0
    sample_rate: int = 0
    duration_ms: float = 0.0
    turn_id: str = ""


def _coerce_clock(clock: object) -> Callable[[], float]:
    """Accept a clock callable, or an object exposing monotonic()/now()."""
    if clock is None:
        return time.monotonic
    if callable(clock):
        return clock  # type: ignore[return-value]
    for attr in ("monotonic", "now"):
        method = getattr(clock, attr, None)
        if callable(method):
            return method  # type: ignore[return-value]
    raise TypeError("clock must be callable or expose monotonic()/now()")


class VoiceTurnCoordinator:
    """Drive one voice turn over an injectable ``VoicePipeline`` (additive).

    ``pipeline`` supplies the stage seams + the machine; ``run_creator`` turns
    the transcript into a reply (sync or async; ``str`` or a mapping like the
    brain's ``{"run_id", "state", "reply", "error"}``); ``clock`` is any
    zero-arg monotonic-seconds callable (fake clock in tests) used for the
    measured ``duration_ms``. ``cancel_run`` is an optional best-effort hook
    called with a known run id when a turn is dropped as stale.

    The coordinator never bypasses the machine: an edge it is not allowed to
    take raises ILLEGAL_TRANSITION and leaves the state untouched, and any
    failure path first recovers the machine to idle. It also never runs two
    turns at once (TURN_IN_PROGRESS) — one turn, one generation.
    """

    def __init__(
        self,
        pipeline: VoicePipeline,
        run_creator: Callable[[str], object],
        clock: object = None,
        *,
        cancel_run: Callable[[str], object] | None = None,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
    ) -> None:
        if pipeline is None:
            raise TypeError("pipeline must be a VoicePipeline, got None")
        if run_creator is None or not callable(run_creator):
            raise TypeError("run_creator must be callable")
        if cancel_run is not None and not callable(cancel_run):
            raise TypeError("cancel_run must be callable when provided")
        rate = int(sample_rate)
        if rate <= 0:
            raise ValueError("sample_rate must be positive")

        self._pipeline = pipeline
        self._run_creator = run_creator
        self._cancel_run = cancel_run
        self._clock = _coerce_clock(clock)
        self._sample_rate = rate
        # Guards the generation / in-turn bookkeeping AND every machine
        # transition, so a barge-in from another thread can never interleave a
        # transition mid-turn. Never held across an await.
        self._lock = threading.RLock()
        self._generation = 0  # first turn reports generation 1 (wire convention)
        self._turn_count = 0
        self._in_turn = False
        self._active_task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    # -- introspection (read-only, additive) -------------------------------

    @property
    def pipeline(self) -> VoicePipeline:
        return self._pipeline

    @property
    def state(self) -> VoiceState:
        return self._machine().state

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def in_turn(self) -> bool:
        with self._lock:
            return self._in_turn

    @property
    def turn_count(self) -> int:
        with self._lock:
            return self._turn_count

    # -- barge-in ----------------------------------------------------------

    def interrupt(self) -> bool:
        """Barge-in: invalidate the in-flight turn and return to listening.

        Synchronous on purpose (the WS edge calls it from a message handler, a
        test may call it from the stage it is blocking): it bumps the
        generation, cancels the awaited run task when there is one, and moves
        thinking/speaking back to listening. Returns True iff a turn was in
        flight. Never awaits, never raises for an idle machine.
        """
        with self._lock:
            interrupted = self._in_turn
            self._generation += 1
            task = self._active_task
        try:
            self._return_to_listening()
        except VoiceError:
            pass  # best-effort recovery: never break a barge-in on a bad edge
        self._cancel_task(task)
        return interrupted

    # -- the turn ----------------------------------------------------------

    async def run_turn(self, audio_bytes: bytes) -> TurnResult:
        """Run one turn: listening -> ASR -> thinking -> run -> speaking -> TTS -> idle.

        Raises structured ``VoiceError`` for a missing stage, an illegal start
        state, a concurrent turn, an empty transcript/reply or a stage failure
        (after recovering the machine to idle). A barge-in does not raise: it
        answers ``TurnResult(interrupted=True)`` with every stale payload
        dropped (text/reply/audio are ``""``/``b""``).
        """
        if not isinstance(audio_bytes, _PCM16_TYPES):
            raise TypeError(
                f"audio_bytes must be bytes-like, got {type(audio_bytes).__name__}")
        machine = self._machine()
        asr = self._stage("asr")
        tts = self._stage("tts")

        with self._lock:
            if self._in_turn:
                raise VoiceError(
                    "TURN_IN_PROGRESS",
                    "a voice turn is already in flight; interrupt it first",
                    details={"state": machine.state.value,
                             "generation": self._generation},
                )
            state = machine.state
            if state not in _START_STATES:
                raise VoiceError(
                    "ILLEGAL_STATE",
                    f"voice turn requires idle or listening, machine is {state.value}",
                    details={"state": state.value,
                             "generation": self._generation},
                )
            self._in_turn = True
            self._generation += 1  # one generation per turn (wire parity); barge-in adds another
            gen = self._generation
            self._turn_count += 1
            turn_id = f"turn_{self._turn_count:04d}"
            self._loop = asyncio.get_running_loop()
            if state is VoiceState.IDLE:
                machine.transition(VoiceState.LISTENING)  # legal by construction

        started = self._now()
        run_id: str | None = None
        try:
            # listening -> ASR
            raw_text = await self._stage_call(
                "asr", asr.transcribe, bytes(audio_bytes), self._sample_rate,
                details={"turn_id": turn_id, "generation": gen})
            if self._is_stale(gen):
                return await self._interrupted_result(turn_id, gen, started)
            if not isinstance(raw_text, str):
                raise VoiceError(
                    "ASR_FAILED",
                    f"ASR returned {type(raw_text).__name__}, expected str",
                    details={"turn_id": turn_id, "generation": gen},
                )
            text = raw_text.strip()
            if not text:
                raise VoiceError(
                    "EMPTY_TRANSCRIPT",
                    "ASR produced an empty transcript; the turn is dropped",
                    details={"turn_id": turn_id, "generation": gen},
                )

            # listening -> thinking
            with self._lock:
                stale = self._is_stale_locked(gen)
                if not stale:
                    machine.transition(VoiceState.THINKING)
            if stale:
                return await self._interrupted_result(turn_id, gen, started)

            # thinking -> run_creator -> reply
            outcome = await self._run_creator_turn(text, turn_id, gen)
            if self._is_stale(gen):
                return await self._interrupted_result(turn_id, gen, started)

            reply, run_id, run_state = self._read_run_outcome(
                outcome, turn_id=turn_id, gen=gen)
            if run_state in _RUN_INTERRUPTED_STATES:
                self._return_to_listening()
                return TurnResult(
                    text=text, reply="", audio_out=b"", interrupted=True,
                    generation=gen, sample_rate=0,
                    duration_ms=self._elapsed_ms(started), turn_id=turn_id)
            if not reply:
                raise VoiceError(
                    "EMPTY_REPLY",
                    "the run produced no reply text; nothing to speak",
                    details={"turn_id": turn_id, "generation": gen},
                )

            # thinking -> speaking
            with self._lock:
                stale = self._is_stale_locked(gen)
                if not stale:
                    machine.transition(VoiceState.SPEAKING)
            if stale:
                await self._cancel_run_if_any(run_id)
                return await self._interrupted_result(turn_id, gen, started)

            # speaking -> TTS (the mouth)
            audio, rate = self._read_tts_result(
                await self._stage_call(
                    "tts", tts.synthesize, reply,
                    details={"turn_id": turn_id, "generation": gen}),
                turn_id=turn_id, gen=gen)

            if self._is_stale(gen):
                # Barge-in landed while TTS ran: the audio is stale — drop it
                # instead of handing b"" or a mismatched rate to the caller.
                await self._cancel_run_if_any(run_id)
                return await self._interrupted_result(turn_id, gen, started)

            # speaking -> idle (playback end; the full cycle closes here)
            with self._lock:
                stale = self._is_stale_locked(gen)
                if not stale:
                    machine.transition(VoiceState.IDLE)
            if stale:
                await self._cancel_run_if_any(run_id)
                return await self._interrupted_result(turn_id, gen, started)

            return TurnResult(
                text=text, reply=reply, audio_out=audio, interrupted=False,
                generation=gen, sample_rate=rate,
                duration_ms=self._elapsed_ms(started), turn_id=turn_id)

        except asyncio.CancelledError:
            if self._is_stale(gen):
                # interrupt() cancelled the awaited run task, not this turn.
                return await self._interrupted_result(turn_id, gen, started)
            self._recover_to_idle()
            raise
        except VoiceError:
            self._recover_to_idle()
            raise
        except Exception as exc:
            self._recover_to_idle()
            raise VoiceError(
                "TURN_FAILED",
                f"voice turn failed: {type(exc).__name__}",
                details={"turn_id": turn_id, "generation": gen,
                         "cause": repr(exc)},
            ) from exc
        finally:
            with self._lock:
                self._in_turn = False
                self._active_task = None
                self._loop = None

    # -- seams -------------------------------------------------------------

    def _machine(self):
        machine = getattr(self._pipeline, "machine", None)
        if machine is None or not hasattr(machine, "transition") or not hasattr(machine, "state"):
            raise VoiceError(
                "MISSING_STAGE",
                "voice pipeline exposes no voice state machine",
                details={"stage": "state_machine"},
            )
        return machine

    def _stage(self, name: str):
        method = _STAGE_METHODS[name]
        stage = getattr(self._pipeline, name, None)
        if stage is None or not callable(getattr(stage, method, None)):
            raise VoiceError(
                "MISSING_STAGE",
                f"voice turn has no injected {name!r} stage ({method})",
                details={"stage": name, "method": method},
            )
        return stage

    async def _invoke(self, fn: Callable[..., object], *args: object) -> object:
        """Call a stage off the loop (blocking-capable) or await a coroutine."""
        if inspect.iscoroutinefunction(fn):
            return await fn(*args)
        result = await asyncio.to_thread(fn, *args)
        if inspect.isawaitable(result):
            return await result
        return result

    async def _stage_call(self, label: str, fn: Callable[..., object],
                          *args: object, details: dict | None = None) -> object:
        """Run one stage, mapping failures to VoiceError(<LABEL>_FAILED)."""
        try:
            return await self._invoke(fn, *args)
        except (VoiceError, asyncio.CancelledError):
            raise
        except Exception as exc:
            raise VoiceError(
                f"{label.upper()}_FAILED",
                f"{label} stage failed: {type(exc).__name__}",
                details={"stage": label, "cause": repr(exc), **(details or {})},
            ) from exc

    async def _run_creator_turn(self, text: str, turn_id: str, gen: int) -> object:
        """Await the run creator as a cancellable task (barge-in can kill it)."""
        task = asyncio.ensure_future(self._stage_call(
            "run", self._run_creator, text,
            details={"turn_id": turn_id, "generation": gen}))
        with self._lock:
            self._active_task = task
        try:
            return await task
        finally:
            with self._lock:
                if self._active_task is task:
                    self._active_task = None

    async def _cancel_run_if_any(self, run_id: str | None) -> None:
        """Best-effort upstream cancel for a dropped turn (never masks it)."""
        if not run_id or self._cancel_run is None:
            return
        try:
            await self._invoke(self._cancel_run, run_id)
        except Exception:
            pass

    # -- result parsing ----------------------------------------------------

    def _read_run_outcome(self, outcome: object, *, turn_id: str, gen: int):
        """Normalize run_creator output to (reply, run_id, run_state)."""
        details = {"turn_id": turn_id, "generation": gen}
        if isinstance(outcome, str):
            return outcome.strip(), None, "succeeded"
        if isinstance(outcome, Mapping):
            error = outcome.get("error")
            if error:
                message = (error.get("message") if isinstance(error, Mapping)
                           else str(error))
                raise VoiceError(
                    "RUN_FAILED",
                    f"the run failed: {message}",
                    details={**details, "error": error},
                )
            run_id = outcome.get("run_id") or outcome.get("id")
            run_state = str(outcome.get("state") or "succeeded")
            reply = ""
            for key in _REPLY_KEYS:
                value = outcome.get(key)
                if isinstance(value, str):
                    reply = value
                    break
            else:
                output = outcome.get("output")
                if isinstance(output, Mapping) and isinstance(output.get("content"), str):
                    reply = output["content"]
            return reply.strip(), (str(run_id) if run_id else None), run_state
        raise VoiceError(
            "RUN_FAILED",
            f"run_creator returned {type(outcome).__name__}, expected str or mapping",
            details={**details, "type": type(outcome).__name__},
        )

    def _read_tts_result(self, result: object, *, turn_id: str,
                         gen: int) -> tuple[bytes, int]:
        """Validate the mouth seam: (audio_bytes, positive sample_rate)."""
        details = {"turn_id": turn_id, "generation": gen}
        if not isinstance(result, (tuple, list)) or len(result) != 2:
            raise VoiceError(
                "TTS_FAILED",
                "TTS must return (audio_bytes, sample_rate)",
                details={**details, "got": type(result).__name__},
            )
        audio, sample_rate = result
        if not isinstance(audio, _PCM16_TYPES):
            raise VoiceError(
                "TTS_FAILED",
                f"TTS audio must be bytes, got {type(audio).__name__}",
                details=details,
            )
        try:
            rate = int(sample_rate)
        except (TypeError, ValueError):
            raise VoiceError(
                "TTS_FAILED",
                f"TTS sample_rate must be an int, got {type(sample_rate).__name__}",
                details=details,
            ) from None
        if rate <= 0:
            raise VoiceError(
                "TTS_FAILED",
                f"TTS sample_rate must be positive, got {rate}",
                details=details,
            )
        return bytes(audio), rate

    # -- state/generation helpers (lock held only for short mutations) ----

    def _is_stale(self, gen: int) -> bool:
        with self._lock:
            return self._generation != gen

    def _is_stale_locked(self, gen: int) -> bool:
        return self._generation != gen

    async def _interrupted_result(self, turn_id: str, gen: int,
                                  started: float) -> TurnResult:
        """Answer a barged-in turn: listening, every stale payload dropped."""
        self._return_to_listening()
        return TurnResult(
            text="", reply="", audio_out=b"", interrupted=True,
            generation=gen, sample_rate=0,
            duration_ms=self._elapsed_ms(started), turn_id=turn_id)

    def _return_to_listening(self) -> None:
        """thinking|speaking -> listening (barge-in resting state)."""
        with self._lock:
            machine = self._machine()
            if machine.state in (VoiceState.IDLE, VoiceState.LISTENING):
                return
            machine.transition(VoiceState.LISTENING)

    def _recover_to_idle(self) -> None:
        """Recovery after a failed turn: any active state -> idle (legal edge).

        Best-effort: a recovery problem must never mask the original error.
        """
        try:
            with self._lock:
                machine = self._machine()
                if machine.state is VoiceState.IDLE:
                    return
                machine.transition(VoiceState.IDLE)
        except VoiceError:
            pass

    def _cancel_task(self, task: asyncio.Task | None) -> None:
        """Cancel the awaited run task from the loop thread or another thread."""
        if task is None or task.done():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        loop = self._loop
        if running is not None and running is loop:
            task.cancel()
            return
        if loop is not None:
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass  # loop already closed: the turn is over anyway
            return
        task.cancel()

    def _now(self) -> float:
        return float(self._clock())

    def _elapsed_ms(self, started: float) -> float:
        return round((self._now() - started) * 1000.0, 3)