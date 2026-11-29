"""Undo recording wired into the gateway workspace-file PUT write path.

Wiring under test: ``services/gateway/v1.py::_workspace_files`` records a reversible
entry for a PUT write that carries a caller ``X-Run-ID``, using the additive bridge
``services/gateway/undo_record.py`` and the log on ``app.state.undo_log``:

- BEFORE proxying, the prior bytes are snapshotted (a post-write read would anchor
  the undo on the new bytes and record a no-op);
- AFTER the owner answers 2xx, the write is registered with before=snapshot bytes
  (only when the snapshot was genuinely captured) and after=the request body;
- every other path is untouched: GET/PATCH/DELETE never record, a PUT without
  ``X-Run-ID`` or without ``app.state.undo_log`` skips recording, and any recording
  failure is swallowed so the write response stays byte-identical.

Determinism: the artifacts owner is a programmable ``FakeUpstream`` served over an
in-process httpx ASGI transport (``support._transport_factory``) — no sockets, no
network. Proxy environment variables are sanitized per test so nothing can route a
supposedly in-process call anywhere else.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any, Optional

import httpx
import pytest

from tests.modules.gateway.support import (
    LOOPBACK_CLIENT,
    RUN,
    WORKSPACE,
    FakeUpstream,
    call,
    make_app,
)

PATH = "documents/report.txt"
URL = f"/internal/v1/workspaces/{WORKSPACE}/files/{PATH}"
FILES_PREFIX = f"/internal/v1/workspaces/{WORKSPACE}/files/"
REQUEST_ID = "req_019b0000-0000-7000-8000-000000000001"

BEFORE = b"before-bytes\n"
AFTER = b"after-bytes\n"

_PROXY_ENV_VARS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
)


@pytest.fixture(autouse=True)
def _sanitized_proxy_env(monkeypatch):
    """Keep the fake artifacts owner strictly in-process (no system proxy)."""
    for name in _PROXY_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    yield


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def content_meta(data: Optional[bytes]) -> Optional[dict[str, Any]]:
    if data is None:
        return None
    return {"sha256": sha256(data), "size_bytes": len(data)}


def _error(status: int, code: str, message: str) -> dict[str, Any]:
    return {
        "status": status,
        "json": {"error": {"code": code, "message": message, "retryable": False,
                           "request_id": REQUEST_ID}},
    }


class FakeWorkspaceFiles:
    """In-memory artifacts owner for the workspace-file wire contract.

    Serves exactly what ``services/undo/http_artifacts.py`` reads: metadata JSON on
    ``GET <path>``, bytes on ``GET <path>?content=true``, conditional writes and
    tombstoning deletes. ``fail_metadata`` makes the *metadata* read fail while the
    content download still succeeds, which is precisely the "snapshot worked,
    recording broke" case the best-effort contract must absorb.
    """

    def __init__(self) -> None:
        self.nodes: dict[str, dict[str, Any]] = {}
        # Revision watermark: never reused, exactly like the owner's tombstones.
        self.revisions: dict[str, int] = {}
        self.fail_metadata = False
        self.fail_content = False
        self.upstream = FakeUpstream()
        self.upstream.route("GET", FILES_PREFIX + "*", respond=self._get)
        self.upstream.route("PUT", FILES_PREFIX + "*", respond=self._put)
        self.upstream.route("PATCH", FILES_PREFIX + "*", respond=self._patch)
        self.upstream.route("DELETE", FILES_PREFIX + "*", respond=self._delete)

    # ------------------------------------------------------------------ seeding
    def seed(self, path: str, data: bytes, media_type: str = "text/plain") -> str:
        """Create the pre-write state and return its ETag."""
        self.revisions[path] = 1
        self.nodes[path] = {"content": data, "media_type": media_type}
        return self.etag(path)

    # ----------------------------------------------------------------- lookups
    @property
    def url(self) -> str:
        return self.upstream.url

    def requests(self) -> list[dict[str, Any]]:
        return list(self.upstream.requests)

    def methods(self) -> list[str]:
        return [record["method"] for record in self.upstream.requests]

    def etag(self, path: str) -> str:
        node = self.nodes[path]
        return f'"{self.revisions[path]}-{sha256(node["content"])}"'

    def dto(self, path: str) -> dict[str, Any]:
        node = self.nodes[path]
        return {
            "workspace_id": WORKSPACE, "path": path, "media_type": node["media_type"],
            "size_bytes": len(node["content"]), "sha256": sha256(node["content"]),
            "revision": self.revisions[path], "etag": self.etag(path),
        }

    def content(self, path: str) -> bytes:
        return self.nodes[path]["content"]

    # -------------------------------------------------------------------- wire
    def _get(self, record: dict[str, Any]) -> dict[str, Any]:
        path = _relative(record["path"])
        node = self.nodes.get(path)
        if record["query"].get("content") == ["true"]:
            if self.fail_content:
                return _error(500, "INTERNAL", "workspace content unavailable")
            if node is None:
                return _error(404, "NOT_FOUND", "workspace path does not exist")
            return {"status": 200, "body": node["content"],
                    "headers": {"Content-Type": node["media_type"], "ETag": self.etag(path)}}
        if self.fail_metadata:
            return _error(500, "INTERNAL", "workspace metadata unavailable")
        if node is None:
            return _error(404, "NOT_FOUND", "workspace path does not exist")
        return {"status": 200, "json": self.dto(path), "headers": {"ETag": self.etag(path)}}

    def _put(self, record: dict[str, Any]) -> dict[str, Any]:
        path = _relative(record["path"])
        headers = record["headers"]
        node = self.nodes.get(path)
        if_match = headers.get("if-match")
        if if_match is not None and (node is None or if_match != self.etag(path)):
            return _error(409, "REVISION_CONFLICT", "ETag does not match the current revision")
        if headers.get("if-none-match") == "*" and node is not None:
            return _error(409, "REVISION_CONFLICT", "destination already exists")
        media_type = (headers.get("content-type") or "text/plain").split(";")[0].strip().lower()
        self.revisions[path] = self.revisions.get(path, 0) + 1
        self.nodes[path] = {"content": record["body"], "media_type": media_type or "text/plain"}
        return {"status": 201 if self.revisions[path] == 1 else 200,
                "json": {"file": self.dto(path)}, "headers": {"ETag": self.etag(path)}}

    def _patch(self, record: dict[str, Any]) -> dict[str, Any]:
        path = _relative(record["path"])
        if path not in self.nodes:
            return _error(404, "NOT_FOUND", "workspace path does not exist")
        body = json.loads(record["body"] or b"{}")
        old = str(body.get("old_string", ""))
        new = str(body.get("new_string", ""))
        node = self.nodes[path]
        self.revisions[path] += 1
        self.nodes[path] = {
            "content": node["content"].replace(old.encode("utf-8"), new.encode("utf-8"), 1),
            "media_type": node["media_type"],
        }
        return {"status": 200, "json": {"file": self.dto(path)},
                "headers": {"ETag": self.etag(path)}}

    def _delete(self, record: dict[str, Any]) -> dict[str, Any]:
        path = _relative(record["path"])
        if_match = record["headers"].get("if-match")
        node = self.nodes.get(path)
        if node is None:
            return _error(404, "NOT_FOUND", "workspace path does not exist")
        if if_match != self.etag(path):
            return _error(409, "REVISION_CONFLICT", "ETag does not match the current revision")
        self.revisions[path] += 1
        del self.nodes[path]
        return {"status": 200, "json": {"deleted": True, "revision": self.revisions[path]}}


def _relative(url_path: str) -> str:
    assert url_path.startswith(FILES_PREFIX), url_path
    return url_path[len(FILES_PREFIX):]


def _app(files: FakeWorkspaceFiles):
    return make_app(artifacts_url=files.url)


def _headers(*, run_id: Optional[str] = RUN, if_match: Optional[str] = None,
             if_none_match: Optional[str] = None,
             content_type: str = "text/plain") -> dict[str, str]:
    headers = {"Content-Type": content_type, "X-Request-ID": REQUEST_ID}
    if run_id:
        headers["X-Run-ID"] = run_id
    if if_match is not None:
        headers["If-Match"] = if_match
    if if_none_match is not None:
        headers["If-None-Match"] = if_none_match
    return headers


async def _acall(app, method: str, path: str, **kwargs: Any) -> httpx.Response:
    transport = httpx.ASGITransport(app=app, client=LOOPBACK_CLIENT, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://gateway", trust_env=False) as client:
        return await client.request(method, path, **kwargs)


# ------------------------------------------------------------------ recording
def test_put_records_undoable_entry_with_before_and_after_bytes():
    files = FakeWorkspaceFiles()
    seeded = files.seed(PATH, BEFORE)
    app = _app(files)
    log = app.state.undo_log

    response = call(app, "PUT", URL, content=AFTER, headers=_headers(if_match=seeded))

    assert response.status_code == 200
    assert files.content(PATH) == AFTER

    entries = log.list(WORKSPACE)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["action_id"].startswith("undo_")
    assert entry["workspace_id"] == WORKSPACE
    assert entry["run_id"] == RUN
    assert entry["kind"] == "artifact.file_write"
    assert entry["target"] == PATH
    assert entry["before"] == content_meta(BEFORE)
    assert entry["after"] == content_meta(AFTER)
    assert entry["undone"] is False

    # BEFORE-snapshot, the write, then the recording probe — in that order. Proves the
    # capture really preceded the write (a later read would anchor a no-op undo).
    wire = [(record["method"], bool(record["query"].get("content")))
            for record in files.requests()]
    assert wire == [("GET", True), ("PUT", False), ("GET", False)]


def test_recorded_entry_undoes_and_redoes_against_the_same_upstream():
    files = FakeWorkspaceFiles()
    seeded = files.seed(PATH, BEFORE)
    app = _app(files)
    log = app.state.undo_log

    async def scenario():
        response = await _acall(app, "PUT", URL, content=AFTER, headers=_headers(if_match=seeded))
        assert response.status_code == 200
        entry = log.list(WORKSPACE)[0]
        # UndoLog.undo()/redo() are sync and the inverse talks to the same artifacts
        # upstream, so they must run off the loop the recording store was built on.
        undone = await asyncio.to_thread(log.undo, entry["action_id"], WORKSPACE)
        restored = files.content(PATH)
        redone = await asyncio.to_thread(log.redo, entry["action_id"], WORKSPACE)
        return undone, restored, redone, files.content(PATH)

    undone, restored, redone, reapplied = asyncio.run(scenario())
    assert undone["undone"] is True
    assert restored == BEFORE
    assert redone["undone"] is False
    assert reapplied == AFTER


def test_creating_a_new_file_records_the_absent_before_state():
    files = FakeWorkspaceFiles()
    app = _app(files)
    log = app.state.undo_log

    response = call(app, "PUT", URL, content=AFTER, headers=_headers(if_none_match="*"))

    assert response.status_code == 201
    entries = log.list(WORKSPACE)
    assert len(entries) == 1
    # "did not exist" (content is None, captured) is recorded as a tombstoning undo.
    assert entries[0]["before"] is None
    assert entries[0]["after"] == content_meta(AFTER)


# ------------------------------------------------------------------- no-op paths
def test_get_does_not_record():
    files = FakeWorkspaceFiles()
    files.seed(PATH, BEFORE)
    app = _app(files)
    log = app.state.undo_log

    response = call(app, "GET", URL, headers={"X-Run-ID": RUN, "X-Request-ID": REQUEST_ID})

    assert response.status_code == 200
    assert response.json()["path"] == PATH
    assert log.list(WORKSPACE) == []
    assert files.methods() == ["GET"]


def test_put_without_run_id_skips_recording():
    files = FakeWorkspaceFiles()
    seeded = files.seed(PATH, BEFORE)
    app = _app(files)
    log = app.state.undo_log

    response = call(app, "PUT", URL, content=AFTER, headers=_headers(run_id=None, if_match=seeded))

    assert response.status_code == 200
    assert files.content(PATH) == AFTER
    assert log.list(WORKSPACE) == []
    # No run context -> no before-snapshot round-trip either: the write is untouched.
    assert files.methods() == ["PUT"]


def test_missing_undo_log_skips_recording():
    files = FakeWorkspaceFiles()
    seeded = files.seed(PATH, BEFORE)
    app = _app(files)
    del app.state.undo_log  # documented: absent log -> recording skipped

    response = call(app, "PUT", URL, content=AFTER, headers=_headers(if_match=seeded))

    assert response.status_code == 200
    assert files.content(PATH) == AFTER
    assert files.methods() == ["PUT"]


def test_patch_and_delete_do_not_record():
    files = FakeWorkspaceFiles()
    seeded = files.seed(PATH, BEFORE)
    app = _app(files)
    log = app.state.undo_log

    patched = call(app, "PATCH", URL, json={"old_string": "before", "new_string": "patched"},
                   headers=_headers(if_match=seeded, content_type="application/json"))
    assert patched.status_code == 200
    assert log.list(WORKSPACE) == []

    deleted = call(app, "DELETE", URL, headers=_headers(if_match=files.etag(PATH)))
    assert deleted.status_code == 200
    assert PATH not in files.nodes
    assert log.list(WORKSPACE) == []
    assert files.methods() == ["PATCH", "DELETE"]


def test_refused_write_records_nothing():
    files = FakeWorkspaceFiles()
    files.seed(PATH, BEFORE)
    app = _app(files)
    log = app.state.undo_log

    response = call(app, "PUT", URL, content=AFTER, headers=_headers(if_match='"99-stale-owner"'))

    assert response.status_code == 409
    assert log.list(WORKSPACE) == []
    assert files.content(PATH) == BEFORE
    # The before-snapshot was taken, the write was refused, and nothing re-read it.
    assert files.methods() == ["GET", "PUT"]


# --------------------------------------------------------------- best-effort
def test_recording_failure_leaves_the_write_response_unchanged():
    # Baseline: the identical write with recording disabled (no run context).
    baseline_files = FakeWorkspaceFiles()
    baseline_seed = baseline_files.seed(PATH, BEFORE)
    baseline = call(_app(baseline_files), "PUT", URL, content=AFTER,
                    headers=_headers(run_id=None, if_match=baseline_seed))
    assert baseline.status_code == 200

    # Recorded attempt: the before-snapshot succeeds, the recording probe fails (500).
    files = FakeWorkspaceFiles()
    seeded = files.seed(PATH, BEFORE)
    files.fail_metadata = True
    app = _app(files)
    log = app.state.undo_log

    response = call(app, "PUT", URL, content=AFTER, headers=_headers(if_match=seeded))

    # Byte-identical response: status, body and headers.
    assert response.status_code == baseline.status_code
    assert response.content == baseline.content
    assert dict(response.headers) == dict(baseline.headers)
    # The write landed; only the undo bookkeeping was lost.
    assert files.content(PATH) == AFTER
    assert log.list(WORKSPACE) == []


def test_failed_before_snapshot_skips_recording_instead_of_tombstoning():
    files = FakeWorkspaceFiles()
    seeded = files.seed(PATH, BEFORE)
    files.fail_content = True  # the before-state download fails: captured=False
    app = _app(files)
    log = app.state.undo_log

    response = call(app, "PUT", URL, content=AFTER, headers=_headers(if_match=seeded))

    assert response.status_code == 200
    assert files.content(PATH) == AFTER
    # An unknown before-state must never be recorded as "the path was absent"
    # (undo would then delete a file that existed) — so nothing is recorded.
    assert log.list(WORKSPACE) == []
    assert files.methods() == ["GET", "PUT"]