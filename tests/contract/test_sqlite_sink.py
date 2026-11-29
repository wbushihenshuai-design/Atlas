import asyncio
import tempfile
import unittest
from pathlib import Path

from services.run.registry import RunState
from services.run.sink_sqlite import SQLiteRunSink
from store import Store


class SQLiteSinkAndStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "test.db")
        self.store.init()
        self.sid = self.store.ensure_session()

    def tearDown(self):
        self.tmp.cleanup()

    def test_reasoning_is_separate_from_legacy_projection(self):
        sink = SQLiteRunSink(self.store, self.sid)
        asyncio.run(sink.assistant_message("run_1", "answer", reasoning="private-reasoning"))
        asyncio.run(sink.tool_message("run_1", "list_dir", "a.md", tool_call_id="call_1"))
        asyncio.run(sink.finish_run("run_1", RunState.SUCCEEDED))

        legacy = self.store.messages(self.sid)
        self.assertNotIn("reasoning_content", legacy[0])
        full = self.store.messages_full(self.sid)
        self.assertEqual(full[0]["content"], "answer")
        self.assertEqual(full[0]["reasoning_content"], "private-reasoning")
        self.assertEqual(full[1]["name"], "list_dir")

    def test_related_recall_does_not_fall_back_to_unrelated_latest(self):
        self.store.add_memory("发布窗口固定在周五", kind="fact")
        self.store.add_memory("主人喜欢简洁回答", kind="preference")
        hits = self.store.recall("哪天发版")
        # Depending on the FTS tokenizer, the paraphrase may not match, but an
        # unrelated newest memory must never be returned as a fallback.
        self.assertNotIn("主人喜欢简洁回答", hits)
        self.assertEqual(self.store.recall("完全无关的查询xyz"), [])
        self.assertIsNone(self.store.last_recall_error)

    def test_empty_query_means_recent_not_fake_recall(self):
        self.store.add_memory("first")
        self.store.add_memory("second")
        self.assertEqual(self.store.recall(""), ["second", "first"])

    def test_old_message_table_is_migrated(self):
        # Re-init is idempotent and must not erase existing content.
        self.store.add_message(self.sid, "user", "hello")
        self.store.init()
        self.assertEqual(self.store.count_messages(self.sid), 1)
        self.assertIn("reasoning_content", self.store.messages_full(self.sid)[0])


if __name__ == "__main__":
    unittest.main()
