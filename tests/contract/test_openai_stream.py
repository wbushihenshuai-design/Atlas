import asyncio
import json
import unittest

import httpx

from services.model.openai_stream import (
    ModelGatewayError,
    OpenAIStreamParser,
    iter_sse_data,
    stream_chat_completions,
)


def frame(delta, finish_reason=None):
    choice = {"delta": delta}
    if finish_reason:
        choice["finish_reason"] = finish_reason
    return json.dumps({"choices": [choice]})


class OpenAIStreamParserTests(unittest.TestCase):
    def test_reasoning_and_content_are_separate_channels(self):
        parser = OpenAIStreamParser()
        events = []
        for payload in (
            frame({"role": "assistant", "reasoning_content": "think-1"}),
            frame({"reasoning_content": "think-2"}),
            frame({"content": "answer"}),
            frame({}, "stop"),
        ):
            events.extend(parser.feed_payload(payload))

        self.assertEqual(
            [(e["type"], e.get("text")) for e in events if e["type"] in ("reasoning", "delta")],
            [("reasoning", "think-1"), ("reasoning", "think-2"), ("delta", "answer")],
        )
        self.assertEqual(parser.finish_reason, "stop")
        self.assertEqual(events[-1], {"type": "finish", "reason": "stop"})

    def test_tool_calls_are_aggregated_by_index(self):
        parser = OpenAIStreamParser()
        for payload in (
            frame({"tool_calls": [{"index": 0, "id": "call_a", "type": "function",
                                    "function": {"name": "list_dir", "arguments": ""}}]}),
            frame({"tool_calls": [{"index": 0, "function": {"arguments": '{"path":'}}]}),
            frame({"tool_calls": [{"index": 1, "id": "call_b", "type": "function",
                                    "function": {"name": "read_file", "arguments": '{"path":"a.md"}'}}]}),
            frame({"tool_calls": [{"index": 0, "function": {"arguments": ' "."}'}}]}),
            frame({}, "tool_calls"),
        ):
            list(parser.feed_payload(payload))

        calls = parser.validated_tool_calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["id"], "call_a")
        self.assertEqual(calls[0]["function"]["name"], "list_dir")
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"path": "."})
        self.assertEqual(json.loads(calls[1]["function"]["arguments"]), {"path": "a.md"})

    def test_invalid_tool_arguments_fail_closed(self):
        parser = OpenAIStreamParser()
        list(parser.feed_payload(frame({"tool_calls": [{"index": 0, "id": "call_x",
            "function": {"name": "run_shell", "arguments": '{"command":'}}]})))
        with self.assertRaises(ModelGatewayError):
            parser.validated_tool_calls()

    def test_invalid_provider_frame_is_an_error(self):
        with self.assertRaises(ModelGatewayError):
            list(OpenAIStreamParser().feed_payload("not-json"))

    def test_sse_comments_and_multiline_data(self):
        lines = [": heartbeat", "", "data: {\"a\":", "data: 1}", "", "data: [DONE]", ""]
        self.assertEqual(list(iter_sse_data(lines)), ['{"a":\n1}', "[DONE]"])

    def test_usage_only_frame_is_retained(self):
        parser = OpenAIStreamParser()
        events = list(parser.feed_payload(json.dumps({"usage": {"total_tokens": 42}, "choices": []})))
        self.assertEqual(events, [{"type": "usage", "usage": {"total_tokens": 42}}])
        self.assertEqual(parser.usage["total_tokens"], 42)


class OpenAIHTTPStreamTests(unittest.TestCase):
    def test_http_stream_yields_normalized_events(self):
        payloads = "\n\n".join([
            "data: " + frame({"role": "assistant", "reasoning_content": "t"}),
            "data: " + frame({"content": "hello"}),
            "data: " + frame({}, "stop"),
            "data: [DONE]",
            "",
        ])

        def handler(request):
            self.assertTrue(json.loads(request.content)["stream"])
            return httpx.Response(200, text=payloads)

        async def run():
            events = []
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                async for event in stream_chat_completions(client, "http://model/v1/chat/completions", {}, {}):
                    events.append(event)
            return events

        events = asyncio.run(run())
        kinds = [event["type"] for event in events]
        self.assertIn("reasoning", kinds)
        self.assertIn("delta", kinds)
        self.assertIn("finish", kinds)
        self.assertIn("provider_done", kinds)
        self.assertEqual(kinds[-1], "upstream_closed")

    def test_non_200_preserves_status_and_bounded_body(self):
        def handler(request):
            return httpx.Response(401, json={"error": "bad key"})

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                async for _ in stream_chat_completions(client, "http://model/v1/chat/completions", {}, {}):
                    pass

        with self.assertRaises(ModelGatewayError) as caught:
            asyncio.run(run())
        self.assertEqual(caught.exception.status_code, 401)
        self.assertIn("bad key", caught.exception.body)


if __name__ == "__main__":
    unittest.main()
