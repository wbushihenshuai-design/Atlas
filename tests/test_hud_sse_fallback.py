"""Same-origin HTTPS SSE + POST fallback for /ws/hud, plus self-signed cert polish.

On self-signed HTTPS, Chrome/Edge/Safari reject `wss://` with close code 1006 before
the Upgrade request even leaves the browser, while `https://` fetch + EventSource keep
working after "Proceed (unsafe)". These tests prove the fallback twins (/api/hud/stream
+ /api/hud/send) behave exactly like the WebSocket, stay behind both auth gates, and
that the downloadable cert is the public half only (KeyUsage + serverAuth EKU).

Everything runs in-process (TestClient): no socket, no LLM network call (LLM_API_KEY is
removed so the slim brain fails fast offline), no live weather fetch.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID
from fastapi.testclient import TestClient

TOKEN = "sse-fallback-test-token"


def _auth() -> dict[str, str]:
    raw = base64.b64encode(f"jarvis:{TOKEN}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {raw}"}


def _frames(lines, until, limit: int = 200) -> list[dict]:
    """Collect SSE `data:` frames from a shared line iterator until `until(frames)` is true."""
    frames: list[dict] = []
    for line in lines:
        if line.startswith("data: "):
            frames.append(json.loads(line[len("data: "):]))
            if until(frames):
                break
        if len(frames) >= limit:
            break
    return frames


_HANDSHAKE = {"listen", "voiceprint_status", "brain", "llm", "agents", "schedule"}


@pytest.fixture()
def make_workbench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from deploy.compose import serve_workbench as module
    from services.hud import schedule_weather

    dist = tmp_path / "web-dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>workbench</title>", encoding="utf-8")
    monkeypatch.setattr(module, "TOKEN", TOKEN)
    monkeypatch.setattr(module, "DIST", dist)
    monkeypatch.setattr(module, "REPO", tmp_path)  # cert download reads <repo>/data/tls
    monkeypatch.delenv("ATLAS_WORKBENCH_TRUST_SUBNETS", raising=False)
    monkeypatch.delenv("ATLAS_WECHAT_REQUIRE_HUD", raising=False)
    monkeypatch.delenv("ATLAS_WECHAT_GATE_ENABLED", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.setenv("ATLAS_WECHAT_ACTIVATION_FILE", str(tmp_path / "wechat_activation.json"))
    monkeypatch.setenv("ATLAS_HOLO_CACHE_DIR", str(tmp_path / "holo-cache"))
    monkeypatch.setenv("ATLAS_DATA_SERVICES_ROOT", str(tmp_path / "data-services"))
    # Never read the deployment's saved provider (real credentials): stay fully offline.
    monkeypatch.setenv("ATLAS_SETUP_FILE", str(tmp_path / "setup.json"))

    async def _no_weather() -> None:
        return None

    monkeypatch.setattr(schedule_weather, "fetch_live_weather", _no_weather)

    clients: list[TestClient] = []

    def _make(gated: bool = False) -> TestClient:
        if gated:
            monkeypatch.setenv("ATLAS_WECHAT_GATE_ENABLED", "1")
            monkeypatch.setenv("ATLAS_WECHAT_REQUIRE_HUD", "1")
        # Context manager = ONE shared portal loop: tasks spawned by /api/hud/send
        # (brain runs) must outlive the POST request and reach the SSE stream.
        client = TestClient(module.create_app(), raise_server_exceptions=False)
        client.__enter__()
        clients.append(client)
        return client

    yield _make
    for client in clients:
        client.__exit__(None, None, None)


def test_sse_stream_sends_ready_then_full_initial_handshake(make_workbench) -> None:
    client = make_workbench()  # fixture owns the portal lifecycle
    bridge = client.app.state.hud_bridge
    with client.stream("GET", "/api/hud/stream", headers=_auth()) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert resp.headers["cache-control"] == "no-cache"
        assert resp.headers["x-accel-buffering"] == "no"
        lines = resp.iter_lines()  # hold the ref: GC of the iterator would close the stream
        frames = _frames(lines, lambda fs: _HANDSHAKE <= {f.get("type") for f in fs})
        assert frames[0]["type"] == "sse_ready"
        client_id = frames[0]["client_id"]
        assert len(client_id) >= 16
        assert _HANDSHAKE <= {f["type"] for f in frames}
        assert client_id in bridge._sse_clients  # registered while streaming
    # Disconnect cleanup (generator finally) is exercised against real uvicorn in the
    # Playwright gate: TestClient never signals http.disconnect to a live SSE app task.
    assert client_id  # stream closed cleanly without raising


def test_sse_send_dispatches_text_and_listen_and_broadcasts_back(make_workbench) -> None:
    client = make_workbench()  # fixture owns the portal lifecycle
    with client.stream("GET", "/api/hud/stream", headers=_auth()) as resp:
        lines = resp.iter_lines()
        ready = _frames(lines, lambda fs: fs[0]["type"] == "sse_ready" and len(fs) >= 2)
        client_id = ready[0]["client_id"]
        _frames(lines, lambda fs: any(f.get("type") == "schedule" for f in fs))

        # listen: real dispatch -> broadcast back over the SAME SSE stream
        r = client.post("/api/hud/send", headers=_auth(),
                        json={"client_id": client_id, "payload": {"type": "listen", "on": False}})
        assert r.status_code == 200 and r.json() == {"ok": True}
        seen = _frames(lines, lambda fs: any(f.get("type") == "listen" and f.get("on") is False for f in fs))
        assert any(f == {"type": "listen", "on": False} for f in seen)

        # text: real dispatch -> thinking state + streamed reply frame (offline brain fallback)
        r = client.post("/api/hud/send", headers=_auth(),
                        json={"client_id": client_id, "payload": {"type": "text", "text": "你好", "tts": False}})
        assert r.status_code == 200 and r.json() == {"ok": True}
        seen = _frames(lines, lambda fs: any(f.get("type") == "jarvis_stream" and f.get("done") for f in fs))
        assert any(f.get("type") == "state" and f.get("state") == "thinking" for f in seen)
        assert any(f.get("type") == "jarvis_stream" and f.get("done") for f in seen)
        # offline brain: the streamed reply must be the local fallback, never a real LLM turn
        reply = "".join(f.get("delta") or "" for f in seen if f.get("type") == "jarvis_stream")
        assert "连接大脑异常" in reply, reply

        # raw message dict (payload omitted) + unknown client_id: ephemeral sink,
        # first message never fails and broadcasts still reach the live stream.
        r = client.post("/api/hud/send", headers=_auth(), json={"type": "listen", "on": True})
        assert r.status_code == 200 and r.json() == {"ok": True}
        seen = _frames(lines, lambda fs: any(f.get("type") == "listen" and f.get("on") is True for f in fs))
        assert any(f == {"type": "listen", "on": True} for f in seen)

        # trust-boundary validation stays fail-closed
        assert client.post("/api/hud/send", headers=_auth(), json={"no_type": 1}).status_code == 400
        assert client.post("/api/hud/send", headers=_auth(), content=b"{not json").status_code == 400


def test_sse_routes_require_basic_auth(make_workbench) -> None:
    client = make_workbench()  # fixture owns the portal lifecycle
    assert client.get("/api/hud/stream").status_code == 401
    assert client.post("/api/hud/send", json={"type": "listen", "on": True}).status_code == 401


def test_wechat_gate_blocks_sse_routes_when_unactivated(make_workbench) -> None:
    client = make_workbench(gated=True)
    for method, path in (("GET", "/api/hud/stream"), ("POST", "/api/hud/send")):
        r = client.request(method, path, headers=_auth(),
                           json={"type": "listen", "on": True} if method == "POST" else None)
        assert r.status_code == 403, (path, r.status_code, r.text)
        assert r.json()["code"] == "WECHAT_ACTIVATION_REQUIRED"
    # the gate is /api/hud/*-specific: the cert surface still answers (404 = no cert yet)
    assert client.get("/api/atlas/tls/cert", headers=_auth()).status_code == 404


def test_tls_cert_download_serves_public_pem_only(make_workbench, tmp_path: Path) -> None:
    from services.hud import tls_helper

    client = make_workbench()  # fixture owns the portal lifecycle
    missing = client.get("/api/atlas/tls/cert", headers=_auth())
    assert missing.status_code == 404
    assert missing.json()["error"] == "TLS_CERT_NOT_FOUND"

    cert_path, key_path = tls_helper.ensure_self_signed_cert(tmp_path / "data" / "tls")
    r = client.get("/api/atlas/tls/cert", headers=_auth())
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/x-x509-ca-cert"
    assert r.headers["content-disposition"] == 'attachment; filename="atlas-local-https.crt"'
    body = r.content
    assert body == cert_path.read_bytes()
    assert b"BEGIN CERTIFICATE" in body
    assert b"PRIVATE KEY" not in body  # NEVER the private key
    assert key_path.read_bytes() not in body

    cert = x509.load_pem_x509_certificate(body)
    ku = cert.extensions.get_extension_for_class(x509.KeyUsage)
    assert ku.critical is True
    assert ku.value.digital_signature and ku.value.key_encipherment
    assert not (ku.value.content_commitment or ku.value.data_encipherment or ku.value.key_agreement
                or ku.value.key_cert_sign or ku.value.crl_sign)
    # encipher_only/decipher_only are only defined when key_agreement is set (it is not).
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert ExtendedKeyUsageOID.SERVER_AUTH in eku

    assert client.get("/api/atlas/tls/cert").status_code == 401  # still behind BasicAuthGate


def test_legacy_cert_without_server_auth_eku_regenerates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Older certs (SAN only, no EKU) must rotate automatically on the next start."""
    import datetime

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    from services.hud import tls_helper

    monkeypatch.delenv("ATLAS_TLS_EXTRA_HOSTS", raising=False)
    cert_dir = tmp_path / "tls"
    cert_dir.mkdir()
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Atlas Local HTTPS")])
    now = datetime.datetime.now(datetime.timezone.utc)
    legacy = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    (cert_dir / tls_helper.CERT_NAME).write_bytes(legacy.public_bytes(serialization.Encoding.PEM))
    (cert_dir / tls_helper.KEY_NAME).write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    legacy_bytes = (cert_dir / tls_helper.CERT_NAME).read_bytes()

    cert_path, _ = tls_helper.ensure_self_signed_cert(cert_dir)
    assert cert_path.read_bytes() != legacy_bytes  # regenerated, not reused
    rotated = x509.load_pem_x509_certificate(cert_path.read_bytes())
    eku = rotated.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert ExtendedKeyUsageOID.SERVER_AUTH in eku
    # and the fresh cert is now reused as-is
    again, _ = tls_helper.ensure_self_signed_cert(cert_dir)
    assert again.read_bytes() == cert_path.read_bytes()