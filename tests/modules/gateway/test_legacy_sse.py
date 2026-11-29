"""Unit tests for the frozen run.* -> legacy SSE projection (compatibility.md)."""
from __future__ import annotations

import unittest

from services.gateway.legacy_sse import (
    TOOL_RESULT_MAX_CHARS,
    legacy_done,
    legacy_session,
    project_run_event,
)
from services.gateway.sse import SseParser, format_legacy_event, serialize


def envelope(kind: str, payload: dict) -> dict:
    return {"type": kind, "payload": payload, "run_id": "run_x", "seq": 1}


class LegacyProjectionTests(unittest.TestCase):
    def test_delta_maps_content_only(self):
        events = project_run_event(envelope("run.output.delta", {
            "message_id": "m1", "content_delta": "你好",
            "reasoning_content_delta": "秘密推理", "attempt": 1,
        }))
        self.assertEqual(events, [{"event": "delta", "data": {"text": "你好"}}])
        self.assertNotIn("秘密推理", str(events))

    def test_empty_content_delta_is_skipped(self):
        self.assertEqual(project_run_event(envelope("run.output.delta", {
            "message_id": "m1", "content_delta": "",
            "reasoning_content_delta": "只有推理", "attempt": 1,
        })), [])

    def test_tool_call_maps_arguments_object(self):
        events = project_run_event(envelope("run.tool.call", {
            "call_id": "call_019b0000-0000-7000-8000-000000000006",
            "name": "list_dir", "arguments": {"path": "."}, "attempt": 1,
        }))
        self.assertEqual(events, [{"event": "tool_call", "data": {
            "name": "list_dir", "args": {"path": "."},
            "id": "call_019b0000-0000-7000-8000-000000000006",
        }}])

    def test_tool_result_text_projection_truncates_to_3000(self):
        events = project_run_event(envelope("run.tool.result", {
            "call_id": "call_019b0000-0000-7000-8000-000000000006",
            "name": "read_file", "status": "succeeded",
            "result": {"text": "x" * 3100, "output": {"content": "结构化"}},
        }))
        self.assertEqual(len(events), 1)
        data = events[0]["data"]
        self.assertEqual(data["name"], "read_file")
        self.assertEqual(data["result"], "x" * TOOL_RESULT_MAX_CHARS)
        self.assertEqual(len(data["result"]), 3000)
        self.assertEqual(data["id"], "call_019b0000-0000-7000-8000-000000000006")

    def test_tool_result_without_text_projects_empty_string(self):
        events = project_run_event(envelope("run.tool.result", {
            "call_id": "call_x", "name": "system_info", "status": "succeeded",
            "result": {"output": {"os": "linux"}},
        }))
        self.assertEqual(events[0]["data"]["result"], "")

    def test_compact_mapping(self):
        events = project_run_event(envelope("run.compacted", {
            "summary": "早前对话摘要", "compact_at": 700,
        }))
        self.assertEqual(events, [{"event": "compact", "data": {
            "summary": "早前对话摘要", "compact_at": 700,
        }}])

    def test_failed_stage_whitelist(self):
        for stage, expected in (("llm", "llm"), ("tool", "tool"), ("compact", "compact"),
                                ("run", "run"), ("bogus", "run"), (None, "run")):
            error = {"code": "INTERNAL", "message": "上游失败", "retryable": False,
                     "request_id": "req_x"}
            if stage is not None:
                error["details"] = {"stage": stage}
            events = project_run_event(envelope("run.failed", {
                "state": "failed", "last_seq": 5, "error": error,
            }))
            self.assertEqual(events, [{"event": "error", "data": {
                "stage": expected, "message": "上游失败",
            }}], stage)

    def test_failed_message_is_bounded(self):
        events = project_run_event(envelope("run.failed", {
            "state": "failed", "last_seq": 5,
            "error": {"code": "INTERNAL", "message": "m" * 2000, "retryable": False,
                      "request_id": "req_x"},
        }))
        self.assertEqual(len(events[0]["data"]["message"]), 1024)

    def test_failed_without_error_uses_generic_message(self):
        events = project_run_event(envelope("run.failed", {
            "state": "failed", "last_seq": 5, "error": None,
        }))
        self.assertEqual(events[0]["data"], {"stage": "run", "message": "run failed"})

    def test_events_without_legacy_equivalent_project_to_nothing(self):
        for kind in ("run.queued", "run.started", "run.message.completed",
                     "run.approval.required", "run.cancel_requested",
                     "run.child.cancel_requested", "run.recovered",
                     "run.succeeded", "run.cancelled",
                     "stream.heartbeat", "stream.backpressure", "totally.unknown"):
            self.assertEqual(project_run_event(envelope(kind, {})), [], kind)

    def test_done_and_session_shapes(self):
        self.assertEqual(
            legacy_session("s_aaaaaaaaaaaa"),
            {"event": "session", "data": {"session_id": "s_aaaaaaaaaaaa"}},
        )
        self.assertEqual(
            legacy_done("s_aaaaaaaaaaaa", {"sessions": 2, "messages": 6, "memories": 1}),
            {"event": "done", "data": {
                "session_id": "s_aaaaaaaaaaaa", "sessions": 2, "messages": 6, "memories": 1,
            }},
        )

    def test_legacy_wire_format(self):
        wire = format_legacy_event("delta", {"text": "你好"})
        self.assertEqual(wire, 'event: delta\ndata: {"text": "你好"}\n\n')


class SseParserTests(unittest.TestCase):
    def test_incremental_feed_with_split_utf8_and_crlf(self):
        parser = SseParser()
        block = 'id: evt_1\r\nevent: run.output.delta\r\ndata: {"text": "你好"}\r\n\r\n'.encode("utf-8")
        self.assertEqual(parser.feed(block[:10]), [])
        events = parser.feed(block[10:])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].id, "evt_1")
        self.assertEqual(events[0].event, "run.output.delta")
        self.assertEqual(events[0].data, '{"text": "你好"}')

    def test_multiple_data_lines_and_comments(self):
        parser = SseParser()
        events = parser.feed(b": comment\nevent: x\ndata: line1\ndata: line2\n\n")
        self.assertEqual(events[0].data, "line1\nline2")

    def test_serialize_round_trip_preserves_id_absence(self):
        parser = SseParser()
        events = parser.feed(b"event: stream.heartbeat\ndata: {\"seq\": 1}\n\n")
        self.assertIsNone(events[0].id)
        wire = serialize(events[0])
        self.assertNotIn("id:", wire)
        reparsed = SseParser().feed(wire.encode("utf-8"))
        self.assertEqual(reparsed[0].data, events[0].data)
        self.assertIsNone(reparsed[0].id)


if __name__ == "__main__":
    unittest.main()