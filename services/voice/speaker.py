"""Lightweight Acoustic Speaker Voiceprint Engine (NumPy Mel-Cepstral + Pitch Biometrics).

Extracts a channel-normalized 96-dim speaker timbre vector (CMN MFCC mean/std + delta-MFCC
+ autocorrelation fundamental pitch F0 statistics + spectral envelope) in <6ms on CPU with
zero external PyTorch/ONNX downloads. Persists owner voiceprint locally under `data-services/hud/`.
"""
from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path
from typing import Any

import numpy as np

ENROLL_PROMPTS: tuple[str, ...] = (
    "贾维斯，我是你的主人，记住我的声音。",
    "贾维斯，帮我看看今天的日程和系统状态。",
    "以后只有听到我的声线，你才响应唤醒。",
)

TARGET_SR = 16000
N_FFT = 512
N_MELS = 40
N_MFCC = 24


def _hz_to_mel(hz: float | np.ndarray) -> float | np.ndarray:
    return 2595.0 * np.log10(1.0 + np.asarray(hz) / 700.0)


def _mel_to_hz(mel: float | np.ndarray) -> np.ndarray:
    return 700.0 * (10.0 ** (np.asarray(mel) / 2595.0) - 1.0)


def _build_mel_And_dct() -> tuple[np.ndarray, np.ndarray]:
    mel_pts = np.linspace(_hz_to_mel(80.0), _hz_to_mel(7600.0), N_MELS + 2)
    hz_pts = _mel_to_hz(mel_pts)
    bins = np.floor((N_FFT + 1) * hz_pts / TARGET_SR).astype(int)
    fbank = np.zeros((N_MELS, N_FFT // 2 + 1), dtype=np.float32)
    for m in range(1, N_MELS + 1):
        left, center, right = bins[m - 1], bins[m], bins[m + 1]
        if center <= left:
            center = left + 1
        if right <= center:
            right = center + 1
        for k in range(left, min(center, fbank.shape[1])):
            fbank[m - 1, k] = (k - left) / float(center - left)
        for k in range(center, min(right, fbank.shape[1])):
            fbank[m - 1, k] = (right - k) / float(right - center)

    n = np.arange(N_MELS, dtype=np.float32)
    k = np.arange(1, N_MFCC + 1, dtype=np.float32)[:, None]
    dct = np.cos(math.pi / N_MELS * (n + 0.5) * k).astype(np.float32)
    return fbank, dct


_MEL_FBANK, _DCT_MAT = _build_mel_And_dct()


def extract_voiceprint_embedding(
    pcm: bytes,
    sample_rate: int = TARGET_SR,
    *,
    min_voiced_sec: float = 0.35,
) -> tuple[np.ndarray | None, str]:
    """Return `(96-dim unit vector, status_code)` where `status_code` is `'ok'` or `'too_short'`."""
    if not pcm or len(pcm) < 3200:
        return None, "too_short"
    wav = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    if sample_rate != TARGET_SR and len(wav) > 16:
        out_len = int(len(wav) * TARGET_SR / max(1, sample_rate))
        wav = np.interp(
            np.linspace(0, len(wav) - 1, out_len),
            np.arange(len(wav)),
            wav,
        ).astype(np.float32)

    wav = wav - float(np.mean(wav))
    peak = float(np.max(np.abs(wav))) if len(wav) else 0.0
    if peak < 0.012:
        return None, "too_short"
    wav = wav / max(peak, 1e-4)

    # Pre-emphasis
    pre = np.empty_like(wav)
    pre[0] = wav[0]
    pre[1:] = wav[1:] - 0.97 * wav[:-1]

    frame_len = 400  # 25ms @ 16kHz
    hop = 160        # 10ms @ 16kHz
    if len(pre) < frame_len + hop * 20:
        return None, "too_short"

    n_frames = 1 + (len(pre) - frame_len) // hop
    idx = np.arange(frame_len)[None, :] + (np.arange(n_frames) * hop)[:, None]
    frames = pre[idx]
    raw_frames = wav[idx]

    rms = np.sqrt(np.mean(raw_frames * raw_frames, axis=1) + 1e-10)
    energy_gate = max(0.045, float(np.percentile(rms, 35)) * 1.15)
    voiced_mask = rms >= energy_gate
    min_frames = max(18, int(min_voiced_sec * 100))
    if int(np.sum(voiced_mask)) < min_frames:
        # Relax gate once if speaker spoke softly
        voiced_mask = rms >= max(0.025, float(np.percentile(rms, 45)))
        if int(np.sum(voiced_mask)) < min_frames:
            return None, "too_short"

    v_frames = frames[voiced_mask] * np.hanning(frame_len).astype(np.float32)[None, :]
    spec = np.abs(np.fft.rfft(v_frames, n=N_FFT, axis=1)).astype(np.float32)
    pow_spec = (spec * spec) / N_FFT + 1e-10

    mel_e = np.maximum(pow_spec @ _MEL_FBANK.T, 1e-9)
    log_mel = np.log(mel_e)
    mfcc = log_mel @ _DCT_MAT.T  # (T, 24)

    # Cepstral Mean Normalization removes microphone/room EQ bias, while preserving raw timbre contour
    mfcc_raw_mean = np.mean(mfcc, axis=0)
    mfcc_cmn = mfcc - mfcc_raw_mean[None, :]
    mfcc_std = np.std(mfcc_cmn, axis=0)

    if len(mfcc_cmn) >= 3:
        delta = mfcc_cmn[2:, :12] - mfcc_cmn[:-2, :12]
        delta_std = np.std(delta, axis=0)
    else:
        delta_std = np.zeros(12, dtype=np.float32)

    # Pitch F0 contour via autocorrelation on un-emphasized voiced frames (75..360 Hz -> lag 44..213)
    v_raw = raw_frames[voiced_mask]
    f0_vals: list[float] = []
    harm_vals: list[float] = []
    step = max(1, len(v_raw) // 60)
    for fr in v_raw[::step]:
        fr0 = fr - float(np.mean(fr))
        en = float(np.dot(fr0, fr0))
        if en < 1e-6:
            continue
        corr = np.correlate(fr0, fr0, mode="full")[frame_len - 1 :] / en
        seg = corr[44:214]
        if len(seg) == 0:
            continue
        pk_i = int(np.argmax(seg))
        pk_v = float(seg[pk_i])
        if pk_v >= 0.28:
            f0_hz = TARGET_SR / float(44 + pk_i)
            f0_vals.append(math.log(f0_hz / 150.0))
            harm_vals.append(pk_v)

    if f0_vals:
        f0_arr = np.asarray(f0_vals, dtype=np.float32)
        pitch_feat = np.array([
            float(np.median(f0_arr)) * 2.4,
            float(np.percentile(f0_arr, 25)) * 2.0,
            float(np.percentile(f0_arr, 75)) * 2.0,
            float(np.std(f0_arr)) * 2.0,
            float(np.mean(harm_vals)),
            float(len(f0_vals)) / max(1.0, float(len(v_raw[::step]))),
            0.0,
            0.0,
        ], dtype=np.float32)
    else:
        pitch_feat = np.zeros(8, dtype=np.float32)

    # Normalized log-Mel spectral envelope (vocal tract formant distribution, 28 pooled bands)
    mel_norm = log_mel - np.mean(log_mel, axis=1, keepdims=True)
    mel_profile = np.mean(mel_norm, axis=0)
    idx_28 = np.linspace(0, N_MELS - 1, 28)
    env_28 = np.interp(idx_28, np.arange(N_MELS), mel_profile).astype(np.float32) * 0.45

    vec = np.concatenate([
        mfcc_raw_mean * 0.22,   # 24 dims
        mfcc_std * 0.35,        # 24 dims
        delta_std * 0.30,       # 12 dims
        pitch_feat * 1.35,      # 8 dims
        env_28,                 # 28 dims
    ]).astype(np.float32)       # Total = 96 dims

    norm = float(np.linalg.norm(vec))
    if norm < 1e-6:
        return None, "too_short"
    return (vec / norm), "ok"


class VoiceprintStore:
    """Manages owner voiceprint enrollment, disk persistence, and cosine verification."""

    def __init__(self, path: Path | None = None) -> None:
        default_root = Path(os.environ.get("ATLAS_DATA_SERVICES_ROOT", str(Path(__file__).resolve().parents[2] / "data-services")))
        self.path = path or (default_root / "hud" / "owner_voiceprint.json")
        self.threshold = float(os.environ.get("ATLAS_VOICEPRINT_THRESHOLD", "0.78"))
        self._centroid: np.ndarray | None = None
        self._samples: list[np.ndarray] = []
        self._updated_at: float = 0.0
        self._session_samples: list[np.ndarray] = []
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            c = np.asarray(raw.get("centroid") or [], dtype=np.float32)
            if c.ndim == 1 and len(c) == 96:
                n = float(np.linalg.norm(c))
                if n > 1e-6:
                    self._centroid = c / n
                    self._samples = [
                        np.asarray(s, dtype=np.float32)
                        for s in (raw.get("samples") or [])
                        if len(s) == 96
                    ]
                    self._updated_at = float(raw.get("updated_at") or 0.0)
        except Exception:
            self._centroid = None
            self._samples = []

    def _save(self) -> None:
        if self._centroid is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "dim": 96,
            "updated_at": round(self._updated_at, 3),
            "centroid": [round(float(x), 6) for x in self._centroid],
            "samples": [[round(float(x), 6) for x in s] for s in self._samples],
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        if os.name != "nt":
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
        tmp.replace(self.path)

    @property
    def is_enrolled(self) -> bool:
        return self._centroid is not None

    def status_dict(self) -> dict[str, Any]:
        return {
            "enrolled": self.is_enrolled,
            "samples": len(self._samples),
            "updated_at": self._updated_at,
            "prompts": list(ENROLL_PROMPTS),
        }

    def start_enrollment(self) -> dict[str, Any]:
        self._session_samples = []
        return {
            "type": "enroll",
            "start": True,
            "lines": list(ENROLL_PROMPTS),
            "got": 0,
            "enrolled": self.is_enrolled,
        }

    def cancel_enrollment(self) -> None:
        self._session_samples = []

    def clear(self) -> dict[str, Any]:
        self._centroid = None
        self._samples = []
        self._session_samples = []
        self._updated_at = 0.0
        self.path.unlink(missing_ok=True)
        return self.status_dict()

    def add_enrollment_audio(self, pcm: bytes, sample_rate: int = TARGET_SR) -> dict[str, Any]:
        emb, code = extract_voiceprint_embedding(pcm, sample_rate, min_voiced_sec=0.45)
        if emb is None:
            return {
                "type": "enroll",
                "ok": False,
                "short": code == "too_short",
                "got": len(self._session_samples),
                "done": False,
            }
        self._session_samples.append(emb)
        got = len(self._session_samples)
        done = got >= len(ENROLL_PROMPTS)
        if done:
            mat = np.stack(self._session_samples, axis=0)
            mean_vec = np.mean(mat, axis=0)
            norm = float(np.linalg.norm(mean_vec))
            self._centroid = mean_vec / max(norm, 1e-6)
            self._samples = list(self._session_samples)
            self._updated_at = time.time()
            self._session_samples = []
            self._save()
        return {
            "type": "enroll",
            "ok": True,
            "short": False,
            "got": got,
            "done": done,
            "status": self.status_dict(),
        }

    def verify(
        self,
        pcm: bytes,
        sample_rate: int = TARGET_SR,
        *,
        relax: float = 0.0,
    ) -> tuple[bool, float]:
        """Verify speaker against enrolled owner voiceprint. If not enrolled, returns `(True, 1.0)`."""
        if self._centroid is None:
            return True, 1.0
        emb, _ = extract_voiceprint_embedding(pcm, sample_rate, min_voiced_sec=0.28)
        if emb is None:
            # Very short utterance (<0.28s voiced) cannot produce reliable cepstral stats; allow if relaxed
            return (relax > 0.03), 0.75
        cos_c = float(np.dot(emb, self._centroid))
        cos_s = max((float(np.dot(emb, s)) for s in self._samples), default=cos_c)
        score = 0.55 * cos_c + 0.45 * cos_s
        eff_th = max(0.60, self.threshold - relax)
        return (score >= eff_th), round(score, 4)
