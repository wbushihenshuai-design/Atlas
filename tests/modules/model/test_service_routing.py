"""P02: the model service must honor per-run model/reasoning, else fall back.

Additive override on the M1 /api/v1/chat/stream surface. Uses a recording fake
gateway; no real upstream, no network.
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from services.model.gateway import ProviderConfig
from services.model.service import create_app

BASE = ProviderConfig(provider_id="p", base_url="http://model/v1",
                      model="base-model", reasoning_effort=None)


class RecordingGateway:
    def __init__(self):
        self.seen = []

    async def list_models(self, config):
        return [config.model]

    async def stream_chat(self, config, messages, tools, *, temperature=0.3):
        self.seen.append({"model": config.model,
                          "reasoning_effort": config.reasoning_effort,
                          "temperature": temperature})
        yield {"type": "delta", "text": "hi"}


def make_client(gateway):
    return TestClient(create_app(gateway=gateway, provider=BASE))


def test_per_request_model_and_reasoning_override():
    gateway = RecordingGateway()
    client = make_client(gateway)
    response = client.post("/api/v1/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": "chosen-model", "reasoning_effort": "high"})
    assert response.status_code == 200
    assert gateway.seen[0]["model"] == "chosen-model"
    assert gateway.seen[0]["reasoning_effort"] == "high"


def test_fallback_to_configured_provider_when_absent():
    gateway = RecordingGateway()
    client = make_client(gateway)
    response = client.post("/api/v1/chat/stream",
                           json={"messages": [{"role": "user", "content": "hi"}]})
    assert response.status_code == 200
    assert gateway.seen[0]["model"] == "base-model"
    assert gateway.seen[0]["reasoning_effort"] is None


def test_blank_override_ignored():
    gateway = RecordingGateway()
    client = make_client(gateway)
    client.post("/api/v1/chat/stream",
                json={"messages": [], "model": "   ", "reasoning_effort": ""})
    assert gateway.seen[0]["model"] == "base-model"
    assert gateway.seen[0]["reasoning_effort"] is None


def test_non_string_override_ignored():
    gateway = RecordingGateway()
    client = make_client(gateway)
    client.post("/api/v1/chat/stream",
                json={"messages": [], "model": {"name": "x"}, "reasoning_effort": 3})
    assert gateway.seen[0]["model"] == "base-model"
