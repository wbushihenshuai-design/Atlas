import copy
from unittest import mock

from _harness import IsolatedAppCase, load_json, load_jsonl, parse_sse


class ChatSseGoldenTests(IsolatedAppCase):
    def test_text_chat_sse_matches_golden(self):
        with self.client as client:
            response = client.post("/api/chat", json={"session_id": "s_text", "message": "hello"})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        events = parse_sse(response.text)
        self.assert_event_catalog(events)
        self.assertEqual(events, load_jsonl("chat.text.events.jsonl"))

    def test_tool_loop_sse_and_persisted_roles_match_golden(self):
        with self.client as client:
            response = client.post("/api/chat", json={"session_id": "s_tool", "message": "读目录"})
            messages = client.get("/api/sessions/s_tool/messages")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        events = parse_sse(response.text)
        self.assert_event_catalog(events)
        self.assertEqual(events, load_jsonl("chat.tool.events.jsonl"))
        self.assertEqual(
            [(row["role"], row["content"]) for row in messages.json()],
            [
                ("user", "读目录"),
                ("assistant", ""),
                ("tool", "(空目录)"),
                ("assistant", "[mock] 工具返回：(空目录)"),
            ],
        )

    def test_llm_failure_emits_error_then_done(self):
        async def failed_model(_messages):
            raise RuntimeError("fake model unavailable")

        with self.client as client, mock.patch.object(self.app, "call_llm", failed_model):
            response = client.post("/api/chat", json={"session_id": "s_error", "message": "hello"})

        self.assertEqual(response.status_code, 200)
        events = parse_sse(response.text)
        self.assert_event_catalog(events)
        self.assertEqual(events, load_jsonl("chat.llm_error.events.jsonl"))

    def test_tool_result_event_is_truncated_to_3000_characters(self):
        call = {
            "id": "call_long_result",
            "type": "function",
            "function": {"name": "list_dir", "arguments": "{\"path\":\".\"}"},
        }

        async def fake_model(messages):
            if messages[-1]["role"] == "user":
                return "", [call]
            return "finished", []

        with self.client as client, mock.patch.object(self.app, "call_llm", fake_model), mock.patch.object(
            self.app, "run_tool", return_value="x" * 3100
        ):
            response = client.post("/api/chat", json={"session_id": "s_long_tool", "message": "long"})
            messages = client.get("/api/sessions/s_long_tool/messages").json()

        events = parse_sse(response.text)
        self.assert_event_catalog(events)
        tool_result = next(event for event in events if event["event"] == "tool_result")
        self.assertEqual(tool_result["data"], {"name": "list_dir", "result": "x" * 3000, "id": "call_long_result"})
        self.assertEqual(next(row for row in messages if row["role"] == "tool")["content"], "x" * 3100)


class CompactionContractTests(IsolatedAppCase):
    def setUp(self):
        super().setUp()
        self.app.KEEP_RECENT = 2

    def test_compact_below_threshold_does_not_create_summary(self):
        self.app.COMPACT_AT = 10000
        self.seed_messages(
            "s_below",
            [("user", "one"), ("assistant", "two"), ("user", "three"), ("assistant", "four")],
        )
        with self.client as client:
            response = client.post("/api/compact", params={"sid": "s_below"})
            sessions = client.get("/api/sessions").json()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"compacted": False, "summary": None, "compact_at": 10000})
        self.assertEqual(sessions[0]["has_summary"], 0)
        self.assertEqual(sessions[0]["compacted_upto"], 0)

    def test_compact_trigger_sets_summary_and_watermark(self):
        self.app.COMPACT_AT = 10
        self.seed_messages(
            "s_compact",
            [("user", "旧消息一"), ("assistant", "旧消息二"), ("user", "旧消息三"), ("assistant", "旧消息四")],
        )
        with self.client as client:
            response = client.post("/api/compact", params={"sid": "s_compact"})
            sessions = client.get("/api/sessions").json()
            messages = client.get("/api/sessions/s_compact/messages").json()

        expected_summary = "[mock-summary] 早前对话：用户让助手在本机做了若干文件与命令操作；产物在 workspace 下；无未决问题。"
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"compacted": True, "summary": expected_summary, "compact_at": 10},
        )
        self.assertEqual(sessions[0]["has_summary"], 1)
        self.assertEqual(sessions[0]["compacted_upto"], 2)
        self.assertEqual(len(messages), 4, "compaction must not delete the stored original messages")

    def test_chat_compact_event_precedes_delta_and_summary_is_injected(self):
        self.app.COMPACT_AT = 10
        self.seed_messages(
            "s_compact_chat",
            [("user", "旧消息一"), ("assistant", "旧消息二"), ("user", "旧消息三"), ("assistant", "旧消息四")],
        )
        captured = []

        async def fake_model(messages):
            captured.extend(copy.deepcopy(messages))
            return "压缩后继续", []

        with self.client as client, mock.patch.object(self.app, "call_llm", fake_model):
            response = client.post("/api/chat", json={"session_id": "s_compact_chat", "message": "next"})

        events = parse_sse(response.text)
        self.assert_event_catalog(events)
        self.assertEqual([event["event"] for event in events], ["session", "compact", "delta", "done"])
        expected_summary = "[mock-summary] 早前对话：用户让助手在本机做了若干文件与命令操作；产物在 workspace 下；无未决问题。"
        self.assertEqual(events[1]["data"], {"summary": expected_summary, "compact_at": 10})
        self.assertEqual(events[2]["data"], {"text": "压缩后继续"})
        self.assertIn("[早前对话摘要]\n" + expected_summary, captured[0]["content"])
        self.assertEqual(
            captured[1:],
            [{"role": "assistant", "content": "旧消息四"}, {"role": "user", "content": "next"}],
        )
        self.assertEqual(events[-1]["data"]["messages"], 6)
