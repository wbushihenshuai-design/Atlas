"""Provider configuration, model discovery, and guarded streaming failover."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, Iterable, List, Optional

import httpx

from services.model.openai_stream import ModelGatewayError, stream_chat_completions

# Onboarding "接入大脑" probe: a chat completion and a tool-calling completion.
# Both are deliberately tiny (one user ping, one tool schema) so the test costs
# a fraction of a cent and cannot be mistaken for a real answer.
_PROBE_PROMPT = "ping"
_PROBE_TOOL_PROMPT = "Call the ping tool once with echo='pong'."
_PROBE_MAX_TOKENS = 64
_PROBE_TIMEOUT_SEC = 20.0
_PROBE_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "ping",
        "description": "Echo a short string; used only to probe tool-calling support.",
        "parameters": {
            "type": "object",
            "properties": {"echo": {"type": "string", "description": "Short echo string."}},
            "required": ["echo"],
            "additionalProperties": False,
        },
    },
}
# A provider that rejects the tool-enabled request while accepting the plain
# chat request is telling us function calling is unsupported, not broken.
_TOOL_REJECTED_STATUS = frozenset({400, 404, 405, 422, 501})
_INVALID_KEY_STATUS = frozenset({401, 403})
_ERROR_BODY_CHARS = 300


@dataclass(frozen=True)
class ProviderConfig:
    provider_id: str
    base_url: str
    model: str
    api_key: str = ""
    reasoning_effort: Optional[str] = None
    timeout_sec: float = 300.0

    def public_dict(self) -> Dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "base_url": self.base_url,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "has_key": bool(self.api_key),
        }


@dataclass(frozen=True)
class ConnectionProbe:
    """Honest result of an onboarding connection test.

    ``ok`` is the agent-readiness answer: a provider is only ``ok`` when both the
    plain chat probe and the tool-calling probe succeeded. ``chat_ok`` and
    ``tools_ok`` are reported independently so a provider that answers chat but
    cannot call functions is never presented as fully working.
    """

    ok: bool
    chat_ok: bool
    tools_ok: bool
    model: str
    latency_ms: int
    error: Optional[str] = None
    error_code: Optional[str] = None
    tool_call_observed: bool = False

    def as_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "ok": self.ok,
            "chat_ok": self.chat_ok,
            "tools_ok": self.tools_ok,
            "model": self.model,
            "latency_ms": self.latency_ms,
            "tool_call_observed": self.tool_call_observed,
        }
        if self.error is not None:
            data["error"] = self.error
        if self.error_code is not None:
            data["error_code"] = self.error_code
        return data


class ModelGateway:
    def __init__(self, *, client: httpx.AsyncClient | None = None):
        self._client = client

    @asynccontextmanager
    async def _client_for(self, config: ProviderConfig, *, timeout: Optional[float] = None):
        # An injected client belongs to the caller and must remain reusable for
        # retries/failover; otherwise the gateway owns a per-request client.
        if self._client is not None:
            yield self._client
        else:
            trust_proxy = os.environ.get("ATLAS_MODEL_TRUST_ENV_PROXY", "").strip().lower() in ("1", "true", "yes")
            async with httpx.AsyncClient(
                timeout=config.timeout_sec if timeout is None else timeout,
                trust_env=trust_proxy,
            ) as client:
                yield client

    async def list_models(self, config: ProviderConfig) -> List[str]:
        headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
        async with self._client_for(config) as client:
            response = await client.get(f"{config.base_url.rstrip('/')}/models", headers=headers)
        if response.status_code != 200:
            raise ModelGatewayError(
                f"Model discovery failed with HTTP {response.status_code}",
                status_code=response.status_code,
                body=response.text,
            )
        payload = response.json()
        return [item["id"] for item in payload.get("data", []) if item.get("id")]

    async def probe_connection(self, config: ProviderConfig) -> ConnectionProbe:
        """Probe a provider with a minimal chat completion and a tool completion.

        Both probes are non-streaming POSTs to ``{base_url}/chat/completions``.
        They are honest, not optimistic:

        * a transport failure reports ``unreachable``/``timeout``;
        * a 401/403 reports ``invalid_key``;
        * a 200 body that is not a chat completion reports ``invalid_response``;
        * a tools request the provider rejects (while plain chat worked) reports
          ``tools_ok=False`` with ``tools_unsupported`` — never a fabricated pass;
        * ``tool_call_observed`` records whether the model actually emitted a
          call, so ``tools_ok=True`` means "the provider accepts function
          calling and answered", not "the model chose to call".

        The chat probe runs first and the tools probe is skipped when chat
        already failed, so an invalid key costs one request, not two.
        """
        started = time.monotonic()
        url = f"{config.base_url.rstrip('/')}/chat/completions"
        headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
        async with self._client_for(config, timeout=min(config.timeout_sec, _PROBE_TIMEOUT_SEC)) as client:
            chat = await self._probe_once(client, url, headers, config, tools=None)
            if not chat["ok"]:
                return ConnectionProbe(
                    ok=False, chat_ok=False, tools_ok=False, model=config.model,
                    latency_ms=_elapsed_ms(started), error=chat["error"],
                    error_code=chat["error_code"],
                )
            tools = await self._probe_once(client, url, headers, config, tools=[_PROBE_TOOL])

        tools_ok = tools["ok"]
        errors = []
        if not tools_ok:
            errors.append(f"chat completion works, but function calling does not: {tools['error']}")
        return ConnectionProbe(
            ok=tools_ok, chat_ok=True, tools_ok=tools_ok, model=config.model,
            latency_ms=_elapsed_ms(started),
            error="; ".join(errors) or None,
            error_code=None if tools_ok else tools["error_code"],
            tool_call_observed=tools.get("tool_call_observed", False),
        )

    async def _probe_once(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: Dict[str, str],
        config: ProviderConfig,
        *,
        tools: Optional[List[Dict[str, Any]]],
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": config.model,
            "messages": [{"role": "user", "content": _PROBE_TOOL_PROMPT if tools else _PROBE_PROMPT}],
            "max_tokens": _PROBE_MAX_TOKENS,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if config.reasoning_effort:
            payload["reasoning_effort"] = config.reasoning_effort
        try:
            response = await client.post(url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            return {"ok": False, "error_code": _transport_error_code(exc),
                    "error": f"{type(exc).__name__}: {_redact(str(exc) or 'no detail', config.api_key)}"}

        if response.status_code != 200:
            code = _status_error_code(response.status_code, tools)
            detail = _redact(response.text[:_ERROR_BODY_CHARS].strip(), config.api_key)
            return {"ok": False, "error_code": code,
                    "error": f"HTTP {response.status_code} from {_display_url(url)}"
                             + (f": {detail}" if detail else "")}

        try:
            frame = response.json()
        except ValueError:
            return {"ok": False, "error_code": "invalid_response",
                    "error": "Provider returned a non-JSON body for a chat completion"}
        if not isinstance(frame, dict):
            return {"ok": False, "error_code": "invalid_response",
                    "error": "Provider returned a non-object chat completion"}
        if frame.get("error"):
            return {"ok": False, "error_code": "invalid_response",
                    "error": f"Provider error frame: {_redact(str(frame['error'])[:_ERROR_BODY_CHARS], config.api_key)}"}
        choices = frame.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return {"ok": False, "error_code": "invalid_response",
                    "error": "Provider response carried no chat completion choices"}
        message = choices[0].get("message")
        if not isinstance(message, dict):
            return {"ok": False, "error_code": "invalid_response",
                    "error": "Provider response carried no message object"}
        tool_calls = message.get("tool_calls")
        return {"ok": True, "tool_call_observed": bool(tool_calls)}

    async def stream_chat(
        self,
        config: ProviderConfig,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        *,
        temperature: float = 0.3,
    ) -> AsyncIterator[Dict[str, Any]]:
        payload: Dict[str, Any] = {
            "model": config.model,
            "messages": messages,
            "temperature": temperature,
        }
        if tools:
            payload["tools"] = tools
        if config.reasoning_effort:
            payload["reasoning_effort"] = config.reasoning_effort
        headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
        async with self._client_for(config) as client:
            async for event in stream_chat_completions(
                client, f"{config.base_url.rstrip('/')}/chat/completions", payload, headers
            ):
                # Provider identity is additive and does not alter the frozen
                # provider event shape consumed by the run layer.
                yield {**event, "provider_id": config.provider_id, "model": config.model}

    async def stream_with_failover(
        self,
        configs: Iterable[ProviderConfig],
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        *,
        temperature: float = 0.3,
    ) -> AsyncIterator[Dict[str, Any]]:
        """Fail over only before any answer/tool content has been emitted.

        A mid-answer provider switch would create a mixed, unauditable run and
        is therefore never performed silently.
        """
        candidates = list(configs)
        if not candidates:
            raise ValueError("at least one provider config is required")
        last_error: Optional[ModelGatewayError] = None
        for index, config in enumerate(candidates):
            emitted_content = False
            try:
                async for event in self.stream_chat(config, messages, tools, temperature=temperature):
                    if event["type"] in {"delta", "reasoning", "tool_call_start", "tool_call_delta"}:
                        emitted_content = True
                    yield event
                return
            except ModelGatewayError as exc:
                last_error = exc
                yield {
                    "type": "provider_error",
                    "provider_id": config.provider_id,
                    "model": config.model,
                    "status_code": exc.status_code,
                    "message": str(exc),
                }
                retryable = exc.status_code in {408, 409, 425, 429, 500, 502, 503, 504} or exc.status_code is None
                if emitted_content or not retryable or index == len(candidates) - 1:
                    raise
                yield {
                    "type": "provider_failover",
                    "from_provider_id": config.provider_id,
                    "to_provider_id": candidates[index + 1].provider_id,
                }
        assert last_error is not None
        raise last_error


def _elapsed_ms(started: float) -> int:
    return int(round((time.monotonic() - started) * 1000))


def _transport_error_code(exc: httpx.HTTPError) -> str:
    if isinstance(exc, httpx.ConnectError):
        return "unreachable"
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    return "transport_error"


def _status_error_code(status_code: int, tools: Optional[List[Dict[str, Any]]]) -> str:
    if status_code in _INVALID_KEY_STATUS:
        return "invalid_key"
    if tools is not None and status_code in _TOOL_REJECTED_STATUS:
        return "tools_unsupported"
    return "http_error"


def _redact(text: str, api_key: str) -> str:
    """Provider error bodies are diagnostics: the pasted key must not echo back."""
    if api_key and api_key in text:
        return text.replace(api_key, "***")
    return text


def _display_url(url: str) -> str:
    """Scheme and host only: never echo query strings or embedded credentials."""
    try:
        parsed = httpx.URL(url)
    except Exception:  # noqa: BLE001 - a bad URL is reported, never raised here
        return "<invalid base_url>"
    if not parsed.scheme or not parsed.host:
        return "<invalid base_url>"
    origin = f"{parsed.scheme}://{parsed.host}"
    if parsed.port:
        origin = f"{origin}:{parsed.port}"
    return origin
