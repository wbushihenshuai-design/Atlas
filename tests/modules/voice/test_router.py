"""Voice HTTP face (services/voice/router.py) — read-only projection, no audio.

Subject: ``create_router`` / ``create_voice_app``. The pipeline is INJECTED
(``VoicePipeline`` with deterministic fakes from engines.py), so no engine,
model, microphone or socket is ever touched here: each test asserts the fake
stages' call logs stay empty.

Covered contract:
- /health/live is anonymous; /health/ready reports stages and answers 503.
- /internal/v1/voice/status enforces X-Principal-ID / X-Workspace-ID, projects
  the VoiceStateMachine state and the manifest ids/kinds/licenses.
- /internal/v1/voice/models is the rights-clean projection and never leaks a
  host path (local ``source`` values are redacted).
- Failures use the structured VoiceError envelope {code, message, details?,
  retryable, request_id} with a stable HTTP status, and no internals leak.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import services.voice as voice_pkg
import services.voice.router as router_module
from services.voice.engines import FakeAsr, FakeSpeaker, FakeTts
from services.voice.pipeline import (
    FILM_CHARACTER_VOICES,
    ModelSpec,
    VoiceError,
    VoicePipeline,
    VoiceState,
    build_default_manifest,
    classify_license,
)
from services.voice.router import create_router, create_voice_app

WORKSPACE_ID = "ws_019b0000-0000-7000-8000-000000000001"
USER_ID = "usr_019b0000-0000-7000-8000-000000000002"
REQUEST_ID = "req_019b0000-0000-7000-8000-0000000000ff"
CONTEXT = {"X-Request-ID": REQUEST_ID,
           "X-Workspace-ID": WORKSPACE_ID,
           "X-Principal-ID": USER_ID}

_HEAVY = ("sherpa_onnx", "faster_whisper", "piper", "torch", "onnxruntime", "edge_tts")
_REPO_ROOT = Path(__file__).resolve().parents[3]

STATES = ["idle", "listening", "thinking", "speaking"]
# Legal paths from idle (hand-written, not read from the module's table).
PATHS = {
    "idle": (),
    "listening": ("listening",),
    "thinking": ("listening", "thinking"),
    "speaking": ("listening", "thinking", "speaking"),
}


_MISSING = object()


def _pipeline(*, asr: object = _MISSING, tts: object = _MISSING,
              verifier: object = _MISSING, wake: object | None = None,
              manifest=None) -> VoicePipeline:
    """VoicePipeline over FRESH deterministic fakes (never a real engine)."""
    return VoicePipeline(
        wake=wake,
        asr=FakeAsr() if asr is _MISSING else asr,
        tts=FakeTts() if tts is _MISSING else tts,
        verifier=FakeSpeaker() if verifier is _MISSING else verifier,
        manifest=build_default_manifest() if manifest is None else manifest,
    )


def _client(pipeline: VoicePipeline | None = None, **kwargs) -> tuple[TestClient, VoicePipeline]:
    voice = pipeline if pipeline is not None else _pipeline()
    return TestClient(create_voice_app(voice, **kwargs)), voice


def _heavy_loaded() -> list[str]:
    return [name for name in _HEAVY if name in sys.modules]


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _assert_no_host_paths(payload: dict) -> None:
    forbidden_keys = {"path", "dir", "root", "directory", "artifact_dir", "model_dir", "file"}

    def walk(value):
        if isinstance(value, dict):
            assert not (forbidden_keys & set(value)), f"host key leaked: {sorted(set(value) & forbidden_keys)}"
            for item in value.values():
                walk(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)

    walk(payload)
    for text in _strings(payload):
        assert "\\" not in text
        assert not os.path.isabs(text)
        assert not re.match(r"^[A-Za-z]:[\\/]", text)
        assert "/home/" not in text and "/Users/" not in text


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

def test_health_live_is_anonymous_and_reports_voice():
    client, _ = _client()  # no context headers on purpose
    response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "service": "voice"}


def test_health_ready_reports_stages_for_a_complete_pipeline():
    client, _ = _client()
    response = client.get("/health/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["service"] == "voice"
    assert body["schema_version"] == 1
    assert body["time"].endswith("Z")
    checks = body["checks"]
    assert checks["stages"]["status"] == "pass"
    assert checks["stages"]["missing"] == []
    assert checks["stages"]["required"] == ["asr", "tts"]
    assert checks["stages"]["present"] == {"wake": False, "asr": True, "tts": True,
                                           "voiceprint": True}
    assert checks["manifest"] == {"status": "pass", "models": 4}


def test_health_ready_is_503_when_a_required_stage_is_missing():
    client, _ = _client(_pipeline(tts=None))
    response = client.get("/health/ready")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["checks"]["stages"]["missing"] == ["tts"]
    assert body["reason"] == "voice needs tts before a turn can run"


def test_health_ready_is_503_when_voice_is_disabled():
    client, _ = _client(enabled=False)
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["checks"]["pipeline"]["status"] == "fail"


def test_health_ready_answers_503_for_a_broken_injected_pipeline():
    client, _ = _client(_BoomState())
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"


# ---------------------------------------------------------------------------
# Status: context headers are enforced
# ---------------------------------------------------------------------------

def test_status_requires_principal_context():
    client, _ = _client()
    response = client.get("/internal/v1/voice/status")
    assert response.status_code == 401
    body = response.json()["error"]
    assert body["code"] == "UNAUTHENTICATED"
    assert body["retryable"] is False
    assert body["request_id"] == "req_00000000-0000-7000-8000-000000000000"
    assert response.headers["x-request-id"] == body["request_id"]


def test_status_requires_workspace_context():
    client, _ = _client()
    response = client.get("/internal/v1/voice/status", headers={"X-Principal-ID": USER_ID})
    assert response.status_code == 400
    body = response.json()["error"]
    assert body["code"] == "VALIDATION_FAILED"
    assert "X-Workspace-ID" in body["message"]


def test_status_echoes_the_request_id_header():
    client, _ = _client()
    response = client.get("/internal/v1/voice/status", headers=CONTEXT)
    assert response.status_code == 200
    assert response.headers["x-request-id"] == REQUEST_ID


# ---------------------------------------------------------------------------
# Status: pipeline state + manifest
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("expected", STATES)
def test_status_reflects_the_state_machine(expected):
    client, pipeline = _client()
    for step in PATHS[expected]:
        pipeline.machine.transition(step)
    body = client.get("/internal/v1/voice/status", headers=CONTEXT).json()
    assert body["state"] == expected
    assert body["states"] == STATES


def test_status_is_read_only():
    client, pipeline = _client()
    pipeline.machine.transition("listening")
    for _ in range(3):
        assert client.get("/internal/v1/voice/status", headers=CONTEXT).json()["state"] == "listening"
    assert pipeline.state is VoiceState.LISTENING


def test_status_reports_enabled_and_available_for_a_complete_pipeline():
    client, _ = _client()
    body = client.get("/internal/v1/voice/status", headers=CONTEXT).json()
    assert body["enabled"] is True
    assert body["available"] is True
    assert body["reason"] is None
    assert body["service"] == "voice"
    assert body["schema_version"] == 1
    assert body["time"].endswith("Z")


def test_status_reports_the_manifest_ids_kinds_and_licenses():
    client, _ = _client()
    body = client.get("/internal/v1/voice/status", headers=CONTEXT).json()
    manifest = body["manifest"]
    default = build_default_manifest()
    assert manifest["count"] == len(default) == 4
    assert [m["id"] for m in manifest["models"]] == [s.id for s in default]
    assert [m["kind"] for m in manifest["models"]] == [s.kind for s in default]
    assert [m["license"] for m in manifest["models"]] == [s.license for s in default]
    assert manifest["kinds"] == ["tts", "asr", "vad", "voiceprint"]
    assert manifest["licenses"] == sorted({"Apache-2.0", "CC-BY-4.0", "MIT"})
    assert manifest["rights_clean"] is True


def test_status_reports_stage_presence_without_running_any_stage():
    asr, tts, verifier = FakeAsr(), FakeTts(), FakeSpeaker()
    client, _ = _client(_pipeline(asr=asr, tts=tts, verifier=verifier))
    body = client.get("/internal/v1/voice/status", headers=CONTEXT).json()
    assert body["stages"] == {"wake": False, "asr": True, "tts": True, "voiceprint": True}
    assert asr.calls == [] and tts.calls == [] and verifier.calls == []


def test_status_is_unavailable_without_a_required_stage():
    client, _ = _client(_pipeline(tts=None))
    body = client.get("/internal/v1/voice/status", headers=CONTEXT).json()
    assert body["enabled"] is True
    assert body["available"] is False
    assert body["reason"] == "voice needs tts before a turn can run"
    assert body["stages"]["tts"] is False


def test_status_reports_disabled_voice():
    client, _ = _client(enabled=False)
    body = client.get("/internal/v1/voice/status", headers=CONTEXT).json()
    assert body["enabled"] is False
    assert body["available"] is False
    assert body["reason"] == "voice is disabled by configuration"
    assert body["state"] == "idle"  # disabled is a policy state, not a voice state


def test_status_microphone_is_an_explicit_placeholder():
    client, _ = _client()
    body = client.get("/internal/v1/voice/status", headers=CONTEXT).json()
    microphone = body["microphone"]
    assert microphone["placeholder"] is True
    assert microphone["state"] == "unknown"
    assert microphone["open"] is False
    assert microphone["muted"] is None
    assert "never opens audio" in microphone["note"]
    assert body["audio"] == {"real_audio": False, "inference": False, "mode": "foundation"}


def test_status_accepts_an_injected_microphone_snapshot():
    snapshot = {"state": "muted", "placeholder": False, "open": True, "muted": True,
                "source": "client-device"}
    client, _ = _client(microphone=snapshot)
    body = client.get("/internal/v1/voice/status", headers=CONTEXT).json()
    assert body["microphone"] == snapshot
    assert snapshot == {"state": "muted", "placeholder": False, "open": True, "muted": True,
                        "source": "client-device"}  # the caller's mapping is not mutated


# ---------------------------------------------------------------------------
# Models: rights-clean projection, no host paths
# ---------------------------------------------------------------------------

def test_models_requires_principal_context():
    client, _ = _client()
    response = client.get("/internal/v1/voice/models")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"


def test_models_projects_the_default_manifest_rights_clean():
    client, _ = _client()
    response = client.get("/internal/v1/voice/models", headers=CONTEXT)
    assert response.status_code == 200
    assert response.headers["x-request-id"] == REQUEST_ID
    body = response.json()
    default = build_default_manifest()
    assert body["count"] == 4
    assert body["rights_clean"] is True
    assert body["models"] == [router_module._project_model(spec) for spec in default]
    for model, spec in zip(body["models"], default):
        assert model["id"] == spec.id
        assert model["kind"] == spec.kind
        assert model["license"] == spec.license
        assert model["commercial_ok"] is True
        assert model["sha256"] is None  # nothing pinned by this foundation
        assert model["source"].startswith("https://")


def test_models_projection_only_contains_rights_clean_entries():
    client, _ = _client()
    body = client.get("/internal/v1/voice/models", headers=CONTEXT).json()
    for model in body["models"]:
        assert model["commercial_ok"] is True
        assert classify_license(model["license"]) is True
        assert model["id"] not in FILM_CHARACTER_VOICES
    # The rejected families never appear in the bundled default projection.
    ids = {model["id"] for model in body["models"]}
    assert "openwakeword-pretrained" not in ids
    assert "jarvis-high" not in ids


def test_models_projection_has_no_host_paths():
    client, _ = _client()
    body = client.get("/internal/v1/voice/models", headers=CONTEXT).json()
    _assert_no_host_paths(body)


def test_models_redacts_a_local_source_instead_of_leaking_it():
    local = ModelSpec(id="kokoro", kind="tts", source="D:\\models\\kokoro", sha256="",
                      license="Apache-2.0")
    relative = ModelSpec(id="parakeet-tdt-0.6b-v2", kind="asr", source="models/parakeet",
                         sha256="", license="CC-BY-4.0")
    client, _ = _client(_pipeline(manifest=(local, relative)))
    body = client.get("/internal/v1/voice/models", headers=CONTEXT).json()
    assert [m["source"] for m in body["models"]] == [None, None]
    assert body["rights_clean"] is True  # rights are clean; only the path is host state
    _assert_no_host_paths(body)


def test_models_reports_a_byo_non_commercial_entry_honestly():
    # Runtime BYO is not gated (pipeline.py contract); the projection must never
    # claim a film-character/non-commercial entry is bundleable.
    byo = ModelSpec(id="jarvis-high", kind="tts", source="https://example.invalid/jarvis",
                    sha256="", license="CC-BY-4.0")
    client, _ = _client(_pipeline(manifest=(byo,)))
    body = client.get("/internal/v1/voice/models", headers=CONTEXT).json()
    assert body["rights_clean"] is False
    assert body["models"][0]["commercial_ok"] is False
    assert body["models"][0]["id"] == "jarvis-high"


def test_models_reports_an_uncleared_license_as_not_commercial():
    nc = ModelSpec(id="openwakeword-pretrained", kind="wake", source="https://example.invalid",
                   sha256="", license="CC-BY-NC-SA-4.0")
    client, _ = _client(_pipeline(manifest=(nc,)))
    body = client.get("/internal/v1/voice/models", headers=CONTEXT).json()
    assert body["rights_clean"] is False
    assert body["models"][0]["commercial_ok"] is False


# ---------------------------------------------------------------------------
# Structured VoiceError envelope
# ---------------------------------------------------------------------------

class _BrokenManifest:
    """Duck-typed pipeline whose manifest raises the distribution-gate error."""

    wake = None
    asr = None
    tts = None
    verifier = None
    state = VoiceState.IDLE

    @property
    def manifest(self):
        raise VoiceError("LICENSE_REJECTED", "model 'jarvis-high' rejected: film-character voice",
                         details={"id": "jarvis-high", "license": "CC-BY-4.0"})


class _BoomState:
    """Duck-typed pipeline whose state accessor explodes (internal failure)."""

    wake = None
    asr = None
    tts = None
    verifier = None

    @property
    def state(self):
        raise RuntimeError("boom: secret-token-abc")

    @property
    def manifest(self):
        return build_default_manifest()


def test_models_maps_a_voice_error_to_the_structured_envelope():
    client, _ = _client(_BrokenManifest())
    response = client.get("/internal/v1/voice/models", headers=CONTEXT)
    assert response.status_code == 422
    assert response.headers["x-request-id"] == REQUEST_ID
    error = response.json()["error"]
    assert error["code"] == "LICENSE_REJECTED"
    assert error["message"]
    assert error["details"] == {"id": "jarvis-high", "license": "CC-BY-4.0"}
    assert error["retryable"] is False
    assert error["request_id"] == REQUEST_ID


def test_status_maps_a_voice_error_to_the_structured_envelope():
    client, _ = _client(_BrokenManifest())
    response = client.get("/internal/v1/voice/status", headers=CONTEXT)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "LICENSE_REJECTED"
    assert error["details"]["id"] == "jarvis-high"


def test_status_maps_an_unexpected_failure_to_internal_without_leaking():
    client, _ = _client(_BoomState())
    response = client.get("/internal/v1/voice/status", headers=CONTEXT)
    assert response.status_code == 500
    error = response.json()["error"]
    assert error["code"] == "INTERNAL"
    assert error["message"] == "voice status projection failed"
    assert "details" not in error
    serialized = response.text
    assert "boom" not in serialized and "secret-token" not in serialized
    assert "RuntimeError" not in serialized


def test_unknown_voice_error_code_fails_closed_as_500():
    class _Weird:
        wake = asr = tts = verifier = None
        state = VoiceState.IDLE

        @property
        def manifest(self):
            raise VoiceError("SOMETHING_NEW", "unmapped code")

    app = FastAPI()
    app.include_router(create_router(_Weird()))
    with TestClient(app) as client:
        response = client.get("/internal/v1/voice/models", headers=CONTEXT)
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "SOMETHING_NEW"


# ---------------------------------------------------------------------------
# Defaults + package exports (no audio, no inference, no heavy import)
# ---------------------------------------------------------------------------

def test_router_defaults_to_the_rights_clean_pipeline():
    # No injection: create_voice_app() builds engines.build_pipeline() over the
    # gated default manifest, with lazy engines.
    with TestClient(create_voice_app()) as client:
        body = client.get("/internal/v1/voice/status", headers=CONTEXT).json()
    assert body["manifest"]["rights_clean"] is True
    assert [m["id"] for m in body["manifest"]["models"]] == [
        spec.id for spec in build_default_manifest()]
    assert body["stages"] == {"wake": False, "asr": True, "tts": True, "voiceprint": True}
    assert body["available"] is True
    assert _heavy_loaded() == []  # build_pipeline is lazy: no ML engine entered sys.modules


def test_enabled_env_var_switch_and_explicit_override(monkeypatch):
    monkeypatch.setenv("ATLAS_VOICE_ENABLED", "0")
    client, _ = _client(_pipeline())
    assert client.get("/internal/v1/voice/status", headers=CONTEXT).json()["enabled"] is False

    forced, _ = _client(_pipeline(), enabled=True)
    assert forced.get("/internal/v1/voice/status", headers=CONTEXT).json()["enabled"] is True

    monkeypatch.setenv("ATLAS_VOICE_ENABLED", "1")
    default_on, _ = _client(_pipeline())
    assert default_on.get("/internal/v1/voice/status", headers=CONTEXT).json()["enabled"] is True


def test_package_reexports_the_router_additively():
    assert voice_pkg.create_router is create_router
    assert voice_pkg.create_voice_app is create_voice_app


def test_importing_the_foundation_does_not_load_fastapi_or_engines():
    code = "\n".join([
        "import sys",
        "import services.voice",  # package __init__: foundation only
        "names = ['fastapi', 'sherpa_onnx', 'numpy']",
        "print(' '.join(n for n in names if n in sys.modules))",
    ])
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(_REPO_ROOT),
                          capture_output=True, text=True, timeout=120,
                          env=_clean_env())
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == ""


def test_lazy_export_loads_the_router_only_on_demand():
    code = "\n".join([
        "from services.voice import create_voice_app",
        "print(create_voice_app.__name__)",
    ])
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(_REPO_ROOT),
                          capture_output=True, text=True, timeout=120,
                          env=_clean_env())
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "create_voice_app"