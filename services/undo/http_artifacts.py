"""HTTP adapter: the undo artifact bridge over the artifacts owner's HTTP API.

``services/undo/artifacts.py`` (``record_file_write``/``snapshot_file``) is written
against the in-process ``ArtifactService`` interface: ``read_file``, ``stat_path``,
``put_bytes`` and ``delete_path``. In the gateway deployment the artifacts owner
lives behind ``/internal/v1/workspaces/{ws}/files/{path}`` (services/artifacts/
router.py) and is reached over HTTP (services/gateway/upstream.py), so the bridge
needs an adapter with the same interface, not a direct service handle.

``HttpArtifactStore`` is that adapter. It translates the wire contract back into
what the undo bridge expects:

- ``ETag`` response header and metadata DTO -> the ``stat_path`` node fields the
  bridge reads (``etag``/``sha256``/``media_type``/``revision`` ...). The owner's
  body DTO is authoritative; the header is the fallback.
- ``If-Match`` / ``If-None-Match`` request headers carry the bridge's conflict-safe
  conditions; ``X-Run-ID`` carries the write-audit run context the owner requires
  for PUT/DELETE.
- 404 -> ``ArtifactError NOT_FOUND`` (snapshot/stat treat it as absent/tombstoned).
- 409/412 -> ``ArtifactError REVISION_CONFLICT`` with the upstream
  ``details.current`` DTO, so "re-read and merge, never last-write-wins" works over
  HTTP exactly as it does in-process.
- 401/403/413/428/429/5xx -> the closest artifact contract code (see
  ``_STATUS_ERRORS``); transport failures -> 503/504-style retryable codes.

Pure adapter: every byte on the wire goes through the injected transport/request
callable, so tests inject a fake in-memory artifacts backend and never touch the
network. The callable must be synchronous because ``UndoLog.undo()``/``redo()``
invoke the inverse/forward closures synchronously; a gateway that owns an async
client (``UpstreamClient.request``) injects a synchronous bridge (a worker thread /
off-loop runner). An awaitable returned by the transport is rejected loudly with
``TypeError`` instead of being silently awaited or leaked.

Deliberate limits (documented so callers can compensate):

- ``read_file`` makes one ``?content=true`` download and reconstructs the file DTO
  from the response: ``sha256``/``size_bytes`` from the bytes, ``revision`` from the
  contract ETag ``"<revision>-<sha256>"``, ``media_type`` from ``Content-Type``.
  The download response carries no audit metadata or ``ArtifactRef``, so
  ``updated_by_run_id``/``updated_at`` and the ``artifact`` key are omitted; use
  ``stat_path`` for the exact ``WorkspaceFile`` DTO.
- 409 is flattened to ``REVISION_CONFLICT`` (the undo contract) even when the owner
  sent a more specific code (e.g. ``QUOTA_EXCEEDED``); that upstream code is kept in
  ``details["upstream_code"]`` for diagnosis.
- No retries and no deadline shrinking here: retry/deadline policy belongs to the
  injected transport (``UpstreamClient`` already maps its own timeouts).
- ``workspace_id`` is validated by the artifacts owner (not duplicated here); paths
  are normalized locally with the same rules the owner applies.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import mimetypes
import re
from typing import Any, Callable, Mapping, Optional
from urllib.parse import quote

from services.artifacts.models import ArtifactError
from services.artifacts.paths import normalize_path

__all__ = ["HttpArtifactStore"]

Request = Callable[..., Any]

# Production default for the injected transport: one short-lived sync httpx client
# per call (mirrors services/gateway/upstream.py: no shared global) and
# trust_env=False so internal calls never route through a system proxy.
DEFAULT_TIMEOUT_SECONDS = 10.0

# Strong ETag contract: "". Keep both revision and sha256 parseable so the bridge's
# expected-state tracking never depends on an extra metadata round-trip.
_ETAG_RE = re.compile(r'^"?(?P<revision>[0-9]+)-(?P<sha256>[0-9a-f]{64})"?$')

# HTTP status -> (artifact contract code, retryable). 409/412 are the bridge's
# conflict signal; 404 is "absent/tombstoned" for snapshot/stat.
_STATUS_ERRORS: dict[int, tuple[str, bool]] = {
    400: ("VALIDATION_FAILED", False),
    401: ("UNAUTHENTICATED", False),
    403: ("FORBIDDEN", False),
    404: ("NOT_FOUND", False),
    409: ("REVISION_CONFLICT", False),
    412: ("REVISION_CONFLICT", False),
    413: ("FILE_TOO_LARGE", False),
    422: ("VALIDATION_FAILED", False),
    428: ("PRECONDITION_REQUIRED", False),
    429: ("UPSTREAM_UNAVAILABLE", True),
    500: ("INTERNAL", False),
    502: ("UPSTREAM_UNAVAILABLE", True),
    503: ("UPSTREAM_UNAVAILABLE", True),
    504: ("UPSTREAM_TIMEOUT", True),
}


# --------------------------------------------------------------------- helpers
def _client_request(method: str, url: str, *, headers: Optional[dict[str, str]] = None,
                    content: Optional[bytes] = None) -> Any:
    """Default production transport (lazy import: tests always inject a fake)."""
    import httpx  # local import keeps the adapter importable without a network stack

    with httpx.Client(timeout=DEFAULT_TIMEOUT_SECONDS, trust_env=False) as client:
        return client.request(method, url, headers=headers, content=content)


def _resolve_request(transport: Any) -> Request:
    """Accept a callable transport or any object exposing a synchronous ``request``."""
    if transport is None:
        return _client_request
    candidate = transport if callable(transport) else getattr(transport, "request", None)
    if not callable(candidate):
        raise TypeError("transport must be a callable (method, url, *, headers, content) "
                        "or an object exposing .request(...)")
    return candidate


def _status_code(response: Any) -> int:
    status = getattr(response, "status_code", None)
    if status is None:
        status = getattr(response, "status", None)
    if not isinstance(status, int) or isinstance(status, bool):
        raise TypeError("artifacts transport responses must expose an int status_code")
    return status


def _header(headers: Any, name: str) -> Optional[str]:
    """Case-insensitive single-header lookup over httpx.Headers or a plain dict."""
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if callable(getter):
        try:
            value = getter(name)
        except TypeError:
            value = None
        if value:
            return str(value)
    items = getattr(headers, "items", None)
    if not callable(items):
        return None
    lowered = name.lower()
    for key, value in items():
        if value and str(key).lower() == lowered:
            return str(value)
    return None


def _body(response: Any) -> bytes:
    content = getattr(response, "content", None)
    if isinstance(content, bytes):
        return content
    if isinstance(content, bytearray):
        return bytes(content)
    if isinstance(content, str):
        return content.encode("utf-8")
    text = getattr(response, "text", None)
    if isinstance(text, str):
        return text.encode("utf-8")
    if content is None and text is None:
        return b""
    raise TypeError("artifacts transport responses must expose .content bytes or .text str")


def _json_object(response: Any) -> Optional[dict[str, Any]]:
    raw = _body(response)
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _error_payload(response: Any) -> tuple[Optional[str], Optional[str], dict[str, Any]]:
    """Unpack the owner's {"error": {code, message, details}} envelope."""
    payload = _json_object(response) or {}
    error = payload.get("error")
    if not isinstance(error, dict):
        return None, None, {}
    code = error.get("code")
    message = error.get("message")
    details = error.get("details")
    return (code if isinstance(code, str) else None,
            message if isinstance(message, str) else None,
            dict(details) if isinstance(details, dict) else {})


def _parse_etag(etag: Any) -> tuple[Optional[int], Optional[str]]:
    if not isinstance(etag, str):
        return None, None
    match = _ETAG_RE.fullmatch(etag.strip())
    if match is None:
        return None, None
    return int(match.group("revision")), match.group("sha256")


def _media_type(content_type: Optional[str], path: str) -> str:
    if content_type:
        value = content_type.split(";")[0].strip().lower()
        if value:
            return value
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


def _transport_failure(exc: BaseException) -> ArtifactError:
    """Transport-level failure -> retryable upstream code (gateway maps 503/504)."""
    name = type(exc).__name__.lower()
    details = {"transport_error": type(exc).__name__}
    if "timeout" in name or "deadline" in name:
        return ArtifactError("UPSTREAM_TIMEOUT", "artifacts upstream did not answer before the deadline",
                             retryable=True, details=details)
    return ArtifactError("UPSTREAM_UNAVAILABLE", "artifacts upstream is unreachable",
                         retryable=True, details=details)


class HttpArtifactStore:
    """ArtifactService-compatible artifact store speaking the artifacts HTTP API.

    ``transport`` is any callable ``(method, url, *, headers=None, content=None)``
    returning a response-like object (``status_code``, ``headers``,
    ``content``/``text``) — an httpx response satisfies it. ``headers`` are extra
    context headers sent on every request (e.g. ``X-Principal-ID``/``X-Scopes``
    injected by the gateway); per-call headers override them.
    """

    def __init__(self, base_url: str, transport: Any = None, *,
                 headers: Optional[Mapping[str, str]] = None) -> None:
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("base_url must be a non-empty artifacts owner URL")
        self.base_url = base_url.strip().rstrip("/")
        self.transport = _resolve_request(transport)
        self.headers = {str(key): str(value) for key, value in (headers or {}).items()}

    # ------------------------------------------------------- ArtifactService API
    def read_file(self, workspace_id: str, path: str) -> dict[str, Any]:
        """Current bytes plus the file fields derivable from the download response."""
        relative = normalize_path(path)
        url = self._url(workspace_id, relative) + "?content=true"
        response = self._send("GET", url)
        self._raise_for_status(response, "GET", url)
        data = _body(response)
        headers = getattr(response, "headers", None)
        etag = _header(headers, "etag")
        revision, _ = _parse_etag(etag)
        file_meta = {
            "workspace_id": str(workspace_id), "path": relative,
            "media_type": _media_type(_header(headers, "content-type"), relative),
            # The bytes we actually received are the truth; the ETag supplies revision.
            "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "revision": revision, "etag": etag,
        }
        return {"file": file_meta, "content": data}

    def stat_path(self, workspace_id: str, path: str) -> dict[str, Any]:
        """WorkspaceFile metadata DTO (the node the undo bridge anchors ETags on)."""
        relative = normalize_path(path, allow_root=True)
        url = self._url(workspace_id, relative)
        response = self._send("GET", url)
        self._raise_for_status(response, "GET", url)
        node = _json_object(response)
        if node is None:
            raise ArtifactError("INTERNAL", "artifacts upstream returned a non-JSON metadata body")
        node = dict(node)
        # The owner's own DTO wins; the wire ETag is the fallback concurrency anchor.
        if not node.get("etag"):
            header_etag = _header(getattr(response, "headers", None), "etag")
            if header_etag:
                node["etag"] = header_etag
        if not node.get("etag"):
            raise ArtifactError("INTERNAL", "artifacts upstream metadata response carries no ETag")
        revision, etag_sha256 = _parse_etag(node["etag"])
        if etag_sha256 and not node.get("sha256"):
            node["sha256"] = etag_sha256
        if revision is not None and not node.get("revision"):
            node["revision"] = revision
        node.setdefault("workspace_id", str(workspace_id))
        node.setdefault("path", relative)
        return node

    def put_bytes(self, workspace_id: str, path: str, data: bytes, *, run_id: str,
                  if_match: Optional[str] = None, if_none_match: Optional[str] = None,
                  media_type: Optional[str] = None) -> dict[str, Any]:
        """Conditional byte write; returns the owner's {"file": ..., ...} body."""
        if not isinstance(data, bytes):
            raise ArtifactError("VALIDATION_FAILED", "artifact content must be bytes")
        relative = normalize_path(path)
        headers = self._run_header(run_id)
        if if_match is not None:
            headers["If-Match"] = if_match
        if if_none_match is not None:
            headers["If-None-Match"] = if_none_match
        if media_type:
            headers["Content-Type"] = media_type
        url = self._url(workspace_id, relative)
        response = self._send("PUT", url, headers=headers, content=data)
        self._raise_for_status(response, "PUT", url)
        payload = _json_object(response)
        result: dict[str, Any] = dict(payload) if payload is not None else {}
        file_meta = result.get("file")
        if not isinstance(file_meta, dict):
            file_meta = {}
            result["file"] = file_meta
        if not file_meta.get("etag"):
            header_etag = _header(getattr(response, "headers", None), "etag")
            if header_etag:
                file_meta["etag"] = header_etag
        if not file_meta.get("etag"):
            raise ArtifactError("INTERNAL", "artifacts upstream write response carries no ETag")
        file_meta.setdefault("workspace_id", str(workspace_id))
        file_meta.setdefault("path", relative)
        return result

    def delete_path(self, workspace_id: str, path: str, *, run_id: str,
                    if_match: Optional[str]) -> dict[str, Any]:
        """Tombstoning delete; the owner requires If-Match (no blind delete)."""
        relative = normalize_path(path, allow_root=True)
        if relative == ".":
            raise ArtifactError("FORBIDDEN", "deleting the workspace root is not allowed")
        if not isinstance(if_match, str) or not if_match:
            raise ArtifactError("PRECONDITION_REQUIRED", "If-Match is required for deletion")
        headers = self._run_header(run_id)
        headers["If-Match"] = if_match
        url = self._url(workspace_id, relative)
        response = self._send("DELETE", url, headers=headers)
        self._raise_for_status(response, "DELETE", url)
        result = dict(_json_object(response) or {})
        result.setdefault("deleted", True)
        return result

    # ------------------------------------------------------------------ plumbing
    def _url(self, workspace_id: str, path: str) -> str:
        return (f"{self.base_url}/internal/v1/workspaces/{quote(str(workspace_id), safe='')}"
                f"/files/{quote(path, safe='/')}")

    @staticmethod
    def _run_header(run_id: Any) -> dict[str, str]:
        if not isinstance(run_id, str) or not run_id:
            raise ArtifactError("VALIDATION_FAILED", "run_id is required for artifact writes")
        return {"X-Run-ID": run_id}

    def _send(self, method: str, url: str, *, headers: Optional[dict[str, str]] = None,
              content: Optional[bytes] = None) -> Any:
        request_headers = {**self.headers, **(headers or {})} or None
        try:
            response = self.transport(method, url, headers=request_headers, content=content)
        except ArtifactError:
            raise
        except Exception as exc:  # transport stack failures are contract failures
            raise _transport_failure(exc) from None
        if inspect.isawaitable(response):
            close = getattr(response, "close", None)
            if callable(close):
                close()
            raise TypeError("HttpArtifactStore requires a synchronous transport; "
                            "inject a sync bridge around async HTTP clients")
        if response is None:
            raise TypeError("artifacts transport returned no response")
        return response

    @staticmethod
    def _raise_for_status(response: Any, method: str, url: str) -> None:
        status = _status_code(response)
        if status < 400:
            return
        default = ("INTERNAL", False) if status >= 500 else ("VALIDATION_FAILED", False)
        code, retryable = _STATUS_ERRORS.get(status, default)
        upstream_code, message, details = _error_payload(response)
        if upstream_code and upstream_code != code:
            # Preserve the owner's more specific code without leaving the undo contract.
            details = {**details, "upstream_code": upstream_code}
        raise ArtifactError(code, message or f"artifacts upstream {method} failed with HTTP {status}",
                            retryable=retryable, details=details)