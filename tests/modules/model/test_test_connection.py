"""Jarvis "接入大脑" onboarding probe: pick provider -> paste key -> test -> save.

P03: POST /internal/v1/model/test-connection is additive to the model service.
It probes the provider with (1) a minimal chat completion and (2) a
tool-calling completion, and reports chat/tools separately and honestly: a
provider that answers chat but cannot call functions is never presented as ok.

Every test injects a fake ``httpx.MockTransport``; no real network, no live key,
no spend. The ChatGateway seam is the gateway's existing ``client=`` injection
point, so the endpoint under test is the production endpoint.
"""
from __future__ import annotations

import json
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from services.model.gateway import ModelGateway, ProviderConfig
from services.model.service import create_app

PATH = "/internal/v1/model/test-connection"
CONFIGURED = ProviderConfig(provider_id="configured", base_url="http://configured/v1",
                            model="configured-model", api_key="configured-key")
PASTED = {"base_url": "https://pasted.example/v1", "api_key": "pasted-secret-token",
          "model": "pasted-model"}


def chat_ok(text: str = "pong") -> httpx.Response:
    return httpx.Response(200, json={"choices": [{
        "index": 0, "finish_reason": "stop",
        "message": {"role": "assistant", "content": text}}]})


def tools_ok(call_observed: bool = True) -> httpx.Response:
    message = {"role": "assistant", "content": None if call_observed else "no need to call"}
    if call_observed:
        message["tool_calls"] = [{"id": "call_1", "type": "function",
                                  "function": {"name": "ping", "arguments": "{\"echo\":\"pong\"}"}}]
    return httpx.Response(200, json={"choices": [{
        "index": 0, "finish_reason": "tool_calls" if call_observed else "stop",
        "message": message}]})


def client_for(handler, config: ProviderConfig = CONFIGURED) -> TestClient:
    gateway = ModelGateway(client=httpx.AsyncClient(
        transport=httpx.MockTransport(handler), trust_env=False))
    return TestClient(create_app(gateway=gateway, provider=config))


def recorder(chat_response, tools_response):
    """Scripted upstream: records every request, answers by probe kind."""
    seen = []

    def handler(request: httpx.Request):
        payload = json.loads(request.content)
        seen.append({"url": str(request.url), "headers": dict(request.headers),
                     "payload": payload})
        return tools_response if "tools" in payload else chat_response

    return handler, seen


def test_chat_and_tool_calling_ok():
    handler, seen = recorder(chat_ok(), tools_ok())
    result = client_for(handler).post(PATH, json=PASTED).json()

    assert result["ok"] is True
    assert result["chat_ok"] is True
    assert result["tools_ok"] is True
    assert result["tool_call_observed"] is True
    assert result["model"] == "pasted-model"
    assert isinstance(result["latency_ms"], int) and result["latency_ms"] >= 0
    assert "error" not in result and "error_code" not in result
    # Two probes: one minimal chat completion, then one tool-calling completion.
    assert len(seen) == 2
    assert "tools" not in seen[0]["payload"]
    assert seen[0]["payload"]["messages"] == [{"role": "user", "content": "ping"}]
    assert seen[1]["payload"]["tools"][0]["type"] == "function"
    assert seen[1]["payload"]["tools"][0]["function"]["name"] == "ping"
    assert seen[1]["payload"]["tool_choice"] == "auto"
    assert seen[0]["url"] == "https://pasted.example/v1/chat/completions"
    assert seen[0]["headers"]["authorization"] == "Bearer pasted-secret-token"


def test_tools_unsupported_reports_tools_ok_false_without_fabricating():
    handler, seen = recorder(chat_ok(),
                             httpx.Response(400, json={"error": {
                                 "message": "tools are not supported by this model"}}))
    result = client_for(handler).post(PATH, json=PASTED).json()

    assert result["ok"] is False
    assert result["chat_ok"] is True          # chat really does work
    assert result["tools_ok"] is False        # and tool calling really does not
    assert result["tool_call_observed"] is False
    assert result["error_code"] == "tools_unsupported"
    assert "function calling" in result["error"]
    assert "tools are not supported" in result["error"]
    assert len(seen) == 2


def test_tool_capable_but_silent_model_still_reports_tools_ok():
    # A model that accepts the schema but chose not to call: accepted != called.
    handler, _ = recorder(chat_ok(), tools_ok(call_observed=False))
    result = client_for(handler).post(PATH, json=PASTED).json()

    assert result["ok"] is True
    assert result["tools_ok"] is True
    assert result["tool_call_observed"] is False


def test_unreachable_provider_reports_structured_error():
    attempts = []

    def handler(request: httpx.Request):
        attempts.append(str(request.url))
        raise httpx.ConnectError("connection refused")

    result = client_for(handler).post(PATH, json=PASTED).json()

    assert result["ok"] is False
    assert result["chat_ok"] is False
    assert result["tools_ok"] is False
    assert result["error_code"] == "unreachable"
    assert "ConnectError" in result["error"]
    assert result["model"] == "pasted-model"
    assert len(attempts) == 1                # no pointless second probe


def test_invalid_key_reports_structured_error_and_skips_tool_probe():
    handler, seen = recorder(httpx.Response(401, json={"error": "invalid api key"}), tools_ok())
    result = client_for(handler).post(PATH, json=PASTED).json()

    assert result["ok"] is False
    assert result["chat_ok"] is False
    assert result["tools_ok"] is False
    assert result["error_code"] == "invalid_key"
    assert "HTTP 401" in result["error"]
    assert len(seen) == 1


def test_key_never_echoed_back_even_when_provider_reflects_it():
    def handler(request: httpx.Request):
        return httpx.Response(400, json={"error": "bad request for key pasted-secret-token"}) \
            if "tools" not in json.loads(request.content) else tools_ok()

    response = client_for(handler).post(PATH, json=PASTED)
    assert "pasted-secret-token" not in response.text
    body = response.json()
    assert body["ok"] is False
    assert "***" in body["error"]


def test_configured_provider_used_when_body_is_empty():
    handler, seen = recorder(chat_ok(), tools_ok())
    result = client_for(handler).post(PATH, json={}).json()

    assert result["ok"] is True
    assert result["model"] == "configured-model"
    assert seen[0]["url"] == "http://configured/v1/chat/completions"
    assert seen[0]["headers"]["authorization"] == "Bearer configured-key"


def test_body_overrides_reasoning_effort_and_keeps_configured_base_url():
    handler, seen = recorder(chat_ok(), tools_ok())
    result = client_for(handler).post(PATH, json={"model": "m2", "reasoning_effort": "high"}).json()

    assert result["model"] == "m2"
    assert seen[0]["payload"]["model"] == "m2"
    assert seen[0]["payload"]["reasoning_effort"] == "high"
    assert seen[0]["url"] == "http://configured/v1/chat/completions"


def test_200_without_choices_is_invalid_response_not_a_pass():
    handler, _ = recorder(httpx.Response(200, json={"object": "chat.completion"}), tools_ok())
    result = client_for(handler).post(PATH, json=PASTED).json()

    assert result["ok"] is False
    assert result["chat_ok"] is False
    assert result["error_code"] == "invalid_response"


def test_missing_model_and_bad_base_url_are_structured():
    handler, seen = recorder(chat_ok(), tools_ok())
    client = client_for(handler, config=ProviderConfig(
        provider_id="blank", base_url="http://configured/v1", model="", api_key=""))

    missing = client.post(PATH, json={}).json()
    assert missing["ok"] is False and missing["error_code"] == "missing_model"

    bad_url = client.post(PATH, json={"base_url": "ftp://nope/v1"}).json()
    assert bad_url["ok"] is False and bad_url["error_code"] == "invalid_base_url"
    assert seen == []                        # validation never reaches the provider


def test_no_proxy_vars_are_visible_to_this_suite():
    names = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
             "http_proxy", "https_proxy", "all_proxy", "no_proxy")
    assert [name for name in names if name in os.environ] == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))