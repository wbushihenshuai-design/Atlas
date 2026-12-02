"""$1 trial-key redemption chain — server-verified, browser-zero-trust coverage.

Upstream lionbao.com trial endpoints are stubbed with httpx.MockTransport through
the wechat_gate.TRANSPORT_FACTORY seam — no real network, no real keys. The model
probe uses the same fake gateway as test_setup.py. Covers: need-scan, need-click,
upstream-not-deployed degradation, tampered activation rejection, browser forgery
ignored, managed LLM_API_KEY read-only, claim -> probe -> 0600 atomic save ->
restart effect, unsafe base_url rejection, and issuer idempotency.
"""
from __future__ import annotations

import importlib.util
import json
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.hud import setup_store, wechat_gate
from services.hud.setup_api import create_router, create_trial_router
from services.hud.slim_plugins import SlimPluginHub
from services.model.gateway import ConnectionProbe, ProviderConfig

REPO = Path(__file__).resolve().parents[3]
OPENID = "oX9z_trial_test_openid_0123456789"
SENCE = "1234567890123456789"
TRIAL_KEY = ("sk-" + "trial-abcdef1234567890")
MASKED = TRIAL_KEY[:4] + "****" + TRIAL_KEY[-4:]
RELAY = "https://relay.example.test/v1"
KEY_PAYLOAD = {"ok": True, "base_url": RELAY, "api_key": TRIAL_KEY, "model": "trial-model", "quota_usd": 1.0}
STATUS_PATH = "/wp-json/b2/v1/atlasTrialStatus"
CLAIM_PATH = "/wp-json/b2/v1/atlasTrialClaim"


class Gateway:
    fail = False

    async def probe_connection(self, cfg):
        return ConnectionProbe(not self.fail, not self.fail, not self.fail, cfg.model, 1)

    async def stream_chat(self, cfg, messages, tools):
        yield {"type": "delta", "text": "你好，我是 Atlas。"}


class Core:
    def __init__(self):
        self.model_gateway = Gateway()
        self.tools = SimpleNamespace(plugins=SlimPluginHub())

    def provider_config(self):
        return setup_store.saved_provider() or ProviderConfig("custom", "https://example.test/v1", "example", "")


class TrialStub:
    """Stubs atlasTrialStatus / atlasTrialClaim, recording every upstream call."""

    def __init__(self):
        self.clicked = False
        self.claimed = False
        self.status_mode = "ok"
        self.claim_mode = "ok"
        self.key_payload = dict(KEY_PAYLOAD)
        self.calls: list[str] = []
        self.payloads: list[dict] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        self.calls.append(path)
        self.payloads.append(json.loads(req.content) if req.content else {})
        if path == STATUS_PATH:
            if self.status_mode == "not_deployed":
                return httpx.Response(404, text="no such endpoint")
            if self.status_mode == "unreachable":
                raise httpx.ConnectError("boom", request=req)
            return httpx.Response(200, json={"ok": True, "miniprogram_clicked": self.clicked,
                                             "claimed": self.claimed, "quota_usd": 1.0})
        if path == CLAIM_PATH:
            if self.claim_mode == "need_click":
                return httpx.Response(403, json={"ok": False, "code": "MINIPROGRAM_CLICK_REQUIRED", "message": "click first"})
            if self.claim_mode == "already":
                return httpx.Response(409, json={"ok": False, "code": "ALREADY_CLAIMED", "message": "already claimed"})
            if self.claim_mode == "not_deployed":
                return httpx.Response(501, text="not implemented")
            if self.claim_mode == "unreachable":
                raise httpx.ConnectError("boom", request=req)
            if self.claim_mode == "bad_payload":
                return httpx.Response(200, json={"ok": True, "base_url": RELAY})
            if self.claim_mode == "metadata":
                return httpx.Response(200, json=self.key_payload | {"base_url": "http://169.254.169.254/latest/meta-data"})
            if self.claim_mode == "metadata_v6":
                return httpx.Response(200, json=self.key_payload | {"base_url": "http://[fd00:ec2::254]/v1"})
            if self.claim_mode == "metadata_mapped":
                return httpx.Response(200, json=self.key_payload | {"base_url": "http://[::ffff:169.254.169.254]/v1"})
            if self.claim_mode == "link_local":
                return httpx.Response(200, json=self.key_payload | {"base_url": "http://169.254.10.10/v1"})
            if self.claim_mode == "loopback":
                return httpx.Response(200, json=self.key_payload | {"base_url": "http://127.0.0.1:11434/v1"})
            self.claimed = True
            return httpx.Response(200, json=self.key_payload)
        return httpx.Response(404, text="unexpected upstream call")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_SETUP_FILE", str(tmp_path / "setup.json"))
    monkeypatch.setenv("ATLAS_WECHAT_ACTIVATION_FILE", str(tmp_path / "wechat_activation.json"))
    monkeypatch.setenv("ATLAS_TRIAL_STATUS_URL", "https://lionbao.com" + STATUS_PATH)
    monkeypatch.setenv("ATLAS_TRIAL_CLAIM_URL", "https://lionbao.com" + CLAIM_PATH)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    return tmp_path


@pytest.fixture()
def stub(monkeypatch):
    s = TrialStub()
    monkeypatch.setattr(wechat_gate, "TRANSPORT_FACTORY", lambda: httpx.MockTransport(s.handler))
    return s


@pytest.fixture()
def host(env, stub):
    core = Core()
    app = FastAPI()
    bridge = SimpleNamespace(slim_core=core, voiceprint=SimpleNamespace(status_dict=lambda: {"enrolled": False}))
    app.include_router(create_router(bridge))
    app.include_router(create_trial_router(bridge))
    with TestClient(app) as client:
        yield client, core


def _activate():
    wechat_gate.write_activation(OPENID, SENCE)


# --------------------------------------------------------------------------- status ladder
def test_status_need_wechat_scan(host, stub):
    client, _ = host
    body = client.get("/api/hud/setup/trial/status").json()
    assert body == {"ok": True, "step": "need_wechat_scan", "wechat_activated": False,
                    "miniprogram_clicked": False, "claimed": False,
                    "official_account": "狮宝网络", "miniprogram": "狮子的宝"}
    assert stub.calls == []  # no upstream traffic before a signed activation exists


def test_status_need_miniprogram_click(host, stub):
    client, _ = host
    _activate()
    body = client.get("/api/hud/setup/trial/status").json()
    assert body["ok"] is True and body["step"] == "need_miniprogram_click"
    assert body["wechat_activated"] is True and body["miniprogram_clicked"] is False
    assert body["miniprogram"] == "狮子的宝" and "狮子的宝" in body["message"]
    assert stub.payloads[-1] == {"openid": OPENID, "sence_id": SENCE, "product": "atlas"}


def test_status_ready_to_claim(host, stub):
    client, _ = host
    _activate()
    stub.clicked = True
    body = client.get("/api/hud/setup/trial/status").json()
    assert body["step"] == "ready_to_claim" and body["miniprogram_clicked"] is True
    assert body["claimed"] is False and body["quota_usd"] == 1.0


@pytest.mark.parametrize("mode", ["not_deployed", "unreachable"])
def test_status_upstream_not_ready_degrades_honestly(host, stub, mode):
    client, _ = host
    _activate()
    stub.status_mode = mode
    body = client.get("/api/hud/setup/trial/status").json()
    assert body["ok"] is True and body["step"] == "service_unavailable"
    assert body["wechat_activated"] is True
    assert body["message"] == "体验额度接口暂未就绪，可先手动填入自己的大模型 API Key"


def test_setup_status_reports_trial_available(host):
    client, _ = host
    assert client.get("/api/atlas/setup").json()["trial"]["status"] == "available"


# --------------------------------------------------------------------------- activation trust boundary
def test_claim_without_scan_is_rejected(host, stub):
    client, _ = host
    r = client.post("/api/hud/setup/trial/claim", json={})
    assert r.status_code == 403
    assert r.json()["code"] == "WECHAT_ACTIVATION_REQUIRED"
    assert stub.calls == []
    assert not setup_store.path().exists()


def test_tampered_activation_file_is_rejected(host, stub, env):
    client, _ = host
    _activate()
    record = json.loads(wechat_gate.activation_path().read_text())
    record["openid"] = "oX9z_forged_openid"  # keep the old signature
    wechat_gate.activation_path().write_text(json.dumps(record))
    assert client.get("/api/hud/setup/trial/status").json()["step"] == "need_wechat_scan"
    assert client.post("/api/hud/setup/trial/claim", json={}).status_code == 403
    # A hand-written fake without any valid signature is equally useless.
    wechat_gate.activation_path().write_text(json.dumps(
        {"openid": OPENID, "sence_id": SENCE, "activated_at": "2026-01-01T00:00:00Z", "sig": "0" * 64}))
    assert client.post("/api/hud/setup/trial/claim", json={}).status_code == 403
    assert stub.calls == []


# --------------------------------------------------------------------------- claim business codes
def test_claim_need_click_passes_chinese_hint(host, stub):
    client, _ = host
    _activate()
    stub.claim_mode = "need_click"
    r = client.post("/api/hud/setup/trial/claim", json={})
    assert r.status_code == 403
    assert "狮子的宝" in r.json()["message"]
    assert not setup_store.path().exists()


def test_claim_already_claimed_passes_chinese_hint(host, stub):
    client, _ = host
    _activate()
    stub.claim_mode = "already"
    r = client.post("/api/hud/setup/trial/claim", json={})
    assert r.status_code == 409
    assert "限领 1 次" in r.json()["message"]


@pytest.mark.parametrize("mode", ["not_deployed", "unreachable"])
def test_claim_upstream_not_ready_degrades_honestly(host, stub, mode):
    client, _ = host
    _activate()
    stub.claim_mode = mode
    r = client.post("/api/hud/setup/trial/claim", json={})
    assert r.status_code == 503
    assert "手动填入" in r.json()["message"]
    assert not setup_store.path().exists()


def test_claim_incomplete_upstream_payload_saves_nothing(host, stub):
    client, _ = host
    _activate()
    stub.claim_mode = "bad_payload"
    r = client.post("/api/hud/setup/trial/claim", json={})
    assert r.status_code == 502 and r.json()["code"] == "TRIAL_BAD_UPSTREAM"
    assert not setup_store.path().exists()


# --------------------------------------------------------------------------- browser zero-trust
def test_claim_ignores_browser_forged_identity_and_quota(host, stub):
    client, _ = host
    _activate()
    stub.clicked = True
    forged = {"openid": "oX9z_forged", "sence_id": "1", "api_key": "sk-evil",
              "base_url": "https://evil.test/v1", "model": "evil", "quota": 9999}
    r = client.post("/api/hud/setup/trial/claim", json=forged)
    assert r.status_code == 200
    # Upstream saw ONLY the server-side signed identity, never the browser payload.
    assert stub.payloads[-1] == {"openid": OPENID, "sence_id": SENCE, "product": "atlas"}
    saved = setup_store.read()["provider"]
    assert saved["base_url"] == RELAY and saved["api_key"] == TRIAL_KEY and saved["model"] == "trial-model"
    assert r.json()["api_key_masked"] == MASKED
    assert TRIAL_KEY not in r.text and "sk-evil" not in r.text and "evil.test" not in r.text


def test_managed_llm_api_key_is_readonly_and_rejected_before_upstream(host, stub, monkeypatch):
    client, _ = host
    _activate()
    stub.clicked = True
    monkeypatch.setenv("LLM_API_KEY", ("sk-" + "deployment-managed"))
    r = client.post("/api/hud/setup/trial/claim", json={})
    assert r.status_code == 409 and r.json()["code"] == "MANAGED_MODEL"
    assert "部署环境管理" in r.json()["message"]
    assert CLAIM_PATH not in stub.calls  # the one-time claim is never consumed
    assert not setup_store.path().exists()


# --------------------------------------------------------------------------- safe base_url policy
@pytest.mark.parametrize("mode", ["metadata", "metadata_v6", "metadata_mapped", "link_local"])
def test_claim_rejects_dangerous_base_url(host, stub, mode):
    client, _ = host
    _activate()
    stub.claim_mode = mode
    r = client.post("/api/hud/setup/trial/claim", json={})
    assert r.status_code == 422 and r.json()["code"] == "TRIAL_UNSAFE_BASE_URL"
    assert not setup_store.path().exists()


def test_claim_allows_loopback_relay(host, stub):
    client, _ = host
    _activate()
    stub.claim_mode = "loopback"
    r = client.post("/api/hud/setup/trial/claim", json={})
    assert r.status_code == 200 and r.json()["saved"] is True
    assert setup_store.read()["provider"]["base_url"] == "http://127.0.0.1:11434/v1"


# --------------------------------------------------------------------------- happy path: probe -> 0600 atomic save -> restart
def test_claim_success_probes_saves_0600_and_survives_restart(host, stub):
    client, _ = host
    _activate()
    stub.clicked = True
    r = client.post("/api/hud/setup/trial/claim", json={})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["saved"] is True
    assert body["api_key_masked"] == MASKED and body["base_url"] == RELAY
    assert body["model"] == "trial-model" and body["quota_usd"] == 1.0
    assert body["chat_ok"] is True
    assert TRIAL_KEY not in r.text
    assert stat.S_IMODE(setup_store.path().stat().st_mode) == 0o600
    # A brand-new core (service restart) reads the saved trial provider.
    fresh = Core().provider_config()
    assert fresh.api_key == TRIAL_KEY and fresh.base_url == RELAY and fresh.model == "trial-model"
    status = client.get("/api/atlas/setup").json()
    assert status["configured"] is True and TRIAL_KEY not in json.dumps(status)


def test_claim_probe_failure_keeps_previous_working_config(host, stub):
    client, core = host
    manual = {"base_url": "https://example.test/v1", "model": "example", "api_key": "secret-key"}
    assert client.post("/api/atlas/setup/model/save", json=manual).status_code == 200
    _activate()
    stub.clicked = True
    core.model_gateway.fail = True
    r = client.post("/api/hud/setup/trial/claim", json={})
    assert r.status_code == 422
    assert Core().provider_config().api_key == "secret-key"  # old config kept


def test_claim_cross_origin_and_form_posts_rejected(host, stub):
    client, _ = host
    _activate()
    assert client.post("/api/hud/setup/trial/claim", json={},
                       headers={"Origin": "https://untrusted.test"}).status_code == 403
    assert client.post("/api/hud/setup/trial/claim", data={"openid": OPENID}).status_code == 415


# --------------------------------------------------------------------------- host mounting
def test_trial_routes_mounted_in_workbench(env, stub, monkeypatch):
    from deploy.compose import serve_workbench as module

    dist = env / "web-dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>trial-test</title>", encoding="utf-8")
    monkeypatch.setattr(module, "TOKEN", "trial-test-token")
    monkeypatch.setattr(module, "DIST", dist)
    monkeypatch.setattr(module, "GATEWAY", "http://127.0.0.1:9")
    monkeypatch.setenv("ATLAS_WECHAT_REQUIRE_HUD", "0")
    monkeypatch.setenv("ATLAS_WECHAT_GATE_ENABLED", "1")

    async def fake_probe(self, cfg):
        return ConnectionProbe(True, True, True, cfg.model, 1)

    monkeypatch.setattr("services.model.gateway.ModelGateway.probe_connection", fake_probe)
    import base64
    auth = {"Authorization": "Basic " + base64.b64encode(b"jarvis:trial-test-token").decode()}
    app = module.create_app()
    with TestClient(app) as client:
        body = client.get("/api/hud/setup/trial/status", headers=auth).json()
        assert body["step"] == "need_wechat_scan"
        _activate()
        stub.clicked = True
        assert client.get("/api/hud/setup/trial/status", headers=auth).json()["step"] == "ready_to_claim"
        r = client.post("/api/hud/setup/trial/claim", json={}, headers=auth)
        assert r.status_code == 200 and r.json()["saved"] is True


# --------------------------------------------------------------------------- reference issuer idempotency
def _load_issuer_module():
    path = REPO / "scripts" / "trial_issuer_example.py"
    spec = importlib.util.spec_from_file_location("trial_issuer_example", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["trial_issuer_example"] = module
    spec.loader.exec_module(module)
    return module


def test_issuer_one_claim_per_openid_and_quota_cap(tmp_path, monkeypatch):
    issuer_mod = _load_issuer_module()
    calls = []

    def fake_upstream(openid, quota):
        calls.append((openid, quota))
        return {"base_url": RELAY, "api_key": TRIAL_KEY, "model": "trial-model"}

    monkeypatch.setattr(issuer_mod, "UPSTREAM_CALL", fake_upstream)
    ledger = issuer_mod.Ledger(tmp_path / "ledger.sqlite3")
    issuer = issuer_mod.Issuer(ledger, 1.0, "admin-test")
    try:
        assert issuer.status(OPENID)["miniprogram_clicked"] is False
        status, payload = issuer.claim(OPENID, SENCE)
        assert status == 403 and payload["code"] == "MINIPROGRAM_CLICK_REQUIRED"
        ledger.mark_clicked(OPENID)
        status, payload = issuer.claim(OPENID, SENCE)
        assert status == 200 and payload["api_key"] == TRIAL_KEY and payload["quota_usd"] == 1.0
        assert calls == [(OPENID, 1.0)]
        status, payload = issuer.claim(OPENID, SENCE)
        assert status == 409 and payload["code"] == "ALREADY_CLAIMED"
        assert len(calls) == 1  # repeat claim never mints a second upstream key
        assert issuer.status(OPENID)["claimed"] is True
        assert stat.S_IMODE((tmp_path / "ledger.sqlite3").stat().st_mode) == 0o600
    finally:
        ledger.close()
    reopened = issuer_mod.Ledger(tmp_path / "ledger.sqlite3")
    try:
        assert reopened.claimed(OPENID) and reopened.clicked(OPENID)
    finally:
        reopened.close()


def test_issuer_ledger_race_safe_double_claim(tmp_path, monkeypatch):
    issuer_mod = _load_issuer_module()
    monkeypatch.setattr(issuer_mod, "UPSTREAM_CALL",
                        lambda openid, quota: {"base_url": RELAY, "api_key": TRIAL_KEY, "model": "trial-model"})
    ledger = issuer_mod.Ledger(tmp_path / "ledger.sqlite3")
    try:
        ledger.mark_clicked(OPENID)
        assert ledger.record_claim(OPENID, SENCE, TRIAL_KEY, RELAY, "trial-model", 1.0) is True
        assert ledger.record_claim(OPENID, SENCE, TRIAL_KEY, RELAY, "trial-model", 1.0) is False
    finally:
        ledger.close()
