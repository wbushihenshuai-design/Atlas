"""atlas voice edge service (FastAPI).

Serves a localhost full-duplex voice client and the /ws/voice-media channel.
Ears (ASR) and mouth (TTS) run locally/offline; the "brain" is the frozen
gateway run path on the Linux server (VM202), reached over tailnet + token.

Barge-in follows contracts/channel-audio-desktop.md: the client stops local
playback immediately; the server increments `generation`, cancels the in-flight
run, and stale-generation audio/transcripts are discarded.

Run (Win11, localhost so the browser mic is a secure context):
    set ATLAS_GATEWAY_TOKEN=...   (or tmp/gw-token.txt, gitignored)
    python -m uvicorn services.voice.service:create_app --factory --host 127.0.0.1 --port 8120

ADDITIVE coordinator path (opt-in, legacy messages unchanged)
--------------------------------------------------------------
The proven ``utterance`` / ``barge_in`` / ``ping`` messages stay exactly as they
are; a client may instead drive one turn through ``services/voice/
turn_service.py`` (``VoiceTurnCoordinator`` over the same ASR/TTS seams + the
Brain) with the NEW message types below:

    -> {"type": "utterance_turn", "audio_b64": "<base64 PCM16>", "sample_rate": 16000}
    -> {"type": "utterance_turn", "text": "已经转写好的话"}
    <- {"type": "state", "state": "thinking"}
    <- {"type": "stt"} / {"type": "reply"} / {"type": "audio"} / {"type": "error"}
    <- {"type": "turn_result", "interrupted": bool, "generation": N, ...}
    <- {"type": "state", "state": "idle"|"listening", "generation": N}
    -> {"type": "turn_interrupt"}                       (barge-in)
    <- {"type": "generation"} + {"type": "state"} + {"type": "turn_interrupt",
                                                     "interrupted": bool}

``ATLAS_VOICE_TURN_COORDINATOR=0`` disables the new path only (those messages
answer ``FEATURE_DISABLED``); legacy clients can never see a difference.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from services.voice.asr import Asr, SenseVoiceAsr, _read_key, dashscope_transcribe, default_local_asr
from services.voice.brain import Brain, load_token
from services.voice.pipeline import VoiceError, VoicePipeline
from services.voice.tts import Tts
from services.voice.turn_service import CallableAsr, CallableTts, VoiceTurnService

ROOT = Path(__file__).resolve().parents[2]
STATIC = Path(__file__).resolve().parent / "static"


def clean_for_speech(text: str) -> str:
    """Strip markdown/code so TTS reads prose, not symbols."""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"[`*_#>|~\[\]()]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def speech_excerpt(text: str, max_sentences: int = 2) -> str:
    """Voice replies stay short for low TTS latency; full text still displayed."""
    parts = re.split(r"(?<=[。！？!?])", text)
    parts = [p for p in parts if p.strip()]
    return "".join(parts[:max_sentences]) or text


def transcribe_pcm(asr: Asr | SenseVoiceAsr, pcm: bytes, sample_rate: int) -> str:
    """The edge's ASR policy: cloud engine first when configured, local fallback.

    Extracted verbatim from the legacy ``process`` handler so the additive
    coordinator path (turn_service.py) reuses exactly the same policy instead
    of duplicating it; the legacy path calls this identical function.

    DashScope is only tried when ``ATLAS_ASR_ENGINE`` is the default
    ``dashscope`` AND a key is actually present; ``ATLAS_ASR_ENGINE=sensevoice``
    (or any other value) goes straight to the local engine (SenseVoiceSmall by
    default) with zero wasted cloud/whisper round-trips.
    """
    engine = os.environ.get("ATLAS_ASR_ENGINE", "dashscope").strip().lower()
    if engine == "dashscope" and _read_key():
        try:
            return dashscope_transcribe(pcm, sample_rate)
        except Exception:  # noqa: BLE001 - local SenseVoice is the offline fallback
            return asr.transcribe_pcm16(pcm, sample_rate, "zh")
    return asr.transcribe_pcm16(pcm, sample_rate, "zh")


def create_app(*, asr: Asr | SenseVoiceAsr | None = None, tts: Tts | None = None,
               brain: Brain | None = None,
               turn_service: VoiceTurnService | None = None) -> FastAPI:
    """Build the voice edge app; every seam is injectable for tests/embedding.

    The keyword-only injections are additive: ``create_app()`` (what
    ``uvicorn --factory`` calls) builds the real Asr/Tts/Brain exactly as
    before. ``turn_service`` injects the service-level coordinator handler
    (tests/embedding); when omitted it is built lazily from the injected
    asr/tts/brain the first time an ``utterance_turn`` message arrives.
    """
    app = FastAPI(title="atlas-voice-service", version="0.1.0")
    if asr is None:
        asr = default_local_asr(ROOT)
    if tts is None:
        tts = Tts(str(ROOT / "models" / "piper" / "zh_CN-huayan-medium.onnx"))
    gateway_url = os.environ.get("ATLAS_GATEWAY_URL", "http://127.0.0.1:8101")
    if brain is None:
        brain = Brain(gateway_url, load_token(str(ROOT)))
    tools = [t.strip() for t in os.environ.get("ATLAS_VOICE_ALLOWED_TOOLS", "memory_search,memory_save").split(",") if t.strip()]

    @app.get("/health/live")
    def live():
        return {"status": "ok", "service": "voice"}

    @app.get("/health/ready")
    def ready():
        return {"status": "ok" if brain.token else "no_token",
                "service": "voice", "gateway": gateway_url, "tools": tools}

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
    # Silero VAD browser assets (original-exe wrapper expects this exact base).
    vad_dir = ROOT / "web" / "assets" / "voice-space" / "vad"
    if vad_dir.exists():
        app.mount("/assets/voice-space/vad", StaticFiles(directory=str(vad_dir)), name="vad")

    @app.websocket("/ws/voice-media")
    async def voice_ws(sock: WebSocket):
        await sock.accept()
        state = {"gen": 1, "run_id": None, "worker": None}
        await sock.send_json({"type": "hello", "generation": state["gen"]})

        async def send_if_current(g, msg):
            if state["gen"] == g:
                await sock.send_json(msg)

        # --- ADDITIVE coordinator path (turn_service.py) -------------------
        # Only the NEW message types ("utterance_turn" / "turn_interrupt")
        # reach this; the legacy utterance/barge_in flow below is unchanged.
        turn = {"service": turn_service}
        turn_tasks: set[asyncio.Task] = set()

        def coordinator_service() -> VoiceTurnService:
            """Build the service-level turn handler on first use (lazy, no audio)."""
            service = turn["service"]
            if service is None:
                pipeline = VoicePipeline(
                    asr=CallableAsr(lambda pcm, rate: transcribe_pcm(asr, pcm, rate)),
                    tts=CallableTts(tts.synth),
                )
                service = VoiceTurnService(pipeline, brain=brain, allowed_tools=tools)
                turn["service"] = service
            return service

        async def safe_send(msg: dict) -> None:
            """Send or give up: a closed socket has nobody left to tell."""
            try:
                await sock.send_json(msg)
            except Exception:  # noqa: BLE001 - client gone / socket closed
                pass

        async def emit_turn(message: dict) -> None:
            """Run one coordinated turn and emit its frozen TurnResult."""
            service = None
            try:
                service = coordinator_service()
                await safe_send({"type": "state", "state": "thinking"})
                result = await service.handle_utterance(message)
            except VoiceError as exc:
                await safe_send({"type": "error", "code": exc.code,
                                 "message": exc.message, "details": exc.details})
                if service is not None:
                    await safe_send({"type": "state", "state": service.state.value,
                                     "generation": service.generation})
                return
            except Exception as exc:  # noqa: BLE001 - surface it, keep the socket alive
                await safe_send({"type": "error",
                                 "message": f"{type(exc).__name__}: {exc}"})
                return
            g = result.generation
            if result.interrupted:
                await safe_send({"type": "turn_result", "interrupted": True,
                                 "generation": g, "turn_id": result.turn_id,
                                 "duration_ms": result.duration_ms,
                                 "audio_bytes": 0, "sample_rate": 0})
            else:
                if result.text:
                    await safe_send({"type": "stt", "text": result.text, "generation": g})
                if result.reply:
                    await safe_send({"type": "reply", "text": result.reply,
                                     "generation": g})
                if result.audio_out:
                    await safe_send({"type": "audio",
                                     "audio_b64": base64.b64encode(result.audio_out).decode("ascii"),
                                     "sample_rate": result.sample_rate, "generation": g})
                await safe_send({"type": "turn_result", "interrupted": False,
                                 "generation": g, "turn_id": result.turn_id,
                                 "duration_ms": result.duration_ms,
                                 "audio_bytes": len(result.audio_out),
                                 "sample_rate": result.sample_rate})
            # The coordinator's resting state (idle after a complete turn,
            # listening after a barge-in) is what the machine really is.
            await safe_send({"type": "state", "state": service.state.value,
                             "generation": g})

        async def process(g, pcm, sr):
            try:
                await send_if_current(g, {"type": "state", "state": "thinking", "generation": g})
                text = await asyncio.to_thread(transcribe_pcm, asr, pcm, sr)
                if state["gen"] != g:
                    return
                await sock.send_json({"type": "stt", "text": text, "generation": g})
                if not text:
                    await send_if_current(g, {"type": "state", "state": "listening", "generation": g})
                    return
                created = await asyncio.to_thread(brain.create_run, text, allowed_tools=tools)
                if state["gen"] != g:
                    await asyncio.to_thread(brain.cancel, created["run_id"])
                    return
                if created["error"]:
                    await send_if_current(g, {"type": "error", "message": str(created["error"].get("message", created["error"])), "generation": g})
                    await send_if_current(g, {"type": "state", "state": "listening", "generation": g})
                    return
                state["run_id"] = created["run_id"]
                result = await asyncio.to_thread(brain.wait_reply, created["run_id"], 120, lambda: state["gen"] != g)
                state["run_id"] = None
                if state["gen"] != g:
                    return
                reply = result["reply"]
                if result["state"] != "succeeded" or not reply:
                    if result["state"] not in ("interrupted", "cancelled"):
                        await send_if_current(g, {"type": "error", "message": "抱歉，我这会儿没处理成功，请稍后再说一次。", "generation": g})
                    await send_if_current(g, {"type": "state", "state": "listening", "generation": g})
                    return
                await asyncio.to_thread(brain.remember, text, reply)
                await sock.send_json({"type": "reply", "text": reply, "generation": g})
                speech = speech_excerpt(clean_for_speech(reply))
                await sock.send_json({"type": "state", "state": "speaking", "generation": g})
                if tts.engine == "dashscope":
                    it = tts.stream_dashscope(speech)
                    seq = 0
                    while True:
                        chunk = await asyncio.to_thread(next, it, None)
                        if chunk is None or state["gen"] != g:
                            break
                        seq += 1
                        await sock.send_json({"type": "audio_chunk",
                                              "data_b64": base64.b64encode(chunk).decode("ascii"),
                                              "sample_rate": 24000, "generation": g, "seq": seq})
                    await send_if_current(g, {"type": "audio_end", "generation": g})
                else:
                    wav, sr_out = await asyncio.to_thread(tts.synth_wav, speech)
                    if state["gen"] != g:
                        return
                    await sock.send_json({"type": "audio", "audio_b64": base64.b64encode(wav).decode("ascii"),
                                          "sample_rate": sr_out, "generation": g})
                await send_if_current(g, {"type": "state", "state": "listening", "generation": g})
            except Exception as exc:  # noqa: BLE001 - surface to client, keep socket alive
                try:
                    await send_if_current(g, {"type": "error", "message": f"{type(exc).__name__}: {exc}", "generation": g})
                except Exception:
                    pass

        try:
            while True:
                msg = await sock.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if "text" not in msg:
                    continue
                data = json.loads(msg["text"])
                t = data.get("type")
                if t == "utterance":
                    # A new utterance supersedes in-flight work (barge-in semantics).
                    if state["worker"] and not state["worker"].done():
                        state["gen"] += 1
                        if state["run_id"]:
                            asyncio.create_task(asyncio.to_thread(brain.cancel, state["run_id"]))
                    if turn["service"] is not None:
                        # Additive: a coordinated turn is superseded too (no-op
                        # when the new path was never used on this socket).
                        turn["service"].interrupt()
                    g = state["gen"]
                    pcm = base64.b64decode(data.get("audio_b64", ""))
                    sr = int(data.get("sample_rate", 16000))
                    state["worker"] = asyncio.create_task(process(g, pcm, sr))
                elif t == "utterance_turn":
                    # ADDITIVE: run one turn through the VoiceTurnCoordinator.
                    task = asyncio.create_task(emit_turn(data))
                    turn_tasks.add(task)
                    task.add_done_callback(turn_tasks.discard)
                elif t == "turn_interrupt":
                    # ADDITIVE barge-in for the coordinator path.
                    service = turn["service"]
                    interrupted = service.interrupt() if service is not None else False
                    value = service.generation if service is not None else state["gen"]
                    await sock.send_json({"type": "generation", "value": value})
                    await sock.send_json({"type": "state", "state": "listening",
                                          "generation": value})
                    await sock.send_json({"type": "turn_interrupt",
                                          "interrupted": interrupted,
                                          "generation": value})
                elif t == "barge_in":
                    state["gen"] += 1
                    if state["run_id"]:
                        asyncio.create_task(asyncio.to_thread(brain.cancel, state["run_id"]))
                    if turn["service"] is not None:
                        # Additive: the legacy barge-in also stops a coordinated turn.
                        turn["service"].interrupt()
                    await sock.send_json({"type": "generation", "value": state["gen"]})
                    await sock.send_json({"type": "state", "state": "listening", "generation": state["gen"]})
                elif t == "ping":
                    await sock.send_json({"type": "pong"})
        except WebSocketDisconnect:
            pass
        finally:
            for task in list(turn_tasks):
                task.cancel()
            if state["run_id"]:
                asyncio.create_task(asyncio.to_thread(brain.cancel, state["run_id"]))

    return app