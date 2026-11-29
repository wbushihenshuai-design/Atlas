"""Regression tests for the golden empty-recall root cause.

Root cause (2026-11-22, probe-verified): FakeEmbeddingAdapter hashed every
feature kind (word/char/bigram/trigram) into ONE shared signed 512-d space.
Cross-kind collisions inject noise up to +/-9 per pair -- the same magnitude
as the synonym word signal (+9). Example: query "宠物猫叫什么名字？" bigram:名字
(+2.0) collided with memory "用户的猫叫糯米…" trigram:用户的 (-3.0) => -6.0,
dragging the true match to cosine 0.0292, BELOW unrelated memories (0.0638).
MemoryService.semantic_min_score=0.2 then gated every weakened score to {},
so semantic AND hybrid returned [] (hybrid keyword leg is 0 for paraphrases).

These tests pin the fix at the adapter seam; test_golden_retrieval.py pins it
at the full service seam (save -> index -> ACL -> cosine -> gate -> fusion).
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

import numpy as np

from services.memory.embeddings import FakeEmbeddingAdapter

FIXTURE = Path(__file__).with_name("golden_memories.json")


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))


class FakeAdapterSignalWiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        cls.adapter = FakeEmbeddingAdapter(synonyms=cls.data["synonyms"])

    def test_synonym_match_outranks_unrelated_memory(self):
        # The exact m09 inversion from the bug report: the synonym-bearing
        # memory must score above a memory sharing nothing with the query.
        query = self.adapter.embed(["宠物猫叫什么名字？"])[0]
        match = self.adapter.embed(["用户的猫叫糯米，今年三岁。"])[0]
        unrelated = self.adapter.embed(["会议室投影仪的遥控器在抽屉里。"])[0]
        self.assertGreater(cosine(query, match), cosine(query, unrelated))
        self.assertGreater(cosine(query, match), 0.2)

    def test_every_golden_paraphrase_beats_every_unrelated_memory(self):
        memories = {item["key"]: item["text"] for item in self.data["memories"]}
        vectors = {key: self.adapter.embed([text])[0] for key, text in memories.items()}
        for case in self.data["queries"]:
            query = self.adapter.embed([case["query"]])[0]
            expected = cosine(query, vectors[case["expected"]])
            self.assertGreater(expected, 0.2, msg=case["query"])
            for negative in self.data["negative_queries"]:
                negative_vector = self.adapter.embed([negative])[0]
                for key, vector in vectors.items():
                    self.assertGreater(
                        expected, cosine(negative_vector, vector),
                        msg=f"{case['query']} vs negative {negative} on {key}",
                    )

    def test_feature_kinds_occupy_disjoint_index_subspaces(self):
        # A pure canonical word and pure Chinese n-grams must never share an
        # index: cross-kind collisions were the root cause of the signal loss.
        # The Chinese sample deliberately contains no synonym term.
        word_only = self.adapter.embed(["pet_cat"])[0]
        chinese_only = self.adapter.embed(["会议室投影仪遥控器抽屉"])[0]
        word_support = set(np.nonzero(word_only)[0].tolist())
        chinese_support = set(np.nonzero(chinese_only)[0].tolist())
        self.assertTrue(word_support)
        self.assertTrue(chinese_support)
        self.assertTrue(word_support.isdisjoint(chinese_support))

    def test_negative_queries_stay_near_zero(self):
        memories = [item["text"] for item in self.data["memories"]]
        vectors = self.adapter.embed(memories)
        for negative in self.data["negative_queries"]:
            query = self.adapter.embed([negative])[0]
            scores = [cosine(query, vector) for vector in vectors]
            self.assertLess(max(scores), 0.1, msg=negative)


if __name__ == "__main__":
    unittest.main()