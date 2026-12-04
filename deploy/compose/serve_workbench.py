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
from services.voice.bt_wake_loop import split_wake  # noqa: E402
from services.voice.speaker import extract_voiceprint_embedding  # noqa: E402

TOKEN = os.environ.get("ATLAS_GATEWAY_TOKEN", "")
WEB_USER = os.environ.get("ATLAS_WEB_USER", "jarvis").strip() or "jarvis"
WEB_PASS = os.environ.get("ATLAS_WEB_PASS", "")
GATEWAY = os.environ.get("ATLAS_COMPOSE_GATEWAY_INTERNAL_URL", "http://127.0.0.1:8101").rstrip("/")
MODEL_URL = os.environ.get("ATLAS_GATEWAY_MODEL_URL", "http://127.0.0.1:8111").rstrip("/")
DIST = Path(os.environ.get("ATLAS_WORKBENCH_DIST", str(REPO / "web" / "dist")))
HUD_DIR = Path(os.environ.get("ATLAS_HUD_DIR", str(REPO / "hud")))
PORT = int(os.environ.get("ATLAS_WORKBENCH_PORT", "8109"))
BIND = os.environ.get("ATLAS_WORKBENCH_BIND_HOST", "127.0.0.1")

SERVER_BOOT_ID = f"{int(time.time()):x}"
COOKIE_NAME = "jarvis_session"
COOKIE_TTL_SEC = 90 * 86400  # 90 days trusted owner device pass
_EXEMPT = {
    "/health/live",
    "/health/ready",
    "/login",
    "/logout",
    "/api/atlas/auth/status",
    "/api/atlas/auth/voiceprint",
}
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
    user_ok = (not username) or hmac.compare_digest(username, WEB_USER)
    if WEB_PASS and user_ok and hmac.compare_digest(password, WEB_PASS):
        return True
    if TOKEN and user_ok and hmac.compare_digest(password, TOKEN):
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


def _render_login_html(next_url: str, error_msg: str = "", *, enrolled: bool = True) -> str:
    esc_next = html.escape(_safe_next(next_url), quote=True)
    err_html = f'<div class="err" role="alert">{html.escape(error_msg)}</div>' if error_msg else ""
    key_open = " open" if (error_msg or not enrolled) else ""
    headline = "请开口说「你好 Atlas」" if enrolled else "Hello · 新设备首次认主"
    subline = (
        "正在等待主人专属声纹 · 验证通过后本设备 90 天免验证"
        if enrolled
        else "本机或局域网打开可直接免密进入；公网首次访问请验证激活密钥，进入后录一句声音即可完成声纹认主"
    )
    enrolled_js = "true" if enrolled else "false"
    skip_boot_js = "true" if error_msg else "false"
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>ATLAS · 宇宙声纹门禁</title>
<style>
  @property --beam-ang {{
    syntax: "<angle>";
    inherits: false;
    initial-value: 0deg;
  }}
  @keyframes borderBeamSpin {{
    to {{ --beam-ang: 360deg; }}
  }}
  @keyframes micRipple {{
    0% {{ transform: translate(-50%, -50%) scale(0.88); opacity: 0.55; }}
    100% {{ transform: translate(-50%, -50%) scale(1.92); opacity: 0; }}
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    height: 100%; margin: 0;
    background: #010206; color: #F5F7FA;
    font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Display', 'PingFang SC', 'Segoe UI', sans-serif;
    -webkit-font-smoothing: antialiased;
    overflow: hidden;
  }}
  #cosmos {{
    position: fixed; inset: 0; width: 100%; height: 100%;
    display: block; z-index: 0; pointer-events: none;
  }}
  .stage-wrap {{
    position: relative; z-index: 2;
    min-height: 100dvh; display: grid; place-items: center;
    padding: 20px;
    perspective: 1100px;
  }}
  /* Thick Optical Liquid Obsidian Glass Capsule + 360° Conic Border Beam */
  .gate-card {{
    position: relative;
    width: min(392px, 100%);
    padding: 28px 26px 22px;
    border-radius: 36px;
    background:
      linear-gradient(155deg, rgba(255,255,255,.135) 0%, rgba(255,255,255,.04) 38%, rgba(8,12,22,.68) 100%);
    backdrop-filter: blur(44px) saturate(195%) brightness(1.06);
    -webkit-backdrop-filter: blur(44px) saturate(195%) brightness(1.06);
    box-shadow:
      inset 0 1.5px 0 rgba(255,255,255,.46),
      inset 0 -1px 0 rgba(120,195,255,.22),
      inset 1px 0 0 rgba(120,200,255,.14),
      inset -1px 0 0 rgba(255,186,116,.14),
      0 34px 90px -12px rgba(0,0,0,.85),
      0 0 42px -14px rgba(106,208,255,.22);
    text-align: center;
    opacity: 1;
    transform: translate3d(0, 0, 0) scale(1);
    filter: blur(0px);
    transition:
      opacity .78s cubic-bezier(.16,1,.3,1),
      transform .86s cubic-bezier(.16,1,.3,1),
      filter .72s cubic-bezier(.16,1,.3,1),
      box-shadow .35s ease;
  }}
  /* Hyperspace Warp-In Opening State: pure cosmos first, then glass crystallizes out of deep space */
  body.warp-boot .gate-card {{
    opacity: 0;
    transform: translate3d(0, 18px, -90px) scale(0.88);
    filter: blur(14px);
    pointer-events: none;
    transition: none;
  }}
  body.warp-boot.warp-arrive .gate-card {{
    opacity: 1;
    transform: translate3d(0, 0, 0) scale(1);
    filter: blur(0px);
    pointer-events: auto;
    transition:
      opacity .82s cubic-bezier(.16,1,.3,1),
      transform .92s cubic-bezier(.16,1,.3,1),
      filter .76s cubic-bezier(.16,1,.3,1);
  }}
  .gate-card::after {{
    content: "";
    position: absolute; inset: 1px; border-radius: 35px;
    background: linear-gradient(125deg, rgba(255,255,255,.12) 0%, rgba(255,255,255,.03) 34%, transparent 46%);
    pointer-events: none; z-index: 0;
  }}
  .gate-card::before {{
    content: "";
    position: absolute; inset: 0; border-radius: inherit;
    padding: 1.6px;
    background:
      conic-gradient(
        from var(--beam-ang),
        rgba(106,208,255,.20) 0deg,
        rgba(106,208,255,.92) 48deg,
        rgba(255,253,248,.98) 72deg,
        rgba(255,190,120,.88) 108deg,
        rgba(255,255,255,.14) 158deg,
        rgba(106,208,255,.14) 220deg,
        rgba(255,186,116,.78) 288deg,
        rgba(255,252,245,.90) 312deg,
        rgba(106,208,255,.20) 360deg
      );
    -webkit-mask: linear-gradient(#fff 0 0) content-box, linear-gradient(#fff 0 0);
    -webkit-mask-composite: xor;
    mask-composite: exclude;
    pointer-events: none; z-index: 3;
    animation: borderBeamSpin 8.5s linear infinite;
  }}
  .gate-card.listening::before {{
    animation-duration: 1.85s;
  }}
  .gate-card.unlocked {{
    box-shadow:
      inset 0 1.5px 0 rgba(255,255,255,.62),
      0 0 68px rgba(155,232,255,.42),
      0 32px 86px rgba(0,0,0,.82);
  }}
  .gate-inner {{ position: relative; z-index: 2; }}
  .emblem {{
    display: inline-flex; flex-direction: column; align-items: center; gap: 8px;
    margin-bottom: 16px;
  }}
  .star-pin {{
    width: 22px; height: 22px; color: rgba(232,244,255,.92);
    filter: drop-shadow(0 0 8px rgba(135,212,255,.65));
  }}
  .kicker {{
    font-size: 10.5px; font-weight: 500; letter-spacing: .26em;
    color: rgba(206,224,244,.76); text-transform: uppercase;
  }}
  /* Recessed Dark Optical Lens Well housing the 360° Woven Aurora Halo Circle */
  .lens-well {{
    position: relative;
    width: 176px; height: 176px; margin: 4px auto 20px;
    border-radius: 50%;
    background:
      radial-gradient(circle at 36% 22%, rgba(255,255,255,.09), transparent 44%),
      radial-gradient(circle at 50% 52%, rgba(10,18,34,.72) 0%, rgba(2,4,9,.96) 76%);
    box-shadow:
      inset 0 3px 14px rgba(0,0,0,.88),
      inset 0 1px 0 rgba(255,255,255,.16),
      0 1px 0 rgba(255,255,255,.14),
      0 12px 32px rgba(0,0,0,.55);
    border: 1px solid rgba(255,255,255,.12);
    overflow: hidden;
  }}
  .lens-well canvas {{
    width: 100%; height: 100%; display: block;
  }}
  h1 {{
    margin: 0 0 7px;
    font-size: 20px; font-weight: 500; letter-spacing: .02em;
    color: #F8FAFD;
  }}
  .sub {{
    margin: 0 auto 20px; max-width: 344px; text-wrap: balance;
    font-size: 12.5px; line-height: 1.55;
    color: rgba(196,212,232,.72);
    min-height: 38px;
  }}
  .sub.bad {{ color: #FFB8B8; }}
  .sub.ok {{ color: #A6F4D0; }}
  .mic-zone {{
    position: relative; height: 84px;
    display: grid; place-items: center;
    margin-bottom: 10px;
  }}
  .mic-zone[hidden] {{ display: none; }}
  .rip {{
    position: absolute; left: 50%; top: 50%;
    width: 60px; height: 60px; border-radius: 50%;
    border: 1px solid rgba(150,216,255,.32);
    transform: translate(-50%, -50%);
    pointer-events: none;
    animation: micRipple 2.8s cubic-bezier(.2,.6,.3,1) infinite;
  }}
  .rip.r2 {{ animation-delay: .9s; }}
  .rip.r3 {{ animation-delay: 1.8s; }}
  .gate-card.listening .rip {{
    border-color: rgba(135,224,255,.68);
    animation-duration: 1.35s;
  }}
  .mic-btn {{
    position: relative; z-index: 2;
    width: 60px; height: 60px; border-radius: 50%; border: 0;
    cursor: pointer; display: grid; place-items: center;
    background: radial-gradient(circle at 35% 25%, #FFFFFF 0%, #DCEBFF 72%, #B8D8FF 100%);
    color: #07101C;
    box-shadow:
      0 0 0 5px rgba(255,255,255,.08),
      0 10px 28px rgba(110,195,255,.38),
      inset 0 1.5px 0 #FFFFFF;
    transition: transform .18s cubic-bezier(.2,.8,.2,1), box-shadow .22s ease;
  }}
  .mic-btn:hover {{
    transform: scale(1.06);
    box-shadow: 0 0 0 7px rgba(140,210,255,.16), 0 12px 34px rgba(125,205,255,.52), inset 0 1.5px 0 #FFFFFF;
  }}
  .mic-btn:active {{ transform: scale(.96); }}
  .gate-card.listening .mic-btn {{
    background: radial-gradient(circle at 35% 25%, #FFFFFF 0%, #FFE7C4 78%, #FFC988 100%);
    box-shadow: 0 0 0 8px rgba(255,198,128,.22), 0 12px 36px rgba(255,186,112,.52);
  }}
  .err {{
    padding: 9px 12px; margin: 0 0 12px; border-radius: 14px;
    background: rgba(255,98,98,.14); border: 1px solid rgba(255,118,118,.38);
    color: #FFC4C4; font-size: 12.5px; line-height: 1.45;
  }}
  details.key-drawer {{
    margin-top: 6px;
  }}
  details.key-drawer summary {{
    list-style: none; cursor: pointer; user-select: none;
    font-size: 11.5px; color: rgba(182,198,218,.52);
    padding: 6px 10px; border-radius: 999px; display: inline-block;
    transition: color .2s ease, background .2s ease;
  }}
  details.key-drawer summary::-webkit-details-marker {{ display: none; }}
  details.key-drawer summary:hover {{
    color: rgba(235,244,255,.88);
    background: rgba(255,255,255,.05);
  }}
  .key-form {{
    margin-top: 12px; padding-top: 12px;
    border-top: 1px solid rgba(255,255,255,.08);
    display: flex; flex-direction: column; gap: 9px; text-align: left;
  }}
  .key-in {{
    width: 100%; height: 44px; padding: 0 14px; border-radius: 14px;
    border: 1px solid rgba(255,255,255,.18);
    background: rgba(5,9,18,.62); color: #F5F7FA;
    font-size: 14.5px; outline: none;
    box-shadow: inset 0 1px 3px rgba(0,0,0,.5);
    transition: border-color .2s, box-shadow .2s;
  }}
  .key-in:focus {{
    border-color: rgba(120,210,255,.75);
    box-shadow: 0 0 0 3px rgba(106,208,255,.18);
  }}
  .key-go {{
    width: 100%; height: 42px; border: 0; border-radius: 999px;
    background: linear-gradient(135deg, rgba(245,250,255,.96), rgba(196,228,255,.92));
    color: #06101C; font-size: 14px; font-weight: 600; cursor: pointer;
    box-shadow: 0 6px 20px rgba(110,195,255,.28), inset 0 1px 0 #FFFFFF;
    transition: transform .15s, filter .15s;
  }}
  .key-go:hover {{ filter: brightness(1.04); }}
  .key-go:active {{ transform: scale(.985); }}
</style></head>
<body>
  <canvas id="cosmos" aria-hidden="true"></canvas>
  <main class="stage-wrap">
    <section class="gate-card" id="gateCard" aria-labelledby="gateTitle">
      <div class="gate-inner">
        <div class="emblem">
          <svg class="star-pin" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
            <path d="M12 1.8l2.1 7.6 7.6 2.1-7.6 2.1-2.1 7.6-2.1-7.6-7.6-2.1 7.6-2.1z"/>
          </svg>
          <span class="kicker">ATLAS &middot; VOICEPRINT GATE</span>
        </div>

        <div class="lens-well" aria-hidden="true">
          <canvas id="haloRing"></canvas>
        </div>

        <h1 id="gateTitle">{headline}</h1>
        <p class="sub" id="gateSub">{subline}</p>
        {err_html}

        <div class="mic-zone" id="micZone" {"" if enrolled else "hidden"}>
          <span class="rip r1"></span>
          <span class="rip r2"></span>
          <span class="rip r3"></span>
          <button class="mic-btn" type="button" id="micBtn" aria-label="点击开始主人声纹识别解锁" title="点击说出「你好 Atlas」解锁">
            <svg width="24" height="24" viewBox="0 0 24 24" fill="none">
              <rect x="9" y="3" width="6" height="11" rx="3" fill="currentColor"/>
              <path d="M5.6 10.8a6.4 6.4 0 0 0 12.8 0M12 17.2v3.4M9.2 20.6h5.6" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
            </svg>
          </button>
        </div>

        <details class="key-drawer"{key_open} id="keyDrawer">
          <summary>{"输入新机激活密钥进入设置" if not enrolled else "不方便说话？使用应急密钥"}</summary>
          <form class="key-form" method="post" action="/login">
            <input type="hidden" name="next" value="{esc_next}">
            <input class="key-in" id="p" name="password" type="password" autocomplete="current-password" required placeholder="请输入应急密钥（无需用户名）">
            <button class="key-go" type="submit">进入贾维斯 →</button>
          </form>
        </details>
      </div>
    </section>
  </main>

  <script>
  (() => {{
    const NEXT_URL = {json.dumps(_safe_next(next_url))};
    const ENROLLED = {enrolled_js};
    const BOOT_ID = {json.dumps(SERVER_BOOT_ID)};
    const FORCE_SKIP = {skip_boot_js};
    const REDUCED = matchMedia('(prefers-reduced-motion: reduce)').matches;

    /* ---- 0. Hyperspace Warp-In Opening Sequence (First Visit OR Server Restart!) ---- */
    let needFullWarp = !FORCE_SKIP && !REDUCED;
    try {{
      const lastBoot = localStorage.getItem('atlas_gate_boot_id');
      const seenTab = sessionStorage.getItem('atlas_gate_tab_seen') === '1';
      if (lastBoot !== BOOT_ID) {{
        sessionStorage.removeItem('atlas_boot_seen');
      }} else if (seenTab) {{
        needFullWarp = false;
      }}
      localStorage.setItem('atlas_gate_boot_id', BOOT_ID);
      sessionStorage.setItem('atlas_gate_tab_seen', '1');
    }} catch (_) {{}}

    let warpProg = needFullWarp ? 0.0 : 1.0;   // 0 -> 1 over 1.85s
    let shockProg = needFullWarp ? -0.35 : 1.0;
    if (needFullWarp) {{
      document.body.classList.add('warp-boot');
      setTimeout(() => document.body.classList.add('warp-arrive'), 820);
      setTimeout(() => document.body.classList.remove('warp-boot', 'warp-arrive'), 1880);
      const skipWarp = () => {{
        warpProg = Math.max(warpProg, 0.85);
        document.body.classList.add('warp-arrive');
        setTimeout(() => document.body.classList.remove('warp-boot', 'warp-arrive'), 260);
      }};
      window.addEventListener('pointerdown', skipWarp, {{ once: true, passive: true }});
      window.addEventListener('keydown', skipWarp, {{ once: true, passive: true }});
    }}

    /* ---- 1. True 3D Forward-Flying Cosmic Starfield & Outward Radial Meteor Lines ---- */
    const sky = document.getElementById('cosmos');
    const sctx = sky.getContext('2d');
    const DPR = Math.min(window.devicePixelRatio || 1, 2);
    let W = 1, H = 1, ptrX = 0, ptrY = 0, smX = 0, smY = 0;

    function spawnStar(initial = false) {{
      /* Keep stars off dead-center axis (min radius 0.065) so trajectories fly radially outward around & past the viewer */
      const ang = Math.random() * Math.PI * 2;
      const rad = 0.065 + Math.pow(Math.random(), 0.78) * 1.18;
      const isMeteor = Math.random() < 0.085; /* 8.5% are fast outward-streaking meteor lines! */
      const palette = isMeteor
        ? (Math.random() < 0.35 ? [255, 224, 176] : [148, 222, 255])
        : (Math.random() < 0.24 ? [255, 220, 178] : (Math.random() < 0.65 ? [176, 216, 255] : [244, 248, 255]));
      return {{
        x: Math.cos(ang) * rad,
        y: Math.sin(ang) * rad,
        z: initial ? (0.08 + Math.random() * 1.32) : (1.12 + Math.random() * 0.32),
        sz: isMeteor ? (1.15 + Math.random() * 0.85) : (0.55 + Math.pow(Math.random(), 2.2) * 1.25),
        sp: isMeteor ? (0.34 + Math.random() * 0.28) : (0.065 + Math.random() * 0.095),
        isMeteor,
        rgb: palette,
        tw: Math.random() * 6.28,
      }};
    }}
    const stars = Array.from({{ length: 320 }}, () => spawnStar(true));

    function resizeSky() {{
      W = window.innerWidth; H = window.innerHeight;
      sky.width = Math.round(W * DPR); sky.height = Math.round(H * DPR);
      sctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    }}
    window.addEventListener('resize', resizeSky); resizeSky();
    window.addEventListener('pointermove', e => {{
      ptrX = (e.clientX / Math.max(1, W) - 0.5);
      ptrY = (e.clientY / Math.max(1, H) - 0.5);
    }}, {{ passive: true }});

    /* ---- 2. 360° Woven Silk Aurora Circle + Stardust Halo inside Optical Lens Well ---- */
    const well = document.getElementById('haloRing');
    const wctx = well.getContext('2d');
    well.width = Math.round(176 * DPR); well.height = Math.round(176 * DPR);
    wctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    let voiceEnergy = 0, unlockFlash = 0;

    /* Rich Aurora Palette matching main HUD halo.js (Coral-Orange -> Peach-Gold -> Rose-Orchid -> Sapphire -> Cerulean) */
    const STOPS = [
      [255, 112, 59],
      [255, 181, 97],
      [237, 133, 204],
      [51, 117, 250],
      [97, 194, 255],
      [245, 122, 138],
    ];
    function haloStopRGB(hue, pearlMix, alpha) {{
      const u = ((hue % 1) + 1) % 1 * 6;
      const idx = Math.floor(u) % 6;
      const f = u - Math.floor(u);
      const s = f * f * (3 - 2 * f);
      const a = STOPS[idx], b = STOPS[(idx + 1) % 6];
      let r = a[0] + (b[0] - a[0]) * s;
      let g = a[1] + (b[1] - a[1]) * s;
      let bl = a[2] + (b[2] - a[2]) * s;
      const pm = Math.min(0.85, pearlMix + unlockFlash * 0.65);
      r += (255 - r) * pm;
      g += (248 - g) * pm;
      bl += (238 - bl) * pm;
      return `rgba(${{r|0}},${{g|0}},${{bl|0}},${{alpha.toFixed(3)}})`;
    }}

    /* Pre-seeded outer stardust halo particles diffusing around the circular silk ring */
    const haloDust = Array.from({{ length: 210 }}, (_, i) => {{
      const s = Math.pow(Math.random(), 1.35);
      return {{
        ang: (i / 210) * Math.PI * 2 + (Math.random() - 0.5) * 0.08,
        s,
        rOff: 47 + s * 28,
        sd: Math.random(),
      }};
    }});

    let lastT = performance.now() * 0.001;
    function frame(nowMs) {{
      const t = nowMs * 0.001;
      const dt = Math.min(0.05, Math.max(0.001, t - lastT));
      lastT = t;
      smX += (ptrX - smX) * 0.05; smY += (ptrY - smY) * 0.05;

      if (warpProg < 1) {{
        warpProg = Math.min(1, warpProg + dt / 1.80);
      }}
      if (shockProg < 1) {{
        shockProg = Math.min(1, shockProg + dt / 1.15);
      }}
      /* Warp speed curve: 15x hyperspace surge in Act I, smoothly decelerating to 1x steady 3D cruise */
      const warpBell = warpProg < 1 ? Math.pow(1 - warpProg, 2.2) : 0;
      const speedMul = REDUCED ? 0.2 : (1 + 14.5 * warpBell + voiceEnergy * 2.2);

      /* A. Deep-Cosmos Backdrop + Nebula + 3D Outward-Flying Starlines & Meteor Streaks */
      sctx.fillStyle = '#010206';
      sctx.fillRect(0, 0, W, H);

      const cx = W * 0.5 - smX * 36;
      const cy = H * 0.5 - smY * 26;
      const fov = Math.max(W, H) * 0.52;

      const g1 = sctx.createRadialGradient(W * (0.24 - smX * 0.04), H * (0.56 - smY * 0.04), 10, W * 0.24, H * 0.56, Math.max(W, H) * 0.48);
      g1.addColorStop(0, 'rgba(22,58,118,0.16)');
      g1.addColorStop(0.55, 'rgba(38,22,68,0.08)');
      g1.addColorStop(1, 'rgba(1,2,6,0)');
      sctx.fillStyle = g1; sctx.fillRect(0, 0, W, H);

      const g2 = sctx.createRadialGradient(W * (0.76 - smX * 0.04), H * (0.44 - smY * 0.04), 10, W * 0.76, H * 0.44, Math.max(W, H) * 0.44);
      g2.addColorStop(0, 'rgba(92,62,34,0.11)');
      g2.addColorStop(0.5, 'rgba(26,64,112,0.08)');
      g2.addColorStop(1, 'rgba(1,2,6,0)');
      sctx.fillStyle = g2; sctx.fillRect(0, 0, W, H);

      sctx.lineCap = 'round';
      for (let i = 0; i < stars.length; i++) {{
        const s = stars[i];
        const stepZ = s.sp * speedMul * dt;
        const prevZ = s.z + stepZ * (s.isMeteor ? 3.8 : (1.35 + warpBell * 3.4));
        s.z -= stepZ;

        if (s.z <= 0.045) {{
          stars[i] = spawnStar(false);
          continue;
        }}
        const sx = cx + (s.x / s.z) * fov;
        const sy = cy + (s.y / s.z) * fov;
        if (sx < -80 || sx > W + 80 || sy < -80 || sy > H + 80) {{
          stars[i] = spawnStar(false);
          continue;
        }}
        const tx = cx + (s.x / prevZ) * fov;
        const ty = cy + (s.y / prevZ) * fov;

        const depthFade = Math.min(1, (1.42 - s.z) * 1.15);
        const tw = 0.72 + 0.28 * Math.sin(t * 2.1 + s.tw);
        /* Gently dim stars directly behind the glass card once arrived, keeping full brilliance around periphery */
        const distCenter = Math.hypot(sx - W * 0.5, sy - H * 0.5);
        const cardClear = warpProg > 0.55 ? (0.25 + 0.75 * Math.min(1, Math.max(0, (distCenter - 110) / 160))) : 1.0;
        const alpha = (s.isMeteor ? 0.78 : 0.56) * depthFade * tw * cardClear;
        if (alpha <= 0.015) continue;

        const segLen = Math.hypot(sx - tx, sy - ty);
        const [r, g, b] = s.rgb;
        if (segLen > 1.3 || s.isMeteor || warpBell > 0.05) {{
          /* Outward perspective meteor/star streak ("往屏幕外走的流星线") */
          const grad = sctx.createLinearGradient(tx, ty, sx, sy);
          grad.addColorStop(0, `rgba(${{r}},${{g}},${{b}},0)`);
          grad.addColorStop(1, `rgba(${{r}},${{g}},${{b}},${{alpha.toFixed(3)}})`);
          sctx.strokeStyle = grad;
          sctx.lineWidth = Math.min(2.6, s.sz * (0.75 + 0.55 / Math.max(0.18, s.z)) * 0.55);
          sctx.beginPath();
          sctx.moveTo(tx, ty);
          sctx.lineTo(sx, sy);
          sctx.stroke();
          /* Bright leading head dot ("流星点") */
          sctx.fillStyle = `rgba(255,252,246,${{Math.min(0.95, alpha * 1.18).toFixed(3)}})`;
          sctx.beginPath();
          sctx.arc(sx, sy, Math.min(2.1, s.sz * 0.68), 0, 6.283);
          sctx.fill();
        }} else {{
          sctx.fillStyle = `rgba(${{r}},${{g}},${{b}},${{alpha.toFixed(3)}})`;
          sctx.beginPath();
          sctx.arc(sx, sy, s.sz * (0.6 + 0.4 * depthFade), 0, 6.283);
          sctx.fill();
        }}
      }}

      /* B. Warp-Boot Singularity Star & Radial Shockwave Ring in Act I */
      if (warpBell > 0.01 || (shockProg > 0 && shockProg < 1)) {{
        sctx.save();
        sctx.globalCompositeOperation = 'lighter';
        if (warpBell > 0.02) {{
          const sr = 90 * warpBell;
          const sg = sctx.createRadialGradient(W * 0.5, H * 0.5, 0, W * 0.5, H * 0.5, Math.max(8, sr));
          sg.addColorStop(0, `rgba(255,252,244,${{(0.85 * warpBell).toFixed(3)}})`);
          sg.addColorStop(0.3, `rgba(135,212,255,${{(0.38 * warpBell).toFixed(3)}})`);
          sg.addColorStop(1, 'rgba(106,208,255,0)');
          sctx.fillStyle = sg;
          sctx.beginPath(); sctx.arc(W * 0.5, H * 0.5, sr, 0, 6.283); sctx.fill();
        }}
        if (shockProg > 0 && shockProg < 1) {{
          const ease = 1 - Math.pow(1 - shockProg, 2.3);
          const rr = 18 + Math.max(W, H) * 0.56 * ease;
          const fade = Math.pow(1 - shockProg, 1.75) * 0.45;
          sctx.strokeStyle = `rgba(148,218,255,${{fade.toFixed(3)}})`;
          sctx.lineWidth = 2.2 + 8 * ease;
          sctx.beginPath(); sctx.arc(W * 0.5, H * 0.5, rr, 0, 6.283); sctx.stroke();
        }}
        sctx.restore();
      }}

      /* C. Render 360° Woven Silk Aurora Circle + Stardust Halo inside Optical Lens Well */
      wctx.clearRect(0, 0, 176, 176);
      wctx.globalCompositeOperation = 'lighter';
      const lx = 88, ly = 88;
      const ringUnfurl = warpProg < 1 ? Math.min(1, Math.max(0.15, (warpProg - 0.32) / 0.58)) : 1;
      const unfurlEase = 1 - Math.pow(1 - ringUnfurl, 3);
      const scaleR = (0.25 + 0.75 * unfurlEase) * (1 + voiceEnergy * 0.08);
      const phase = t * (0.42 + voiceEnergy * 1.35);

      /* 1) Outer diffusing dot-matrix stardust cloud */
      for (let i = 0; i < haloDust.length; i++) {{
        const d = haloDust[i];
        const a = d.ang + phase * 0.22;
        const rip = voiceEnergy * 5.5 * Math.sin(a * 6 - t * 14 + d.sd * 6);
        const r = (d.rOff + 2.2 * Math.sin(a * 2 - phase) + rip) * scaleR;
        const px = lx + Math.cos(a) * r;
        const py = ly + Math.sin(a) * r;
        const falloff = Math.pow(1 - d.s, 1.55);
        const shimmer = 0.68 + 0.32 * Math.sin(t * (1.8 + d.sd * 2.6) + d.sd * 30);
        const hue = (a - 2.45) / (Math.PI * 2) + d.s * 0.06 - phase * 0.03;
        wctx.fillStyle = haloStopRGB(hue, 0.12, (0.08 + 0.28 * falloff) * shimmer * unfurlEase);
        wctx.beginPath();
        wctx.arc(px, py, 0.75 + 0.65 * falloff, 0, 6.283);
        wctx.fill();
      }}

      /* 2) Inner woven multi-strand circular aurora silk ribbon (seamless 360° circle!) */
      const nRings = 9, nAng = 156;
      for (let ir = 0; ir < nRings; ir++) {{
        const u = ir / (nRings - 1); /* 0 = crisp inner rim, 1 = soft outer silk edge */
        for (let ia = 0; ia < nAng; ia++) {{
          const a = (ia / nAng) * Math.PI * 2 + phase * 0.28;
          const leftSwell = 0.5 + 0.5 * Math.cos(a - 2.55);
          const audioRip = voiceEnergy * (3.6 * Math.sin(8 * a - t * 15) + 2.2 * Math.cos(13 * a + t * 19));
          const rIn = 38.5 - 1.4 * leftSwell + 0.8 * Math.sin(2 * a - phase * 1.1) + audioRip;
          const rOut = 53.5 + 1.5 * leftSwell + 0.7 * Math.cos(2 * a + phase * 0.8) + voiceEnergy * 3.5;
          const sp1 = Math.sin(u * Math.PI + 2 * a - phase * 1.25);
          const sp2 = Math.cos(u * 4.712 - 3 * a + phase * 0.9 + (ir % 3) * 0.7);
          const uWarp = Math.max(0, Math.min(1, u + 0.13 * sp1 * Math.sin(u * Math.PI)));
          const r = (rIn + (rOut - rIn) * uWarp) * scaleR;
          const px = lx + Math.cos(a) * r;
          const py = ly + Math.sin(a) * r;

          const ridge = Math.pow(Math.max(0, 1 - Math.abs(sp1)), 3.0);
          const innerRim = Math.pow(1 - u, 4.0);
          const pearl = Math.min(0.62, innerRim * 0.52 + ridge * 0.22);
          const alpha = (0.095 + 0.19 * ridge + 0.11 * Math.max(0, sp2) + 0.22 * innerRim)
                        * (1 - 0.45 * Math.pow(u, 2.2))
                        * (0.92 + 0.38 * voiceEnergy) * unfurlEase;
          const hue = (a - 2.45) / (Math.PI * 2) + (ir % 3) * 0.04 + u * 0.07 - phase * 0.03;
          wctx.fillStyle = haloStopRGB(hue, pearl, alpha);
          wctx.beginPath();
          wctx.arc(px, py, 1.05 + 0.45 * innerRim + voiceEnergy * 0.35, 0, 6.283);
          wctx.fill();
        }}
      }}
      wctx.globalCompositeOperation = 'source-over';
      voiceEnergy *= Math.pow(0.08, dt);
      unlockFlash *= Math.pow(0.15, dt);
      requestAnimationFrame(frame);
    }}
    requestAnimationFrame(frame);

    /* ---- 3. Live Microphone 16kHz PCM Capture & Biometric Voiceprint Unlock ---- */
    const card = document.getElementById('gateCard');
    const sub = document.getElementById('gateSub');
    const title = document.getElementById('gateTitle');
    const micBtn = document.getElementById('micBtn');
    const drawer = document.getElementById('keyDrawer');
    let recState = null;

    function setMsg(txt, cls = '') {{
      sub.textContent = txt;
      sub.className = 'sub' + (cls ? ' ' + cls : '');
    }}

    function playUnlockChime() {{
      try {{
        const Ctx = window.AudioContext || window.webkitAudioContext;
        if (!Ctx) return;
        const c = new Ctx();
        const t0 = c.currentTime + 0.01;
        [[528, 0, 0.035], [792, 0.045, 0.028], [1056, 0.09, 0.022]].forEach(([f, d, g]) => {{
          const o = c.createOscillator(), gn = c.createGain();
          o.type = 'sine'; o.frequency.setValueAtTime(f, t0 + d);
          gn.gain.setValueAtTime(0.0001, t0 + d);
          gn.gain.linearRampToValueAtTime(g, t0 + d + 0.015);
          gn.gain.exponentialRampToValueAtTime(0.0001, t0 + d + 0.28);
          o.connect(gn); gn.connect(c.destination);
          o.start(t0 + d); o.stop(t0 + d + 0.30);
        }});
      }} catch (_) {{}}
    }}

    function downsampleTo16kPcmB64(chunks, inRate) {{
      let total = 0;
      for (const c of chunks) total += c.length;
      const merged = new Float32Array(total);
      let off = 0;
      for (const c of chunks) {{ merged.set(c, off); off += c.length; }}
      const outLen = Math.max(1, Math.round(merged.length * 16000 / inRate));
      const pcm = new Int16Array(outLen);
      for (let i = 0; i < outLen; i++) {{
        const srcIdx = i * inRate / 16000;
        const i0 = Math.floor(srcIdx), i1 = Math.min(merged.length - 1, i0 + 1);
        const s = merged[i0] + (merged[i1] - merged[i0]) * (srcIdx - i0);
        const cl = Math.max(-1, Math.min(1, s));
        pcm[i] = cl < 0 ? cl * 0x8000 : cl * 0x7FFF;
      }}
      const bytes = new Uint8Array(pcm.buffer);
      let bin = '';
      for (let i = 0; i < bytes.length; i += 8192) {{
        bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 8192));
      }}
      return btoa(bin);
    }}

    async function stopAndVerify() {{
      if (!recState) return;
      const st = recState;
      recState = null;
      clearTimeout(st.maxTimer);
      try {{ st.proc.disconnect(); st.src.disconnect(); st.stream.getTracks().forEach(t => t.stop()); st.ctx.close(); }} catch (_) {{}}
      card.classList.remove('listening');
      setMsg('正在比对主人 96 维声纹特征…');

      try {{
        const pcm_b64 = downsampleTo16kPcmB64(st.chunks, st.rate);
        const res = await fetch('/api/atlas/auth/voiceprint', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ pcm_b64, sample_rate: 16000, next: NEXT_URL }}),
        }});
        const data = await res.json().catch(() => ({{}}));
        if (res.ok && data.ok) {{
          unlockFlash = 1;
          card.classList.add('unlocked');
          title.textContent = '欢迎回来，主人';
          setMsg('声纹匹配通过 · 正在开启全息舱…', 'ok');
          playUnlockChime();
          setTimeout(() => {{ window.location.replace(data.redirect || NEXT_URL); }}, 420);
          return;
        }}
        setMsg(data.message || '未通过声纹验证，请点击麦克风重说「你好 Atlas」', 'bad');
        if (data.code === 'VOICEPRINT_NOT_ENROLLED' && drawer) drawer.open = true;
      }} catch (_) {{
        setMsg('网络通信异常，请重试或使用下方应急密钥', 'bad');
      }}
    }}

    async function startVoiceUnlock() {{
      if (recState) {{ await stopAndVerify(); return; }}
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {{
        setMsg('当前连接非 HTTPS，浏览器禁用麦克风，请使用 HTTPS 或下方应急密钥', 'bad');
        if (drawer) drawer.open = true;
        return;
      }}
      try {{
        const stream = await navigator.mediaDevices.getUserMedia({{
          audio: {{ echoCancellation: true, noiseSuppression: true, autoGainControl: true }},
        }});
        const Ctx = window.AudioContext || window.webkitAudioContext;
        const ctx = new Ctx();
        const src = ctx.createMediaStreamSource(stream);
        const proc = ctx.createScriptProcessor(4096, 1, 1);
        const chunks = [];
        let voicedFrames = 0, silenceAfterVoice = 0;
        proc.onaudioprocess = e => {{
          const buf = e.inputBuffer.getChannelData(0);
          chunks.push(new Float32Array(buf));
          let sum = 0;
          for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
          const rms = Math.sqrt(sum / buf.length);
          voiceEnergy = Math.max(voiceEnergy, Math.min(1, rms * 9.5));
          if (rms > 0.018) {{ voicedFrames++; silenceAfterVoice = 0; }}
          else if (voicedFrames >= 6) {{ silenceAfterVoice++; }}
          if (voicedFrames >= 8 && silenceAfterVoice >= 6) {{
            stopAndVerify();
          }}
        }};
        src.connect(proc); proc.connect(ctx.destination);
        card.classList.add('listening');
        setMsg('正在聆听… 请清晰说出「你好 Atlas」或「你好贾维斯」');
        const maxTimer = setTimeout(() => stopAndVerify(), 2900);
        recState = {{ stream, ctx, src, proc, chunks, rate: ctx.sampleRate || 48000, maxTimer }};
      }} catch (_) {{
        setMsg('麦克风权限未开启，请允许麦克风权限或使用下方应急密钥', 'bad');
        if (drawer) drawer.open = true;
      }}
    }}

    if (micBtn && ENROLLED) {{
      micBtn.addEventListener('click', startVoiceUnlock);
    }}
  }})();
  </script>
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

    hud_bridge = HudBridge(gateway_url=GATEWAY, gateway_token=TOKEN, model_url=MODEL_URL)
    app.state.hud_bridge = hud_bridge

    def _sync_voiceprint_enrolled() -> bool:
        vp = hud_bridge.voiceprint
        if vp.path.is_file():
            try:
                mtime = vp.path.stat().st_mtime
                if not vp.is_enrolled or mtime > vp._updated_at + 1.0:
                    vp._load()
            except Exception:
                pass
        return vp.is_enrolled

    @app.get("/login")
    def login_page(request: Request, next: str = "/hud/") -> Response:
        if _authorized(request.headers.raw):
            return RedirectResponse(url=_safe_next(next), status_code=302)
        return HTMLResponse(
            _render_login_html(next, enrolled=_sync_voiceprint_enrolled()),
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/login")
    async def login_submit(request: Request) -> Response:
        enrolled = _sync_voiceprint_enrolled()
        client_ip = request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")
        now = time.time()
        recent = [t for t in _LOGIN_FAILURES.get(client_ip, []) if now - t < 60.0]
        _LOGIN_FAILURES[client_ip] = recent
        if len(recent) >= 8:
            return HTMLResponse(
                _render_login_html("/hud/", "尝试过于频繁，请等 1 分钟后再试", enrolled=enrolled),
                status_code=429,
                headers={"Cache-Control": "no-store"},
            )

        raw_body = (await request.body()).decode("utf-8", "replace")
        form = urllib.parse.parse_qs(raw_body, keep_blank_values=True)
        username = (form.get("username", [""])[0] or "").strip()
        password = (form.get("password", [""])[0] or "")
        next_url = _safe_next(form.get("next", ["/hud/"])[0])

        if not _check_credentials(username, password):
            recent.append(now)
            _LOGIN_FAILURES[client_ip] = recent
            return HTMLResponse(
                _render_login_html(next_url, "应急密钥不正确，请重试或使用声纹解锁", enrolled=enrolled),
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
            path="/",
            httponly=True,
            secure=is_https,
            samesite="lax",
        )
        return resp

    @app.get("/api/atlas/jev/status")
    async def jev_status() -> Response:
        st = await hud_bridge.jev_router.probe_status()
        return JSONResponse({"ok": True, **st})

    @app.get("/api/atlas/auth/status")
    def auth_status(request: Request) -> Response:
        return JSONResponse({
            "ok": True,
            "voiceprint_enrolled": _sync_voiceprint_enrolled(),
            "authenticated": _authorized(request.headers.raw),
        })

    @app.post("/api/atlas/auth/voiceprint")
    async def auth_voiceprint(request: Request) -> Response:
        client_ip = request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")
        now = time.time()
        recent = [t for t in _LOGIN_FAILURES.get(client_ip, []) if now - t < 60.0]
        _LOGIN_FAILURES[client_ip] = recent
        if len(recent) >= 8:
            return JSONResponse(
                status_code=429,
                content={"ok": False, "code": "RATE_LIMITED", "message": "声纹尝试过于频繁，请等 1 分钟后再试"},
            )

        if not _sync_voiceprint_enrolled():
            return JSONResponse(
                status_code=403,
                content={
                    "ok": False,
                    "code": "VOICEPRINT_NOT_ENROLLED",
                    "message": "本设备尚未录入主人声纹，请在本机局域网打开完成首次声纹认主，或使用下方激活密钥进入设置。",
                },
            )

        try:
            body = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={"ok": False, "code": "INVALID_JSON", "message": "无效请求格式"})

        b64 = str(body.get("pcm_b64") or "").strip()
        if not b64 or len(b64) > 1_600_000:
            return JSONResponse(status_code=400, content={"ok": False, "code": "INVALID_AUDIO", "message": "录音数据无效或过长"})
        try:
            pcm = base64.b64decode(b64, validate=False)
        except (binascii.Error, ValueError):
            return JSONResponse(status_code=400, content={"ok": False, "code": "INVALID_AUDIO", "message": "音频解码失败"})

        sample_rate = max(8000, min(48000, int(body.get("sample_rate") or 16000)))
        next_url = _safe_next(str(body.get("next") or "/hud/"))

        emb, emb_code = await asyncio.to_thread(extract_voiceprint_embedding, pcm, sample_rate, min_voiced_sec=0.35)
        if emb is None:
            return JSONResponse(
                status_code=400,
                content={"ok": False, "code": emb_code.upper(), "message": "未检测到清晰人声，请靠近麦克风说「你好 Atlas」或「你好贾维斯」"},
            )

        ok_spk, sim = await asyncio.to_thread(hud_bridge.voiceprint.verify, pcm, sample_rate, relax=0.03)
        heard = ""
        if ok_spk:
            try:
                heard = (await asyncio.to_thread(hud_bridge._transcribe_sleep_wake, pcm, sample_rate)).strip()
            except Exception:
                heard = ""
            if heard and len(heard) >= 8 and sim < 0.84:
                low = heard.lower()
                greet_tokens = ("atlas", "jarvis", "阿特拉斯", "亚特拉斯", "贾维斯", "你好", "您好", "我是", "解锁", "开门", "醒醒")
                if not split_wake(heard)[0] and not any(tok in low for tok in greet_tokens):
                    ok_spk = False

        if not ok_spk:
            recent.append(now)
            _LOGIN_FAILURES[client_ip] = recent
            return JSONResponse(
                status_code=401,
                content={
                    "ok": False,
                    "code": "VOICEPRINT_MISMATCH",
                    "score": sim,
                    "message": f"声纹特征未匹配（相似度 {int(round(sim * 100))}%），请主人亲自说「你好 Atlas」",
                },
            )

        _LOGIN_FAILURES.pop(client_ip, None)
        is_https = (request.headers.get("x-forwarded-proto") or request.url.scheme).lower() == "https"
        resp = JSONResponse({
            "ok": True,
            "score": sim,
            "heard": heard,
            "redirect": next_url,
        })
        resp.set_cookie(
            key=COOKIE_NAME,
            value=_make_session_cookie(WEB_USER),
            max_age=COOKIE_TTL_SEC,
            path="/",
            httponly=True,
            secure=is_https,
            samesite="lax",
        )
        return resp

    @app.get("/logout")
    @app.post("/logout")
    def logout(request: Request) -> Response:
        is_https = (request.headers.get("x-forwarded-proto") or request.url.scheme).lower() == "https"
        resp = RedirectResponse(url="/login", status_code=302, headers={"Cache-Control": "no-store", "Clear-Site-Data": '"cookies", "storage"'})
        resp.delete_cookie(COOKIE_NAME, path="/", httponly=True, secure=is_https, samesite="lax")
        return resp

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
    from services.hud.setup_api import create_companion_router, create_music_router, create_router, create_trial_router
    app.include_router(create_router(hud_bridge))
    app.include_router(create_music_router())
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
