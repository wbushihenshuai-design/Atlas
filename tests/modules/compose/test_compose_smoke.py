"""Composition SMOKE tests for the deploy/compose owner app factories.

What this suite proves (and what it deliberately does not do):

* every composition factory under ``deploy/compose`` imports and builds its
  FastAPI app(s) from synthetic env/secrets only;
* the key frozen routes are actually registered on the composed apps
  (gateway /api/v1/runs, /api/v1/skills, /api/v1/voice/status, /api/undo,
  /internal/v1/terminal/sessions; tools /internal/v1/tools + terminal;
  artifacts/documents generate; run, memory, employees, scheduler, mcp);
* the documented composition invariants hold: ONE ArtifactService shared by
  the tools + artifacts apps, and the REAL in-process employees seams injected
  into the run app (not the HTTP-only fallback).

Sanitization (no network, no real service start, no live port bind):

* gateway upstream traffic is served by an in-process ``httpx.MockTransport``
  recorder injected through the documented ``transport_factory`` hook, so a
  proxied request can be exercised end-to-end without a socket. Every recorded
  URL is asserted loopback and the client ``Authorization`` header is asserted
  NOT forwarded;
* the run/employees factories take their tools-registry snapshot from a
  recorded fake (``fetch_tool_definitions`` patched in-process) instead of
  dialling the tools owner;
* apps are never entered as context managers, so no lifespan runs: the
  scheduler poller and the run task pump never start;
* nothing calls uvicorn and nothing binds a port;
* every secret is synthetic hex (>=32 bytes), every data directory is a
  pytest ``tmp_path``; ambient ``ATLAS_*`` variables are removed so the
  composition reads only this file's values.

Known substitutions/limitations (reported to the main agent):
- the real bge-m3-int8 ONNX artifacts are not on this host, so
  ``memory_app.create_app`` is composed with the ONNX adapter CLASS replaced
  in-process by the owner's ``FakeEmbeddingAdapter`` profile. The composition
  logic (DB, personality store, router, status) is still the real one, and a
  second test asserts the fail-closed path when the model dir is absent.
- ``deploy/compose`` has no ``model_app`` / ``voice_app`` / ``skills_mcp_app``
  wrapper (the MCP owner is ``mcp_app``); the model, voice and skills OWNER
  factories those wrappers would instantiate are smoke-tested here directly.
"""
from __future__ import annotations

import os
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

# Synthetic material only: 32-byte hex secrets (never real credentials).
PREVIEW_SECRET = "1a" * 32
DOWNLOAD_SECRET = "2b" * 32
GATEWAY_TOKEN = "smoke-gateway-token-not-a-real-credential"

WORKSPACE = "ws_019b0000-0000-7000-8000-000000000002"
PRINCIPAL = "usr_019b0000-0000-7000-8000-000000000005"
REQUEST_ID = "req_019b0000-0000-7000-8000-000000000001"
RUN_ID = "run_019b0000-0000-7000-8000-000000000003"
SESSION_ID = "ses_019b0000-0000-7000-8000-000000000010"
ARTIFACT_ID = "art_019b0000-0000-7000-8000-000000000009"
CALL_ID = "call_019b0000-0000-7000-8000-000000000006"
ACTION_ID = "act_019b0000-0000-7000-8000-000000000004"
SKILL_NAME = "pdf-tools"

# In-process client hosts (TestClient never opens a socket regardless).
LOOPBACK = ("127.0.0.1", 41001)
REMOTE = ("203.0.113.9", 41002)

# Recorded registry snapshot handed to the employees orchestrator instead of a
# real HTTP call to the tools owner.
TOOL_DEFINITIONS = [
    {"name": "read_file", "version": "1.0.0", "description": "synthetic smoke tool",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "run_shell", "version": "1.0.0", "description": "synthetic smoke tool",
     "input_schema": {"type": "object", "properties": {}}},
]


# --------------------------------------------------------------------- helpers
def iter_route_entries(app: FastAPI) -> list[Any]:
    """Every route entry of the app, expanding deferred ``include_router`` nodes.

    FastAPI 0.141 keeps an ``include_router`` result as a placeholder that only
    materialises when the app serves a request; ``effective_candidates()``
    exposes the flattened children (nested placeholders included), so route
    registration can be asserted statically without sending a single request.
    On versions where the placeholder does not exist the plain route list is
    already flat, and the walk degrades to iterating it.
    """
    entries: list[Any] = []

    def walk(routes: Iterable[Any]) -> None:
        for route in routes:
            expand = getattr(route, "effective_candidates", None)
            if expand is not None:
                try:
                    children = expand() if callable(expand) else expand
                except Exception:  # noqa: BLE001 - unexpected placeholder shape
                    children = None
                if children:
                    walk(children)
                    continue
            entries.append(route)

    walk(app.router.routes)
    return entries


def route_paths(app: FastAPI) -> set[str]:
    """Registered route TEMPLATE strings (e.g. ``/api/v1/runs/{run_id}``)."""
    return {entry.path for entry in iter_route_entries(app) if getattr(entry, "path", None)}


def _routes_matching(app: FastAPI, url_path: str) -> list[Any]:
    hits = []
    for entry in iter_route_entries(app):
        template = getattr(entry, "path", None)
        regex = getattr(entry, "path_regex", None)
        if template == url_path or (regex is not None and regex.match(url_path)):
            hits.append(entry)
    return hits


def assert_route(app: FastAPI, url_path: str, method: str | None = None) -> None:
    """Assert a route matches the CONCRETE url path (templates included)."""
    hits = _routes_matching(app, url_path)
    assert hits, f"{app.title}: no route matches {url_path!r}"
    if method is not None:
        methods: set[str] = set()
        for route in hits:
            methods.update(getattr(route, "methods", None) or ())
        assert method in methods, (
            f"{app.title}: {method} {url_path!r} is not registered (methods: {sorted(methods)})")


def assert_routes(app: FastAPI, expected: Iterable[tuple[str, str]]) -> None:
    for url_path, method in expected:
        assert_route(app, url_path, method)


def assert_no_interactive_docs(app: FastAPI) -> None:
    """Frozen deployment posture: no /docs, /redoc or /openapi.json surface."""
    assert app.docs_url is None and app.redoc_url is None and app.openapi_url is None, app.title


def client_for(app: FastAPI, host: tuple[str, int] = LOOPBACK) -> TestClient:
    """TestClient that never enters the lifespan (no poller/task pump start)."""
    return TestClient(app, client=host, raise_server_exceptions=False)


def auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {GATEWAY_TOKEN}"}


def record_transport(responder) -> tuple[list[httpx.Request], Any]:
    """In-process upstream: records every request, never opens a socket."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return responder(request)

    def factory(_url: str) -> httpx.AsyncBaseTransport:
        return httpx.MockTransport(handler)

    return calls, factory


# -------------------------------------------------------------------- fixtures
@pytest.fixture()
def compose_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Synthetic env for the deploy/compose factories (temp dirs, fake secrets)."""
    for key in list(os.environ):
        if key.startswith("ATLAS_"):
            monkeypatch.delenv(key, raising=False)
    (tmp_path / "bge-m3-int8").mkdir()
    values = {
        "ATLAS_DATA_SERVICES_ROOT": str(tmp_path / "data-services"),
        "ATLAS_ARTIFACTS_STORAGE_ROOT": str(tmp_path / "artifacts-store"),
        "ATLAS_ARTIFACTS_PREVIEW_SECRET": PREVIEW_SECRET,
        "ATLAS_ARTIFACTS_DOWNLOAD_SECRET": DOWNLOAD_SECRET,
        "ATLAS_EMBEDDING_MODEL_DIR": str(tmp_path / "bge-m3-int8"),
        "ATLAS_RUN_DB_PATH": str(tmp_path / "run.db"),
        "ATLAS_RUN_HOST": "127.0.0.1",
        "ATLAS_RUN_PORT": "8102",
        "ATLAS_EMPLOYEES_DB": str(tmp_path / "employees.db"),
        "ATLAS_MEMORY_DB": str(tmp_path / "memory.db"),
        "ATLAS_MEMORY_PERSONALITY_DB": str(tmp_path / "personality.db"),
        "ATLAS_SCHEDULER_DB": str(tmp_path / "scheduler.db"),
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return values


@pytest.fixture()
def fake_tools_registry(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Patch the employees-side registry fetch used by run_app AND employees_app.

    Returns the list of tools URLs the factories tried to reach (proves the
    composition targeted the owner URL without a real HTTP call).
    """
    seen: list[str] = []

    async def fake_fetch(tools_url: str, **_kwargs: Any) -> list[dict[str, Any]]:
        seen.append(tools_url)
        return list(TOOL_DEFINITIONS)

    monkeypatch.setattr("deploy.compose.run_app.fetch_tool_definitions", fake_fetch)
    monkeypatch.setattr("deploy.compose.employees_app.fetch_tool_definitions", fake_fetch)
    return seen


@pytest.fixture()
def gateway_app() -> tuple[FastAPI, list[httpx.Request]]:
    from services.gateway.service import create_app

    def responder(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/internal/v1/runs/"):
            return httpx.Response(200, json={"run_id": RUN_ID, "status": "running"})
        return httpx.Response(200, json={"ok": True})

    calls, factory = record_transport(responder)
    env = {
        "ATLAS_GATEWAY_TOKEN": GATEWAY_TOKEN,
        # Skills/voice/employees faces are intentionally unconfigured: their
        # composed routes must fail closed (503) without dialling anything.
        "ATLAS_GATEWAY_SKILLS_URL": "",
        "ATLAS_GATEWAY_VOICE_URL": "",
        "ATLAS_GATEWAY_EMPLOYEES_URL": "",
    }
    app = create_app(env=env, transport_factory=factory)
    return app, calls


# ------------------------------------------------------------------ composition
def test_composition_env_helpers_are_env_driven(compose_env: dict[str, str],
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    from deploy.compose.common import data_dir, secret_bytes

    assert secret_bytes("ATLAS_ARTIFACTS_PREVIEW_SECRET") == bytes.fromhex(PREVIEW_SECRET)
    assert secret_bytes("ATLAS_ARTIFACTS_DOWNLOAD_SECRET") == bytes.fromhex(DOWNLOAD_SECRET)

    with pytest.raises(RuntimeError, match="not configured"):
        secret_bytes("ATLAS_ARTIFACTS_SMOKE_MISSING_SECRET")

    monkeypatch.setenv("ATLAS_ARTIFACTS_SMOKE_SHORT_SECRET", "00ff")
    with pytest.raises(RuntimeError, match="at least 32"):
        secret_bytes("ATLAS_ARTIFACTS_SMOKE_SHORT_SECRET")

    monkeypatch.setenv("ATLAS_ARTIFACTS_SMOKE_NOT_HEX", "zz" * 32)
    with pytest.raises(RuntimeError, match="hex"):
        secret_bytes("ATLAS_ARTIFACTS_SMOKE_NOT_HEX")

    assert data_dir("smoke-trail") == Path(compose_env["ATLAS_DATA_SERVICES_ROOT"]) / "smoke-trail"


def test_compose_modules_import_and_expose_factories(compose_env: dict[str, str]) -> None:
    from deploy.compose import employees_app, mcp_app, memory_app, run_app, scheduler_app
    from deploy.compose import serve_tools_artifacts, serve_workbench, tools_artifacts_app
    from services.gateway.service import create_app as gateway_create_app

    assert callable(tools_artifacts_app.create_apps)
    for module in (memory_app, run_app, employees_app, mcp_app, scheduler_app, serve_workbench):
        assert callable(module.create_app), module.__name__
    # serve_tools_artifacts is a script entrypoint (two uvicorn servers), not a factory.
    assert callable(serve_tools_artifacts.main)
    assert callable(gateway_create_app)


def test_tools_artifacts_create_apps(compose_env: dict[str, str]) -> None:
    from deploy.compose.tools_artifacts_app import create_apps

    tools_app, artifacts_app = create_apps()
    assert isinstance(tools_app, FastAPI) and isinstance(artifacts_app, FastAPI)
    assert tools_app.title == "atlas-tools-service"
    assert artifacts_app.title == "atlas-artifacts-service"
    assert_no_interactive_docs(tools_app)
    assert_no_interactive_docs(artifacts_app)

    assert_routes(tools_app, [
        ("/health/live", "GET"),
        ("/api/v1/status", "GET"),
        ("/internal/v1/tools", "GET"),
        ("/internal/v1/tools:execute", "POST"),
        ("/internal/v1/tool-calls/{call_id}", "GET"),
        ("/internal/v1/terminal/sessions", "POST"),
        (f"/internal/v1/terminal/sessions/{SESSION_ID}/write", "POST"),
        (f"/internal/v1/terminal/sessions/{SESSION_ID}/read", "GET"),
        (f"/internal/v1/terminal/sessions/{SESSION_ID}", "DELETE"),
    ])
    assert_routes(artifacts_app, [
        ("/health/live", "GET"),
        ("/api/v1/status", "GET"),
        (f"/internal/v1/artifacts/{ARTIFACT_ID}", "GET"),
        (f"/internal/v1/workspaces/{WORKSPACE}/files/smoke/note.txt", "GET"),
        (f"/api/v1/artifacts/{ARTIFACT_ID}/preview", "POST"),
        (f"/api/v1/artifacts/{ARTIFACT_ID}/download", "POST"),
        ("/internal/v1/documents/generate", "POST"),  # P15 documents generate face
    ])

    # Deployment invariant: both routers share ONE ArtifactService per storage root.
    artifacts_owner = artifacts_app.state.artifact_service
    assert artifacts_owner is tools_app.state.tool_service.adapter.artifacts
    assert Path(compose_env["ATLAS_ARTIFACTS_STORAGE_ROOT"]).is_dir()

    with closing(client_for(tools_app)) as client:
        live = client.get("/health/live")
        assert live.status_code == 200, live.text
        listed = client.get("/internal/v1/tools")
        assert listed.status_code == 200, listed.text
        names = {tool["name"] for tool in listed.json()["tools"]}
        # ToolRegistry() projects the frozen 17-name legacy catalog by default.
        assert {"read_file", "write_file", "run_shell", "memory_search"} <= names
        assert len(names) >= 17
        status = client.get("/api/v1/status")
        assert status.status_code == 200, status.text
        assert status.json()["tools"] == len(names)

    with closing(client_for(artifacts_app)) as client:
        assert client.get("/health/live").status_code == 200
        status = client.get("/api/v1/status")
        assert status.status_code == 200, status.text
        body = status.json()
        # The synthetic preview/download secrets reached the documents owner.
        assert body["preview_configured"] is True
        assert body["download_grants_configured"] is True

        # The P15 documents generate face is mounted on the artifacts owner and
        # generates end-to-end in-process (docx goes through python-docx: no
        # LibreOffice subprocess, no network). Output must land in the synthetic
        # tmp storage root, never in the repo tree.
        generate = client.post(
            "/internal/v1/documents/generate",
            json={"kind": "docx",
                  "brief": {"title": "Smoke title", "summary": "Smoke summary."},
                  "data": {"sections": [{"heading": "One", "body": "Body text."}]}},
            headers={"X-Workspace-ID": WORKSPACE, "X-Run-ID": RUN_ID})
        assert generate.status_code == 200, generate.text
        generated = generate.json()
        assert generated["path"] == "documents/brief.docx"
        assert generated["artifact"]["artifact_id"].startswith("art_")
        assert generated["artifact"]["revision"] == 1
        store = Path(compose_env["ATLAS_ARTIFACTS_STORAGE_ROOT"])
        assert any(store.rglob("brief.docx")), f"generated document missing from {store}"


def test_tools_artifacts_fails_closed_without_download_secret(
        compose_env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    from deploy.compose.tools_artifacts_app import create_apps

    monkeypatch.delenv("ATLAS_ARTIFACTS_DOWNLOAD_SECRET")
    with pytest.raises(RuntimeError, match="ATLAS_ARTIFACTS_DOWNLOAD_SECRET"):
        create_apps()


def test_memory_app_composes_with_injected_embedding_owner(
        compose_env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    from deploy.compose import memory_app as module
    from services.memory.embeddings import FakeEmbeddingAdapter

    # The real bge-m3-int8 ONNX artifacts are not on this host: substitute the
    # OWNER's deterministic adapter so composition (DB/personality/router/status)
    # is still exercised. Only the adapter class reference is replaced.
    adapter = FakeEmbeddingAdapter(dimensions=64)

    class StubOnnxAdapter:
        @classmethod
        def from_model_dir(cls, directory: str | Path, **_kwargs: Any) -> FakeEmbeddingAdapter:
            assert str(directory) == compose_env["ATLAS_EMBEDDING_MODEL_DIR"]
            return adapter

    monkeypatch.setattr(module, "OnnxBgeM3EmbeddingAdapter", StubOnnxAdapter)
    app = module.create_app()
    assert isinstance(app, FastAPI)
    assert app.title == "atlas-memory-service"
    assert_no_interactive_docs(app)

    assert_routes(app, [
        ("/health/live", "GET"),
        ("/health/ready", "GET"),
        ("/api/v1/status", "GET"),
        ("/internal/v1/memories", "POST"),
        ("/internal/v1/memories:search", "POST"),
        ("/internal/v1/embedding-profiles", "GET"),
        ("/internal/v1/personality-documents/effective", "GET"),
        ("/internal/v1/emotion-state", "GET"),
    ])
    service = app.state.memory_service
    assert service.adapter is adapter
    try:
        with closing(client_for(app)) as client:
            status = client.get("/api/v1/status")
            assert status.status_code == 200, status.text
            body = status.json()
            assert body["service"] == "memory"
            assert body["embedding_profile_id"] == adapter.profile.profile_id
            assert body["vector_index"] == "sqlite_blob_numpy_exact"
    finally:
        service.repository.close()


def test_memory_app_fails_closed_without_embedding_model_dir(
        compose_env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    from deploy.compose.memory_app import create_app

    monkeypatch.delenv("ATLAS_EMBEDDING_MODEL_DIR")
    with pytest.raises(RuntimeError, match="ATLAS_EMBEDDING_MODEL_DIR"):
        create_app()


def test_run_app_composes_with_in_process_employees_seams(
        compose_env: dict[str, str], fake_tools_registry: list[str]) -> None:
    from deploy.compose.run_app import create_app

    app = create_app()
    assert isinstance(app, FastAPI)
    assert app.title == "atlas-run-service"
    assert_no_interactive_docs(app)

    assert_routes(app, [
        ("/health/live", "GET"),
        ("/health/ready", "GET"),
        ("/api/v1/status", "GET"),
        ("/internal/v1/runs", "POST"),
        (f"/internal/v1/runs/{RUN_ID}", "GET"),
        (f"/internal/v1/runs/{RUN_ID}/events", "GET"),
        ("/internal/v1/sessions", "GET"),
        ("/internal/v1/stats", "GET"),
        ("/internal/v1/dispatch", "POST"),
        ("/internal/v1/dispatch/flow", "POST"),
    ])
    # run README section 4 path 2: the REAL orchestrator/seams are injected; the
    # HTTP-only fallback must not be what the composed app is running on.
    service = app.state.run_service
    assert fake_tools_registry == ["http://127.0.0.1:8103"]
    assert service.dispatch.wired is True
    assert service.dispatch.dispatcher is not None
    try:
        with closing(client_for(app)) as client:
            assert client.get("/health/live").status_code == 200
            status = client.get("/api/v1/status")
            assert status.status_code == 200, status.text
            assert status.json()["dispatch_wired"] is True
    finally:
        service.dispatch.dispatcher.repository.close()
        service.repository.close()


def test_employees_app_composes_seeded_roster(
        compose_env: dict[str, str], fake_tools_registry: list[str]) -> None:
    from deploy.compose.employees_app import create_app

    app = create_app()
    assert isinstance(app, FastAPI)
    assert app.title == "atlas-employees-service"
    assert_no_interactive_docs(app)

    assert_routes(app, [
        ("/health/live", "GET"),
        ("/health/ready", "GET"),
        ("/api/v1/status", "GET"),
        ("/api/v1/employees/health", "GET"),
        ("/api/v1/employees/cards", "GET"),
        ("/api/v1/employees/dispatch/resolve", "POST"),
        ("/api/v1/employees/runs", "POST"),
    ])
    assert fake_tools_registry == ["http://127.0.0.1:8103"]
    orchestrator = app.state.employee_orchestrator
    try:
        with closing(client_for(app)) as client:
            health = client.get("/api/v1/employees/health")
            assert health.status_code == 200, health.text
            # seed_fixed_roster ran during composition (5 fixed employees).
            assert health.json()["employees"] == 5
            cards = client.get("/api/v1/employees/cards")
            assert cards.status_code == 200, cards.text
            assert len(cards.json()) == 5
    finally:
        orchestrator.repository.close()


def test_scheduler_app_composes_without_starting_poller(compose_env: dict[str, str]) -> None:
    from deploy.compose.scheduler_app import create_app

    app = create_app()
    assert isinstance(app, FastAPI)
    assert app.title == "atlas-scheduler-service"
    assert_no_interactive_docs(app)

    assert_routes(app, [
        ("/health/live", "GET"),
        ("/health/ready", "GET"),
        ("/api/v1/status", "GET"),
        ("/api/v1/scheduler/board", "GET"),
        ("/api/v1/scheduler/schedules", "POST"),
        ("/api/v1/scheduler/occurrences", "GET"),
        ("/api/v1/scheduler/events", "GET"),
        ("/api/v1/scheduler/start", "POST"),
        ("/api/v1/scheduler/poll", "POST"),
    ])
    service = app.state.scheduler_service
    # Lifespan never entered => the poller task was NOT started.
    assert service._running is False
    assert service._poller is None
    try:
        with closing(client_for(app)) as client:
            assert client.get("/health/live").status_code == 200
            board = client.get("/api/v1/scheduler/board")
            assert board.status_code == 200, board.text
    finally:
        service.repository.close()


def test_mcp_app_composes_zero_server_wave1(compose_env: dict[str, str]) -> None:
    from deploy.compose.mcp_app import create_app

    app = create_app()
    assert isinstance(app, FastAPI)
    assert app.title == "atlas-mcp-service"
    assert_no_interactive_docs(app)

    assert_routes(app, [
        ("/health/live", "GET"),
        ("/health/ready", "GET"),
        ("/api/v1/status", "GET"),
        ("/internal/v1/mcp/tools", "GET"),
        ("/internal/v1/mcp/discover", "POST"),
        ("/internal/v1/mcp/call", "POST"),
    ])
    assert app.state.mcp_router._providers == {}
    with closing(client_for(app)) as client:
        ready = client.get("/health/ready")
        assert ready.status_code == 200, ready.text
        assert ready.json()["status"] == "ready"
        assert "no MCP servers configured" in ready.json()["note"]
        tools = client.get("/internal/v1/mcp/tools")
        assert tools.status_code == 200
        assert tools.json() == {"tools": []}


# ---------------------------------------------------------------------- gateway
def test_gateway_app_registers_full_route_surface(
        gateway_app: tuple[FastAPI, list[httpx.Request]]) -> None:
    app, _calls = gateway_app
    assert isinstance(app, FastAPI)
    assert app.title == "atlas-gateway"
    assert_no_interactive_docs(app)

    assert_routes(app, [
        ("/health/live", "GET"),
        ("/health/ready", "GET"),
        ("/api/v1/status", "GET"),
        # runs
        ("/api/v1/runs", "POST"),
        (f"/api/v1/runs/{RUN_ID}", "GET"),
        (f"/api/v1/runs/{RUN_ID}/events", "GET"),
        (f"/api/v1/runs/{RUN_ID}/cancel", "POST"),
        (f"/api/v1/runs/{RUN_ID}/recover", "POST"),
        # tools
        ("/api/v1/tools:execute", "POST"),
        (f"/api/v1/tool-calls/{CALL_ID}", "GET"),
        (f"/api/v1/tool-approvals/{CALL_ID}:approve", "POST"),
        # memory / artifacts / documents
        ("/api/v1/memories", "POST"),
        (f"/api/v1/memories/{CALL_ID}", "GET"),
        (f"/api/v1/artifacts/{ARTIFACT_ID}/preview", "POST"),
        (f"/api/v1/artifacts/{ARTIFACT_ID}/download", "POST"),
        ("/api/v1/documents/generate", "POST"),
        ("/internal/v1/documents/generate", "POST"),
        # skills / voice / employees faces
        ("/api/v1/skills", "GET"),
        (f"/api/v1/skills/{SKILL_NAME}", "GET"),
        (f"/api/v1/skills/{SKILL_NAME}/toggle", "POST"),
        ("/api/v1/voice/status", "GET"),
        ("/internal/v1/voice/status", "GET"),
        ("/api/v1/voice/models", "GET"),
        ("/api/v1/employees/cards", "GET"),
        # undo
        ("/api/undo", "GET"),
        (f"/api/undo/{ACTION_ID}/undo", "POST"),
        (f"/api/undo/{ACTION_ID}/redo", "POST"),
        # terminal sessions proxy (P10)
        ("/internal/v1/terminal/sessions", "POST"),
        (f"/internal/v1/terminal/sessions/{SESSION_ID}/read", "GET"),
        (f"/internal/v1/terminal/sessions/{SESSION_ID}", "DELETE"),
        # legacy shell face
        ("/", "GET"),
        ("/api/chat", "POST"),
    ])


def test_gateway_serves_health_and_undo_in_process(
        gateway_app: tuple[FastAPI, list[httpx.Request]]) -> None:
    app, calls = gateway_app
    with closing(client_for(app)) as client:
        live = client.get("/health/live")
        assert live.status_code == 200, live.text
        assert live.json()["service"] == "gateway"

        undo = client.get("/api/undo", headers=auth_headers())
        assert undo.status_code == 200, undo.text
        assert undo.json() == {"entries": []}
    # health + undo are local surfaces: no upstream traffic at all.
    assert calls == []


def test_gateway_rejects_unauthenticated_callers(
        gateway_app: tuple[FastAPI, list[httpx.Request]]) -> None:
    app, calls = gateway_app
    with closing(client_for(app, host=REMOTE)) as client:
        denied = client.get(f"/api/v1/runs/{RUN_ID}")
        assert denied.status_code == 401, denied.text
        assert denied.json()["error"]["code"] == "UNAUTHENTICATED"
    with closing(client_for(app, host=REMOTE)) as client:
        wrong = client.get(f"/api/v1/runs/{RUN_ID}",
                           headers={"Authorization": "Bearer not-the-configured-token"})
        assert wrong.status_code == 401, wrong.text
    assert calls == []


def test_gateway_fails_closed_for_unconfigured_skill_and_voice_upstreams(
        gateway_app: tuple[FastAPI, list[httpx.Request]]) -> None:
    app, calls = gateway_app
    with closing(client_for(app)) as client:
        for path in ("/api/v1/skills", "/api/v1/voice/status", "/internal/v1/voice/status",
                     "/api/v1/employees/cards"):
            response = client.get(path, headers=auth_headers())
            assert response.status_code == 503, (path, response.text)
            assert response.json()["error"]["code"] == "UPSTREAM_UNAVAILABLE", path
    assert calls == []


def test_gateway_proxy_is_sanitized_in_process(
        gateway_app: tuple[FastAPI, list[httpx.Request]]) -> None:
    app, calls = gateway_app
    with closing(client_for(app)) as client:
        response = client.get(f"/api/v1/runs/{RUN_ID}",
                              headers={**auth_headers(), "X-Request-ID": REQUEST_ID})
        assert response.status_code == 200, response.text
        assert response.json() == {"run_id": RUN_ID, "status": "running"}
        assert response.headers["x-request-id"] == REQUEST_ID

        terminal = client.post("/internal/v1/terminal/sessions", headers=auth_headers(),
                               json={"workspace_id": WORKSPACE, "cols": 80, "rows": 24})
        # Proxied to the tools owner (recorded, in-process): no shell was spawned.
        assert terminal.status_code == 200, terminal.text

    assert len(calls) == 2
    run_call, terminal_call = calls
    assert run_call.method == "GET"
    assert run_call.url.path == f"/internal/v1/runs/{RUN_ID}"
    assert run_call.url.host == "127.0.0.1" and run_call.url.port == 8102
    assert run_call.headers["x-principal-id"] == PRINCIPAL
    assert run_call.headers["x-workspace-id"] == WORKSPACE
    assert run_call.headers["x-request-id"] == REQUEST_ID
    # The gateway is the auth boundary: client credentials never travel upstream.
    assert "authorization" not in run_call.headers

    assert terminal_call.method == "POST"
    assert terminal_call.url.path == "/internal/v1/terminal/sessions"
    assert terminal_call.url.host == "127.0.0.1" and terminal_call.url.port == 8103


def test_gateway_invalid_config_composes_but_reports_not_ready() -> None:
    from services.gateway.service import create_app

    calls, factory = record_transport(lambda request: httpx.Response(200, json={"ok": True}))
    app = create_app(env={"ATLAS_GATEWAY_TOKEN": GATEWAY_TOKEN,
                          "ATLAS_GATEWAY_SMOKE_NOT_A_FIELD": "x"},
                     transport_factory=factory)
    assert isinstance(app, FastAPI)
    assert_route(app, "/api/v1/runs", "POST")
    with closing(client_for(app)) as client:
        live = client.get("/health/live")
        assert live.status_code == 200
        ready = client.get("/health/ready")
        # Invalid config is surfaced, never silently accepted.
        assert ready.status_code == 503, ready.text
        assert ready.json()["status"] == "not_ready"
    assert calls == []


# --------------------------------------------------- owner surfaces not wrapped
def test_unwrapped_owner_apps_compose_in_process(tmp_path: Path) -> None:
    """deploy/compose has no model/voice/skills wrapper yet (MCP is ``mcp_app``).

    The model, voice and skills OWNER factories those wrappers would instantiate
    are composed here with injected seams: no network, no audio model load, no
    port bind.
    """
    from services.model.service import create_app as model_app
    from services.skills.manager import SkillManager
    from services.skills.router import create_router as skills_router
    from services.voice.service import create_app as voice_app

    model = model_app()
    assert model.title == "atlas-model-service"
    assert_routes(model, [("/health/live", "GET"), ("/health/ready", "GET"),
                          ("/api/v1/models", "GET"), ("/api/v1/chat/stream", "POST"),
                          ("/api/v1/provider", "GET")])
    with closing(client_for(model)) as client:
        provider = client.get("/api/v1/provider")
        assert provider.status_code == 200, provider.text  # local config projection only

    voice = voice_app(asr=SimpleNamespace(), tts=SimpleNamespace(),
                      brain=SimpleNamespace(token=""))
    assert voice.title == "atlas-voice-service"
    assert_routes(voice, [("/health/live", "GET"), ("/health/ready", "GET"),
                          ("/", "GET"), ("/ws/voice-media", None)])
    with closing(client_for(voice)) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/health/ready").json()["status"] == "no_token"

    skills = FastAPI(title="atlas-skills-owner", docs_url=None, redoc_url=None, openapi_url=None)
    skills.include_router(skills_router(SkillManager(tmp_path / "skills")))
    assert_routes(skills, [("/health/live", "GET"), ("/internal/v1/skills", "GET"),
                           (f"/internal/v1/skills/{SKILL_NAME}", "GET"),
                           (f"/internal/v1/skills/{SKILL_NAME}/toggle", "POST")])
    with closing(client_for(skills)) as client:
        assert client.get("/health/live").status_code == 200


# -------------------------------------------------------------------- workbench
def test_workbench_app_composes_proxy_and_static_surface(
        compose_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from deploy.compose import serve_workbench as module

    dist = tmp_path / "web-dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>smoke</title>", encoding="utf-8")
    monkeypatch.setattr(module, "TOKEN", "smoke-workbench-token")
    monkeypatch.setattr(module, "DIST", dist)

    app = module.create_app()
    assert isinstance(app, FastAPI)
    assert app.title == "atlas-workbench-server"
    assert_no_interactive_docs(app)
    registered = route_paths(app)
    assert {"/api/{path:path}", "/internal/{path:path}", "/status"} <= registered
    assert_route(app, "/api/v1/runs", "POST")  # proxy catches every API verb
    assert_route(app, "/internal/v1/tools", "GET")

    with closing(client_for(app)) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/health/ready").json()["status"] == "ready"
        # Basic-auth gate answers BEFORE any proxying: no gateway call, no socket.
        denied = client.get("/api/v1/runs")
        assert denied.status_code == 401, denied.text
        assert denied.headers["www-authenticate"].startswith("Basic")


def test_workbench_app_fails_closed_without_token_or_dist(
        compose_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from deploy.compose import serve_workbench as module

    dist = tmp_path / "web-dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html>", encoding="utf-8")

    monkeypatch.setattr(module, "TOKEN", "")
    monkeypatch.setattr(module, "DIST", dist)
    with pytest.raises(RuntimeError, match="ATLAS_GATEWAY_TOKEN"):
        module.create_app()

    monkeypatch.setattr(module, "TOKEN", "smoke-workbench-token")
    monkeypatch.setattr(module, "DIST", tmp_path / "missing-dist")
    with pytest.raises(RuntimeError, match="web/dist"):
        module.create_app()