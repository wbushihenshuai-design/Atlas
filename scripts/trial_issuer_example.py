#!/usr/bin/env python3
"""Reference $1 trial-key issuer for the Atlas 「狮宝网络」 activation flow.

Site operators deploy this (or port its logic into their own stack) behind the
public site so an activated Atlas host can call, server-to-server:

  POST /wp-json/b2/v1/atlasTrialStatus  {"openid","sence_id","product"}
       -> {"ok":true,"miniprogram_clicked":bool,"claimed":bool,"quota_usd":float}
  POST /wp-json/b2/v1/atlasTrialClaim   {"openid","sence_id","product"}
       -> {"ok":true,"base_url":...,"api_key":...,"model":...,"quota_usd":float}
       -> 403 {"ok":false,"code":"MINIPROGRAM_CLICK_REQUIRED",...} before the click
       -> 409 {"ok":false,"code":"ALREADY_CLAIMED",...} on any repeat claim

Mini-program click callback — called by the 「狮子的宝」 mini-program BACKEND
(after wx.login / code2session proves the openid), never by the browser:

  POST /trial/miniprogram-click  {"openid"}   header X-Trial-Admin-Key: <admin key>

Upstream relay key creation (the paid relay's admin API; env-configured only):

  POST {TRIAL_UPSTREAM_BASE_URL}/admin/trial-keys
  Authorization: Bearer {TRIAL_UPSTREAM_ADMIN_KEY}
  {"openid","product","quota_usd"} -> {"base_url","api_key","model"}

Environment (no real domain or secret is ever hardcoded):
  TRIAL_UPSTREAM_BASE_URL   required to serve; e.g. https://relay.example.com
  TRIAL_UPSTREAM_ADMIN_KEY  required to serve; relay admin bearer token
  TRIAL_QUOTA_USD           default 1.0 — hard per-openid cap, one claim per openid
  TRIAL_ISSUER_DB           default trial_ledger.sqlite3 (0600)
  TRIAL_ISSUER_HOST / TRIAL_ISSUER_PORT   default 127.0.0.1:8123
  TRIAL_ISSUER_ADMIN_KEY    admin key for the click callback; defaults to
                            TRIAL_UPSTREAM_ADMIN_KEY when unset

Idempotency: a SQLite ledger enforces one claim per openid even under concurrent
requests (PRIMARY KEY + INSERT OR IGNORE). Plaintext keys are NOT stored locally;
the ledger keeps only a masked fingerprint for audit.

Self-test (no network, no env required):
  python3 scripts/trial_issuer_example.py --self-test

Pure stdlib — deployable on any Python 3.11+ host without extra dependencies.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PRODUCT = "atlas"


def mask_key(key: str) -> str:
    return key[:4] + "****" + key[-4:] if len(key) > 8 else "****"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class Ledger:
    """SQLite idempotency ledger: one mini-program click + one claim per openid."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS clicks (openid TEXT PRIMARY KEY, clicked_at TEXT NOT NULL)")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS claims (openid TEXT PRIMARY KEY, sence_id TEXT NOT NULL,"
            " api_key_masked TEXT NOT NULL, base_url TEXT NOT NULL, model TEXT NOT NULL,"
            " quota_usd REAL NOT NULL, claimed_at TEXT NOT NULL)")
        self._db.commit()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def mark_clicked(self, openid: str) -> None:
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO clicks (openid, clicked_at) VALUES (?, ?)", (openid, _now()))
            self._db.commit()

    def clicked(self, openid: str) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM clicks WHERE openid = ?", (openid,)).fetchone() is not None

    def claimed(self, openid: str) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM claims WHERE openid = ?", (openid,)).fetchone() is not None

    def record_claim(self, openid: str, sence_id: str, key: str, base_url: str, model: str, quota: float) -> bool:
        """False when this openid already claimed — the race-safe idempotency gate."""
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO claims (openid, sence_id, api_key_masked, base_url, model, quota_usd, claimed_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (openid, sence_id, mask_key(key), base_url, model, quota, _now()))
            self._db.commit()
            return cur.rowcount == 1

    def close(self) -> None:
        with self._lock:
            self._db.close()


def create_upstream_key(openid: str, quota_usd: float) -> dict:
    """Ask the relay admin API for a fresh capped key. Env-only address/secret."""
    base = (os.environ.get("TRIAL_UPSTREAM_BASE_URL") or "").rstrip("/")
    admin = os.environ.get("TRIAL_UPSTREAM_ADMIN_KEY") or ""
    if not base or not admin:
        raise RuntimeError("TRIAL_UPSTREAM_BASE_URL / TRIAL_UPSTREAM_ADMIN_KEY not configured")
    req = urllib.request.Request(
        base + "/admin/trial-keys",
        data=json.dumps({"openid": openid, "product": PRODUCT, "quota_usd": quota_usd}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {admin}"},
        method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    if not (isinstance(data, dict) and data.get("base_url") and data.get("api_key") and data.get("model")):
        raise RuntimeError("upstream relay returned an incomplete key payload")
    return data


# Test seam: replace with a stub in --self-test and in unit tests (no real network).
UPSTREAM_CALL = create_upstream_key


class Issuer:
    def __init__(self, ledger: Ledger, quota_usd: float, admin_key: str) -> None:
        self.ledger = ledger
        self.quota_usd = quota_usd
        self.admin_key = admin_key

    def status(self, openid: str) -> dict:
        return {"ok": True, "miniprogram_clicked": self.ledger.clicked(openid),
                "claimed": self.ledger.claimed(openid), "quota_usd": self.quota_usd}

    def claim(self, openid: str, sence_id: str) -> tuple[int, dict]:
        if not openid:
            return 400, {"ok": False, "code": "INVALID_OPENID", "message": "openid 缺失"}
        if not self.ledger.clicked(openid):
            return 403, {"ok": False, "code": "MINIPROGRAM_CLICK_REQUIRED",
                         "message": "请先在微信小程序「狮子的宝」完成一次点击"}
        if self.ledger.claimed(openid):
            return 409, {"ok": False, "code": "ALREADY_CLAIMED",
                         "message": "该微信已领取过体验 Key（每个微信号限领 1 次）"}
        try:
            key = UPSTREAM_CALL(openid, self.quota_usd)
        except Exception as exc:
            return 502, {"ok": False, "code": "UPSTREAM_ERROR",
                         "message": f"中转服务开 Key 失败（{type(exc).__name__}），请稍后重试"}
        base_url, api_key, model = str(key["base_url"]), str(key["api_key"]), str(key["model"])
        if not self.ledger.record_claim(openid, sence_id, api_key, base_url, model, self.quota_usd):
            # Concurrent duplicate won the race; the upstream key it created is orphaned
            # and must be revoked by the relay's own quota expiry. Never hand out two keys.
            return 409, {"ok": False, "code": "ALREADY_CLAIMED",
                         "message": "该微信已领取过体验 Key（每个微信号限领 1 次）"}
        return 200, {"ok": True, "base_url": base_url, "api_key": api_key, "model": model,
                     "quota_usd": self.quota_usd}


class Handler(BaseHTTPRequestHandler):
    issuer: Issuer  # injected via server.issuer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[trial-issuer] %s %s\n" % (self.address_string(), fmt % args))

    def _json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:  # noqa: N802 (stdlib naming)
        issuer: Issuer = self.server.issuer  # type: ignore[attr-defined]
        path = self.path.split("?", 1)[0]
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except (ValueError, UnicodeDecodeError):
            body = {}
        if not isinstance(body, dict):
            body = {}
        openid = str(body.get("openid") or "").strip()
        if path == "/trial/miniprogram-click":
            supplied = self.headers.get("X-Trial-Admin-Key") or ""
            if not issuer.admin_key or supplied != issuer.admin_key:
                self._json(403, {"ok": False, "code": "ADMIN_KEY_REQUIRED", "message": "小程序点击回调需要管理员密钥"})
                return
            if not openid:
                self._json(400, {"ok": False, "code": "INVALID_OPENID", "message": "openid 缺失"})
                return
            issuer.ledger.mark_clicked(openid)
            self.log_message("CLICK openid=%s***", openid[:4])
            self._json(200, {"ok": True, "miniprogram_clicked": True})
            return
        if path == "/wp-json/b2/v1/atlasTrialStatus":
            if not openid:
                self._json(400, {"ok": False, "code": "INVALID_OPENID", "message": "openid 缺失"})
                return
            self._json(200, issuer.status(openid))
            return
        if path == "/wp-json/b2/v1/atlasTrialClaim":
            status, payload = issuer.claim(openid, str(body.get("sence_id") or ""))
            self.log_message("CLAIM openid=%s*** -> %d %s", openid[:4], status, payload.get("code", "OK"))
            self._json(status, payload)
            return
        self._json(404, {"ok": False, "code": "NOT_FOUND", "message": "unknown route"})


def _self_test() -> int:
    """In-process regression: click gate, one-claim idempotency, admin auth, persistence."""
    import tempfile
    import urllib.request as urlreq

    calls: list[tuple[str, float]] = []

    def stub_upstream(openid: str, quota: float) -> dict:
        calls.append((openid, quota))
        return {"base_url": "https://relay.example.test/v1", "api_key": f"sk-trial-{openid}", "model": "trial-model"}

    global UPSTREAM_CALL
    original = UPSTREAM_CALL
    UPSTREAM_CALL = stub_upstream
    failures = 0

    def check(name: str, cond: bool) -> None:
        nonlocal failures
        print(("PASS " if cond else "FAIL ") + name)
        if not cond:
            failures += 1

    try:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ledger.sqlite3"
            ledger = Ledger(db)
            issuer = Issuer(ledger, 1.0, "admin-secret-test")
            openid = "oX9z_selftest_openid"
            check("status before click", issuer.status(openid)["miniprogram_clicked"] is False)
            status, payload = issuer.claim(openid, "1")
            check("claim before click rejected", status == 403 and payload["code"] == "MINIPROGRAM_CLICK_REQUIRED")
            ledger.mark_clicked(openid)
            check("status after click", issuer.status(openid)["miniprogram_clicked"] is True)
            status, payload = issuer.claim(openid, "1")
            check("first claim ok", status == 200 and payload["ok"] is True and payload["quota_usd"] == 1.0)
            check("upstream capped at $1", calls == [(openid, 1.0)])
            status, payload = issuer.claim(openid, "1")
            check("repeat claim 409 idempotent", status == 409 and payload["code"] == "ALREADY_CLAIMED")
            check("no second upstream key", len(calls) == 1)
            check("status shows claimed", issuer.status(openid)["claimed"] is True)
            ledger.close()
            reopened = Ledger(db)
            check("ledger persists across restart", reopened.claimed(openid) and reopened.clicked(openid))
            reopened.close()

            # HTTP surface incl. admin-key gate, on an ephemeral loopback port.
            ledger = Ledger(Path(tmp) / "http.sqlite3")
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            server.issuer = Issuer(ledger, 1.0, "admin-secret-test")  # type: ignore[attr-defined]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"

            def post(path: str, payload: dict, headers: dict | None = None) -> tuple[int, dict]:
                req = urlreq.Request(base + path, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
                try:
                    with urlreq.urlopen(req, timeout=10) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode("utf-8"))

            try:
                status, payload = post("/trial/miniprogram-click", {"openid": "oHttp"}, {})
                check("click callback without admin key 403", status == 403)
                status, payload = post("/trial/miniprogram-click", {"openid": "oHttp"},
                                       {"X-Trial-Admin-Key": "wrong"})
                check("click callback wrong admin key 403", status == 403)
                status, payload = post("/trial/miniprogram-click", {"openid": "oHttp"},
                                       {"X-Trial-Admin-Key": "admin-secret-test"})
                check("click callback with admin key ok", status == 200 and payload["ok"] is True)
                status, payload = post("/wp-json/b2/v1/atlasTrialStatus", {"openid": "oHttp", "sence_id": "7"})
                check("http status clicked", status == 200 and payload["miniprogram_clicked"] is True)
                status, payload = post("/wp-json/b2/v1/atlasTrialClaim", {"openid": "oHttp", "sence_id": "7", "product": "atlas"})
                check("http claim ok", status == 200 and payload["api_key"].startswith("sk-trial-"))
                status, payload = post("/wp-json/b2/v1/atlasTrialClaim", {"openid": "oHttp", "sence_id": "7", "product": "atlas"})
                check("http repeat claim 409", status == 409 and payload["code"] == "ALREADY_CLAIMED")
            finally:
                server.shutdown()
                server.server_close()
                ledger.close()
    finally:
        UPSTREAM_CALL = original
    print("self-test:", "ALL PASS" if failures == 0 else f"{failures} FAILURE(S)")
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--self-test", action="store_true", help="run the in-process regression and exit")
    parser.add_argument("--mark-clicked", metavar="OPENID", help="locally record a mini-program click and exit")
    parser.add_argument("--host", default=os.environ.get("TRIAL_ISSUER_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("TRIAL_ISSUER_PORT", "8123")))
    parser.add_argument("--db", default=os.environ.get("TRIAL_ISSUER_DB", "trial_ledger.sqlite3"))
    parser.add_argument("--quota-usd", type=float, default=float(os.environ.get("TRIAL_QUOTA_USD", "1.0")))
    args = parser.parse_args()

    if args.self_test:
        return _self_test()
    if args.mark_clicked:
        ledger = Ledger(args.db)
        ledger.mark_clicked(args.mark_clicked)
        ledger.close()
        print(f"[trial-issuer] recorded mini-program click for {args.mark_clicked[:4]}***")
        return 0
    if args.quota_usd <= 0:
        parser.error("--quota-usd must be positive")
    admin_key = os.environ.get("TRIAL_ISSUER_ADMIN_KEY") or os.environ.get("TRIAL_UPSTREAM_ADMIN_KEY") or ""
    if not os.environ.get("TRIAL_UPSTREAM_BASE_URL") or not admin_key:
        parser.error("serving requires TRIAL_UPSTREAM_BASE_URL and TRIAL_UPSTREAM_ADMIN_KEY"
                     " (or TRIAL_ISSUER_ADMIN_KEY); nothing is hardcoded")
    ledger = Ledger(args.db)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.issuer = Issuer(ledger, args.quota_usd, admin_key)  # type: ignore[attr-defined]
    print(f"[trial-issuer] serving on http://{args.host}:{args.port} (quota ${args.quota_usd}, one claim per openid)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        ledger.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
