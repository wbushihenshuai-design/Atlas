"""HTTP surface regression for the tools/artifacts routers (ASGI transport, no ports).

Exercises exactly the endpoints the gateway proxies: /internal/v1/tools*,
tool-calls, tool-approvals approve/deny, workspace files CRUD and grant issuance.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.artifacts.router import create_router as artifacts_router
from services.artifacts.service import ArtifactService
from services.documents import ArtifactServiceStorage, DocumentService, PreviewAuthorizer
from services.tools.router import create_router as tools_router
from services.tools.service import ToolService
from tests.modules.tools_service.conftest import (RUN_ID, SERVICE_ID, USER_ID, WORKSPACE_ID,
                                          make_call, user_principal)

CONTEXT = {"X-Request-ID": "req_019b0000-0000-7000-8000-000000000001",
           "X-Workspace-ID": WORKSPACE_ID,
           "X-Principal-ID": USER_ID,
           "X-Principal-Kind": "user",
           "X-Scopes": "artifacts:read,artifacts:write,tools:execute",
           "X-Run-ID": RUN_ID}


@pytest.fixture
def tools_client(service: ToolService, artifacts: ArtifactService):
    app = FastAPI()
    app.include_router(tools_router(service))
    with TestClient(app) as client:
        yield client, service, artifacts


@pytest.fixture
def artifacts_client(artifacts: ArtifactService):
    documents = DocumentService(ArtifactServiceStorage(artifacts),
                                preview_secret=b"router-test-preview-secret-32-bytes")
    downloads = PreviewAuthorizer(b"router-test-download-secret-32-bytes",
                                  audience="atlas.artifacts.download")
    app = FastAPI()
    app.include_router(artifacts_router(artifacts, documents=documents, download_authorizer=downloads))
    with TestClient(app) as client:
        yield client, artifacts, documents


def execute_body(name: str, arguments: dict, **kwargs) -> dict:
    return make_call(name, arguments, **kwargs).to_dict()


def test_tools_health_and_status(tools_client):
    client, _, _ = tools_client
    assert client.get("/health/live").json()["ok"] is True
    ready = client.get("/health/ready").json()
    assert ready["status"] == "ready" and ready["service"] == "tools"
    assert "checks" in ready and "schema_version" in ready
    status = client.get("/api/v1/status").json()
    assert status["tools"] == 17


def test_tools_list_and_query(tools_client):
    client, _, _ = tools_client
    listed = client.get("/internal/v1/tools", headers=CONTEXT).json()["tools"]
    assert len(listed) == 17
    one = client.get("/internal/v1/tools", params={"name": "read_file"}, headers=CONTEXT).json()["tools"]
    assert len(one) == 1 and one[0]["name"] == "read_file"
    missing = client.get("/internal/v1/tools", params={"name": "nope"}, headers=CONTEXT)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "NOT_FOUND"


def test_tools_execute_read_file_over_http(tools_client, validate_schema):
    client, _, artifacts = tools_client
    artifacts.put_bytes(WORKSPACE_ID, "http.txt", b"over http\n", run_id=RUN_ID)
    response = client.post("/internal/v1/tools:execute",
                           json=execute_body("read_file", {"path": "http.txt"}), headers=CONTEXT)
    assert response.status_code == 200
    result = response.json()
    validate_schema(result, "tool-result")
    assert result["status"] == "succeeded"
    assert result["text"] == "    1| over http"


def test_tools_execute_header_body_mismatch_is_400(tools_client):
    client, _, _ = tools_client
    bad = {**CONTEXT, "X-Run-ID": "run_019b0000-0000-7000-8000-0000000000ff"}
    response = client.post("/internal/v1/tools:execute",
                           json=execute_body("system_info", {}), headers=bad)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"


def test_tools_execute_invalid_body_envelope(tools_client):
    client, _, _ = tools_client
    response = client.post("/internal/v1/tools:execute", json={"call_id": "x"}, headers=CONTEXT)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"
    unknown = client.post("/internal/v1/tools:execute",
                          json=execute_body("no_such_tool", {}), headers=CONTEXT)
    assert unknown.status_code == 404
    forbidden = client.post("/internal/v1/tools:execute",
                            json=execute_body("read_file", {"path": "x"},
                                              principal=user_principal(["artifacts:read"])),
                            headers={**CONTEXT, "X-Principal-ID": USER_ID})
    assert forbidden.status_code == 403


def test_http_approval_lifecycle(tools_client, validate_schema):
    client, service, artifacts = tools_client
    artifacts.put_bytes(WORKSPACE_ID, "http-del.txt", b"delete me\n", run_id=RUN_ID)
    etag = artifacts.stat_path(WORKSPACE_ID, "http-del.txt")["etag"]
    arguments = {"path": "http-del.txt", "if_match": etag}
    first = client.post("/internal/v1/tools:execute",
                        json=execute_body("delete_path", arguments), headers=CONTEXT).json()
    assert first["status"] == "approval_required"
    approval_id = first["error"]["details"]["approval_id"]

    svc_approve = client.post(f"/api/v1/tool-approvals/{approval_id}:approve",
                              json={}, headers={**CONTEXT, "X-Principal-ID": SERVICE_ID,
                                                "X-Principal-Kind": "service"})
    assert svc_approve.status_code == 422

    approved = client.post(f"/api/v1/tool-approvals/{approval_id}:approve", json={}, headers=CONTEXT)
    assert approved.status_code == 200
    ref = approved.json()
    assert ref["approved_by"] == USER_ID

    retry = client.post("/internal/v1/tools:execute",
                        json=execute_body("delete_path", arguments, approval_ref=ref), headers=CONTEXT)
    assert retry.status_code == 200
    assert retry.json()["status"] == "succeeded"
    assert client.get(f"/internal/v1/tool-calls/{retry.json()['call_id']}",
                      headers=CONTEXT).json()["status"] == "succeeded"


def test_http_deny_and_reuse_are_invalid(tools_client):
    client, _, artifacts = tools_client
    artifacts.put_bytes(WORKSPACE_ID, "deny.txt", b"x\n", run_id=RUN_ID)
    etag = artifacts.stat_path(WORKSPACE_ID, "deny.txt")["etag"]
    arguments = {"path": "deny.txt", "if_match": etag}
    pending = client.post("/internal/v1/tools:execute",
                          json=execute_body("delete_path", arguments), headers=CONTEXT).json()
    approval_id = pending["error"]["details"]["approval_id"]
    denied = client.post(f"/api/v1/tool-approvals/{approval_id}:deny", json={}, headers=CONTEXT)
    assert denied.status_code == 200 and denied.json()["status"] == "denied"
    forged_ref = {"approval_id": approval_id, "workspace_id": WORKSPACE_ID,
                  "action_sha256": pending["error"]["details"]["action_sha256"],
                  "approved_by": USER_ID, "approved_at": "2026-11-20T12:00:00Z",
                  "expires_at": "2099-01-01T00:00:00Z"}
    used = client.post("/internal/v1/tools:execute",
                       json=execute_body("delete_path", arguments, approval_ref=forged_ref),
                       headers=CONTEXT).json()
    assert used["status"] == "failed"
    assert used["error"]["code"] == "APPROVAL_INVALID"
    bad_body = client.post(f"/api/v1/tool-approvals/{approval_id}:approve",
                           json={"extra": 1}, headers=CONTEXT)
    assert bad_body.status_code == 400


def test_tool_call_get_and_cancel_unknown(tools_client):
    client, _, _ = tools_client
    unknown_id = "call_00000000-0000-7000-8000-000000000000"
    assert client.get(f"/internal/v1/tool-calls/{unknown_id}", headers=CONTEXT).status_code == 404
    assert client.post(f"/internal/v1/tool-calls/{unknown_id}/cancel",
                       headers=CONTEXT).status_code == 404


def test_artifacts_health_and_status(artifacts_client):
    client, _, _ = artifacts_client
    assert client.get("/health/live").json()["ok"] is True
    assert client.get("/health/ready").json()["status"] == "ready"
    status = client.get("/api/v1/status").json()
    assert status["preview_configured"] is True


def test_file_crud_over_http(artifacts_client, validate_schema):
    client, _, _ = artifacts_client
    base = f"/internal/v1/workspaces/{WORKSPACE_ID}/files"
    created = client.put(f"{base}/docs/http.txt", content=b"v1\n",
                         headers={**CONTEXT, "Content-Type": "text/plain"})
    assert created.status_code == 201
    etag = created.headers["etag"]
    validate_schema(created.json()["file"], "workspace-file")
    validate_schema(created.json()["artifact"], "artifact-ref")

    meta = client.get(f"{base}/docs/http.txt", headers=CONTEXT)
    assert meta.status_code == 200 and meta.headers["etag"] == etag
    content = client.get(f"{base}/docs/http.txt", params={"content": "true"}, headers=CONTEXT)
    assert content.content == b"v1\n"
    assert content.headers["content-disposition"].startswith("attachment")
    assert content.headers["x-content-type-options"] == "nosniff"

    conflict = client.put(f"{base}/docs/http.txt", content=b"v2\n", headers=CONTEXT)
    assert conflict.status_code == 409
    updated = client.put(f"{base}/docs/http.txt", content=b"v2\n",
                         headers={**CONTEXT, "If-Match": etag})
    assert updated.status_code == 200
    assert updated.json()["file"]["revision"] == 2

    edited = client.patch(f"{base}/docs/http.txt", json={"old_string": "v2", "new_string": "v3"},
                          headers={**CONTEXT, "If-Match": updated.headers["etag"]})
    assert edited.status_code == 200
    assert edited.json()["replacements"] == 1
    no_match = client.patch(f"{base}/docs/http.txt", json={"old_string": "v3", "new_string": "v4"},
                            headers=CONTEXT)
    assert no_match.status_code == 428

    deleted = client.delete(f"{base}/docs/http.txt",
                            headers={**CONTEXT, "If-Match": edited.headers["etag"]})
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert client.delete(f"{base}/docs/http.txt", headers=CONTEXT).status_code == 428


def test_file_write_requires_run_context_and_rejects_escapes(artifacts_client):
    client, _, _ = artifacts_client
    base = f"/internal/v1/workspaces/{WORKSPACE_ID}/files"
    no_run = client.put(f"{base}/x.txt", content=b"x",
                        headers={k: v for k, v in CONTEXT.items() if k != "X-Run-ID"})
    assert no_run.status_code == 400
    backslash = client.put(f"{base}/a%5Cb.txt", content=b"x", headers=CONTEXT)
    assert backslash.status_code == 403
    nul = client.put(f"{base}/bad%00name.txt", content=b"x", headers=CONTEXT)
    assert nul.status_code in (400, 403)
    root_delete = client.delete(f"{base}/%2E", headers={**CONTEXT, "If-Match": '"1-x"'})
    assert root_delete.status_code == 403


def test_html_is_attachment_only_and_preview_is_refused(artifacts_client):
    client, _, documents = artifacts_client
    base = f"/internal/v1/workspaces/{WORKSPACE_ID}/files"
    created = client.put(f"{base}/page.html", content=b"<html><script>1</script></html>",
                         headers={**CONTEXT, "Content-Type": "text/html"})
    assert created.status_code == 201
    artifact_id = created.json()["artifact"]["artifact_id"]
    download = client.get(f"{base}/page.html", params={"content": "true"}, headers=CONTEXT)
    assert download.headers["content-disposition"].startswith("attachment")
    preview = client.post(f"/api/v1/artifacts/{artifact_id}/preview", json={}, headers=CONTEXT)
    assert preview.status_code == 403
    assert preview.json()["error"]["code"] == "PREVIEW_MEDIA_TYPE_UNSUPPORTED"
    grant = client.post(f"/api/v1/artifacts/{artifact_id}/download", json={}, headers=CONTEXT)
    assert grant.status_code == 200
    assert grant.json()["purpose"] == "download"


def test_pdf_preview_grant_and_artifact_isolation(artifacts_client):
    client, artifacts, documents = artifacts_client
    import json
    from pathlib import Path
    fixtures = Path(__file__).resolve().parents[1] / "documents" / "fixtures"
    brief = json.loads((fixtures / "brief.json").read_text(encoding="utf-8"))
    data = json.loads((fixtures / "data.json").read_text(encoding="utf-8"))
    from services.documents.generators import generate_pdf
    pdf = generate_pdf(brief, data)
    created = client.put(f"/internal/v1/workspaces/{WORKSPACE_ID}/files/brief.pdf", content=pdf,
                         headers={**CONTEXT, "Content-Type": "application/pdf"})
    artifact_id = created.json()["artifact"]["artifact_id"]
    grant = client.post(f"/api/v1/artifacts/{artifact_id}/preview", json={}, headers=CONTEXT)
    assert grant.status_code == 200
    token = grant.json()["token"]
    ref = artifacts.get_artifact(WORKSPACE_ID, artifact_id)["artifact"]
    claims = documents.authorize_preview(token, ref, principal_id=USER_ID)
    assert claims["artifact_id"] == artifact_id
    other = {**CONTEXT, "X-Workspace-ID": "ws_019b0000-0000-7000-8000-0000000000ff"}
    assert client.get(f"/internal/v1/artifacts/{artifact_id}", headers=other).status_code == 404


def test_grants_unconfigured_are_503(artifacts: ArtifactService):
    app = FastAPI()
    app.include_router(artifacts_router(artifacts))
    with TestClient(app) as client:
        created = client.put(f"/internal/v1/workspaces/{WORKSPACE_ID}/files/a.bin", content=b"x",
                             headers=CONTEXT)
        artifact_id = created.json()["artifact"]["artifact_id"]
        assert client.post(f"/api/v1/artifacts/{artifact_id}/preview",
                           json={}, headers=CONTEXT).status_code == 503
        assert client.post(f"/api/v1/artifacts/{artifact_id}/download",
                           json={}, headers=CONTEXT).status_code == 503


def test_http_approval_projection_exposes_approver_for_run_polling(tools_client):
    """GET /api/v1/tool-approvals/{id} is the surface run polls; after :approve it
    must carry approved_by/approved_at so run can rebuild the ApprovalRef."""
    client, _, artifacts = tools_client
    artifacts.put_bytes(WORKSPACE_ID, "poll.txt", b"poll me\n", run_id=RUN_ID)
    etag = artifacts.stat_path(WORKSPACE_ID, "poll.txt")["etag"]
    arguments = {"path": "poll.txt", "if_match": etag}
    pending = client.post("/internal/v1/tools:execute",
                          json=execute_body("delete_path", arguments), headers=CONTEXT).json()
    approval_id = pending["error"]["details"]["approval_id"]

    before = client.get(f"/api/v1/tool-approvals/{approval_id}", headers=CONTEXT).json()
    assert before["status"] == "pending"
    assert "approved_by" not in before and "approved_at" not in before

    ref = client.post(f"/api/v1/tool-approvals/{approval_id}:approve", json={}, headers=CONTEXT).json()
    after = client.get(f"/api/v1/tool-approvals/{approval_id}", headers=CONTEXT).json()
    assert after["status"] == "approved"
    assert after["approved_by"] == USER_ID == ref["approved_by"]
    assert after["approved_at"] == ref["approved_at"]
    assert after["approved_at"].endswith("Z")
    rebuilt = {key: after[key] for key in
               ("approval_id", "workspace_id", "action_sha256", "approved_by", "approved_at", "expires_at")}
    assert rebuilt == ref

    retry = client.post("/internal/v1/tools:execute",
                        json=execute_body("delete_path", arguments, approval_ref=rebuilt),
                        headers=CONTEXT).json()
    assert retry["status"] == "succeeded"
    consumed = client.get(f"/api/v1/tool-approvals/{approval_id}", headers=CONTEXT).json()
    assert consumed["status"] == "consumed"
    assert consumed["approved_by"] == USER_ID
    assert consumed["approved_at"] == ref["approved_at"]
