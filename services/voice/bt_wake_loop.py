#!/usr/bin/env python3
"""Jarvis Bluetooth wake-word & 10s follow-up voice loop (production-managed).

Upgrades the former ad-hoc `/tmp/vm202-bt-listen.py` into a repository-owned,
systemd-manageable daemon with three key improvements:

1. Zero-cost offline sleep-mode wake filtering (`ATLAS_BT_WAKE_ASR=local` default):
   In IDLE (sleep) state, ambient speech is transcribed locally via CPU int8
   `faster-whisper-small` (`models/faster-whisper-small`) — zero cloud API quota
   spent and zero room audio uploaded while asleep. Cloud Bailian ASR is only
   used *after* a verified wake hit (or during the 10s active follow-up window).
2. Homophone + position-aware wake matching (adapted from GDDXX-Jarvis GPL-3.0):
   Covers 35+ Chinese/English homophones ("贾维斯/佳维斯/加维斯/小贾/jarvis..."
   plus first-class "Atlas/阿特拉斯/亚特拉斯") and fuzzy CJK regex, while rejecting
   mid-sentence mentions (e.g. TV chatter) unless preceded only by a short greeting
   ("嘿/嗨/你好/hey/hi").
3. Live HUD synchronization (`run/bt-wake-state.json` + `run/bt-wake-muted`):
   Publishes non-sensitive state transitions for `/ws/hud` and honors pause/mute
   toggles from the HUD (`M` key / 暂停聆听 button).
"""
from __future__ import annotations

import array
import asyncio
import base64
import json
import os
import re
import select
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

CARD = os.environ.get("ATLAS_BT_CARD", "bluez_card.38_FB_A0_86_43_0C")
SRC = os.environ.get("ATLAS_BT_SOURCE", f"{CARD.replace('bluez_card.', 'bluez_source.')}.handsfree_head_unit")
A2DP_SINK = os.environ.get("ATLAS_BT_A2DP_SINK", f"{CARD.replace('bluez_card.', 'bluez_sink.')}.a2dp_sink")
HFP_SINK = os.environ.get("ATLAS_BT_HFP_SINK", f"{CARD.replace('bluez_card.', 'bluez_sink.')}.handsfree_head_unit")
WS_URL = os.environ.get("ATLAS_BT_VOICE_WS", "ws://127.0.0.1:8109/ws/voice-media")
RT = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid() if hasattr(os, 'getuid') else 1000}")

RUN_DIR = Path(os.environ.get("ATLAS_BT_RUN_DIR", str(REPO_ROOT / "run")))
STATE_FILE = RUN_DIR / "bt-wake-state.json"
MUTE_FLAG = RUN_DIR / "bt-wake-muted"
REPLY_FILE = RUN_DIR / "bt-last-reply.txt"
REPLY_AUDIO_FILE = RUN_DIR / "bt-listen-reply.mp3"

RATE = 16000
CHUNK = 3200
SPEECH_PEAK = int(os.environ.get("ATLAS_BT_SPEECH_PEAK", "700"))
MIN_SPEECH = float(os.environ.get("ATLAS_BT_MIN_SPEECH", "0.35"))
MAX_UTTERANCE = float(os.environ.get("ATLAS_BT_MAX_UTTERANCE", "15.0"))
SILENCE_TO_CUT = float(os.environ.get("ATLAS_BT_SILENCE_CUT", "0.5"))
PLAY_QUALITY = os.environ.get("ATLAS_BT_PLAY_QUALITY", "hq").lower()
FOLLOWUP_SEC = float(os.environ.get("ATLAS_BT_FOLLOWUP_SEC", "10"))
WAKE_ASR_MODE = os.environ.get("ATLAS_BT_WAKE_ASR", "local").lower()  # local | dashscope
REFINE_COMMAND_CLOUD = os.environ.get("ATLAS_BT_REFINE_WAKE_CMD", "1") == "1"
WHISPER_DIR = Path(os.environ.get("ATLAS_WHISPER_MODEL_DIR", str(REPO_ROOT / "models" / "faster-whisper-small")))

STRONG_WAKE_TOKENS: tuple[str, ...] = (
    "jarvis", "javis", "jarviss", "jarves", "jarvice", "jarvas", "jervis",
    "贾维斯", "加维斯", "扎维斯", "嘉维斯", "假维斯", "佳维斯", "家维斯", "杰维斯", "贾维思",
    "贾威斯", "贾伟斯", "贾伟思", "杰维思", "贾维丝", "贾维司", "佳伟斯", "家伟斯", "扎维丝",
    "扎维思", "扎维司", "炸维斯", "查维斯", "贾维士", "加微斯", "佳微斯", "嘉微斯", "贾薇斯",
    "賈維斯", "贾维诗", "贾维史", "甲维斯", "假威斯", "加威斯", "贾韦斯", "加维思", "佳维思",
    "小贾", "小佳", "小嘉",
    "atlas", "阿特拉斯", "亚特拉斯",
)
GREET_PREFIXES: tuple[str, ...] = (
    "hi", "hey", "hello", "嗨", "嘿", "hai", "海", "害", "还", "喂", "哎", "你好", "请问",
)
_PUNCT_RE = re.compile(r"[\s\"'`~!@#$%^&*()_+\-=\[\]{};:,.<>/?\\|，。！？、；：“”‘’（）【】《》…—]")
_FUZZY_ZH_WAKE_RE = re.compile(r"[贾加扎嘉假家杰佳甲][维威薇微伟韦为卫唯][斯思丝司士诗史死]")


def _compact(text: str) -> str:
    return _PUNCT_RE.sub("", (text or "").lower())


def split_wake(text: str, extra_words: tuple[str, ...] = ()) -> tuple[bool, str]:
    """Return `(woke, command)` with homophone tolerance and opening-position guard.

    Rejects mid-sentence mentions like '刚才电视里提到贾维斯' so background media
    does not accidentally trigger a cloud turn.
    """
    raw = (text or "").strip()
    if not raw:
        return False, ""
    low = raw.lower()
    tokens = tuple(dict.fromkeys((*extra_words, *STRONG_WAKE_TOKENS)))
    best: tuple[int, int] | None = None
    for tok in tokens:
        t_low = tok.lower().strip()
        if not t_low:
            continue
        idx = low.find(t_low)
        if idx >= 0 and (best is None or idx < best[0]):
            best = (idx, idx + len(t_low))
    if best is None:
        m = _FUZZY_ZH_WAKE_RE.search(low[:14])
        if not m:
            return False, raw
        best = (m.start(), m.end())

    head = _compact(low[: best[0]])
    is_latin = low[best[0]:best[1]].isascii()
    if head and not any(head == _compact(p) for p in GREET_PREFIXES):
        if len(head) > (4 if is_latin else 2):
            return False, raw

    cmd = re.sub(r"^[\s,，。.!！?？、:：~～]+", "", raw[best[1]:]).strip()
    return True, cmd


def _custom_wake_words() -> tuple[str, ...]:
    raw = os.environ.get("ATLAS_BT_WAKE_WORDS", "")
    if not raw.strip():
        return ()
    return tuple(w.strip() for w in raw.split(",") if w.strip())


def write_state_snapshot(
    *,
    loop_state: str,
    muted: bool,
    peak: float = 0.0,
    heard: str = "",
    woke: bool = False,
    reply: str = "",
) -> None:
    """Atomically publish non-sensitive status for HUD `/ws/hud` projection."""
    try:
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "state": "muted" if muted else loop_state,
            "muted": muted,
            "mic": round(min(1.0, peak / 12000.0), 3),
            "wake": 1.0 if woke else (0.35 if heard else 0.0),
            "heard": heard[:120],
            "woke": woke,
            "reply": reply[:240],
            "wake_asr": WAKE_ASR_MODE,
            "updated_at": round(time.time(), 3),
        }
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATE_FILE)
    except Exception:
        pass


def is_muted() -> bool:
    return MUTE_FLAG.exists()


class WakeTranscriber:
    """Sleep-state transcriber: offline faster-whisper first; zero cloud spend when idle."""

    def __init__(
        self,
        mode: str = WAKE_ASR_MODE,
        whisper_dir: Path = WHISPER_DIR,
        local_fn: Callable[[bytes, int], str] | None = None,
        cloud_fn: Callable[[bytes, int], str] | None = None,
    ) -> None:
        self.mode = mode
        self.whisper_dir = whisper_dir
        self._local_asr = None
        self._local_fn = local_fn
        self._cloud_fn = cloud_fn

    def _transcribe_local(self, pcm: bytes, sample_rate: int) -> str:
        if self._local_fn is not None:
            return self._local_fn(pcm, sample_rate)
        if self._local_asr is None:
            from services.voice.asr import Asr
            self._local_asr = Asr(str(self.whisper_dir))
        return self._local_asr.transcribe_pcm16(pcm, sample_rate, language="zh")

    def _transcribe_cloud(self, pcm: bytes, sample_rate: int) -> str:
        if self._cloud_fn is not None:
            return self._cloud_fn(pcm, sample_rate)
        from services.voice.asr import dashscope_transcribe
        return dashscope_transcribe(pcm, sample_rate)

    def transcribe_for_wake(self, pcm: bytes, sample_rate: int = RATE) -> str:
        if self.mode == "dashscope":
            return self._transcribe_cloud(pcm, sample_rate)
        return self._transcribe_local(pcm, sample_rate)

    def refine_after_wake(self, pcm: bytes, local_cmd: str, sample_rate: int = RATE) -> str:
        """Optionally refine post-wake command via cloud ASR only AFTER wake is confirmed."""
        if not local_cmd or not REFINE_COMMAND_CLOUD or self.mode == "dashscope":
            return local_cmd
        try:
            refined = self._transcribe_cloud(pcm, sample_rate)
            woke, cmd = split_wake(refined, _custom_wake_words())
            if woke and cmd:
                return cmd
            if refined.strip():
                return refined.strip()
        except Exception:
            pass
        return local_cmd


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def ve(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    env = {**os.environ, "XDG_RUNTIME_DIR": RT}
    return subprocess.run(cmd, env=env, capture_output=True, text=True, **kw)


def active_profile() -> str:
    out = ve(["pactl", "list", "cards"]).stdout
    for line in out.splitlines():
        if "Active Profile:" in line:
            return line.split(":", 1)[1].strip()
    return "?"


def wait_profile(target: str, timeout: float = 4.0) -> float:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if active_profile() == target:
            return (time.time() - t0) * 1000
        time.sleep(0.05)
    return (time.time() - t0) * 1000


def switch_profile(target: str) -> float:
    ve(["pactl", "set-card-profile", CARD, target])
    return wait_profile(target)


def sink_state(name: str) -> str:
    out = ve(["pactl", "list", "sinks"]).stdout
    current = ""
    for line in out.splitlines():
        stripped = line.strip()
        if stripped.startswith("Name:"):
            current = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("State:") and current == name:
            return stripped.split(":", 1)[1].strip()
    return "?"


def wait_sink_idle(name: str, timeout: float = 6.0) -> float:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if sink_state(name) == "IDLE":
            return (time.time() - t0) * 1000
        time.sleep(0.1)
    return (time.time() - t0) * 1000


def open_mic() -> subprocess.Popen:
    return subprocess.Popen(
        [
            "parecord", "--raw", "--device=" + SRC, "--channels=1",
            "--format=s16le", "--rate=" + str(RATE),
            "--file-format=raw", "--latency-msec=40", "/dev/stdout",
        ],
        env={**os.environ, "XDG_RUNTIME_DIR": RT},
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )


def close_mic(mic: subprocess.Popen | None) -> None:
    if mic is None:
        return
    try:
        mic.terminate()
        mic.wait(timeout=3)
    except Exception:
        try:
            mic.kill()
        except Exception:
            pass


def peak_of(chunk: bytes) -> int:
    if len(chunk) < 2:
        return 0
    samples = array.array("h")
    samples.frombytes(chunk[: len(chunk) - (len(chunk) % 2)])
    return max((abs(s) for s in samples), default=0)


async def run_turn(text: str | None, pcm: bytes | None) -> tuple[str, str, bytes, float]:
    import websockets

    stt, reply, audio = "", "", b""
    t_start = time.time()
    async with websockets.connect(WS_URL, open_timeout=10, ping_interval=None) as sock:
        await asyncio.wait_for(sock.recv(), timeout=15)
        if text is not None:
            await sock.send(json.dumps({"type": "utterance_turn", "text": text}, ensure_ascii=False))
        else:
            await sock.send(json.dumps({
                "type": "utterance_turn",
                "audio_b64": base64.b64encode(pcm or b"").decode(),
                "sample_rate": RATE,
            }))
        t_sent = time.time()
        deadline = asyncio.get_event_loop().time() + 180
        while asyncio.get_event_loop().time() < deadline:
            try:
                raw = await asyncio.wait_for(sock.recv(), timeout=180)
            except (asyncio.TimeoutError, websockets.exceptions.ConnectionClosed):
                break
            msg = json.loads(raw)
            kind = msg.get("type")
            if kind == "stt":
                stt = msg.get("text") or ""
            elif kind == "reply":
                reply = msg.get("text") or ""
                log(f"  reply after {(time.time() - t_sent) * 1000:.0f}ms: {reply!r}")
            elif kind == "error":
                log("  voice error: " + json.dumps(msg, ensure_ascii=False)[:200])
            elif kind == "audio":
                b64 = msg.get("data_b64") or msg.get("audio_b64") or ""
                try:
                    audio = base64.b64decode(b64)
                except Exception:
                    audio = b""
                log(f"  audio after {(time.time() - t_sent) * 1000:.0f}ms: {len(audio)} bytes")
            elif kind == "turn_result":
                break
    return stt, reply, audio, (time.time() - t_start) * 1000


def play_reply(audio: bytes, mic: subprocess.Popen | None) -> subprocess.Popen | None:
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    REPLY_AUDIO_FILE.write_bytes(audio)
    if PLAY_QUALITY == "hq":
        close_mic(mic)
        mic = None
        switch_profile("a2dp_sink")
        ve(["pactl", "set-default-sink", A2DP_SINK])
        ve(["pactl", "set-sink-mute", A2DP_SINK, "0"])
        ve(["pactl", "set-sink-volume", A2DP_SINK, "100%"])
        out = ve(["paplay", "--device=" + A2DP_SINK, str(REPLY_AUDIO_FILE)], timeout=180)
        idle_ms = wait_sink_idle(A2DP_SINK)
        log(f"  played on A2DP rc={out.returncode} | sink drained in {idle_ms:.0f}ms")
        time.sleep(0.35)
        switch_profile("handsfree_head_unit")
        ve(["pactl", "set-sink-mute", HFP_SINK, "0"])
        ve(["pactl", "set-sink-volume", HFP_SINK, "100%"])
        return open_mic()
    ve(["pactl", "set-sink-mute", HFP_SINK, "0"])
    ve(["pactl", "set-sink-volume", HFP_SINK, "100%"])
    out = ve(["paplay", "--device=" + HFP_SINK, str(REPLY_AUDIO_FILE)], timeout=180)
    log(f"  played on HFP rc={out.returncode}")
    return mic


def main() -> int:
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    transcriber = WakeTranscriber()
    extra_words = _custom_wake_words()
    if WAKE_ASR_MODE == "local" and WHISPER_DIR.exists():
        log(f"warming local wake ASR model: {WHISPER_DIR}")
        try:
            transcriber.transcribe_for_wake(b"\x00\x00" * 3200, RATE)
        except Exception as exc:
            log(f"WARN: local whisper warmup failed ({type(exc).__name__}: {exc})")

    switch_profile("handsfree_head_unit")
    ve(["pactl", "set-source-mute", SRC, "0"])
    ve(["pactl", "set-source-volume", SRC, "100%"])
    for sink in (HFP_SINK, A2DP_SINK):
        ve(["pactl", "set-sink-mute", sink, "0"])
        ve(["pactl", "set-sink-volume", sink, "100%"])

    mic = open_mic()
    state = "idle"
    followup_until = 0.0
    last_muted = is_muted()
    last_meter_ts = 0.0
    log(
        f"jarvis bt_wake_loop ready | wake_asr={WAKE_ASR_MODE} | followup={FOLLOWUP_SEC:.0f}s "
        f"| play={PLAY_QUALITY} | cut={SILENCE_TO_CUT}s"
    )
    write_state_snapshot(loop_state=state, muted=last_muted)

    speech = False
    warm = 0
    silence = 0.0
    utt = bytearray()
    try:
        while True:
            chunk = mic.stdout.read(CHUNK)  # type: ignore[union-attr]
            if not chunk:
                time.sleep(0.05)
                continue

            muted = is_muted()
            if muted != last_muted:
                last_muted = muted
                speech = False
                warm = 0
                silence = 0.0
                utt.clear()
                state = "idle"
                followup_until = 0.0
                log("暂停聆听开启" if muted else "恢复聆听")
                write_state_snapshot(loop_state=state, muted=muted)
            if muted:
                continue

            peak = peak_of(chunk)
            chunk_sec = len(chunk) / (RATE * 2)
            now = time.time()
            if now - last_meter_ts >= 0.4:
                last_meter_ts = now
                write_state_snapshot(loop_state=state, muted=False, peak=peak)

            if state == "active" and not speech and followup_until and now > followup_until:
                state = "idle"
                followup_until = 0.0
                log(f"{FOLLOWUP_SEC:.0f}s 无追问 -> 回到睡眠（本地离线唤醒待命）")
                write_state_snapshot(loop_state=state, muted=False)

            if not speech:
                if peak >= SPEECH_PEAK:
                    warm += 1
                    if warm >= 3:
                        speech = True
                        warm = 0
                        silence = 0.0
                        utt = bytearray(chunk)
                else:
                    warm = 0
                continue

            utt.extend(chunk)
            if peak < SPEECH_PEAK:
                silence += chunk_sec
            else:
                silence = 0.0
            dur = len(utt) / (RATE * 2)
            if silence < SILENCE_TO_CUT and dur < MAX_UTTERANCE:
                continue

            speech = False
            voiced = dur - silence
            pcm = bytes(utt)
            utt = bytearray()
            silence = 0.0
            if voiced < MIN_SPEECH:
                continue

            if state == "idle":
                try:
                    heard = transcriber.transcribe_for_wake(pcm, RATE)
                except Exception as exc:
                    log(f"  wake ASR error: {type(exc).__name__}: {str(exc)[:120]}")
                    continue
                woke, rest = split_wake(heard or "", extra_words)
                log(
                    f"[睡眠/{WAKE_ASR_MODE}] 听到: {heard!r} -> {'唤醒' if woke else '不唤醒'}"
                    + (f", 指令: {rest!r}" if rest else "")
                )
                write_state_snapshot(loop_state="thinking" if woke else "idle", muted=False, peak=peak, heard=heard, woke=woke)
                if not woke:
                    continue
                state = "active"
                followup_until = time.time() + FOLLOWUP_SEC
                if rest:
                    cmd_text = transcriber.refine_after_wake(pcm, rest, RATE)
                    stt, reply, audio, ms = asyncio.run(run_turn(cmd_text, None))
                else:
                    stt, reply, audio, ms = asyncio.run(run_turn("你好", None))
                    log("  (仅唤醒词，回应问候)")
            else:
                write_state_snapshot(loop_state="thinking", muted=False, peak=peak, woke=True)
                stt, reply, audio, ms = asyncio.run(run_turn(None, pcm))
                if stt:
                    log(f"  stt: {stt!r}")

            log(f"  server round trip: {ms:.0f}ms")
            if reply:
                REPLY_FILE.write_text(reply, encoding="utf-8")
            write_state_snapshot(loop_state="speaking" if audio else "active", muted=False, heard=stt, woke=True, reply=reply)
            if audio:
                mic = play_reply(audio, mic)
            if mic is None:
                mic = open_mic()
            state = "active"
            followup_until = time.time() + FOLLOWUP_SEC
            write_state_snapshot(loop_state="listening", muted=False, woke=True, reply=reply)
            log(f"  状态: 对话中（{FOLLOWUP_SEC:.0f} 秒内免唤醒追问）")
            if hasattr(select, "select"):
                while select.select([mic.stdout], [], [], 0)[0]:  # type: ignore[arg-type]
                    mic.stdout.read(CHUNK)  # type: ignore[union-attr]
    except KeyboardInterrupt:
        log("stopped by signal")
    finally:
        close_mic(mic)
        write_state_snapshot(loop_state="idle", muted=is_muted())
    return 0


if __name__ == "__main__":
    sys.exit(main())
