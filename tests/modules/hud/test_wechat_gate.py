"""「狮宝网络」WeChat activation gate + Plan C cloud hologram unlock — full coverage.

Every gate test explicitly opts in with ATLAS_WECHAT_GATE_ENABLED=1 (the default
pytest bypass must NOT hide the interception logic). Upstream ai.lionbao.com /
lionbao.com B2 endpoints and the cloud asset hub are stubbed with httpx.MockTransport
— no real network traffic, no AppSecret, no free LLM quota anywhere.
"""
from __future__ import annotations

import base64
from contextlib import closing
import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from services.hud import hologram, wechat_gate

REPO = Path(__file__).resolve().parents[3]
OPENID = "oX9z_gate_test_openid_0123456789"
SENCE = 1234567890123456789
AI_OPENID = "oAI9z_gate_test_openid_9876543210"
AI_SCENE = "sc_9f3k2j5d8h1g4f7e"  # non-numeric sceneStr -> ai_lionbao routing
AI_NICK = "测试用户小狮"
AI_AVATAR = "https://wx.qlogo.cn/mmopen/test-fake-avatar/132"
AI_QR_URL = "https://mp.weixin.qq.com/cgi-bin/showqrcode?ticket=GOOD_TICKET"
BAD_TICKET_URL = "https://mp.weixin.qq.com/cgi-bin/showqrcode?ticket=undefined"


def _basic_auth(password: str) -> str:
    raw = base64.b64encode(f"jarvis:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {raw}"


class UpstreamStub:
    """Stubs ai.lionbao.com + lionbao.com B2 endpoints + the cloud asset hub, recording every call.

    The ai upstream defaults to ``ai_qr_status=404`` (absent), so ``auto`` mode in the
    legacy tests seamlessly falls back to lionbao_b2 exactly like the real-world outage.
    """

    def __init__(self) -> None:
        self.scanned = False
        self.openid = OPENID
        self.sence: Any = SENCE
        self.qr_fail = False
        self.hub_files: dict[str, bytes] = {}
        self.hub_status = 200
        self.calls: list[tuple[str, str]] = []
        self.hub_headers: list[dict[str, str]] = []
        # ai.lionbao.com scan-login protocol
        self.ai_qr_status = 404
        self.ai_qr_url = AI_QR_URL
        self.ai_scene = AI_SCENE
        self.ai_timeout = False
        self.ai_scanned = False
        self.ai_user: dict[str, Any] = {"id": AI_OPENID, "nickname": AI_NICK, "avatar": AI_AVATAR}
        self.ai_checks: list[str] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        self.calls.append((req.url.host, path))
        if req.url.host == "ai.lionbao.com":
            if path == "/api/login/qr":
                assert req.method == "GET"
                if self.ai_timeout:
                    raise httpx.ConnectTimeout("simulated ai upstream timeout", request=req)
                if self.ai_qr_status != 200:
                    return httpx.Response(self.ai_qr_status, text="ai qr unavailable")
                return httpx.Response(200, json={"sceneStr": self.ai_scene, "qrUrl": self.ai_qr_url})
            if path == "/api/login/check":
                assert req.method == "GET"
                self.ai_checks.append(req.url.params.get("sceneStr"))
                if self.ai_scanned:
                    return httpx.Response(200, json={"success": True, "user": self.ai_user})
                return httpx.Response(200, json={"success": False})
            return httpx.Response(404, text="unexpected ai upstream call")
        if path == "/wp-json/b2/v1/getLoginQrcode":
            assert req.method == "POST"
            assert req.headers["content-type"].startswith("application/x-www-form-urlencoded")
            if self.qr_fail:
                return httpx.Response(500, text="upstream exploded")
            return httpx.Response(200, json={"qrcode": "https://lionbao.com/qr/live.png", "sence_id": self.sence})
        if path == "/wp-json/b2/v1/sub2apiWechatStatus":
            assert req.method == "POST"
            assert req.content == f"code={wechat_gate.normalize_sence_id(self.sence)}".encode("utf-8")
            if self.scanned:
                return httpx.Response(200, json={"status": "ok", "identity": {"openid": self.openid}})
            return httpx.Response(200, json={"status": "pending"})
        if req.url.host == "assets.example.test":
            self.hub_headers.append(dict(req.headers))
            name = path.lstrip("/")
            if self.hub_status != 200:
                return httpx.Response(self.hub_status, text="hub error")
            if name in self.hub_files:
                return httpx.Response(200, content=self.hub_files[name])
            return httpx.Response(404, text="no such model")
        return httpx.Response(404, text="unexpected upstream call")


@pytest.fixture()
def stub(monkeypatch: pytest.MonkeyPatch) -> UpstreamStub:
    s = UpstreamStub()
    monkeypatch.setattr(wechat_gate, "TRANSPORT_FACTORY", lambda: httpx.MockTransport(s.handler))
    return s


@pytest.fixture()
def gate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ATLAS_WECHAT_GATE_ENABLED", "1")
    monkeypatch.setenv("ATLAS_WECHAT_REQUIRE_HUD", "1")  # explicit opt-in under pytest!
    monkeypatch.setenv("ATLAS_WECHAT_ACTIVATION_FILE", str(tmp_path / "wechat_activation.json"))
    monkeypatch.setenv("ATLAS_HOLO_CACHE_DIR", str(tmp_path / "holo_cache"))
    monkeypatch.setenv("ATLAS_LIONBAO_BASE", "https://lionbao.com")
    monkeypatch.setenv("ATLAS_AI_LIONBAO_BASE", "https://ai.lionbao.com")
    monkeypatch.delenv("ATLAS_WECHAT_AUTH_PROVIDER", raising=False)  # default: auto
    monkeypatch.setenv("ATLAS_ASSET_HUB_URL", "https://assets.example.test")
    monkeypatch.delenv("ATLAS_WORKBENCH_TRUST_SUBNETS", raising=False)
    return tmp_path


@pytest.fixture()
def app(gate_env: Path, stub: UpstreamStub, monkeypatch: pytest.MonkeyPatch):
    from deploy.compose import serve_workbench as module

    dist = gate_env / "web-dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>gate-test</title>", encoding="utf-8")
    monkeypatch.setattr(module, "TOKEN", "gate-test-token")
    monkeypatch.setattr(module, "DIST", dist)
    # Point the legacy proxy at a closed port so pass-through requests fail fast (503)
    # instead of touching any real gateway.
    monkeypatch.setattr(module, "GATEWAY", "http://127.0.0.1:9")
    return module.create_app()


AUTH = {"Authorization": _basic_auth("gate-test-token")}


def _activate(client: TestClient, stub: UpstreamStub) -> dict[str, Any]:
    qr = client.post("/api/atlas/wechat/qr", headers=AUTH).json()
    assert qr["ok"] is True
    stub.scanned = True
    done = client.post("/api/atlas/wechat/status", json={"sence_id": qr["sence_id"]}, headers=AUTH).json()
    assert done["ok"] is True and done["activated"] is True
    return done


# --------------------------------------------------------------------------- gate interception
def test_unactivated_gate_blocks_hud_api_and_ws_but_passes_activation_surface(app, gate_env: Path):
    with closing(TestClient(app)) as client:
        # /api/hud/* -> 403 with the exact contract code + message
        for path in ("/api/hud/state", "/api/hud/anything/deep", "/api/hud"):
            r = client.get(path, headers=AUTH)
            assert r.status_code == 403, path
            body = r.json()
            assert body["ok"] is False
            assert body["code"] == "WECHAT_ACTIVATION_REQUIRED"
            assert "狮宝网络" in body["message"]
        # /ws/hud -> close 4403 with reason
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/ws/hud", headers=AUTH):
                pass
        assert exc_info.value.code == 4403
        assert exc_info.value.reason == "WECHAT_ACTIVATION_REQUIRED"
        # activation surface + static HUD + health + login stay reachable
        me = client.get("/api/atlas/wechat/me", headers=AUTH)
        assert me.status_code == 200
        assert me.json()["gate_enabled"] is True and me.json()["activated"] is False
        assert me.json()["official_account"] == "狮宝网络"
        assert me.json()["website"] == "https://lionbao.com"
        assert me.json()["miniprogram"] == "狮子的宝"
        assert me.json()["qr_banner"] == "/hud/assets/shibao-wechat-qr.png"
        assert client.get("/hud/", headers=AUTH).status_code == 200
        assert client.get("/hud/js/wechat-gate.js", headers=AUTH).status_code == 200
        assert client.get("/hud/assets/shibao-wechat-qr.png", headers=AUTH).status_code == 200
        assert client.get("/health/live").status_code == 200
        assert client.get("/health/ready").status_code == 200
        assert client.get("/login").status_code == 200


def test_tampered_activation_file_without_valid_hmac_is_rejected(app, gate_env: Path, stub: UpstreamStub):
    fake = gate_env / "wechat_activation.json"
    fake.write_text(json.dumps({
        "openid": "totally-fake-openid", "sence_id": "1",
        "activated_at": "2026-01-01T00:00:00Z", "sig": "0" * 64,
    }), encoding="utf-8")
    with closing(TestClient(app)) as client:
        assert client.get("/api/atlas/wechat/me", headers=AUTH).json()["activated"] is False
        assert client.get("/api/hud/state", headers=AUTH).status_code == 403
        # Even a REAL activation becomes invalid once any signed field is tampered with.
        _activate(client, stub)
        assert client.get("/api/hud/state", headers=AUTH).status_code != 403
        record = json.loads(fake.read_text(encoding="utf-8"))
        record["openid"] = "swapped-openid"
        fake.write_text(json.dumps(record), encoding="utf-8")
        assert client.get("/api/atlas/wechat/me", headers=AUTH).json()["activated"] is False
        assert client.get("/api/hud/state", headers=AUTH).status_code == 403


def test_full_mocked_scan_activation_persists_0600_and_unlocks_hud(app, gate_env: Path, stub: UpstreamStub):
    stub.sence = "1.234567890123456789e+18"  # scientific notation must normalize exactly
    with closing(TestClient(app)) as client:
        qr = client.post("/api/atlas/wechat/qr", headers=AUTH)
        assert qr.status_code == 200
        payload = qr.json()
        assert payload["ok"] is True
        assert payload["qrcode"] == "https://lionbao.com/qr/live.png"
        assert payload["sence_id"] == str(SENCE)  # pure integer string, no scientific notation
        assert payload["ttl_seconds"] == 110

        pending = client.post("/api/atlas/wechat/status", json={"sence_id": payload["sence_id"]}, headers=AUTH).json()
        assert pending == {"ok": True, "activated": False, "status": "pending"}
        assert client.get("/api/hud/state", headers=AUTH).status_code == 403

        stub.scanned = True
        done = client.post("/api/atlas/wechat/status", json={"sence_id": payload["sence_id"]}, headers=AUTH).json()
        assert done["ok"] is True and done["activated"] is True
        assert done["openid_masked"] == wechat_gate.mask_openid(OPENID)
        assert OPENID not in json.dumps(done)  # never leak the full openid to the client

        act_file = gate_env / "wechat_activation.json"
        key_file = gate_env / ".wechat_gate_key"
        assert act_file.is_file() and key_file.is_file()
        assert stat.S_IMODE(act_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
        record = json.loads(act_file.read_text(encoding="utf-8"))
        assert record["openid"] == OPENID and record["sence_id"] == str(SENCE)
        assert len(record["sig"]) == 64

        # Gate now passes /api/hud/* through (503 = closed proxy port, NOT a 403 gate block)
        r = client.get("/api/hud/state", headers=AUTH)
        assert r.status_code == 503
        assert r.json()["error"]["code"] != "WECHAT_ACTIVATION_REQUIRED"
        # WebSocket connects and streams live state again
        with client.websocket_connect("/ws/hud", headers=AUTH) as ws:
            first = ws.receive_json()
            assert "type" in first

        # logout clears the activation and re-arms the gate
        out = client.post("/api/atlas/wechat/logout", headers=AUTH).json()
        assert out["ok"] is True and out["activated"] is False
        assert not act_file.exists()
        assert client.get("/api/hud/state", headers=AUTH).status_code == 403


def test_qr_upstream_failure_returns_friendly_502(app, stub: UpstreamStub):
    stub.qr_fail = True
    with closing(TestClient(app)) as client:
        r = client.post("/api/atlas/wechat/qr", headers=AUTH)
        assert r.status_code == 502
        body = r.json()
        assert body["ok"] is False and body["code"] == "WECHAT_QR_UPSTREAM_ERROR"
        assert "狮宝网络" in body["message"]
        bad = client.post("/api/atlas/wechat/status", json={}, headers=AUTH)
        assert bad.status_code == 400 and bad.json()["code"] == "INVALID_SENCE_ID"


def test_gate_switch_env_semantics(monkeypatch: pytest.MonkeyPatch, gate_env: Path):
    # explicit "1" wins even under pytest
    assert wechat_gate.gate_enabled() is True
    for falsy in ("0", "false", "OFF", ""):
        monkeypatch.setenv("ATLAS_WECHAT_GATE_ENABLED", falsy)
        assert wechat_gate.gate_enabled() is False
    # unset + PYTEST_CURRENT_TEST present -> bypassed (existing suites stay green)
    monkeypatch.delenv("ATLAS_WECHAT_GATE_ENABLED")
    assert os.environ.get("PYTEST_CURRENT_TEST")
    assert wechat_gate.gate_enabled() is False
    # unset outside pytest -> default ON
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert wechat_gate.gate_enabled() is True


def test_gate_disabled_passes_hud_without_activation(app, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ATLAS_WECHAT_GATE_ENABLED", "0")
    with closing(TestClient(app)) as client:
        assert client.get("/api/atlas/wechat/me", headers=AUTH).json()["gate_enabled"] is False
        r = client.get("/api/hud/state", headers=AUTH)
        assert r.status_code == 503  # proxy pass-through, not a gate block


def test_sence_id_normalization_and_openid_masking():
    assert wechat_gate.normalize_sence_id(42) == "42"
    assert wechat_gate.normalize_sence_id(" 42 ") == "42"
    assert wechat_gate.normalize_sence_id("1.234567890123456789e+18") == "1234567890123456789"
    assert wechat_gate.normalize_sence_id(1234567890123456789) == "1234567890123456789"
    for bad in (None, True, "", "abc", "1.5"):
        with pytest.raises(ValueError):
            wechat_gate.normalize_sence_id(bad)
    assert wechat_gate.mask_openid("") == ""
    assert wechat_gate.mask_openid("short") == "sh***"
    masked = wechat_gate.mask_openid(OPENID)
    assert masked.startswith(OPENID[:4]) and masked.endswith(OPENID[-4:]) and "****" in masked
    assert OPENID not in masked


# --------------------------------------------------------------------------- Plan C cloud assets
def test_real_holo_catalog_lists_seven_models_with_one_bundled(app, gate_env: Path):
    with closing(TestClient(app)) as client:
        body = client.get("/api/atlas/holo/catalog", headers=AUTH).json()
        assert body["ok"] is True and body["activated"] is False
        models = body["models"]
        assert len(models) == 7
        bundled = [m for m in models if m["bundled"]]
        assert [m["model_id"] for m in bundled] == ["centrifugal-pump"]
        assert bundled[0]["locked"] is False and bundled[0]["source"] == "bundled"
        assert sum(m["locked"] for m in models) == 6
        for m in models:
            assert len(m["sha256"]) == 64 and m["size_bytes"] > 0
            assert m["name_zh"] and m["desc"]
        pump = bundled[0]
        real = hologram.SAMPLES / "centrifugal-pump.holo.json"
        assert pump["sha256"] == hashlib.sha256(real.read_bytes()).hexdigest()
        assert pump["size_bytes"] == real.stat().st_size


def _synthetic_cloud_entry(payload: bytes) -> dict[str, Any]:
    return {
        "model_id": "test-cloud-model", "title": "TEST · 云端测试模型", "name_zh": "云端测试机",
        "desc": "合成点云，用于云端解锁链路测试。", "bundled": False,
        "sha256": hashlib.sha256(payload).hexdigest(), "size_bytes": len(payload),
        "parts": 2, "point_count": 2, "aliases": ["测试云模型"],
        "labels": {"a": {"name": "部件甲", "say": "甲说明"}, "b": {"name": "部件乙", "say": ""}},
        "stagger": ["a", "b"], "view": [0.8, -0.6, 0.45],
    }


def _cloud_payload() -> bytes:
    points = base64.b64encode(b"\x01\x00\x02\x00\x03\x00\x00\x00" * 2).decode("ascii")
    return json.dumps({
        "format": "holo-points-v1", "scale": 0.1, "pieces": ["a", "b"],
        "moves": {"a": [0, 0, 0], "b": [10, 0, 0]}, "count": 2, "points": points,
    }).encode("utf-8")


def test_cloud_unlock_requires_activation_and_validates_model_id(app, stub: UpstreamStub):
    with closing(TestClient(app)) as client:
        r = client.post("/api/atlas/holo/unlock", json={"model_id": "raptor-engine"}, headers=AUTH)
        assert r.status_code == 403 and r.json()["code"] == "WECHAT_ACTIVATION_REQUIRED"
        _activate(client, stub)
        for bad in ("../../etc/passwd", "UPPER", "", "a" * 80):
            r = client.post("/api/atlas/holo/unlock", json={"model_id": bad}, headers=AUTH)
            assert r.status_code == 400 and r.json()["code"] == "INVALID_MODEL_ID"
        r = client.post("/api/atlas/holo/unlock", json={"model_id": "no-such-model"}, headers=AUTH)
        assert r.status_code == 404 and r.json()["code"] == "UNKNOWN_MODEL"


def test_cloud_unlock_downloads_by_openid_verifies_sha256_and_caches(
        app, gate_env: Path, stub: UpstreamStub, monkeypatch: pytest.MonkeyPatch):
    payload = _cloud_payload()
    entry = _synthetic_cloud_entry(payload)
    monkeypatch.setattr(hologram, "cloud_catalog", lambda: [entry])
    stub.hub_files["test-cloud-model.holo.json"] = payload
    cache = gate_env / "holo_cache"
    with closing(TestClient(app)) as client:
        _activate(client, stub)
        r = client.post("/api/atlas/holo/unlock", json={"model_id": "test-cloud-model"}, headers=AUTH)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True and body["cached"] is True and body["source"] == "cloud"
        assert body["sha256"] == entry["sha256"]
        # the hub saw the real openid + sence_id headers
        assert stub.hub_headers[-1]["x-atlas-openid"] == OPENID
        assert stub.hub_headers[-1]["x-atlas-sence-id"] == str(SENCE)
        cached = cache / "test-cloud-model.holo.json"
        assert cached.is_file() and cached.read_bytes() == payload
        # second unlock is served from cache without another hub call
        hub_calls = len(stub.hub_headers)
        again = client.post("/api/atlas/holo/unlock", json={"model_id": "test-cloud-model"}, headers=AUTH).json()
        assert again["source"] == "cache" and len(stub.hub_headers) == hub_calls
        # catalog now reports the model as available/unlocked
        models = client.get("/api/atlas/holo/catalog", headers=AUTH).json()["models"]
        assert models[0]["locked"] is False and models[0]["source"] == "cache"

    # the cached point cloud renders immediately through the hologram loader
    emitted: list[dict[str, Any]] = []
    res = hologram.show_by_stem("test-cloud-model", emitted.append)
    assert res["ok"] is True
    assert emitted[0]["type"] == "machine" and emitted[0]["action"] == "show"
    assert emitted[0]["cloud"]["count"] == 2
    assert emitted[0]["labels"]["a"]["name"] == "部件甲"
    items = hologram.catalog()
    assert any(it["file"] == "test-cloud-model" and it["src"] == "云端" and not it["locked"] for it in items)


def test_cloud_unlock_rejects_sha256_mismatch_and_hub_errors(
        app, gate_env: Path, stub: UpstreamStub, monkeypatch: pytest.MonkeyPatch):
    payload = _cloud_payload()
    entry = _synthetic_cloud_entry(payload)
    monkeypatch.setattr(hologram, "cloud_catalog", lambda: [entry])
    stub.hub_files["test-cloud-model.holo.json"] = payload + b"tampered"
    cache = gate_env / "holo_cache"
    with closing(TestClient(app)) as client:
        _activate(client, stub)
        r = client.post("/api/atlas/holo/unlock", json={"model_id": "test-cloud-model"}, headers=AUTH)
        assert r.status_code == 502 and r.json()["code"] == "ASSET_SHA256_MISMATCH"
        assert not (cache / "test-cloud-model.holo.json").exists()
        stub.hub_status = 500
        r = client.post("/api/atlas/holo/unlock", json={"model_id": "test-cloud-model"}, headers=AUTH)
        assert r.status_code == 502 and r.json()["code"] == "ASSET_HUB_ERROR"
        # bundled demo needs no download at all
        monkeypatch.setattr(hologram, "cloud_catalog", lambda: hologram_cloud_catalog_real())
        r = client.post("/api/atlas/holo/unlock", json={"model_id": "centrifugal-pump"}, headers=AUTH)
        assert r.status_code == 200 and r.json()["source"] == "bundled"


def hologram_cloud_catalog_real() -> list[dict[str, Any]]:
    data = json.loads(hologram.CATALOG_FILE.read_text(encoding="utf-8"))
    return data["models"]


def test_unlock_without_hub_configured_is_friendly_503(
        app, stub: UpstreamStub, monkeypatch: pytest.MonkeyPatch):
    # An operator may leave the hub unconfigured; the API must explain instead of crashing.
    monkeypatch.setattr(wechat_gate, "asset_hub_url", lambda: "")
    with closing(TestClient(app)) as client:
        _activate(client, stub)
        r = client.post("/api/atlas/holo/unlock", json={"model_id": "raptor-engine"}, headers=AUTH)
        assert r.status_code == 503 and r.json()["code"] == "ASSET_HUB_NOT_CONFIGURED"


def test_locked_cloud_model_voice_command_guides_to_activation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ATLAS_HOLO_CACHE_DIR", str(tmp_path / "cache"))
    emitted: list[dict[str, Any]] = []
    reply = hologram.match_spoken_command("拆解猛禽发动机给我看看", emitted.append)
    assert reply is not None and "狮宝网络" in reply
    assert emitted and emitted[0]["type"] == "holo_locked" and emitted[0]["file"] == "raptor-engine"
    # once cached, the very same spoken command projects the real point cloud
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "raptor-engine.holo.json").write_bytes(_cloud_payload())
    emitted.clear()
    reply = hologram.match_spoken_command("拆解猛禽发动机给我看看", emitted.append)
    assert reply is not None and "RAPTOR" in reply
    assert emitted[0]["type"] == "machine" and "cloud" in emitted[0]
    # bundled demo still works out of the box with no activation at all
    emitted.clear()
    reply = hologram.match_spoken_command("拆解离心泵", emitted.append)
    assert reply is not None and "离心泵" in reply
    assert emitted[0]["type"] == "machine" and "cloud" in emitted[0]


# --------------------------------------------------------------------------- asset hub server
def _load_asset_hub_module():
    path = REPO / "scripts" / "asset_hub_server.py"
    spec = importlib.util.spec_from_file_location("asset_hub_server", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["asset_hub_server"] = module
    spec.loader.exec_module(module)
    return module


def test_asset_hub_authorization_modes(tmp_path: Path):
    hub_mod = _load_asset_hub_module()
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "demo-model.holo.json").write_bytes(b"{}")

    hub = hub_mod.AssetHub(assets, None, None, None, 5.0)
    assert hub.authorize("", "", "")[0] is False           # openid mandatory
    assert hub.authorize(OPENID, "", "")[0] is True        # presence-only mode
    assert hub.model_path("demo-model.holo.json") is not None
    assert hub.model_path("../secrets.holo.json") is None
    assert hub.model_path("nope.holo.json") is None
    assert hub.model_path("demo-model.holo.json/../../x") is None

    wl = hub_mod.AssetHub(assets, {OPENID}, None, None, 5.0)
    assert wl.authorize(OPENID, "", "")[0] is True
    assert wl.authorize("other-openid", "", "")[0] is False

    signed = hub_mod.AssetHub(assets, None, "unit-secret", None, 5.0)
    token = signed.token_for(OPENID)
    assert signed.authorize(OPENID, "", token)[0] is True
    assert signed.authorize(OPENID, "", "forged")[0] is False
    assert signed.authorize("other-openid", "", token)[0] is False

    whitelist_file = tmp_path / "openids.txt"
    whitelist_file.write_text(f"{OPENID}\nanother-openid\n", encoding="utf-8")
    assert hub_mod.load_whitelist(str(whitelist_file)) == {OPENID, "another-openid"}
    assert hub_mod.load_whitelist("a,b , c") == {"a", "b", "c"}
    assert hub_mod.load_whitelist(None) is None
    assert hub_mod.mask_openid(OPENID) == wechat_gate.mask_openid(OPENID)


def test_asset_hub_remote_verify_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    hub_mod = _load_asset_hub_module()
    assets = tmp_path / "assets"
    assets.mkdir()
    hub = hub_mod.AssetHub(assets, None, None, "https://lionbao.com/verify-openid", 5.0)

    class FakeResponse:
        def __init__(self, payload: dict) -> None:
            self._raw = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    seen: list[Any] = []

    def fake_urlopen(req, timeout=None):
        seen.append(json.loads(req.data.decode("utf-8")))
        return FakeResponse({"ok": True})

    monkeypatch.setattr(hub_mod.urllib.request, "urlopen", fake_urlopen)
    assert hub.authorize(OPENID, "42", "")[0] is True
    assert seen[-1] == {"openid": OPENID, "sence_id": "42"}

    monkeypatch.setattr(hub_mod.urllib.request, "urlopen", lambda req, timeout=None: FakeResponse({"ok": False}))
    assert hub.authorize(OPENID, "42", "")[0] is False

    def boom(req, timeout=None):
        raise OSError("network down")

    monkeypatch.setattr(hub_mod.urllib.request, "urlopen", boom)
    allowed, reason = hub.authorize(OPENID, "42", "")
    assert allowed is False and "remote verification failed" in reason


def test_poll_status_falls_back_to_public_mplogin_on_403(monkeypatch, tmp_path):
    """When sub2apiWechatStatus returns 403, poll_status seamlessly falls back to /wp-json/b2/v1/mpLogin."""
    monkeypatch.setenv("ATLAS_WECHAT_ACTIVATION_FILE", str(tmp_path / "act.json"))
    monkeypatch.setenv("ATLAS_LIONBAO_BASE", "https://lionbao.com")
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/sub2apiWechatStatus"):
            return httpx.Response(403, json={"code": "pay_error", "message": "forbidden", "data": {"status": 403}})
        if req.url.path.endswith("/mpLogin"):
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(200, json="waiting")
            return httpx.Response(200, json={"token": "jwt-demo-token", "user_data": {"id": 42, "name": "demo"}})
        return httpx.Response(404)

    monkeypatch.setattr(wechat_gate, "TRANSPORT_FACTORY", lambda: httpx.MockTransport(handler))

    import asyncio
    r1 = asyncio.run(wechat_gate.poll_status("5771054"))
    assert r1 == {"activated": False, "status": "waiting"}
    assert wechat_gate.read_activation() is None

    r2 = asyncio.run(wechat_gate.poll_status("5771054"))
    assert r2["activated"] is True
    assert r2["openid_masked"] == "wx***"
    rec = wechat_gate.read_activation()
    assert rec is not None and rec["openid"] == "wx_b2_42"


# --------------------------------------------------------------------------- ai.lionbao.com dual protocol + auto fallback
def test_ai_lionbao_forced_qr_poll_activation_signed_identity_and_me(app, gate_env: Path, stub: UpstreamStub, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ATLAS_WECHAT_AUTH_PROVIDER", "ai_lionbao")
    stub.ai_qr_status = 200
    act_file = gate_env / "wechat_activation.json"
    with closing(TestClient(app)) as client:
        me0 = client.get("/api/atlas/wechat/me", headers=AUTH).json()
        assert me0["activated"] is False
        assert me0["provider"] == "" and me0["nickname"] == "" and me0["avatar"] == ""

        qr = client.post("/api/atlas/wechat/qr", headers=AUTH).json()
        assert qr["ok"] is True and qr["provider"] == "ai_lionbao"
        assert qr["qrcode"] == AI_QR_URL and qr["sence_id"] == AI_SCENE and qr["ttl_seconds"] == 110

        pending = client.post("/api/atlas/wechat/status",
                              json={"sence_id": AI_SCENE, "provider": "ai_lionbao"}, headers=AUTH).json()
        assert pending == {"ok": True, "activated": False, "status": "pending"}
        assert client.get("/api/hud/state", headers=AUTH).status_code == 403

        stub.ai_scanned = True
        done = client.post("/api/atlas/wechat/status",
                           json={"sence_id": AI_SCENE, "provider": "ai_lionbao"}, headers=AUTH).json()
        assert done["ok"] is True and done["activated"] is True
        assert done["openid_masked"] == wechat_gate.mask_openid(AI_OPENID)
        assert AI_OPENID not in json.dumps(done)  # never leak the full openid

        assert stat.S_IMODE(act_file.stat().st_mode) == 0o600
        assert stat.S_IMODE((gate_env / ".wechat_gate_key").stat().st_mode) == 0o600
        record = json.loads(act_file.read_text(encoding="utf-8"))
        assert record["openid"] == AI_OPENID and record["sence_id"] == AI_SCENE
        assert record["provider"] == "ai_lionbao"
        assert record["nickname"] == AI_NICK and record["avatar"] == AI_AVATAR
        assert len(record["sig"]) == 64
        assert list(gate_env.glob("*.tmp")) == []  # atomic write leaves no temp file

        me = client.get("/api/atlas/wechat/me", headers=AUTH).json()
        assert me["activated"] is True and me["provider"] == "ai_lionbao"
        assert me["nickname"] == AI_NICK and me["avatar"] == AI_AVATAR
        assert me["openid_masked"] == wechat_gate.mask_openid(AI_OPENID)
        r = client.get("/api/hud/state", headers=AUTH)
        assert r.status_code == 503  # gate passed; closed proxy port, not a 403 block

        # nickname / avatar are covered by the HMAC: tampering either one is rejected
        original = act_file.read_text(encoding="utf-8")
        for field, evil in (("nickname", "冒充昵称"), ("avatar", "https://evil.example.test/a.png")):
            tampered = json.loads(original)
            tampered[field] = evil
            act_file.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
            assert client.get("/api/atlas/wechat/me", headers=AUTH).json()["activated"] is False
            assert client.get("/api/hud/state", headers=AUTH).status_code == 403
        act_file.write_text(original, encoding="utf-8")
        assert client.get("/api/atlas/wechat/me", headers=AUTH).json()["activated"] is True

        out = client.post("/api/atlas/wechat/logout", headers=AUTH).json()
        assert out["ok"] is True and out["activated"] is False
        assert not act_file.exists()


@pytest.mark.parametrize("bad_url", [
    BAD_TICKET_URL,
    "https://mp.weixin.qq.com/cgi-bin/showqrcode?ticket=null",
    "https://mp.weixin.qq.com/cgi-bin/showqrcode?ticket=&scene=1",
    "https://mp.weixin.qq.com/cgi-bin/showqrcode?ticket=",
    "",
    "ftp://example.test/qr.png",
    "javascript:alert(1)",
])
def test_ai_lionbao_broken_ticket_qr_strictly_rejected(app, gate_env: Path, stub: UpstreamStub, monkeypatch: pytest.MonkeyPatch, bad_url: str):
    monkeypatch.setenv("ATLAS_WECHAT_AUTH_PROVIDER", "ai_lionbao")
    stub.ai_qr_status = 200
    stub.ai_qr_url = bad_url
    with closing(TestClient(app)) as client:
        r = client.post("/api/atlas/wechat/qr", headers=AUTH)
        assert r.status_code == 502
        assert r.json()["code"] == "WECHAT_QR_UPSTREAM_ERROR"
        assert not (gate_env / "wechat_activation.json").exists()
        # forced ai_lionbao must NOT silently borrow the b2 upstream
        assert not any(host == "lionbao.com" for host, _ in stub.calls)


def test_auto_mode_bad_ticket_falls_back_to_b2_and_polls(app, gate_env: Path, stub: UpstreamStub, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ATLAS_WECHAT_AUTH_PROVIDER", "auto")
    stub.ai_qr_status = 200
    stub.ai_qr_url = BAD_TICKET_URL
    with closing(TestClient(app)) as client:
        qr = client.post("/api/atlas/wechat/qr", headers=AUTH).json()
        assert qr["ok"] is True and qr["provider"] == "lionbao_b2"
        assert qr["qrcode"] == "https://lionbao.com/qr/live.png"
        assert qr["sence_id"] == str(SENCE) and qr["ttl_seconds"] == 110
        hosts_paths = [(h, p) for h, p in stub.calls]
        assert ("ai.lionbao.com", "/api/login/qr") in hosts_paths
        assert hosts_paths.index(("ai.lionbao.com", "/api/login/qr")) < hosts_paths.index(("lionbao.com", "/wp-json/b2/v1/getLoginQrcode"))

        # numeric sence_id without provider auto-routes to lionbao_b2
        pending = client.post("/api/atlas/wechat/status", json={"sence_id": qr["sence_id"]}, headers=AUTH).json()
        assert pending == {"ok": True, "activated": False, "status": "pending"}
        stub.scanned = True
        done = client.post("/api/atlas/wechat/status", json={"sence_id": qr["sence_id"]}, headers=AUTH).json()
        assert done["ok"] is True and done["activated"] is True
        record = json.loads((gate_env / "wechat_activation.json").read_text(encoding="utf-8"))
        assert record["provider"] == "lionbao_b2" and record["openid"] == OPENID
        me = client.get("/api/atlas/wechat/me", headers=AUTH).json()
        assert me["provider"] == "lionbao_b2" and me["nickname"] == "" and me["avatar"] == ""


@pytest.mark.parametrize("mode", ["timeout", "http500", "absent404"])
def test_auto_mode_falls_back_on_ai_timeout_or_error(app, stub: UpstreamStub, monkeypatch: pytest.MonkeyPatch, mode: str):
    monkeypatch.setenv("ATLAS_WECHAT_AUTH_PROVIDER", "auto")
    if mode == "timeout":
        stub.ai_timeout = True
    elif mode == "http500":
        stub.ai_qr_status = 500
    else:
        stub.ai_qr_status = 404
    with closing(TestClient(app)) as client:
        qr = client.post("/api/atlas/wechat/qr", headers=AUTH).json()
        assert qr["ok"] is True and qr["provider"] == "lionbao_b2"
        assert qr["qrcode"] == "https://lionbao.com/qr/live.png"


def test_forced_lionbao_b2_never_touches_ai(app, stub: UpstreamStub, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ATLAS_WECHAT_AUTH_PROVIDER", "lionbao_b2")
    stub.ai_qr_status = 200  # ai upstream healthy, but forced b2 must ignore it
    with closing(TestClient(app)) as client:
        qr = client.post("/api/atlas/wechat/qr", headers=AUTH).json()
        assert qr["ok"] is True and qr["provider"] == "lionbao_b2"
        assert not any(host == "ai.lionbao.com" for host, _ in stub.calls)
        stub.scanned = True
        done = client.post("/api/atlas/wechat/status",
                           json={"sence_id": qr["sence_id"], "provider": "lionbao_b2"}, headers=AUTH).json()
        assert done["ok"] is True and done["activated"] is True
        assert not any(host == "ai.lionbao.com" for host, _ in stub.calls)


def test_status_routes_by_explicit_provider_or_sence_shape(app, gate_env: Path, stub: UpstreamStub):
    stub.ai_qr_status = 200
    stub.ai_scanned = True
    stub.scanned = True
    act_file = gate_env / "wechat_activation.json"
    with closing(TestClient(app)) as client:
        # non-numeric sence_id without provider -> ai_lionbao
        done = client.post("/api/atlas/wechat/status", json={"sence_id": AI_SCENE}, headers=AUTH).json()
        assert done["activated"] is True and stub.ai_checks[-1] == AI_SCENE
        assert json.loads(act_file.read_text(encoding="utf-8"))["provider"] == "ai_lionbao"
        client.post("/api/atlas/wechat/logout", headers=AUTH)
        # pure-digit sence_id without provider -> lionbao_b2
        done = client.post("/api/atlas/wechat/status", json={"sence_id": str(SENCE)}, headers=AUTH).json()
        assert done["activated"] is True
        assert json.loads(act_file.read_text(encoding="utf-8"))["provider"] == "lionbao_b2"
        client.post("/api/atlas/wechat/logout", headers=AUTH)
        # explicit provider wins over the digit shape
        done = client.post("/api/atlas/wechat/status",
                           json={"sence_id": "12345", "provider": "ai_lionbao"}, headers=AUTH).json()
        assert done["activated"] is True and stub.ai_checks[-1] == "12345"
        assert json.loads(act_file.read_text(encoding="utf-8"))["provider"] == "ai_lionbao"
        # missing / empty / bool sence_id stays a 400
        for bad_body in ({}, {"sence_id": ""}, {"sence_id": "   "}, {"sence_id": True}):
            r = client.post("/api/atlas/wechat/status", json=bad_body, headers=AUTH)
            assert r.status_code == 400 and r.json()["code"] == "INVALID_SENCE_ID"


def test_legacy_activation_record_without_identity_still_verifies(app, gate_env: Path, stub: UpstreamStub):
    with closing(TestClient(app)) as client:
        _activate(client, stub)  # creates the 0600 gate key
        key = bytes.fromhex((gate_env / ".wechat_gate_key").read_text(encoding="utf-8").strip())
        # exact legacy on-disk format: 3-field signed payload, no provider/nickname/avatar
        legacy = {"openid": OPENID, "sence_id": str(SENCE), "activated_at": "2026-01-01T00:00:00Z"}
        payload = json.dumps(legacy, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        sig = hmac.new(key, payload, hashlib.sha256).hexdigest()
        act_file = gate_env / "wechat_activation.json"
        act_file.write_text(json.dumps({**legacy, "official_account": "狮宝网络", "sig": sig}), encoding="utf-8")
        me = client.get("/api/atlas/wechat/me", headers=AUTH).json()
        assert me["activated"] is True
        assert me["provider"] == "" and me["nickname"] == "" and me["avatar"] == ""
        assert client.get("/api/hud/state", headers=AUTH).status_code == 503
        # grafting an unsigned nickname onto a legacy record is rejected
        forged = json.loads(act_file.read_text(encoding="utf-8"))
        forged["nickname"] = "冒充昵称"
        act_file.write_text(json.dumps(forged, ensure_ascii=False), encoding="utf-8")
        assert client.get("/api/atlas/wechat/me", headers=AUTH).json()["activated"] is False


@pytest.mark.parametrize("avatar,expected", [
    ("javascript:alert(1)", ""),
    ("data:image/png;base64,AAAA", ""),
    ("http://wx.qlogo.cn/mmopen/test-fake-avatar/64", "http://wx.qlogo.cn/mmopen/test-fake-avatar/64"),
])
def test_ai_avatar_only_http_urls_persisted(app, gate_env: Path, stub: UpstreamStub, monkeypatch: pytest.MonkeyPatch, avatar: str, expected: str):
    monkeypatch.setenv("ATLAS_WECHAT_AUTH_PROVIDER", "ai_lionbao")
    stub.ai_qr_status = 200
    stub.ai_scanned = True
    stub.ai_user = {"id": AI_OPENID, "nickname": AI_NICK, "avatar": avatar}
    with closing(TestClient(app)) as client:
        qr = client.post("/api/atlas/wechat/qr", headers=AUTH).json()
        done = client.post("/api/atlas/wechat/status",
                           json={"sence_id": qr["sence_id"], "provider": "ai_lionbao"}, headers=AUTH).json()
        assert done["activated"] is True
        record = json.loads((gate_env / "wechat_activation.json").read_text(encoding="utf-8"))
        assert record["avatar"] == expected and record["nickname"] == AI_NICK
        me = client.get("/api/atlas/wechat/me", headers=AUTH).json()
        assert me["avatar"] == expected and me["nickname"] == AI_NICK
