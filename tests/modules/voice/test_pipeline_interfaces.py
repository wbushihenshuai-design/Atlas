"""Stage interface conformance with fakes — no real audio, no engines.

Seams: WakeDetector / AsrEngine / TtsEngine / SpeakerVerifier Protocols and
the injectable VoicePipeline container. Heavy deps must stay lazy: importing
the foundation never pulls sherpa-onnx & friends into sys.modules.
"""
from __future__ import annotations

import sys

import pytest

import services.voice.pipeline as pipeline
from services.voice.pipeline import (
    AsrEngine,
    ModelSpec,
    SpeakerVerifier,
    TtsEngine,
    VoicePipeline,
    VoiceState,
    WakeDetector,
    build_default_manifest,
    gate_manifest,
)

AUDIO = b"\x00\x01" * 160  # fake PCM16 placeholder — not real audio, never played


class FakeWake:
    def __init__(self):
        self.calls = []

    def detect(self, audio: bytes, sample_rate: int = 16000) -> bool:
        self.calls.append((audio, sample_rate))
        return True


class FakeAsr:
    def __init__(self, text="你好"):
        self.text = text
        self.calls = []

    def transcribe(self, audio: bytes, sample_rate: int = 16000) -> str:
        self.calls.append((audio, sample_rate))
        return self.text


class FakeTts:
    def __init__(self):
        self.calls = []

    def synthesize(self, text: str) -> tuple[bytes, int]:
        self.calls.append(text)
        return b"FAKEAUDIO", 24000


class FakeVerifier:
    def __init__(self, ok=True):
        self.ok = ok
        self.calls = []

    def verify(self, audio: bytes, speaker_id: str, sample_rate: int = 16000) -> bool:
        self.calls.append((audio, speaker_id, sample_rate))
        return self.ok


def test_fakes_conform_to_stage_protocols():
    assert isinstance(FakeWake(), WakeDetector)
    assert isinstance(FakeAsr(), AsrEngine)
    assert isinstance(FakeTts(), TtsEngine)
    assert isinstance(FakeVerifier(), SpeakerVerifier)


def test_objects_missing_stage_methods_do_not_conform():
    class NoTranscribe:
        pass

    assert not isinstance(NoTranscribe(), AsrEngine)
    assert not isinstance(object(), WakeDetector)
    assert not isinstance(FakeAsr(), TtsEngine)  # wrong stage shape


def test_pipeline_accepts_injected_stages():
    wake, asr, tts, verifier = FakeWake(), FakeAsr(), FakeTts(), FakeVerifier()
    p = VoicePipeline(wake=wake, asr=asr, tts=tts, verifier=verifier)
    assert p.wake is wake
    assert p.asr is asr
    assert p.tts is tts
    assert p.verifier is verifier
    assert p.state is VoiceState.IDLE


def test_pipeline_is_fully_optional():
    # Approved decision: voice is OPTIONAL, text-complete — no stage is required.
    p = VoicePipeline()
    assert p.wake is None and p.asr is None and p.tts is None and p.verifier is None
    assert p.manifest == build_default_manifest()


def test_fakes_drive_a_full_legal_turn():
    wake, asr, tts, verifier = FakeWake(), FakeAsr("开灯"), FakeTts(), FakeVerifier()
    p = VoicePipeline(wake=wake, asr=asr, tts=tts, verifier=verifier)
    m = p.machine
    # wake detected → listening
    assert wake.detect(AUDIO) is True
    m.transition("listening")
    # optional speaker gate on the same utterance
    assert verifier.verify(AUDIO, "owner") is True
    # utterance final → thinking; ASR seam: audio in, text out
    m.transition("thinking")
    assert asr.transcribe(AUDIO) == "开灯"
    # reply ready → speaking; TTS seam: text in, (audio, sample_rate) out
    m.transition("speaking")
    audio, sr = tts.synthesize("好的，已开灯")
    assert audio == b"FAKEAUDIO" and sr == 24000
    # playback end → listening (full duplex)
    m.transition("listening")
    assert p.state is VoiceState.LISTENING
    assert wake.calls == [(AUDIO, 16000)]
    assert asr.calls == [(AUDIO, 16000)]
    assert tts.calls == ["好的，已开灯"]
    assert verifier.calls == [(AUDIO, "owner", 16000)]


def test_byo_manifest_allowed_at_runtime_but_rejected_for_distribution():
    nc = ModelSpec(id="openwakeword-pretrained", kind="wake", source="byo",
                   sha256="", license="CC-BY-NC-SA-4.0")
    p = VoicePipeline(manifest=(nc,))  # personal BYO use is not gated at runtime
    assert p.manifest == (nc,)
    with pytest.raises(pipeline.VoiceError) as ei:
        gate_manifest(p.manifest)
    assert ei.value.code == "LICENSE_REJECTED"


def test_importing_the_foundation_never_loads_heavy_engines():
    for mod in ("sherpa_onnx", "faster_whisper", "piper", "torch", "onnxruntime", "edge_tts"):
        assert mod not in sys.modules


def test_package_reexports_are_additive_and_identical():
    import services.voice as pkg

    assert pkg.VoicePipeline is pipeline.VoicePipeline
    assert pkg.VoiceError is pipeline.VoiceError
    assert pkg.ModelSpec is pipeline.ModelSpec
    assert pkg.VoiceState is pipeline.VoiceState
    assert pkg.VoiceStateMachine is pipeline.VoiceStateMachine
    assert pkg.classify_license is pipeline.classify_license
    assert pkg.build_default_manifest is pipeline.build_default_manifest
    assert pkg.gate_manifest is pipeline.gate_manifest