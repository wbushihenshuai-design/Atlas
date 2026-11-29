from __future__ import annotations

import json
import unittest
from pathlib import Path

from services.memory.models import MemoryQuery
from tests.modules.memory.support import WORKSPACE, context, service

FIXTURE = Path(__file__).with_name("golden_memories.json")


class ChineseGoldenRetrievalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        cls.data = data
        cls.memory = service(synonyms=data["synonyms"])
        cls.ids = {}
        for item in data["memories"]:
            record = cls.memory.create_memory(
                context(), workspace_id=WORKSPACE, owner_principal_id=context().principal.principal_id,
                kind=item["kind"], text=item["text"], visibility="principal",
            )
            cls.ids[item["key"]] = record.memory_id

    def test_fixture_has_twenty_synthetic_chinese_memories(self):
        self.assertEqual(len(self.data["memories"]), 20)
        self.assertEqual(len(set(item["text"] for item in self.data["memories"])), 20)

    def test_paraphrase_queries_reach_top3_with_semantic_and_weighted_hybrid(self):
        for case in self.data["queries"]:
            for mode in ("semantic", "hybrid"):
                with self.subTest(query=case["query"], mode=mode):
                    result = self.memory.search(context(), MemoryQuery(WORKSPACE, case["query"], mode=mode, limit=3))
                    self.assertIn(self.ids[case["expected"]], [hit.memory_id for hit in result.hits])
                    self.assertEqual(result.mode, mode)
                    self.assertEqual(result.embedding_profile_id, self.memory.adapter.profile.profile_id)

    def test_unrelated_queries_are_negative_in_semantic_and_hybrid(self):
        for text in self.data["negative_queries"]:
            for mode in ("semantic", "hybrid"):
                with self.subTest(query=text, mode=mode):
                    result = self.memory.search(context(), MemoryQuery(WORKSPACE, text, mode=mode))
                    self.assertEqual(result.hits, ())

    def test_exact_chinese_keyword_query(self):
        result = self.memory.search(context(), MemoryQuery(WORKSPACE, "手冲咖啡", mode="keyword", limit=3))
        self.assertIn(self.ids["m02"], [hit.memory_id for hit in result.hits])
        self.assertIsNone(result.embedding_profile_id)


if __name__ == "__main__":
    unittest.main()
