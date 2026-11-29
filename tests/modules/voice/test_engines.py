"""Engine adapter foundation: real-engine seams, deterministic fakes, builder.

``services/voice/pipeline.py`` freezes the four stage Protocols; this module's
subject (``services/voice/engines.py``) adds lazy adapters over sherpa-onnx /
piper / silero / CAM++, deterministic fakes and the gated
``build_pipeline`` / ``build_adapters`` helpers.

No real audio, inference, model download or network here: every adapter test
injects a fake through the ``engine_factory`` seam, and the two "no heavy
import" tests prove the ML stack never enters sys.modules — in-process after
import, and in a fresh interpreter (the hermetic check). Proxy env vars are
stripped for the subprocess; nothing opens a socket either way.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import services.voice.engines as engines
from services.voice.pipeline import (
    AsrEngine,
    ModelSpec,
    SpeakerVerifier,
    TtsEngine,
    VoiceError,
    VoicePipeline,
    VoiceState,
    WakeDetector,
    build_default_manifest,
)

AUDIO = b"\x00\x01" * 160  # fake PCM16 placeholder — never played or decoded

# Heavy ML stack that must stay lazy. numpy is included only in the fresh-
# interpreter check so an unrelated plugin preloading it cannot make this test
# flaky in the shared pytest process.
_HEAVY = ("sherpa_onnx", "faster_whisper", "piper", "torch", "onnxruntime", "edge_tts")
_HEAVY_WITH_NUMPY = _HEAVY + ("numpy",)

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _spec(model_id: str = "test-model", kind: str = "tts",
          license_str: str = "MIT") -> ModelSpec:
    return ModelSpec(
        id=model_id,
        kind=kind,
        source="https://example.invalid/models/" + model_id,  # never fetched
        sha256="",
        license=license_str,
    )


def _default_spec(kind: str) -> ModelSpec:
    return {s.kind: s for s in build_default_manifest()}[kind]


def _counting_factory(engine_obj):
    """Engine factory that records the specs it was asked to build."""
    calls = []

    def factory(spec):
        calls.append(spec)
        return engine_obj

    return factory, calls


def _heavy_in_sys_modules() -> list[str]:
    return [mod for mod in _HEAVY if mod in sys.modules]


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}


# ---------------------------------------------------------------------------
# Adapter conformance (isinstance against the frozen Protocols)
# ---------------------------------------------------------------------------

def test_adapters_conform_to_the_stage_protocols():
    by_kind = {s.kind: s for s in build_default_manifest()}
    asr = engines.SherpaAsrAdapter(by_kind["asr"])
    tts = engines.SherpaTtsAdapter(by_kind["tts"])
    vad = engines.SileroVadAdapter(by_kind["vad"])
    voiceprint = engines.CamppSpeakerAdapter(by_kind["voiceprint"])

    assert isinstance(asr, AsrEngine)
    assert isinstance(tts, TtsEngine)
    # VAD has no pipeline slot; it conforms to the boolean audio-gate shape.
    assert isinstance(vad, WakeDetector)
    assert isinstance(vad, engines.VadBackend)
    assert isinstance(voiceprint, SpeakerVerifier)
    # Wrong-stage shapes must not pass: these are distinct seams.
    assert not isinstance(asr, TtsEngine)
    assert not isinstance(tts, AsrEngine)


def test_adapters_keep_the_spec_identity_they_were_built_from():
    spec = _default_spec("asr")
    adapter = engines.SherpaAsrAdapter(spec)
    assert adapter.spec is spec
    assert adapter.spec.kind == "asr"


def test_adapters_require_a_modelspec_and_a_callable_factory():
    with pytest.raises(TypeError):
        engines.SherpaAsrAdapter({"id": "not-a-spec"})  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        engines.SherpaTtsAdapter(_spec(), "not-callable")  # type: ignore[arg-type]


def test_engine_is_built_lazily_on_the_first_stage_call_only():
    fake = engines.FakeAsr("开灯")
    factory, calls = _counting_factory(fake)
    adapter = engines.SherpaAsrAdapter(_spec(kind="asr"), factory)

    assert calls == []  # construction touches no engine
    assert adapter.transcribe(AUDIO) == "开灯"
    assert adapter.transcribe(AUDIO) == "开灯"
    assert calls == [adapter.spec]  # built once, then cached
    assert calls[0] is adapter.spec


def test_engine_factory_failure_maps_to_engine_unavailable():
    def boom(spec):
        raise RuntimeError("no wheel installed")

    adapter = engines.SherpaAsrAdapter(_spec(kind="asr"), boom)
    with pytest.raises(VoiceError) as ei:
        adapter.transcribe(AUDIO)
    assert ei.value.code == "ENGINE_UNAVAILABLE"
    assert ei.value.details["id"] == adapter.spec.id
    assert "no wheel installed" in ei.value.details["cause"]


def test_engine_factory_returning_none_maps_to_engine_unavailable():
    adapter = engines.SherpaAsrAdapter(_spec(kind="asr"), lambda spec: None)
    with pytest.raises(VoiceError) as ei:
        adapter.transcribe(AUDIO)
    assert ei.value.code == "ENGINE_UNAVAILABLE"


def test_engine_method_failure_maps_to_engine_failed():
    class ExplodingAsr:
        def transcribe(self, audio, sample_rate=16000):
            raise RuntimeError("decoder crashed")

    adapter = engines.SherpaAsrAdapter(_spec(kind="asr"), lambda spec: ExplodingAsr())
    with pytest.raises(VoiceError) as ei:
        adapter.transcribe(AUDIO)
    assert ei.value.code == "ENGINE_FAILED"
    assert "decoder crashed" in ei.value.details["cause"]


# ---------------------------------------------------------------------------
# Adapter input/result discipline (empty short-circuit, shape validation)
# ---------------------------------------------------------------------------

def test_asr_strips_the_transcript_and_requires_str():
    adapter = engines.SherpaAsrAdapter(
        _spec(kind="asr"), lambda spec: engines.FakeAsr("  开灯  "))
    assert adapter.transcribe(AUDIO) == "开灯"

    class BytesAsr:
        def transcribe(self, audio, sample_rate=16000):
            return "开灯".encode("utf-8")

    adapter = engines.SherpaAsrAdapter(_spec(kind="asr"), lambda spec: BytesAsr())
    with pytest.raises(VoiceError) as ei:
        adapter.transcribe(AUDIO)
    assert ei.value.code == "ENGINE_FAILED"


def test_asr_empty_audio_short_circuits_without_an_engine():
    factory, calls = _counting_factory(engines.FakeAsr("不应该被调用"))
    adapter = engines.SherpaAsrAdapter(_spec(kind="asr"), factory)
    assert adapter.transcribe(b"") == ""
    assert calls == []


def test_tts_empty_text_short_circuits_with_the_legacy_fallback_rate():
    factory, calls = _counting_factory(engines.FakeTts())
    adapter = engines.SherpaTtsAdapter(_spec(kind="tts"), factory)
    assert adapter.synthesize("") == (b"", 24000)
    assert adapter.synthesize("   ") == (b"", 24000)
    assert calls == []  # mirrors tts.synth without building an engine


def test_tts_accepts_bytearray_and_coerces_the_rate():
    class CoercingTts:
        def synthesize(self, text):
            return bytearray(b"PCM"), "24000"

    adapter = engines.SherpaTtsAdapter(_spec(kind="tts"), lambda spec: CoercingTts())
    assert adapter.synthesize("你好") == (b"PCM", 24000)


@pytest.mark.parametrize("bad_result", [
    b"not-a-tuple",
    (b"PCM",),
    (b"PCM", 24000, "extra"),
    (b"PCM", 0),
    (b"PCM", "not-a-rate"),
    ("PCM-as-text", 24000),
])
def test_tts_rejects_malformed_engine_results(bad_result):
    class BadTts:
        def synthesize(self, text):
            return bad_result

    adapter = engines.SherpaTtsAdapter(_spec(kind="tts"), lambda spec: BadTts())
    with pytest.raises(VoiceError) as ei:
        adapter.synthesize("你好")
    assert ei.value.code == "ENGINE_FAILED"


def test_vad_empty_audio_short_circuits_and_keeps_the_boolean_shape():
    factory, calls = _counting_factory(engines.FakeVad(active=True))
    adapter = engines.SileroVadAdapter(_spec(kind="vad"), factory)

    assert adapter.is_speech(b"") is False
    assert adapter.detect(b"") is False
    assert calls == []
    assert adapter.detect(AUDIO) is True  # detect is the WakeDetector-shaped alias


def test_speaker_empty_audio_or_blank_id_short_circuits():
    factory, calls = _counting_factory(engines.FakeSpeaker({"owner"}))
    adapter = engines.CamppSpeakerAdapter(_spec(kind="voiceprint"), factory)

    assert adapter.verify(b"", "owner") is False
    assert adapter.verify(AUDIO, "") is False
    assert adapter.verify(AUDIO, "   ") is False
    assert calls == []
    assert adapter.verify(AUDIO, "owner") is True


# ---------------------------------------------------------------------------
# Fakes: conformance + determinism
# ---------------------------------------------------------------------------

def test_fakes_conform_to_both_the_engine_and_stage_seams():
    assert isinstance(engines.FakeAsr(), engines.AsrBackend)
    assert isinstance(engines.FakeAsr(), AsrEngine)
    assert isinstance(engines.FakeTts(), engines.TtsBackend)
    assert isinstance(engines.FakeTts(), TtsEngine)
    assert isinstance(engines.FakeVad(), engines.VadBackend)
    assert isinstance(engines.FakeVad(), WakeDetector)
    assert isinstance(engines.FakeSpeaker(), engines.SpeakerBackend)
    assert isinstance(engines.FakeSpeaker(), SpeakerVerifier)
    # Wrong-stage shapes still fail.
    assert not isinstance(engines.FakeAsr(), engines.TtsBackend)


def test_fake_engines_are_deterministic():
    asr = engines.FakeAsr("稳定")
    assert asr.transcribe(AUDIO) == asr.transcribe(AUDIO) == "稳定"

    tts = engines.FakeTts(b"PCM", 16000)
    assert tts.synthesize("你好") == tts.synthesize("你好") == (b"PCM", 16000)

    vad = engines.FakeVad(active=False)
    assert vad.is_speech(AUDIO) is False
    assert vad.detect(AUDIO) is False

    speaker = engines.FakeSpeaker({"owner"})
    assert speaker.verify(AUDIO, "owner") is True
    assert speaker.verify(AUDIO, "intruder") is False
    assert speaker.verify(b"", "owner") is False


# ---------------------------------------------------------------------------
# build_adapters / build_pipeline: gate first, engines still lazy
# ---------------------------------------------------------------------------

def test_build_adapters_covers_every_default_kind_without_building_engines():
    factory, calls = _counting_factory(engines.FakeAsr())
    adapters = engines.build_adapters(build_default_manifest(), factory)

    assert set(adapters) == {"asr", "tts", "vad", "voiceprint"}
    assert isinstance(adapters["asr"], engines.SherpaAsrAdapter)
    assert isinstance(adapters["tts"], engines.SherpaTtsAdapter)
    assert isinstance(adapters["vad"], engines.SileroVadAdapter)
    assert isinstance(adapters["vad"], WakeDetector)
    assert isinstance(adapters["voiceprint"], engines.CamppSpeakerAdapter)
    assert calls == []  # adapters only; engines are first-use lazy


def test_build_pipeline_wires_the_rights_clean_default_bundle():
    p = engines.build_pipeline()

    assert isinstance(p, VoicePipeline)
    assert p.wake is None  # no rights-clean pinned wake model yet: BYO only
    assert isinstance(p.asr, AsrEngine)
    assert isinstance(p.tts, TtsEngine)
    assert isinstance(p.verifier, SpeakerVerifier)
    assert p.manifest == build_default_manifest()
    assert p.state is VoiceState.IDLE


def test_build_pipeline_accepts_an_explicit_manifest_and_factory():
    p = engines.build_pipeline(build_default_manifest(), lambda spec: None)
    # Factory returning None is only exercised on the first stage call.
    with pytest.raises(VoiceError) as ei:
        p.asr.transcribe(AUDIO)
    assert ei.value.code == "ENGINE_UNAVAILABLE"


def test_fake_engines_drive_a_pipeline_turn():
    asr = engines.FakeAsr("开灯")
    tts = engines.FakeTts()
    speaker = engines.FakeSpeaker({"owner"})

    def factory(spec):
        return {"asr": asr, "tts": tts, "voiceprint": speaker}[spec.kind]

    p = engines.build_pipeline(build_default_manifest(), factory)
    m = p.machine

    # wake → listening (no wake stage bundled; optional/BYO)
    m.transition("listening")
    assert p.verifier.verify(AUDIO, "owner") is True
    # final utterance → thinking; ASR seam: audio in, text out
    m.transition("thinking")
    assert p.asr.transcribe(AUDIO) == "开灯"
    # reply ready → speaking; TTS seam: text in, (audio, rate) out
    m.transition("speaking")
    assert p.tts.synthesize("好的，已开灯") == (b"FAKEAUDIO", 24000)
    # playback end → listening (full duplex)
    m.transition("listening")
    assert p.state is VoiceState.LISTENING

    assert asr.calls == [(AUDIO, 16000)]
    assert tts.calls == ["好的，已开灯"]
    assert speaker.calls == [(AUDIO, "owner", 16000)]


@pytest.mark.parametrize(("model_id", "kind", "license_str"), [
    ("openwakeword-pretrained", "wake", "CC-BY-NC-SA-4.0"),  # never bundled
    ("jarvis-high", "tts", "MIT"),  # film-character provenance still rejects
])
def test_build_pipeline_rejects_non_commercial_models(model_id, kind, license_str):
    bad = _spec(model_id=model_id, kind=kind, license_str=license_str)
    built = []

    def factory(spec):
        built.append(spec)
        return engines.FakeTts()

    with pytest.raises(VoiceError) as ei:
        engines.build_pipeline((bad,), factory)
    assert ei.value.code == "LICENSE_REJECTED"
    assert ei.value.details["id"] == model_id
    assert built == []  # gate runs before any adapter/engine exists


def test_build_adapters_shares_the_same_distribution_gate():
    bad = _spec(model_id="openwakeword-pretrained", kind="wake",
                license_str="CC-BY-NC-SA-4.0")
    with pytest.raises(VoiceError) as ei:
        engines.build_adapters((bad,), lambda spec: None)
    assert ei.value.code == "LICENSE_REJECTED"


def test_build_pipeline_fails_closed_on_an_unsupported_kind():
    # A rights-clean BYO wake spec has no adapter: rejected explicitly instead
    # of being silently dropped from the pipeline.
    wake = _spec(model_id="byo-wake", kind="wake", license_str="MIT")
    with pytest.raises(VoiceError) as ei:
        engines.build_pipeline((wake,), lambda spec: engines.FakeVad())
    assert ei.value.code == "UNSUPPORTED_KIND"
    assert ei.value.details["id"] == "byo-wake"


def test_default_engine_factory_is_lazy_and_rejects_unknown_kinds():
    for spec in build_default_manifest():
        backend = engines.default_engine_factory(spec)  # no heavy import here
        assert backend is not None

    with pytest.raises(VoiceError) as ei:
        engines.default_engine_factory(_spec(model_id="byo-wake", kind="wake"))
    assert ei.value.code == "UNSUPPORTED_KIND"


def test_real_backend_fails_closed_without_local_artifacts(monkeypatch):
    # No model download: an unprovisioned spec raises MODEL_NOT_PROVISIONED and
    # never imports the ML stack.
    monkeypatch.delenv("ATLAS_MODEL_DIR", raising=False)
    spec = _spec(model_id="not-provisioned-asr-test", kind="asr")
    adapter = engines.SherpaAsrAdapter(spec)  # default factory, still lazy
    with pytest.raises(VoiceError) as ei:
        adapter.transcribe(AUDIO)
    assert ei.value.code == "MODEL_NOT_PROVISIONED"
    assert ei.value.details["id"] == spec.id
    assert _heavy_in_sys_modules() == []


# ---------------------------------------------------------------------------
# Lazy-import evidence
# ---------------------------------------------------------------------------

def test_importing_engines_never_loads_the_heavy_ml_stack():
    # Imported at module top (see the import block); importing the package also
    # imports engines via __init__, so this is the real after-import state.
    assert _heavy_in_sys_modules() == []


def test_fake_driven_stage_calls_never_load_the_heavy_ml_stack():
    asr = engines.SherpaAsrAdapter(_spec(kind="asr"), lambda spec: engines.FakeAsr())
    tts = engines.SherpaTtsAdapter(_spec(kind="tts"), lambda spec: engines.FakeTts())
    vad = engines.SileroVadAdapter(_spec(kind="vad"), lambda spec: engines.FakeVad())
    speaker = engines.CamppSpeakerAdapter(
        _spec(kind="voiceprint"), lambda spec: engines.FakeSpeaker())

    assert asr.transcribe(AUDIO) == "你好"
    assert tts.synthesize("你好") == (b"FAKEAUDIO", 24000)
    assert vad.is_speech(AUDIO) is True
    assert speaker.verify(AUDIO, "owner") is True
    assert _heavy_in_sys_modules() == []


def test_fresh_interpreter_import_keeps_the_heavy_ml_stack_out():
    code = "\n".join([
        "import sys",
        "import services.voice.engines",  # package __init__ too
        f"heavy = {_HEAVY_WITH_NUMPY!r}",
        "loaded = [m for m in heavy if m in sys.modules]",
        "print(' '.join(loaded))",
    ])
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        env=_clean_env(),  # proxies stripped; no socket is opened regardless
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == ""


def test_package_reexports_the_engine_foundation_additively():
    import services.voice as pkg

    assert pkg.build_pipeline is engines.build_pipeline
    assert pkg.build_adapters is engines.build_adapters
    assert pkg.default_engine_factory is engines.default_engine_factory
    assert pkg.SherpaAsrAdapter is engines.SherpaAsrAdapter
    assert pkg.SherpaTtsAdapter is engines.SherpaTtsAdapter
    assert pkg.SileroVadAdapter is engines.SileroVadAdapter
    assert pkg.CamppSpeakerAdapter is engines.CamppSpeakerAdapter
    assert pkg.FakeAsr is engines.FakeAsr
    assert pkg.FakeTts is engines.FakeTts
    assert pkg.FakeVad is engines.FakeVad
    assert pkg.FakeSpeaker is engines.FakeSpeaker
