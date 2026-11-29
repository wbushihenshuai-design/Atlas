"""P03: semantic-threshold calibration harness. Fake adapter; no real model."""
from __future__ import annotations

import unittest

from services.memory.calibrate import calibrate_threshold, cosine_scores
from services.memory.embeddings import FakeEmbeddingAdapter


class CalibrateTests(unittest.TestCase):
    def setUp(self):
        self.adapter = FakeEmbeddingAdapter(synonyms={"简洁": ["简洁", "简短", "简明"]})

    def test_cosine_scores_self_high(self):
        scores = cosine_scores(self.adapter, "简洁", ["简洁", "完全无关的内容"])
        self.assertGreater(scores[0], scores[1])
        self.assertAlmostEqual(scores[0], 1.0, places=5)

    def test_separable_dataset_recommends_midpoint(self):
        dataset = [
            {"query": "简洁", "relevant": ["简短", "简明"], "irrelevant": ["天气不错", "股票行情"]},
            {"query": "简洁", "relevant": ["简洁"], "irrelevant": ["今天下雨"]},
        ]
        result = calibrate_threshold(self.adapter, dataset)
        self.assertTrue(result["separated"])
        self.assertGreater(result["recommended_threshold"], result["max_irrelevant"])
        self.assertLessEqual(result["recommended_threshold"], result["min_relevant"])
        self.assertEqual(result["profile_id"], self.adapter.profile.profile_id)
        self.assertEqual(result["n_relevant"], 3)
        self.assertEqual(result["n_irrelevant"], 3)

    def test_empty_classes_rejected(self):
        with self.assertRaises(ValueError):
            calibrate_threshold(self.adapter, [{"query": "简洁", "relevant": ["简短"], "irrelevant": []}])

    def test_overlap_conservative(self):
        # Identical relevant/irrelevant text forces overlap (not separable).
        dataset = [{"query": "简洁", "relevant": ["简洁"], "irrelevant": ["简洁"]}]
        result = calibrate_threshold(self.adapter, dataset)
        self.assertFalse(result["separated"])
        self.assertEqual(result["recommended_threshold"], result["max_irrelevant"])


if __name__ == "__main__":
    unittest.main()
