import asyncio
import json
import unittest

import httpx

from services.model.gateway import ModelGateway, ProviderConfig
from services.model.openai_stream import ModelGatewayError


def sse(*events):
    return "\n\n".join("data: " + json.dumps(event) for event in events) + "\n\n"


def content_event(text, finish=None):
    choice = {"delta": {"content": text}}
    if finish:
        choice["finish_reason"] = finish
    return {"choices": [choice]}


class ModelGatewayTests(unittest.TestCase):
    def config(self, provider="p1"):
        return ProviderConfig(provider, "http://model/v1", "model-x", "secret", "high")

    def test_payload_and_reasoning_are_forwarded_without_leaking_key(self):
        seen = {}

        def handler(request):
            seen["authorization"] = request.headers.get("authorization")
            seen["payload"] = json.loads(request.content)
            return httpx.Response(200, text=sse(content_event("ok"), content_event("", "stop"), {"choices": []}))

        async def run():
            gateway = ModelGateway(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
            return [event async for event in gateway.stream_chat(self.config(), [], [])]

        events = asyncio.run(run())
        self.assertEqual(seen["authorization"], "Bearer secret")
        self.assertEqual(seen["payload"]["reasoning_effort"], "high")
        self.assertNotIn("api_key", seen["payload"])
        self.assertNotIn("secret", json.dumps(events))
        self.assertEqual(events[0]["provider_id"], "p1")

    def test_reasoning_param_is_omitted_when_unset(self):
        seen = {}

        def handler(request):
            seen["payload"] = json.loads(request.content)
            return httpx.Response(200, text=sse(content_event("ok"), content_event("", "stop")))

        async def run():
            config = ProviderConfig("p", "http://model/v1", "m", reasoning_effort=None)
            gateway = ModelGateway(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
            return [event async for event in gateway.stream_chat(config, [], [])]

        asyncio.run(run())
        self.assertNotIn("reasoning_effort", seen["payload"])

    def test_retryable_failure_fails_over_before_content(self):
        calls = []

        def handler(request):
            calls.append(json.loads(request.content)["model"])
            if len(calls) == 1:
                return httpx.Response(429, json={"error": "rate limited"})
            return httpx.Response(200, text=sse(content_event("ok"), content_event("", "stop")))

        async def run():
            gateway = ModelGateway(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
            configs = [self.config("primary"), self.config("backup")]
            return [event async for event in gateway.stream_with_failover(configs, [], [])]

        events = asyncio.run(run())
        self.assertEqual(calls, ["model-x", "model-x"])
        self.assertIn("provider_failover", [event["type"] for event in events])
        self.assertIn("delta", [event["type"] for event in events])

    def test_non_retryable_failure_does_not_fail_over(self):
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(401, json={"error": "bad key"})

        async def run():
            gateway = ModelGateway(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
            return [event async for event in gateway.stream_with_failover(
                [self.config("primary"), self.config("backup")], [], [])]

        with self.assertRaises(ModelGatewayError):
            asyncio.run(run())
        self.assertEqual(len(calls), 1)

    def test_no_failover_after_answer_content_started(self):
        calls = []

        class BrokenStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield ("data: " + json.dumps(content_event("partial")) + "\n\n").encode()
                raise httpx.ReadError("connection lost")

        def handler(request):
            calls.append(1)
            if len(calls) == 1:
                return httpx.Response(200, stream=BrokenStream())
            return httpx.Response(200, text=sse(content_event("ok"), content_event("", "stop")))

        async def run():
            gateway = ModelGateway(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
            return [event async for event in gateway.stream_with_failover(
                [self.config("primary"), self.config("backup")], [], [])]

        with self.assertRaises(ModelGatewayError):
            asyncio.run(run())
        self.assertEqual(len(calls), 1)

    def test_model_discovery(self):
        def handler(request):
            return httpx.Response(200, json={"data": [{"id": "m1"}, {"id": "m2"}, {"name": "ignored"}]})

        async def run():
            gateway = ModelGateway(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
            return await gateway.list_models(self.config())

        self.assertEqual(asyncio.run(run()), ["m1", "m2"])


if __name__ == "__main__":
    unittest.main()
