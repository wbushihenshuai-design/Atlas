"""Voice engine adapters FOUNDATION (P08/P09): real-engine seams + fakes.

``services/voice/pipeline.py`` freezes four stage Protocols:
WakeDetector.detect / AsrEngine.transcribe / TtsEngine.synthesize /
SpeakerVerifier.verify. This module adds adapters that structurally implement
those shapes over a narrow engine backend, deterministic fakes for tests, and a
manifest-driven pipeline builder — the same seams a future Go/ONNX sidecar or
BYO engine plugs into.

House rules enforced here:
- Heavy imports (sherpa_onnx, piper, onnxruntime, numpy, ...) happen INSIDE
  methods — never at module import — following asr.py's lazy ``_ensure()``.
  Importing this module is stdlib-only and safe on a machine with no ML stack.
- Engines are built lazily too: an adapter calls its injectable
  ``engine_factory(spec)`` on the FIRST stage call, so importing this module,
  constructing adapters or building a pipeline touches no ML stack. Tests inject
  fakes through that same seam; ``default_engine_factory`` returns the real
  backend, which imports its dependency only when first used.
- Nothing is downloaded, recorded or inferred here. Real backends resolve
  conventional artifacts from a local directory (``ATLAS_MODEL_DIR`` or
  ``models/<id>``) and fail closed with MODEL_NOT_PROVISIONED instead of
  fetching. They are reference wiring; the exact file layouts/engine APIs are
  verified at provisioning time (no real model exists in this foundation).
- The distribution gate is unchanged: ``build_adapters`` / ``build_pipeline``
  run ``gate_manifest`` FIRST, so a CC-BY-NC-SA or film-character model raises
  LICENSE_REJECTED and no engine/adapter is constructed.

Wiring notes: the ``kind`` vocabulary is wake | asr | tts | vad | voiceprint.
There is no rights-clean pinned wake model yet and no wake adapter, so a wake
spec makes ``build_pipeline`` fail closed with UNSUPPORTED_KIND (BYO wake
detectors are still injectable directly into ``VoicePipeline`` for personal
use, which is not gated). VAD has no slot in the frozen ``VoicePipeline``
container; ``SileroVadAdapter`` conforms to the boolean audio-gate shape and is
exposed through ``build_adapters`` for callers that gate a turn.
"""
from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterable
from typing import Protocol, runtime_checkable

from services.voice.pipeline import (
    ModelSpec,
    VoiceError,
    VoicePipeline,
    build_default_manifest,
    gate_manifest,
)

__all__ = [
    "AsrBackend",
    "TtsBackend",
    "VadBackend",
    "SpeakerBackend",
    "EngineFactory",
    "default_engine_factory",
    "SherpaAsrAdapter",
    "SherpaTtsAdapter",
    "SileroVadAdapter",
    "CamppSpeakerAdapter",
    "FakeAsr",
    "FakeTts",
    "FakeVad",
    "FakeSpeaker",
    "build_adapters",
    "build_pipeline",
]

_DEFAULT_SAMPLE_RATE = 16000
# tts.py's synth seam answers (b"", 24000) for empty text; mirror that so a
# receiver never has to guess a rate, without touching an engine.
_TTS_FALLBACK_SAMPLE_RATE = 24000


# Engine-side seams. An engine factory returns one of these; the adapters do
# input validation, laziness, error mapping and Protocol conformance, so tests
# can inject any duck-typed object with the same single method.
@runtime_checkable
class AsrBackend(Protocol):
    """Engine-side ASR: PCM16 in -> final transcript out."""

    def transcribe(self, audio: bytes, sample_rate: int) -> str: ...


@runtime_checkable
class TtsBackend(Protocol):
    """Engine-side TTS: text in -> (audio_bytes, sample_rate) out."""

    def synthesize(self, text: str) -> tuple[bytes, int]: ...


@runtime_checkable
class VadBackend(Protocol):
    """Engine-side VAD: is there speech in this frame? (16 kHz mono PCM16)."""

    def is_speech(self, audio: bytes, sample_rate: int) -> bool: ...


@runtime_checkable
class SpeakerBackend(Protocol):
    """Engine-side voiceprint check: does ``audio`` match ``speaker_id``?"""

    def verify(self, audio: bytes, speaker_id: str, sample_rate: int) -> bool: ...


EngineFactory = Callable[[ModelSpec], object]


def _call_stage(spec: ModelSpec, method: Callable[..., object], *args: object) -> object:
    """Run one engine call, mapping engine failures to VoiceError(ENGINE_FAILED).

    A VoiceError raised by the engine itself is preserved (structured details
    survive); everything else is wrapped with the spec id and a repr cause.
    """
    try:
        return method(*args)
    except VoiceError:
        raise
    except Exception as exc:
        raise VoiceError(
            "ENGINE_FAILED",
            f"{spec.kind} engine failed for model {spec.id!r}",
            details={"id": spec.id, "kind": spec.kind, "cause": repr(exc)},
        ) from exc


# ---------------------------------------------------------------------------
# Local artifact resolution (no network, no download, fail closed)
# ---------------------------------------------------------------------------

def _artifact_dir(spec: ModelSpec) -> str:
    """Local artifact directory for ``spec`` — never a fetch.

    ``ATLAS_MODEL_DIR`` overrides the root; otherwise ``models/<id>`` under the
    repo. ``spec.source`` is used only when it already points at a local
    directory (a BYO checkout), never as a download instruction.
    """
    source = spec.source or ""
    if source and os.path.isdir(source):
        return source
    root = os.environ.get("ATLAS_MODEL_DIR")
    if not root:
        repo_root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
        root = os.path.join(repo_root, "models")
    return os.path.join(root, spec.id)


def _require_artifacts(spec: ModelSpec, names: Iterable[str]) -> str:
    """Return the artifact dir, or fail closed with MODEL_NOT_PROVISIONED."""
    root = _artifact_dir(spec)
    missing = [n for n in names if not os.path.isfile(os.path.join(root, n))]
    if missing:
        raise VoiceError(
            "MODEL_NOT_PROVISIONED",
            f"model {spec.id!r} has no local artifacts (this foundation never downloads)",
            details={"id": spec.id, "path": root, "missing": missing},
        )
    return root


def _pcm16_to_float32(audio: bytes) -> object:
    """Mono PCM16 little-endian bytes -> float32 samples (numpy, lazily)."""
    import numpy as np

    return np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0


def _float32_to_pcm16(samples: object) -> bytes:
    """float32 samples in [-1, 1] -> mono PCM16 little-endian bytes."""
    import numpy as np

    pcm = np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0)
    return (pcm * 32767.0).astype("<i2").tobytes()


# ---------------------------------------------------------------------------
# Real backends (reference wiring): the import is inside ``_ensure``
# ---------------------------------------------------------------------------

class _SherpaOnnxAsrBackend:
    """Parakeet (CC-BY-4.0) via sherpa-onnx OfflineRecognizer (transducer).

    Conventional artifact layout in ``<artifact_dir>``: encoder.onnx,
    decoder.onnx, joiner.onnx, tokens.txt. ``sherpa_onnx`` is imported in
    ``_ensure`` on the first ``transcribe`` call, never at module load.
    """

    _ARTIFACTS = ("encoder.onnx", "decoder.onnx", "joiner.onnx", "tokens.txt")

    def __init__(self, spec: ModelSpec) -> None:
        self.spec = spec
        self._recognizer = None
        self._lock = threading.Lock()

    def _ensure(self):
        if self._recognizer is not None:
            return self._recognizer
        with self._lock:
            if self._recognizer is not None:
                return self._recognizer
            root = _require_artifacts(self.spec, self._ARTIFACTS)
            try:
                import sherpa_onnx
            except Exception as exc:  # ImportError and friends
                raise VoiceError(
                    "ENGINE_UNAVAILABLE",
                    "sherpa-onnx is not installed (offline ASR backend unavailable)",
                    details={"id": self.spec.id, "kind": self.spec.kind,
                             "cause": repr(exc)},
                ) from exc
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
                encoder=os.path.join(root, "encoder.onnx"),
                decoder=os.path.join(root, "decoder.onnx"),
                joiner=os.path.join(root, "joiner.onnx"),
                tokens=os.path.join(root, "tokens.txt"),
                num_threads=1,
                sample_rate=_DEFAULT_SAMPLE_RATE,
                feature_dim=80,
                decoding_method="greedy_search",
            )
            return self._recognizer

    def transcribe(self, audio: bytes, sample_rate: int = _DEFAULT_SAMPLE_RATE) -> str:
        recognizer = self._ensure()
        stream = recognizer.create_stream()
        stream.accept_waveform(sample_rate, _pcm16_to_float32(audio))
        stream.input_finished()
        recognizer.decode_stream(stream)
        return (getattr(stream, "result", "") or "")


class _SherpaOnnxTtsBackend:
    """Kokoro (Apache-2.0) via sherpa-onnx OfflineTts (kokoro model family).

    Conventional artifact layout: model.onnx, voices.bin, tokens.txt and an
    espeak-ng-data/ dir. The import stays inside ``_ensure``.
    """

    _ARTIFACTS = ("model.onnx", "voices.bin", "tokens.txt")

    def __init__(self, spec: ModelSpec) -> None:
        self.spec = spec
        self._tts = None
        self._lock = threading.Lock()

    def _ensure(self):
        if self._tts is not None:
            return self._tts
        with self._lock:
            if self._tts is not None:
                return self._tts
            root = _require_artifacts(self.spec, self._ARTIFACTS)
            try:
                import sherpa_onnx
            except Exception as exc:
                raise VoiceError(
                    "ENGINE_UNAVAILABLE",
                    "sherpa-onnx is not installed (offline TTS backend unavailable)",
                    details={"id": self.spec.id, "kind": self.spec.kind,
                             "cause": repr(exc)},
                ) from exc
            config = sherpa_onnx.OfflineTtsConfig(
                model=sherpa_onnx.OfflineTtsModelConfig(
                    kokoro=sherpa_onnx.OfflineTtsKokoroModelConfig(
                        model=os.path.join(root, "model.onnx"),
                        voices=os.path.join(root, "voices.bin"),
                        tokens=os.path.join(root, "tokens.txt"),
                        data_dir=os.path.join(root, "espeak-ng-data"),
                    ),
                    num_threads=1,
                    provider="cpu",
                ),
                max_num_sentences=1,
            )
            self._tts = sherpa_onnx.OfflineTts(config)
            return self._tts

    def synthesize(self, text: str) -> tuple[bytes, int]:
        tts = self._ensure()
        audio = tts.generate(text, sid=0, speed=1.0)
        return _float32_to_pcm16(audio.samples), int(audio.sample_rate)


class _PiperTtsBackend:
    """BYO piper TTS (GPL-3.0 package; per-voice rights review, docs table).

    ``spec.id`` beginning with ``piper`` selects this backend. ``piper`` is
    imported inside ``_ensure``; the voice/config path is local artifacts only.
    """

    _ARTIFACTS = ("voice.onnx",)

    def __init__(self, spec: ModelSpec) -> None:
        self.spec = spec
        self._voice = None
        self._lock = threading.Lock()

    def _voice_path(self) -> str:
        source = self.spec.source or ""
        if source.lower().endswith(".onnx") and os.path.isfile(source):
            return source
        return os.path.join(_require_artifacts(self.spec, self._ARTIFACTS), "voice.onnx")

    def _ensure(self):
        if self._voice is not None:
            return self._voice
        with self._lock:
            if self._voice is not None:
                return self._voice
            path = self._voice_path()
            try:
                from piper import PiperVoice
            except Exception as exc:
                raise VoiceError(
                    "ENGINE_UNAVAILABLE",
                    "piper is not installed (BYO TTS backend unavailable)",
                    details={"id": self.spec.id, "kind": self.spec.kind,
                             "cause": repr(exc)},
                ) from exc
            self._voice = PiperVoice.load(path, config_path=path + ".json")
            return self._voice

    def synthesize(self, text: str) -> tuple[bytes, int]:
        import io
        import wave

        voice = self._ensure()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            voice.synthesize_wav(text, wf)
        return buf.getvalue(), int(voice.config.sample_rate)


class _SileroVadBackend:
    """silero VAD (MIT) via sherpa-onnx VoiceActivityDetector.

    Conventional artifact: ``silero_vad.onnx``. The import stays lazy; the
    backend answers "is this frame speech?", not "was the wake phrase said".
    """

    _ARTIFACTS = ("silero_vad.onnx",)

    def __init__(self, spec: ModelSpec) -> None:
        self.spec = spec
        self._vad = None
        self._lock = threading.Lock()

    def _ensure(self):
        if self._vad is not None:
            return self._vad
        with self._lock:
            if self._vad is not None:
                return self._vad
            root = _require_artifacts(self.spec, self._ARTIFACTS)
            try:
                import sherpa_onnx
            except Exception as exc:
                raise VoiceError(
                    "ENGINE_UNAVAILABLE",
                    "sherpa-onnx is not installed (silero VAD backend unavailable)",
                    details={"id": self.spec.id, "kind": self.spec.kind,
                             "cause": repr(exc)},
                ) from exc
            config = sherpa_onnx.VadModelConfig()
            config.silero_vad.model = os.path.join(root, "silero_vad.onnx")
            config.silero_vad.threshold = 0.5
            config.silero_vad.min_silence_duration = 0.25
            config.sample_rate = _DEFAULT_SAMPLE_RATE
            self._vad = sherpa_onnx.VoiceActivityDetector(
                config, buffer_size_in_seconds=30)
            return self._vad

    def is_speech(self, audio: bytes, sample_rate: int = _DEFAULT_SAMPLE_RATE) -> bool:
        vad = self._ensure()
        vad.accept_waveform(_pcm16_to_float32(audio))
        return bool(vad.is_speech_detected())


class _CamppSpeakerBackend:
    """3D-Speaker CAM++ (Apache-2.0) speaker embedding verification via
    sherpa-onnx. Conventional artifacts: ``model.onnx`` plus per-speaker
    ``<speaker_id>.npy`` enrolled embeddings in the same directory."""

    _ARTIFACTS = ("model.onnx",)
    DEFAULT_THRESHOLD = 0.7

    def __init__(self, spec: ModelSpec, threshold: float = DEFAULT_THRESHOLD) -> None:
        self.spec = spec
        self._threshold = float(threshold)
        self._extractor = None
        self._lock = threading.Lock()

    def _ensure(self):
        if self._extractor is not None:
            return self._extractor
        with self._lock:
            if self._extractor is not None:
                return self._extractor
            root = _require_artifacts(self.spec, self._ARTIFACTS)
            try:
                import sherpa_onnx
            except Exception as exc:
                raise VoiceError(
                    "ENGINE_UNAVAILABLE",
                    "sherpa-onnx is not installed (CAM++ voiceprint backend unavailable)",
                    details={"id": self.spec.id, "kind": self.spec.kind,
                             "cause": repr(exc)},
                ) from exc
            config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=os.path.join(root, "model.onnx"))
            self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
            return self._extractor

    def _embedding(self, audio: bytes, sample_rate: int):
        extractor = self._ensure()
        stream = extractor.create_stream()
        stream.accept_waveform(sample_rate, _pcm16_to_float32(audio))
        stream.input_finished()
        return extractor.compute(stream)

    def verify(self, audio: bytes, speaker_id: str,
               sample_rate: int = _DEFAULT_SAMPLE_RATE) -> bool:
        import numpy as np

        root = _require_artifacts(self.spec, self._ARTIFACTS)
        enrolled_path = os.path.join(root, f"{speaker_id}.npy")
        if not os.path.isfile(enrolled_path):
            raise VoiceError(
                "SPEAKER_NOT_ENROLLED",
                f"no enrolled voiceprint for {speaker_id!r}",
                details={"id": self.spec.id, "speaker_id": speaker_id,
                         "path": enrolled_path},
            )
        enrolled = np.load(enrolled_path)
        live = self._embedding(audio, sample_rate)
        denom = float(np.linalg.norm(live) * np.linalg.norm(enrolled))
        if denom == 0.0:
            return False
        return float(np.dot(live, enrolled) / denom) >= self._threshold


def default_engine_factory(spec: ModelSpec) -> object:
    """Build the real backend for ``spec`` WITHOUT importing its heavy engine.

    The import happens inside the backend's first call (``_ensure``), so this
    factory is safe to build a pipeline with on a machine with no ML stack.
    Unknown kinds fail closed with UNSUPPORTED_KIND; wake has no adapter.
    """
    if spec.kind == "asr":
        return _SherpaOnnxAsrBackend(spec)
    if spec.kind == "tts":
        if spec.id.strip().lower().startswith("piper"):
            return _PiperTtsBackend(spec)
        return _SherpaOnnxTtsBackend(spec)
    if spec.kind == "vad":
        return _SileroVadBackend(spec)
    if spec.kind == "voiceprint":
        return _CamppSpeakerBackend(spec)
    raise VoiceError(
        "UNSUPPORTED_KIND",
        f"no engine backend for model kind {spec.kind!r} (wake stays BYO)",
        details={"id": spec.id, "kind": spec.kind},
    )


# ---------------------------------------------------------------------------
# Adapters: pipeline Protocol shape over the lazy engine backend
# ---------------------------------------------------------------------------

class _LazyEngineAdapter:
    """Shared lazy-engine plumbing (the asr.py ``_ensure`` pattern).

    ``engine_factory`` is injectable; it is called once, on the first stage
    call, and its result cached under a lock. A factory that raises or returns
    None maps to VoiceError(ENGINE_UNAVAILABLE).
    """

    def __init__(self, spec: ModelSpec,
                 engine_factory: EngineFactory = default_engine_factory) -> None:
        if not isinstance(spec, ModelSpec):
            raise TypeError(f"spec must be a ModelSpec, got {type(spec).__name__}")
        if not callable(engine_factory):
            raise TypeError("engine_factory must be callable")
        self.spec = spec
        self._engine_factory = engine_factory
        self._engine_obj = None
        self._lock = threading.Lock()

    def _engine(self):
        if self._engine_obj is None:
            with self._lock:
                if self._engine_obj is None:
                    try:
                        engine_obj = self._engine_factory(self.spec)
                    except VoiceError:
                        raise
                    except Exception as exc:
                        raise VoiceError(
                            "ENGINE_UNAVAILABLE",
                            f"engine factory failed for model {self.spec.id!r}",
                            details={"id": self.spec.id, "kind": self.spec.kind,
                                     "cause": repr(exc)},
                        ) from exc
                    if engine_obj is None:
                        raise VoiceError(
                            "ENGINE_UNAVAILABLE",
                            f"engine factory returned None for model {self.spec.id!r}",
                            details={"id": self.spec.id, "kind": self.spec.kind},
                        )
                    self._engine_obj = engine_obj
        return self._engine_obj


class SherpaAsrAdapter(_LazyEngineAdapter):
    """Parakeet/CC-BY ASR behind ``AsrEngine``: PCM16 in -> final text out.

    Empty audio short-circuits to "" without touching the engine (mirrors
    asr.py's "<0.1s: nothing meaningful to transcribe" rule).
    """

    def transcribe(self, audio: bytes, sample_rate: int = _DEFAULT_SAMPLE_RATE) -> str:
        if not audio:
            return ""
        engine = self._engine()
        text = _call_stage(self.spec, engine.transcribe, audio, sample_rate)
        if not isinstance(text, str):
            raise VoiceError(
                "ENGINE_FAILED",
                f"ASR engine returned {type(text).__name__}, expected str",
                details={"id": self.spec.id, "kind": self.spec.kind},
            )
        return text.strip()


class SherpaTtsAdapter(_LazyEngineAdapter):
    """Kokoro/Apache TTS behind ``TtsEngine``: text in -> (bytes, rate) out.

    Empty text short-circuits to (b"", 24000) like tts.synth; a malformed
    engine result is rejected with ENGINE_FAILED instead of leaking a bad tuple
    to the audio receiver.
    """

    def synthesize(self, text: str) -> tuple[bytes, int]:
        text = (text or "").strip()
        if not text:
            return b"", _TTS_FALLBACK_SAMPLE_RATE
        engine = self._engine()
        result = _call_stage(self.spec, engine.synthesize, text)
        if not isinstance(result, tuple) or len(result) != 2:
            raise VoiceError(
                "ENGINE_FAILED",
                "TTS engine must return (audio_bytes, sample_rate)",
                details={"id": self.spec.id, "kind": self.spec.kind,
                         "got": type(result).__name__},
            )
        audio, sample_rate = result
        if not isinstance(audio, (bytes, bytearray, memoryview)):
            raise VoiceError(
                "ENGINE_FAILED",
                f"TTS audio must be bytes, got {type(audio).__name__}",
                details={"id": self.spec.id, "kind": self.spec.kind},
            )
        try:
            rate = int(sample_rate)
        except (TypeError, ValueError):
            raise VoiceError(
                "ENGINE_FAILED",
                f"TTS sample_rate must be an int, got {type(sample_rate).__name__}",
                details={"id": self.spec.id, "kind": self.spec.kind},
            ) from None
        if rate <= 0:
            raise VoiceError(
                "ENGINE_FAILED",
                f"TTS sample_rate must be positive, got {rate}",
                details={"id": self.spec.id, "kind": self.spec.kind},
            )
        return bytes(audio), rate


class SileroVadAdapter(_LazyEngineAdapter):
    """silero VAD (MIT) as a speech-activity gate.

    ``VoicePipeline`` has no vad slot (frozen contract), so this adapter
    conforms to WakeDetector's ``detect(audio, sample_rate) -> bool`` shape — a
    boolean audio-gate seam — and also exposes the honest name ``is_speech``.
    It is NOT a wake-word model: no rights-clean pinned wake weights exist, so
    wake stays optional/BYO (docs/CROSS-PLATFORM-RESEARCH.md license table).
    Empty audio short-circuits to False without touching the engine.
    """

    def is_speech(self, audio: bytes, sample_rate: int = _DEFAULT_SAMPLE_RATE) -> bool:
        if not audio:
            return False
        engine = self._engine()
        return bool(_call_stage(self.spec, engine.is_speech, audio, sample_rate))

    # WakeDetector-shaped alias of is_speech (boolean audio-gate seam).
    def detect(self, audio: bytes, sample_rate: int = _DEFAULT_SAMPLE_RATE) -> bool:
        return self.is_speech(audio, sample_rate)


class CamppSpeakerAdapter(_LazyEngineAdapter):
    """CAM++/Apache voiceprint behind ``SpeakerVerifier``.

    Empty audio or a blank speaker id short-circuits to False without touching
    the engine (nothing to verify, and no enrollment key).
    """

    def verify(self, audio: bytes, speaker_id: str,
               sample_rate: int = _DEFAULT_SAMPLE_RATE) -> bool:
        if not audio or not (speaker_id or "").strip():
            return False
        engine = self._engine()
        return bool(_call_stage(self.spec, engine.verify, audio, speaker_id,
                                sample_rate))


# ---------------------------------------------------------------------------
# Deterministic fakes (tests only: no audio I/O, no inference, no imports)
# ---------------------------------------------------------------------------

class FakeAsr:
    """Deterministic ASR stand-in: returns fixed text, records calls."""

    def __init__(self, text: str = "你好") -> None:
        self.text = text
        self.calls: list[tuple[bytes, int]] = []

    def transcribe(self, audio: bytes, sample_rate: int = _DEFAULT_SAMPLE_RATE) -> str:
        self.calls.append((audio, sample_rate))
        return self.text


class FakeTts:
    """Deterministic TTS stand-in: returns fixed (audio, rate), records text."""

    def __init__(self, audio: bytes = b"FAKEAUDIO",
                 sample_rate: int = _TTS_FALLBACK_SAMPLE_RATE) -> None:
        self.audio = audio
        self.sample_rate = sample_rate
        self.calls: list[str] = []

    def synthesize(self, text: str) -> tuple[bytes, int]:
        self.calls.append(text)
        return self.audio, self.sample_rate


class FakeVad:
    """Deterministic VAD stand-in: fixed verdict for non-empty audio."""

    def __init__(self, active: bool = True) -> None:
        self.active = active
        self.calls: list[tuple[bytes, int]] = []

    def is_speech(self, audio: bytes, sample_rate: int = _DEFAULT_SAMPLE_RATE) -> bool:
        self.calls.append((audio, sample_rate))
        return bool(audio) and self.active

    # WakeDetector-shaped alias (boolean audio-gate seam).
    def detect(self, audio: bytes, sample_rate: int = _DEFAULT_SAMPLE_RATE) -> bool:
        return self.is_speech(audio, sample_rate)


class FakeSpeaker:
    """Deterministic voiceprint stand-in: accept only enrolled speaker ids."""

    def __init__(self, enrolled: Iterable[str] = ("owner",)) -> None:
        self.enrolled = frozenset(enrolled)
        self.calls: list[tuple[bytes, str, int]] = []

    def verify(self, audio: bytes, speaker_id: str,
               sample_rate: int = _DEFAULT_SAMPLE_RATE) -> bool:
        self.calls.append((audio, speaker_id, sample_rate))
        return bool(audio) and speaker_id in self.enrolled


# ---------------------------------------------------------------------------
# Manifest-driven assembly (distribution gate first, engines still lazy)
# ---------------------------------------------------------------------------

_ADAPTER_BY_KIND: dict[str, type[_LazyEngineAdapter]] = {
    "asr": SherpaAsrAdapter,
    "tts": SherpaTtsAdapter,
    "vad": SileroVadAdapter,
    "voiceprint": CamppSpeakerAdapter,
}


def _adapters_for(specs: Iterable[ModelSpec],
                  engine_factory: EngineFactory) -> dict[str, _LazyEngineAdapter]:
    adapters: dict[str, _LazyEngineAdapter] = {}
    for spec in specs:
        adapter_cls = _ADAPTER_BY_KIND.get(spec.kind)
        if adapter_cls is None:
            raise VoiceError(
                "UNSUPPORTED_KIND",
                f"no adapter for model kind {spec.kind!r} (wake stays BYO)",
                details={"id": spec.id, "kind": spec.kind},
            )
        # First spec per kind wins; extra voices/models stay in the manifest.
        adapters.setdefault(spec.kind, adapter_cls(spec, engine_factory))
    return adapters


def build_adapters(manifest: Iterable[ModelSpec],
                   engine_factory: EngineFactory = default_engine_factory,
                   ) -> dict[str, _LazyEngineAdapter]:
    """Gate ``manifest``, then return adapters keyed by kind (asr/tts/vad/
    voiceprint). No engine is built: factories run on first stage use."""
    specs = gate_manifest(manifest)
    return _adapters_for(specs, engine_factory)


def build_pipeline(manifest: Iterable[ModelSpec] | None = None,
                   engine_factory: EngineFactory = default_engine_factory,
                   ) -> VoicePipeline:
    """Assemble a ``VoicePipeline`` from rights-clean specs.

    Runs ``gate_manifest`` first (LICENSE_REJECTED for CC-BY-NC-SA and
    film-character models), then wires asr/tts/voiceprint into the frozen stage
    slots; engines stay lazy until a stage call. Wake is left None: no
    rights-clean wake model is pinned and no wake adapter exists, so a wake spec
    fails closed with UNSUPPORTED_KIND rather than being silently dropped. VAD
    is gated here but not wired (``VoicePipeline`` has no vad slot); use
    ``build_adapters`` for the speech gate.
    """
    specs = build_default_manifest() if manifest is None else tuple(manifest)
    gated = gate_manifest(specs)
    adapters = _adapters_for(gated, engine_factory)
    return VoicePipeline(
        wake=None,
        asr=adapters.get("asr"),
        tts=adapters.get("tts"),
        verifier=adapters.get("voiceprint"),
        manifest=gated,
    )
