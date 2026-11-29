"""Offline voice pipeline FOUNDATION (P08/P09): interfaces + model manifest +
license gate + state machine. No audio I/O, no inference, no model downloads.

Voice is OPTIONAL and text-complete (approved decision): every stage is an
injectable Protocol, and heavy engines (sherpa-onnx, faster-whisper, piper,
torch, ...) are NEVER imported at module load — adapters import their engine
inside methods, exactly like services/voice/asr.py's lazy ``_ensure()``.

License posture (docs/CROSS-PLATFORM-RESEARCH.md, "Reference implementation:
GDDXX-Jarvis" table): atlas ships under GPL-3.0-or-later, so the default
bundle only contains rights-clean models — Kokoro (Apache-2.0) TTS, Parakeet
(CC-BY-4.0) ASR, silero VAD (MIT), 3D-Speaker CAM++ (Apache-2.0) voiceprint.
openWakeWord pretrained weights (CC-BY-NC-SA-4.0) and film-character voices
("jarvis-high") are non-commercial: rejected by the gate, never bundled.
Unknown licenses fail closed ("review required", e.g. SenseVoice/FunASR).
The gate guards DISTRIBUTION; personal BYO engines/keys stay allowed at
runtime (VoicePipeline does not gate an injected manifest).

Jarvis patterns borrowed (architecture only, no assets): the model manifest
with sha256 pinning (hashes are pinned at provisioning time — this foundation
downloads nothing) and the idle/listening/thinking/speaking voice-state cycle.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from typing import Protocol, runtime_checkable

__all__ = [
    "VoiceError",
    "classify_license",
    "is_film_character_voice",
    "FILM_CHARACTER_VOICES",
    "ModelSpec",
    "gate_manifest",
    "build_default_manifest",
    "VoiceState",
    "VoiceStateMachine",
    "WakeDetector",
    "AsrEngine",
    "TtsEngine",
    "SpeakerVerifier",
    "VoicePipeline",
]


class VoiceError(Exception):
    """Structured voice failure (house error style: code/message/details)."""

    def __init__(self, code: str, message: str, *, details: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "details": self.details}


# Normalized identifiers cleared for commercial GPL-3.0 distribution (the
# permissive/attribution/share-alike rows of the Jarvis license table).
# Anything not listed fails closed: unknown == "review required", not "OK".
_CLEAN_LICENSES = frozenset({
    "mit", "apache-2.0", "cc-by-4.0", "cc-by-sa-4.0", "cc0-1.0",
    "gpl-3.0", "gpl-3.0-or-later", "gpl-2.0-or-later",
    "bsd-2-clause", "bsd-3-clause", "isc", "unlicense", "ofl-1.1",
})


def classify_license(license_str: str) -> bool:
    """True iff the license permits commercial GPL redistribution.

    Non-commercial markers (CC *-NC-*, PolyForm-Noncommercial, personal-use
    terms) are rejected explicitly; unknown licenses fail closed.
    """
    norm = re.sub(r"[\s_]+", "-", (license_str or "").strip().lower())
    if "noncommercial" in norm or "non-commercial" in norm or "nc" in norm.split("-"):
        return False
    return norm in _CLEAN_LICENSES


# Known film-character voices: the character belongs to the film's rights
# holders, so these are personal non-commercial only regardless of any license
# label (Jarvis NOTICE: "jarvis-high" = community Piper trained on film audio).
# Extend as new character voices are reviewed; unlisted voices still need
# provenance review before bundling.
FILM_CHARACTER_VOICES = frozenset({"jarvis-high"})


def is_film_character_voice(model_id: str) -> bool:
    return model_id.strip().lower() in FILM_CHARACTER_VOICES


@dataclass
class ModelSpec:
    """One pinned model entry (the Jarvis models.json manifest pattern).

    ``commercial_ok`` is always DERIVED from license + provenance (fail-closed);
    a caller-supplied claim never overrides the classification. ``sha256`` is
    pinned at provisioning time — the foundation ships no hashes and never
    downloads; ``source`` is a provenance pointer, not a fetch instruction.
    kind vocabulary: wake | asr | tts | vad | voiceprint.
    """

    id: str
    kind: str
    source: str
    sha256: str
    license: str
    commercial_ok: bool = False

    def __post_init__(self) -> None:
        self.commercial_ok = classify_license(self.license) and not is_film_character_voice(self.id)


def gate_manifest(specs: Iterable[ModelSpec]) -> tuple[ModelSpec, ...]:
    """Distribution gate: every entry must be rights-clean for GPL bundling.

    Raises VoiceError(LICENSE_REJECTED) at the first non-commercial entry.
    Runtime BYO (personal use) does not pass through this gate.
    """
    out: list[ModelSpec] = []
    for spec in specs:
        if not spec.commercial_ok:
            reason = (
                "film-character voice (personal non-commercial only)"
                if is_film_character_voice(spec.id)
                else f"license not cleared for commercial GPL distribution: {spec.license!r}"
            )
            raise VoiceError(
                "LICENSE_REJECTED",
                f"model {spec.id!r} rejected: {reason}",
                details={"id": spec.id, "license": spec.license, "reason": reason},
            )
        out.append(spec)
    return tuple(out)


def build_default_manifest() -> tuple[ModelSpec, ...]:
    """Rights-clean default bundle (P08/P09 rule): Kokoro TTS + Parakeet ASR +
    silero VAD + CAM++ voiceprint. Wake has no rights-clean pinned model yet —
    it stays optional/BYO (openWakeWord weights are CC-BY-NC-SA, never bundled).
    sha256 values are pinned later at provisioning; nothing is downloaded here.
    """
    specs = (
        ModelSpec(id="kokoro", kind="tts",
                  source="https://huggingface.co/hexgrad/Kokoro-82M",
                  sha256="", license="Apache-2.0"),
        ModelSpec(id="parakeet-tdt-0.6b-v2", kind="asr",
                  source="https://huggingface.co/nvidia/parakeet-tdt-0.6b-v2",
                  sha256="", license="CC-BY-4.0"),
        ModelSpec(id="silero-vad", kind="vad",
                  source="https://github.com/snakers4/silero-vad",
                  sha256="", license="MIT"),
        ModelSpec(id="3d-speaker-campp", kind="voiceprint",
                  source="https://github.com/alibaba-damo-academy/3D-Speaker",
                  sha256="", license="Apache-2.0"),
    )
    return gate_manifest(specs)


class VoiceState(str, Enum):
    """The Jarvis HUD voice-state cycle; values match service.py wire strings."""

    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"


# Jarvis cycle + the recovery edges service.py already uses: thinking→listening
# (empty transcript / failed run), speaking→listening (barge-in / playback end),
# and any active state→idle (stop). Self-transitions are not edges.
_TRANSITIONS: dict[VoiceState, frozenset[VoiceState]] = {
    VoiceState.IDLE: frozenset({VoiceState.LISTENING}),
    VoiceState.LISTENING: frozenset({VoiceState.THINKING, VoiceState.IDLE}),
    VoiceState.THINKING: frozenset({VoiceState.SPEAKING, VoiceState.LISTENING, VoiceState.IDLE}),
    VoiceState.SPEAKING: frozenset({VoiceState.LISTENING, VoiceState.IDLE}),
}


class VoiceStateMachine:
    """idle/listening/thinking/speaking with strict legal edges.

    An illegal edge raises VoiceError(ILLEGAL_TRANSITION) and leaves the state
    unchanged; an unknown state name raises VoiceError(INVALID_STATE).
    """

    def __init__(self) -> None:
        self._state = VoiceState.IDLE

    @property
    def state(self) -> VoiceState:
        return self._state

    def transition(self, to: VoiceState | str) -> VoiceState:
        try:
            target = VoiceState(to)
        except ValueError:
            raise VoiceError("INVALID_STATE", f"unknown voice state: {to!r}",
                             details={"to": str(to)}) from None
        if target not in _TRANSITIONS[self._state]:
            raise VoiceError(
                "ILLEGAL_TRANSITION",
                f"illegal voice transition: {self._state.value} -> {target.value}",
                details={"from": self._state.value, "to": target.value},
            )
        self._state = target
        return target


# Stage seams. `audio` is mono PCM16 little-endian bytes (the frozen
# audio-stream contract format); TTS returns (audio_bytes, sample_rate) exactly
# like the existing tts.synth seam, so receivers never guess the rate.
# Adapters implement these Protocols and import their heavy engine INSIDE the
# method (the asr.py `_ensure` pattern) — never at module load.


@runtime_checkable
class WakeDetector(Protocol):
    """Wake-word stage: does this audio contain the wake phrase?"""

    def detect(self, audio: bytes, sample_rate: int = 16000) -> bool: ...


@runtime_checkable
class AsrEngine(Protocol):
    """ASR stage: audio in -> final transcript out (partials never persist)."""

    def transcribe(self, audio: bytes, sample_rate: int = 16000) -> str: ...


@runtime_checkable
class TtsEngine(Protocol):
    """TTS stage: text in -> (audio_bytes, sample_rate) out."""

    def synthesize(self, text: str) -> tuple[bytes, int]: ...


@runtime_checkable
class SpeakerVerifier(Protocol):
    """Voiceprint stage: does this utterance belong to speaker_id?"""

    def verify(self, audio: bytes, speaker_id: str, sample_rate: int = 16000) -> bool: ...


class VoicePipeline:
    """Injectable stage container + voice state machine (foundation only).

    Every stage is optional (voice is OPTIONAL, text-complete). An injected BYO
    manifest is NOT gated here — personal use stays allowed; gate_manifest is
    the distribution-time gate. Turn orchestration (generations / barge-in)
    stays in service.py; this container only holds the seams and the machine.
    """

    def __init__(
        self,
        *,
        wake: WakeDetector | None = None,
        asr: AsrEngine | None = None,
        tts: TtsEngine | None = None,
        verifier: SpeakerVerifier | None = None,
        manifest: Iterable[ModelSpec] | None = None,
    ) -> None:
        self.wake = wake
        self.asr = asr
        self.tts = tts
        self.verifier = verifier
        self.manifest = build_default_manifest() if manifest is None else tuple(manifest)
        self.machine = VoiceStateMachine()

    @property
    def state(self) -> VoiceState:
        return self.machine.state