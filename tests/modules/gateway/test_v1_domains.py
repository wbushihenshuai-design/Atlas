"""v1 domain routes: model catalog, tools, memory (+candidates), artifacts."""
from __future__ import annotations

import json
import unittest

from tests.modules.gateway.support import (
    APR,
    ART,
    CALL,
    CAND,
    MEM,
    OTHER_WORKSPACE,
    PRINCIPAL,
    REQ,
    RUN,
    WORKSPACE,
    call,
    fake_artifacts,
    fake_memory,
    fake_model,
    fake_tools,
    make_app,
    memory_create_body,
    memory_search_body,
    valid_tool_call,
)


class ModelCatalogTests(unittest.TestCase):
    def setUp(self):
        self.model = fake_model()
        self.app = make_app(model_url=self.model.url)

    def test_catalog_passthrough_and_alias(self):
        response = call(self.app, "GET", "/api/v1/models")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]["name"], "fake-chat")
        alias = call(self.app, "GET", "/internal/v1/models")
        self.assertEqual(alias.status_code, 200)
        self.assertEqual(alias.json(), response.json())
        self.assertEqual(len(self.model.requests_to("GET", "/internal/v1/models")), 2)

    def test_catalog_path_is_configurable_for_m1_model_service(self):
        app = make_app(model_url=self.model.url, model_catalog_path="/api/v1/models")
        response = call(app, "GET", "/api/v1/models")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"data": [{"id": "fake-chat"}]})

    def test_catalog_requires_scope(self):
        app = make_app(model_url=self.model.url, scopes=("memory:read",))
        response = call(app, "GET", "/api/v1/models")
        self.assertEqual(response.status_code, 403)


class ToolsRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tools = fake_tools()
        self.app = make_app(tools_url=self.tools.url)

    def test_registry_passthrough_and_alias(self):
        response = call(self.app, "GET", "/api/v1/tools")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]["name"], "read_file")
        self.assertIn("permissions", response.json()[0])
        alias = call(self.app, "GET", "/internal/v1/tools")
        self.assertEqual(alias.json(), response.json())

    def test_registry_query_forwarded(self):
        call(self.app, "GET", "/api/v1/tools", params={"name": "read_file", "version": "1.0.0"})
        recorded = self.tools.requests_to("GET", "/internal/v1/tools")[0]
        self.assertEqual(recorded["query"], {"name": ["read_file"], "version": ["1.0.0"]})

    def test_execute_valid_tool_call(self):
        body = valid_tool_call()
        response = call(self.app, "POST", "/api/v1/tools:execute", json=body,
                        headers={"Idempotency-Key": body["idempotency_key"], "X-Request-ID": REQ})
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["call_id"], CALL)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["text"], "    1| hello")
        recorded = self.tools.requests_to("POST", "/internal/v1/tools:execute")[0]
        forwarded = json.loads(recorded["body"])
        self.assertEqual(forwarded["principal"]["principal_id"], PRINCIPAL)
        self.assertEqual(forwarded["request_id"], REQ)
        self.assertEqual(recorded["headers"]["x-run-id"], RUN)
        self.assertEqual(recorded["headers"]["idempotency-key"], body["idempotency_key"])

    def test_execute_rejects_unknown_field(self):
        response = call(self.app, "POST", "/api/v1/tools:execute",
                        json=valid_tool_call(extra="x"),
                        headers={"Idempotency-Key": valid_tool_call()["idempotency_key"]})
        self.assertEqual(response.status_code, 400)

    def test_execute_requires_idempotency_key(self):
        response = call(self.app, "POST", "/api/v1/tools:execute", json=valid_tool_call())
        self.assertEqual(response.status_code, 400)

    def test_execute_workspace_mismatch_forbidden(self):
        body = valid_tool_call(workspace_id=OTHER_WORKSPACE)
        response = call(self.app, "POST", "/api/v1/tools:execute", json=body,
                        headers={"Idempotency-Key": body["idempotency_key"]})
        self.assertEqual(response.status_code, 403)

    def test_execute_invalid_timeout_rejected(self):
        body = valid_tool_call(timeout_ms=0)
        response = call(self.app, "POST", "/api/v1/tools:execute", json=body,
                        headers={"Idempotency-Key": body["idempotency_key"]})
        self.assertEqual(response.status_code, 400)

    def test_tool_call_query_and_cancel(self):
        got = call(self.app, "GET", f"/api/v1/tool-calls/{CALL}")
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.json()["call_id"], CALL)
        cancelled = call(self.app, "POST", f"/api/v1/tool-calls/{CALL}/cancel")
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json()["status"], "cancelled")
        bad = call(self.app, "GET", "/api/v1/tool-calls/call_bogus")
        self.assertEqual(bad.status_code, 400)

    def test_approval_actions(self):
        approved = call(self.app, "POST", f"/api/v1/tool-approvals/{APR}:approve", json={})
        self.assertEqual(approved.status_code, 200)
        denied = call(self.app, "POST", f"/api/v1/tool-approvals/{APR}:deny", json={})
        self.assertEqual(denied.status_code, 200)
        self.assertEqual(len(self.tools.requests_to("POST", f"/api/v1/tool-approvals/{APR}:approve")), 1)
        bad_id = call(self.app, "POST", "/api/v1/tool-approvals/apr_bogus:approve", json={})
        self.assertEqual(bad_id.status_code, 400)
        unknown_field = call(self.app, "POST", f"/api/v1/tool-approvals/{APR}:approve",
                             json={"comment": "ok"})
        self.assertEqual(unknown_field.status_code, 400)

    def test_approval_requires_scope(self):
        app = make_app(tools_url=self.tools.url, scopes=("tools:execute",))
        response = call(app, "POST", f"/api/v1/tool-approvals/{APR}:approve", json={})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["details"]["required_scope"], "approval:write")


class MemoryRoutesTests(unittest.TestCase):
    def setUp(self):
        self.memory = fake_memory()
        self.app = make_app(memory_url=self.memory.url)

    def test_search_response_shape_and_alias(self):
        response = call(self.app, "POST", "/api/v1/memories:search", json=memory_search_body())
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(set(body), {"query", "mode", "embedding_profile_id", "hits"})
        self.assertEqual(body["query"], "回答风格")
        self.assertEqual(body["hits"][0]["memory_id"], MEM)
        alias = call(self.app, "POST", "/internal/v1/memories:search", json=memory_search_body())
        self.assertEqual(alias.json(), body)

    def test_search_validation(self):
        cases = [
            memory_search_body(limit=51),
            memory_search_body(limit=0),
            memory_search_body(mode="bogus"),
            memory_search_body(query=""),
            memory_search_body(unknown=1),
            memory_search_body(workspace_id=OTHER_WORKSPACE),
        ]
        for body in cases:
            response = call(self.app, "POST", "/api/v1/memories:search", json=body)
            expected = 403 if body.get("workspace_id") == OTHER_WORKSPACE else 400
            self.assertEqual(response.status_code, expected, body)
        missing_filters = memory_search_body()
        del missing_filters["filters"]
        response = call(self.app, "POST", "/api/v1/memories:search", json=missing_filters)
        self.assertEqual(response.status_code, 400)

    def test_search_requires_memory_read_scope(self):
        app = make_app(memory_url=self.memory.url, scopes=("run:read",))
        response = call(app, "POST", "/api/v1/memories:search", json=memory_search_body())
        self.assertEqual(response.status_code, 403)

    def test_create_memory_binds_owner_and_replays(self):
        headers = {"Idempotency-Key": "memory-create-key-0001"}
        body = memory_create_body(owner_principal_id="usr_ffffffff-ffff-4fff-8fff-ffffffffffff")
        created = call(self.app, "POST", "/api/v1/memories", json=body, headers=headers)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()["memory_id"], MEM)
        forwarded = json.loads(self.memory.requests_to("POST", "/internal/v1/memories")[0]["body"])
        self.assertEqual(forwarded["owner_principal_id"], PRINCIPAL)
        replay = call(self.app, "POST", "/api/v1/memories", json=body, headers=headers)
        self.assertEqual(replay.status_code, 201)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(len(self.memory.requests_to("POST", "/internal/v1/memories")), 1)

    def test_create_memory_requires_key_and_scope(self):
        missing = call(self.app, "POST", "/api/v1/memories", json=memory_create_body())
        self.assertEqual(missing.status_code, 400)
        app = make_app(memory_url=self.memory.url, scopes=("memory:read",))
        forbidden = call(app, "POST", "/api/v1/memories", json=memory_create_body(),
                         headers={"Idempotency-Key": "memory-create-key-0002"})
        self.assertEqual(forbidden.status_code, 403)

    def test_record_lifecycle_routes(self):
        got = call(self.app, "GET", f"/api/v1/memories/{MEM}")
        self.assertEqual(got.status_code, 200)
        patched = call(self.app, "PATCH", f"/api/v1/memories/{MEM}", json={"text": "新的正文"},
                       headers={"If-Match": '"1"'})
        self.assertEqual(patched.status_code, 200)
        self.assertEqual(patched.json()["revision"], 2)
        recorded = self.memory.requests_to("PATCH", f"/internal/v1/memories/{MEM}")[0]
        self.assertEqual(recorded["headers"]["if-match"], '"1"')
        deleted = call(self.app, "DELETE", f"/api/v1/memories/{MEM}")
        self.assertEqual(deleted.status_code, 204)
        forgotten = call(self.app, "POST", f"/api/v1/memories/{MEM}:forget")
        self.assertEqual(forgotten.status_code, 204)
        bad = call(self.app, "GET", "/api/v1/memories/mem_bogus")
        self.assertEqual(bad.status_code, 400)

    def test_patch_rejects_unknown_fields(self):
        response = call(self.app, "PATCH", f"/api/v1/memories/{MEM}", json={"score": 1},
                        headers={"If-Match": '"1"'})
        self.assertEqual(response.status_code, 400)

    def test_embedding_profiles_forward_workspace(self):
        response = call(self.app, "GET", "/api/v1/memory/embedding-profiles")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["profiles"][0]["profile_id"], "emb_fake_v1")
        recorded = self.memory.requests_to("GET", "/internal/v1/embedding-profiles")[0]
        self.assertEqual(recorded["query"], {"workspace_id": [WORKSPACE]})
        alias = call(self.app, "GET", "/internal/v1/embedding-profiles")
        self.assertEqual(alias.status_code, 200)


class MemoryCandidateTests(unittest.TestCase):
    """Additive M2 candidate surface requested by the web workflow integration."""

    def setUp(self):
        self.memory = fake_memory()
        self.app = make_app(memory_url=self.memory.url)

    def test_list_candidates_and_alias(self):
        response = call(self.app, "GET", "/internal/v1/memory-candidates",
                        params={"workspace_id": WORKSPACE})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["candidates"][0]["candidate_id"], CAND)
        self.assertEqual(body["candidates"][0]["status"], "proposed")
        external = call(self.app, "GET", "/api/v1/memory-candidates")
        self.assertEqual(external.json(), body)
        recorded = self.memory.requests_to("GET", "/internal/v1/memory-candidates")[0]
        self.assertEqual(recorded["query"], {"workspace_id": [WORKSPACE]})

    def test_list_candidates_cross_workspace_forbidden(self):
        response = call(self.app, "GET", "/internal/v1/memory-candidates",
                        params={"workspace_id": OTHER_WORKSPACE})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.memory.requests_to("GET", "/internal/v1/memory-candidates"), [])

    def test_propose_candidate_with_idempotency(self):
        body = {"workspace_id": WORKSPACE, "kind": "fact", "text": "用户提到喜欢攀岩",
                "session_id": None, "source_run_id": RUN}
        headers = {"Idempotency-Key": "candidate-key-0001"}
        created = call(self.app, "POST", "/internal/v1/memory-candidates", json=body, headers=headers)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()["candidate_id"], CAND)
        replay = call(self.app, "POST", "/api/v1/memory-candidates", json=body, headers=headers)
        self.assertEqual(replay.status_code, 201)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(len(self.memory.requests_to("POST", "/internal/v1/memory-candidates")), 1)
        missing_key = call(self.app, "POST", "/api/v1/memory-candidates", json=body)
        self.assertEqual(missing_key.status_code, 400)
        unknown = call(self.app, "POST", "/api/v1/memory-candidates",
                       json={**body, "visibility": "workspace"}, headers=headers)
        self.assertEqual(unknown.status_code, 400)

    def test_correct_candidate_requires_if_match(self):
        missing = call(self.app, "PATCH", f"/internal/v1/memory-candidates/{CAND}",
                       json={"text": "用户喜欢攀岩"})
        self.assertEqual(missing.status_code, 400)
        response = call(self.app, "PATCH", f"/internal/v1/memory-candidates/{CAND}",
                        json={"text": "用户喜欢攀岩"}, headers={"If-Match": '"1"'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["revision"], 2)
        recorded = self.memory.requests_to("PATCH", f"/internal/v1/memory-candidates/{CAND}")[0]
        self.assertEqual(recorded["headers"]["if-match"], '"1"')
        self.assertEqual(json.loads(recorded["body"]), {"text": "用户喜欢攀岩"})
        bad_body = call(self.app, "PATCH", f"/internal/v1/memory-candidates/{CAND}",
                        json={"text": ""}, headers={"If-Match": '"1"'})
        self.assertEqual(bad_body.status_code, 400)

    def test_approve_candidate(self):
        response = call(self.app, "POST", f"/internal/v1/memory-candidates/{CAND}:approve",
                        json={"visibility": "principal"}, headers={"If-Match": '"1"'})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["memory_id"], MEM)
        recorded = self.memory.requests_to("POST", f"/internal/v1/memory-candidates/{CAND}:approve")[0]
        self.assertEqual(recorded["headers"]["if-match"], '"1"')
        missing_revision = call(self.app, "POST", f"/internal/v1/memory-candidates/{CAND}:approve",
                                json={})
        self.assertEqual(missing_revision.status_code, 400)
        bad_visibility = call(self.app, "POST", f"/internal/v1/memory-candidates/{CAND}:approve",
                              json={"visibility": "public"}, headers={"If-Match": '"1"'})
        self.assertEqual(bad_visibility.status_code, 400)

    def test_reject_and_forget_candidate(self):
        rejected = call(self.app, "POST", f"/internal/v1/memory-candidates/{CAND}:reject",
                        headers={"If-Match": '"1"'})
        self.assertEqual(rejected.status_code, 204)
        missing = call(self.app, "POST", f"/internal/v1/memory-candidates/{CAND}:reject")
        self.assertEqual(missing.status_code, 400)
        forgotten = call(self.app, "DELETE", f"/internal/v1/memory-candidates/{CAND}")
        self.assertEqual(forgotten.status_code, 204)
        bad_id = call(self.app, "DELETE", "/internal/v1/memory-candidates/cand_bogus")
        self.assertEqual(bad_id.status_code, 400)

    def test_candidate_mutations_require_memory_write(self):
        app = make_app(memory_url=self.memory.url, scopes=("memory:read",))
        for method, path in (
            ("PATCH", f"/internal/v1/memory-candidates/{CAND}"),
            ("POST", f"/internal/v1/memory-candidates/{CAND}:approve"),
            ("POST", f"/internal/v1/memory-candidates/{CAND}:reject"),
            ("DELETE", f"/internal/v1/memory-candidates/{CAND}"),
        ):
            response = call(app, method, path, json={"text": "x"}, headers={"If-Match": '"1"'})
            self.assertEqual(response.status_code, 403, (method, path))
        listed = call(app, "GET", "/internal/v1/memory-candidates")
        self.assertEqual(listed.status_code, 200)

    def test_upstream_revision_conflict_envelope_propagates(self):
        self.memory.route("PATCH", f"/internal/v1/memory-candidates/{CAND}", status=409,
                          json={"error": {"code": "REVISION_CONFLICT", "message": "revision 已变化",
                                          "retryable": False, "request_id": REQ}})
        response = call(self.app, "PATCH", f"/internal/v1/memory-candidates/{CAND}",
                        json={"text": "新的正文"}, headers={"If-Match": '"1"', "X-Request-ID": REQ})
        self.assertEqual(response.status_code, 409)
        error = response.json()["error"]
        self.assertEqual(error["code"], "REVISION_CONFLICT")
        self.assertEqual(error["request_id"], REQ)


class ArtifactsRoutesTests(unittest.TestCase):
    def setUp(self):
        self.artifacts = fake_artifacts()
        self.app = make_app(artifacts_url=self.artifacts.url)

    def test_preview_and_download_grants(self):
        preview = call(self.app, "POST", f"/api/v1/artifacts/{ART}/preview", json={})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()["media_type"], "text/plain")
        download = call(self.app, "POST", f"/api/v1/artifacts/{ART}/download", json={})
        self.assertEqual(download.status_code, 200)
        bad = call(self.app, "POST", "/api/v1/artifacts/art_bogus/preview", json={})
        self.assertEqual(bad.status_code, 400)
        unknown = call(self.app, "POST", f"/api/v1/artifacts/{ART}/preview", json={"ttl": 999})
        self.assertEqual(unknown.status_code, 400)

    def test_workspace_file_read_with_etag(self):
        response = call(self.app, "GET", f"/internal/v1/workspaces/{WORKSPACE}/files/hello.txt")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"hello")
        self.assertEqual(response.headers["etag"], '"1-abc"')

    def test_workspace_file_write_forwards_if_match(self):
        response = call(self.app, "PUT", f"/internal/v1/workspaces/{WORKSPACE}/files/hello.txt",
                        content=b"hello", headers={"Content-Type": "text/plain", "If-Match": '"1-abc"'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["revision"], 2)
        self.assertEqual(response.headers["etag"], '"2-def"')
        recorded = self.artifacts.requests_to("PUT", f"/internal/v1/workspaces/{WORKSPACE}/files/hello.txt")[0]
        self.assertEqual(recorded["headers"]["if-match"], '"1-abc"')
        self.assertEqual(recorded["body"], b"hello")

    def test_workspace_file_cross_workspace_and_traversal_rejected(self):
        cross = call(self.app, "GET", f"/internal/v1/workspaces/{OTHER_WORKSPACE}/files/hello.txt")
        self.assertEqual(cross.status_code, 403)
        # Percent-encoded dot segments survive client URL normalization and must
        # be rejected by the gateway before reaching the artifacts owner.
        traversal = call(self.app, "GET", f"/internal/v1/workspaces/{WORKSPACE}/files/%2e%2e/secret.txt")
        self.assertEqual(traversal.status_code, 400)
        # Plain ../ is normalized away by the HTTP client itself; either way the
        # artifacts owner must never see a traversing path.
        normalized = call(self.app, "GET", f"/internal/v1/workspaces/{WORKSPACE}/files/../secret.txt")
        self.assertIn(normalized.status_code, (400, 404))
        self.assertEqual(self.artifacts.requests, [])

    def test_workspace_files_require_artifacts_scope(self):
        app = make_app(artifacts_url=self.artifacts.url, scopes=("run:read",))
        read = call(app, "GET", f"/internal/v1/workspaces/{WORKSPACE}/files/hello.txt")
        self.assertEqual(read.status_code, 403)
        write = call(app, "PUT", f"/internal/v1/workspaces/{WORKSPACE}/files/hello.txt", content=b"x")
        self.assertEqual(write.status_code, 403)


if __name__ == "__main__":
    unittest.main()