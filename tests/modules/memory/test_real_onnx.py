"""Real BGE-M3 ONNX wiring tests — skipped unless artifacts are provided.

Resolution order (all optional, nothing is downloaded):
1. ATLAS_BGE_M3_MODEL + ATLAS_BGE_M3_TOKENIZER (explicit file paths), or
2. ATLAS_EMBEDDING_MODEL_DIR pointing at the bge-m3-int8 directory
   (onnx/model_int8.onnx + tokenizer.json; the deployment layout).

These tests assert WIRING only: shape, determinism, L2 normalization,
immutable profile identity, dimension consistency and a save->search
roundtrip. They make no claim about real semantic retrieval quality;
the golden quality fixture runs on the deterministic fake adapter.
"""
from __future__ import annotations

import os
import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import numpy as np

from services.memory.embeddings import OnnxBgeM3EmbeddingAdapter
from services.memory.errors import ProfileConflict
from services.memory.models import MemoryQuery
from services.memory.repository import SQLiteMemoryRepository
from services.memory.service import MemoryService
from tests.modules.memory.support import OTHER_WORKSPACE, WORKSPACE, context

MODEL = os.environ.get("ATLAS_BGE_M3_MODEL")
TOKENIZER = os.environ.get("ATLAS_BGE_M3_TOKENIZER")
MODEL_DIR = os.environ.get("ATLAS_EMBEDDING_MODEL_DIR")
if MODEL_DIR and not (MODEL and TOKENIZER):
    directory = Path(MODEL_DIR)
    candidate_model = directory / "onnx" / "model_int8.onnx"
    candidate_tokenizer = directory / "tokenizer.json"
    if candidate_model.is_file() and candidate_tokenizer.is_file():
        MODEL, TOKENIZER = str(candidate_model), str(candidate_tokenizer)


@unittest.skipUnless(MODEL and TOKENIZER, "real BGE-M3 ONNX artifacts were not provided; not measured")
class RealOnnxBgeM3Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.adapter = OnnxBgeM3EmbeddingAdapter(MODEL, TOKENIZER)

    @classmethod
    def tearDownClass(cls):
        # Release the 568MB session and its native thread pool before later
        # TestClient tests and interpreter exit; lingering ORT pools under
        # concurrent machine load were associated with a flaky exit stall.
        import gc

        cls.adapter = None
        gc.collect()

    def test_real_artifacts_are_deterministic_and_normalized(self):
        texts = ["用户喜欢简洁的回答", "用户喜欢简洁的回答", "火星基地土豆栽培"]
        vectors = self.adapter.embed(texts)
        self.assertEqual(vectors.shape, (3, 1024))
        self.assertTrue(np.isfinite(vectors).all())
        np.testing.assert_allclose(vectors[0], vectors[1], rtol=1e-5, atol=1e-6)
        np.testing.assert_allclose(np.linalg.norm(vectors, axis=1), np.ones(3), rtol=1e-4, atol=1e-5)
        self.assertEqual(self.adapter.profile.model, "bge-m3")
        self.assertEqual(len(self.adapter.profile.model_revision), 64)
        self.assertEqual(len(self.adapter.profile.tokenizer_revision), 64)

    def test_profile_is_immutable_and_dimensions_consistent(self):
        with self.assertRaises(FrozenInstanceError):
            self.adapter.profile.dimensions = 3  # type: ignore[misc]
        repository = SQLiteMemoryRepository()
        try:
            repository.register_profile(self.adapter.profile)
            with self.assertRaises(ProfileConflict):
                repository.register_profile(replace(self.adapter.profile, dimensions=512))
            self.assertEqual(
                self.adapter.embed(["维度一致性检查"]).shape, (1, self.adapter.profile.dimensions),
            )
            empty = self.adapter.embed([])
            self.assertEqual(empty.shape, (0, self.adapter.profile.dimensions))
        finally:
            repository.close()

    def test_service_roundtrip_with_real_adapter(self):
        # Wiring only: identical text must retrieve its own record through
        # save -> index -> ACL -> cosine -> gate, under the real immutable
        # profile. This is not a semantic-quality measurement.
        memory = MemoryService(SQLiteMemoryRepository(), self.adapter)
        try:
            text = "用户喜欢手冲咖啡，尤其偏好浅烘焙。"
            record = memory.create_memory(
                context(), workspace_id=WORKSPACE,
                owner_principal_id=context().principal.principal_id,
                kind="preference", text=text, visibility="principal",
            )
            result = memory.search(context(), MemoryQuery(WORKSPACE, text, mode="semantic", limit=3))
            self.assertIn(record.memory_id, [hit.memory_id for hit in result.hits])
            self.assertEqual(result.embedding_profile_id, self.adapter.profile.profile_id)
            isolated = memory.search(
                context(OTHER_WORKSPACE), MemoryQuery(OTHER_WORKSPACE, text, mode="semantic"),
            )
            self.assertEqual(isolated.hits, ())
        finally:
            memory.repository.close()

    def test_from_model_dir_resolves_deployment_layout(self):
        if not MODEL_DIR:
            self.skipTest("ATLAS_EMBEDDING_MODEL_DIR not set")
        adapter = OnnxBgeM3EmbeddingAdapter.from_model_dir(MODEL_DIR)
        self.assertEqual(adapter.profile, self.adapter.profile)


if __name__ == "__main__":
    unittest.main()