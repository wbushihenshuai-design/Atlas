"""Zero-SSH reverse-connected desktop companion hub (server side).

The user's WeChat stays on their own Windows 11 / macOS desktop. A standalone
companion script (`scripts/atlas_wechat_companion.py`) dials OUT to this hub over
WSS — no SSH, no inbound port-forwarding on the user's machine.

Security model:
* HUD Step 5 mints a one-time pairing code `ATLS-XXXX-XXXX` (secrets, 10-min TTL,
  max 5 active, single-use, brute-force rate-limited).
* The companion exchanges the code for a 256-bit random token. The server persists
  ONLY `sha256(token)` plus non-secret device metadata in `setup_store` (0600) —
  the plaintext token never touches server disk.
* The reverse WebSocket authenticates via `Authorization: Bearer <token>` (header
  only, so tokens never hit access logs); invalid/revoked => close 4401, revoke
  => close 4403. Verification is constant-time (`hmac.compare_digest`).
* `execute()` dispatches ONLY whitelisted WeChat actions to the companion, which
  runs the exact same `NativeWeChatDriver` (official client, accessibility only).
  All HUD ban-risk / permission / per-action approval gates stay upstream in
  `slim_core` / `SlimPluginHub.check_policy` — the hub never bypasses them.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

from services.hud import setup_store
from services.hud.wechat_native import ACTION_ALIASES, NATIVE_ACTIONS, UNSUPPORTED_NATIVE

# Every action name the HUD / slim_plugins may route here (native set + legacy aliases).
COMPANION_ACTIONS = frozenset(NATIVE_ACTIONS | set(ACTION_ALIASES) | set(UNSUPPORTED_NATIVE))

_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no I/O/0/1 ambiguity
_MAX_ACTIVE_CODES = 5
_MAX_FAILED_PER_MINUTE = 10
_STATUS_FIELDS = ("os", "hostname", "installed", "running", "login_state", "ui_automation_ready", "message")


def _err_json(code: str, message: str, **extra: Any) -> str:
    return json.dumps({"ok": False, "code": code, "message": message, **extra}, ensure_ascii=False)


def _clean_meta_str(value: Any, limit: int = 80) -> str:
    return "".join(ch for ch in str(value or "") if ch.isprintable())[:limit]


class WeChatCompanionHub:
    """One paired desktop companion at a time; pending exec futures keyed by req_id."""

    def __init__(self) -> None:
        self._codes: dict[str, float] = {}  # code -> monotonic expiry
        self._failures: list[float] = []    # failed exchange timestamps (per-minute cap)
        self._ws: WebSocket | None = None
        self.connected: bool = False
        self.remote_status: dict[str, Any] = {}
        self._pending: dict[str, asyncio.Future] = {}

    # -- pairing ---------------------------------------------------------------
    def create_pair_code(self, ttl_sec: int = 600) -> dict[str, Any]:
        now = time.monotonic()
        self._codes = {c: exp for c, exp in self._codes.items() if exp > now}
        while len(self._codes) >= _MAX_ACTIVE_CODES:
            self._codes.pop(next(iter(self._codes)))  # evict oldest, keep the cap
        code = "ATLS-{}-{}".format(
            "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4)),
            "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4)),
        )
        self._codes[code] = now + max(30, int(ttl_sec))
        return {"ok": True, "code": code, "expires_in": max(30, int(ttl_sec))}

    def exchange_pair_code(self, code: str, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        now = time.monotonic()
        self._failures = [t for t in self._failures if now - t < 60.0]
        if len(self._failures) >= _MAX_FAILED_PER_MINUTE:
            return {"ok": False, "code": "RATE_LIMITED", "message": "配对尝试过于频繁，请 1 分钟后再试。"}
        normalized = str(code or "").strip().upper()
        expiry = self._codes.get(normalized)
        if expiry is None or expiry <= now:
            self._codes.pop(normalized, None)
            self._failures.append(now)
            return {"ok": False, "code": "INVALID_CODE", "message": "配对码无效或已过期，请在 HUD 第 5 步重新生成。"}
        del self._codes[normalized]  # single-use: consumed even if persistence fails below
        meta = meta if isinstance(meta, dict) else {}
        token = secrets.token_urlsafe(32)
        device_id = _clean_meta_str(meta.get("device_id")) or f"dev-{secrets.token_hex(6)}"
        record = {
            "token_hash": hashlib.sha256(token.encode("utf-8")).hexdigest(),
            "device_id": device_id,
            "os": _clean_meta_str(meta.get("os"), 40),
            "hostname": _clean_meta_str(meta.get("hostname")),
            "paired_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        }
        setup_store.update({"wechat_companion": record})
        return {"ok": True, "token": token, "device_id": device_id}

    def verify_token(self, token: str) -> bool:
        stored = setup_store.read().get("wechat_companion", {}).get("token_hash", "")
        if not stored or not token:
            return False
        digest = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
        return hmac.compare_digest(digest, str(stored))

    # -- reverse WebSocket -------------------------------------------------------
    @property
    def is_connected(self) -> bool:
        return self.connected and self._ws is not None

    def _fail_pending(self, code: str, message: str) -> None:
        for req_id, fut in list(self._pending.items()):
            if not fut.done():
                fut.set_result(_err_json(code, message))
            self._pending.pop(req_id, None)

    def _apply_status(self, payload: dict[str, Any]) -> None:
        for field in _STATUS_FIELDS:
            if field not in payload:
                continue
            value = payload[field]
            if field in ("installed", "running", "ui_automation_ready"):
                self.remote_status[field] = value is True
            else:
                self.remote_status[field] = _clean_meta_str(value, 200)
        self.remote_status["last_seen"] = time.time()

    async def handle_ws(self, ws: WebSocket) -> None:
        await ws.accept()
        auth = ws.headers.get("authorization", "")
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "bearer" or not self.verify_token(token.strip()):
            await ws.close(code=4401)
            return
        previous = self._ws
        if previous is not None and previous is not ws:
            self._fail_pending("COMPANION_REPLACED", "伴侣连接已被新会话替换，本次操作未执行。")
            try:
                await previous.close(code=4409)
            except Exception:
                pass
        self._ws = ws
        self.connected = True
        stored = setup_store.read().get("wechat_companion", {})
        self.remote_status = {
            "device_id": stored.get("device_id", ""),
            "os": stored.get("os", ""),
            "hostname": stored.get("hostname", ""),
            "last_seen": time.time(),
        }
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = str(msg.get("type") or "")
                if mtype in ("hello", "heartbeat", "status"):
                    self._apply_status(msg)
                elif mtype == "result":
                    req_id = str(msg.get("req_id") or "")
                    fut = self._pending.pop(req_id, None)
                    if fut is not None and not fut.done():
                        output = msg.get("output")
                        fut.set_result(output if isinstance(output, str) else json.dumps(output, ensure_ascii=False))
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            if self._ws is ws:
                self._ws = None
                self.connected = False
                self._fail_pending("COMPANION_DISCONNECTED", "桌面伴侣连接已断开，本次操作未执行。")

    # -- dispatch ------------------------------------------------------------------
    async def execute(self, action: str, args: dict[str, Any] | None = None, timeout: float = 45.0) -> str:
        act = str(action or "").strip()
        if act not in COMPANION_ACTIONS:
            return _err_json("UNKNOWN_ACTION", f"未知的微信伴侣动作: {act}", action=act)
        if not self.is_connected or self._ws is None:
            return _err_json("COMPANION_DISCONNECTED", "桌面伴侣未连接：请在你的 Win11/Mac 电脑运行伴侣脚本，或在 HUD 第 5 步重新配对。")
        req_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._ws.send_text(json.dumps({
                "type": "exec", "req_id": req_id, "action": act, "args": dict(args or {}),
            }, ensure_ascii=False))
            return str(await asyncio.wait_for(fut, timeout=max(1.0, float(timeout))))
        except asyncio.TimeoutError:
            return _err_json("COMPANION_TIMEOUT", f"桌面伴侣 {timeout:.0f}s 内未返回结果，请勿盲目重试写操作。", action=act)
        except Exception as exc:
            return _err_json("COMPANION_DISCONNECTED", f"桌面伴侣通信失败：{type(exc).__name__}: {exc}")
        finally:
            self._pending.pop(req_id, None)

    # -- revoke & public status -------------------------------------------------------
    async def revoke(self) -> None:
        setup_store.update({"wechat_companion": {}})
        self._fail_pending("COMPANION_REVOKED", "配对已在服务端吊销，本次操作未执行。")
        ws, self._ws = self._ws, None
        self.connected = False
        self.remote_status = {}
        if ws is not None:
            try:
                await ws.close(code=4403)
            except Exception:
                pass

    def status_dict(self) -> dict[str, Any]:
        stored = setup_store.read().get("wechat_companion", {})
        remote = self.remote_status if self.is_connected else {}
        return {
            "paired": bool(stored.get("token_hash")),
            "connected": self.is_connected,
            "device_id": remote.get("device_id") or stored.get("device_id", ""),
            "os": remote.get("os") or stored.get("os", ""),
            "hostname": remote.get("hostname") or stored.get("hostname", ""),
            "login_state": remote.get("login_state", ""),
            "running": remote.get("running", False),
            "installed": remote.get("installed", False),
            "ui_automation_ready": remote.get("ui_automation_ready", False),
            "message": remote.get("message", ""),
            "last_seen": remote.get("last_seen"),
        }