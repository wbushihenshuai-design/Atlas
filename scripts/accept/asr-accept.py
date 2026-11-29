#!/usr/bin/env python3
"""Audio-IN acceptance on VM202: PCM speech -> text, both unit- and service-level.

Speech source: the TTS audio the product itself produced in the previous probe
(``/tmp/voice-reply.mp3``), converted to 16 kHz mono PCM16 with ffmpeg. So the two
legs are proven against each other: TTS wrote it, ASR reads it back.

Level 1 (unit)    services.voice.asr.Asr(models/faster-whisper-small)
Level 2 (service) WS /ws/voice-media  {"type":"utterance_turn","audio_b64":...}

Failure of either is reported honestly; nothing is faked.
"""
from __future__ import annotations

import asyncio
import base64
import json
import subprocess
import sys

import websockets

MP3 = "/tmp/voice-reply.mp3"
WAV = "/tmp/voice-reply-16k.wav"
MODEL_DIR = "/opt/atlas/models/faster-whisper-small"
EXPECT_HINTS = ("记", "查", "答", "做", "帮")  # characters the spoken reply contains


def to_wav() -> bytes:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", MP3,
                    "-ac", "1", "-ar", "16000", "-f", "wav", WAV], check=True)
    raw = open(WAV, "rb").read()
    # strip the 44-byte canonical WAV header -> raw PCM16 for the product seam
    return raw[44:] if raw[:4] == b"RIFF" else raw


async def level2(pcm: bytes) -> dict:
    url = "ws://127.0.0.1:8120/ws/voice-media"
    frames: list[dict] = []
    async with websockets.connect(url, open_timeout=10, ping_interval=None) as sock:
        await asyncio.wait_for(sock.recv(), timeout=15)  # hello
        await sock.send(json.dumps({"type": "utterance_turn",
                                    "audio_b64": base64.b64encode(pcm).decode(),
                                    "sample_rate": 16000}))
        deadline = asyncio.get_event_loop().time() + 240
        while asyncio.get_event_loop().time() < deadline:
            try:
                raw = await asyncio.wait_for(sock.recv(), timeout=240)
            except (asyncio.TimeoutError, websockets.exceptions.ConnectionClosed):
                break
            msg = json.loads(raw)
            frames.append(msg)
            print("  frame:", json.dumps(msg, ensure_ascii=False)[:180])
            if msg.get("type") == "turn_result":
                break
    stt = next((f for f in frames if f.get("type") == "stt"), None)
    reply = next((f for f in frames if f.get("type") == "reply"), None)
    audio = next((f for f in frames if f.get("type") == "audio"), None)
    return {"stt": stt, "reply": reply, "audio_bytes": (
        len(audio.get("data_b64") or audio.get("audio_b64") or "") if audio else 0),
        "turn_result": any(f.get("type") == "turn_result" for f in frames)}


def main() -> int:
    pcm = to_wav()
    print(f"pcm16 bytes: {len(pcm)} ({len(pcm) / 32000:.2f}s @16kHz)")

    print("== level 1: product Asr (local faster-whisper) ==")
    from services.voice.asr import Asr  # noqa: E402
    unit_text = Asr(MODEL_DIR).transcribe_pcm16(pcm, 16000, "zh")
    print("  transcript:", unit_text)

    print("== level 2: voice service WS, audio in ==")
    svc = asyncio.run(level2(pcm))
    svc_text = (svc.get("stt") or {}).get("text", "")
    print("  service stt:", svc_text)

    def ok(text: str) -> bool:
        return bool(text.strip()) and any(h in text for h in EXPECT_HINTS)

    l1, l2 = ok(unit_text), ok(svc_text)
    print()
    print(f"level1 (unit)    : {'PASS' if l1 else 'FAIL'}  {unit_text[:60]}")
    print(f"level2 (service) : {'PASS' if l2 else 'FAIL'}  {svc_text[:60]}"
          f"  audio_out={svc['audio_bytes']} b64  turn_result={svc['turn_result']}")
    ok_all = l1 and l2 and svc["audio_bytes"] > 2000 and svc["turn_result"]
    print("RESULT:", "ALL_PASS" if ok_all else "FAILED")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())