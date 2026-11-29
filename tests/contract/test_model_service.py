import asyncio
import unittest

import httpx

from services.model.client import RemoteModelGateway
from services.model.gateway import ProviderConfig
from services.model.openai_stream import ModelGatewayError
from services.model.service import create_app
from tests.contract.test_agent_orchestrator import FakeModel


class ServiceBackedFake:
    def __init__(self, rounds):
        self.fake = FakeModel(rounds)

    async def stream_chat(self, config, messages, tools, *, temperature=0.3):
        async for event in self.fake.stream_with_failover([config], messages, tools, temperature=temperature):
            yield event


class ModelServiceTests(unittest.TestCase):
    def config(self):
        return ProviderConfig("svc", "http://model/api/v1", "fake-model")

    def test_normalized_events_survive_http_round_trip(self):
        fake = ServiceBackedFake([[
            {"type": "reasoning", "text": "r"},
            {"type": "delta", "text": "answer"},
            {"type": "finish", "reason": "stop"},
        ]])
        app = create_app(gateway=fake, provider=self.config())

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://model") as client:
                remote = RemoteModelGateway(client=client)
                return [event async for event in remote.stream_with_failover([self.config()], [], [])]

        events = asyncio.run(run())
        self.assertEqual([e["type"] for e in events], ["reasoning", "delta", "finish"])
        self.assertEqual(events[1]["text"], "answer")

    def test_service_error_becomes_gateway_error(self):
        async def fail():
            raise ModelGatewayError("upstream bad", status_code=500)

        fake = ServiceBackedFake([[fail]])
        app = create_app(gateway=fake, provider=self.config())

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://model") as client:
                remote = RemoteModelGateway(client=client)
                return [event async for event in remote.stream_with_failover([self.config()], [], [])]

        with self.assertRaises(ModelGatewayError) as caught:
            asyncio.run(run())
        self.assertIn("upstream bad", str(caught.exception))

    def test_ready_does_not_expose_key(self):
        config = ProviderConfig("svc", "http://upstream/v1", "m", api_key="secret")
        app = create_app(gateway=ServiceBackedFake([[]]), provider=config)

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://model") as client:
                return (await client.get("/health/ready")).text

        body = asyncio.run(run())
        self.assertNotIn("secret", body)
        self.assertIn("has_key", body)


if __name__ == "__main__":
    unittest.main()
