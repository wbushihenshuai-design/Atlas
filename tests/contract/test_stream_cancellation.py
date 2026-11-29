import asyncio
import time
import unittest

import httpx

from services.model.openai_stream import stream_chat_completions
from tests.contract.fake_stream_server import FakeStreamServer


class StreamingCancellationTests(unittest.TestCase):
    def test_first_token_arrives_before_upstream_finishes(self):
        fixture = FakeStreamServer(chunks=20, delay=0.1)
        with fixture as url:
            async def run():
                async with httpx.AsyncClient(timeout=10) as client:
                    async for event in stream_chat_completions(client, url, {}, {}):
                        if event["type"] == "delta":
                            return time.monotonic()
            started = time.monotonic()
            first_at = asyncio.run(run())
            self.assertIsNotNone(first_at)
            self.assertTrue(fixture.finished.wait(5), "fixture did not terminate")
            self.assertLess(first_at, fixture.finished_at,
                            "first delta arrived only after upstream had completed")
            self.assertGreater(fixture.finished_at - started, first_at - started)

    def test_breaking_stream_closes_upstream_early(self):
        fixture = FakeStreamServer(chunks=50, delay=0.02)
        with fixture as url:
            async def run():
                count = 0
                async with httpx.AsyncClient(timeout=10) as client:
                    async for event in stream_chat_completions(client, url, {}, {}):
                        if event["type"] == "delta":
                            count += 1
                            if count == 3:
                                break
                return count

            count = asyncio.run(run())
            self.assertEqual(count, 3)
            self.assertTrue(fixture.disconnected.wait(2), "upstream did not observe client disconnect")
            self.assertLess(fixture.sent_chunks, 50)

    def test_tool_call_fixture_finishes_with_valid_arguments(self):
        with FakeStreamServer(chunks=1, delay=0, with_tool_call=True) as url:
            async def run():
                events = []
                async with httpx.AsyncClient(timeout=10) as client:
                    async for event in stream_chat_completions(client, url, {}, {}):
                        events.append(event)
                return events

            events = asyncio.run(run())
            kinds = [event["type"] for event in events]
            self.assertIn("tool_call_start", kinds)
            self.assertIn("tool_call_delta", kinds)
            self.assertIn("finish", kinds)
            finishes = [event for event in events if event["type"] == "finish"]
            self.assertEqual(finishes[-1]["reason"], "tool_calls")


if __name__ == "__main__":
    unittest.main()
