from __future__ import annotations

import unittest

import numpy as np

from services.memory.embeddings import FakeEmbeddingAdapter
from services.memory.migration_spec import CONTRACT_MIGRATION_STATUS, MIGRATION_SPECS


class MigrationAndEmbeddingTests(unittest.TestCase):
    def test_migration_specs_are_non_destructive_incremental_proposals(self):
        required = {
            "migration_id", "service", "schema_name", "from_version", "to_version", "phase",
            "requires_downtime", "destructive", "prechecks", "steps", "rollback", "owner",
        }
        self.assertEqual([spec["from_version"] for spec in MIGRATION_SPECS], [0, 1])
        for spec in MIGRATION_SPECS:
            self.assertEqual(required, set(spec))
            self.assertEqual(spec["to_version"], spec["from_version"] + 1)
            self.assertEqual(spec["service"], "memory")
            self.assertEqual(spec["schema_name"], "memory")
            self.assertFalse(spec["destructive"])
            self.assertFalse(spec["requires_downtime"])
            self.assertTrue(spec["prechecks"])
            self.assertTrue(spec["steps"])
        self.assertEqual(CONTRACT_MIGRATION_STATUS, "not_proposed")

    def test_fake_adapter_is_deterministic_and_config_is_part_of_profile(self):
        first = FakeEmbeddingAdapter(synonyms={"answer": ["回答", "回复"]})
        repeated = FakeEmbeddingAdapter(synonyms={"answer": ["回答", "回复"]})
        different = FakeEmbeddingAdapter(synonyms={"answer": ["回答", "答复"]})
        self.assertEqual(first.profile, repeated.profile)
        self.assertNotEqual(first.profile.profile_id, different.profile.profile_id)
        vectors = first.embed(["用户喜欢简洁回答", "用户喜欢简洁回答"])
        np.testing.assert_array_equal(vectors[0], vectors[1])
        self.assertEqual(vectors.shape, (2, first.profile.dimensions))
        np.testing.assert_allclose(np.linalg.norm(vectors, axis=1), np.ones(2), rtol=1e-5)


if __name__ == "__main__":
    unittest.main()
