"""HttpArtifactStore over a fake in-memory artifacts backend: no network, no fakes
of the undo core.

The fake transport below implements the artifacts owner's file route semantics
(services/artifacts/router.py): metadata vs ``?content=true`` GET, conditional PUT
(``If-Match`` update / ``If-None-Match: *`` create / overwrite refusal / ETag
conflict 409 with ``details.current``), conditional DELETE (``If-Match`` required,
tombstone) and the ``{"error": {code, message, retryable, details}}`` envelope with
the router's status codes. Tests assert both directions of the contract:

- request side: method/URL/header forwarding (``X-Run-ID``, ``If-Match``,
  ``If-None-Match``, ``Content-Type``) and path normalization/quoting;
- response side: DTO/ETag shapes the undo bridge reads, 404 -> NOT_FOUND,
  409/412 -> REVISION_CONFLICT, transport failures -> retryable upstream codes,
  and record_file_write + undo/redo round-trips through the adapter.
"""
from __future__ import annotations

import hashlib
import inspect
import json
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from services.artifacts.models import ArtifactError
from services.artifacts.service import ArtifactService
from services.undo import UndoLog
from services.undo.artifacts import record_file_write, snapshot_file
from services.undo.http_artifacts import HttpArtifactStore

WORKSPACE_ID = "ws_019b0000-0000-7000-8000-000000000002"
RUN_ID = "run_019b0000-0000-7000-8000-000000000003"
BASE_URL = "http://artifacts.test"

BEFORE = b"before-bytes\n"
AFTER = b"after-bytes\n"
EXTERNAL = b"external-edit\n"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ------------------------------------------------------------------- fake wire
@dataclass
class RecordedRequest:
    method: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    content: Optional[bytes] = None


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
    error: dict[str, Any] = {"code": code, "message": message, "retryable": False,
                             "request_id": "req_019b0000-0000-7000-8000-00000000000f"}
    if details:
        error["details"] = details
    return _json_response(status, {"error": error})


def _file_dto(node: dict[str, Any]) -> dict[str, Any]:
    return {name: node[name] for name in ("workspace_id", "path", "media_type", "size_bytes",
                                         "sha256", "revision", "etag", "updated_by_run_id",
                                         "updated_at")}


def _split_files_route(url_path: str) -> tuple[str, str]:
    prefix = "/internal/v1/workspaces/"
    assert url_path.startswith(prefix), url_path
    workspace_id, separator, file_path = url_path[len(prefix):].partition("/files/")
    assert separator, url_path
    return unquote(workspace_id), unquote(file_path)


class FakeArtifactsBackend:
    """In-memory stand-in for the artifacts owner's file routes."""

    def __init__(self) -> None:
        self.nodes: dict[tuple[str, str], dict[str, Any]] = {}
        # Tombstones keep the revision watermark: recreation never reuses revisions.
        self.tombstones: dict[tuple[str, str], dict[str, Any]] = {}
        self.requests: list[RecordedRequest] = []

    # ---------------------------------------------------------------- transport
    def __call__(self, method: str, url: str, *, headers: Optional[dict[str, str]] = None,
                 content: Optional[bytes] = None) -> FakeResponse:
        recorded = RecordedRequest(method, url,
                                   {str(key).lower(): str(value) for key, value in (headers or {}).items()},
                                   content)
        self.requests.append(recorded)
        parsed = urlsplit(url)
        workspace_id, file_path = _split_files_route(parsed.path)
        query = parse_qs(parsed.query)
        if method == "GET":
            return self._get(workspace_id, file_path, content_wanted=query.get("content") == ["true"])
        if method == "PUT":
            return self._put(recorded, workspace_id, file_path)
        if method == "DELETE":
            return self._delete(recorded, workspace_id, file_path)
        return _error_response(405, "VALIDATION_FAILED", "method not allowed")

    # ------------------------------------------------------------------- routes
    def _get(self, workspace_id: str, file_path: str, *, content_wanted: bool) -> FakeResponse:
        node = self.nodes.get((workspace_id, file_path))
        if node is None:
            return _error_response(404, "NOT_FOUND", "workspace path does not exist")
        if content_wanted:
            return FakeResponse(200, node["content"],
                                {"Content-Type": node["media_type"], "ETag": node["etag"]})
        return _json_response(200, _file_dto(node), etag=node["etag"])

    def _put(self, request: RecordedRequest, workspace_id: str, file_path: str) -> FakeResponse:
        if not request.headers.get("x-run-id"):
            return _error_response(400, "VALIDATION_FAILED",
                                   "X-Run-ID context header is required for writes")
        node = self.nodes.get((workspace_id, file_path))
        current = _file_dto(node) if node is not None else None
        if node is not None and "if-match" not in request.headers and \
                request.headers.get("if-none-match") != "*":
            return _error_response(409, "REVISION_CONFLICT",
                                   "overwriting a file requires If-Match", {"current": current})
        if request.headers.get("if-none-match") == "*" and node is not None:
            return _error_response(409, "REVISION_CONFLICT",
                                   "destination already exists", {"current": current})
        if "if-match" in request.headers and (node is None or request.headers["if-match"] != node["etag"]):
            return _error_response(409, "REVISION_CONFLICT",
                                   "ETag does not match the current revision", {"current": current})
        data = request.content or b""
        digest = sha256(data)
        previous = node if node is not None else self.tombstones.get((workspace_id, file_path))
        revision = 1 if previous is None else previous["revision"] + 1
        written = {
            "workspace_id": workspace_id, "path": file_path,
            "media_type": request.headers.get("content-type", "application/octet-stream").split(";")[0],
            "size_bytes": len(data), "sha256": digest, "revision": revision,
            "etag": f'"{revision}-{digest}"', "content": data,
            "updated_by_run_id": request.headers["x-run-id"],
            "updated_at": "2026-01-01T00:00:00.000Z",
        }
        self.nodes[(workspace_id, file_path)] = written
        self.tombstones.pop((workspace_id, file_path), None)
        payload = {"file": _file_dto(written),
                   "artifact": {"artifact_id": "art_019b0000-0000-7000-8000-00000000000a",
                                "uri": "artifact://art_019b0000-0000-7000-8000-00000000000a"}}
        return _json_response(201 if revision == 1 else 200, payload, etag=written["etag"])

    def _delete(self, request: RecordedRequest, workspace_id: str, file_path: str) -> FakeResponse:
        if not request.headers.get("x-run-id"):
            return _error_response(400, "VALIDATION_FAILED",
                                   "X-Run-ID context header is required for writes")
        if "if-match" not in request.headers:
            return _error_response(428, "PRECONDITION_REQUIRED", "If-Match is required for deletion")
        node = self.nodes.get((workspace_id, file_path))
        if node is None:
            return _error_response(404, "NOT_FOUND", "workspace path does not exist")
        if request.headers["if-match"] != node["etag"]:
            return _error_response(409, "REVISION_CONFLICT",
                                   "ETag does not match the current revision",
                                   {"current": _file_dto(node)})
        revision = node["revision"] + 1
        tombstone = {"workspace_id": workspace_id, "path": file_path, "kind": "tombstone",
                     "revision": revision, "etag": f'"{revision}-{"0" * 64}"',
                     "updated_by_run_id": request.headers["x-run-id"],
                     "updated_at": "2026-01-01T00:00:00.000Z"}
        del self.nodes[(workspace_id, file_path)]
        self.tombstones[(workspace_id, file_path)] = tombstone
        return _json_response(200, {"deleted": True, **tombstone})

    # ------------------------------------------------------------------ helpers
    def seed(self, path: str, data: bytes, media_type: str = "text/plain") -> dict[str, Any]:
        digest = sha256(data)
        node = {"workspace_id": WORKSPACE_ID, "path": path, "media_type": media_type,
                "size_bytes": len(data), "sha256": digest, "revision": 1,
                "etag": f'"1-{digest}"', "content": data,
                "updated_by_run_id": RUN_ID, "updated_at": "2025-12-31T00:00:00.000Z"}
        self.nodes[(WORKSPACE_ID, path)] = node
        return node

    def node(self, path: str) -> dict[str, Any]:
        return self.nodes[(WORKSPACE_ID, path)]

    def content(self, path: str) -> bytes:
        return self.node(path)["content"]

    def last(self) -> RecordedRequest:
        return self.requests[-1]

    def last_of(self, method: str) -> RecordedRequest:
        for request in reversed(self.requests):
            if request.method == method:
                return request
        raise AssertionError(f"no {method} request was recorded")


class FixedTransport:
    """Transport that always returns one canned response (status-mapping tests)."""

    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.requests: list[RecordedRequest] = []

    def __call__(self, method: str, url: str, *, headers: Optional[dict[str, str]] = None,
                 content: Optional[bytes] = None) -> FakeResponse:
        self.requests.append(RecordedRequest(
            method, url, {str(key).lower(): str(value) for key, value in (headers or {}).items()}, content))
        return self.response

    def last(self) -> RecordedRequest:
        return self.requests[-1]


class ClientLike:
    """Object-style transport (exposes .request instead of being callable)."""

    def __init__(self) -> None:
        self.backend = FakeArtifactsBackend()

    def request(self, method: str, url: str, *, headers: Optional[dict[str, str]] = None,
                content: Optional[bytes] = None) -> FakeResponse:
        return self.backend(method, url, headers=headers, content=content)


def make_store(transport: Any = None, **kwargs: Any) -> HttpArtifactStore:
    return HttpArtifactStore(BASE_URL, FakeArtifactsBackend() if transport is None else transport,
                             **kwargs)


# ------------------------------------------------------- interface conformance
@pytest.mark.parametrize("name", ["read_file", "stat_path", "put_bytes", "delete_path"])
def test_signature_matches_artifact_service(name):
    """Drop-in interface: same parameter names, order, kinds and defaults."""
    expected = inspect.signature(getattr(ArtifactService, name))
    actual = inspect.signature(getattr(HttpArtifactStore, name))
    assert list(actual.parameters) == list(expected.parameters)
    for parameter_name, parameter in expected.parameters.items():
        assert actual.parameters[parameter_name].kind == parameter.kind, parameter_name
        assert actual.parameters[parameter_name].default == parameter.default, parameter_name


def test_undo_bridge_calls_bind_to_adapter_signatures():
    """Exactly the calls services/undo/artifacts.py makes are accepted."""
    store = object()  # signature binding only; no I/O
    signatures = {name: inspect.signature(getattr(HttpArtifactStore, name))
                  for name in ("read_file", "stat_path", "put_bytes", "delete_path")}
    assert signatures["read_file"].bind(store, WORKSPACE_ID, "docs/a.txt")
    assert signatures["stat_path"].bind(store, WORKSPACE_ID, "docs/a.txt")
    assert signatures["put_bytes"].bind(store, WORKSPACE_ID, "docs/a.txt", AFTER, run_id=RUN_ID,
                                        if_match='"1-abc"', media_type="text/plain")
    assert signatures["put_bytes"].bind(store, WORKSPACE_ID, "docs/a.txt", AFTER, run_id=RUN_ID,
                                        media_type="text/plain", if_none_match="*")
    assert signatures["delete_path"].bind(store, WORKSPACE_ID, "docs/a.txt", run_id=RUN_ID,
                                          if_match='"1-abc"')


# ------------------------------------------------------------------- plumbing
def test_base_url_and_headers_are_normalised():
    backend = FakeArtifactsBackend()
    backend.seed("docs/a.txt", BEFORE)
    store = HttpArtifactStore(BASE_URL + "/", backend, headers={"X-Principal-ID": "prn_mcp"})
    store.stat_path(WORKSPACE_ID, "docs/a.txt")
    request = backend.last()
    assert request.url == f"{BASE_URL}/internal/v1/workspaces/{WORKSPACE_ID}/files/docs/a.txt"
    assert request.headers["x-principal-id"] == "prn_mcp"
    assert store.transport is backend


def test_transport_object_with_request_method_is_accepted():
    client = ClientLike()
    client.backend.seed("docs/a.txt", BEFORE)
    store = HttpArtifactStore(BASE_URL, client)
    assert store.read_file(WORKSPACE_ID, "docs/a.txt")["content"] == BEFORE
    assert client.backend.last().method == "GET"


def test_invalid_base_url_and_transport_are_rejected():
    with pytest.raises(ValueError):
        HttpArtifactStore("   ")
    with pytest.raises(TypeError):
        HttpArtifactStore(BASE_URL, 42)


def test_awaitable_transport_is_rejected():
    async def async_transport(method, url, *, headers=None, content=None):
        raise AssertionError("must never be awaited")

    store = HttpArtifactStore(BASE_URL, async_transport)
    with pytest.raises(TypeError):
        store.read_file(WORKSPACE_ID, "docs/a.txt")


# ------------------------------------------------------------------- read_file
def test_read_file_returns_content_and_file_metadata():
    backend = FakeArtifactsBackend()
    node = backend.seed("docs/a.txt", BEFORE, "text/plain")
    store = HttpArtifactStore(BASE_URL, backend)

    result = store.read_file(WORKSPACE_ID, "docs/a.txt")

    assert result["content"] == BEFORE
    assert result["file"] == {"workspace_id": WORKSPACE_ID, "path": "docs/a.txt",
                              "media_type": "text/plain", "size_bytes": len(BEFORE),
                              "sha256": node["sha256"], "revision": 1, "etag": node["etag"]}
    request = backend.last()
    assert request.method == "GET"
    assert request.url.endswith("/files/docs/a.txt?content=true")
    assert "x-run-id" not in request.headers


def test_read_file_normalises_path_and_strips_content_type_parameters():
    response = FakeResponse(200, BEFORE, {"Content-Type": "text/plain; charset=utf-8",
                                          "ETag": f'"7-{sha256(BEFORE)}"'})
    transport = FixedTransport(response)
    store = HttpArtifactStore(BASE_URL, transport)

    result = store.read_file(WORKSPACE_ID, "docs/./a.txt")

    assert transport.last().url.endswith("/files/docs/a.txt?content=true")
    assert result["file"]["path"] == "docs/a.txt"
    assert result["file"]["media_type"] == "text/plain"
    assert result["file"]["revision"] == 7
    assert result["file"]["sha256"] == sha256(BEFORE)


def test_read_file_missing_path_raises_not_found():
    store = make_store()
    with pytest.raises(ArtifactError) as caught:
        store.read_file(WORKSPACE_ID, "docs/absent.txt")
    assert caught.value.code == "NOT_FOUND"
    assert "does not exist" in caught.value.message


def test_read_file_rejects_unsafe_path_before_any_request():
    backend = FakeArtifactsBackend()
    store = HttpArtifactStore(BASE_URL, backend)
    with pytest.raises(ArtifactError) as caught:
        store.read_file(WORKSPACE_ID, "../escape.txt")
    assert caught.value.code == "FORBIDDEN"
    assert backend.requests == []


# ------------------------------------------------------------------- stat_path
def test_stat_path_returns_workspace_file_dto():
    backend = FakeArtifactsBackend()
    node = backend.seed("docs/a.txt", BEFORE, "text/plain")
    store = HttpArtifactStore(BASE_URL, backend)

    result = store.stat_path(WORKSPACE_ID, "docs/a.txt")

    assert set(result) == set(_file_dto(node))
    assert result["etag"] == node["etag"]
    assert result["etag"] == '"1-' + node["sha256"] + '"'
    assert result["sha256"] == node["sha256"]
    assert result["media_type"] == "text/plain"
    assert result["revision"] == 1
    request = backend.last()
    assert request.method == "GET"
    assert "?" not in request.url
    assert "if-match" not in request.headers


def test_stat_path_prefers_owner_dto_etag_over_header():
    payload = {"workspace_id": WORKSPACE_ID, "path": "docs/a.txt", "media_type": "text/plain",
               "size_bytes": 4, "sha256": sha256(BEFORE), "revision": 1,
               "etag": f'"1-{sha256(BEFORE)}"', "updated_by_run_id": RUN_ID,
               "updated_at": "2026-01-01T00:00:00.000Z"}
    response = _json_response(200, payload, etag=f'"9-{sha256(AFTER)}"')
    store = HttpArtifactStore(BASE_URL, FixedTransport(response))
    assert store.stat_path(WORKSPACE_ID, "docs/a.txt")["etag"] == payload["etag"]


def test_stat_path_falls_back_to_etag_header_and_derives_fields():
    payload = {"workspace_id": WORKSPACE_ID, "path": "docs/a.txt", "media_type": "text/plain"}
    response = _json_response(200, payload, etag=f'"3-{sha256(AFTER)}"')
    node = HttpArtifactStore(BASE_URL, FixedTransport(response)).stat_path(WORKSPACE_ID, "docs/a.txt")
    assert node["etag"] == f'"3-{sha256(AFTER)}"'
    assert node["sha256"] == sha256(AFTER)   # derived from the contract ETag
    assert node["revision"] == 3
    assert node["workspace_id"] == WORKSPACE_ID
    assert node["path"] == "docs/a.txt"


def test_stat_path_missing_etag_is_an_internal_contract_failure():
    store = HttpArtifactStore(BASE_URL, FixedTransport(_json_response(200, {"path": "docs/a.txt"})))
    with pytest.raises(ArtifactError) as caught:
        store.stat_path(WORKSPACE_ID, "docs/a.txt")
    assert caught.value.code == "INTERNAL"


def test_stat_path_missing_path_raises_not_found():
    with pytest.raises(ArtifactError) as caught:
        make_store().stat_path(WORKSPACE_ID, "docs/absent.txt")
    assert caught.value.code == "NOT_FOUND"


def test_paths_are_percent_quoted_per_segment():
    backend = FakeArtifactsBackend()
    backend.seed("docs/a b.txt", BEFORE)
    store = HttpArtifactStore(BASE_URL, backend)
    assert store.read_file(WORKSPACE_ID, "docs/a b.txt")["content"] == BEFORE
    assert backend.last().url.endswith("/files/docs/a%20b.txt?content=true")
    assert store.stat_path(WORKSPACE_ID, "docs/a b.txt")["path"] == "docs/a b.txt"


# ------------------------------------------------------------------- put_bytes
def test_put_bytes_forwards_run_id_if_match_and_media_type():
    backend = FakeArtifactsBackend()
    node = backend.seed("docs/a.txt", BEFORE, "text/plain")
    store = HttpArtifactStore(BASE_URL, backend)

    result = store.put_bytes(WORKSPACE_ID, "docs/a.txt", AFTER, run_id=RUN_ID,
                             if_match=node["etag"], media_type="application/vnd.atlas+json")

    request = backend.last()
    assert request.method == "PUT"
    assert request.url == f"{BASE_URL}/internal/v1/workspaces/{WORKSPACE_ID}/files/docs/a.txt"
    assert request.headers["x-run-id"] == RUN_ID
    assert request.headers["if-match"] == node["etag"]
    assert "if-none-match" not in request.headers
    assert request.headers["content-type"] == "application/vnd.atlas+json"
    assert request.content == AFTER
    assert result["file"]["etag"] == f'"2-{sha256(AFTER)}"'
    assert result["file"]["revision"] == 2
    assert result["file"]["media_type"] == "application/vnd.atlas+json"
    assert result["artifact"]["artifact_id"].startswith("art_")
    assert backend.content("docs/a.txt") == AFTER


def test_put_bytes_creation_forwards_if_none_match_star():
    backend = FakeArtifactsBackend()
    store = HttpArtifactStore(BASE_URL, backend)

    result = store.put_bytes(WORKSPACE_ID, "new.txt", AFTER, run_id=RUN_ID,
                             if_none_match="*", media_type="text/plain")

    assert backend.last().headers["if-none-match"] == "*"
    assert "if-match" not in backend.last().headers
    assert result["file"]["etag"] == f'"1-{sha256(AFTER)}"'
    assert backend.content("new.txt") == AFTER


@pytest.mark.parametrize("call", [
    {"data": "not-bytes", "run_id": RUN_ID},
    {"data": AFTER, "run_id": ""},
])
def test_put_bytes_validates_locally_without_sending(call):
    backend = FakeArtifactsBackend()
    store = HttpArtifactStore(BASE_URL, backend)
    with pytest.raises(ArtifactError) as caught:
        store.put_bytes(WORKSPACE_ID, "docs/a.txt", call["data"], run_id=call["run_id"])
    assert caught.value.code == "VALIDATION_FAILED"
    assert backend.requests == []


def test_put_bytes_conflict_maps_to_revision_conflict_with_current_dto():
    backend = FakeArtifactsBackend()
    node = backend.seed("docs/a.txt", BEFORE)
    store = HttpArtifactStore(BASE_URL, backend)
    backend.seed("docs/a.txt", EXTERNAL)  # stale anchors: local node now holds EXTERNAL
    stale_etag = node["etag"]

    with pytest.raises(ArtifactError) as caught:
        store.put_bytes(WORKSPACE_ID, "docs/a.txt", AFTER, run_id=RUN_ID, if_match=stale_etag,
                        media_type="text/plain")

    assert caught.value.code == "REVISION_CONFLICT"
    assert caught.value.details["current"]["sha256"] == sha256(EXTERNAL)
    assert backend.content("docs/a.txt") == EXTERNAL


def test_precondition_failed_412_maps_to_revision_conflict():
    transport = FixedTransport(_error_response(412, "PRECONDITION_FAILED", "If-Match failed"))
    store = HttpArtifactStore(BASE_URL, transport)
    with pytest.raises(ArtifactError) as caught:
        store.put_bytes(WORKSPACE_ID, "docs/a.txt", AFTER, run_id=RUN_ID, if_match='"1-abc"')
    assert caught.value.code == "REVISION_CONFLICT"


def test_missing_precondition_428_maps_to_precondition_required():
    transport = FixedTransport(_error_response(428, "PRECONDITION_REQUIRED", "If-Match required"))
    store = HttpArtifactStore(BASE_URL, transport)
    with pytest.raises(ArtifactError) as caught:
        store.put_bytes(WORKSPACE_ID, "docs/a.txt", AFTER, run_id=RUN_ID)
    assert caught.value.code == "PRECONDITION_REQUIRED"


def test_specific_409_code_is_flattened_but_preserved_in_details():
    transport = FixedTransport(_error_response(
        409, "QUOTA_EXCEEDED", "workspace artifact quota exceeded",
        {"quota_bytes": 64 * 1024 * 1024, "used_bytes": 1, "additional_bytes": 2}))
    store = HttpArtifactStore(BASE_URL, transport)
    with pytest.raises(ArtifactError) as caught:
        store.put_bytes(WORKSPACE_ID, "docs/a.txt", AFTER, run_id=RUN_ID, if_match='"1-abc"')
    assert caught.value.code == "REVISION_CONFLICT"
    assert caught.value.details["upstream_code"] == "QUOTA_EXCEEDED"
    assert caught.value.details["quota_bytes"] == 64 * 1024 * 1024


@pytest.mark.parametrize("status,code,retryable", [(503, "UPSTREAM_UNAVAILABLE", True),
                                                   (504, "UPSTREAM_TIMEOUT", True),
                                                   (500, "INTERNAL", False)])
def test_upstream_statuses_map_to_contract_codes(status, code, retryable):
    store = HttpArtifactStore(BASE_URL, FixedTransport(_error_response(status, "INTERNAL", "boom")))
    with pytest.raises(ArtifactError) as caught:
        store.read_file(WORKSPACE_ID, "docs/a.txt")
    assert caught.value.code == code
    assert caught.value.retryable is retryable


def test_transport_failures_map_to_retryable_upstream_codes():
    def refusing(method, url, *, headers=None, content=None):
        raise ConnectionError("connection refused")

    def stalling(method, url, *, headers=None, content=None):
        raise TimeoutError("read timeout")

    with pytest.raises(ArtifactError) as refused:
        HttpArtifactStore(BASE_URL, refusing).stat_path(WORKSPACE_ID, "docs/a.txt")
    assert refused.value.code == "UPSTREAM_UNAVAILABLE"
    assert refused.value.retryable is True
    assert refused.value.details["transport_error"] == "ConnectionError"

    with pytest.raises(ArtifactError) as stalled:
        HttpArtifactStore(BASE_URL, stalling).stat_path(WORKSPACE_ID, "docs/a.txt")
    assert stalled.value.code == "UPSTREAM_TIMEOUT"
    assert stalled.value.retryable is True


# ---------------------------------------------------------------- delete_path
def test_delete_path_forwards_if_match_and_returns_tombstone():
    backend = FakeArtifactsBackend()
    node = backend.seed("docs/a.txt", BEFORE)
    store = HttpArtifactStore(BASE_URL, backend)

    result = store.delete_path(WORKSPACE_ID, "docs/a.txt", run_id=RUN_ID, if_match=node["etag"])

    request = backend.last()
    assert request.method == "DELETE"
    assert request.headers["x-run-id"] == RUN_ID
    assert request.headers["if-match"] == node["etag"]
    assert result["deleted"] is True
    assert result["kind"] == "tombstone"
    assert result["revision"] == 2
    with pytest.raises(ArtifactError) as caught:
        store.stat_path(WORKSPACE_ID, "docs/a.txt")
    assert caught.value.code == "NOT_FOUND"


@pytest.mark.parametrize("kwargs", [{"if_match": None}, {"if_match": ""}])
def test_delete_path_requires_if_match_without_sending(kwargs):
    backend = FakeArtifactsBackend()
    backend.seed("docs/a.txt", BEFORE)
    store = HttpArtifactStore(BASE_URL, backend)
    with pytest.raises(ArtifactError) as caught:
        store.delete_path(WORKSPACE_ID, "docs/a.txt", run_id=RUN_ID, **kwargs)
    assert caught.value.code == "PRECONDITION_REQUIRED"
    assert backend.requests == []


def test_delete_path_rejects_workspace_root_without_sending():
    backend = FakeArtifactsBackend()
    store = HttpArtifactStore(BASE_URL, backend)
    with pytest.raises(ArtifactError) as caught:
        store.delete_path(WORKSPACE_ID, ".", run_id=RUN_ID, if_match='"1-abc"')
    assert caught.value.code == "FORBIDDEN"
    assert backend.requests == []


def test_delete_path_missing_and_stale_map_to_not_found_and_conflict():
    backend = FakeArtifactsBackend()
    node = backend.seed("docs/a.txt", BEFORE)
    store = HttpArtifactStore(BASE_URL, backend)

    with pytest.raises(ArtifactError) as absent:
        store.delete_path(WORKSPACE_ID, "docs/absent.txt", run_id=RUN_ID, if_match=node["etag"])
    assert absent.value.code == "NOT_FOUND"

    backend.seed("docs/a.txt", EXTERNAL)
    with pytest.raises(ArtifactError) as stale:
        store.delete_path(WORKSPACE_ID, "docs/a.txt", run_id=RUN_ID, if_match=node["etag"])
    assert stale.value.code == "REVISION_CONFLICT"
    assert stale.value.details["current"]["sha256"] == sha256(EXTERNAL)
    assert backend.content("docs/a.txt") == EXTERNAL


# ------------------------------------------- record_file_write round-trips
def test_snapshot_file_treats_http_404_as_absent():
    backend = FakeArtifactsBackend()
    store = HttpArtifactStore(BASE_URL, backend)
    assert snapshot_file(store, WORKSPACE_ID, "docs/a.txt") is None
    backend.seed("docs/a.txt", BEFORE)
    assert snapshot_file(store, WORKSPACE_ID, "docs/a.txt") == BEFORE


def _apply_and_record(log: UndoLog, store: HttpArtifactStore, path: str, data: bytes,
                      *, media_type: str = "text/plain") -> tuple[str, dict[str, Any]]:
    """Caller flow over HTTP: snapshot, conditional put, then record the write."""
    before = snapshot_file(store, WORKSPACE_ID, path)
    if_match = store.stat_path(WORKSPACE_ID, path)["etag"] if before is not None else None
    written = store.put_bytes(WORKSPACE_ID, path, data, run_id=RUN_ID, if_match=if_match,
                              media_type=media_type)
    action_id = record_file_write(log, store, workspace_id=WORKSPACE_ID, run_id=RUN_ID,
                                  path=path, before_bytes=before, after_bytes=data)
    return action_id, written


def test_record_file_write_and_undo_round_trip_over_http():
    backend = FakeArtifactsBackend()
    store = HttpArtifactStore(BASE_URL, backend)
    log = UndoLog()
    store.put_bytes(WORKSPACE_ID, "docs/a.txt", BEFORE, run_id=RUN_ID, media_type="text/plain")

    action_id, written = _apply_and_record(log, store, "docs/a.txt", AFTER)

    entry = log.list(WORKSPACE_ID)[0]
    assert entry["action_id"] == action_id
    assert entry["kind"] == "artifact.file_write"
    assert entry["target"] == "docs/a.txt"
    assert entry["before"] == {"sha256": sha256(BEFORE), "size_bytes": len(BEFORE)}
    assert entry["after"] == {"sha256": sha256(AFTER), "size_bytes": len(AFTER)}
    assert store.read_file(WORKSPACE_ID, "docs/a.txt")["content"] == AFTER
    assert backend.node("docs/a.txt")["updated_by_run_id"] == RUN_ID

    undone = log.undo(action_id, WORKSPACE_ID)
    assert undone["undone"] is True
    assert store.read_file(WORKSPACE_ID, "docs/a.txt")["content"] == BEFORE
    restored = store.stat_path(WORKSPACE_ID, "docs/a.txt")
    assert restored["revision"] == written["file"]["revision"] + 1
    assert restored["sha256"] == sha256(BEFORE)
    assert backend.last_of("PUT").headers["if-match"] == written["file"]["etag"]

    redone = log.redo(action_id, WORKSPACE_ID)
    assert redone["undone"] is False
    assert store.read_file(WORKSPACE_ID, "docs/a.txt")["content"] == AFTER
    assert backend.last_of("PUT").headers["if-match"] == restored["etag"]
    assert store.stat_path(WORKSPACE_ID, "docs/a.txt")["revision"] == restored["revision"] + 1
    # Every read and write went through the injected transport (no side channels).
    assert all(request.url.startswith(BASE_URL) for request in backend.requests)


def test_undo_of_created_file_deletes_then_redo_recreates_over_http():
    backend = FakeArtifactsBackend()
    store = HttpArtifactStore(BASE_URL, backend)
    log = UndoLog()

    action_id, written = _apply_and_record(log, store, "new.txt", AFTER)
    assert written["file"]["revision"] == 1
    assert log.list(WORKSPACE_ID)[0]["before"] is None

    log.undo(action_id, WORKSPACE_ID)
    delete_request = backend.last_of("DELETE")
    assert delete_request.headers["if-match"] == written["file"]["etag"]
    with pytest.raises(ArtifactError) as caught:
        store.read_file(WORKSPACE_ID, "new.txt")
    assert caught.value.code == "NOT_FOUND"

    log.redo(action_id, WORKSPACE_ID)
    redo_request = backend.last_of("PUT")
    assert redo_request.headers["if-none-match"] == "*"
    assert "if-match" not in redo_request.headers
    assert store.read_file(WORKSPACE_ID, "new.txt")["content"] == AFTER
    assert store.stat_path(WORKSPACE_ID, "new.txt")["revision"] == 3


def test_inverse_refuses_external_change_over_http():
    backend = FakeArtifactsBackend()
    store = HttpArtifactStore(BASE_URL, backend)
    log = UndoLog()
    store.put_bytes(WORKSPACE_ID, "docs/a.txt", BEFORE, run_id=RUN_ID, media_type="text/plain")
    action_id, written = _apply_and_record(log, store, "docs/a.txt", AFTER)

    backend.seed("docs/a.txt", EXTERNAL)  # someone else wrote after the recording

    with pytest.raises(ArtifactError) as caught:
        log.undo(action_id, WORKSPACE_ID)
    assert caught.value.code == "REVISION_CONFLICT"
    assert caught.value.details["expected_etag"] == written["file"]["etag"]
    assert caught.value.details["current"]["sha256"] == sha256(EXTERNAL)
    assert backend.content("docs/a.txt") == EXTERNAL
    assert log.list(WORKSPACE_ID)[0]["undone"] is False


def test_upstream_conflict_during_undo_keeps_entry_applied():
    """A race between the bridge's stat check and its PUT surfaces as 409 over HTTP."""
    backend = FakeArtifactsBackend()

    class RacingBackend:
        def __init__(self) -> None:
            self.conflict = False

        def __call__(self, method, url, *, headers=None, content=None):
            if self.conflict and method == "PUT":
                self.conflict = False
                backend.requests.append(RecordedRequest(
                    method, url,
                    {str(key).lower(): str(value) for key, value in (headers or {}).items()}, content))
                return _error_response(409, "REVISION_CONFLICT",
                                       "ETag does not match the current revision",
                                       {"current": {"etag": '"2-eee"', "sha256": "e" * 64}})
            return backend(method, url, headers=headers, content=content)

    transport = RacingBackend()
    store = HttpArtifactStore(BASE_URL, transport)
    log = UndoLog()
    store.put_bytes(WORKSPACE_ID, "docs/a.txt", BEFORE, run_id=RUN_ID, media_type="text/plain")
    action_id, _ = _apply_and_record(log, store, "docs/a.txt", AFTER)

    transport.conflict = True
    with pytest.raises(ArtifactError) as caught:
        log.undo(action_id, WORKSPACE_ID)
    assert caught.value.code == "REVISION_CONFLICT"
    assert caught.value.details["current"]["etag"] == '"2-eee"'
    assert log.list(WORKSPACE_ID)[0]["undone"] is False
    assert store.read_file(WORKSPACE_ID, "docs/a.txt")["content"] == AFTER