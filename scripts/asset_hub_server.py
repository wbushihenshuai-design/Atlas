#!/usr/bin/env python3
"""Minimal cloud asset distribution server for Atlas hologram models (Plan C).

Serves the high-precision ``.holo.json`` point clouds from ``--assets-dir`` to Atlas
clients that have activated by following the 「狮宝网络」 WeChat service account.
Every download must carry ``X-Atlas-OpenID`` (and optionally ``X-Atlas-Sence-ID``);
the client sha256-verifies the payload against ``holo_catalog.json`` before caching.

Optional access controls (combinable; all configured checks must pass):
  --openid-whitelist CSV|FILE   only these openids may download
  --token-secret SECRET         require X-Atlas-Token = HMAC-SHA256(secret, openid) hex
  --verify-url URL              POST {"openid","sence_id"} must answer {"ok":true}
                                (e.g. a lionbao.com verification endpoint)
  --issue-token OPENID          print the signed token for an openid and exit

Routes:
  GET /healthz                  liveness probe (no auth)
  GET /catalog.json             holo_catalog.json metadata (no auth)
  GET /<model_id>.holo.json     openid-gated model download

Example:
  python3 scripts/asset_hub_server.py --assets-dir /path/to/atlas-cloud-assets/holo_samples \\
      --host 0.0.0.0 --port 8110 --openid-whitelist /path/to/openids.txt

Pure stdlib — deployable on any Python 3.11+ host without extra dependencies.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
import sys
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MODEL_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\.holo\.json")


def mask_openid(openid: str) -> str:
    if len(openid) <= 8:
        return openid[:2] + "***"
    return openid[:4] + "****" + openid[-4:]


def load_whitelist(raw: str | None) -> set[str] | None:
    if not raw:
        return None
    p = Path(raw)
    text = p.read_text(encoding="utf-8") if p.is_file() else raw
    return {line.strip() for line in re.split(r"[,\n]", text) if line.strip()}


class AssetHub:
    def __init__(self, assets_dir: Path, whitelist: set[str] | None,
                 token_secret: str | None, verify_url: str | None, verify_timeout: float) -> None:
        self.assets_dir = assets_dir.resolve()
        self.whitelist = whitelist
        self.token_secret = token_secret.encode("utf-8") if token_secret else None
        self.verify_url = verify_url
        self.verify_timeout = verify_timeout

    def token_for(self, openid: str) -> str:
        assert self.token_secret is not None
        return hmac.new(self.token_secret, openid.encode("utf-8"), hashlib.sha256).hexdigest()

    def authorize(self, openid: str, sence_id: str, token: str) -> tuple[bool, str]:
        if not openid:
            return False, "missing X-Atlas-OpenID header"
        if self.token_secret is not None:
            if not token or not hmac.compare_digest(token, self.token_for(openid)):
                return False, "invalid X-Atlas-Token"
        if self.whitelist is not None and openid not in self.whitelist:
            return False, "openid not in whitelist"
        if self.verify_url:
            try:
                req = urllib.request.Request(
                    self.verify_url,
                    data=json.dumps({"openid": openid, "sence_id": sence_id}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=self.verify_timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                if not (data.get("ok") is True or data.get("valid") is True):
                    return False, "remote verification rejected the openid"
            except Exception as exc:
                return False, f"remote verification failed: {type(exc).__name__}"
        return True, ""

    def model_path(self, name: str) -> Path | None:
        if not MODEL_RE.fullmatch(name):
            return None
        path = (self.assets_dir / name).resolve()
        if not path.is_relative_to(self.assets_dir) or not path.is_file():
            return None
        return path


class Handler(BaseHTTPRequestHandler):
    hub: AssetHub  # injected via server.hub
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[asset-hub] %s %s\n" % (self.address_string(), fmt % args))

    def _json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
        hub: AssetHub = self.server.hub  # type: ignore[attr-defined]
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            self._json(200, {"ok": True, "service": "atlas-asset-hub"})
            return
        if path == "/catalog.json":
            catalog = hub.assets_dir / "holo_catalog.json"
            if not catalog.is_file():
                catalog = hub.assets_dir.parent / "holo_catalog.json"
            if catalog.is_file():
                raw = catalog.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            else:
                self._json(404, {"ok": False, "error": "catalog.json not found"})
            return
        name = path.lstrip("/")
        model = hub.model_path(name)
        if model is None:
            self._json(404, {"ok": False, "error": "unknown model"})
            return
        openid = (self.headers.get("X-Atlas-OpenID") or "").strip()
        sence_id = (self.headers.get("X-Atlas-Sence-ID") or "").strip()
        token = (self.headers.get("X-Atlas-Token") or "").strip()
        allowed, reason = hub.authorize(openid, sence_id, token)
        if not allowed:
            self.log_message("DENY %s openid=%s (%s)", name, mask_openid(openid) if openid else "-", reason)
            self._json(403, {"ok": False, "error": reason})
            return
        raw = model.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        self.log_message("OK %s openid=%s bytes=%d", name, mask_openid(openid), len(raw))
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Atlas-Sha256", digest)
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(raw)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--assets-dir", type=Path, required=True,
                        help="directory holding <model_id>.holo.json (and optionally holo_catalog.json)")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8110)
    parser.add_argument("--openid-whitelist", default=None,
                        help="comma-separated openids or a file with one openid per line")
    parser.add_argument("--token-secret", default=None,
                        help="require X-Atlas-Token = HMAC-SHA256(secret, openid)")
    parser.add_argument("--verify-url", default=None,
                        help="optional remote openid verification endpoint (POST JSON, expects ok/valid true)")
    parser.add_argument("--verify-timeout", type=float, default=8.0)
    parser.add_argument("--issue-token", default=None, metavar="OPENID",
                        help="print the HMAC token for an openid (requires --token-secret) and exit")
    args = parser.parse_args()

    if args.issue_token:
        if not args.token_secret:
            parser.error("--issue-token requires --token-secret")
        hub = AssetHub(args.assets_dir, None, args.token_secret, None, args.verify_timeout)
        print(hub.token_for(args.issue_token))
        return 0

    if not args.assets_dir.is_dir():
        parser.error(f"--assets-dir not found: {args.assets_dir}")
    hub = AssetHub(args.assets_dir, load_whitelist(args.openid_whitelist),
                   args.token_secret, args.verify_url, args.verify_timeout)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.hub = hub  # type: ignore[attr-defined]
    controls = [name for name, on in (
        ("whitelist", hub.whitelist is not None),
        ("hmac-token", hub.token_secret is not None),
        ("remote-verify", bool(hub.verify_url)),
    ) if on] or ["openid-present-only"]
    print(f"[asset-hub] serving {hub.assets_dir} on http://{args.host}:{args.port} (controls: {', '.join(controls)})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
