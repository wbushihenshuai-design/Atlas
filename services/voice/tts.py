"""TTS seam: multi-engine neural voices (`edge-tts` / `dashscope` / OpenAI-compatible) with offline `piper` fallback.

Interface (keep stable for Go migration): `synth(text) -> (audio_bytes, sample_rate)`.
`audio_bytes` may be MP3 (`dumate`/`edge`) or WAV (`dashscope`/`piper`); the browser
decodes either natively via `AudioContext.decodeAudioData`.

`VOICE_CATALOG` is the curated picker directory: `edge` is the free zero-key default
(`zh-CN-YunyangNeural` professional male butler), `dashscope` and `openai` are BYO-key.
The persisted setup selection (`data/setup.json` voice_id/voice_engine) wins over env,
so picker saves take effect immediately; `synthesize_preview` renders one-shot auditions.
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

PREVIEW_TEXT = "你好，我是 Atlas，很高兴为你服务。"

# Curated voice directory shown in the setup picker and HUD voice menu.
VOICE_CATALOG: dict[str, list[dict]] = {
    "edge": [
        {"id": "zh-CN-YunyangNeural", "name": "云扬", "style": "沉稳专业男声管家", "gender": "male", "default": True},
        {"id": "zh-CN-YunxiNeural", "name": "云希", "style": "阳光清朗青年男声", "gender": "male"},
        {"id": "zh-CN-YunjianNeural", "name": "云健", "style": "磁性播音男声", "gender": "male"},
        {"id": "zh-CN-XiaoxiaoNeural", "name": "晓晓", "style": "温暖自然女声", "gender": "female"},
        {"id": "zh-CN-XiaoyiNeural", "name": "晓伊", "style": "灵动知性女声", "gender": "female"},
        {"id": "zh-CN-liaoning-XiaobeiNeural", "name": "晓北", "style": "亲和轻松女声", "gender": "female"},
    ],
    "dashscope": [
        {"id": "Ethan", "name": "Ethan", "style": "温润男声", "gender": "male", "default": True},
        {"id": "Cherry", "name": "Cherry", "style": "清甜女声", "gender": "female"},
        {"id": "Serena", "name": "Serena", "style": "知性女声", "gender": "female"},
        {"id": "Chelsie", "name": "Chelsie", "style": "柔和女声", "gender": "female"},
    ],
    "openai": [
        {"id": "echo", "name": "Echo", "style": "沉稳男声", "gender": "male", "default": True},
        {"id": "alloy", "name": "Alloy", "style": "中性自然", "gender": "neutral"},
        {"id": "nova", "name": "Nova", "style": "明亮女声", "gender": "female"},
        {"id": "shimmer", "name": "Shimmer", "style": "柔和女声", "gender": "female"},
    ],
}
_ENGINE_LABELS = {"edge": "Edge 免费 · 零 Key", "dashscope": "通义百炼", "openai": "OpenAI 兼容"}
_ENV_VOICE_KEYS = {"edge": "ATLAS_TTS_VOICE", "dashscope": "ATLAS_DASHSCOPE_VOICE", "openai": "ATLAS_DUMATE_TTS_VOICE"}
_DEFAULT_VOICES = {"edge": "zh-CN-YunyangNeural", "dashscope": "Ethan", "openai": "echo"}


def catalog_entries() -> list[dict]:
    """Flat picker list: every entry carries its engine, label and free/paid hint."""
    out: list[dict] = []
    for engine, voices in VOICE_CATALOG.items():
        for voice in voices:
            out.append({"engine": engine, "engine_label": _ENGINE_LABELS[engine],
                        "free": engine == "edge", **voice})
    return out


def validate_voice(voice_id: str, engine: str | None = None) -> str:
    """Return the canonical engine for a catalog voice; reject anything off-catalog."""
    voice_id = (voice_id or "").strip()
    engine = (engine or "").strip().lower()
    if engine and engine not in VOICE_CATALOG:
        raise ValueError("未知音色引擎")
    engines = [engine] if engine else list(VOICE_CATALOG)
    for eng in engines:
        if any(v["id"] == voice_id for v in VOICE_CATALOG[eng]):
            return eng
    raise ValueError("音色不在精选目录内")


def resolve_voice_request(query: str = "", voice_id: str = "", engine: str = "", gender: str = "", current_voice_id: str = "") -> dict:
    """Resolve a natural-language voice request to a catalog entry: exact name > gender > deterministic cycle."""
    q = (query or "").strip()
    vid = (voice_id or "").strip()
    eng = (engine or "").strip().lower()
    engines = [eng] if eng in VOICE_CATALOG else list(VOICE_CATALOG)

    def chosen(e: str, v: dict) -> dict:
        return {"engine": e, "id": v["id"], "name": v["name"], "style": v["style"], "gender": v.get("gender", "neutral")}

    def pick_different(pool: list[tuple[str, dict]]) -> dict:
        ids = [v["id"] for _, v in pool]
        idx = (ids.index(current_voice_id) + 1) % len(pool) if current_voice_id in ids else 0
        return chosen(*pool[idx])

    # 1. Exact id / Chinese-name match wins ("晓晓", "云希", "zh-CN-XiaoxiaoNeural", "Nova").
    for needle in (vid, q):
        low = needle.lower()
        if not low:
            continue
        for e in engines:
            for v in VOICE_CATALOG[e]:
                if v["id"].lower() == low or v["name"].lower() == low:
                    return chosen(e, v)

    # 2. Gender request: free edge first (or the specified engine), cycling deterministically.
    g = (gender or "").strip().lower()
    if g not in ("female", "male"):
        g = "female" if any(h in q for h in ("女声", "女生", "女的", "小姐姐")) else (
            "male" if any(h in q for h in ("男声", "男生", "男的", "小哥哥")) else "")
    if g:
        pool = [(e, v) for e in ([eng] if eng in VOICE_CATALOG else ["edge"])
                for v in VOICE_CATALOG[e] if v.get("gender") == g]
        if pool:
            return pick_different(pool)

    # 3. Generic switch: cycle the current engine's catalog (default free edge), never a no-op.
    cur_engine = next((e for e, vs in VOICE_CATALOG.items()
                       if any(v["id"] == current_voice_id for v in vs)), "edge")
    cycle_engine = eng if eng in VOICE_CATALOG else cur_engine
    return pick_different([(cycle_engine, v) for v in VOICE_CATALOG[cycle_engine]])


def saved_selection() -> dict:
    """Effective voice: persisted setup choice > explicit env engine > free edge default."""
    try:
        from services.hud import setup_store

        state = setup_store.read()
    except Exception:
        state = {}
    voice_id = str(state.get("voice_id") or "").strip()
    if voice_id:
        try:
            engine = validate_voice(voice_id, str(state.get("voice_engine") or "").strip() or None)
            return {"engine": engine, "voice_id": voice_id}
        except ValueError:
            pass
    env_engine = os.environ.get("ATLAS_TTS_ENGINE", "").strip().lower()
    if env_engine in VOICE_CATALOG:
        env_voice = os.environ.get(_ENV_VOICE_KEYS[env_engine], "").strip()
        voice_id = env_voice if any(v["id"] == env_voice for v in VOICE_CATALOG[env_engine]) else _DEFAULT_VOICES[env_engine]
        return {"engine": env_engine, "voice_id": voice_id}
    if env_engine:  # legacy private engines (dumate / qwen3 / piper) keep their own voice config
        return {"engine": env_engine, "voice_id": ""}
    return {"engine": "edge", "voice_id": _DEFAULT_VOICES["edge"]}


OOBE_SPOKEN_LINES: tuple[str, ...] = (
    "你好，我是 Atlas。读三句话让我记住你的声音，以后开口就能唤醒我。",
    "记住你的声音了，主人。",
    "大脑已就绪，随时吩咐。",
)
_PREVIEW_CACHE: dict[tuple[str, str, str], tuple[bytes, str]] = {}
_PREVIEW_LOCK = threading.Lock()
_PREWARM_STARTED = False


def synthesize_preview(voice_id: str, engine: str | None, text: str | None = None) -> tuple[bytes, str]:
    """One-shot audition for the picker (with bounded RAM cache for instant OOBE greetings)."""
    engine = validate_voice(voice_id, engine)
    text = (text or "").strip()[:80] or PREVIEW_TEXT
    cache_key = (engine, voice_id, text)
    with _PREVIEW_LOCK:
        hit = _PREVIEW_CACHE.get(cache_key)
    if hit is not None:
        return hit
    tts = Tts("", selection={"engine": engine, "voice_id": voice_id})
    if engine == "edge":
        out = (tts._edge(text), "audio/mpeg")
    elif engine == "dashscope":
        out = (tts._dashscope(text), "audio/wav")
    else:
        out = (tts._dumate(text), "audio/mpeg")
    if out[0]:
        with _PREVIEW_LOCK:
            if len(_PREVIEW_CACHE) >= 32:
                _PREVIEW_CACHE.pop(next(iter(_PREVIEW_CACHE)))
            _PREVIEW_CACHE[cache_key] = out
    return out


def prewarm_oobe_audio() -> None:
    """Background-cache default butler OOBE greetings so Step 0 plays in <10ms with zero wait."""
    global _PREWARM_STARTED
    if _PREWARM_STARTED or os.environ.get("PYTEST_CURRENT_TEST"):
        return
    _PREWARM_STARTED = True

    def _worker() -> None:
        try:
            sel = saved_selection()
            eng = sel["engine"] if sel["engine"] in VOICE_CATALOG else "edge"
            vid = sel["voice_id"] or _DEFAULT_VOICES[eng]
            for line in OOBE_SPOKEN_LINES:
                try:
                    synthesize_preview(vid, eng, line)
                except Exception:
                    break
        except Exception:
            pass

    threading.Thread(target=_worker, name="atlas-oobe-tts-prewarm", daemon=True).start()


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Tts:
    def __init__(self, voice_path: str, selection: dict | None = None):
        self._voice_path = voice_path
        self._voice = None
        self._lock = threading.Lock()
        self._qwen3_url = os.environ.get("ATLAS_QWEN3_TTS_URL", "http://127.0.0.1:8121")
        self.apply_selection(selection or saved_selection())

    def apply_selection(self, selection: dict) -> None:
        """Hot-swap the runtime voice (picker save) without rebuilding the engine."""
        engine = str(selection.get("engine") or "edge").lower()
        voice_id = str(selection.get("voice_id") or "")
        self._engine = engine
        self._edge_voice = voice_id if engine == "edge" and voice_id else os.environ.get("ATLAS_TTS_VOICE", "zh-CN-YunyangNeural")
        self._dashscope_voice = voice_id if engine == "dashscope" and voice_id else os.environ.get("ATLAS_DASHSCOPE_VOICE", "Ethan")
        self._openai_voice = voice_id if engine == "openai" and voice_id else os.environ.get("ATLAS_DUMATE_TTS_VOICE", "度言浩")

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
            "voice": self._openai_voice,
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
                "voice": self._dashscope_voice,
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
                "voice": self._dashscope_voice,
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
