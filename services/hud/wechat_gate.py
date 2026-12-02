"""「狮宝网络」WeChat official-account activation gate + cloud hologram asset unlock.

Atlas is free for personal noncommercial use (PolyForm Noncommercial 1.0.0). On first
launch the HUD asks the user to scan a live parameterized QR code and follow the verified
WeChat service account 「狮宝网络」 (https://lionbao.com). The scan is verified through the
public WordPress B2 endpoints (no AppSecret involved):

* ``POST {base}/wp-json/b2/v1/getLoginQrcode``      -> ``{"qrcode": url, "sence_id": id}``
* ``POST {base}/wp-json/b2/v1/sub2apiWechatStatus`` -> ``{"status": ..., "openid": ...}``
  (form field ``code=<sence_id>``; a non-empty ``openid`` proves a real scan + follow)

Once activated, the record ``{openid, sence_id, activated_at}`` is persisted with an
HMAC-SHA256 signature keyed by a locally generated 0600 secret (``data/.wechat_gate_key``),
so a hand-written fake JSON cannot bypass the gate. With ATLAS_WECHAT_REQUIRE_HUD=1 and no valid activation:

* every ``/api/hud/*`` request is answered with HTTP 403 ``WECHAT_ACTIVATION_REQUIRED``;
* the ``/ws/hud`` WebSocket is closed with code 4403 (reason ``WECHAT_ACTIVATION_REQUIRED``);
* ``/hud/`` static assets, ``/health/*``, ``/login``, ``/logout`` and ``/api/atlas/wechat/*``
  stay reachable so the user can complete activation.

Plan C cloud assets: the public repo bundles only one lightweight demo hologram; the six
high-precision models are downloaded per ``openid`` from ``ATLAS_ASSET_HUB_URL`` after
activation, sha256-verified and cached under ``data/holo_cache/`` for instant 3D rendering.
Trial credit: after following, the user clicks once in the 「狮子的宝」 mini program and then
redeems a $1 trial LLM key through ``ATLAS_TRIAL_STATUS_URL`` / ``ATLAS_TRIAL_CLAIM_URL``
(server-side only; the browser never supplies identity, keys or quota).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

import httpx
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from services.hud import hologram

REPO = Path(__file__).resolve().parents[2]

OFFICIAL_ACCOUNT = "狮宝网络"
WEBSITE = "https://lionbao.com"
MINIPROGRAM = "狮子的宝"
QR_BANNER = "/hud/assets/shibao-wechat-qr.png"
GATE_CODE = "WECHAT_ACTIVATION_REQUIRED"
GATE_MESSAGE = "请先使用微信扫码关注「狮宝网络」公众号完成免费激活"
QR_TTL_SECONDS = 110

# Test seam: set to ``lambda: httpx.MockTransport(handler)`` to stub lionbao.com / asset hub.
TRANSPORT_FACTORY: Callable[[], httpx.MockTransport] | None = None

_MODEL_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_FALSY = {"0", "false", "no", "off", ""}


# --------------------------------------------------------------------------- config
def gate_enabled() -> bool:
    """Default ON. Explicit falsy value disables; under pytest the gate is bypassed
    unless a test explicitly opts in with ``ATLAS_WECHAT_GATE_ENABLED=1``."""
    raw = os.environ.get("ATLAS_WECHAT_GATE_ENABLED")
    if raw is not None:
        return raw.strip().lower() not in _FALSY
    return not os.environ.get("PYTEST_CURRENT_TEST")


def lionbao_base() -> str:
    return (os.environ.get("ATLAS_LIONBAO_BASE") or "https://lionbao.com").strip().rstrip("/")


def _repo_path(raw: str) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else REPO / p


def activation_path() -> Path:
    return _repo_path(os.environ.get("ATLAS_WECHAT_ACTIVATION_FILE") or "data/wechat_activation.json")


def gate_key_path() -> Path:
    return activation_path().parent / ".wechat_gate_key"


def asset_hub_url() -> str:
    return (os.environ.get("ATLAS_ASSET_HUB_URL") or "https://lionbao.com/atlas-assets").strip().rstrip("/")


def trial_status_url() -> str:
    return (os.environ.get("ATLAS_TRIAL_STATUS_URL")
            or "https://lionbao.com/wp-json/b2/v1/atlasTrialStatus").strip()


def trial_claim_url() -> str:
    return (os.environ.get("ATLAS_TRIAL_CLAIM_URL")
            or "https://lionbao.com/wp-json/b2/v1/atlasTrialClaim").strip()


# --------------------------------------------------------------------------- signed activation store
def _write_private(path: Path, text: str) -> None:
    """Create/overwrite with 0600 from the start (no world-readable window)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(str(path), 0o600)


def _gate_key() -> bytes:
    path = gate_key_path()
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if raw:
            return bytes.fromhex(raw)
    except (OSError, ValueError):
        pass
    key = secrets.token_hex(32)
    _write_private(path, key + "\n")
    return bytes.fromhex(key)


def _sign(openid: str, sence_id: str, activated_at: str) -> str:
    payload = json.dumps(
        {"openid": openid, "sence_id": sence_id, "activated_at": activated_at},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    return hmac.new(_gate_key(), payload, hashlib.sha256).hexdigest()


def read_activation() -> dict[str, str] | None:
    """Return the activation record only when its HMAC signature verifies."""
    try:
        data = json.loads(activation_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    openid = str(data.get("openid") or "")
    sence_id = str(data.get("sence_id") or "")
    activated_at = str(data.get("activated_at") or "")
    sig = str(data.get("sig") or "")
    if not openid or not sig:
        return None
    try:
        expected = _sign(openid, sence_id, activated_at)
    except (OSError, ValueError):
        return None
    if not hmac.compare_digest(sig, expected):
        return None
    return {"openid": openid, "sence_id": sence_id, "activated_at": activated_at}


def write_activation(openid: str, sence_id: str) -> dict[str, str]:
    activated_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    record = {
        "openid": openid,
        "sence_id": sence_id,
        "activated_at": activated_at,
        "official_account": OFFICIAL_ACCOUNT,
        "sig": _sign(openid, sence_id, activated_at),
    }
    _write_private(activation_path(), json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    return record


def clear_activation() -> None:
    try:
        activation_path().unlink()
    except OSError:
        pass


def mask_openid(openid: str) -> str:
    if not openid:
        return ""
    if len(openid) <= 8:
        return openid[:2] + "***"
    return openid[:4] + "****" + openid[-4:]


def normalize_sence_id(raw: Any) -> str:
    """Pure integer string — upstream may send ints, strings or scientific notation."""
    if isinstance(raw, bool) or raw is None:
        raise ValueError("missing sence_id")
    if isinstance(raw, int):
        return str(raw)
    s = str(raw).strip()
    try:
        return str(int(s))
    except ValueError:
        pass
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise ValueError(f"invalid sence_id: {s!r}") from None
    if d != d.to_integral_value():
        raise ValueError(f"non-integer sence_id: {s!r}")
    return str(int(d))


# --------------------------------------------------------------------------- lionbao.com B2 protocol
def _client(timeout: float) -> httpx.AsyncClient:
    transport = TRANSPORT_FACTORY() if TRANSPORT_FACTORY is not None else None
    return httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=5.0), trust_env=False, transport=transport)


async def fetch_qrcode() -> dict[str, Any]:
    url = f"{lionbao_base()}/wp-json/b2/v1/getLoginQrcode"
    async with _client(12.0) as client:
        resp = await client.post(url, content=b"", headers={"Content-Type": "application/x-www-form-urlencoded"})
    resp.raise_for_status()
    data = resp.json()
    qrcode = str(data.get("qrcode") or "").strip()
    sence_id = normalize_sence_id(data.get("sence_id"))
    if not qrcode:
        raise ValueError("upstream returned an empty qrcode url")
    return {"qrcode": qrcode, "sence_id": sence_id, "ttl_seconds": QR_TTL_SECONDS}


def _extract_subject_id(data: dict[str, Any]) -> str:
    openid = str(data.get("openid") or "").strip()
    if openid:
        return openid
    identity = data.get("identity")
    if isinstance(identity, dict):
        openid = str(identity.get("openid") or "").strip()
        if openid:
            return openid
    # WordPress B2 public /mpLogin returns user/token object once scanned & followed
    user_data = data.get("user_data")
    if isinstance(user_data, dict):
        uid = str(user_data.get("id") or user_data.get("user_id") or "").strip()
        if uid:
            return f"wx_b2_{uid}"
    uid = str(data.get("id") or data.get("user_id") or "").strip()
    if uid:
        return f"wx_b2_{uid}"
    tok = str(data.get("token") or "").strip()
    if tok:
        return "wx_b2_" + hashlib.sha256(tok.encode("utf-8")).hexdigest()[:16]
    return ""


async def poll_status(sence_id: str) -> dict[str, Any]:
    base = lionbao_base()
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    async with _client(12.0) as client:
        resp = await client.post(f"{base}/wp-json/b2/v1/sub2apiWechatStatus", data={"code": sence_id}, headers=headers)
        used_mplogin = False
        if resp.status_code in (401, 403, 404) or resp.status_code >= 500:
            # Automatic fallback to public WordPress B2 /wp-json/b2/v1/mpLogin polling endpoint
            fb = await client.post(f"{base}/wp-json/b2/v1/mpLogin", data={"code": sence_id}, headers=headers)
            if fb.status_code < 400:
                resp = fb
                used_mplogin = True
    resp.raise_for_status()
    data = resp.json()
    if used_mplogin and (data in ("waiting", False, None, "") or (isinstance(data, str) and data.strip().lower() in ("waiting", "pending"))):
        return {"activated": False, "status": "waiting"}
    if not isinstance(data, dict):
        raise ValueError("unexpected upstream payload")
    if isinstance(data.get("data"), dict) and int(data["data"].get("status") or 200) >= 400:
        raise ValueError(str(data.get("message") or "upstream rejected status check"))
    openid = _extract_subject_id(data)
    status = str(data.get("status") or "")
    if openid:
        write_activation(openid, sence_id)
        return {"activated": True, "openid_masked": mask_openid(openid), "status": status or "activated"}
    return {"activated": False, "status": status or "pending"}


# --------------------------------------------------------------------------- $1 trial-key upstream
class TrialUpstreamError(Exception):
    """Structured trial-upstream failure. ``http_status`` None means unreachable/timeout."""

    def __init__(self, message: str, *, http_status: int | None = None, code: str = "") -> None:
        super().__init__(message)
        self.http_status = http_status
        self.code = code


async def fetch_trial_status(openid: str, sence_id: str) -> dict[str, Any]:
    """Ask atlasTrialStatus whether the mini program was clicked and the key claimed.

    Only the server-side signed activation identity is ever sent upstream.
    """
    try:
        async with _client(12.0) as client:
            resp = await client.post(trial_status_url(),
                                     json={"openid": openid, "sence_id": sence_id, "product": "atlas"})
    except httpx.HTTPError as exc:
        raise TrialUpstreamError(f"体验额度接口不可达（{type(exc).__name__}）") from exc
    if resp.status_code in (404, 501):
        raise TrialUpstreamError("体验额度接口暂未就绪", http_status=resp.status_code, code="NOT_DEPLOYED")
    if resp.status_code >= 400:
        raise TrialUpstreamError(f"体验额度接口返回 HTTP {resp.status_code}", http_status=resp.status_code)
    try:
        data = resp.json()
    except ValueError as exc:
        raise TrialUpstreamError("体验额度接口返回了非 JSON 内容") from exc
    if not isinstance(data, dict):
        raise TrialUpstreamError("体验额度接口返回格式不正确")
    return data


async def claim_trial(openid: str, sence_id: str) -> dict[str, Any]:
    """Redeem the one-time $1 trial key. Business rejections raise TrialUpstreamError
    carrying the upstream code/message so the route can pass an honest hint through."""
    try:
        async with _client(30.0) as client:
            resp = await client.post(trial_claim_url(),
                                     json={"openid": openid, "sence_id": sence_id, "product": "atlas"})
    except httpx.HTTPError as exc:
        raise TrialUpstreamError(f"领取接口不可达（{type(exc).__name__}）", code="UNREACHABLE") from exc
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if resp.status_code >= 400 or data.get("ok") is False:
        code = str(data.get("code") or "")
        message = str(data.get("message") or "") or f"领取接口返回 HTTP {resp.status_code}"
        raise TrialUpstreamError(message, http_status=resp.status_code, code=code)
    return data


# --------------------------------------------------------------------------- cloud hologram assets
def _local_holo(model_id: str) -> tuple[Path, str] | None:
    bundled = hologram.SAMPLES / f"{model_id}.holo.json"
    if bundled.is_file():
        return bundled, "bundled"
    cached = hologram.cache_dir() / f"{model_id}.holo.json"
    if cached.is_file():
        return cached, "cache"
    return None


def _catalog_item(m: dict[str, Any]) -> dict[str, Any]:
    model_id = str(m["model_id"])
    local = _local_holo(model_id)
    labels = m.get("labels") or {}
    return {
        "model_id": model_id,
        "title": m.get("title") or model_id,
        "name_zh": m.get("name_zh") or "",
        "desc": m.get("desc") or "",
        "bundled": bool(m.get("bundled")),
        "parts": m.get("parts") or len(labels),
        "point_count": m.get("point_count") or 0,
        "names": [str(v.get("name", k)) for k, v in labels.items()][:14],
        "sha256": m.get("sha256") or "",
        "size_bytes": m.get("size_bytes") or 0,
        "available": local is not None,
        "locked": local is None,
        "source": local[1] if local else "cloud",
    }


# --------------------------------------------------------------------------- HTTP routes
router = APIRouter(prefix="/api/atlas", tags=["atlas-wechat-gate"])


@router.get("/wechat/me")
async def wechat_me() -> dict[str, Any]:
    record = read_activation()
    return {
        "ok": True,
        "gate_enabled": gate_enabled(),
        "require_activation_for_hud": os.environ.get("ATLAS_WECHAT_REQUIRE_HUD", "0") == "1",
        "activated": record is not None,
        "openid_masked": mask_openid(record["openid"]) if record else "",
        "activated_at": record["activated_at"] if record else None,
        "official_account": OFFICIAL_ACCOUNT,
        "website": WEBSITE,
        "miniprogram": MINIPROGRAM,
        "qr_banner": QR_BANNER,
    }


@router.post("/wechat/qr")
async def wechat_qr() -> Response:
    try:
        payload = await fetch_qrcode()
    except Exception as exc:
        return JSONResponse(
            status_code=502,
            content={"ok": False, "code": "WECHAT_QR_UPSTREAM_ERROR",
                     "message": f"获取「狮宝网络」实时二维码失败（{type(exc).__name__}），请稍后重试"},
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse({"ok": True, **payload}, headers={"Cache-Control": "no-store"})


@router.post("/wechat/status")
async def wechat_status(request: Request) -> Response:
    try:
        body = await request.json()
    except Exception:
        body = {}
    raw = body.get("sence_id") if isinstance(body, dict) else None
    try:
        sence_id = normalize_sence_id(raw)
    except ValueError:
        return JSONResponse(status_code=400, content={
            "ok": False, "code": "INVALID_SENCE_ID", "message": "sence_id 缺失或格式不正确"})
    try:
        result = await poll_status(sence_id)
    except Exception as exc:
        return JSONResponse(
            status_code=502,
            content={"ok": False, "code": "WECHAT_STATUS_UPSTREAM_ERROR",
                     "message": f"查询扫码关注状态失败（{type(exc).__name__}），请稍后重试"},
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse({"ok": True, **result}, headers={"Cache-Control": "no-store"})


@router.post("/wechat/logout")
async def wechat_logout() -> dict[str, Any]:
    clear_activation()
    return {"ok": True, "activated": False}


@router.get("/holo/catalog")
async def holo_catalog() -> dict[str, Any]:
    record = read_activation()
    return {
        "ok": True,
        "activated": record is not None,
        "official_account": OFFICIAL_ACCOUNT,
        "website": WEBSITE,
        "miniprogram": MINIPROGRAM,
        "models": [_catalog_item(m) for m in hologram.cloud_catalog()],
    }


@router.post("/holo/unlock")
async def holo_unlock(request: Request) -> Response:
    try:
        body = await request.json()
    except Exception:
        body = {}
    model_id = str(body.get("model_id") or "").strip() if isinstance(body, dict) else ""
    if not _MODEL_ID_RE.fullmatch(model_id):
        return JSONResponse(status_code=400, content={
            "ok": False, "code": "INVALID_MODEL_ID", "message": "model_id 格式不正确"})
    manifest = next((m for m in hologram.cloud_catalog() if m.get("model_id") == model_id), None)
    if manifest is None:
        return JSONResponse(status_code=404, content={
            "ok": False, "code": "UNKNOWN_MODEL", "message": f"未收录的全息模型：{model_id}"})
    record = read_activation()
    if record is None:
        return JSONResponse(status_code=403, content={
            "ok": False, "code": GATE_CODE, "message": GATE_MESSAGE},
            headers={"Cache-Control": "no-store"})

    local = _local_holo(model_id)
    if local is not None:
        return JSONResponse({"ok": True, "model_id": model_id, "cached": True, "source": local[1],
                             "sha256": manifest.get("sha256", ""), "size_bytes": manifest.get("size_bytes", 0)})

    hub = asset_hub_url()
    if not hub:
        return JSONResponse(status_code=503, content={
            "ok": False, "code": "ASSET_HUB_NOT_CONFIGURED",
            "message": "云端资产分发地址未配置（ATLAS_ASSET_HUB_URL），请联系运营或自行部署 scripts/asset_hub_server.py"})
    url = f"{hub}/{model_id}.holo.json"
    try:
        async with _client(60.0) as client:
            resp = await client.get(url, headers={
                "X-Atlas-OpenID": record["openid"],
                "X-Atlas-Sence-ID": record["sence_id"],
            })
        if resp.status_code != 200:
            return JSONResponse(status_code=502, content={
                "ok": False, "code": "ASSET_HUB_ERROR",
                "message": f"云端资产站返回 HTTP {resp.status_code}，请稍后重试"})
        raw = resp.content
    except httpx.HTTPError as exc:
        return JSONResponse(status_code=502, content={
            "ok": False, "code": "ASSET_HUB_UNREACHABLE",
            "message": f"连接云端资产站失败（{type(exc).__name__}），请稍后重试"})

    digest = hashlib.sha256(raw).hexdigest()
    expected = str(manifest.get("sha256") or "")
    if expected and not hmac.compare_digest(digest, expected):
        return JSONResponse(status_code=502, content={
            "ok": False, "code": "ASSET_SHA256_MISMATCH",
            "message": "云端模型校验失败（sha256 不一致），已拒绝落盘，请稍后重试"})

    dest = hologram.cache_dir() / f"{model_id}.holo.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".json.tmp")
    tmp.write_bytes(raw)
    os.replace(str(tmp), str(dest))
    os.chmod(str(dest), 0o644)
    return JSONResponse({"ok": True, "model_id": model_id, "cached": True, "source": "cloud",
                         "sha256": digest, "size_bytes": len(raw)})


# --------------------------------------------------------------------------- ASGI gate middleware
class WechatGateMiddleware:
    """Fail-closed activation gate mounted OUTSIDE the workbench auth middleware.

    Blocks ``/api/hud/*`` (HTTP 403) and ``/ws/hud`` (close 4403) until a valid
    HMAC-signed WeChat activation exists. Everything else — including ``/hud/``
    static files, ``/health/*``, ``/login``, ``/logout`` and ``/api/atlas/wechat/*`` —
    passes through untouched.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if os.environ.get("ATLAS_WECHAT_REQUIRE_HUD", "0") != "1":
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            if path == "/ws/hud" and gate_enabled() and read_activation() is None:
                await send({"type": "websocket.close", "code": 4403, "reason": GATE_CODE})
                return
        elif scope["type"] == "http":
            if (path == "/api/hud" or path.startswith("/api/hud/")) and gate_enabled() and read_activation() is None:
                response = JSONResponse(
                    status_code=403,
                    content={"ok": False, "code": GATE_CODE, "message": GATE_MESSAGE},
                    headers={"Cache-Control": "no-store"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
