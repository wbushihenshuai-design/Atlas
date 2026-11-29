"""P15: documents generation HTTP face. Uses conftest fixtures; TestClient."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.documents.router import create_router

WORKSPACE_ID = "ws_019b0000-0000-7000-8000-000000000002"
RUN_ID = "run_019b0000-0000-7000-8000-000000000003"
HEADERS = {"X-Workspace-ID": WORKSPACE_ID, "X-Run-ID": RUN_ID, "X-Request-ID": "req_x"}


@pytest.fixture
def client(service) -> TestClient:
    app = FastAPI()
    app.include_router(create_router(service))
    return TestClient(app)


def test_generate_docx(client, brief, data):
    response = client.post("/internal/v1/documents/generate",
                           json={"kind": "docx", "brief": brief, "data": data}, headers=HEADERS)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["artifact"]["media_type"].startswith("application/vnd.openxmlformats")
    assert body["path"].endswith(".docx")
    assert body["artifact"]["sha256"]


def test_generate_xlsx(client, data):
    response = client.post("/internal/v1/documents/generate",
                           json={"kind": "xlsx", "data": data}, headers=HEADERS)
    assert response.status_code == 200, response.text
    assert response.json()["path"].endswith(".xlsx")


def test_missing_context_headers_rejected(client):
    response = client.post("/internal/v1/documents/generate", json={"kind": "docx"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"


def test_unknown_kind_rejected(client, brief, data):
    response = client.post("/internal/v1/documents/generate",
                           json={"kind": "exe", "brief": brief, "data": data}, headers=HEADERS)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"


def test_health_live(client):
    assert client.get("/health/live").json()["service"] == "documents"
