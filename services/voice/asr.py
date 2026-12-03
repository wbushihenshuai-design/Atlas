"""Offline ASR seam: faster-whisper (local model dir), CPU int8.

Interface contract (keep stable for the Go migration):
    transcribe_pcm16(pcm: bytes, sample_rate: int, language: str) -> str
The Go port can back this with a whisper.cpp / ONNX sidecar; callers only see
PCM16 in -> final transcript out. No partial transcript is persisted (contract:
final transcript only lands in a run).

Cloud option: dashscope_transcribe() uses Bailian qwen3-asr-flash (base64 WAV),
matching the exe's cloud ASR; local whisper remains the offline fallback.
"""
from __future__ import annotations

import os
import re
import threading

import numpy as np

# Imperative phrases Whisper parrots back from its own initial_prompt on ambient noise / echo tails.
_PROMPT_LEAK_PHRASES = (
    "请用简体中文转写",
    "以下是简体中文的普通话对话",
    "以下是简体中文普通话唤醒对话",
)


def _norm_text(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", text or "", flags=re.UNICODE).lower()


def _read_key() -> str:
    import os
    k = os.environ.get("DASHSCOPE_API_KEY", "").strip()
    if k:
        return k
    here = os.path.dirname(os.path.abspath(__file__))
    stash = os.path.join(os.path.dirname(os.path.dirname(here)), "tmp", "dashscope-key.txt")
    if os.path.exists(stash):
        with open(stash, "r", encoding="ascii") as fh:
            return fh.read().strip()
    return ""


def _wav_bytes(pcm: bytes, sr: int) -> bytes:
    import io
    import wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm)
    return buf.getvalue()


def dashscope_transcribe(pcm: bytes, sample_rate: int = 16000) -> str:
    """Cloud ASR (Bailian qwen3-asr-flash). PCM16 in -> text out."""
    import base64
    import json
    import os
    import urllib.request
    key = _read_key()
    if not key:
        raise RuntimeError("no DASHSCOPE_API_KEY")
    uri = "data:audio/wav;base64," + base64.b64encode(_wav_bytes(pcm, sample_rate)).decode()
    url = os.environ.get("ATLAS_DASHSCOPE_ASR_URL",
                         "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation")
    body = {"model": os.environ.get("ATLAS_DASHSCOPE_ASR_MODEL", "qwen3-asr-flash"),
            "input": {"messages": [{"role": "user", "content": [{"audio": uri}]}]},
            "parameters": {"asr_options": {"language": "zh", "enable_itn": True}}}
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers={"Authorization": f"Bearer {key}",
                                          "Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        j = json.load(r)
    out = j.get("output") or {}
    ch = (out.get("choices") or [{}])[0]
    content = (ch.get("message") or {}).get("content") or []
    if isinstance(content, list):
        return "".join(c.get("text", "") for c in content if isinstance(c, dict)).strip()
    return str(content).strip()


class Asr:
    def __init__(self, model_dir: str, cpu_threads: int = 4, compute_type: str = "int8"):
        self._model_dir = model_dir
        self._cpu_threads = cpu_threads
        self._compute_type = compute_type
        self._model = None
        self._lock = threading.Lock()  # faster-whisper model is not concurrency-safe

    def _ensure(self):
        if self._model is None:
            from faster_whisper import WhisperModel
            self._model = WhisperModel(
                self._model_dir, device="cpu",
                compute_type=self._compute_type, cpu_threads=self._cpu_threads)
        return self._model

    def transcribe_pcm16(self, pcm: bytes, sample_rate: int = 16000, language: str = "zh") -> str:
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        if sample_rate != 16000 and len(audio) > 1:
            n = int(len(audio) * 16000 / sample_rate)
            x = np.linspace(0, len(audio) - 1, n)
            audio = np.interp(x, np.arange(len(audio)), audio).astype(np.float32)
        if len(audio) < 1600:  # <0.1s: nothing meaningful to transcribe
            return ""
        with self._lock:
            model = self._ensure()
            # initial_prompt biases script & vocabulary (Simplified Chinese + product terms like
            # 贾维斯/云扬/晓晓). It must stay a NEUTRAL vocabulary list, never an imperative
            # sentence: Whisper parrots imperative prompts back as hallucinated transcripts on
            # noise/echo tails. ATLAS_ASR_INITIAL_PROMPT="" disables the hint.
            prompt = os.environ.get(
                "ATLAS_ASR_INITIAL_PROMPT",
                "简体中文普通话：贾维斯，Atlas，切换声音，云扬，晓晓，云希，打开记忆卡片。",
            )
            kwargs = {"language": language, "beam_size": 1, "vad_filter": False,
                      "condition_on_previous_text": False}
            if prompt:
                kwargs["initial_prompt"] = prompt
            segments, _info = model.transcribe(audio, **kwargs)
            parts: list[str] = []
            for s in segments:
                no_speech = getattr(s, "no_speech_prob", 0.0)
                if no_speech > 0.72 or (no_speech > 0.55 and getattr(s, "avg_logprob", 0.0) < -1.1):
                    continue
                parts.append(s.text)
            text = "".join(parts).strip()
            if not text:
                return ""
            norm = _norm_text(text)
            if any(phrase in norm for phrase in _PROMPT_LEAK_PHRASES):
                return ""
            norm_prompt = _norm_text(prompt)
            # Pure prompt parrot: only reject substantial echoes so short real commands that
            # happen to be vocabulary inside the bias prompt (e.g. "切换声音") still pass.
            if norm_prompt and len(norm) >= 8 and norm in norm_prompt:
                return ""
            return text