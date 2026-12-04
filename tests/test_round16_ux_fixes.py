"""Unit tests for Round 16 OOBE, Voiceprint-Before-LLM, ASR, WeChat Grants, and Centered Browser."""
from __future__ import annotations

import base64
import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.hud import setup_api, setup_store
from services.hud.bridge import HudBridge
from services.hud.slim_core import SlimAgentCore
from services.hud.slim_memory import SlimStore
from services.hud.slim_plugins import SlimPluginHub
from services.hud.slim_tools import SlimToolExecutor
from services.voice.asr import SenseVoiceAsr, _read_key, effective_asr_engine

REPO = Path(__file__).resolve().parents[1]


def _make_voiced_pcm_b64(seconds: float = 1.2, sr: int = 16000, f0: float = 148.0) -> str:
    t = np.arange(int(seconds * sr), dtype=np.float32) / sr
    sig = (
        0.52 * np.sin(2 * math.pi * f0 * t)
        + 0.26 * np.sin(2 * math.pi * (f0 * 2) * t)
        + 0.14 * np.sin(2 * math.pi * (f0 * 3) * t)
    )
    pcm = np.clip(sig * 18000, -32767, 32767).astype(np.int16).tobytes()
    return base64.b64encode(pcm).decode("ascii")


@pytest.fixture
def setup_app_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ATLAS_SETUP_FILE", str(tmp_path / "setup.json"))
    monkeypatch.setenv("ATLAS_DATA_SERVICES_ROOT", str(tmp_path / "data-services"))
    for k in ("LLM_API_KEY", "DASHSCOPE_API_KEY", "ATLAS_ASR_ENGINE"):
        monkeypatch.delenv(k, raising=False)
    store = SlimStore(
        tmp_path / "slim.db",
        legacy_memory_db=None,
        home_dir=tmp_path / "home",
        enable_background_embed=False,
    )
    (tmp_path / "home").mkdir(exist_ok=True)
    core = SlimAgentCore(store=store)
    bridge = HudBridge("http://127.0.0.1:9", "tok", slim_core=core, slim_mode=True)
    app = FastAPI()
    app.include_router(setup_api.create_router(bridge))
    client = TestClient(app)
    yield SimpleNamespace(client=client, bridge=bridge, core=core, store=store, tmp_path=tmp_path)
    store.close()


def test_voiceprint_enrollment_succeeds_before_llm_is_configured(setup_app_env) -> None:
    c = setup_app_env.client
    # Confirm LLM is completely unconfigured
    st0 = c.get("/api/atlas/setup").json()
    assert st0["configured"] is False
    assert st0["voice"]["voiceprint"]["enrolled"] is False

    r_start = c.post("/api/atlas/setup/voiceprint/start", json={})
    assert r_start.status_code == 200
    assert r_start.json()["ok"] is True
    assert len(r_start.json()["lines"]) == 3

    sample_b64 = _make_voiced_pcm_b64()
    for expected_got in (1, 2, 3):
        r = c.post("/api/atlas/setup/voiceprint/sample", json={"pcm_b64": sample_b64, "sample_rate": 16000})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["got"] == expected_got
        assert body["done"] is (expected_got == 3)

    assert setup_app_env.bridge.voiceprint.is_enrolled is True
    # Verify speaker matching works immediately even with zero LLM configured
    ok_spk, sim = setup_app_env.bridge.voiceprint.verify(base64.b64decode(sample_b64), 16000)
    assert ok_spk is True and sim >= 0.85

    # Clear works too
    r_clr = c.post("/api/atlas/setup/voiceprint/clear", json={})
    assert r_clr.status_code == 200 and r_clr.json()["enrolled"] is False


def test_wechat_permissions_preserved_on_local_connection_save_and_revoked_on_new_bridge(setup_app_env) -> None:
    c = setup_app_env.client
    r_wx = c.post(
        "/api/atlas/setup/wechat",
        json={"read": True, "send": True, "add_friend": False, "call": True, "risk_accepted": True},
    )
    assert r_wx.status_code == 200
    assert setup_store.wechat_policy("recent_messages")[0] == "allow"
    assert setup_store.wechat_policy("send_message")[0] == "allow"
    assert setup_store.wechat_policy("send_message", interactive_hud=False)[0] == "ask"

    # Saving local or companion connection mode MUST NOT wipe previously checked grants!
    r_local = c.post("/api/atlas/setup/wechat/connection", json={"mode": "local", "url": "", "token": ""})
    assert r_local.status_code == 200
    assert r_local.json()["permissions_cleared"] is False
    assert setup_store.read()["wechat_permissions"] == {
        "read": True, "send": True, "add_friend": False, "call": True
    }

    # Switching to an untrusted new remote bridge endpoint DOES clear grants as expected
    r_bridge = c.post(
        "/api/atlas/setup/wechat/connection",
        json={"mode": "bridge", "url": "https://wx-node.example.com", "token": "sec-token"},
    )
    assert r_bridge.status_code == 200
    assert r_bridge.json()["permissions_cleared"] is True
    assert setup_store.read()["wechat_permissions"] == {}


def test_dynamic_tool_defs_exposes_wechat_ops_when_companion_connects_after_init(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLAS_SETUP_FILE", str(tmp_path / "setup.json"))
    monkeypatch.delenv("ATLAS_WECHAT_ENABLED", raising=False)
    (tmp_path / "home").mkdir()
    store = SlimStore(tmp_path / "slim.db", legacy_memory_db=None, home_dir=tmp_path / "home", enable_background_embed=False)
    comp = SimpleNamespace(is_connected=False)
    hub = SlimPluginHub(
        wxread_bin=str(tmp_path / "no-wxread"),
        wxsend_script=str(tmp_path / "no-wxsend"),
        wxsend_to_bin=str(tmp_path / "no-wxsendto"),
        wechat_remote_url="",
        companion_hub=comp,
    )
    monkeypatch.setattr(hub, "native_local_available", lambda: False)
    executor = SlimToolExecutor(store, plugin_hub=hub)
    try:
        names_before = {t["function"]["name"] for t in executor.tool_defs}
        assert "wechat_ops" not in names_before
        comp.is_connected = True
        names_after = {t["function"]["name"] for t in executor.tool_defs}
        assert "wechat_ops" in names_after
    finally:
        store.close()


def test_asr_save_persists_mode_and_key_and_sensevoice_normalizes_quiet_mic(setup_app_env, monkeypatch: pytest.MonkeyPatch) -> None:
    c = setup_app_env.client
    # Default with no key -> active ASR honestly reports 'sensevoice'
    st = c.get("/api/atlas/setup").json()
    assert st["voice"]["asr"] == "sensevoice"
    assert st["voice"]["asr_has_key"] is False

    # Dashscope without key -> 422
    r_bad = c.post("/api/atlas/setup/asr/save", json={"engine": "dashscope"})
    assert r_bad.status_code == 422

    # Dashscope with key -> saved & active immediately
    r_ok = c.post("/api/atlas/setup/asr/save", json={"engine": "dashscope", "api_key": "sk-test-bailian-123456"})
    assert r_ok.status_code == 200
    assert r_ok.json()["asr"] == "dashscope"
    assert effective_asr_engine() == "dashscope"
    assert _read_key() == "sk-test-bailian-123456"

    # Public GET status never leaks plaintext key
    raw_status = c.get("/api/atlas/setup").text
    assert "sk-test-bailian-123456" not in raw_status

    # Quiet browser mic stream (-26 dBFS, peak ~0.05) gets gently normalized in SenseVoiceAsr
    sv = SenseVoiceAsr("/nonexistent")
    captured = {}

    class _Stream:
        result = SimpleNamespace(text="<|zh|><|NEUTRAL|><|Speech|><|withitn|>你好贾维斯")

        def accept_waveform(self, sr, samples):
            captured["peak"] = float(np.max(np.abs(samples)))

    monkeypatch.setattr(sv, "_ensure", lambda: SimpleNamespace(create_stream=lambda: _Stream(), decode_stream=lambda s: None))
    t = np.arange(8000, dtype=np.float32) / 16000.0
    quiet_pcm = (np.sin(2 * math.pi * 200.0 * t) * 1600).astype(np.int16).tobytes()  # peak ~0.049
    assert sv.transcribe_pcm16(quiet_pcm, 16000) == "你好贾维斯"
    assert 0.35 <= captured["peak"] <= 0.80


def test_centered_browser_css_and_emerald_green_wechat_dot() -> None:
    hud_css = (REPO / "hud" / "css" / "hud.css").read_text(encoding="utf-8")
    assert "position:fixed;left:50%;right:auto;top:58px;bottom:auto;transform:translateX(-50%);" in hud_css
    assert "body.has-browser-phone{--bp-reserve:0px}" in hud_css

    setup_css = (REPO / "hud" / "css" / "setup.css").read_text(encoding="utf-8")
    assert "#22C55E" in setup_css

    wxg_js = (REPO / "hud" / "js" / "wechat-gate.js").read_text(encoding="utf-8")
    assert "#22C55E" in wxg_js
