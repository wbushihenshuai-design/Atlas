"""End-to-end tests for the Cosmic Voiceprint Biometric Gate & Zero-Username OOBE Auth."""
from __future__ import annotations

import base64
from contextlib import closing
import importlib.util
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parents[1]


def _load_workbench_module():
    spec = importlib.util.spec_from_file_location(
        "serve_workbench_vp_test",
        REPO / "deploy" / "compose" / "serve_workbench.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _synth_voice_pcm(f0_hz: float, formants: tuple[float, float, float], sec: float = 1.6, sr: int = 16000) -> bytes:
    """Synthesize voiced harmonic speech-like audio with distinct fundamental pitch & formant envelope."""
    t = np.arange(int(sec * sr), dtype=np.float32) / sr
    sig = np.zeros_like(t)
    # Syllable envelope so VAD voiced-frame detector sees realistic speech cadence
    env = 0.55 + 0.45 * np.sin(2.0 * np.pi * 3.2 * t)
    for k in range(1, 22):
        fk = f0_hz * k
        if fk >= sr * 0.46:
            break
        gain = sum(np.exp(-((fk - fm) / 260.0) ** 2) for fm in formants) + 0.08 / k
        sig += gain * np.sin(2.0 * np.pi * fk * t + 0.13 * k)
    sig *= env
    sig /= max(float(np.max(np.abs(sig))), 1e-4)
    pcm16 = (sig * 0.72 * 32767.0).astype(np.int16)
    return pcm16.tobytes()


def test_cosmic_voiceprint_gate_biometric_unlock_and_zero_username_fallback(tmp_path, monkeypatch):
    mod = _load_workbench_module()
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>workbench</title>", encoding="utf-8")
    monkeypatch.setenv("ATLAS_DATA_SERVICES_ROOT", str(tmp_path / "data-services"))
    monkeypatch.setattr(mod, "TOKEN", "atlas-gw-tok-2026")
    monkeypatch.setattr(mod, "WEB_USER", "jarvis")
    monkeypatch.setattr(mod, "WEB_PASS", "EmergencyKey-99!")
    monkeypatch.setattr(mod, "DIST", dist)
    monkeypatch.delenv("ATLAS_WORKBENCH_TRUST_SUBNETS", raising=False)
    mod._LOGIN_FAILURES.clear()

    app = mod.create_app()
    vp_store = app.state.hud_bridge.voiceprint

    with closing(TestClient(app)) as client:
        # 1. Before enrollment: /login renders New-Device OOBE prompt and ZERO username input
        r_unclaimed = client.get("/login")
        assert r_unclaimed.status_code == 200
        assert "ATLAS" in r_unclaimed.text and "VOICEPRINT GATE" in r_unclaimed.text
        assert 'name="username"' not in r_unclaimed.text
        assert "Hello · 新设备首次认主" in r_unclaimed.text

        # Voiceprint unlock fails closed with 403 before enrollment
        owner_pcm = _synth_voice_pcm(132.0, (520.0, 1480.0, 2520.0))
        owner_b64 = base64.b64encode(owner_pcm).decode("ascii")
        r_pre = client.post("/api/atlas/auth/voiceprint", json={"pcm_b64": owner_b64, "sample_rate": 16000, "next": "/hud/"})
        assert r_pre.status_code == 403
        assert r_pre.json()["code"] == "VOICEPRINT_NOT_ENROLLED"

        # 2. Enroll 3 owner utterances into VoiceprintStore
        vp_store.start_enrollment()
        for f0 in (130.0, 133.0, 131.5):
            res = vp_store.add_enrollment_audio(_synth_voice_pcm(f0, (520.0, 1480.0, 2520.0)), 16000)
            assert res["ok"] is True
        assert vp_store.is_enrolled is True

        # Avoid invoking external ASR binary in unit test; test pure acoustic biometric gate
        monkeypatch.setattr(app.state.hud_bridge, "_transcribe_sleep_wake", lambda pcm, sr: "你好 Atlas")

        # 3. /login now shows biometric voiceprint prompt
        r_enrolled = client.get("/login")
        assert r_enrolled.status_code == 200
        assert "请开口说「你好 Atlas」" in r_enrolled.text

        # 4. Short / silent audio -> 400 TOO_SHORT, no session cookie
        silent_b64 = base64.b64encode(b"\x00\x00" * 4000).decode("ascii")
        r_short = client.post("/api/atlas/auth/voiceprint", json={"pcm_b64": silent_b64, "sample_rate": 16000})
        assert r_short.status_code == 400
        assert "jarvis_session=" not in r_short.headers.get("set-cookie", "")

        # 5. Impostor speaker (different F0 & vocal tract formants) -> 401 VOICEPRINT_MISMATCH
        impostor_pcm = _synth_voice_pcm(248.0, (880.0, 2250.0, 3400.0))
        impostor_b64 = base64.b64encode(impostor_pcm).decode("ascii")
        r_imp = client.post("/api/atlas/auth/voiceprint", json={"pcm_b64": impostor_b64, "sample_rate": 16000})
        assert r_imp.status_code == 401
        assert r_imp.json()["code"] == "VOICEPRINT_MISMATCH"
        assert "jarvis_session=" not in r_imp.headers.get("set-cookie", "")

        # 6. Genuine owner voice -> 200 OK + 90-day signed HttpOnly jarvis_session cookie + /hud/ unlocked!
        r_owner = client.post("/api/atlas/auth/voiceprint", json={"pcm_b64": owner_b64, "sample_rate": 16000, "next": "/hud/"})
        assert r_owner.status_code == 200
        data = r_owner.json()
        assert data["ok"] is True and data["redirect"] == "/hud/"
        cookie_hdr = r_owner.headers.get("set-cookie", "")
        assert "jarvis_session=" in cookie_hdr and "Max-Age=7776000" in cookie_hdr
        assert client.get("/hud/", headers={"Accept": "text/html"}).status_code == 200

    # 7. Fresh client using Zero-Username Emergency Passphrase (no username field submitted!)
    with closing(TestClient(app)) as fresh_client:
        r_key = fresh_client.post("/login", data={"password": "EmergencyKey-99!", "next": "/hud/"}, follow_redirects=False)
        assert r_key.status_code == 303
        assert r_key.headers["location"] == "/hud/"
        assert "jarvis_session=" in r_key.headers.get("set-cookie", "")
