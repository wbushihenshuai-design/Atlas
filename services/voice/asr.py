"""Offline ASR seam: SenseVoiceSmall (sherpa-onnx int8 ONNX) default, faster-whisper legacy.

Interface contract (keep stable for the Go migration):
    transcribe_pcm16(pcm: bytes, sample_rate: int, language: str) -> str
The Go port can back this with a whisper.cpp / ONNX sidecar; callers only see
PCM16 in -> final transcript out. No partial transcript is persisted (contract:
final transcript only lands in a run).

Default local engine: Alibaba's open-source SenseVoiceSmall via sherpa-onnx
(``models/sense-voice-small/model.int8.onnx``, downloaded by
``scripts/download_sensevoice.py``). ``default_local_asr()`` picks the engine;
``ATLAS_ASR_ENGINE=whisper`` explicitly opts back into legacy faster-whisper.

Cloud option: dashscope_transcribe() uses Bailian qwen3-asr-flash (base64 WAV),
matching the exe's cloud ASR; the local engine remains the offline fallback.
"""
from __future__ import annotations

import os
import re
import threading
from pathlib import Path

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
    try:
        from services.hud import setup_store
        saved_k = str(setup_store.read().get("dashscope_api_key") or "").strip()
        if saved_k:
            return saved_k
    except Exception:
        pass
    here = os.path.dirname(os.path.abspath(__file__))
    stash = os.path.join(os.path.dirname(os.path.dirname(here)), "tmp", "dashscope-key.txt")
    if os.path.exists(stash):
        with open(stash, "r", encoding="ascii") as fh:
            return fh.read().strip()
    return ""


def effective_asr_engine() -> str:
    """Return active ASR engine ('dashscope' | 'sensevoice' | 'whisper'), honoring UI setup.json override."""
    try:
        from services.hud import setup_store
        saved = str(setup_store.read().get("asr_engine") or "").strip().lower()
        if saved in ("dashscope", "sensevoice", "whisper"):
            return saved
    except Exception:
        pass
    return os.environ.get("ATLAS_ASR_ENGINE", "dashscope").strip().lower()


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
        # Remove DC bias & gently normalize quiet browser WebRTC mic streams so int8 ONNX keeps full SNR.
        audio = (audio - float(np.mean(audio))).astype(np.float32)
        peak = float(np.max(np.abs(audio)))
        if 0.012 <= peak < 0.38:
            audio = np.clip(audio * min(0.75 / peak, 8.0), -1.0, 1.0).astype(np.float32)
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


# SenseVoiceSmall prepends metadata tokens like <|zh|><|NEUTRAL|><|Speech|><|withitn|>.
_SENSEVOICE_TAG_RE = re.compile(r"<\|[^<>|]*\|>")


class SenseVoiceAsr:
    """Alibaba open-source SenseVoiceSmall via sherpa-onnx (int8 ONNX, CPU).

    Same PCM16-in / text-out contract as the legacy ``Asr``; lazy model load,
    thread-safe decode, auto language detection + ITN built into the model.
    """

    def __init__(self, model_dir: str, num_threads: int | None = None):
        self._model_dir = str(model_dir)
        self._num_threads = num_threads
        self._model = None
        self._lock = threading.Lock()  # sherpa-onnx recognizer is not concurrency-safe

    def _ensure(self):
        if self._model is None:
            import sherpa_onnx

            d = Path(self._model_dir)
            model = d / "model.int8.onnx"
            if not model.is_file():
                model = d / "model.onnx"
            if not model.is_file():
                raise FileNotFoundError(
                    f"SenseVoiceSmall 模型缺失: {d}（运行 `python3 scripts/download_sensevoice.py` 下载）"
                )
            tokens = d / "tokens.txt"
            threads = self._num_threads or int(os.environ.get("ATLAS_ASR_THREADS", "4"))
            sv_lang = os.environ.get("ATLAS_SENSEVOICE_LANG", "auto").strip() or "auto"
            self._model = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(model), tokens=str(tokens), language=sv_lang, use_itn=True,
                num_threads=threads, provider="cpu", debug=False,
            )
        return self._model

    def transcribe_pcm16(self, pcm: bytes, sample_rate: int = 16000, language: str = "zh") -> str:
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        if sample_rate != 16000 and len(audio) > 1:
            n = int(len(audio) * 16000 / sample_rate)
            x = np.linspace(0, len(audio) - 1, n)
            audio = np.interp(x, np.arange(len(audio)), audio).astype(np.float32)
        if len(audio) < 1600:  # <0.1s: nothing meaningful to transcribe
            return ""
        audio = (audio - float(np.mean(audio))).astype(np.float32)
        peak = float(np.max(np.abs(audio)))
        if 0.012 <= peak < 0.38:
            audio = np.clip(audio * min(0.75 / peak, 8.0), -1.0, 1.0).astype(np.float32)
        with self._lock:
            rec = self._ensure()
            stream = rec.create_stream()
            stream.accept_waveform(16000, audio)
            rec.decode_stream(stream)
            text = stream.result.text
        # `language` stays in the signature for contract parity; SenseVoice detects
        # zh/en/ja/ko/yue itself (language="auto" at load time).
        return _SENSEVOICE_TAG_RE.sub("", text or "").strip()


_SENSEVOICE_HINT_SHOWN = False


def _hint_sensevoice_once() -> None:
    global _SENSEVOICE_HINT_SHOWN
    if not _SENSEVOICE_HINT_SHOWN:
        _SENSEVOICE_HINT_SHOWN = True
        print("[atlas-asr] SenseVoiceSmall 尚未下载：运行 `python3 scripts/download_sensevoice.py` "
              "获取阿里开源 SenseVoiceSmall（sherpa-onnx int8 ONNX，默认离线 ASR）。")


def default_local_asr(repo_root: Path | str | None = None) -> SenseVoiceAsr | Asr:
    """Pick the default local offline ASR engine.

    SenseVoiceSmall wins unless ``ATLAS_ASR_ENGINE=whisper`` explicitly requests
    the legacy faster-whisper, or the SenseVoice dir is missing while a
    faster-whisper-small dir exists (one-time hint to run the downloader).
    """
    root = Path(repo_root).expanduser().resolve() if repo_root is not None else Path(__file__).resolve().parents[2]
    engine = os.environ.get("ATLAS_ASR_ENGINE", "auto").strip().lower()
    sv_env = os.environ.get("ATLAS_SENSEVOICE_DIR", "").strip()
    sv_dir = Path(sv_env).expanduser() if sv_env else root / "models" / "sense-voice-small"
    whisper_dir = root / "models" / "faster-whisper-small"
    if engine == "whisper":
        return Asr(str(whisper_dir))
    if sv_dir.is_dir():
        return SenseVoiceAsr(str(sv_dir))
    if whisper_dir.is_dir():
        _hint_sensevoice_once()
        return Asr(str(whisper_dir))
    _hint_sensevoice_once()
    return SenseVoiceAsr(str(sv_dir))