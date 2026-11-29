"""TTS seam: multi-engine neural male voice (`dumate-tts` / `dashscope` / `edge-tts`) with offline `piper` fallback.

Interface (keep stable for Go migration): `synth(text) -> (audio_bytes, sample_rate)`.
`audio_bytes` may be MP3 (`dumate`/`edge`) or WAV (`dashscope`/`piper`); the browser
decodes either natively via `AudioContext.decodeAudioData`.

Default voice persona: mature, natural Chinese male butler voice across all engines:
- `dumate` / `openai` (`/v1/audio/speech`): `度言浩` (`4156` / `echo`, 0-credit fast MP3)
- `dashscope` (`qwen3-tts-flash`): `Ethan` (natural warm male voice)
- `edge` (`edge-tts`, free online): `zh-CN-YunyangNeural` (professional male voice)
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import threading
import urllib.request
import wave


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Tts:
    def __init__(self, voice_path: str):
        self._voice_path = voice_path
        self._voice = None
        self._lock = threading.Lock()
        self._engine = os.environ.get("ATLAS_TTS_ENGINE", "dashscope").lower()
        self._edge_voice = os.environ.get("ATLAS_TTS_VOICE", "zh-CN-YunyangNeural")
        self._qwen3_url = os.environ.get("ATLAS_QWEN3_TTS_URL", "http://127.0.0.1:8121")

    def _piper(self):
        if self._voice is None:
            from piper import PiperVoice
            self._voice = PiperVoice.load(self._voice_path, config_path=self._voice_path + ".json")
        return self._voice

    @property
    def sample_rate(self) -> int:
        with self._lock:
            return self._piper().config.sample_rate

    def _edge(self, text: str) -> bytes:
        import edge_tts

        async def run() -> bytes:
            comm = edge_tts.Communicate(text, self._edge_voice)
            buf = bytearray()
            async for ch in comm.stream():
                if ch["type"] == "audio":
                    buf.extend(ch["data"])
            return bytes(buf)

        return asyncio.run(run())

    def _piper_wav(self, text: str) -> tuple[bytes, int]:
        with self._lock:
            voice = self._piper()
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                voice.synthesize_wav(text, wf)
            return buf.getvalue(), voice.config.sample_rate

    def _qwen3(self, text: str) -> bytes:
        req = urllib.request.Request(
            self._qwen3_url + "/tts",
            data=json.dumps({"text": text, "language": "Chinese"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with _no_proxy_opener().open(req, timeout=90) as r:
            return r.read()

    def _dumate_key(self) -> str:
        return (
            os.environ.get("ATLAS_DUMATE_API_KEY", "").strip()
            or os.environ.get("ATLAS_TTS_API_KEY", "").strip()
        )

    def _dumate(self, text: str) -> bytes:
        """OpenAI-compatible `/v1/audio/speech` TTS (`dumate-tts` 0-credit male voice `度言浩`)."""
        url = (
            os.environ.get("ATLAS_DUMATE_TTS_URL", "").strip()
            or os.environ.get("ATLAS_TTS_BASE_URL", "").strip()
            or "http://127.0.0.1:8686/v1/audio/speech"
        )
        if url.endswith("/v1"):
            url = url + "/audio/speech"
        key = self._dumate_key()
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        body = {
            "model": os.environ.get("ATLAS_DUMATE_TTS_MODEL", "dumate-tts"),
            "input": text,
            "voice": os.environ.get("ATLAS_DUMATE_TTS_VOICE", "度言浩"),
            "response_format": os.environ.get("ATLAS_DUMATE_TTS_FORMAT", "mp3"),
            "speed": float(os.environ.get("ATLAS_TTS_SPEED", "1.05")),
        }
        req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
        timeout = float(os.environ.get("ATLAS_DUMATE_TTS_TIMEOUT", "4.5"))
        with _no_proxy_opener().open(req, timeout=timeout) as r:
            data = r.read()
        if not data:
            raise RuntimeError("dumate tts returned empty audio")
        return data

    def _dashscope_key(self) -> str:
        k = os.environ.get("DASHSCOPE_API_KEY", "").strip()
        if k:
            return k
        stash = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "tmp",
            "dashscope-key.txt",
        )
        if os.path.exists(stash):
            with open(stash, "r", encoding="ascii") as fh:
                return fh.read().strip()
        return ""

    def _dashscope(self, text: str) -> bytes:
        """Cloud neural TTS (DashScope `qwen3-tts-flash`, default male voice `Ethan`)."""
        key = self._dashscope_key()
        if not key:
            raise RuntimeError("no DASHSCOPE_API_KEY")
        url = os.environ.get(
            "ATLAS_DASHSCOPE_TTS_URL",
            "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        )
        body = {
            "model": os.environ.get("ATLAS_DASHSCOPE_TTS_MODEL", "qwen3-tts-flash"),
            "input": {
                "text": text,
                "voice": os.environ.get("ATLAS_DASHSCOPE_VOICE", "Ethan"),
                "language_type": "Chinese",
            },
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            method="POST",
        )
        opener = _no_proxy_opener()
        with opener.open(req, timeout=30) as r:
            j = json.load(r)
        audio = (j.get("output") or {}).get("audio") or {}
        if audio.get("data"):
            return base64.b64decode(audio["data"])
        if audio.get("url"):
            with opener.open(audio["url"], timeout=30) as ar:
                return ar.read()
        raise RuntimeError(f"dashscope tts no audio: {j}")

    @property
    def engine(self) -> str:
        return self._engine

    def stream_dashscope(self, text: str):
        """Yield raw PCM16 chunks via DashScope SSE (streaming, low latency)."""
        key = self._dashscope_key()
        if not key:
            raise RuntimeError("no DASHSCOPE_API_KEY")
        url = os.environ.get(
            "ATLAS_DASHSCOPE_TTS_URL",
            "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        )
        body = {
            "model": os.environ.get("ATLAS_DASHSCOPE_TTS_MODEL", "qwen3-tts-flash"),
            "input": {
                "text": text,
                "voice": os.environ.get("ATLAS_DASHSCOPE_VOICE", "Ethan"),
                "language_type": "Chinese",
            },
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "X-DashScope-SSE": "enable",
            },
            method="POST",
        )
        with _no_proxy_opener().open(req, timeout=90) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                try:
                    j = json.loads(line[5:].strip())
                except Exception:
                    continue
                audio = (j.get("output") or {}).get("audio") or {}
                d = audio.get("data")
                if d:
                    yield base64.b64decode(d)

    def synth(self, text: str) -> tuple[bytes, int]:
        text = (text or "").strip()
        if not text:
            return b"", 24000
        if self._engine in ("dumate", "openai"):
            try:
                data = self._dumate(text)
                if data:
                    return data, 24000
            except Exception:
                pass
            # Seamless fallback to DashScope male voice if configured
            try:
                data = self._dashscope(text)
                if data:
                    return data, 24000
            except Exception:
                pass
        if self._engine == "dashscope":
            try:
                data = self._dashscope(text)
                if data:
                    return data, 24000
            except Exception:
                pass
        if self._engine == "qwen3":
            try:
                data = self._qwen3(text)
                if data:
                    return data, 24000
            except Exception:
                pass
        if self._engine != "piper":
            try:
                data = self._edge(text)
                if data:
                    return data, 24000
            except Exception:
                pass
        return self._piper_wav(text)

    # Back-compat alias used by service.py
    def synth_wav(self, text: str) -> tuple[bytes, int]:
        return self.synth(text)
