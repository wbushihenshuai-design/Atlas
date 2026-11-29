from __future__ import annotations

import sqlite3
import tempfile
import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import numpy as np

from services.memory.errors import (
    Forbidden,
    IdempotencyConflict,
    MemoryNotFound,
    ProfileConflict,
    RevisionConflict,
    StorageFailure,
    ValidationFailed,
)
from services.memory.models import MemoryFilters, MemoryQuery
from tests.modules.memory.support import (
    OTHER_OWNER,
    OTHER_WORKSPACE,
    OWNER,
    RUN,
    SESSION,
    WORKSPACE,
    context,
    create,
    service,
)


class MemoryLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.memory = service()

    def test_record_shape_provenance_and_idempotency(self):
        record = create(self.memory, idempotency_key="request-key-0001")
        self.assertEqual(record.workspace_id, WORKSPACE)
        self.assertEqual(record.owner_principal_id, OWNER)
        self.assertEqual(record.source_run_id, RUN)
        self.assertEqual(record.session_id, SESSION)
        self.assertEqual(record.revision, 1)
        self.assertEqual(len(record.embedding.content_sha256), 64)
        self.assertEqual(
            set(record.to_dict()),
            {
                "memory_id", "workspace_id", "owner_principal_id", "session_id", "source_run_id",
                "kind", "text", "visibility", "revision", "embedding", "created_at", "updated_at", "expires_at",
            },
        )
        replay = create(self.memory, idempotency_key="request-key-0001")
        self.assertEqual(replay.memory_id, record.memory_id)
        with self.assertRaises(IdempotencyConflict):
            create(self.memory, text="不同正文", idempotency_key="request-key-0001")

    def test_update_revisions_hashes_and_invalidates_old_vectors(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "memory.db")
            memory = service(database=database)
            record = create(memory, text="用户最喜欢的饮料是乌龙茶")
            updated = memory.update_memory(
                context(), record.memory_id, expected_revision=1, text="用户最喜欢的运动是攀岩"
            )
            self.assertEqual(updated.revision, 2)
            self.assertNotEqual(updated.embedding.content_sha256, record.embedding.content_sha256)
            with self.assertRaises(RevisionConflict):
                memory.update_memory(context(), record.memory_id, expected_revision=1, text="陈旧写入")
            old_query = MemoryQuery(WORKSPACE, "饮料是乌龙茶", mode="keyword")
            self.assertEqual(memory.search(context(), old_query).hits, ())
            new_query = MemoryQuery(WORKSPACE, "运动是攀岩", mode="hybrid")
            self.assertEqual([hit.memory_id for hit in memory.search(context(), new_query).hits], [record.memory_id])
            connection = sqlite3.connect(database)
            old_vectors = connection.execute(
                "SELECT COUNT(*) FROM memory_embeddings WHERE content_sha256 = ?",
                (record.embedding.content_sha256,),
            ).fetchone()[0]
            new_vectors = connection.execute(
                "SELECT COUNT(*) FROM memory_embeddings WHERE memory_id = ? AND revision = 2 AND content_sha256 = ?",
                (record.memory_id, updated.embedding.content_sha256),
            ).fetchone()[0]
            connection.close()
            self.assertEqual(old_vectors, 0)
            self.assertEqual(new_vectors, 1)
            memory.repository.close()

    def test_delete_and_forget_purge_fts_and_every_vector_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "memory.db")
            memory = service(database=database)
            deleted = create(memory, text="需要删除的一条记忆")
            forgotten = create(memory, text="需要遗忘的一条记忆")
            other_profile = replace(memory.adapter.profile, profile_id="emb_other_test")
            memory.repository.register_profile(other_profile)
            vector = memory.adapter.embed([forgotten.text])[0]
            memory.repository.vector_index.upsert(
                workspace_id=WORKSPACE, profile_id=other_profile.profile_id,
                memory_id=forgotten.memory_id, revision=1,
                content_sha256=forgotten.embedding.content_sha256, vector=vector,
            )
            memory.delete_memory(context(), deleted.memory_id, expected_revision=1)
            memory.forget_memory(context(), forgotten.memory_id)
            connection = sqlite3.connect(database)
            for memory_id in (deleted.memory_id, forgotten.memory_id):
                self.assertEqual(connection.execute(
                    "SELECT COUNT(*) FROM memory_records WHERE memory_id = ?", (memory_id,)
                ).fetchone()[0], 0)
                self.assertEqual(connection.execute(
                    "SELECT COUNT(*) FROM memory_embeddings WHERE memory_id = ?", (memory_id,)
                ).fetchone()[0], 0)
                self.assertEqual(connection.execute(
                    "SELECT COUNT(*) FROM memory_fts WHERE memory_id = ?", (memory_id,)
                ).fetchone()[0], 0)
            connection.close()
            with self.assertRaises(MemoryNotFound):
                memory.get_memory(context(), forgotten.memory_id)
            memory.repository.close()

    def test_expiry_kind_and_session_filters(self):
        create(self.memory, text="已经过期的合成事实", expires_at="2000-01-01T00:00:00Z")
        included = create(self.memory, text="当前会话中的有效事实", kind="fact")
        other_kind = create(self.memory, text="当前会话中的有效偏好", kind="preference")
        other_session = create(
            self.memory, text="其他会话中的有效事实", session_id="ses_00000000-0000-4000-8000-000000000099"
        )
        query = MemoryQuery(
            WORKSPACE, "有效事实", filters=MemoryFilters(kinds=frozenset(("fact",)), session_id=SESSION)
        )
        hits = self.memory.search(context(), query).hits
        self.assertEqual([hit.memory_id for hit in hits], [included.memory_id])
        self.assertNotIn(other_kind.memory_id, [hit.memory_id for hit in hits])
        self.assertNotIn(other_session.memory_id, [hit.memory_id for hit in hits])
        with self.assertRaises(ValueError):
            MemoryFilters(include_expired=True)  # type: ignore[arg-type]


class MemoryAclAndSearchTests(unittest.TestCase):
    def setUp(self):
        self.memory = service()

    def test_principal_visibility_workspace_scope_and_tenant_isolation(self):
        private = create(self.memory, text="仅所有者可读的私有记忆")
        shared = create(self.memory, text="工作区成员可读的共享记忆", visibility="workspace")
        other_workspace = create(
            self.memory,
            context(OTHER_WORKSPACE),
            workspace_id=OTHER_WORKSPACE,
            text="另一个工作区的记忆",
        )
        other = context(owner=OTHER_OWNER, scopes=("memory:read",))
        self.assertEqual(self.memory.get_memory(other, shared.memory_id).memory_id, shared.memory_id)
        with self.assertRaises(MemoryNotFound):
            self.memory.get_memory(other, private.memory_id)
        with self.assertRaises(MemoryNotFound):
            self.memory.get_memory(context(OTHER_WORKSPACE), private.memory_id)
        query = MemoryQuery(WORKSPACE, "工作区成员可读", mode="keyword")
        self.assertEqual([hit.memory_id for hit in self.memory.search(other, query).hits], [shared.memory_id])
        other_hits = self.memory.search(context(OTHER_WORKSPACE), MemoryQuery(OTHER_WORKSPACE, "另一个工作区")).hits
        self.assertEqual([hit.memory_id for hit in other_hits], [other_workspace.memory_id])
        with self.assertRaises(Forbidden):
            self.memory.search(context(scopes=()), MemoryQuery(WORKSPACE, "共享"))
        with self.assertRaises(Forbidden):
            self.memory.search(context(), MemoryQuery(OTHER_WORKSPACE, "另一个工作区"))

    def test_no_hit_and_storage_failure_never_return_latest_records(self):
        create(self.memory, text="第一条完全不同的记忆")
        create(self.memory, text="第二条完全不同的记忆")
        query = MemoryQuery(WORKSPACE, "火星基地土豆栽培", mode="hybrid")
        self.assertEqual(self.memory.search(context(), query).hits, ())
        self.memory.repository._connection.execute("DROP TABLE memory_fts")
        with self.assertRaises(StorageFailure):
            self.memory.search(context(), MemoryQuery(WORKSPACE, "完全不同", mode="keyword"))

    def test_unknown_profile_does_not_fall_back(self):
        create(self.memory)
        query = MemoryQuery(WORKSPACE, "简洁回答", embedding_profile_id="emb_unregistered")
        with self.assertRaises(ValidationFailed):
            self.memory.search(context(), query)

    def test_registered_profile_without_loaded_adapter_is_refused(self):
        # G0 #9: no online mixed-version computation. A second registered
        # profile may exist (expand), but searching it without its adapter
        # must fail structurally, never silently reuse the loaded profile.
        create(self.memory)
        other_profile = replace(self.memory.adapter.profile, profile_id="emb_other_registered", dimensions=64)
        self.memory.repository.register_profile(other_profile)
        query = MemoryQuery(WORKSPACE, "简洁回答", embedding_profile_id="emb_other_registered")
        with self.assertRaises(ValidationFailed):
            self.memory.search(context(), query)

    def test_vectors_never_mix_across_profiles_and_dimensions_are_guarded(self):
        record = create(self.memory, text="跨 profile 隔离的合成记忆")
        other_profile = replace(self.memory.adapter.profile, profile_id="emb_isolation_test")
        self.memory.repository.register_profile(other_profile)
        foreign_vector = np.ones(self.memory.adapter.profile.dimensions, dtype=np.float32)
        self.memory.repository.vector_index.upsert(
            workspace_id=WORKSPACE, profile_id=other_profile.profile_id,
            memory_id=record.memory_id, revision=1,
            content_sha256=record.embedding.content_sha256, vector=foreign_vector,
        )
        query_vector = self.memory.adapter.embed(["跨 profile 隔离"])[0]
        home = self.memory.repository.vector_index.search(
            workspace_id=WORKSPACE, profile_id=self.memory.adapter.profile.profile_id,
            query_vector=query_vector, candidate_ids=frozenset((record.memory_id,)), limit=5,
        )
        foreign = self.memory.repository.vector_index.search(
            workspace_id=WORKSPACE, profile_id=other_profile.profile_id,
            query_vector=query_vector, candidate_ids=frozenset((record.memory_id,)), limit=5,
        )
        self.assertEqual(len(home), 1)
        self.assertEqual(len(foreign), 1)
        self.assertNotAlmostEqual(home[0][1], foreign[0][1], places=6)
        wrong_dimension = np.ones(self.memory.adapter.profile.dimensions + 1, dtype=np.float32)
        with self.assertRaises(StorageFailure):
            self.memory.repository.vector_index.search(
                workspace_id=WORKSPACE, profile_id=self.memory.adapter.profile.profile_id,
                query_vector=wrong_dimension, candidate_ids=frozenset((record.memory_id,)), limit=5,
            )

    def test_blob_numpy_exact_cosine_matches_manual_dot(self):
        record = create(self.memory, text="用户喜欢简洁回答")
        query_vector = self.memory.adapter.embed(["简洁回答风格"])[0]
        expected_vector = self.memory.adapter.embed([record.text])[0]
        expected = float(np.dot(query_vector, expected_vector) / (
            np.linalg.norm(query_vector) * np.linalg.norm(expected_vector)
        ))
        matches = self.memory.repository.vector_index.search(
            workspace_id=WORKSPACE, profile_id=self.memory.adapter.profile.profile_id,
            query_vector=query_vector, candidate_ids=frozenset((record.memory_id,)), limit=1,
        )
        self.assertAlmostEqual(matches[0][1], expected, places=6)

    def test_profile_is_immutable_and_definition_conflict_is_rejected(self):
        profile = self.memory.adapter.profile
        with self.assertRaises(FrozenInstanceError):
            profile.dimensions = 3  # type: ignore[misc]
        with self.assertRaises(ProfileConflict):
            self.memory.repository.register_profile(replace(profile, dimensions=profile.dimensions + 1))


class CandidateAndReflectionTests(unittest.TestCase):
    def setUp(self):
        self.memory = service()

    def test_candidates_are_corrected_reviewed_and_explicitly_promoted(self):
        candidate = self.memory.propose_candidate(
            context(), workspace_id=WORKSPACE, kind="preference", text="自动提取：用户可能喜欢茶"
        )
        query = MemoryQuery(WORKSPACE, "用户可能喜欢茶", mode="keyword")
        self.assertEqual(self.memory.search(context(), query).hits, ())
        corrected = self.memory.correct_candidate(
            context(), candidate.candidate_id, text="用户明确说喜欢乌龙茶", expected_revision=1
        )
        self.assertEqual(corrected.revision, 2)
        promoted = self.memory.approve_candidate(
            context(), candidate.candidate_id, expected_revision=2, visibility="principal"
        )
        self.assertEqual(promoted.source_run_id, RUN)
        self.assertEqual(promoted.text, "用户明确说喜欢乌龙茶")
        hits = self.memory.search(context(), MemoryQuery(WORKSPACE, "用户明确说喜欢乌龙茶")).hits
        self.assertEqual([hit.memory_id for hit in hits], [promoted.memory_id])
        self.assertEqual(self.memory.list_candidates(context(), WORKSPACE), [])

    def test_reflection_only_creates_candidates_and_reject_or_forget(self):
        candidates = self.memory.reflect(
            context(), ["用户今天完成了项目复盘", "用户提到周五不安排会议"],
            workspace_id=WORKSPACE, session_id=SESSION,
        )
        self.assertEqual(len(candidates), 2)
        self.assertTrue(all(item.status == "proposed" for item in candidates))
        self.assertEqual(self.memory.repository.list_records(WORKSPACE), [])
        self.memory.reject_candidate(context(), candidates[0].candidate_id, expected_revision=1)
        self.memory.forget_candidate(context(), candidates[1].candidate_id)
        self.assertEqual(self.memory.list_candidates(context(), WORKSPACE), [])
        self.assertEqual(self.memory.search(context(), MemoryQuery(WORKSPACE, "项目复盘")).hits, ())

    def test_candidate_owner_acl(self):
        candidate = self.memory.propose_candidate(
            context(), workspace_id=WORKSPACE, kind="fact", text="仅供所有者审核的候选"
        )
        other = context(owner=OTHER_OWNER)
        self.assertEqual(self.memory.list_candidates(other, WORKSPACE), [])
        with self.assertRaises(MemoryNotFound):
            self.memory.correct_candidate(other, candidate.candidate_id, text="越权修改", expected_revision=1)

    def test_reviewed_candidates_reject_stale_and_repeat_transitions(self):
        candidate = self.memory.propose_candidate(
            context(), workspace_id=WORKSPACE, kind="fact", text="只能审核一次的候选"
        )
        self.memory.approve_candidate(context(), candidate.candidate_id, expected_revision=1)
        with self.assertRaises(RevisionConflict):
            self.memory.approve_candidate(context(), candidate.candidate_id, expected_revision=2)
        with self.assertRaises(RevisionConflict):
            self.memory.correct_candidate(
                context(), candidate.candidate_id, text="promoted 后不可再改", expected_revision=2
            )
        with self.assertRaises(RevisionConflict):
            self.memory.reject_candidate(context(), candidate.candidate_id, expected_revision=2)
        rejected = self.memory.propose_candidate(
            context(), workspace_id=WORKSPACE, kind="fact", text="被拒绝的候选"
        )
        self.memory.reject_candidate(context(), rejected.candidate_id, expected_revision=1)
        with self.assertRaises(RevisionConflict):
            self.memory.correct_candidate(
                context(), rejected.candidate_id, text="拒绝后不可再改", expected_revision=2
            )
        with self.assertRaises(RevisionConflict):
            self.memory.reject_candidate(context(), rejected.candidate_id, expected_revision=1)
        self.assertEqual(self.memory.list_candidates(context(), WORKSPACE), [])
        history = self.memory.repository.list_candidates(WORKSPACE, include_history=True)
        self.assertEqual({item.status for item in history}, {"promoted", "rejected"})


if __name__ == "__main__":
    unittest.main()
