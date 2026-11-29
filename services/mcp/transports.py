"""Minimal MCP stdio and Streamable HTTP JSON-RPC transports."""
from __future__ import annotations

import asyncio
from collections import deque
import ipaddress
import json
import os
from pathlib import Path
import signal
from typing import Any, Callable
from urllib.parse import parse_qsl, urlsplit

import httpx

from services.mcp.errors import MCPCancelled, MCPDisconnected, MCPError, MCPProtocolError, MCPTimeout

DisconnectCallback = Callable[[str], None]
_MAX_MESSAGE_BYTES = 1024 * 1024

# Credential-shaped query/fragment parameter names. URLs must stay credential
# free (contracts/tools-artifacts.md: query tokens never enter logs/events);
# secrets belong to the owner's SecretRef flow, never to an MCP URL.
_CREDENTIAL_PARAM_NAMES = frozenset({
    "token", "access_token", "refresh_token", "id_token", "api_key", "apikey",
    "key", "password", "passwd", "pwd", "secret", "client_secret", "auth",
    "authorization", "bearer", "credential", "credentials", "session",
    "sessionid", "session_id", "sig", "signature", "otp", "code",
})


def validate_loopback_url(url: str) -> None:
    """Fail closed unless ``url`` is a credential-free literal loopback URL.

    Allowlist semantics (G0 #13/#14, Wave 1 loopback-only): the host must be a
    literal loopback IP (127.0.0.0/8 or ::1) or exactly ``localhost``. DNS
    names, private/link-local/CGNAT ranges, decimal/hex/octal IP forms and
    IPv4-mapped IPv6 addresses are rejected without resolution, so no DNS
    rebinding or parser-obfuscation bypass exists. Userinfo (even an empty
    ``@`` marker), credential-shaped query/fragment parameters, non-HTTP
    schemes, control characters and invalid ports are rejected. Error
    messages never echo the URL itself.
    """
    if not isinstance(url, str) or not url:
        raise MCPProtocolError("streamable-http URL must be a non-empty string")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in url):
        raise MCPProtocolError("streamable-http URL must not contain control characters or whitespace")
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise MCPProtocolError("streamable-http URL is not parseable") from exc
    if parsed.scheme not in {"http", "https"}:
        raise MCPProtocolError("streamable-http URL must use http or https")
    if parsed.username is not None or parsed.password is not None:
        raise MCPProtocolError("streamable-http URLs must not embed userinfo credentials")
    host = parsed.hostname or ""
    if not host:
        raise MCPProtocolError("streamable-http URL must name a loopback host")
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if not loopback:
        raise MCPProtocolError("streamable-http is restricted to loopback hosts; remote hosts are disabled")
    try:
        port = parsed.port
    except ValueError as exc:
        raise MCPProtocolError("streamable-http URL has an invalid port") from exc
    if port is not None and not 1 <= port <= 65535:
        raise MCPProtocolError("streamable-http URL has an invalid port")
    for part in (parsed.query.replace(";", "&"), parsed.fragment.replace(";", "&")):
        if not part:
            continue
        try:
            pairs = parse_qsl(part, keep_blank_values=True)
        except ValueError as exc:
            raise MCPProtocolError("streamable-http URL has an invalid query string") from exc
        if any(name.lower() in _CREDENTIAL_PARAM_NAMES for name, _ in pairs):
            raise MCPProtocolError("streamable-http URLs must not embed credential query parameters")


async def _cancel_notification(transport: Any, request_id: Any, reason: str) -> None:
    try:
        await asyncio.wait_for(transport.notify("notifications/cancelled", {
            "requestId": request_id, "reason": reason,
        }), timeout=0.5)
    except Exception:
        # Cancellation of the original request is already authoritative; a
        # broken peer must not turn it back into a successful tool result.
        pass


class StdioTransport:
    """Newline-delimited JSON-RPC over a directly spawned local process."""

    def __init__(self, command: tuple[str, ...], *, cwd: str | None = None,
                 env: dict[str, str] | None = None):
        self.command = command
        self.cwd = cwd
        self.extra_env = env or {}
        self.on_disconnect: DisconnectCallback | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._pending: dict[Any, asyncio.Future[dict[str, Any]]] = {}
        self._write_lock = asyncio.Lock()
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._closing = False
        self._stderr: deque[str] = deque(maxlen=10)

    async def start(self) -> None:
        if self._process is not None and self._process.returncode is None:
            return
        self._closing = False
        safe_names = ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "PYTHONIOENCODING")
        env = {name: os.environ[name] for name in safe_names if name in os.environ}
        env.update(self.extra_env)
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(os, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
        try:
            self._process = await asyncio.create_subprocess_exec(
                *self.command, cwd=self.cwd, env=env, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=_MAX_MESSAGE_BYTES, **kwargs,
            )
        except OSError as exc:
            raise MCPDisconnected("could not start the local MCP process") from exc
        self._reader_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._read_stderr())

    async def _read_stderr(self) -> None:
        assert self._process is not None and self._process.stderr is not None
        try:
            while line := await self._process.stderr.readline():
                self._stderr.append(line.decode("utf-8", errors="replace")[:500])
        except (asyncio.CancelledError, ValueError):
            return

    def _fail_pending(self, error: Exception) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._pending.clear()

    def _disconnected(self, reason: str) -> None:
        self._fail_pending(MCPDisconnected(reason))
        if not self._closing and self.on_disconnect is not None:
            self.on_disconnect(reason)

    async def _read_stdout(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        reason = "MCP stdio peer disconnected"
        try:
            while line := await self._process.stdout.readline():
                if len(line) > _MAX_MESSAGE_BYTES:
                    raise MCPProtocolError("MCP stdio message exceeds the size limit")
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeError) as exc:
                    reason = "MCP stdio peer sent malformed JSON"
                    self._fail_pending(MCPProtocolError(reason))
                    raise MCPDisconnected(reason) from exc
                if not isinstance(message, dict):
                    reason = "MCP stdio response must be an object"
                    self._fail_pending(MCPProtocolError(reason))
                    continue
                request_id = message.get("id")
                future = self._pending.get(request_id)
                if future is not None and not future.done():
                    future.set_result(message)
        except asyncio.CancelledError:
            return
        except MCPProtocolError as exc:
            self._fail_pending(exc)
            self._disconnected(exc.message)
            return
        except (ValueError, OSError, MCPDisconnected):
            self._disconnected(reason)
            return
        self._disconnected(reason)

    async def _write(self, payload: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.returncode is not None or process.stdin is None:
            raise MCPDisconnected("MCP stdio transport is not running")
        data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n"
        if len(data) > _MAX_MESSAGE_BYTES:
            raise MCPProtocolError("MCP request exceeds the size limit")
        try:
            async with self._write_lock:
                process.stdin.write(data)
                await process.stdin.drain()
        except (BrokenPipeError, ConnectionError, OSError) as exc:
            self._disconnected("MCP stdio write failed")
            raise MCPDisconnected("MCP stdio write failed") from exc

    async def request(self, payload: dict[str, Any], *, timeout_ms: int,
                      cancel_event: asyncio.Event | None = None) -> dict[str, Any]:
        await self.start()
        request_id = payload["id"]
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        await self._write(payload)
        cancellation = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
        waiters: set[asyncio.Future[Any] | asyncio.Task[Any]] = {future}
        if cancellation is not None:
            waiters.add(cancellation)
        try:
            done, _ = await asyncio.wait(waiters, timeout=timeout_ms / 1000,
                                         return_when=asyncio.FIRST_COMPLETED)
            if future in done:
                return future.result()
            self._pending.pop(request_id, None)
            future.cancel()
            reason = "cancelled by caller" if cancellation is not None and cancellation in done else "deadline exceeded"
            await _cancel_notification(self, request_id, reason)
            if cancellation is not None and cancellation in done:
                raise MCPCancelled("MCP request was cancelled")
            raise MCPTimeout("MCP request exceeded its deadline")
        except asyncio.CancelledError:
            self._pending.pop(request_id, None)
            future.cancel()
            await _cancel_notification(self, request_id, "cancelled by caller task")
            raise
        finally:
            self._pending.pop(request_id, None)
            if cancellation is not None:
                cancellation.cancel()

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, "params": params})

    async def close(self) -> None:
        self._closing = True
        self._fail_pending(MCPDisconnected("MCP transport closed"))
        process = self._process
        if process is not None and process.returncode is None:
            try:
                if os.name != "nt":
                    os.killpg(process.pid, signal.SIGTERM)
                else:
                    process.terminate()
                await asyncio.wait_for(process.wait(), timeout=1)
            except (ProcessLookupError, asyncio.TimeoutExpired):
                if process.returncode is None:
                    if os.name != "nt":
                        os.killpg(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                    await process.wait()
        for task in (self._reader_task, self._stderr_task):
            if task is not None:
                task.cancel()
        self._process = None


class StreamableHTTPTransport:
    """MCP POST transport supporting JSON and event-stream responses.

    Remote hosts and URL credentials are deliberately rejected (G0 #13/#14).
    Only credential-free literal loopback URLs are in scope, so no real user
    credential is consumed and no DNS rebinding surface exists.
    """

    def __init__(self, url: str, *, protocol_version: str, notify_timeout_ms: int = 5000):
        validate_loopback_url(url)
        self.url = url
        self.protocol_version = protocol_version
        # Notifications (e.g. notifications/initialized) are part of the
        # handshake and must honor the caller's budget, not a tight constant.
        self.notify_timeout_ms = max(1, notify_timeout_ms)
        self.session_id: str | None = None
        self.on_disconnect: DisconnectCallback | None = None
        self._http: httpx.AsyncClient | None = None

    async def start(self) -> None:
        if self._http is None:
            self._http = httpx.AsyncClient(follow_redirects=False)

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": self.protocol_version,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        return headers

    @staticmethod
    async def _limited_bytes(response: httpx.Response) -> bytes:
        chunks: list[bytes] = []
        total = 0
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > _MAX_MESSAGE_BYTES:
                raise MCPProtocolError("MCP HTTP response exceeds the size limit")
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _json_bytes(data: bytes) -> dict[str, Any]:
        if len(data) > _MAX_MESSAGE_BYTES:
            raise MCPProtocolError("MCP HTTP response exceeds the size limit")
        try:
            value = json.loads(data)
        except (ValueError, UnicodeError) as exc:
            raise MCPProtocolError("MCP HTTP response is malformed JSON") from exc
        if not isinstance(value, dict):
            raise MCPProtocolError("MCP HTTP response must be a JSON object")
        return value

    async def _post(self, payload: dict[str, Any], timeout_ms: int, expect_response: bool) -> dict[str, Any] | None:
        await self.start()
        assert self._http is not None
        try:
            async with self._http.stream("POST", self.url, json=payload, headers=self._headers(),
                                         timeout=timeout_ms / 1000) as response:
                session = response.headers.get("mcp-session-id")
                if session:
                    self.session_id = session
                if response.status_code in {202, 204} and not expect_response:
                    return None
                if response.status_code != 200:
                    if response.status_code in {404, 408, 425, 429, 500, 502, 503, 504}:
                        raise MCPDisconnected("MCP HTTP session or server is unavailable")
                    raise MCPProtocolError("MCP HTTP request was rejected")
                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if content_type == "application/json":
                    return self._json_bytes(await self._limited_bytes(response))
                if content_type != "text/event-stream":
                    raise MCPProtocolError("MCP HTTP response has an unsupported content type")
                if not expect_response:
                    return None
                request_id = payload.get("id")
                data_lines: list[str] = []
                total = 0
                async for line in response.aiter_lines():
                    total += len(line.encode("utf-8"))
                    if total > _MAX_MESSAGE_BYTES:
                        raise MCPProtocolError("MCP SSE response exceeds the size limit")
                    if line == "":
                        if data_lines:
                            message = self._json_bytes("\n".join(data_lines).encode("utf-8"))
                            data_lines = []
                            if message.get("id") == request_id:
                                return message
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
                if data_lines:
                    message = self._json_bytes("\n".join(data_lines).encode("utf-8"))
                    if message.get("id") == request_id:
                        return message
                raise MCPProtocolError("MCP SSE ended without the JSON-RPC response")
        except (httpx.TimeoutException, asyncio.TimeoutError) as exc:
            raise MCPTimeout("MCP HTTP request exceeded its deadline") from exc
        except (httpx.NetworkError, httpx.RemoteProtocolError, OSError) as exc:
            if self.on_disconnect is not None:
                self.on_disconnect("MCP HTTP connection failed")
            raise MCPDisconnected("MCP HTTP connection failed") from exc

    async def request(self, payload: dict[str, Any], *, timeout_ms: int,
                      cancel_event: asyncio.Event | None = None) -> dict[str, Any]:
        operation = asyncio.create_task(self._post(payload, timeout_ms, True))
        cancellation = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
        waiters: set[asyncio.Task[Any]] = {operation}
        if cancellation is not None:
            waiters.add(cancellation)
        try:
            done, _ = await asyncio.wait(waiters, timeout=timeout_ms / 1000,
                                         return_when=asyncio.FIRST_COMPLETED)
            if operation in done:
                try:
                    result = operation.result()
                except MCPTimeout:
                    await _cancel_notification(self, payload["id"], "deadline exceeded")
                    raise
                assert result is not None
                return result
            operation.cancel()
            reason = "cancelled by caller" if cancellation is not None and cancellation in done else "deadline exceeded"
            await _cancel_notification(self, payload["id"], reason)
            if cancellation is not None and cancellation in done:
                raise MCPCancelled("MCP request was cancelled")
            raise MCPTimeout("MCP request exceeded its deadline")
        except asyncio.CancelledError:
            operation.cancel()
            await _cancel_notification(self, payload["id"], "cancelled by caller task")
            raise
        finally:
            if cancellation is not None:
                cancellation.cancel()
            if not operation.done():
                operation.cancel()
            try:
                await operation
            except (asyncio.CancelledError, MCPError):
                pass

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._post({"jsonrpc": "2.0", "method": method, "params": params},
                         self.notify_timeout_ms, False)

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None
        self.session_id = None
