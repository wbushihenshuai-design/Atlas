"""License gate for GPL distribution (P08/P09).

Spec: docs/CROSS-PLATFORM-RESEARCH.md "Reference implementation: GDDXX-Jarvis"
license table — openWakeWord pretrained weights (CC-BY-NC-SA-4.0) and the
"jarvis-high" film-character voice must never ship in the default bundle;
Kokoro (Apache-2.0) TTS, Parakeet (CC-BY-4.0) ASR and silero VAD (MIT) are the
rights-clean defaults. Seams: classify_license / ModelSpec / gate_manifest /
build_default_manifest. No network, no model downloads.
"""
from __future__ import annotations

import dataclasses

import pytest

from services.voice.pipeline import (
    ModelSpec,
    VoiceError,
    build_default_manifest,
    classify_license,
    gate_manifest,
)


def _spec(model_id: str, license_str: str, kind: str = "tts") -> ModelSpec:
    return ModelSpec(
        id=model_id,
        kind=kind,
        source=f"https://example.invalid/{model_id}",  # provenance pointer only; never fetched
        sha256="",  # pinned at provisioning time; the foundation downloads nothing
        license=license_str,
    )


@pytest.mark.parametrize("license_str", [
    "Apache-2.0", "CC-BY-4.0", "MIT", "GPL-3.0", "GPL-3.0-or-later",
    "CC-BY-SA-4.0", "BSD-3-Clause", "CC0-1.0",
])
def test_classify_license_accepts_rights_clean(license_str):
    assert classify_license(license_str) is True


@pytest.mark.parametrize("license_str", ["apache 2.0", "CC_BY_4.0", " mit "])
def test_classify_license_normalizes_case_and_separators(license_str):
    assert classify_license(license_str) is True


@pytest.mark.parametrize("license_str", [
    "CC-BY-NC-SA-4.0", "CC-BY-NC-4.0", "CC-BY-NC-ND-4.0", "CC BY NC SA 4.0",
    "PolyForm-Noncommercial-1.0.0", "personal-non-commercial",
])
def test_classify_license_rejects_non_commercial(license_str):
    assert classify_license(license_str) is False


@pytest.mark.parametrize("license_str", ["FunASR-Model-License", "Proprietary", ""])
def test_classify_license_unknown_is_fail_closed(license_str):
    # "Review required" (e.g. SenseVoice's FunASR model license) must never be
    # assumed redistributable.
    assert classify_license(license_str) is False


def test_modelspec_has_contract_fields():
    names = {f.name for f in dataclasses.fields(ModelSpec)}
    assert names == {"id", "kind", "source", "sha256", "license", "commercial_ok"}


def test_openwakeword_weights_are_non_commercial_and_rejected():
    spec = _spec("openwakeword-pretrained", "CC-BY-NC-SA-4.0", kind="wake")
    assert spec.commercial_ok is False
    with pytest.raises(VoiceError) as ei:
        gate_manifest([spec])
    assert ei.value.code == "LICENSE_REJECTED"
    assert ei.value.details["id"] == "openwakeword-pretrained"
    assert ei.value.to_dict()["code"] == "LICENSE_REJECTED"


def test_film_voice_rejected_even_with_clean_license_claim():
    # Provenance beats the label: a film-character voice stays non-commercial
    # even if someone claims a permissive license for it.
    spec = _spec("jarvis-high", "MIT")
    assert spec.commercial_ok is False
    with pytest.raises(VoiceError) as ei:
        gate_manifest([spec])
    assert ei.value.code == "LICENSE_REJECTED"
    assert ei.value.details["id"] == "jarvis-high"


def test_film_voice_with_its_real_terms_rejected():
    spec = _spec("jarvis-high", "personal-non-commercial")
    assert spec.commercial_ok is False
    with pytest.raises(VoiceError):
        gate_manifest([spec])


def test_rights_clean_specs_pass_the_gate():
    specs = [
        _spec("kokoro", "Apache-2.0"),
        _spec("parakeet-tdt-0.6b-v2", "CC-BY-4.0", kind="asr"),
        _spec("silero-vad", "MIT", kind="vad"),
    ]
    assert all(s.commercial_ok is True for s in specs)
    assert gate_manifest(specs) == tuple(specs)


def test_gate_rejects_mixed_bundle_at_the_offender():
    good = _spec("kokoro", "Apache-2.0")
    bad = _spec("openwakeword-pretrained", "CC-BY-NC-SA-4.0", kind="wake")
    with pytest.raises(VoiceError) as ei:
        gate_manifest([good, bad])
    assert ei.value.details["id"] == bad.id


def test_default_manifest_contains_the_rights_clean_defaults():
    by_id = {s.id: s for s in build_default_manifest()}
    assert by_id["kokoro"].kind == "tts"
    assert by_id["kokoro"].license == "Apache-2.0"
    assert by_id["parakeet-tdt-0.6b-v2"].kind == "asr"
    assert by_id["parakeet-tdt-0.6b-v2"].license == "CC-BY-4.0"
    assert by_id["silero-vad"].kind == "vad"
    assert by_id["silero-vad"].license == "MIT"


def test_default_manifest_is_fully_rights_clean():
    manifest = build_default_manifest()
    assert manifest, "default bundle must not be empty"
    for spec in manifest:
        assert spec.commercial_ok is True
        assert classify_license(spec.license) is True
    assert gate_manifest(manifest) == manifest


def test_default_manifest_excludes_wake_weights_and_film_voices():
    manifest = build_default_manifest()
    ids = {s.id for s in manifest}
    assert "jarvis-high" not in ids
    assert not any("openwakeword" in i for i in ids)
    # No rights-clean wake model is pinned yet: wake stays optional / BYO.
    assert all(s.kind != "wake" for s in manifest)