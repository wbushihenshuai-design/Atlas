"""Voice owner HTTP face (P08/P09) — READ-ONLY projection, no audio, no inference.

Three routes, mirroring the skills/documents owner convention:

    GET /health/live              anonymous liveness
    GET /health/ready             stage/manifest readiness (503 + checks when not)
    GET /internal/v1/voice/status pipeline state + stage/manifest availability
    GET /internal/v1/voice/models rights-clean manifest projection (no host paths)

The gateway is the authentication boundary: it injects X-Principal-ID /
X-Workspace-ID / X-Request-ID. ``/internal/v1`` never serves an anonymous
caller — a missing principal is UNAUTHENTICATED (401) and a missing workspace
is VALIDATION_FAILED (400), the same contract as services/skills/router.py.
Failures are the house structured envelope
``{"error": {code, message, details?, retryable, request_id}}`` built from
``VoiceError``.

What this face is NOT: it never opens a microphone/speaker, never records or
plays audio, never runs ASR/TTS/VAD inference, and never downloads a model.
The status route only reads ``VoicePipeline.state`` (the frozen
VoiceStateMachine) and the injected manifest; the models route only projects
``ModelSpec`` fields. Microphone state is a PLACEHOLDER owned by the client
device (``placeholder: true``); the caller may inject a real snapshot once a
device owner exists, but this module still never touches a device itself.

Injection: ``create_router(pipeline=...)`` / ``create_voice_app(...)`` default
to ``engines.build_pipeline()``, which gates the rights-clean default manifest
(Kokoro Apache-2.0 TTS, Parakeet CC-BY-4.0 ASR, silero MIT VAD, CAM++ Apache-2.0
voiceprint) and builds lazily — importing/building never loads an ML engine.
A BYO injected pipeline is not gated here (personal runtime use stays allowed,
``pipeline.py`` contract); the projection reports each entry's DERIVED
``commercial_ok`` plus the aggregate ``rights_clean`` flag instead of claiming
a gate ran, so a non-commercial BYO entry can never be mistaken for a bundled
asset. ``gate_manifest`` remains the distribution-time gate.
"""
from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from services.voice.engines import build_pipeline
from services.voice.pipeline import ModelSpec, VoiceError, VoicePipeline, VoiceState

__all__ = ["create_router", "create_voice_app"]

_SERVICE = "voice"
_VERSION = "1.0.0"
_SCHEMA_VERSION = 1

# House error envelope: same mapping family as services/tools/router.py, plus the
# licence/engine codes the voice foundation raises. Unknown codes fail closed 500.
_ERROR_STATUS = {
    "VALIDATION_FAILED": 400,
    "UNAUTHENTICATED": 401,
    "FORBIDDEN": 403, "FEATURE_DISABLED": 403,
    "NOT_FOUND": 404, "SPEAKER_NOT_ENROLLED": 404,
    "ILLEGAL_TRANSITION": 409, "INVALID_STATE": 409,
    "LICENSE_REJECTED": 422,
    "ENGINE_FAILED": 500, "INTERNAL": 500,
    "UNSUPPORTED_KIND": 503, "MODEL_NOT_PROVISIONED": 503,
    "ENGINE_UNAVAILABLE": 503,
}

_DEFAULT_REQUEST_ID = "req_00000000-0000-7000-8000-000000000000"

# A voice turn needs ears and mouth; wake is optional/BYO and the voiceprint gate
# is optional, so only asr+tts decide `available` (voice is OPTIONAL per the
# approved decision — text stays complete when it is unavailable).
_REQUIRED_STAGES = ("asr", "tts")

_DISABLED_VALUES = frozenset({"", "0", "false", "no", "off"})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _request_id(request: Request) -> str:
    return request.headers.get("x-request-id") or _DEFAULT_REQUEST_ID


def _error_response(exc: VoiceError, request_id: str) -> JSONResponse:
    content: dict[str, Any] = {
        "code": exc.code,
        "message": exc.message,
        "retryable": False,
        "request_id": request_id,
    }
    if exc.details:
        content["details"] = exc.details
    return JSONResponse(status_code=_ERROR_STATUS.get(exc.code, 500),
                        content={"error": content},
                        headers={"X-Request-ID": request_id})


def _context(request: Request) -> tuple[str, str]:
    """Require the gateway-injected caller context (workspace_id, principal_id)."""
    principal_id = request.headers.get("x-principal-id")
    if not principal_id:
        raise VoiceError("UNAUTHENTICATED", "authenticated principal context is required")
    workspace_id = request.headers.get("x-workspace-id")
    if not workspace_id:
        raise VoiceError("VALIDATION_FAILED", "X-Workspace-ID context header is required")
    return workspace_id, principal_id


def _resolve_enabled(enabled: bool | None) -> bool:
    """Operator switch; voice is optional, so an explicit False wins over env."""
    if enabled is not None:
        return bool(enabled)
    return os.environ.get("ATLAS_VOICE_ENABLED", "1").strip().lower() not in _DISABLED_VALUES


# ---------------------------------------------------------------------------
# Manifest projection
# ---------------------------------------------------------------------------

def _public_source(source: str) -> str | None:
    """Publish provenance URLs only; a local path is host state, never exposed."""
    value = (source or "").strip()
    lowered = value.lower()
    return value if lowered.startswith(("https://", "http://")) else None


def _project_model(spec: ModelSpec) -> dict[str, Any]:
    """One manifest entry as the wire projection (``commercial_ok`` is derived)."""
    return {
        "id": spec.id,
        "kind": spec.kind,
        "license": spec.license,
        "commercial_ok": bool(spec.commercial_ok),
        "sha256": spec.sha256 or None,  # None = not pinned yet (this ships no hashes)
        "source": _public_source(spec.source),
    }


def _manifest_projection(specs: Iterable[ModelSpec]) -> dict[str, Any]:
    entries = tuple(specs)
    models = [_project_model(spec) for spec in entries]
    return {
        "count": len(models),
        "models": models,
        "kinds": [spec.kind for spec in entries],
        "licenses": sorted({spec.license for spec in entries}),
        # True only when every entry is cleared by classify_license + the
        # film-character denylist; a BYO manifest may legitimately report False.
        "rights_clean": all(model["commercial_ok"] for model in models),
    }


# ---------------------------------------------------------------------------
# Status projection
# ---------------------------------------------------------------------------

def _microphone_placeholder() -> dict[str, Any]:
    """Placeholder only: microphone state belongs to the client device."""
    return {
        "state": "unknown",
        "placeholder": True,
        "open": False,
        "muted": None,
        "source": "client-device",
        "note": "microphone state is owned by the client device; this face never opens audio",
    }


def _stage_flags(pipeline: VoicePipeline) -> dict[str, bool]:
    # Injected containers are duck-typed at runtime; a missing slot reads False.
    return {
        "wake": getattr(pipeline, "wake", None) is not None,
        "asr": getattr(pipeline, "asr", None) is not None,
        "tts": getattr(pipeline, "tts", None) is not None,
        "voiceprint": getattr(pipeline, "verifier", None) is not None,
    }


def _state_value(pipeline: VoicePipeline) -> str:
    state = pipeline.state
    return state.value if isinstance(state, VoiceState) else str(state)


def _status_payload(pipeline: VoicePipeline, *, enabled: bool,
                    microphone: Mapping[str, Any] | None) -> dict[str, Any]:
    stages = _stage_flags(pipeline)
    manifest = _manifest_projection(pipeline.manifest)
    missing = [name for name in _REQUIRED_STAGES if not stages[name]]
    if not enabled:
        available = False
        reason = "voice is disabled by configuration"
    elif missing:
        available = False
        reason = f"voice needs {' and '.join(missing)} before a turn can run"
    else:
        available = True
        reason = None
    return {
        "service": _SERVICE,
        "version": _VERSION,
        "schema_version": _SCHEMA_VERSION,
        "time": _now(),
        "state": _state_value(pipeline),
        "states": [state.value for state in VoiceState],
        "enabled": enabled,
        "available": available,
        "reason": reason,
        "stages": stages,
        "manifest": manifest,
        # Placeholder unless a device owner injects a real snapshot (copied, so
        # the caller's mapping is never mutated by this face).
        "microphone": dict(microphone) if microphone is not None else _microphone_placeholder(),
        "audio": {
            "real_audio": False,
            "inference": False,
            "mode": "foundation",
        },
    }


def _models_payload(pipeline: VoicePipeline) -> dict[str, Any]:
    manifest = _manifest_projection(pipeline.manifest)
    return {
        "service": _SERVICE,
        "version": _VERSION,
        "schema_version": _SCHEMA_VERSION,
        "time": _now(),
        "count": manifest["count"],
        "rights_clean": manifest["rights_clean"],
        "licenses": manifest["licenses"],
        "models": manifest["models"],
    }


def _ready_response(payload: dict[str, Any]) -> JSONResponse:
    missing = [name for name in _REQUIRED_STAGES if not payload["stages"][name]]
    ready = payload["enabled"] and not missing
    checks = {
        "pipeline": {"status": "pass" if payload["enabled"] else "fail",
                     "enabled": payload["enabled"], "state": payload["state"]},
        "stages": {"status": "pass" if not missing else "fail",
                   "required": list(_REQUIRED_STAGES), "missing": missing,
                   "present": dict(payload["stages"])},
        "manifest": {"status": "pass" if payload["manifest"]["rights_clean"] else "warn",
                     "models": payload["manifest"]["count"]},
    }
    body: dict[str, Any] = {
        "status": "ready" if ready else "not_ready",
        "service": _SERVICE,
        "version": _VERSION,
        "schema_version": _SCHEMA_VERSION,
        "time": payload["time"],
        "checks": checks,
    }
    if not ready:
        body["reason"] = payload["reason"]
    return JSONResponse(status_code=200 if ready else 503, content=body)


def create_router(
    pipeline: VoicePipeline | None = None,
    *,
    enabled: bool | None = None,
    microphone: Mapping[str, Any] | None = None,
) -> APIRouter:
    """Build the voice HTTP face over an INJECTED pipeline.

    Defaults: ``engines.build_pipeline()`` (rights-clean gated manifest, lazy
    engines) and ``ATLAS_VOICE_ENABLED`` (voice is optional). ``microphone``
    replaces the placeholder with a caller-owned snapshot — no audio is opened.
    """
    voice = pipeline if pipeline is not None else build_pipeline()
    on = _resolve_enabled(enabled)
    router = APIRouter()

    def _snapshot() -> dict[str, Any]:
        return _status_payload(voice, enabled=on, microphone=microphone)

    @router.get("/health/live")
    def live() -> dict[str, Any]:
        return {"ok": True, "service": _SERVICE}

    @router.get("/health/ready")
    def ready() -> Any:
        # A broken injected pipeline is a not-ready answer, not a 500 stack.
        try:
            return _ready_response(_snapshot())
        except VoiceError as exc:
            return _error_response(exc, _DEFAULT_REQUEST_ID)
        except Exception:  # noqa: BLE001 - readiness probe must answer, not raise
            return JSONResponse(status_code=503, content={
                "status": "not_ready", "service": _SERVICE, "version": _VERSION,
                "schema_version": _SCHEMA_VERSION, "time": _now(),
                "checks": {"pipeline": {"status": "fail"}}})

    @router.get("/internal/v1/voice/status")
    def status(request: Request) -> Any:
        rid = _request_id(request)
        try:
            _context(request)
            return JSONResponse(content=_snapshot(), headers={"X-Request-ID": rid})
        except VoiceError as exc:
            return _error_response(exc, rid)
        except Exception:  # noqa: BLE001 - no internals leaked to the gateway face
            return _error_response(
                VoiceError("INTERNAL", "voice status projection failed"), rid)

    @router.get("/internal/v1/voice/models")
    def models(request: Request) -> Any:
        rid = _request_id(request)
        try:
            _context(request)
            return JSONResponse(content=_models_payload(voice),
                                headers={"X-Request-ID": rid})
        except VoiceError as exc:
            return _error_response(exc, rid)
        except Exception:  # noqa: BLE001 - no internals leaked to the gateway face
            return _error_response(
                VoiceError("INTERNAL", "voice manifest projection failed"), rid)

    return router


def create_voice_app(
    pipeline: VoicePipeline | None = None,
    *,
    enabled: bool | None = None,
    microphone: Mapping[str, Any] | None = None,
) -> FastAPI:
    """Isolated ASGI app for module tests; production composition stays external."""
    app = FastAPI(title="atlas-voice-module")
    app.include_router(create_router(pipeline, enabled=enabled, microphone=microphone))
    return app