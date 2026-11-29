"""atlas voice edge service: ears (ASR) + mouth (TTS) + barge-in generation.

Language-neutral seams: asr.py / tts.py / brain.py each expose a tiny interface
so a future Go rewrite can swap the ML engines for whisper.cpp / ONNX / piper
sidecars behind the same contract, and keep brain.py's frozen gateway HTTP path.
"""

# Additive re-export of the offline pipeline foundation (P08/P09): interfaces,
# model manifest + license gate, voice state machine. Stdlib-only; the Brain
# core (brain.py / asr.py / tts.py / service.py) is untouched.
from services.voice.pipeline import (
    ModelSpec,
    VoiceError,
    VoicePipeline,
    VoiceState,
    VoiceStateMachine,
    build_default_manifest,
    classify_license,
    gate_manifest,
)

# Additive re-export of the engine adapter foundation (P08/P09): adapter
# Protocol shapes over lazy real engines, deterministic fakes and the
# manifest-driven pipeline builder. Importing this package stays stdlib-only —
# the heavy engines are imported inside the adapter/backend methods.
from services.voice.engines import (
    AsrBackend,
    CamppSpeakerAdapter,
    EngineFactory,
    FakeAsr,
    FakeSpeaker,
    FakeTts,
    FakeVad,
    SherpaAsrAdapter,
    SherpaTtsAdapter,
    SileroVadAdapter,
    SpeakerBackend,
    TtsBackend,
    VadBackend,
    build_adapters,
    build_pipeline,
    default_engine_factory,
)

# Additive re-export of the turn coordinator (services/voice/turn.py): drives
# one utterance through listening -> ASR -> thinking -> run -> speaking -> TTS
# -> idle over the frozen stage seams, with barge-in generations. Stdlib-only
# (asyncio/threading); service.py and brain.py stay untouched and unimported.
from services.voice.turn import (
    DEFAULT_SAMPLE_RATE,
    TurnResult,
    VoiceTurnCoordinator,
)

# Additive re-export of the service-level turn handler
# (services/voice/turn_service.py): runs one utterance (audio bytes or text)
# through the coordinator over the injected pipeline, with a Brain-backed
# run_creator (create_run/wait_reply/cancel) and interrupt() for barge-in. The
# module import stays stdlib-only (the default pipeline is built lazily).
from services.voice.turn_service import (
    CallableAsr,
    CallableTts,
    UtteranceAsr,
    VoiceTurnService,
    parse_utterance,
)

# Additive HTTP-face exports (services/voice/router.py). Resolved lazily via
# PEP 562 so importing the foundation stays light: the router pulls in FastAPI
# and is only loaded when one of these names is actually requested.
_ROUTER_EXPORTS = ("create_router", "create_voice_app")


def __getattr__(name: str):
    if name in _ROUTER_EXPORTS:
        from services.voice import router as voice_router

        value = getattr(voice_router, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ModelSpec",
    "VoiceError",
    "VoicePipeline",
    "VoiceState",
    "VoiceStateMachine",
    "build_default_manifest",
    "classify_license",
    "gate_manifest",
    # engine adapter foundation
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
    # voice turn coordinator
    "DEFAULT_SAMPLE_RATE",
    "TurnResult",
    "VoiceTurnCoordinator",
    # service-level turn handler (ASR/run_creator/TTS over the coordinator)
    "CallableAsr",
    "CallableTts",
    "UtteranceAsr",
    "VoiceTurnService",
    "parse_utterance",
    # voice HTTP face (lazy; see __getattr__)
    "create_router",
    "create_voice_app",
]
