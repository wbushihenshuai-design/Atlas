"""Gateway undo recording over a fake in-memory artifacts backend: no network.

Covers the three layers added in ``services/gateway/undo_record.py``:

- sync core: ``capture_before``/``record_write`` register a real undoable entry (undo
  restores the before bytes, redo re-applies the after bytes) and propagate contract
  failures;
- best-effort: ``try_record_write``/``async_record_write``/``async_capture_before``
  swallow recording failures, leaving the already-applied write untouched;
- async bridge: an async request callable is bridged into the sync ``HttpArtifactStore``
  transport, the sync core runs in a threadpool (the loop keeps ticking while a
  deliberately blocking transport is in flight, and transport calls happen off the loop
  thread), and calling a bridged transport on the loop thread refuses immediately
  instead of deadlocking.

Every byte goes through the in-memory fake backend (its routes mirror
``services/artifacts/router.py`` file semantics), so no proxy/network is involved.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from services.artifacts.models import ArtifactError
from services.gateway.undo_record import (
    async_capture_before,
    async_record_write,
    build_store,
    capture_before,
    record_write,
    sync_request_bridge,
    try_record_write,
)
from services.undo import UndoLog
from services.undo.http_artifacts import HttpArtifactStore

WORKSPACE_ID = "ws_019b0000-0000-7000-8000-000000000002"
RUN_ID = "run_019b0000-0000-7000-8000-000000000003"
BASE_URL = "http://artifacts.test"

BEFORE = b"before-bytes\n"
AFTER = b"after-bytes\n"
EXTERNAL = b"external-edit\n"

FILE_FIELDS = ("workspace_id", "path", "media_type", "size_bytes", "sha256", "revision", "etag")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def files_url(path: str) -> str:
    return f"{BASE_URL}/internal/v1/workspaces/{WORKSPACE_ID}/files/{path}"


# ------------------------------------------------------------------- fake wire
@dataclass
class RecordedRequest:
    method: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    content: Optional[bytes] = None
    thread_name: str = ""


@dataclass
class FakeResponse:
    status_code: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def content(self) -> bytes:
        return self.body

    @property
    def text(self) -> str:
        return self.body.decode("utf-8")


def _json_response(status: int, payload: Any, *, etag: Optional[str] = None) -> FakeResponse:
    headers = {"Content-Type": "application/json"}
    if etag:
        headers["ETag"] = etag
    return FakeResponse(status, json.dumps(payload).encode("utf-8"), headers)


def _error_response(status: int, code: str, message: str,
                    details: Optional[dict[str, Any]] = None) -> FakeResponse:
    error: dict[str, Any] = {"code": code, "message": message, "retryable": False}
    if details:
        error["details"] = details
    return _json_response(status, {"error": error})


def _file_dto(node: dict[str, Any]) -> dict[str, Any]:
    return {name: node[name] for name in FILE_FIELDS}


def _split_files_route(url_path: str) -> tuple[str, str]:
    prefix = "/internal/v1/workspaces/"
    assert url_path.startswith(prefix), url_path
    workspace_id, separator, file_path = url_path[len(prefix):].partition("/files/")
    assert separator, url_path
    return unquote(workspace_id), unquote(file_path)


class FakeArtifactsBackend:
    """In-memory stand-in for the artifacts owner's workspace-file routes."""

    def __init__(self) -> None:
        self.nodes: dict[tuple[str, str], dict[str, Any]] = {}
        # Tombstones keep the revision watermark: recreation never reuses revisions.
        self.tombstones: dict[tuple[str, str], dict[str, Any]] = {}
        self.requests: list[RecordedRequest] = []
        self.failure: Optional[BaseException] = None

    # ------------------------------------------------------------------ routes
    def handle(self, method: str, url: str, *, headers: Optional[dict[str, str]] = None,
               content: Optional[bytes] = None) -> FakeResponse:
        normalized = {str(key).lower(): str(value) for key, value in (headers or {}).items()}
        self.requests.append(RecordedRequest(method, url, normalized, content,
                                            threading.current_thread().name))
        if self.failure is not None:
            raise self.failure
        parsed = urlsplit(url)
        workspace_id, file_path = _split_files_route(parsed.path)
        wanted_content = parse_qs(parsed.query).get("content") == ["true"]
        if method == "GET":
            return self._get(workspace_id, file_path, content_wanted=wanted_content)
        if method == "PUT":
            return self._put(normalized, workspace_id, file_path, content or b"")
        if method == "DELETE":
            return self._delete(normalized, workspace_id, file_path)
        return _error_response(405, "VALIDATION_FAILED", "method not allowed")

    def _get(self, workspace_id: str, file_path: str, *, content_wanted: bool) -> FakeResponse:
        node = self.nodes.get((workspace_id, file_path))
        if node is None:
            return _error_response(404, "NOT_FOUND", "workspace path does not exist")
        if content_wanted:
            return FakeResponse(200, node["content"],
                                {"Content-Type": node["media_type"], "ETag": node["etag"]})
        return _json_response(200, _file_dto(node), etag=node["etag"])

    def _put(self, headers: dict[str, str], workspace_id: str, file_path: str,
             data: bytes) -> FakeResponse:
        if not headers.get("x-run-id"):
            return _error_response(400, "VALIDATION_FAILED",
                                   "X-Run-ID context header is required for writes")
        node = self.nodes.get((workspace_id, file_path))
        current = _file_dto(node) if node is not None else None
        if node is not None and "if-match" not in headers and headers.get("if-none-match") != "*":
            return _error_response(409, "REVISION_CONFLICT",
                                   "overwriting a file requires If-Match", {"current": current})
        if headers.get("if-none-match") == "*" and node is not None:
            return _error_response(409, "REVISION_CONFLICT", "destination already exists",
                                   {"current": current})
        if "if-match" in headers and (node is None or headers["if-match"] != node["etag"]):
            return _error_response(409, "REVISION_CONFLICT",
                                   "ETag does not match the current revision", {"current": current})
        digest = sha256(data)
        previous = node if node is not None else self.tombstones.get((workspace_id, file_path))
        revision = 1 if previous is None else previous["revision"] + 1
        written = {
            "workspace_id": workspace_id, "path": file_path,
            "media_type": headers.get("content-type", "application/octet-stream").split(";")[0],
            "size_bytes": len(data), "sha256": digest, "revision": revision,
            "etag": f'"{revision}-{digest}"', "content": data,
            "updated_by_run_id": headers["x-run-id"],
        }
        self.nodes[(workspace_id, file_path)] = written
        self.tombstones.pop((workspace_id, file_path), None)
        return _json_response(201 if revision == 1 else 200, {"file": _file_dto(written)},
                              etag=written["etag"])

    def _delete(self, headers: dict[str, str], workspace_id: str, file_path: str) -> FakeResponse:
        if not headers.get("x-run-id"):
            return _error_response(400, "VALIDATION_FAILED",
                                   "X-Run-ID context header is required for writes")
        if "if-match" not in headers:
            return _error_response(428, "PRECONDITION_REQUIRED", "If-Match is required for deletion")
        node = self.nodes.get((workspace_id, file_path))
        if node is None:
            return _error_response(404, "NOT_FOUND", "workspace path does not exist")
        if headers["if-match"] != node["etag"]:
            return _error_response(409, "REVISION_CONFLICT",
                                   "ETag does not match the current revision",
                                   {"current": _file_dto(node)})
        revision = node["revision"] + 1
        self.tombstones[(workspace_id, file_path)] = {"revision": revision}
        del self.nodes[(workspace_id, file_path)]
        return _json_response(200, {"deleted": True, "revision": revision})

    # ----------------------------------------------------------------- helpers
    def node(self, path: str) -> dict[str, Any]:
        return self.nodes[(WORKSPACE_ID, path)]

    def content(self, path: str) -> bytes:
        return self.node(path)["content"]

    def last(self) -> RecordedRequest:
        return self.requests[-1]


class SyncTransport:
    """Synchronous artifacts transport (the bridge's non-awaitable shape)."""

    def __init__(self, backend: FakeArtifactsBackend, *, delay: float = 0.0) -> None:
        self.backend = backend
        self.delay = delay

    def __call__(self, method: str, url: str, *, headers: Optional[dict[str, str]] = None,
                 content: Optional[bytes] = None) -> FakeResponse:
        if self.delay:
            time.sleep(self.delay)
        return self.backend.handle(method, url, headers=headers, content=content)


class AsyncTransport:
    """Async artifacts client (the shape of ``UpstreamClient.request``)."""

    def __init__(self, backend: FakeArtifactsBackend, *, delay: float = 0.0) -> None:
        self.backend = backend
        self.delay = delay

    async def __call__(self, method: str, url: str, *, headers: Optional[dict[str, str]] = None,
                       content: Optional[bytes] = None) -> FakeResponse:
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.backend.handle(method, url, headers=headers, content=content)


class UpstreamClientLike:
    """Object shape of ``services/gateway/upstream.py::UpstreamClient`` (async .request)."""

    def __init__(self, backend: FakeArtifactsBackend) -> None:
        self.backend = backend
        self.calls: list[str] = []

    async def request(self, method: str, url: str, *, headers: Optional[dict[str, str]] = None,
                      content: Optional[bytes] = None, json_body: Any = None,
                      params: Any = None, deadline_at: Optional[str] = None) -> FakeResponse:
        self.calls.append(method)
        return self.backend.handle(method, url, headers=headers, content=content)


# --------------------------------------------------------------------- helpers
def make_store(transport: Any) -> HttpArtifactStore:
    return HttpArtifactStore(BASE_URL, transport)


def seed(backend: FakeArtifactsBackend, path: str, data: bytes,
         media_type: str = "text/plain") -> dict[str, Any]:
    digest = sha256(data)
    node = {"workspace_id": WORKSPACE_ID, "path": path, "media_type": media_type,
            "size_bytes": len(data), "sha256": digest, "revision": 1,
            "etag": f'"1-{digest}"', "content": data, "updated_by_run_id": RUN_ID}
    backend.nodes[(WORKSPACE_ID, path)] = node
    return node


def apply_write(store: HttpArtifactStore, path: str, data: bytes, **kwargs: Any) -> dict[str, Any]:
    """The gateway's own write (already applied before undo recording happens)."""
    return store.put_bytes(WORKSPACE_ID, path, data, run_id=RUN_ID, **kwargs)


def meta(data: Optional[bytes]) -> Optional[dict[str, Any]]:
    if data is None:
        return None
    return {"sha256": sha256(data), "size_bytes": len(data)}


# ------------------------------------------------------------------ sync layer
def test_capture_before_returns_bytes_or_none():
    backend = FakeArtifactsBackend()
    store = make_store(SyncTransport(backend))

    assert capture_before(store, WORKSPACE_ID, "docs/a.txt") is None
    seeded = seed(backend, "docs/a.txt", BEFORE)
    assert capture_before(store, WORKSPACE_ID, "docs/a.txt") == BEFORE
    store.delete_path(WORKSPACE_ID, "docs/a.txt", run_id=RUN_ID, if_match=seeded["etag"])
    assert capture_before(store, WORKSPACE_ID, "docs/a.txt") is None


def test_record_write_registers_undoable_entry_and_round_trips():
    backend = FakeArtifactsBackend()
    store = make_store(SyncTransport(backend))
    seeded = seed(backend, "docs/a.txt", BEFORE)
    log = UndoLog()

    before = capture_before(store, WORKSPACE_ID, "docs/a.txt")
    assert before == BEFORE
    apply_write(store, "docs/a.txt", AFTER, if_match=seeded["etag"])

    action_id = record_write(log, store, WORKSPACE_ID, RUN_ID, "docs/a.txt", before, AFTER)

    assert action_id.startswith("undo_")
    row = log.list(WORKSPACE_ID)[0]
    assert row["action_id"] == action_id
    assert row["workspace_id"] == WORKSPACE_ID
    assert row["run_id"] == RUN_ID
    assert row["kind"] == "artifact.file_write"
    assert row["target"] == "docs/a.txt"
    assert row["before"] == meta(BEFORE)
    assert row["after"] == meta(AFTER)
    assert row["undone"] is False

    assert log.undo(action_id, WORKSPACE_ID)["undone"] is True
    assert backend.content("docs/a.txt") == BEFORE
    assert log.redo(action_id, WORKSPACE_ID)["undone"] is False
    assert backend.content("docs/a.txt") == AFTER


def test_record_write_propagates_contract_failures():
    backend = FakeArtifactsBackend()
    store = make_store(SyncTransport(backend))
    seed(backend, "docs/a.txt", AFTER)
    log = UndoLog()

    with pytest.raises(ArtifactError) as caught:
        record_write(log, store, WORKSPACE_ID, RUN_ID, "docs/a.txt", None, b"different-bytes")
    assert caught.value.code == "REVISION_CONFLICT"
    assert log.list(WORKSPACE_ID) == []


def test_try_record_write_swallows_recording_failures():
    backend = FakeArtifactsBackend()
    store = make_store(SyncTransport(backend))
    seed(backend, "docs/a.txt", AFTER)
    log = UndoLog()

    # Path does not hold the recorded after-content: the entry is refused, not raised.
    assert try_record_write(log, store, WORKSPACE_ID, RUN_ID, "docs/a.txt",
                            None, b"different-bytes") is None
    # Unreachable artifacts upstream is equally best-effort.
    broken = FakeArtifactsBackend()
    broken.failure = ConnectionError("artifacts upstream is down")
    assert try_record_write(log, make_store(SyncTransport(broken)), WORKSPACE_ID, RUN_ID,
                            "docs/a.txt", BEFORE, AFTER) is None
    assert log.list(WORKSPACE_ID) == []


def test_try_record_write_of_creation_tombstones_on_undo():
    backend = FakeArtifactsBackend()
    store = make_store(SyncTransport(backend))
    log = UndoLog()
    apply_write(store, "new.txt", AFTER, if_none_match="*")

    action_id = try_record_write(log, store, WORKSPACE_ID, RUN_ID, "new.txt", None, AFTER)
    assert action_id is not None
    assert log.list(WORKSPACE_ID)[0]["before"] is None

    log.undo(action_id, WORKSPACE_ID)
    with pytest.raises(ArtifactError) as caught:
        store.read_file(WORKSPACE_ID, "new.txt")
    assert caught.value.code == "NOT_FOUND"

    log.redo(action_id, WORKSPACE_ID)
    assert backend.content("new.txt") == AFTER


# ---------------------------------------------------------------- async bridge
def test_build_store_forwards_injected_context_headers():
    backend = FakeArtifactsBackend()
    seed(backend, "docs/a.txt", BEFORE)
    principal = "usr_019b0000-0000-7000-8000-000000000001"

    async def scenario():
        store = build_store(AsyncTransport(backend), BASE_URL,
                            headers={"X-Principal-ID": principal})
        return await asyncio.to_thread(store.stat_path, WORKSPACE_ID, "docs/a.txt")

    node = asyncio.run(scenario())
    assert node["sha256"] == sha256(BEFORE)
    assert backend.last().headers["x-principal-id"] == principal


def test_bridge_refuses_to_run_on_the_event_loop_thread():
    backend = FakeArtifactsBackend()
    seed(backend, "docs/a.txt", BEFORE)

    async def scenario():
        request = AsyncTransport(backend)
        bridge = sync_request_bridge(request, asyncio.get_running_loop())
        with pytest.raises(RuntimeError, match="off the event loop thread"):
            bridge("GET", files_url("docs/a.txt"))
        # Through HttpArtifactStore the same refusal is a loud, retryable contract error.
        store = build_store(request, BASE_URL)
        with pytest.raises(ArtifactError) as caught:
            store.stat_path(WORKSPACE_ID, "docs/a.txt")
        return caught.value.code, caught.value.details.get("transport_error")

    code, transport_error = asyncio.run(scenario())
    assert code == "UPSTREAM_UNAVAILABLE"
    assert transport_error == "RuntimeError"


def test_async_capture_before_reports_absent_path_as_captured_none():
    backend = FakeArtifactsBackend()

    async def scenario():
        return await async_capture_before(AsyncTransport(backend), base_url=BASE_URL,
                                          workspace_id=WORKSPACE_ID, path="new.txt")

    snapshot = asyncio.run(scenario())
    assert snapshot.captured is True
    assert snapshot.content is None


def test_async_capture_before_reports_failure_as_uncaptured():
    backend = FakeArtifactsBackend()
    seed(backend, "docs/a.txt", BEFORE)
    backend.failure = ConnectionError("artifacts upstream is down")

    async def scenario():
        return await async_capture_before(AsyncTransport(backend), base_url=BASE_URL,
                                          workspace_id=WORKSPACE_ID, path="docs/a.txt")

    snapshot = asyncio.run(scenario())
    # An unknown before-state must never be recorded as "the file was absent".
    assert snapshot.captured is False
    assert snapshot.content is None


class ThreadProbeLog(UndoLog):
    """UndoLog that records which thread the sync recording core ran on."""

    def __init__(self) -> None:
        super().__init__()
        self.record_threads: list[str] = []

    def record(self, entry, *, inverse=None, forward=None) -> str:
        self.record_threads.append(threading.current_thread().name)
        return super().record(entry, inverse=inverse, forward=forward)


def test_async_record_write_records_through_async_request_callable():
    backend = FakeArtifactsBackend()
    seed(backend, "docs/a.txt", BEFORE)
    log = ThreadProbeLog()
    main_thread = threading.current_thread().name

    async def scenario():
        request = AsyncTransport(backend)
        snapshot = await async_capture_before(request, base_url=BASE_URL,
                                              workspace_id=WORKSPACE_ID, path="docs/a.txt")
        assert snapshot.captured is True
        assert snapshot.content == BEFORE
        # The gateway's own write, through the same async request callable.
        etag = backend.node("docs/a.txt")["etag"]
        written = await request("PUT", files_url("docs/a.txt"),
                                headers={"X-Run-ID": RUN_ID, "If-Match": etag}, content=AFTER)
        assert written.status_code == 200
        action_id = await async_record_write(
            log, request, base_url=BASE_URL, workspace_id=WORKSPACE_ID, run_id=RUN_ID,
            path="docs/a.txt", before_bytes=snapshot.content, after_bytes=AFTER)
        # undo/redo are sync, so they must also run off-loop through the same store.
        undone = await asyncio.to_thread(log.undo, action_id, WORKSPACE_ID)
        assert undone["undone"] is True
        await asyncio.to_thread(log.redo, action_id, WORKSPACE_ID)
        return action_id

    action_id = asyncio.run(scenario())
    assert action_id is not None
    row = log.list(WORKSPACE_ID)[0]
    assert row["action_id"] == action_id
    assert row["kind"] == "artifact.file_write"
    assert row["before"] == meta(BEFORE)
    assert row["after"] == meta(AFTER)
    assert backend.content("docs/a.txt") == AFTER
    # The sync recording core ran in a threadpool thread, never on the loop thread.
    assert log.record_threads, "the sync core was never invoked"
    assert all(name != main_thread for name in log.record_threads)


def test_async_record_write_runs_in_threadpool_without_blocking_the_loop():
    backend = FakeArtifactsBackend()
    seeded = seed(backend, "docs/a.txt", BEFORE)
    store = make_store(SyncTransport(backend))
    before = capture_before(store, WORKSPACE_ID, "docs/a.txt")
    apply_write(store, "docs/a.txt", AFTER, if_match=seeded["etag"])
    log = UndoLog()
    main_thread = threading.current_thread().name
    start = len(backend.requests)

    async def scenario():
        request = SyncTransport(backend, delay=0.05)  # blocking transport, as legacy callers
        ticks = 0
        beating = True

        async def heartbeat():
            nonlocal ticks
            while beating:
                ticks += 1
                await asyncio.sleep(0.005)

        beat = asyncio.create_task(heartbeat())
        try:
            action_id = await async_record_write(
                log, request, base_url=BASE_URL, workspace_id=WORKSPACE_ID, run_id=RUN_ID,
                path="docs/a.txt", before_bytes=before, after_bytes=AFTER)
        finally:
            beating = False
            await beat
        return action_id, ticks

    action_id, ticks = asyncio.run(scenario())
    assert action_id is not None
    # The loop kept scheduling while the blocking artifact round-trip was in flight.
    assert ticks >= 2
    recorded = backend.requests[start:]
    assert recorded, "the recording path issued no artifacts request"
    assert all(item.thread_name != main_thread for item in recorded)
    assert log.list(WORKSPACE_ID)[0]["action_id"] == action_id
    assert backend.content("docs/a.txt") == AFTER


def test_async_record_write_swallows_conflict_and_leaves_write_intact():
    backend = FakeArtifactsBackend()
    seeded = seed(backend, "docs/a.txt", BEFORE)
    store = make_store(SyncTransport(backend))
    before = capture_before(store, WORKSPACE_ID, "docs/a.txt")
    apply_write(store, "docs/a.txt", AFTER, if_match=seeded["etag"])
    # A concurrent writer lands on top of the gateway write before recording happens.
    apply_write(store, "docs/a.txt", EXTERNAL, if_match=backend.node("docs/a.txt")["etag"])
    log = UndoLog()

    async def scenario():
        return await async_record_write(
            log, AsyncTransport(backend), base_url=BASE_URL, workspace_id=WORKSPACE_ID,
            run_id=RUN_ID, path="docs/a.txt", before_bytes=before, after_bytes=AFTER)

    assert asyncio.run(scenario()) is None
    assert log.list(WORKSPACE_ID) == []
    assert backend.content("docs/a.txt") == EXTERNAL


def test_async_record_write_swallows_transport_failure():
    backend = FakeArtifactsBackend()
    seeded = seed(backend, "docs/a.txt", BEFORE)
    store = make_store(SyncTransport(backend))
    apply_write(store, "docs/a.txt", AFTER, if_match=seeded["etag"])
    backend.failure = ConnectionError("artifacts upstream is down")
    log = UndoLog()

    async def scenario():
        return await async_record_write(
            log, AsyncTransport(backend), base_url=BASE_URL, workspace_id=WORKSPACE_ID,
            run_id=RUN_ID, path="docs/a.txt", before_bytes=BEFORE, after_bytes=AFTER)

    assert asyncio.run(scenario()) is None
    assert log.list(WORKSPACE_ID) == []
    assert backend.content("docs/a.txt") == AFTER


def test_async_record_write_returns_none_when_configuration_is_invalid():
    log = UndoLog()

    async def scenario():
        return await async_record_write(
            log, object(), base_url=BASE_URL, workspace_id=WORKSPACE_ID, run_id=RUN_ID,
            path="docs/a.txt", before_bytes=None, after_bytes=AFTER)

    assert asyncio.run(scenario()) is None
    assert log.list(WORKSPACE_ID) == []


def test_async_record_write_accepts_an_upstream_client_object():
    """The production injection is ``UpstreamClient`` itself (async ``.request``)."""
    backend = FakeArtifactsBackend()
    seeded = seed(backend, "docs/a.txt", BEFORE)
    store = make_store(SyncTransport(backend))
    before = capture_before(store, WORKSPACE_ID, "docs/a.txt")
    apply_write(store, "docs/a.txt", AFTER, if_match=seeded["etag"])
    log = UndoLog()
    upstream = UpstreamClientLike(backend)

    async def scenario():
        return await async_record_write(
            log, upstream, base_url=BASE_URL, workspace_id=WORKSPACE_ID, run_id=RUN_ID,
            path="docs/a.txt", before_bytes=before, after_bytes=AFTER)

    action_id = asyncio.run(scenario())
    assert action_id is not None
    assert upstream.calls == ["GET"]  # the recording core's stat_path round-trip
    assert log.list(WORKSPACE_ID)[0]["before"] == meta(BEFORE)
    assert backend.content("docs/a.txt") == AFTER