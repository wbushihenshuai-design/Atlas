#!/usr/bin/env python3
"""Real voice-path acceptance on VM202: a spoken turn over the WS media edge.

Flow (product path, no simulation):
  WS /ws/voice-media  ->  {"type":"utterance_turn","text":"..."}
  <- stt (text path), reply (model answer), audio (TTS wave bytes), turn_result

The reply comes from the frozen gateway run path (real dumate model); the audio is
produced by ``services.voice.tts.Tts`` with the ``edge`` engine (free, keyless).
The result asserts *audio bytes came back*, not just a text answer -- that is the
"audio file stream" leg the objective asks for.

ASR-from-audio is NOT asserted: it needs a faster-whisper model directory and
huggingface.co is unreachable from this box, so the audio->text direction stays
unverified (honest note, not a silent pass).
"""
from __future__ import annotations

import asyncio
import base64
import json
import sys
import wave
from io import BytesIO

import websockets

URL = "ws://127.0.0.1:8120/ws/voice-media"
PROMPT = "用一句话说明你现在能做什么，不要超过三十个字。"


async def main() -> int:
    frames: list[dict] = []
    async with websockets.connect(URL, open_timeout=10, ping_interval=None) as sock:
        hello = json.loads(await asyncio.wait_for(sock.recv(), timeout=15))
        frames.append(hello)
        print("hello:", json.dumps(hello, ensure_ascii=False)[:200])

        await sock.send(json.dumps({"type": "utterance_turn", "text": PROMPT},
                                   ensure_ascii=False))
        deadline = asyncio.get_event_loop().time() + 150
        while asyncio.get_event_loop().time() < deadline:
            try:
                raw = await asyncio.wait_for(sock.recv(), timeout=150)
            except (asyncio.TimeoutError, websockets.exceptions.ConnectionClosed):
                break
            try:
                msg = json.loads(raw)
            except Exception:  # noqa: BLE001
                continue
            frames.append(msg)
            kind = msg.get("type")
            if kind == "audio":
                size = len(msg.get("data_b64") or msg.get("audio_b64") or "")
                print(f"audio frame: {size} b64 chars, sample_rate={msg.get('sample_rate')}")
            else:
                print("frame:", json.dumps(msg, ensure_ascii=False)[:220])
            if kind == "turn_result":
                break

    kinds = [f.get("type") for f in frames]
    reply = next((f.get("text") or f.get("reply") or "" for f in frames if f.get("type") == "reply"), "")
    audio = next((f for f in frames if f.get("type") == "audio"), None)
    audio_bytes = b""
    if audio:
        b64 = audio.get("data_b64") or audio.get("audio_b64") or ""
        try:
            audio_bytes = base64.b64decode(b64)
        except Exception:  # noqa: BLE001
            audio_bytes = b""

    if audio_bytes:
        open("/tmp/voice-reply.mp3", "wb").write(audio_bytes)
        print("saved /tmp/voice-reply.mp3", len(audio_bytes), "bytes")
    print()
    print("frames:", kinds)
    print("reply length:", len(reply), "| reply:", reply[:120])
    print("audio bytes:", len(audio_bytes), "| first magic:", audio_bytes[:4])

    ok_reply = bool(reply.strip())
    ok_audio = len(audio_bytes) > 2000
    ok_result = "turn_result" in kinds
    print("RESULT:",
          "ALL_PASS" if (ok_reply and ok_audio and ok_result)
          else f"FAILED reply={ok_reply} audio={ok_audio} turn_result={ok_result}")
    return 0 if (ok_reply and ok_audio and ok_result) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))