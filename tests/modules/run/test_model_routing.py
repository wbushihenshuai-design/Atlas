"""P02 client side: the M1/OpenAI request body must carry the selected model.

Previously the non-contract branch dropped model/reasoning, so the upstream used
its default regardless of the RunSpec selection. MockTransport; no real network.
"""
from __future__ import annotations

import asyncio
import json

import httpx

from services.run.clients import ModelClient, ModelProviderConfig

_SSE = 'event: delta\ndata: {"type":"delta","text":"hi"}\n\n'


def _client(handler):
    return ModelClient("http://model", generate_path="/api/v1/chat/stream",
                       transport_factory=lambda url: httpx.MockTransport(handler))


def _consume(client, config):
    async def run():
        return [event async for event in client.stream_generate(
            config=config, messages=[{"role": "user", "content": "hi"}], tools=[],
            temperature=0.3, headers={}, attempt=1,
            deadline_at="2030-01-01T00:00:00Z", request_id="req_x", run_id="run_x")]
    return asyncio.run(run())


def test_m1_body_carries_model_and_reasoning():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, text=_SSE, headers={"content-type": "text/event-stream"})

    config = ModelProviderConfig(provider_id="p", base_url="http://model",
                                 model="chosen-model", reasoning_effort="high")
    events = _consume(_client(handler), config)
    assert seen["body"]["model"] == "chosen-model"
    assert seen["body"]["reasoning_effort"] == "high"
    assert events and events[0]["type"] == "delta"


def test_m1_body_omits_model_when_unset():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, text=_SSE, headers={"content-type": "text/event-stream"})

    config = ModelProviderConfig(provider_id="p", base_url="http://model",
                                 model="", reasoning_effort=None)
    _consume(_client(handler), config)
    assert "model" not in seen["body"]
    assert "reasoning_effort" not in seen["body"]
