"""Qwen3-TTS GPU sidecar (run with .venv-tts, NOT the main voice venv).

The exe's voice family (qwen3-tts) open-sourced. Loads once on the 2080Ti
(fp16 + SDPA; Turing has no bf16/FlashAttention), exposes POST /tts -> WAV.
The main voice service calls this when ATLAS_TTS_ENGINE=qwen3. This is the
"ML as sidecar" seam: a Go rewrite keeps the same HTTP contract.

Run:
  .venv-tts/Scripts/python -m uvicorn services.voice.qwen3_sidecar:app --host 127.0.0.1 --port 8121
Env: QWEN3_TTS_MODEL (default 0.6B-CustomVoice), QWEN3_TTS_SPEAKER (default Ethan).
"""
from __future__ import annotations

import io
import os
import threading

import numpy as np
import torch
from fastapi import FastAPI
from fastapi.responses import Response
from pydantic import BaseModel

MODEL = os.environ.get("QWEN3_TTS_MODEL", "Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice")
SPEAKER = os.environ.get("QWEN3_TTS_SPEAKER", "Ethan")
DEVICE = os.environ.get("QWEN3_TTS_DEVICE") or ("cuda:0" if torch.cuda.is_available() else "cpu")

app = FastAPI(title="qwen3-tts-sidecar")
_lock = threading.Lock()
_model = None


def get_model():
    global _model
    if _model is None:
        from qwen_tts import Qwen3TTSModel
        # fp32: fp16 on Turing yields nan (sampling) or degenerate loops (greedy).
        _model = Qwen3TTSModel.from_pretrained(
            MODEL, device_map=DEVICE, dtype=torch.float32,
            attn_implementation="sdpa")
    return _model


@app.on_event("startup")
def _preload():
    get_model()


class Req(BaseModel):
    text: str
    speaker: str | None = None
    language: str = "Chinese"


@app.get("/health")
def health():
    return {"ok": True, "model": MODEL, "speaker": SPEAKER,
            "cuda": torch.cuda.is_available(),
            "loaded": _model is not None}


@app.post("/tts")
def tts(r: Req):
    import soundfile as sf
    with _lock:
        m = get_model()
        wavs, sr = m.generate_custom_voice(
            text=r.text, language=r.language, speaker=r.speaker or SPEAKER)
    audio = np.asarray(wavs[0], dtype=np.float32)
    buf = io.BytesIO()
    sf.write(buf, audio, int(sr), format="WAV", subtype="PCM_16")
    return Response(content=buf.getvalue(), media_type="audio/wav")