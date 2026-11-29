"""Outbound HTTP to model/tools/memory owners — contract DTOs + context headers.

Discipline (INTEGRATION-NOTES #15, gateway README §4):
- every client uses ``trust_env=False`` (Windows Clash/system proxies must never
  reroute loopback service calls) and the module-level shared SSL context
  (per-client default TLS init costs ~1.1s on Windows);
- connect-establishment retries only (``retries=2`` on the transport) — a sent
  side effect is never replayed by the transport layer;
- ``effective_deadline = min(caller_deadline, now + configured_timeout)`` shrinks
  the HTTP timeout; downstreams see X-Deadline-At and can only shorten it;
- transport failures map to contract errors (503 UPSTREAM_UNAVAILABLE /
  504 UPSTREAM_TIMEOUT); well-formed upstream envelopes keep code/retryable.

The model client speaks two surfaces, selected by ``model_generate_path``:
- M1 (default, the running 8111 service): POST /api/v1/chat/stream with the
  legacy normalized event vocabulary (delta/reasoning/usage/tool_call_*);
- frozen contract: POST /internal/v1/model:generate with the
  ModelGatewayGenerateRequest DTO and model.* SSE deltas (run-model.md).
Both are normalized to the internal event dicts the reused AgentOrchestrator
consumes, so the orchestrator itself stays untouched.
"""
from __future__ import annotations

import asyncio
import json
import logging
import ssl
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, AsyncIterator

import httpx

from services.run.errors import RunError, upstream_error, upstream_timeout, upstream_unavailable
from services.run.ids import parse_rfc3339

logger = logging.getLogger("atlas.run")

# Shared across every outbound client (see module docstring).
SSL_CONTEXT = ssl.create_default_context()


def build_transport(transport_factory: Any, url: str) -> httpx.AsyncBaseTransport:
    if transport_factory is not None:
        injected = transport_factory(url)
        if injected is not None:
            return injected
    return httpx.AsyncHTTPTransport(verify=SSL_CONTEXT, retries=2, trust_env=False)


def parse_deadline(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return parse_rfc3339(value)
    except (ValueError, TypeError):
        return None


def effective_deadline(caller_deadline: str | None, timeout_ms: int) -> str:
    """min(caller_deadline, now + configured_timeout) as RFC 3339 UTC."""
    configured = datetime.now(timezone.utc).timestamp() + timeout_ms / 1000.0
    caller = parse_deadline(caller_deadline)
    if caller is not None:
        configured = min(configured, caller.timestamp())
    return datetime.fromtimestamp(configured, timezone.utc).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def remaining_seconds(deadline_at: str | None, *, floor: float = 0.05) -> float | None:
    deadline = parse_deadline(deadline_at)
    if deadline is None:
        return None
    return max(floor, (deadline - datetime.now(timezone.utc)).total_seconds())


def context_headers(
    request_id: str,
    *,
    workspace_id: str,
    principal_id: str,
    principal_kind: str = "user",
    scopes: list[str] | None = None,
    run_id: str | None = None,
    parent_run_id: str | None = None,
    deadline_at: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, str]:
    headers = {
        "X-Request-ID": request_id,
        "X-Workspace-ID": workspace_id,
        "X-Principal-ID": principal_id,
        "X-Principal-Kind": principal_kind,
        "X-Scopes": ",".join(sorted(scopes or [])),
    }
    if run_id:
        headers["X-Run-ID"] = run_id
    if parent_run_id:
        headers["X-Parent-Run-ID"] = parent_run_id
    if deadline_at:
        headers["X-Deadline-At"] = deadline_at
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


class TransportFailure(Exception):
    """Connect/read failure before a structured response was received."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind  # "timeout" | "unavailable"


@dataclass(frozen=True)
class ModelProviderConfig:
    """Duck-compatible with the orchestrator's provider configs (no secrets).

    The model service owns upstream keys; run only addresses the service
    endpoint (contracts/README.md SecretRef rule 2).
    """
    provider_id: str
    base_url: str
    model: str
    api_key: str = ""
    reasoning_effort: str | None = None
    timeout_sec: float = 300.0


class BaseClient:
    def __init__(self, base_url: str, *, timeout_ms: int = 30_000, transport_factory: Any = None):
        self.base_url = base_url.rstrip("/")
        self.timeout_ms = timeout_ms
        self.transport_factory = transport_factory

    def _timeout(self, deadline_at: str | None) -> httpx.Timeout:
        base = self.timeout_ms / 1000.0
        remaining = remaining_seconds(deadline_at)
        if remaining is not None:
            base = min(base, remaining)
        return httpx.Timeout(base, connect=min(5.0, base))

    async def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        deadline_at: str | None = None,
    ) -> httpx.Response:
        url = f"{self.base_url}{path}"
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout(deadline_at), trust_env=False,
                transport=build_transport(self.transport_factory, url),
            ) as client:
                return await client.request(method, url, headers=headers, json=json_body, params=params)
        except httpx.TimeoutException:
            raise TransportFailure("timeout", f"{method} {path} timed out") from None
        except httpx.HTTPError as exc:
            logger.warning("upstream transport error %s %s: %s", method, path, type(exc).__name__)
            raise TransportFailure("unavailable", f"{method} {path} transport failure") from None

    async def json_request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        deadline_at: str | None = None,
        request_id: str = "",
    ) -> Any:
        response = await self.request(
            method, path, headers=headers, json_body=json_body, params=params, deadline_at=deadline_at,
        )
        if response.status_code >= 400:
            try:
                body = response.json()
            except (json.JSONDecodeError, ValueError):
                body = None
            raise upstream_error(response.status_code, body, request_id)
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except (json.JSONDecodeError, ValueError):
            raise upstream_unavailable("upstream returned a non-JSON response") from None


class ModelStreamError(Exception):
    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _openai_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Contract ModelMessage → OpenAI-compatible shape for the M1 surface.

    reasoning_content is internal-only and never sent back to the M1 upstream
    (M1 store.history() does the same); the contract surface preserves it.
    """
    out: list[dict[str, Any]] = []
    for message in messages:
        item: dict[str, Any] = {"role": message["role"], "content": message.get("content") or ""}
        calls = message.get("tool_calls")
        if calls:
            item["tool_calls"] = [
                {
                    "id": call.get("id") or f"call_{index}",
                    "type": "function",
                    "function": {
                        "name": call.get("name") or call.get("function", {}).get("name", ""),
                        "arguments": call.get("arguments_json")
                        if "arguments_json" in call
                        else call.get("function", {}).get("arguments", "{}"),
                    },
                }
                for index, call in enumerate(calls)
            ]
        if message.get("tool_call_id"):
            item["tool_call_id"] = message["tool_call_id"]
        if message.get("name"):
            item["name"] = message["name"]
        out.append(item)
    return out


def _openai_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for tool in tools:
        if tool.get("type") == "function" and "function" in tool:
            out.append(tool)
        else:
            out.append({
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": tool.get("input_schema", {"type": "object"}),
                },
            })
    return out


class ModelClient(BaseClient):
    def __init__(self, base_url: str, *, catalog_path: str = "/api/v1/models",
                 generate_path: str = "/api/v1/chat/stream", provider: str = "model-service",
                 timeout_ms: int = 30_000, transport_factory: Any = None):
        super().__init__(base_url, timeout_ms=timeout_ms, transport_factory=transport_factory)
        self.catalog_path = catalog_path
        self.generate_path = generate_path
        self.provider = provider

    @property
    def contract_mode(self) -> bool:
        return "model:generate" in self.generate_path

    async def catalog(self, headers: dict[str, str], *, request_id: str = "") -> list[dict[str, Any]]:
        data = await self.json_request("GET", self.catalog_path, headers=headers, request_id=request_id)
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            # M1 shape {"data":[{"id":…}]}
            return [{"name": item["id"]} for item in data["data"] if isinstance(item, dict) and item.get("id")]
        if isinstance(data, dict) and isinstance(data.get("models"), list):
            return list(data["models"])
        if isinstance(data, list):
            return list(data)
        raise upstream_unavailable("model catalog returned an unexpected shape")

    async def stream_generate(
        self,
        *,
        config: ModelProviderConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float,
        headers: dict[str, str],
        attempt: int,
        deadline_at: str,
        request_id: str,
        run_id: str,
        max_output_tokens: int | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield internal orchestrator events from either model surface."""
        if self.contract_mode:
            body: dict[str, Any] = {
                "request_id": request_id,
                "run_id": run_id,
                "attempt": attempt,
                "model": {"provider": self.provider, "name": config.model, "secret_ref": None},
                "messages": messages,
                "tools": tools,
                "stream": True,
                "reasoning_content_policy": "preserve_internal",
                "deadline_at": deadline_at,
            }
            if config.reasoning_effort:
                body["reasoning_effort"] = config.reasoning_effort
            if temperature is not None:
                body["temperature"] = temperature
            if max_output_tokens is not None:
                body["max_output_tokens"] = max_output_tokens
        else:
            body = {
                "messages": _openai_messages(messages),
                "tools": _openai_tools(tools),
                "temperature": temperature,
            }
            # Per-run model/reasoning selection must reach the upstream; the M1
            # surface previously dropped it (P02). Additive: the model service
            # falls back to its configured provider when these are absent.
            if config.model:
                body["model"] = config.model
            if config.reasoning_effort:
                body["reasoning_effort"] = config.reasoning_effort
        url = f"{self.base_url}{self.generate_path}"
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout(deadline_at), trust_env=False,
                transport=build_transport(self.transport_factory, url),
            ) as client:
                async with client.stream("POST", url, headers=headers, json=body) as response:
                    if response.status_code != 200:
                        raw = await response.aread()
                        raise ModelStreamError(
                            f"model service returned HTTP {response.status_code}",
                            status_code=response.status_code,
                        )
                    kind: str | None = None
                    data_parts: list[str] = []
                    async for line in response.aiter_lines():
                        line = line.rstrip("\r\n")
                        if line:
                            if line.startswith("event:"):
                                kind = line[6:].strip()
                            elif line.startswith("data:"):
                                data_parts.append(line[5:].lstrip())
                            continue
                        if not data_parts:
                            kind = None
                            continue
                        try:
                            event = json.loads("\n".join(data_parts))
                        except json.JSONDecodeError:
                            raise ModelStreamError("model service sent malformed SSE data") from None
                        event_kind = kind
                        kind = None
                        data_parts = []
                        if self.contract_mode:
                            for normalized in self._normalize_contract_event(event):
                                yield normalized
                        else:
                            if event_kind == "error" or event.get("type") == "error":
                                raise ModelStreamError(
                                    str(event.get("message") or "model service error"),
                                    status_code=event.get("status_code"),
                                )
                            yield event
        except httpx.TimeoutException:
            raise ModelStreamError("model service stream timed out", status_code=504) from None
        except httpx.HTTPError as exc:
            logger.warning("model stream transport error: %s", type(exc).__name__)
            raise ModelStreamError("model service transport failure") from None

    @staticmethod
    def _normalize_contract_event(event: dict[str, Any]) -> list[dict[str, Any]]:
        """model.* normalized deltas → internal orchestrator event dicts."""
        kind = event.get("type", "")
        if kind == "model.output.delta":
            out = []
            if event.get("content_delta"):
                out.append({"type": "delta", "text": event["content_delta"]})
            if event.get("reasoning_content_delta"):
                out.append({"type": "reasoning", "text": event["reasoning_content_delta"]})
            return out
        if kind == "model.tool_call.delta":
            index = int(event.get("index", 0))
            out = []
            if event.get("name") is not None or event.get("id") is not None:
                out.append({
                    "type": "tool_call_start", "index": index,
                    "id": event.get("id"), "name": event.get("name", ""),
                })
            if event.get("arguments_delta"):
                out.append({"type": "tool_call_delta", "index": index, "arguments": event["arguments_delta"]})
            return out
        if kind == "model.usage":
            return [{"type": "usage", "usage": event.get("usage") or {}}]
        if kind == "model.completed":
            return [{"type": "finish", "reason": event.get("finish_reason") or "stop"}]
        if kind == "model.failed":
            error = event.get("error") or {}
            raise ModelStreamError(str(error.get("message") or "model failed"),
                                   status_code=error.get("status_code"))
        # model.started and unknown additive types carry no orchestrator content.
        return []

    async def stream_with_failover(
        self,
        configs: Any,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float = 0.3,
        headers: dict[str, str] | None = None,
        attempt: int = 1,
        deadline_at: str | None = None,
        request_id: str = "",
        run_id: str = "",
        max_output_tokens: int | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Failover only before any content was emitted (model/gateway.py parity)."""
        candidates = list(configs)
        if not candidates:
            raise ValueError("at least one model provider config is required")
        deadline = deadline_at or effective_deadline(None, self.timeout_ms)
        for index, config in enumerate(candidates):
            emitted = False
            try:
                async for event in self.stream_generate(
                    config=config, messages=messages, tools=tools, temperature=temperature,
                    headers=headers or {}, attempt=attempt, deadline_at=deadline,
                    request_id=request_id, run_id=run_id, max_output_tokens=max_output_tokens,
                ):
                    if event.get("type") in {"delta", "reasoning", "tool_call_start", "tool_call_delta"}:
                        emitted = True
                    yield event
                return
            except ModelStreamError as exc:
                yield {
                    "type": "provider_error", "provider_id": config.provider_id,
                    "model": config.model, "status_code": exc.status_code, "message": str(exc),
                }
                retryable = exc.status_code in {408, 409, 425, 429, 500, 502, 503, 504} or exc.status_code is None
                if emitted or not retryable or index == len(candidates) - 1:
                    raise
                yield {
                    "type": "provider_failover", "from_provider_id": config.provider_id,
                    "to_provider_id": candidates[index + 1].provider_id,
                }


class ToolsClient(BaseClient):
    async def list_tools(self, headers: dict[str, str], *, request_id: str = "") -> list[dict[str, Any]]:
        data = await self.json_request("GET", "/internal/v1/tools", headers=headers, request_id=request_id)
        if isinstance(data, dict) and isinstance(data.get("tools"), list):
            return list(data["tools"])
        if isinstance(data, list):
            return list(data)
        raise upstream_unavailable("tools registry returned an unexpected shape")

    async def execute(self, call: dict[str, Any], headers: dict[str, str], *,
                      deadline_at: str | None = None, request_id: str = "") -> dict[str, Any]:
        """POST tools:execute; 202 async calls are polled to a structured result."""
        url = f"{self.base_url}/internal/v1/tools:execute"
        response = await self.request(
            "POST", "/internal/v1/tools:execute", headers=headers, json_body=call, deadline_at=deadline_at,
        )
        if response.status_code >= 400:
            try:
                body = response.json()
            except (json.JSONDecodeError, ValueError):
                body = None
            raise upstream_error(response.status_code, body, request_id)
        try:
            result = response.json()
        except (json.JSONDecodeError, ValueError):
            raise upstream_unavailable("tools returned a non-JSON response") from None
        if response.status_code == 202:
            call_id = result.get("call_id") or call["call_id"]
            return await self.wait_call(call_id, headers, deadline_at=deadline_at, request_id=request_id)
        return result

    async def get_call(self, call_id: str, headers: dict[str, str], *,
                       deadline_at: str | None = None, request_id: str = "") -> dict[str, Any]:
        return await self.json_request(
            "GET", f"/internal/v1/tool-calls/{call_id}", headers=headers,
            deadline_at=deadline_at, request_id=request_id,
        )

    async def wait_call(self, call_id: str, headers: dict[str, str], *,
                        deadline_at: str | None = None, request_id: str = "",
                        poll_sec: float = 0.25) -> dict[str, Any]:
        while True:
            result = await self.get_call(call_id, headers, deadline_at=deadline_at, request_id=request_id)
            if result.get("status") != "queued" and result.get("status") != "running":
                return result
            remaining = remaining_seconds(deadline_at)
            if remaining is not None and remaining <= 0.1:
                raise upstream_timeout("tool call did not finish before the deadline")
            await asyncio.sleep(poll_sec)

    async def cancel_call(self, call_id: str, headers: dict[str, str], *,
                          request_id: str = "") -> dict[str, Any] | None:
        try:
            return await self.json_request(
                "POST", f"/internal/v1/tool-calls/{call_id}/cancel", headers=headers,
                json_body={}, request_id=request_id,
            )
        except (RunError, TransportFailure):
            # Cancellation is best-effort during teardown; the run terminal
            # payload lists anything unconfirmed in details.incomplete.
            logger.warning("tool call cancel failed call_id=%s", call_id)
            return None

    async def approval_status(self, approval_id: str, headers: dict[str, str], *,
                              request_id: str = "") -> dict[str, Any]:
        """GET /api/v1/tool-approvals/{id} — the tools owner's approval projection.

        The run-side resume needs approved_by/approved_at once status=approved
        (additive projection proposal, README); they are never forged here.
        """
        return await self.json_request(
            "GET", f"/api/v1/tool-approvals/{approval_id}", headers=headers, request_id=request_id,
        )


class MemoryClient(BaseClient):
    async def search(self, body: dict[str, Any], headers: dict[str, str], *,
                     request_id: str = "") -> dict[str, Any]:
        return await self.json_request(
            "POST", "/internal/v1/memories:search", headers=headers, json_body=body, request_id=request_id,
        )

    async def count_memories(self, workspace_id: str, headers: dict[str, str], *,
                             stats_path: str = "", request_id: str = "") -> int:
        """Owner-reported memory count (never a run-side guess).

        Default source: the frozen GET /internal/v1/embedding-profiles
        projection — every profile reports migration.total over the same
        ACL-visible record set. A dedicated stats route can be configured once
        the memory owner exposes it (additive proposal, README).
        """
        if stats_path:
            data = await self.json_request(
                "GET", stats_path, headers=headers, params={"workspace_id": workspace_id}, request_id=request_id,
            )
            if isinstance(data, dict) and isinstance(data.get("memories"), int):
                return data["memories"]
            raise upstream_unavailable("memory stats returned an unexpected shape")
        data = await self.json_request(
            "GET", "/internal/v1/embedding-profiles", headers=headers,
            params={"workspace_id": workspace_id}, request_id=request_id,
        )
        profiles = data.get("profiles") if isinstance(data, dict) else None
        if isinstance(profiles, list):
            for profile in profiles:
                migration = profile.get("migration") if isinstance(profile, dict) else None
                if isinstance(migration, dict) and isinstance(migration.get("total"), int):
                    return migration["total"]
            return 0
        raise upstream_unavailable("memory embedding-profiles returned an unexpected shape")


def transport_failure_error(exc: TransportFailure) -> RunError:
    if exc.kind == "timeout":
        return upstream_timeout()
    return upstream_unavailable()
