"""P10: terminal HTTP face (tools owner) with fake spawner — no real shell."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.tools.terminal_router import create_terminal_router
from tests.modules.tools_service.test_terminal import FakeClock, FakeSpawner, _manager

WS = "ws_019b0000-0000-7000-8000-000000000002"
RUN = "run_019b0000-0000-7000-8000-000000000003"
HEADERS = {"X-Workspace-ID": WS, "X-Run-ID": RUN, "X-Request-ID": "req_x"}


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    root = tmp_path / "ws"
    root.mkdir()
    manager = _manager(FakeSpawner(), FakeClock(), root)
    app = FastAPI()
    app.include_router(create_terminal_router(manager))
    return TestClient(app)


def test_create_write_read_close(client):
    response = client.post("/internal/v1/terminal/sessions", json={}, headers=HEADERS)
    assert response.status_code == 200, response.text
    session_id = response.json()["session_id"]
    assert session_id.startswith("term_")
    write = client.post(f"/internal/v1/terminal/sessions/{session_id}/write",
                        json={"data": "hello\n"}, headers=HEADERS)
    assert write.status_code == 200
    read = client.get(f"/internal/v1/terminal/sessions/{session_id}/read", headers=HEADERS)
    assert read.status_code == 200
    assert "output" in read.json()
    delete = client.delete(f"/internal/v1/terminal/sessions/{session_id}", headers=HEADERS)
    assert delete.status_code == 204


def test_missing_workspace_400(client):
    response = client.post("/internal/v1/terminal/sessions", json={}, headers={"X-Run-ID": RUN})
    assert response.status_code == 400


def test_unknown_session_404(client):
    response = client.get(
        "/internal/v1/terminal/sessions/term_00000000-0000-7000-8000-000000000000/read",
        headers=HEADERS)
    assert response.status_code == 404


def test_cursor_incremental(client):
    session_id = client.post("/internal/v1/terminal/sessions", json={}, headers=HEADERS).json()["session_id"]
    client.post(f"/internal/v1/terminal/sessions/{session_id}/write", json={"data": "abc"}, headers=HEADERS)
    first = client.get(f"/internal/v1/terminal/sessions/{session_id}/read", headers=HEADERS).json()
    cursor = first.get("next_cursor")
    if cursor is not None:
        again = client.get(f"/internal/v1/terminal/sessions/{session_id}/read?cursor={cursor}", headers=HEADERS)
        assert again.status_code == 200
