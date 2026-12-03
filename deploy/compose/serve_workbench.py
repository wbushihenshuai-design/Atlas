"""Workbench static hosting + same-origin authenticated API proxy (8109).

Supports three authentication paths (all fail-closed when unauthenticated):
1. Built-in Soma Frosted-Glass Login Page (`/login` -> 30-day HMAC-SHA256 signed
   `HttpOnly; SameSite=Lax` cookie `jarvis_session`), ideal for mobile Safari/Chrome
   where `wss://` WebSockets and `EventSource` SSE carry cookies natively;
2. HTTP Basic Auth (`Authorization: Basic ...` matching `ATLAS_GATEWAY_TOKEN` or
   `ATLAS_WEB_USER` / `ATLAS_WEB_PASS`) for CLI / programmatic probes;
3. Optional LAN/Tailscale subnet allowlist (`ATLAS_WORKBENCH_TRUST_SUBNETS`) for
   direct local preview without affecting public Nginx traffic (`127.0.0.1`).
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
from http.cookies import SimpleCookie
import html
import ipaddress
import json
import os
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))


def _autoload_local_env() -> None:
    """Auto-load `~/.config/jarvis/jarvis.env` when launched directly without systemd EnvironmentFile."""
    if os.environ.get("ATLAS_GATEWAY_TOKEN"):
        return
    cand = Path(os.environ.get("ATLAS_ENV_FILE") or (Path.home() / ".config" / "jarvis" / "jarvis.env"))
    if not cand.is_file():
        return
    for raw in cand.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = raw.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, _, v = s.partition("=")
        os.environ.setdefault(k.strip(), v.strip())


_autoload_local_env()

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import FastAPI, Request, WebSocket  # noqa: E402
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from starlette.types import ASGIApp, Receive, Scope, Send  # noqa: E402

from services.hud import wechat_gate  # noqa: E402
from services.hud.bridge import HudBridge, _SseHudClient  # noqa: E402
from services.hud.slim_tools import SCREENSHOT_DIR  # noqa: E402

TOKEN = os.environ.get("ATLAS_GATEWAY_TOKEN", "")
WEB_USER = os.environ.get("ATLAS_WEB_USER", "jarvis").strip() or "jarvis"
WEB_PASS = os.environ.get("ATLAS_WEB_PASS", "")
GATEWAY = os.environ.get("ATLAS_COMPOSE_GATEWAY_INTERNAL_URL", "http://127.0.0.1:8101").rstrip("/")
MODEL_URL = os.environ.get("ATLAS_GATEWAY_MODEL_URL", "http://127.0.0.1:8111").rstrip("/")
DIST = Path(os.environ.get("ATLAS_WORKBENCH_DIST", str(REPO / "web" / "dist")))
HUD_DIR = Path(os.environ.get("ATLAS_HUD_DIR", str(REPO / "hud")))
PORT = int(os.environ.get("ATLAS_WORKBENCH_PORT", "8109"))
BIND = os.environ.get("ATLAS_WORKBENCH_BIND_HOST", "127.0.0.1")

COOKIE_NAME = "jarvis_session"
COOKIE_TTL_SEC = 30 * 86400  # 30 days
_EXEMPT = {"/health/live", "/health/ready", "/login", "/logout"}
_STRIP_REQUEST = {"host", "connection", "transfer-encoding", "content-length",
                  "authorization", "cookie", "accept-encoding"}
_STRIP_RESPONSE = {"transfer-encoding", "connection", "content-length", "content-encoding"}
_REALM = 'Basic realm="atlas-workbench", charset="UTF-8"'
_LOGIN_FAILURES: dict[str, list[float]] = {}


def _signing_key() -> bytes:
    return hashlib.sha256(f"jarvis-web-cookie:{TOKEN}:{WEB_PASS}".encode("utf-8")).digest()


def _make_session_cookie(username: str, now: int | None = None) -> str:
    exp = (int(time.time()) if now is None else now) + COOKIE_TTL_SEC
    payload = f"{username}.{exp}"
    sig = hmac.new(_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_session_cookie(raw_val: str) -> bool:
    if not TOKEN or not raw_val:
        return False
    parts = raw_val.rsplit(".", 2)
    if len(parts) != 3:
        return False
    username, exp_str, sig = parts
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    payload = f"{username}.{exp}"
    expected = hmac.new(_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def _check_credentials(username: str, password: str) -> bool:
    if not password:
        return False
    if WEB_PASS and hmac.compare_digest(username, WEB_USER) and hmac.compare_digest(password, WEB_PASS):
        return True
    if TOKEN and hmac.compare_digest(password, TOKEN):
        return True
    return False


def _authorized(headers: list[tuple[bytes, bytes]]) -> bool:
    for key, value in headers:
        k = key.lower()
        if k == b"authorization":
            text = value.decode("latin-1")
            scheme, _, encoded = text.partition(" ")
            if scheme.lower() == "basic" and encoded.strip():
                try:
                    decoded = base64.b64decode(encoded.strip()).decode("utf-8")
                    user, _, password = decoded.partition(":")
                    if _check_credentials(user, password):
                        return True
                except (binascii.Error, UnicodeDecodeError, ValueError):
                    pass
        elif k == b"cookie":
            try:
                jar = SimpleCookie()
                jar.load(value.decode("latin-1"))
                morsel = jar.get(COOKIE_NAME)
                if morsel and _verify_session_cookie(morsel.value):
                    return True
            except Exception:
                pass
    return False


def _wants_html_login(scope: Scope) -> bool:
    if scope.get("method", "GET").upper() not in ("GET", "HEAD"):
        return False
    path = scope.get("path", "")
    if path.startswith(("/api/", "/internal/", "/status")):
        return False
    for key, value in scope.get("headers", []):
        if key.lower() == b"accept":
            accept = value.decode("latin-1").lower()
            return "text/html" in accept
    return False


def _safe_next(raw_next: str | None) -> str:
    nxt = (raw_next or "/hud/").strip()
    if not nxt.startswith("/") or nxt.startswith("//") or nxt.startswith("/login"):
        return "/hud/"
    return nxt


def _trusted_client(scope: Scope, nets: tuple[ipaddress._BaseNetwork, ...]) -> bool:
    if not nets:
        return False
    # Never auto-trust reverse-proxied or public-domain traffic (e.g. jarvis.example.com via Nginx
    # or hairpin/SNAT router traffic); subnet trust applies ONLY to direct IP/localhost LAN access.
    host_only = ""
    for k, v in scope.get("headers", []):
        kl = k.lower()
        if kl in (b"x-forwarded-for", b"x-real-ip", b"x-forwarded-proto"):
            return False
        if kl == b"host":
            raw_host = v.decode("latin-1").strip()
            host_only = raw_host.split(":", 1)[0].strip("[]")
    if host_only and "." in host_only:
        try:
            ipaddress.ip_address(host_only)
        except ValueError:
            return False
    client = scope.get("client")
    if not client or not client[0]:
        return False
    try:
        ip = ipaddress.ip_address(str(client[0]))
    except ValueError:
        return False
    return any(ip in net for net in nets)


def _parse_trust_subnets(raw: str) -> tuple[ipaddress._BaseNetwork, ...]:
    out: list[ipaddress._BaseNetwork] = []
    for item in (raw or "").split(","):
        s = item.strip()
        if s:
            out.append(ipaddress.ip_network(s, strict=False))
    return tuple(out)


def _render_login_html(next_url: str, error_msg: str = "") -> str:
    esc_next = html.escape(_safe_next(next_url), quote=True)
    err_html = f'<div class="err">{html.escape(error_msg)}</div>' if error_msg else ""
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>登录 · J.A.R.V.I.S</title>
<style>
  *{{box-sizing:border-box}}
  html,body{{height:100%;margin:0;background:#040810;color:#f2f7fc;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Segoe UI',sans-serif;-webkit-font-smoothing:antialiased}}
  body{{display:grid;place-items:center;padding:20px;position:relative;overflow:hidden;
    background:
      radial-gradient(circle at 28% 24%,rgba(127,219,255,.20),transparent 45%),
      radial-gradient(circle at 74% 72%,rgba(255,174,107,.18),transparent 48%),
      #040810}}
  .card{{width:min(380px,100%);padding:28px 24px 24px;border-radius:24px;
    background:linear-gradient(145deg,rgba(255,255,255,.14),rgba(255,255,255,.05) 55%,rgba(10,18,28,.45));
    backdrop-filter:blur(28px) saturate(170%);-webkit-backdrop-filter:blur(28px) saturate(170%);
    border:1px solid rgba(255,255,255,.24);
    box-shadow:inset 0 1px 0 rgba(255,255,255,.38),0 24px 56px rgba(0,0,0,.55)}}
  .brand{{display:flex;align-items:center;gap:11px;margin-bottom:20px}}
  .mark{{width:38px;height:38px;border-radius:50%;background:#0b121c;border:1px solid rgba(255,255,255,.2);display:grid;place-items:center}}
  .brand b{{display:block;font-size:15px;letter-spacing:2.4px}}
  .brand span{{display:block;font-size:11px;color:#a8bed0;margin-top:2px}}
  label{{display:block;font-size:12px;color:#b8ccdc;margin:12px 0 6px}}
  input{{width:100%;height:46px;padding:0 14px;border-radius:14px;border:1px solid rgba(255,255,255,.22);
    background:rgba(6,12,20,.52);color:#f2f7fc;font-size:16px;outline:none;transition:border-color .2s,box-shadow .2s}}
  input:focus{{border-color:#7FDBFF;box-shadow:0 0 0 3px rgba(127,219,255,.18)}}
  button{{width:100%;height:46px;margin-top:20px;border:0;border-radius:999px;
    background:#7FDBFF;color:#06121c;font-size:15px;font-weight:600;cursor:pointer;
    box-shadow:0 8px 22px rgba(127,219,255,.32);transition:transform .15s,filter .15s}}
  button:active{{transform:scale(.98)}}
  .err{{padding:9px 12px;margin-bottom:12px;border-radius:12px;background:rgba(255,107,107,.16);
    border:1px solid rgba(255,107,107,.42);color:#ffb8b8;font-size:13px}}
  .foot{{margin-top:14px;text-align:center;font-size:11.5px;color:#8aa2b6}}
</style></head>
<body>
  <form class="card" method="post" action="/login">
    <input type="hidden" name="next" value="{esc_next}">
    <div class="brand">
      <span class="mark"><svg width="20" height="20" viewBox="0 0 24 24" fill="none"><circle cx="12" cy="12" r="3.2" fill="#7FDBFF"/><path d="M12 3v3.2M12 17.8V21M3 12h3.2M17.8 12H21M5.64 5.64l2.26 2.26M16.1 16.1l2.26 2.26M18.36 5.64l-2.26 2.26M7.9 16.1l-2.26 2.26" stroke="#F5F7FA" stroke-width="1.7" stroke-linecap="round"/></svg></span>
      <div><b>J.A.R.V.I.S</b><span>Personal Console · 安全登录</span></div>
    </div>
    {err_html}
    <label for="u">账户名</label>
    <input id="u" name="username" type="text" autocomplete="username" autocapitalize="none" autocorrect="off" required autofocus placeholder="请输入账户名">
    <label for="p">密码</label>
    <input id="p" name="password" type="password" autocomplete="current-password" required placeholder="请输入登录密码">
    <button type="submit">进入贾维斯 →</button>
    <div class="foot">登录后本机保持 30 天免密连接 · 支持手机语音对讲</div>
  </form>
</body></html>"""


class BasicAuthGate:
    """Pure ASGI (SSE & WebSocket safe): Cookie session + Basic gate + optional LAN CIDR allowlist."""

    def __init__(self, app: ASGIApp, trust_subnets: tuple[ipaddress._BaseNetwork, ...] = ()) -> None:
        self.app = app
        self.trust_subnets = trust_subnets

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        stype = scope["type"]
        if stype == "websocket":
            # Zero-SSH desktop companion: self-authenticating via its own 256-bit Bearer
            # token; handle_ws fail-closes with 4401 before any data is exchanged.
            if scope.get("path") == "/ws/wechat-companion":
                await self.app(scope, receive, send)
                return
            # Allow VM202 local Bluetooth wake daemon (`bt_wake_loop.py`) on direct loopback `/ws/voice-media`
            if scope.get("path") == "/ws/voice-media":
                client = scope.get("client")
                has_proxy_hdr = any(
                    k.lower() in (b"x-forwarded-for", b"x-real-ip", b"x-forwarded-proto")
                    for k, _ in scope.get("headers", [])
                )
                if client and client[0] in ("127.0.0.1", "::1") and not has_proxy_hdr:
                    await self.app(scope, receive, send)
                    return
            if _authorized(scope.get("headers", [])) or _trusted_client(scope, self.trust_subnets):
                await self.app(scope, receive, send)
                return
            await send({"type": "websocket.close", "code": 4401})
            return
        if stype != "http" or scope.get("path", "") in _EXEMPT:
            await self.app(scope, receive, send)
            return
        # Companion pairing exchange: authenticated by the one-time pairing code
        # (rate-limited, fail-closed 401/429 inside the route) — no Basic session needed.
        if scope.get("path") == "/api/atlas/wechat-companion/pair" and scope.get("method") == "POST":
            await self.app(scope, receive, send)
            return
        # Allow local loopback daemons (`wechat-bridge` / `homevoice` shim) on `/api/v1/slim/bridge-chat`
        if scope.get("path") == "/api/v1/slim/bridge-chat":
            client = scope.get("client")
            has_proxy_hdr = any(
                k.lower() in (b"x-forwarded-for", b"x-real-ip", b"x-forwarded-proto")
                for k, _ in scope.get("headers", [])
            )
            if client and client[0] in ("127.0.0.1", "::1") and not has_proxy_hdr:
                await self.app(scope, receive, send)
                return
        if _authorized(scope.get("headers", [])) or _trusted_client(scope, self.trust_subnets):
            await self.app(scope, receive, send)
            return
        if _wants_html_login(scope):
            path = scope.get("path", "/hud/")
            qs = scope.get("query_string", b"").decode("latin-1")
            target = f"{path}?{qs}" if qs else path
            loc = "/login?" + urllib.parse.urlencode({"next": _safe_next(target)})
            resp = RedirectResponse(url=loc, status_code=302, headers={"Cache-Control": "no-store"})
            await resp(scope, receive, send)
            return
        response = JSONResponse(
            status_code=401,
            content={"error": {"code": "UNAUTHENTICATED",
                               "message": "workbench requires login or Basic auth token",
                               "retryable": False,
                               "request_id": "req_00000000-0000-7000-8000-000000000000"}},
            headers={"WWW-Authenticate": _REALM, "Cache-Control": "no-store"},
        )
        await response(scope, receive, send)


def _forward_headers(request: Request) -> dict[str, str]:
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _STRIP_REQUEST}
    headers["Authorization"] = f"Bearer {TOKEN}"
    return headers


def _response_headers(upstream: httpx.Response) -> dict[str, str]:
    return {k: v for k, v in upstream.headers.items() if k.lower() not in _STRIP_RESPONSE}


def create_app() -> FastAPI:
    slim_enabled = os.environ.get("ATLAS_SLIM_MODE", "0").strip().lower() not in ("0", "false", "no", "off", "")
    has_dist = (DIST / "index.html").is_file()
    has_hud = (HUD_DIR / "index.html").is_file()
    if not TOKEN:
        raise RuntimeError("ATLAS_GATEWAY_TOKEN must be configured (env-only) before serving the workbench")
    if not has_dist and not (slim_enabled and has_hud):
        raise RuntimeError(f"web/dist missing index.html at {DIST}; build the workbench first")

    app = FastAPI(title="atlas-workbench-server", version="1.0.0",
                  docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health/live")
    def live() -> dict[str, Any]:
        return {"status": "ok", "service": "workbench", "version": "1.0.0"}

    @app.get("/health/ready")
    def ready() -> dict[str, Any]:
        ui_ok = has_dist or (slim_enabled and has_hud)
        ok = bool(TOKEN) and ui_ok
        return {"status": "ready" if ok else "not_ready", "service": "workbench",
                "version": "1.0.0", "schema_version": 1,
                "checks": {"dist": {"status": "pass" if ui_ok else "fail"},
                           "token_configured": {"status": "pass" if bool(TOKEN) else "fail"}}}

    @app.get("/login")
    def login_page(request: Request, next: str = "/hud/") -> Response:
        if _authorized(request.headers.raw):
            return RedirectResponse(url=_safe_next(next), status_code=302)
        return HTMLResponse(_render_login_html(next), headers={"Cache-Control": "no-store"})

    @app.post("/login")
    async def login_submit(request: Request) -> Response:
        client_ip = request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")
        now = time.time()
        recent = [t for t in _LOGIN_FAILURES.get(client_ip, []) if now - t < 60.0]
        _LOGIN_FAILURES[client_ip] = recent
        if len(recent) >= 8:
            return HTMLResponse(
                _render_login_html("/hud/", "尝试过于频繁，请等 1 分钟后再试"),
                status_code=429,
                headers={"Cache-Control": "no-store"},
            )

        raw_body = (await request.body()).decode("utf-8", "replace")
        form = urllib.parse.parse_qs(raw_body, keep_blank_values=True)
        username = (form.get("username", [""])[0] or "").strip()
        password = form.get("password", [""])[0] or ""
        next_url = _safe_next(form.get("next", ["/hud/"])[0])

        if not _check_credentials(username, password):
            recent.append(now)
            _LOGIN_FAILURES[client_ip] = recent
            return HTMLResponse(
                _render_login_html(next_url, "账户名或密码不正确"),
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )

        _LOGIN_FAILURES.pop(client_ip, None)
        is_https = (request.headers.get("x-forwarded-proto") or request.url.scheme).lower() == "https"
        resp = RedirectResponse(url=next_url, status_code=303, headers={"Cache-Control": "no-store"})
        resp.set_cookie(
            key=COOKIE_NAME,
            value=_make_session_cookie(username or WEB_USER),
            max_age=COOKIE_TTL_SEC,
            httponly=True,
            secure=is_https,
            samesite="lax",
            path="/",
        )
        return resp

    @app.get("/logout")
    @app.post("/logout")
    def logout(request: Request) -> Response:
        is_https = (request.headers.get("x-forwarded-proto") or request.url.scheme).lower() == "https"
        resp = RedirectResponse(url="/login", status_code=302, headers={"Cache-Control": "no-store"})
        resp.delete_cookie(COOKIE_NAME, path="/", httponly=True, secure=is_https, samesite="lax")
        return resp

    hud_bridge = HudBridge(gateway_url=GATEWAY, gateway_token=TOKEN, model_url=MODEL_URL)
    app.state.hud_bridge = hud_bridge

    async def _proxy(request: Request) -> Response:
        path = request.url.path
        if hud_bridge.slim_mode and hud_bridge.slim_core is not None:
            if path in ("/api/v1/status", "/status"):
                cfg = hud_bridge.slim_core.provider_config()
                return JSONResponse({
                    "status": "ok",
                    "service": "jarvis-slim-core",
                    "mode": "slim",
                    "model": cfg.model,
                    "base_url": cfg.base_url,
                    "upstreams": {"slim_core": "ok", "agent_browser": "ready", "memory_fts5": "ok"},
                })
            if path == "/api/v1/provider":
                return JSONResponse(hud_bridge.slim_core.provider_config().public_dict())
            if path == "/api/undo":
                return JSONResponse({"entries": []})

        target = f"{GATEWAY}{path}"
        if request.url.query:
            target += f"?{request.url.query}"
        headers = _forward_headers(request)
        body = await request.body()
        wants_stream = "text/event-stream" in headers.get("accept", "")
        try:
            if wants_stream:
                client = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=5.0), trust_env=False)
                upstream = await client.send(
                    client.build_request(request.method, target, headers=headers, content=body),
                    stream=True,
                )

                async def relay():
                    try:
                        async for chunk in upstream.aiter_bytes():
                            yield chunk
                    finally:
                        await upstream.aclose()
                        await client.aclose()

                return StreamingResponse(relay(), status_code=upstream.status_code,
                                         headers=_response_headers(upstream))
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=3.0), trust_env=False) as client:
                upstream = await client.request(request.method, target, headers=headers, content=body)
            return Response(content=upstream.content, status_code=upstream.status_code,
                            headers=_response_headers(upstream))
        except httpx.HTTPError:
            return JSONResponse(
                status_code=503,
                content={"error": {"code": "SLIM_MODE_NO_LEGACY_GATEWAY",
                                   "message": "Jarvis is running in lightweight Slim Core mode (:8109 /hud/)",
                                   "retryable": False}},
            )

    @app.websocket("/ws/hud")
    async def hud_ws(websocket: WebSocket) -> None:
        await hud_bridge.handle_ws(websocket)

    @app.websocket("/ws/voice-media")
    async def bt_voice_ws(websocket: WebSocket) -> None:
        await hud_bridge.handle_bt_voice_ws(websocket)

    @app.websocket("/ws/wechat-companion")
    async def wechat_companion_ws(websocket: WebSocket) -> None:
        await hud_bridge.wechat_companion.handle_ws(websocket)

    @app.post("/api/v1/slim/bridge-chat")
    async def slim_bridge_chat(request: Request) -> Response:
        if not hud_bridge.slim_mode or hud_bridge.slim_core is None:
            return JSONResponse(status_code=503, content={"ok": False, "error": "SLIM_MODE_NOT_ENABLED"})
        try:
            data = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={"ok": False, "error": "INVALID_JSON"})
        prompt = str(data.get("prompt") or "").strip()
        if not prompt:
            return JSONResponse(status_code=400, content={"ok": False, "error": "EMPTY_PROMPT"})
        sid = str(data.get("session_id") or "bridge_default").strip()
        channel = str(data.get("channel") or "wechat").strip().lower()
        raw_role = str(data.get("role") or "").strip().lower()
        if not raw_role:
            raw_role = "guest" if "guest（好友级）" in prompt else "owner"
        images = data.get("images") if isinstance(data.get("images"), list) else None

        try:
            reply, stop_reason = await hud_bridge.slim_core.run_turn(
                tab_id=f"bridge:{sid}",
                session_id=sid,
                prompt=prompt,
                images=images,
                channel=channel,
                role=raw_role,
                interactive_approval=False,
                spoken_mode=(channel == "homevoice"),
            )
            if hud_bridge.clients:
                await hud_bridge.broadcast({"type": "jarvis", "text": f"[{channel}] {reply[:140]}"})
            return JSONResponse({
                "ok": True,
                "reply": reply,
                "role": "guest" if (raw_role != "owner" or "guest（好友级）" in prompt) else "owner",
                "stop_reason": stop_reason,
            })
        except Exception as exc:
            return JSONResponse(status_code=502, content={"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    @app.post("/api/v1/slim/wechat-ops")
    async def slim_wechat_ops(request: Request) -> Response:
        if not hud_bridge.slim_mode or hud_bridge.slim_core is None:
            return JSONResponse(status_code=503, content={"ok": False, "error": "SLIM_MODE_NOT_ENABLED"})
        plugins = hud_bridge.slim_core.tools.plugins
        if not plugins.local_wechat_available():
            return JSONResponse(status_code=503, content={"ok": False, "error": "LOCAL_WECHAT_NOT_INSTALLED"})
        try:
            data = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={"ok": False, "error": "INVALID_JSON"})
        if not isinstance(data, dict):
            return JSONResponse(status_code=400, content={"ok": False, "error": "INVALID_PAYLOAD"})
        tier, reason = plugins.check_policy("wechat_ops", data, interactive_hud=False)
        if tier != "allow":
            return JSONResponse(status_code=403, content={"ok": False, "error": f"POLICY_{tier.upper()}: {reason}"})
        out = await plugins.execute("wechat_ops", data)
        return JSONResponse({"ok": True, "output": out})

    # 「狮宝网络」WeChat activation gate + cloud hologram unlock routes. Registered BEFORE the
    # catch-all /api/{path:path} proxy so they win path matching; the gate middleware below
    # independently blocks /api/hud/* and /ws/hud until a signed activation exists.
    app.include_router(wechat_gate.router)
    from services.hud.setup_api import create_companion_router, create_router, create_trial_router
    app.include_router(create_router(hud_bridge))
    # $1 trial-key redemption (server-verified WeChat activation + mini-program click).
    app.include_router(create_trial_router(hud_bridge))
    # Zero-SSH companion pairing exchange (one-time code auth; registered before the catch-all proxy).
    app.include_router(create_companion_router(hud_bridge))

    @app.get("/api/atlas/tls/cert")
    def tls_cert_download() -> Response:
        """Public half of the built-in self-signed HTTPS cert (NEVER the private key).

        Installing it into the OS trust store removes the browser warning and lets
        `wss://` work; without it the HUD falls back to same-origin SSE + POST.
        """
        from services.hud.tls_helper import CERT_NAME

        cert_path = REPO / "data" / "tls" / CERT_NAME
        if not cert_path.is_file():
            return JSONResponse(status_code=404, content={"ok": False, "error": "TLS_CERT_NOT_FOUND"})
        return Response(
            content=cert_path.read_bytes(),
            media_type="application/x-x509-ca-cert",
            headers={"Content-Disposition": 'attachment; filename="atlas-local-https.crt"'},
        )

    @app.get("/api/hud/stream")
    async def hud_sse_stream(request: Request) -> Response:
        """Same-origin SSE twin of /ws/hud for self-signed HTTPS where WSS closes 1006.

        Lives under /api/hud/ so BasicAuthGate + WechatGateMiddleware protect it exactly
        like the WebSocket. Frames are the identical JSON messages /ws/hud broadcasts.
        """
        sse_client = hud_bridge.register_sse_client()

        async def event_stream():
            try:
                yield f"data: {json.dumps({'type': 'sse_ready', 'client_id': sse_client.client_id})}\n\n"
                await hud_bridge.send_initial_state(sse_client)
                while True:
                    try:
                        raw = await asyncio.wait_for(sse_client.queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        # Probe disconnect only while idle: live frames keep flowing without
                        # touching the receive channel; a real disconnect also cancels us.
                        if await request.is_disconnected():
                            break
                        yield ": keepalive\n\n"
                        continue
                    yield f"data: {raw}\n\n"
            finally:
                hud_bridge.unregister_sse_client(sse_client.client_id)
                print(f"[workbench] hud SSE 客户端断开：{sse_client.client_id[:8]}", flush=True)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
        )

    @app.post("/api/hud/send")
    async def hud_sse_send(request: Request) -> Response:
        """Inbound twin of a /ws/hud text frame: {"client_id": ..., "payload": {...}}.

        A missing/stale client_id falls back to an ephemeral sink so the first message
        never fails; broadcasts still reach every live HUD client.
        """
        try:
            data = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={"ok": False, "error": "INVALID_JSON"})
        if not isinstance(data, dict):
            return JSONResponse(status_code=400, content={"ok": False, "error": "INVALID_PAYLOAD"})
        payload = data.get("payload") if isinstance(data.get("payload"), dict) else data
        if not isinstance(payload, dict) or not payload.get("type"):
            return JSONResponse(status_code=400, content={"ok": False, "error": "INVALID_PAYLOAD"})
        client = hud_bridge._sse_clients.get(str(data.get("client_id") or "")) or _SseHudClient()
        await hud_bridge.handle_client_message(client, payload)
        return JSONResponse({"ok": True})

    # API routes registered BEFORE the static mount so they win path matching.
    app.add_api_route("/api/{path:path}", _proxy,
                      methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    app.add_api_route("/internal/{path:path}", _proxy,
                      methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    app.add_api_route("/status", _proxy, methods=["GET"])
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/hud-shots", StaticFiles(directory=str(SCREENSHOT_DIR)), name="jarvis-shots")
    if has_hud:
        app.mount("/hud", StaticFiles(directory=str(HUD_DIR), html=True), name="jarvis-hud")
    if has_dist:
        app.mount("/", StaticFiles(directory=str(DIST), html=True), name="workbench")
    else:
        @app.get("/")
        def root_redirect() -> Response:
            return RedirectResponse(url="/hud/", status_code=302)
    trust_subnets = _parse_trust_subnets(os.environ.get("ATLAS_WORKBENCH_TRUST_SUBNETS", ""))
    app.add_middleware(BasicAuthGate, trust_subnets=trust_subnets)
    # Added last => outermost: the WeChat activation gate answers /api/hud/* and /ws/hud
    # before any other middleware, while /hud/, /health/*, /login, /logout,
    # /api/atlas/wechat/*, /api/atlas/wechat-companion/pair and /ws/wechat-companion
    # pass through untouched (the companion paths authenticate via their own tokens).
    app.add_middleware(wechat_gate.WechatGateMiddleware)
    return app


def _tls_run_options() -> dict[str, str]:
    """Explicit ATLAS_TLS_CERT/KEY win; ATLAS_TLS_SELF_SIGNED=1 generates a LAN-ready cert."""
    cert = os.environ.get("ATLAS_TLS_CERT", "").strip()
    key = os.environ.get("ATLAS_TLS_KEY", "").strip()
    if cert and key:
        return {"ssl_certfile": cert, "ssl_keyfile": key}
    if os.environ.get("ATLAS_TLS_SELF_SIGNED", "").strip().lower() in ("1", "true", "yes", "on"):
        from services.hud.tls_helper import ensure_self_signed_cert

        cert_path, key_path = ensure_self_signed_cert(REPO / "data" / "tls")
        return {"ssl_certfile": str(cert_path), "ssl_keyfile": str(key_path)}
    return {}


def _log_https_banner(tls: dict[str, str]) -> None:
    from services.hud.tls_helper import lan_ips

    host = BIND if BIND not in ("0.0.0.0", "::", "") else (lan_ips() or ["localhost"])[0]
    if ":" in host:
        host = f"[{host}]"
    print(f"[workbench] HTTPS 已启用：https://{host}:{PORT}/hud/ （局域网/裸 IP 也可录音）", flush=True)
    if tls["ssl_certfile"].endswith("atlas-cert.pem"):
        print(f"[workbench] 自签证书：{tls['ssl_certfile']}（10 年有效，SAN 含本机局域网 IP）。"
              "首次打开浏览器会提示证书不受信任：选择「继续访问/高级→继续」即可，"
              "或访问 /api/atlas/tls/cert 下载安装证书消除提示（未安装时语音自动走 HTTPS SSE 通道）。", flush=True)


if __name__ == "__main__":
    tls = _tls_run_options()
    if tls:
        _log_https_banner(tls)
    uvicorn.run(create_app(), host=BIND, port=PORT, log_level="info", proxy_headers=False, timeout_graceful_shutdown=5, **tls)
