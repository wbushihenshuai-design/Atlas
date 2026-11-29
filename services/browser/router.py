"""Browser owner HTTP/WS face (P05): capabilities, launch/close, bind/observe,
batched CDP actions, raw PNG screenshots and the same-target workbench mirror.

Why this module exists: ``services/browser/*`` already owns the whole safety core
— per-OS executable discovery + isolated-profile launcher (``launcher.py``), the
minimal CDP client (``cdp.py``), the authoritative target binding
(``target.py``), the projection mirror (``mirror.py``) and the bound action
surface (``service.py``) — but none of it was reachable over HTTP. This module is
*only* their wire projection. Every rule stays where the owner put it: the
ephemeral debug port is read from ``DevToolsActivePort`` (never a fixed 9222),
the profile is an application-owned ``--user-data-dir`` (never a personal one),
each session has exactly one authoritative target, and the mirror projects the
SAME target the action surface drives instead of opening a second page.

State discipline: exactly ONE browser per process. ``BrowserRuntime`` is the
module-level singleton (``default_runtime``) holding the session, its CDP
connection and the lock that serialises launch/bind/actions/close, so two
concurrent requests can never start a second Chromium. The lock is created per
running event loop because Starlette's ``TestClient`` serves each request on its
own loop; production (uvicorn) has exactly one.

Capability declaration vs. action surface: ``BROWSER_CAPABILITIES`` in
``adapter.py`` is the frozen declaration (navigate/observe/screenshot/close) and
``/capabilities`` reports exactly that set. ``/actions`` additionally accepts
``click``/``type``, which dispatch CDP page-level input on the bound target
(never desktop-global input — that is the desktop owner, P06); the batch result
reports each kind as-is rather than pretending the declared set grew.

Error contract: every failure is ``{"error": {"code", "message", "retryable"}}``
with a semantic status (4xx client, 5xx internal, 503 capability unavailable)
and no traceback ever reaches the caller — an unexpected exception is reported
as ``INTERNAL``. The websocket face reports the same envelope inside an event
frame before closing.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import inspect
import json
import os
import platform
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response

from services.browser.adapter import BROWSER_CAPABILITIES
from services.browser.cdp import CDPConnection, CDPTransport
from services.browser.launcher import BrowserLauncher, find_executable
from services.browser.mirror import BrowserMirror
from services.browser.profile import BrowserError, dedicated_profile_dir
from services.browser.service import BrowserService
from services.browser.target import TargetBinding
from services.browser.ws import connect_browser_ws

__all__ = ["BrowserRuntime", "BrowserSession", "create_router", "default_runtime"]

OWNER = "browser"
VERSION = "0.2.0"
INTERNAL_PREFIX = "/internal/v1/browser"
HEALTH_PATH = "/health"
LIVE_ALIAS_PATH = "/health/live"

# One platform-agnostic CDP backend (adapter.py: the per-OS difference is only
# *which* executable is discovered, not what the bound target can do).
BACKEND = "chromium"

# Body field names accepted by each write route (unknown fields are refused so a
# typo cannot silently do nothing).
_LAUNCH_FIELDS = frozenset({"url", "profile", "headless"})
_CLOSE_FIELDS = frozenset({"pid"})
_BIND_FIELDS = frozenset({"ws_endpoint", "target_id"})
_ACTION_BODY_FIELDS = frozenset({"actions"})
_ACTION_FIELDS = frozenset({"kind", "url", "selector", "text", "x", "y"})
ACTION_KINDS = ("navigate", "click", "type", "screenshot", "close")

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

# Close code sent when the websocket face cannot serve a mirror at all (the
# 4400-4999 range is application-defined); the matching error event frame always
# precedes it, so a client never has to guess.
_WS_NOT_BOUND_CODE = 4409

_ERROR_STATUS = {
    "VALIDATION_FAILED": 400,
    "UNAUTHENTICATED": 401,
    "FORBIDDEN": 403,
    "FEATURE_DISABLED": 403,
    "NOT_FOUND": 404,
    "SELECTOR_NOT_FOUND": 404,
    "BROWSER_NOT_BOUND": 409,
    "BROWSER_ALREADY_RUNNING": 409,
    "TARGET_MISMATCH": 409,
    "TARGET_LOST": 410,
    "INTERNAL": 500,
    "BROWSER_LAUNCH_FAILED": 500,
    "CDP_ERROR": 502,
    "BROWSER_UNAVAILABLE": 503,
    "CDP_PORT_UNAVAILABLE": 503,
    "CDP_CONNECT_FAILED": 503,
}


# --------------------------------------------------------------------- helpers
def _envelope(exc: BrowserError) -> dict[str, Any]:
    """The one error shape served on this face (no host paths, no traceback)."""
    return {"code": exc.code, "message": exc.message, "retryable": bool(exc.retryable)}


def _error_response(exc: BrowserError) -> JSONResponse:
    return JSONResponse(status_code=_ERROR_STATUS.get(exc.code, 500),
                        content={"error": _envelope(exc)})


def _unexpected() -> JSONResponse:
    # Fail closed: an unexpected exception becomes the house envelope instead of
    # a 500 page carrying internals.
    return _error_response(BrowserError("INTERNAL", "browser request failed"))


async def _json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        raise BrowserError("VALIDATION_FAILED", "request body must be JSON") from None
    if not isinstance(body, dict):
        raise BrowserError("VALIDATION_FAILED", "request body must be a JSON object")
    return body


def _check_fields(payload: dict[str, Any], allowed: frozenset[str], *, what: str) -> None:
    unknown = sorted(set(payload) - set(allowed))
    if unknown:
        raise BrowserError("VALIDATION_FAILED",
                           f"{what} accepts only {sorted(allowed)}; got unsupported field(s) {unknown}")


def _assert_http_url(url: Any) -> str:
    if not isinstance(url, str) or urlsplit(url).scheme not in ("http", "https"):
        raise BrowserError("VALIDATION_FAILED", "only http/https URLs can be navigated")
    return url


def _as_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return "" if value is None else str(value)


def _parse_ws_endpoint(endpoint: Any) -> tuple[str, int, str]:
    """Parse and restrict a browser CDP websocket endpoint (loopback only)."""
    if not isinstance(endpoint, str) or not endpoint:
        raise BrowserError("VALIDATION_FAILED", "ws_endpoint must be a ws:// URL")
    parts = urlsplit(endpoint)
    if parts.scheme != "ws":
        raise BrowserError("VALIDATION_FAILED", "ws_endpoint must be a ws:// URL")
    host = parts.hostname or ""
    if host not in _LOOPBACK_HOSTS:
        # Same rule as services/browser/ws.py: a CDP endpoint is never remote.
        raise BrowserError("FORBIDDEN", "browser CDP endpoint must be loopback")
    port = parts.port or 0
    if not 1 <= port <= 65535:
        raise BrowserError("VALIDATION_FAILED", "ws_endpoint must carry a valid port")
    path = parts.path or ""
    if not path:
        raise BrowserError("VALIDATION_FAILED", "ws_endpoint must carry the devtools path")
    return host, port, path


async def _default_connect(endpoint: str) -> CDPTransport:
    host, port, path = _parse_ws_endpoint(endpoint)
    return await connect_browser_ws(port, path, host=host)


async def _evaluate_value(service: BrowserService, expression: str) -> Any:
    result = await service.evaluate(expression)
    return result.get("result", {}).get("value")


async def _close_quietly(connection: CDPConnection | None) -> None:
    if connection is None:
        return
    try:
        await connection.close()
    except Exception:  # noqa: BLE001 - best-effort teardown of our own connection
        pass


async def _mirror_cleanup(mirror_obj: Any) -> None:
    """Release what a mirror held (a projection holds no target of its own)."""
    closer = getattr(mirror_obj, "close", None)
    if not callable(closer):
        return
    try:
        result = closer()
        if inspect.isawaitable(result):
            await result
    except Exception:  # noqa: BLE001 - a dead client must not raise on cleanup
        pass


async def _ws_send(websocket: WebSocket, payload: dict[str, Any]) -> bool:
    try:
        await websocket.send_json(payload)
        return True
    except Exception:  # noqa: BLE001 - a vanished client is a disconnect, not a 500
        return False


# -------------------------------------------------------------------- session
@dataclass
class BrowserSession:
    """One bound browser: OUR process (if we started it) + its CDP connection."""

    pid: int | None
    process: Any
    debug_port: int | None
    ws_endpoint: str
    profile_dir: Path | None
    target_id: str
    connection: CDPConnection
    service: BrowserService
    last_png: bytes | None = field(default=None, repr=False)
    last_sha256: str | None = None

    @property
    def binding(self) -> TargetBinding:
        return self.service.binding


# -------------------------------------------------------------------- runtime
Connect = Callable[[str], Awaitable[CDPTransport]]


class BrowserRuntime:
    """Process-wide browser state machine behind the HTTP/WS face.

    Holds at most one ``BrowserSession``; every mutating entry point runs under
    one lock so launch cannot race launch (two Chromiums) and an action batch
    cannot interleave with close.
    """

    def __init__(
        self,
        *,
        profile_base: str | Path,
        find_executable_fn: Callable[[], Path] | None = None,
        launcher: BrowserLauncher | None = None,
        connect: Connect | None = None,
        platform_name: str | None = None,
        environ: dict[str, str] | None = None,
        startup_timeout: float = 15.0,
        default_headless: bool = False,
        mirror_factory: Callable[[BrowserService], Any] | None = None,
        frame_interval: float = 0.5,
    ) -> None:
        self._profile_base = Path(profile_base)
        self._find_executable = find_executable_fn or find_executable
        self._launcher = launcher or BrowserLauncher()
        self._connect = connect or _default_connect
        self._platform_name = platform_name or platform.system()
        self._environ = environ if environ is not None else os.environ
        self._startup_timeout = startup_timeout
        # Mutable process-level default: the composed app applies its env knob to
        # an injected runtime (body["headless"] always wins).
        self.default_headless = bool(default_headless)
        self._mirror_factory = mirror_factory
        # A non-positive cadence would spin the mirror loop without ever sending.
        self.frame_interval = float(frame_interval) if frame_interval > 0 else 0.5
        self._session: BrowserSession | None = None
        self._lock_object: asyncio.Lock | None = None
        self._lock_loop: Any = None

    # -- plumbing ----------------------------------------------------------
    @property
    def session(self) -> BrowserSession | None:
        return self._session

    def _lock(self) -> asyncio.Lock:
        """Lock for the CURRENT loop.

        TestClient serves each request on a fresh event loop, and an
        ``asyncio.Lock`` created on one loop cannot be awaited on another; a
        per-loop instance keeps the serialisation guarantee in production
        (single loop) without cross-loop binding in tests.
        """
        loop = asyncio.get_running_loop()
        if self._lock_loop is not loop:
            self._lock_object = asyncio.Lock()
            self._lock_loop = loop
        return self._lock_object

    def _require_session(self) -> BrowserSession:
        if self._session is None:
            raise BrowserError("BROWSER_NOT_BOUND", "no bound browser session; launch or bind first")
        return self._session

    def _require_display(self) -> None:
        """Linux without DISPLAY can only run headless (VM202 reality).

        Fail with an actionable 503 instead of letting Chromium burn the startup
        timeout on a connection-less X server.
        """
        if self._platform_name != "Linux":
            return
        if self._environ.get("DISPLAY") or self._environ.get("WAYLAND_DISPLAY"):
            return
        raise BrowserError("BROWSER_UNAVAILABLE",
                           "no DISPLAY/WAYLAND_DISPLAY on this host; launch with headless=true "
                           "or under Xvfb")

    # -- capabilities ------------------------------------------------------
    async def capabilities(self) -> dict[str, Any]:
        """Declared backend + the frozen capability set + discovery result.

        ``find_executable`` touches the disk (per-OS candidate list), so it runs
        off the event loop. A host with no installed Chromium keeps answering —
        ``executable`` is null and the declaration is unchanged.
        """
        executable: str | None = None
        try:
            executable = str(await asyncio.to_thread(self._find_executable))
        except BrowserError:
            executable = None
        return {
            "backend": BACKEND,
            "capabilities": sorted(BROWSER_CAPABILITIES),
            "executable": executable,
        }

    # -- launch ------------------------------------------------------------
    def _launch_blocking(self, executable: Path, profile_dir: Path,
                         headless: bool) -> tuple[Any, int, str]:
        """Popen + DevToolsActivePort poll; blocking, so it runs in a thread."""
        process = self._launcher.launch(executable, profile_dir, headless=headless)
        try:
            port, ws_path = self._launcher.wait_endpoint(profile_dir, timeout=self._startup_timeout)
        except BrowserError:
            # Reclaim only OUR child; a half-started Chromium must not linger.
            self._launcher.stop()
            raise
        return process, port, ws_path

    async def _attach_to_page(self, connection: CDPConnection,
                              target_id: str | None) -> tuple[str, str]:
        """Attach one authoritative page target (create about:blank if needed)."""
        if not target_id:
            discovered = await connection.command("Target.getTargets", {})
            pages = [entry for entry in discovered.get("targetInfos", [])
                     if entry.get("type") == "page" and entry.get("targetId")]
            if pages:
                target_id = pages[0]["targetId"]
            else:
                created = await connection.command("Target.createTarget", {"url": "about:blank"})
                target_id = created.get("targetId")
        if not target_id:
            raise BrowserError("CDP_ERROR", "browser exposed no page target")
        attached = await connection.command(
            "Target.attachToTarget", {"targetId": target_id, "flatten": True})
        session_id = attached.get("sessionId")
        if not session_id:
            raise BrowserError("CDP_ERROR", "browser did not return a flat target session")
        return target_id, session_id

    async def launch(self, *, url: str | None = None, profile: str | None = None,
                     headless: bool | None = None) -> dict[str, Any]:
        """Start an isolated, visible-by-default Chromium and bind its first page."""
        async with self._lock():
            if self._session is not None:
                raise BrowserError("BROWSER_ALREADY_RUNNING",
                                   "one browser per process; close the running session first")
            want_headless = self.default_headless if headless is None else bool(headless)
            if not want_headless:
                self._require_display()
            if url is not None:
                _assert_http_url(url)  # refuse before starting a browser
            # Per-OS candidate discovery stats the disk; keep it off the loop.
            executable = await asyncio.to_thread(self._find_executable)  # -> 503 when absent
            profile_id = profile or f"session-{uuid.uuid4().hex[:12]}"
            profile_dir = dedicated_profile_dir(self._profile_base, profile_id)

            try:
                process, port, ws_path = await asyncio.to_thread(
                    self._launch_blocking, executable, profile_dir, want_headless)
            except BrowserError as exc:
                # The DevTools endpoint never appeared (or the launch itself was
                # refused): one code for every launch failure, retryable.
                raise BrowserError("BROWSER_LAUNCH_FAILED",
                                   f"browser did not expose a CDP endpoint: {exc.message}",
                                   retryable=True) from None

            ws_endpoint = f"ws://127.0.0.1:{port}{ws_path}"
            connection: CDPConnection | None = None
            try:
                connection = CDPConnection(await self._connect(ws_endpoint))
                target_id, session_id = await self._attach_to_page(connection, None)
                service = BrowserService(connection, TargetBinding(session_id, target_id))
                session = BrowserSession(
                    pid=_as_int(getattr(process, "pid", None)),
                    process=process, debug_port=port, ws_endpoint=ws_endpoint,
                    profile_dir=profile_dir, target_id=target_id,
                    connection=connection, service=service)
                if url is not None:
                    await service.navigate(url)
            except BrowserError as exc:
                await _close_quietly(connection)
                self._launcher.stop()
                raise BrowserError("BROWSER_LAUNCH_FAILED",
                                   f"browser did not accept a CDP session: {exc.message}",
                                   retryable=True) from None

            self._session = session
            return {
                "pid": session.pid,
                "debug_port": port,
                "ws_endpoint": ws_endpoint,
                "target_id": target_id,
                "bound": True,
            }

    # -- bind --------------------------------------------------------------
    async def bind(self, ws_endpoint: str, target_id: str) -> dict[str, Any]:
        """Attach one authoritative target on an existing loopback CDP endpoint."""
        async with self._lock():
            if not isinstance(target_id, str) or not target_id:
                raise BrowserError("VALIDATION_FAILED", "target_id must be a non-empty string")
            _host, port, _path = _parse_ws_endpoint(ws_endpoint)
            current = self._session
            if current is not None and current.ws_endpoint != ws_endpoint:
                # Re-binding a different browser would orphan the process we own.
                raise BrowserError("BROWSER_ALREADY_RUNNING",
                                   "a session is already bound to another endpoint; close it first")
            if current is not None:
                connection = current.connection
                # Release the previous flat session so repeated binds do not
                # accumulate attached sessions in the same browser.
                try:
                    await connection.command(
                        "Target.detachFromTarget",
                        {"sessionId": current.binding.session_id})
                except BrowserError:
                    pass  # an already-gone session is not a bind failure
            else:
                connection = CDPConnection(await self._connect(ws_endpoint))

            try:
                target, session_id = await self._attach_to_page(connection, target_id)
                service = BrowserService(connection, TargetBinding(session_id, target))
                url = _as_text(await _evaluate_value(service, "location.href"))
                title = _as_text(await _evaluate_value(service, "document.title"))
            except BrowserError:
                if current is None:
                    # A bind that failed on a fresh connection must not leak it.
                    await _close_quietly(connection)
                raise

            if current is not None:
                # Same browser, new authoritative target: keep ownership metadata.
                self._session = BrowserSession(
                    pid=current.pid, process=current.process, debug_port=current.debug_port,
                    ws_endpoint=current.ws_endpoint, profile_dir=current.profile_dir,
                    target_id=target, connection=connection, service=service)
            else:
                self._session = BrowserSession(
                    pid=None, process=None, debug_port=port, ws_endpoint=ws_endpoint,
                    profile_dir=None, target_id=target, connection=connection, service=service)
            return {"bound": True,
                    "target": {"target_id": target, "session_id": session_id,
                               "url": url, "title": title}}

    # -- observe / screenshot ---------------------------------------------
    async def _capture(self, session: BrowserSession) -> bytes:
        """CDP capture -> raw PNG bytes; the digest is cached for ``observe``."""
        result = await session.service.screenshot()
        data = result.get("data")
        if not isinstance(data, str) or not data:
            raise BrowserError("CDP_ERROR", "browser returned no screenshot data")
        try:
            png = base64.b64decode(data, validate=True)
        except (ValueError, binascii.Error):
            raise BrowserError("CDP_ERROR", "browser screenshot payload is not base64") from None
        session.last_png = png
        session.last_sha256 = hashlib.sha256(png).hexdigest()
        return png

    async def observe(self) -> dict[str, Any]:
        session = self._require_session()
        url = _as_text(await _evaluate_value(session.service, "location.href"))
        title = _as_text(await _evaluate_value(session.service, "document.title"))
        digest: str | None = None
        try:
            await self._capture(session)
            digest = session.last_sha256
        except BrowserError:
            # The projection still reports the bound target; a capture failure is
            # honestly null rather than a fabricated hash.
            digest = None
        return {"url": url, "title": title, "bound": True, "screenshot_sha256": digest}

    async def screenshot_bytes(self) -> bytes:
        session = self._require_session()
        return await self._capture(session)

    # -- close -------------------------------------------------------------
    async def close(self, *, pid: int | None = None) -> dict[str, Any]:
        async with self._lock():
            return await self._close_locked(pid=pid)

    async def _close_locked(self, *, pid: int | None = None) -> dict[str, Any]:
        """Close OUR session; a process we did not start is never reclaimed."""
        session = self._session
        if session is None:
            return {"closed": False}
        if pid is not None and pid != session.pid:
            # Naming a foreign (or unknown) pid must not touch anything.
            return {"closed": False}
        self._session = None
        await _close_quietly(session.connection)
        if session.process is not None and session.pid is not None:
            self._launcher.stop()
        return {"closed": True}

    # -- actions -----------------------------------------------------------
    async def _selector_point(self, session: BrowserSession, selector: str) -> tuple[int, int]:
        expression = (
            "(function(){const el=document.querySelector(" + json.dumps(selector) + ");"
            "if(!el) return null;const r=el.getBoundingClientRect();"
            "return JSON.stringify({x:Math.round(r.left+r.width/2),"
            "y:Math.round(r.top+r.height/2)});})()"
        )
        value = await _evaluate_value(session.service, expression)
        if not isinstance(value, str) or not value:
            raise BrowserError("SELECTOR_NOT_FOUND", f"no element matches selector {selector!r}")
        try:
            point = json.loads(value)
            return int(point["x"]), int(point["y"])
        except (ValueError, KeyError, TypeError):
            raise BrowserError("SELECTOR_NOT_FOUND",
                               f"selector {selector!r} has no clickable box") from None

    async def _click(self, session: BrowserSession, action: dict[str, Any]) -> dict[str, Any]:
        selector = action.get("selector")
        x, y = _as_int(action.get("x")), _as_int(action.get("y"))
        if selector:
            x, y = await self._selector_point(session, selector)
        if x is None or y is None:
            raise BrowserError("VALIDATION_FAILED", "click needs a selector or integer x/y")
        params = {"x": x, "y": y, "button": "left", "clickCount": 1}
        # Page-level CDP input on the bound session only (never desktop-global).
        for event in ("mousePressed", "mouseReleased"):
            await session.connection.command(
                "Input.dispatchMouseEvent", {**params, "type": event},
                session_id=session.binding.session_id)
        return {"x": x, "y": y}

    async def _type(self, session: BrowserSession, action: dict[str, Any]) -> dict[str, Any]:
        text = action["text"]
        selector = action.get("selector")
        if selector:
            expression = (
                "(function(){const el=document.querySelector(" + json.dumps(selector) + ");"
                "if(!el) return false;el.focus();return true;})()"
            )
            if not await _evaluate_value(session.service, expression):
                raise BrowserError("SELECTOR_NOT_FOUND",
                                   f"no element matches selector {selector!r}")
        await session.connection.command("Input.insertText", {"text": text},
                                         session_id=session.binding.session_id)
        return {"text_length": len(text)}

    async def _run_action(self, session: BrowserSession, action: dict[str, Any]) -> dict[str, Any]:
        kind = action["kind"]
        if kind == "navigate":
            await session.service.navigate(action["url"])
            return {"url": action["url"]}
        if kind == "click":
            return await self._click(session, action)
        if kind == "type":
            return await self._type(session, action)
        if kind == "screenshot":
            png = await self._capture(session)
            return {"screenshot_sha256": session.last_sha256, "byte_length": len(png)}
        if kind == "close":
            await self._close_locked()
            return {"closed": True}
        raise BrowserError("FEATURE_DISABLED", f"browser actions do not support {kind}")

    async def actions(self, actions: list[dict[str, Any]]) -> dict[str, Any]:
        """Run a batch in order; stop at the first failure.

        ``stopped_at`` is the number of actions that COMPLETED before the stop
        (``None`` when every action succeeded). The failing action keeps its own
        entry with ``ok: false`` and the error envelope in ``detail``, so the
        caller sees both "what worked" and "what broke".
        """
        async with self._lock():
            if self._session is None:
                # A state error refuses the batch up front; the in-loop guard
                # below only covers a batch whose own ``close`` action ended it.
                raise BrowserError("BROWSER_NOT_BOUND",
                                   "no bound browser session; launch or bind first")
            results: list[dict[str, Any]] = []
            stopped_at: int | None = None
            for index, action in enumerate(actions):
                kind = action["kind"]
                if self._session is None:
                    results.append({"kind": kind, "ok": False,
                                    "detail": {"error": _envelope(BrowserError(
                                        "BROWSER_NOT_BOUND",
                                        "the browser session is closed; launch or bind again"))}})
                    stopped_at = index
                    break
                try:
                    detail = await self._run_action(self._session, action)
                except BrowserError as exc:
                    results.append({"kind": kind, "ok": False, "detail": {"error": _envelope(exc)}})
                    stopped_at = index
                    break
                results.append({"kind": kind, "ok": True, "detail": detail})
            return {"results": results, "stopped_at": stopped_at}

    # -- mirror ------------------------------------------------------------
    def make_mirror(self) -> Any | None:
        """Mirror over the SAME bound target (never a second page)."""
        session = self._session
        if session is None:
            return None
        if self._mirror_factory is not None:
            return self._mirror_factory(session.service)
        return BrowserMirror(session.service)


# ------------------------------------------------------------- body validation
def _validate_actions(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate the whole batch before running any of it.

    A schema error must never leave half a batch executed, so shape/kind checks
    happen up front; only runtime failures stop the loop midway.
    """
    _check_fields(body, _ACTION_BODY_FIELDS, what="/actions")
    actions = body.get("actions")
    if not isinstance(actions, list) or not actions:
        raise BrowserError("VALIDATION_FAILED", "actions must be a non-empty JSON array")
    validated: list[dict[str, Any]] = []
    for item in actions:
        if not isinstance(item, dict):
            raise BrowserError("VALIDATION_FAILED", "every action must be a JSON object")
        kind = item.get("kind")
        if kind not in ACTION_KINDS:
            raise BrowserError("VALIDATION_FAILED",
                               f"unknown action kind {kind!r}; expected one of {list(ACTION_KINDS)}")
        _check_fields(item, _ACTION_FIELDS, what=f"{kind} action")
        if kind == "navigate":
            _assert_http_url(item.get("url"))
        elif kind == "click":
            selector = item.get("selector")
            x, y = _as_int(item.get("x")), _as_int(item.get("y"))
            if not ((isinstance(selector, str) and selector) or (x is not None and y is not None)):
                raise BrowserError("VALIDATION_FAILED",
                                   "click needs a selector or integer x/y")
        elif kind == "type":
            if not isinstance(item.get("text"), str):
                raise BrowserError("VALIDATION_FAILED", "type needs a text string")
            selector = item.get("selector")
            if selector is not None and not isinstance(selector, str):
                raise BrowserError("VALIDATION_FAILED", "selector must be a string")
        validated.append(dict(item))
    return validated


# ------------------------------------------------------------------ singleton
_DEFAULT_RUNTIME: BrowserRuntime | None = None


def default_runtime(profile_base: str | Path | None = None) -> BrowserRuntime:
    """Process-wide singleton: one browser per process, created on first use.

    The base is required the first time (the composition layer owns the data
    directory); later calls return the same runtime and ignore a new base, which
    is what "one browser per process" means.
    """
    global _DEFAULT_RUNTIME
    if _DEFAULT_RUNTIME is None:
        if profile_base is None:
            raise RuntimeError("profile_base is required to create the browser runtime")
        _DEFAULT_RUNTIME = BrowserRuntime(profile_base=profile_base)
    return _DEFAULT_RUNTIME


# --------------------------------------------------------------------- routes
def create_router(runtime: BrowserRuntime) -> APIRouter:
    """The internal browser face: /internal/v1/browser/* plus ``GET /health``."""
    router = APIRouter()

    @router.get(HEALTH_PATH)
    async def health() -> dict[str, Any]:
        return {"ok": True, "owner": OWNER, "version": VERSION}

    @router.get(LIVE_ALIAS_PATH)
    async def health_live() -> dict[str, Any]:
        # Deploy probes across the compose layer use /health/live; the payload is
        # the same contract shape so either probe answers identically.
        return await health()

    @router.get(f"{INTERNAL_PREFIX}/capabilities")
    async def capabilities() -> Any:
        try:
            return await runtime.capabilities()
        except BrowserError as exc:
            return _error_response(exc)
        except Exception:  # noqa: BLE001 - never leak internals to the caller
            return _unexpected()

    @router.post(f"{INTERNAL_PREFIX}/launch")
    async def launch(request: Request) -> Any:
        try:
            body = await _json_body(request)
            _check_fields(body, _LAUNCH_FIELDS, what="/launch")
            headless = body.get("headless")
            if headless is not None and not isinstance(headless, bool):
                raise BrowserError("VALIDATION_FAILED", "headless must be a boolean")
            profile = body.get("profile")
            if profile is not None and not isinstance(profile, str):
                raise BrowserError("VALIDATION_FAILED", "profile must be a string")
            return await runtime.launch(url=body.get("url"), profile=profile, headless=headless)
        except BrowserError as exc:
            return _error_response(exc)
        except Exception:  # noqa: BLE001
            return _unexpected()

    @router.post(f"{INTERNAL_PREFIX}/close")
    async def close(request: Request) -> Any:
        try:
            body = await _json_body(request)
            _check_fields(body, _CLOSE_FIELDS, what="/close")
            pid = body.get("pid")
            if pid is not None and _as_int(pid) is None:
                raise BrowserError("VALIDATION_FAILED", "pid must be an integer")
            return await runtime.close(pid=_as_int(pid))
        except BrowserError as exc:
            return _error_response(exc)
        except Exception:  # noqa: BLE001
            return _unexpected()

    @router.post(f"{INTERNAL_PREFIX}/bind")
    async def bind(request: Request) -> Any:
        try:
            body = await _json_body(request)
            _check_fields(body, _BIND_FIELDS, what="/bind")
            return await runtime.bind(body.get("ws_endpoint"), body.get("target_id"))
        except BrowserError as exc:
            return _error_response(exc)
        except Exception:  # noqa: BLE001
            return _unexpected()

    @router.get(f"{INTERNAL_PREFIX}/observe")
    async def observe() -> Any:
        try:
            return await runtime.observe()
        except BrowserError as exc:
            return _error_response(exc)
        except Exception:  # noqa: BLE001
            return _unexpected()

    @router.post(f"{INTERNAL_PREFIX}/actions")
    async def actions(request: Request) -> Any:
        try:
            body = await _json_body(request)
            return await runtime.actions(_validate_actions(body))
        except BrowserError as exc:
            return _error_response(exc)
        except Exception:  # noqa: BLE001
            return _unexpected()

    @router.get(f"{INTERNAL_PREFIX}/screenshot")
    async def screenshot() -> Any:
        try:
            return Response(content=await runtime.screenshot_bytes(), media_type="image/png")
        except BrowserError as exc:
            return _error_response(exc)
        except Exception:  # noqa: BLE001
            return _unexpected()

    @router.websocket(f"{INTERNAL_PREFIX}/mirror")
    async def mirror(websocket: WebSocket) -> None:
        """Relay the bound target's frames; clean up when the client goes away."""
        await websocket.accept()
        try:
            mirror_obj = runtime.make_mirror()
        except BrowserError as exc:
            await _ws_send(websocket, {"type": "event",
                                       "event": {"kind": "error", "error": _envelope(exc)}})
            await websocket.close(code=_WS_NOT_BOUND_CODE)
            return
        if mirror_obj is None:
            await _ws_send(websocket, {"type": "event", "event": {
                "kind": "error",
                "error": _envelope(BrowserError("BROWSER_NOT_BOUND",
                                                "no bound browser session; launch or bind first"))}})
            await websocket.close(code=_WS_NOT_BOUND_CODE)
            return

        last_state: dict[str, Any] | None = None
        try:
            while True:
                try:
                    message = await asyncio.wait_for(websocket.receive(),
                                                     timeout=runtime.frame_interval)
                except asyncio.TimeoutError:
                    message = None
                if message is not None and message.get("type") == "websocket.disconnect":
                    break
                state = await mirror_obj.refresh()
                reference = state.get("screenshot_ref") or {}
                data = reference.get("data") if isinstance(reference, dict) else None
                if isinstance(data, str) and data:
                    if not await _ws_send(websocket, {"type": "frame", "data": data}):
                        break
                event = {"target_id": state.get("target_id"), "url": state.get("url"),
                         "title": state.get("title")}
                if event != last_state:
                    last_state = event
                    if not await _ws_send(websocket, {"type": "event",
                                                      "event": {"kind": "state", **event}}):
                        break
        except WebSocketDisconnect:
            pass
        except BrowserError as exc:
            # Bound target lost (closed tab, navigated away, CDP error): say so
            # in the same envelope instead of dropping the socket silently.
            await _ws_send(websocket, {"type": "event",
                                       "event": {"kind": "error", "error": _envelope(exc)}})
        except Exception:  # noqa: BLE001 - unexpected failure: report, never a traceback
            await _ws_send(websocket, {"type": "event", "event": {
                "kind": "error",
                "error": _envelope(BrowserError("INTERNAL", "browser mirror failed"))}})
        finally:
            # The mirror holds no target of its own; release whatever it did
            # hold. The session/connection stay alive for the other routes.
            await _mirror_cleanup(mirror_obj)
            # A returning handler does not close the socket by itself (the ASGI
            # server keeps the connection open); close it explicitly so the peer
            # always observes a deterministic end of stream.
            try:
                await websocket.close()
            except Exception:  # noqa: BLE001 - the peer may already be gone
                pass

    return router