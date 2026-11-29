"""Remote ModelGateway adapter used by the run service over internal HTTP/SSE."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, Iterable, List

import httpx

from services.model.gateway import ProviderConfig
from services.model.openai_stream import ModelGatewayError


class RemoteModelGateway:
    def __init__(self, *, client: httpx.AsyncClient | None = None):
        self._client = client

    @asynccontextmanager
    async def _client_for(self, config: ProviderConfig):
        if self._client is not None:
            yield self._client
        else:
            async with httpx.AsyncClient(timeout=config.timeout_sec) as client:
                yield client

    async def stream_chat(self, config: ProviderConfig, messages, tools, *, temperature=0.3):
        payload = {"messages": messages, "tools": tools, "temperature": temperature}
        async with self._client_for(config) as client:
            try:
                async with client.stream(
                    "POST", f"{config.base_url.rstrip('/')}/chat/stream", json=payload
                ) as response:
                    if response.status_code != 200:
                        body = await response.aread()
                        raise ModelGatewayError(
                            f"Model service returned HTTP {response.status_code}",
                            status_code=response.status_code,
                            body=body.decode("utf-8", "replace"),
                        )
                    kind = None
                    data_parts: List[str] = []
                    async for line in response.aiter_lines():
                        line = line.rstrip("\r\n")
                        if not line:
                            if kind and data_parts:
                                event = json.loads("\n".join(data_parts))
                                if kind == "error":
                                    raise ModelGatewayError(
                                        event.get("message", "model service error"),
                                        status_code=event.get("status_code"),
                                    )
                                yield event
                            kind = None
                            data_parts = []
                        elif line.startswith("event:"):
                            kind = line[6:].strip()
                        elif line.startswith("data:"):
                            data_parts.append(line[5:].lstrip())
            except httpx.HTTPError as exc:
                raise ModelGatewayError(f"Model service transport error: {exc}") from exc

    async def stream_with_failover(self, configs: Iterable[ProviderConfig], messages, tools, *,
                                   temperature=0.3) -> AsyncIterator[Dict[str, Any]]:
        candidates = list(configs)
        if not candidates:
            raise ValueError("at least one model service config is required")
        for index, config in enumerate(candidates):
            emitted_content = False
            try:
                async for event in self.stream_chat(config, messages, tools, temperature=temperature):
                    if event["type"] in {"delta", "reasoning", "tool_call_start", "tool_call_delta"}:
                        emitted_content = True
                    yield event
                return
            except ModelGatewayError as exc:
                yield {
                    "type": "provider_error", "provider_id": config.provider_id,
                    "model": config.model, "status_code": exc.status_code, "message": str(exc),
                }
                retryable = exc.status_code in {408, 409, 425, 429, 500, 502, 503, 504} or exc.status_code is None
                if emitted_content or not retryable or index == len(candidates) - 1:
                    raise
                yield {
                    "type": "provider_failover",
                    "from_provider_id": config.provider_id,
                    "to_provider_id": candidates[index + 1].provider_id,
                }
