"""Best-effort undo recording for gateway workspace-file writes (additive bridge).

The artifacts owner's file writes reach the workspace through
``services/gateway/v1.py::_workspace_files`` (async ``UpstreamClient.request``), while the
undo core (``services/undo/service.py::UndoLog.undo``/``redo``) invokes the registered
inverse/forward closures *synchronously*. This module is the adapter between those two
worlds. It is additive: neither the undo core nor ``v1.py`` is touched here (the parent
task wires the call site).

Expected gateway flow::

    snapshot = await async_capture_before(
        upstream.request, base_url=artifacts_base, workspace_id=..., path=...)   # BEFORE
    response = await upstream.request("PUT", url, ...)                           # the write
    await async_record_write(
        log, upstream.request, base_url=artifacts_base, workspace_id=...,
        run_id=..., path=..., before_bytes=snapshot.content, after_bytes=body)

Why the snapshot comes first: ``record_file_write`` anchors the conflict-safe
inverse/forward on the path's *current* ETag and content, so a before-read taken after
the PUT would capture the new bytes and record a no-op undo. ``BeforeSnapshot.captured``
separates "capture failed" (skip recording) from "the file did not exist"
(``content is None``, undo tombstones the path) — conflating the two would make undo
delete a file that existed before the write.

Layers:

- ``capture_before`` — sync before-state helper (wraps ``snapshot_file``); ``None`` means
  absent/tombstoned, contract failures propagate.
- ``record_write`` — the sync core: wraps ``record_file_write`` and returns the undo
  action_id; ``ArtifactError``/``UndoError`` propagate so a caller that cares can tell
  whether the entry landed.
- ``try_record_write`` — the sync core with the best-effort contract: every recording
  failure is logged and swallowed (``None``), because undo bookkeeping must never fail
  the write the user asked for.
- ``async_capture_before`` / ``async_record_write`` — async wrappers for the gateway
  route: identical work, executed in a threadpool (``starlette.concurrency
  .run_in_threadpool``) so the event loop is never blocked, with an
  ``HttpArtifactStore`` built from the injected request callable via
  ``sync_request_bridge``.
- ``build_store`` / ``sync_request_bridge`` — expose the adapter pieces so the parent can
  build the same store for sync code paths (e.g. ``UndoLog.undo`` from an async route,
  which must also run off-loop).

Why a *sync* transport around an async client: ``HttpArtifactStore`` deliberately rejects
awaitable transports, because ``UndoLog.undo``/``redo`` cannot await. ``sync_request_bridge``
turns an async request callable into a synchronous transport: the callable is invoked on
the worker thread, its coroutine is handed to the loop that owns it with
``asyncio.run_coroutine_threadsafe``, and the worker blocks on the returned future. The
loop only ever receives the (non-blocking) HTTP coroutine, so no loop thread waits on a
thread that is itself waiting on the loop.

Deliberate limits (documented so callers compensate):

- The bridge issues one request at a time and enforces its own deadline
  (``DEFAULT_REQUEST_TIMEOUT_SECONDS``, matching ``HttpArtifactStore``'s short-lived
  client); retry/deadline policy stays with the injected transport.
- The bridge must be called off the loop thread: a coroutine cannot be dispatched to the
  loop that is blocking on it. Calling a bridged transport on the loop thread raises
  immediately (surfaced as ``UPSTREAM_UNAVAILABLE`` by ``HttpArtifactStore``) instead of
  deadlocking.
- ``UndoLog.undo``/``redo`` are sync, so the gateway undo routes must run them in a
  threadpool as well; reuse ``build_store`` there.
- Saturation caveat: each bridge call holds one threadpool thread while the loop serves
  its request. If the injected async request itself needs a threadpool slot from the same
  limiter, enough concurrent recordings can deadlock; keep the request callable pure
  async I/O (``UpstreamClient.request`` is).
- Recording is best-effort and the undo log is in-memory: a failed/degraded artifacts
  upstream, a conflict, or a gateway restart can leave gaps. Nothing here retries, so a
  transport failure loses the entry rather than replaying a side effect.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Optional

from starlette.concurrency import run_in_threadpool

from services.undo.artifacts import record_file_write, snapshot_file
from services.undo.http_artifacts import HttpArtifactStore
from services.undo.service import UndoLog

logger = logging.getLogger("atlas.gateway")

__all__ = [
    "BeforeSnapshot",
    "DEFAULT_REQUEST_TIMEOUT_SECONDS",
    "async_capture_before",
    "async_record_write",
    "build_store",
    "capture_before",
    "record_write",
    "sync_request_bridge",
    "try_record_write",
]

Request = Callable[..., Any]

# One artifacts round-trip; mirrors the short-lived client inside HttpArtifactStore.
DEFAULT_REQUEST_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class BeforeSnapshot:
    """Outcome of a best-effort before-state capture.

    ``captured=False`` means the capture itself failed: the write must still proceed,
    but no undo entry may be recorded (a guessed ``content=None`` would tombstone a
    file that existed before the write). ``captured=True`` with ``content=None`` is the
    positive "this path did not exist" answer.
    """

    content: Optional[bytes]
    captured: bool = True


# ---------------------------------------------------------------------- helpers
def _request_callable(request: Any) -> Request:
    """Accept a callable transport or any object exposing a ``request`` method."""
    candidate = request if callable(request) else getattr(request, "request", None)
    if not callable(candidate):
        raise TypeError("request must be a callable (method, url, *, headers, content) "
                        "or an object exposing .request(...)")
    return candidate


# --------------------------------------------------------------- sync core layer
def capture_before(store: Any, workspace_id: str, path: str) -> Optional[bytes]:
    """Before-state of one workspace path: its current bytes, or None when absent.

    Must be called *before* applying the write when the result is fed to
    ``record_write``/``async_record_write`` (see the module docstring).
    """
    return snapshot_file(store, workspace_id, path)


def record_write(log: UndoLog, store: Any, workspace_id: str, run_id: str, path: str,
                 before_bytes: Optional[bytes], after_bytes: bytes) -> str:
    """SYNC core: register an already-applied write; returns the undo action_id.

    ``store`` is any ArtifactService-shaped handle (``ArtifactService`` or
    ``HttpArtifactStore``). Contract failures propagate — callers that must not fail the
    write use ``try_record_write``/``async_record_write``.
    """
    return record_file_write(log, store, workspace_id=workspace_id, run_id=run_id,
                             path=path, before_bytes=before_bytes, after_bytes=after_bytes)


def try_record_write(log: UndoLog, store: Any, workspace_id: str, run_id: str, path: str,
                     before_bytes: Optional[bytes], after_bytes: bytes) -> Optional[str]:
    """Best-effort sync recording: the action_id, or None when recording was skipped.

    Every failure (absent/conflicting path, unreachable artifacts upstream, undo-core
    rejection) is logged and swallowed: undo bookkeeping is never allowed to turn a
    successful write into an error. ``before_bytes`` is the pre-write snapshot the caller
    captured (None = the path did not exist before the write).
    """
    try:
        return record_write(log, store, workspace_id, run_id, path, before_bytes, after_bytes)
    except Exception:
        logger.warning("undo recording skipped for workspace %s path %s (write unaffected)",
                       workspace_id, path, exc_info=True)
        return None


# ------------------------------------------------------- async bridge plumbing
def sync_request_bridge(request: Any, loop: asyncio.AbstractEventLoop, *,
                        timeout: float = DEFAULT_REQUEST_TIMEOUT_SECONDS) -> Request:
    """Adapt an async request callable to the sync transport HttpArtifactStore needs.

    The returned callable is safe only off ``loop``'s thread: an async request is
    dispatched to ``loop`` with ``asyncio.run_coroutine_threadsafe`` and the caller
    blocks on the resulting future (so the loop must be free to serve it). A call on the
    loop thread itself raises ``RuntimeError`` instead of deadlocking. A transport that
    already returns a response synchronously is passed through unchanged, so the same
    helper accepts ``UpstreamClient.request`` or a plain fake transport.
    """
    call = _request_callable(request)
    if not isinstance(loop, asyncio.AbstractEventLoop):
        raise TypeError("loop must be the asyncio event loop that owns the request callable")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ValueError("timeout must be a positive number of seconds")

    async def _settle(awaitable: Awaitable[Any]) -> Any:
        return await awaitable

    def transport(method: str, url: str, *, headers: Optional[dict[str, str]] = None,
                  content: Optional[bytes] = None) -> Any:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:  # worker thread: the normal, off-loop case
            running = None
        if running is loop:
            raise RuntimeError(
                "sync_request_bridge must run off the event loop thread: dispatching an "
                "async request to the loop that is blocking on it would deadlock "
                "(use run_in_threadpool)")
        result = call(method, url, headers=headers, content=content)
        if not inspect.isawaitable(result):
            return result  # already a sync transport; we are off-loop, call it directly
        pending = _settle(result)
        try:
            future = asyncio.run_coroutine_threadsafe(pending, loop)
        except Exception:
            pending.close()  # loop closed/shutting down: never leak an un-awaited coroutine
            raise
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise TimeoutError(
                f"artifacts request {method} {url} exceeded {timeout:g}s") from None

    return transport


def build_store(request: Any, base_url: str, *,
                headers: Optional[Mapping[str, str]] = None,
                loop: Optional[asyncio.AbstractEventLoop] = None,
                timeout: float = DEFAULT_REQUEST_TIMEOUT_SECONDS) -> HttpArtifactStore:
    """ArtifactService-compatible store over the artifacts HTTP API and a request callable.

    ``request`` may be async (the gateway's ``UpstreamClient.request``) or sync. ``loop``
    defaults to the running loop; the resulting store must be used off that loop's thread
    (the gateway calls it from the threadpool). ``headers`` are extra context headers
    (``X-Principal-ID``/``X-Scopes`` ...) sent on every request.
    """
    call = _request_callable(request)
    if loop is None:
        loop = asyncio.get_running_loop()
    return HttpArtifactStore(base_url, sync_request_bridge(call, loop, timeout=timeout),
                             headers=headers)


# ------------------------------------------------------------ async bridge layer
async def async_capture_before(request: Any, *, base_url: str, workspace_id: str,
                               path: str, headers: Optional[Mapping[str, str]] = None,
                               timeout: float = DEFAULT_REQUEST_TIMEOUT_SECONDS) -> BeforeSnapshot:
    """Best-effort, off-loop before-state capture for the gateway write route.

    Never raises: a store/transport failure returns ``BeforeSnapshot(None, captured=False)``
    so the caller performs the write anyway and simply skips recording.
    """
    try:
        store = build_store(request, base_url, headers=headers, timeout=timeout)
        content = await run_in_threadpool(capture_before, store, workspace_id, path)
    except Exception:
        logger.warning("undo before-snapshot unavailable for workspace %s path %s "
                       "(write proceeds unrecorded)", workspace_id, path, exc_info=True)
        return BeforeSnapshot(content=None, captured=False)
    return BeforeSnapshot(content=content, captured=True)


async def async_record_write(log: UndoLog, request: Any, *, base_url: str, workspace_id: str,
                             run_id: str, path: str, before_bytes: Optional[bytes],
                             after_bytes: bytes, headers: Optional[Mapping[str, str]] = None,
                             timeout: float = DEFAULT_REQUEST_TIMEOUT_SECONDS) -> Optional[str]:
    """Record an already-applied write without blocking the event loop.

    The sync core (``try_record_write``) runs in a threadpool; the store is built from the
    injected request callable (`UpstreamClient.request` or an already-sync transport). The
    action_id is returned when the entry landed; a configuration/transport/recording
    failure is logged and yields None, leaving the completed write unaffected.
    """
    try:
        store = build_store(request, base_url, headers=headers, timeout=timeout)
        return await run_in_threadpool(try_record_write, log, store, workspace_id, run_id,
                                       path, before_bytes, after_bytes)
    except Exception:
        logger.warning("undo recording failed for workspace %s path %s (write unaffected)",
                       workspace_id, path, exc_info=True)
        return None