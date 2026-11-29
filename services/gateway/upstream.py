"""Outbound HTTP to internal service owners (contract DTOs only).

Follows the services/model/client.py paradigm: a short-lived httpx client per
call (or per open stream), never a shared global. Transport failures map to
contract errors: connect/refused -> 503 UPSTREAM_UNAVAILABLE, timeout -> 504
UPSTREAM_TIMEOUT. Deadlines are honoured by shrinking the HTTP timeout to the
remaining caller deadline (effective_deadline = min(caller, now + configured)).
"""
from __future__ import annotations

import logging
import ssl
from datetime import datetime, timezone
from typing import Any

import httpx

from services.gateway.auth import Principal
from services.gateway.config import GatewayConfig
from services.gateway.errors import GatewayError, upstream_timeout, upstream_unavailable

logger = logging.getLogger("atlas.gateway")

# Building a default SSL context is expensive on some platforms (Windows cert
# store, ~1s). Internal upstreams are loopback HTTP, but httpx initializes TLS
# material per client regardless; share one context so per-call clients stay
# cheap and deterministic.
SSL_CONTEXT = ssl.create_default_context()

# Request headers worth forwarding verbatim to an upstream owner.
PASSTHROUGH_REQUEST_HEADERS = (
    "idempotency-key", "last-event-id", "if-match", "if-none-match", "x-deadline-at", "accept",
)
# Response headers safe to pass back to the client (hop-by-hop headers excluded).
PASSTHROUGH_RESPONSE_HEADERS = (
    "content-type", "cache-control", "etag", "last-modified", "retry-after", "content-disposition",
)


def parse_deadline(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def context_headers(
    request_id: str,
    principal: Principal,
    workspace_id: str,
    *,
    run_id: str | None = None,
    parent_run_id: str | None = None,
    deadline_at: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, str]:
    """Internal context headers injected by the gateway after authentication.

    Upstream owners must only accept these from loopback/service networks
    (G0 #14); external clients can never set the authenticated identity.
    """
    headers = {
        "X-Request-ID": request_id,
        "X-Workspace-ID": workspace_id,
        "X-Principal-ID": principal.principal_id,
        "X-Principal-Kind": principal.kind,
        "X-Scopes": ",".join(sorted(principal.scopes)),
    }
    if run_id is not None:
        headers["X-Run-ID"] = run_id
    if parent_run_id is not None:
        headers["X-Parent-Run-ID"] = parent_run_id
    if deadline_at:
        headers["X-Deadline-At"] = deadline_at
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


def forwarded_request_headers(raw_headers: Any, extra: dict[str, str]) -> dict[str, str]:
    """Build upstream request headers: allowlisted client headers + gateway context.

    The client Authorization header is never forwarded (the gateway is the
    authentication boundary; internal owners trust the injected context).
    """
    headers: dict[str, str] = {}
    for name in PASSTHROUGH_REQUEST_HEADERS:
        value = raw_headers.get(name)
        if value:
            headers[name] = value
    headers.update(extra)
    return headers


def safe_response_headers(upstream_headers: httpx.Headers) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name in PASSTHROUGH_RESPONSE_HEADERS:
        value = upstream_headers.get(name)
        if value:
            headers[name] = value
    return headers


class UpstreamClient:
    """Outbound HTTP to internal owners.

    ``transport_factory`` is an optional test/integration hook: given an URL it
    may return a custom httpx transport (e.g. an in-process ASGI fake). When it
    returns None the real network transport is used. Production never sets it.
    """

    def __init__(
        self,
        config: GatewayConfig,
        *,
        transport_factory: Any = None,
    ) -> None:
        self.config = config
        self.transport_factory = transport_factory

    def _timeout(self, deadline_at: str | None) -> httpx.Timeout:
        base = self.config.upstream_timeout_ms / 1000.0
        deadline = parse_deadline(deadline_at)
        if deadline is not None:
            remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
            base = min(base, max(0.05, remaining))
        return httpx.Timeout(base, connect=min(5.0, base))

    def _transport(self) -> httpx.AsyncHTTPTransport:
        # retries applies to connection establishment only (the request has not
        # been sent yet), so it never replays a side effect. It absorbs transient
        # loopback connect stalls during service startup / socket-table churn.
        return httpx.AsyncHTTPTransport(verify=SSL_CONTEXT, retries=2, trust_env=False)

    def _transport_for(self, url: str) -> httpx.AsyncBaseTransport | None:
        if self.transport_factory is not None:
            return self.transport_factory(url)
        return None

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        deadline_at: str | None = None,
    ) -> httpx.Response:
        try:
            # trust_env=False: internal loopback/service-network calls must never
            # be routed through a system/proxy environment (deterministic routing).
            transport = self._transport_for(url) or self._transport()
            async with httpx.AsyncClient(
                timeout=self._timeout(deadline_at), trust_env=False, transport=transport,
            ) as client:
                return await client.request(
                    method, url, headers=headers, content=content, json=json_body, params=params,
                )
        except httpx.TimeoutException:
            raise upstream_timeout() from None
        except httpx.HTTPError as exc:
            logger.warning("upstream transport error for %s %s: %s: %s", method, url, type(exc).__name__, exc)
            raise upstream_unavailable() from None

    async def begin_stream(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        content: bytes | None = None,
        deadline_at: str | None = None,
    ) -> tuple[httpx.AsyncClient, httpx.Response]:
        """Open a streaming response and return (client, response).

        The caller owns both handles and must close them via :meth:`end_stream`
        when the stream finishes (or aborts). The status code can be inspected
        before committing to a 200 streaming response to the external client.
        """
        transport = self._transport_for(url) or self._transport()
        client = httpx.AsyncClient(
            timeout=self._timeout(deadline_at), trust_env=False, transport=transport,
        )
        try:
            request = client.build_request(method, url, headers=headers, params=params, content=content)
            response = await client.send(request, stream=True)
        except httpx.TimeoutException:
            await client.aclose()
            raise upstream_timeout() from None
        except httpx.HTTPError as exc:
            await client.aclose()
            logger.warning("upstream stream error for %s %s: %s: %s", method, url, type(exc).__name__, exc)
            raise upstream_unavailable() from None
        return client, response

    @staticmethod
    async def end_stream(client: httpx.AsyncClient, response: httpx.Response) -> None:
        await response.aclose()
        await client.aclose()


def require_upstream(url: str, service: str) -> str:
    if not url:
        raise GatewayError(
            503, "UPSTREAM_UNAVAILABLE", f"{service} upstream is not configured", retryable=True,
        )
    return url.rstrip("/")