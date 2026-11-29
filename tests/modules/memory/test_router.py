from __future__ import annotations

import unittest

from fastapi.testclient import TestClient

from services.memory.personality import SYSTEM_SAFETY, PersonalityService, SQLitePersonalityRepository
from services.memory.router import create_memory_app
from tests.modules.memory.support import (
    OTHER_WORKSPACE,
    OWNER,
    RUN,
    SESSION,
    WORKSPACE,
    service,
)


class MemoryRouterTests(unittest.TestCase):
    def setUp(self):
        self.memory = service()
        self.app = create_memory_app(
            self.memory, PersonalityService(SQLitePersonalityRepository())
        )
        self.client = TestClient(self.app)
        self.headers = {
            "x-workspace-id": WORKSPACE,
            "x-principal-id": OWNER,
            "x-principal-kind": "user",
            "x-scopes": "memory:read,memory:write",
            "x-run-id": RUN,
            "x-request-id": "req_00000000-0000-4000-8000-000000000001",
        }

    def body(self, text="用户喜欢简洁的回答"):
        return {
            "workspace_id": WORKSPACE,
            "owner_principal_id": OWNER,
            "kind": "preference",
            "text": text,
            "visibility": "principal",
            "session_id": SESSION,
            "source_run_id": RUN,
            "expires_at": None,
        }

    def test_health_profile_and_structured_no_hit(self):
        self.assertEqual(self.client.get("/health/ready").status_code, 200)
        response = self.client.get("/internal/v1/embedding-profiles", params={"workspace_id": WORKSPACE}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        profile = response.json()["profiles"][0]
        self.assertEqual(profile["index_backend"], "sqlite_blob_numpy_exact")
        self.assertEqual(profile["migration"], {"total": 0, "ready": 0, "pending": 0})
        created = self.client.post("/internal/v1/memories", json=self.body(), headers=self.headers)
        self.assertEqual(created.status_code, 201)
        missed = self.client.post("/internal/v1/memories:search", json={
            "workspace_id": WORKSPACE, "query": "火星基地土豆栽培", "mode": "keyword", "limit": 5,
            "filters": {"kinds": [], "session_id": None, "include_expired": False},
        }, headers=self.headers)
        self.assertEqual(missed.status_code, 200)
        self.assertEqual(missed.json()["hits"], [])

    def test_http_lifecycle_idempotency_revision_and_cross_workspace_hidden(self):
        headers = self.headers | {"Idempotency-Key": "router-key-0001"}
        created = self.client.post("/internal/v1/memories", json=self.body(), headers=headers)
        replay = self.client.post("/internal/v1/memories", json=self.body(), headers=headers)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(replay.json()["memory_id"], created.json()["memory_id"])
        memory_id = created.json()["memory_id"]
        missing_revision = self.client.patch(
            f"/internal/v1/memories/{memory_id}", json={"text": "新的正文"}, headers=self.headers,
        )
        self.assertEqual(missing_revision.status_code, 400)
        self.assertEqual(missing_revision.json()["error"]["code"], "VALIDATION_FAILED")
        updated = self.client.patch(
            f"/internal/v1/memories/{memory_id}", json={"text": "用户现在偏好攀岩"},
            headers=self.headers | {"If-Match": '"1"'},
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["revision"], 2)
        denied = self.client.get(
            f"/internal/v1/memories/{memory_id}", headers=self.headers | {"x-workspace-id": OTHER_WORKSPACE},
        )
        self.assertEqual(denied.status_code, 404)
        deleted = self.client.delete(
            f"/internal/v1/memories/{memory_id}", headers=self.headers | {"If-Match": "2"},
        )
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(deleted.content, b"")

    def test_candidate_review_and_personality_routes(self):
        candidate = self.client.post("/internal/v1/memory-candidates", json={
            "workspace_id": WORKSPACE, "kind": "fact", "text": "自动候选事实",
            "session_id": SESSION, "source_run_id": RUN,
        }, headers=self.headers)
        self.assertEqual(candidate.status_code, 201)
        candidate_id = candidate.json()["candidate_id"]
        promoted = self.client.post(
            f"/internal/v1/memory-candidates/{candidate_id}:approve",
            json={"visibility": "principal"}, headers=self.headers | {"If-Match": "1"},
        )
        self.assertEqual(promoted.status_code, 201)
        personality = self.client.post("/internal/v1/personality-documents", json={
            "workspace_id": WORKSPACE, "scope": "workspace", "content": "回答保持$tone",
            "variables": {"tone": "简洁"}, "session_id": None,
        }, headers=self.headers)
        self.assertEqual(personality.status_code, 201)
        effective = self.client.get(
            "/internal/v1/personality-documents/effective",
            params={"workspace_id": WORKSPACE, "session_id": SESSION}, headers=self.headers,
        )
        self.assertEqual(effective.status_code, 200)
        messages = effective.json()["messages"]
        self.assertEqual(messages[0]["content"], SYSTEM_SAFETY)
        self.assertIn("回答保持简洁", messages[1]["content"])


class EmotionAndInternalCallRouterTests(unittest.TestCase):
    def setUp(self):
        self.memory = service()
        self.app = create_memory_app(
            self.memory, PersonalityService(SQLitePersonalityRepository())
        )
        self.client = TestClient(self.app)
        self.headers = {
            "x-workspace-id": WORKSPACE,
            "x-principal-id": OWNER,
            "x-principal-kind": "user",
            "x-scopes": "memory:read,memory:write",
            "x-run-id": RUN,
            "x-request-id": "req_00000000-0000-4000-8000-000000000002",
        }

    def test_genome_route_is_not_swallowed_by_document_id(self):
        empty = self.client.get(
            "/internal/v1/personality-documents/genome",
            params={"workspace_id": WORKSPACE}, headers=self.headers,
        )
        self.assertEqual(empty.status_code, 200)
        self.assertIsNone(empty.json()["genome"])
        self.assertTrue(empty.json()["placeholder"])
        created = self.client.post("/internal/v1/personality-documents", json={
            "workspace_id": WORKSPACE, "scope": "workspace", "content": "基因组占位内容",
            "variables": {}, "session_id": None,
        }, headers=self.headers)
        self.assertEqual(created.status_code, 201)
        fetched = self.client.get(
            "/internal/v1/personality-documents/genome",
            params={"workspace_id": WORKSPACE}, headers=self.headers,
        )
        self.assertEqual(fetched.json()["genome"]["content"], "基因组占位内容")
        self.assertEqual(fetched.json()["genome"]["scope"], "workspace")

    def test_emotion_state_routes_validate_and_isolate(self):
        initial = self.client.get(
            "/internal/v1/emotion-state", params={"workspace_id": WORKSPACE}, headers=self.headers,
        )
        self.assertEqual(initial.status_code, 200)
        self.assertEqual(initial.json()["values"]["dopamine"], 0.5)
        self.assertIsNone(initial.json()["changed_at"])
        updated = self.client.post("/internal/v1/emotion-state", json={
            "workspace_id": WORKSPACE, "name": "多巴胺", "value": 0.8,
        }, headers=self.headers)
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["values"]["dopamine"], 0.8)
        bad_range = self.client.post("/internal/v1/emotion-state", json={
            "workspace_id": WORKSPACE, "name": "多巴胺", "value": 1.5,
        }, headers=self.headers)
        self.assertEqual(bad_range.status_code, 400)
        bad_name = self.client.post("/internal/v1/emotion-state", json={
            "workspace_id": WORKSPACE, "name": "甲状腺素", "value": 0.5,
        }, headers=self.headers)
        self.assertEqual(bad_name.status_code, 400)
        self.assertEqual(bad_name.json()["error"]["code"], "VALIDATION_FAILED")
        readonly = self.client.post("/internal/v1/emotion-state", json={
            "workspace_id": WORKSPACE, "name": "多巴胺", "value": 0.1,
        }, headers=self.headers | {"x-scopes": "memory:read"})
        self.assertEqual(readonly.status_code, 403)
        other = self.client.get(
            "/internal/v1/emotion-state", params={"workspace_id": WORKSPACE},
            headers=self.headers | {"x-principal-id": "usr_00000000-0000-4000-8000-000000000002"},
        )
        self.assertEqual(other.json()["values"]["dopamine"], 0.5)

    def test_internal_calls_route_reports_per_call_results(self):
        created = self.client.post("/internal/v1/memories", json={
            "workspace_id": WORKSPACE, "owner_principal_id": OWNER, "kind": "fact",
            "text": "可通过 INTERNAL_CALL 加载的记忆", "visibility": "principal",
            "session_id": SESSION, "source_run_id": RUN, "expires_at": None,
        }, headers=self.headers)
        memory_id = created.json()["memory_id"]
        response = self.client.post("/internal/v1/internal-calls", json={
            "workspace_id": WORKSPACE,
            "text": (
                "<INTERNAL_CALL>save_memory:自动候选摘要</INTERNAL_CALL>"
                f"<INTERNAL_CALL>load_memory:{memory_id}</INTERNAL_CALL>"
                "<INTERNAL_CALL>emotion:血清素:0.3</INTERNAL_CALL>"
                "<INTERNAL_CALL>reflection_done</INTERNAL_CALL>"
            ),
            "session_id": SESSION,
        }, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        results = response.json()["results"]
        self.assertEqual(len(results), 4)
        self.assertTrue(results[0]["ok"])
        self.assertEqual(results[0]["status"], "proposed")
        self.assertTrue(results[1]["ok"])
        self.assertEqual(results[1]["memory"]["memory_id"], memory_id)
        self.assertTrue(results[2]["ok"])
        self.assertFalse(results[3]["ok"])  # reflection subsystem is deferred
        self.assertEqual(self.memory.repository.list_records(WORKSPACE)[0].memory_id, memory_id)
        candidates = self.client.get(
            "/internal/v1/memory-candidates", params={"workspace_id": WORKSPACE}, headers=self.headers,
        )
        self.assertEqual([item["text"] for item in candidates.json()["candidates"]], ["自动候选摘要"])
        cross = self.client.post("/internal/v1/internal-calls", json={
            "workspace_id": OTHER_WORKSPACE, "text": "<INTERNAL_CALL>save_memory:跨区候选</INTERNAL_CALL>",
            "session_id": None,
        }, headers=self.headers | {"x-workspace-id": OTHER_WORKSPACE})
        self.assertEqual(cross.status_code, 200)
        self.assertTrue(cross.json()["results"][0]["ok"])
        home = self.client.get(
            "/internal/v1/memory-candidates", params={"workspace_id": WORKSPACE}, headers=self.headers,
        )
        self.assertEqual([item["text"] for item in home.json()["candidates"]], ["自动候选摘要"])
        away = self.client.get(
            "/internal/v1/memory-candidates", params={"workspace_id": OTHER_WORKSPACE},
            headers=self.headers | {"x-workspace-id": OTHER_WORKSPACE},
        )
        self.assertEqual([item["text"] for item in away.json()["candidates"]], ["跨区候选"])


if __name__ == "__main__":
    unittest.main()
