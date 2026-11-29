"""Extended single-machine E2E: FOUR owners wired in-process, one real turn.

Owner graph exercised by this module (every arrow is an httpx ASGI transport or
an in-process call on ONE event loop; nothing is bound, dialled or proxied):

    test harness
      -> gateway   (services/gateway/service.py::create_app, REAL auth/rate-limit/
                    idempotency/routes, fake upstreams injected through the
                    documented ``transport_factory`` hook)
        -> run     (services/run/service.py::create_app, REAL worker/model/tools
                    orchestration, SQLite persistence, durable outbox)
          -> tools (deploy/compose/tools_artifacts_app.py::create_apps, REAL
                    ToolService -> LegacyAdapter -> ArtifactService)
            -> artifacts (same ``create_apps`` call: the SAME ArtifactService
                    instance is mounted on the artifacts app, so a tool write is
                    immediately readable through the artifacts owner)
          -> model (fake ON THIS SIDE ONLY: scripted SSE over an in-process
                    ``httpx.MockTransport``; no socket, no port)
      -> artifacts (gateway workspace-file reads + reversible PUT writes)

What the two tests prove end-to-end:

1. ``test_full_turn_cross_owner_flow`` — ``POST /api/v1/runs`` on the gateway is
   accepted, the run worker calls the REAL ``write_file`` tool of the REAL tools
   owner, the tool result is fed back to the (fake) model, the assistant final
   answer is persisted, the durable events replayed through the gateway carry
   ``run.tool.call``/``run.tool.result``/``run.succeeded``, the gateway run
   snapshot is ``succeeded`` with an artifact ref, and that artifact is read
   back byte-for-byte through the gateway's artifacts face (shared owner).
2. ``test_gateway_artifact_write_is_undoable`` — a gateway workspace-file PUT
   carrying ``X-Run-ID`` records an ``artifact.file_write`` undo entry whose
   before-image is exactly what the run's tool wrote; ``POST
   /api/undo/<action>/undo`` restores the tool-written bytes through the REAL
   artifacts owner, ``redo`` re-applies the gateway bytes, and a second undo
   restores them again.

Sanitization / determinism:

* No network: ``_transport_factory`` maps the four virtual ports (run support's
  reserved 18700+ segment, never bound) to in-process transports and RAISES on
  any unmapped URL instead of falling back to a real HTTP transport. Every
  factory call is recorded and asserted loopback at the end of each test.
* Proxy environment is sanitized in-process (``HTTP(S)_PROXY``/``ALL_PROXY``
  removed, ``NO_PROXY=*``) by an autouse fixture and again in ``setUp``; every
  internal client in this stack additionally uses ``trust_env=False``.
* No real service, no uvicorn, no listening socket; secrets are synthetic hex
  and every artifact/db lives under a per-test ``TemporaryDirectory``.

Known limitations (deliberate, reported to the parent task):
* The model owner is the only faked owner; the memory owner is NOT composed here
  (recall is opt-in via ``context.memory_recall`` and the real bge-m3-int8 ONNX
  profile is not on this host). The web owner is not exercised either — the
  proven ``fetch_url`` path lives in ``test_vertical_slice.py``.
* The run's tool write itself is NOT registered in the gateway undo log (the
  tools owner writes ArtifactService directly); only a gateway workspace-file
  PUT is recorded. Test 2 pins that boundary explicitly (one entry).
* The undo log is in-memory by contract (a gateway restart drops it) and
  ``ArtifactService`` revision/index state is that same per-test owner instance.
* Apps are never entered as context managers, so no lifespan runs (scheduler
  pollers / task pumps that belong to other compositions stay idle).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from services.gateway.config import DEFAULT_SCOPES, GatewayConfig
from services.gateway.service import create_app as create_gateway_app
from services.run.service import create_app as create_run_app
from tests.modules.run.support import (
    CALL,
    LOOPBACK_CLIENT,
    REQ,
    RUN,
    SESSION,
    USR,
    WS,
    acall,
    ctx_headers,
    make_config,
    next_virtual_port,
    parse_sse,
    sse_block,
    valid_run_spec,
)

TOOL_PATH = "notes/gateway-run.txt"
TOOL_CONTENT = b"artifact written by the real tools owner\n"
EDITED_CONTENT = b"rewritten through the gateway undo path\n"
USER_TURN = "把本轮结论写进 notes/gateway-run.txt"
FINAL_ANSWER = "已写入 notes/gateway-run.txt，本轮完成。"

STREAM_PATHS = ("/api/v1/chat/stream", "/internal/v1/model:generate")
FILES_URL = f"/internal/v1/workspaces/{WS}/files/{TOOL_PATH}"

_PROXY_ENV_VARS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
)
_ENV_KEYS = (
    "ATLAS_DATA_SERVICES_ROOT",
    "ATLAS_ARTIFACTS_STORAGE_ROOT",
    "ATLAS_ARTIFACTS_PREVIEW_SECRET",
    "ATLAS_ARTIFACTS_DOWNLOAD_SECRET",
) + _PROXY_ENV_VARS

# Per-test in-process routing tables. ``_WIRE`` records every URL the factory
# was asked to resolve so the tests can assert nothing ever left loopback.
_ASGI_APPS: dict[int, Any] = {}
_HTTP_HANDLERS: dict[int, Callable[[httpx.Request], httpx.Response]] = {}
_WIRE: list[str] = []


def _transport_factory(url: str) -> httpx.AsyncBaseTransport:
    """Resolve an upstream URL to an in-process transport; never dial out.

    Deliberate fail-closed behaviour: an unmapped URL raises instead of
    returning ``None`` (which would make httpx build a real network transport),
    so a wiring regression fails the test rather than silently using the network.
    """
    _WIRE.append(url)
    port = httpx.URL(url).port
    app = _ASGI_APPS.get(port)
    if app is not None:
        return httpx.ASGITransport(app=app)
    handler = _HTTP_HANDLERS.get(port)
    if handler is not None:
        return httpx.MockTransport(handler)
    raise AssertionError(f"unmapped upstream URL {url!r}: refusing a real connection")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def content_meta(data: bytes) -> dict[str, Any]:
    return {"sha256": sha256(data), "size_bytes": len(data)}


class ScriptedModel:
    """Scripted model owner: SSE over an in-process ``httpx.MockTransport``.

    The ONLY fake service in this module. It speaks the legacy M1 surface
    (``/api/v1/chat/stream``) with the internal event vocabulary the run
    orchestrator consumes (delta / usage / tool_call_start / tool_call_delta /
    finish), exactly like ``tests/modules/run/support.py::fake_model`` — but
    without that helper's reserved virtual port/socket, because this test must
    not bind anything at all.
    """

    def __init__(self, rounds: list[list[dict[str, Any]]]) -> None:
        if not rounds:
            raise ValueError("rounds must not be empty")
        self.rounds = rounds
        self.requests: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body: Any = None
        if request.content:
            try:
                body = json.loads(request.content)
            except json.JSONDecodeError:
                body = None
        self.requests.append({
            "method": request.method, "path": request.url.path, "body": body,
        })
        path = request.url.path
        if path == "/api/v1/models":
            return httpx.Response(200, json={"data": [{"id": "fake-chat"}]})
        if path == "/internal/v1/models":
            return httpx.Response(200, json=[{"name": "fake-chat", "provider": "fake",
                                              "available": True}])
        if path not in STREAM_PATHS:
            return httpx.Response(404, json={"error": {
                "code": "NOT_FOUND", "message": "no fake model route",
                "retryable": False, "request_id": REQ}})
        index = len(self.stream_requests()) - 1
        events = self.rounds[min(index, len(self.rounds) - 1)]
        chunks = b"".join(sse_block(event.get("type", "delta"), event) for event in events)
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"},
            content=chunks,
        )

    def stream_requests(self) -> list[dict[str, Any]]:
        return [record for record in self.requests if record["path"] in STREAM_PATHS]


def model_rounds() -> list[list[dict[str, Any]]]:
    return [
        [
            {"type": "tool_call_start", "index": 0, "id": CALL, "name": "write_file"},
            {"type": "tool_call_delta", "index": 0,
             "arguments": json.dumps({"path": TOOL_PATH,
                                      "content": TOOL_CONTENT.decode("utf-8")})},
            {"type": "finish", "reason": "tool_calls"},
        ],
        [
            {"type": "delta", "text": FINAL_ANSWER},
            {"type": "usage", "usage": {"prompt_tokens": 11, "completion_tokens": 6}},
            {"type": "finish", "reason": "stop"},
        ],
    ]


@pytest.fixture(autouse=True)
def _sanitized_proxy_env(monkeypatch: pytest.MonkeyPatch):
    """Keep every fake/owner strictly in-process (no system proxy can apply)."""
    for name in _PROXY_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    yield


class CrossOwnerEndToEndTests(unittest.IsolatedAsyncioTestCase):
    """gateway -> run -> REAL tools/artifacts + fake model, one full turn."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)

        # Synthetic env only; every data dir is this test's tmp root so the real
        # factories cannot touch repo state (ATLAS_DATA_SERVICES_ROOT also covers
        # the eager ``data_dir`` default evaluated inside create_apps).
        self._env = {key: os.environ.get(key) for key in _ENV_KEYS}
        os.environ["ATLAS_DATA_SERVICES_ROOT"] = str(self.tmp / "data-services")
        os.environ["ATLAS_ARTIFACTS_STORAGE_ROOT"] = str(self.tmp / "artifacts")
        os.environ["ATLAS_ARTIFACTS_PREVIEW_SECRET"] = "0" * 64
        os.environ["ATLAS_ARTIFACTS_DOWNLOAD_SECRET"] = "1" * 64
        for name in _PROXY_ENV_VARS:
            os.environ.pop(name, None)
        os.environ["NO_PROXY"] = "*"

        _ASGI_APPS.clear()
        _HTTP_HANDLERS.clear()
        _WIRE.clear()

        # One process, one shared ArtifactService: the real composition contract.
        from deploy.compose.tools_artifacts_app import create_apps
        self.tools_app, self.artifacts_app = create_apps()

        self.tools_port = next_virtual_port()
        self.artifacts_port = next_virtual_port()
        self.run_port = next_virtual_port()
        self.model_port = next_virtual_port()
        _ASGI_APPS[self.tools_port] = self.tools_app
        _ASGI_APPS[self.artifacts_port] = self.artifacts_app

        self.model = ScriptedModel(model_rounds())
        _HTTP_HANDLERS[self.model_port] = self.model.handler

        # run: REAL orchestration/persistence; tools + model resolved in-process.
        self.run_config = make_config(
            self.tmp,
            model_url=f"http://127.0.0.1:{self.model_port}",
            tools_url=f"http://127.0.0.1:{self.tools_port}",
            memory_url="",  # recall is opt-in off; no memory owner needed here
            cancel_grace_sec=0.3,
            approval_poll_sec=0.02,
        )
        self.run_app = create_run_app(config=self.run_config,
                                      transport_factory=_transport_factory)
        _ASGI_APPS[self.run_port] = self.run_app

        # gateway: REAL auth/idempotency/routes; run + artifacts + tools reachable
        # on virtual ports; nothing else is configured (fail-closed for the rest).
        self.gateway_config = GatewayConfig(
            token="",  # loopback composition caller; allow_loopback defaults on
            legacy_url="",
            run_url=f"http://127.0.0.1:{self.run_port}",
            model_url=f"http://127.0.0.1:{self.model_port}",
            tools_url=f"http://127.0.0.1:{self.tools_port}",
            memory_url="",
            artifacts_url=f"http://127.0.0.1:{self.artifacts_port}",
        )
        self.gateway = create_gateway_app(config=self.gateway_config,
                                          transport_factory=_transport_factory)

        self.spec = valid_run_spec(
            messages=[{"role": "user", "content": USER_TURN}],
            tool_policy={"allowed_tools": ["write_file"], "approval_policy": "default"},
            # Deliberately narrow: the gateway binds the authenticated tenant
            # principal on top (test 1 asserts the injected scopes won).
            principal={"principal_id": USR, "kind": "user",
                       "scopes": ["run:write", "run:read", "tools:execute"]},
        )

    async def asyncTearDown(self) -> None:
        state = getattr(getattr(self, "run_app", None), "state", None)
        run_service = getattr(state, "run_service", None)
        if run_service is not None:
            await run_service.aclose()
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if hasattr(self, "_tmp"):
            self._tmp.cleanup()

    # ------------------------------------------------------------------ helpers
    async def _gateway_call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.gateway, client=LOOPBACK_CLIENT,
                                        raise_app_exceptions=False)
        headers = {"X-Request-ID": REQ, **kwargs.pop("headers", {})}
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway",
                                     timeout=httpx.Timeout(30.0), trust_env=False) as client:
            return await client.request(method, path, headers=headers, **kwargs)

    async def _wait_gateway_state(self, states: tuple[str, ...] = ("succeeded", "failed"),
                                  timeout: float = 20.0) -> dict[str, Any]:
        """Poll the EXTERNAL gateway snapshot until the run is terminal.

        One reused AsyncClient for the whole loop (per-call client construction is
        a known Windows stall amplifier in this suite).
        """
        deadline = time.monotonic() + timeout
        snapshot: dict[str, Any] = {}
        transport = httpx.ASGITransport(app=self.gateway, client=LOOPBACK_CLIENT,
                                        raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway",
                                     timeout=httpx.Timeout(30.0), trust_env=False) as client:
            while time.monotonic() < deadline:
                response = await client.get(f"/api/v1/runs/{RUN}",
                                            headers={"X-Request-ID": REQ})
                if response.status_code == 200:
                    snapshot = response.json()
                    if snapshot.get("state") in states:
                        return snapshot
                await asyncio.sleep(0.03)
        raise AssertionError(f"run {RUN} did not reach {states}; last={snapshot}")

    async def _create_run(self) -> dict[str, Any]:
        response = await self._gateway_call(
            "POST", "/api/v1/runs", json=self.spec,
            headers={"Idempotency-Key": self.spec["idempotency_key"]},
        )
        self.assertEqual(response.status_code, 202, response.text)
        payload = response.json()
        self.assertEqual(payload["run_id"], RUN)
        return payload

    async def _drive_run_to_success(self) -> dict[str, Any]:
        await self._create_run()
        snapshot = await self._wait_gateway_state()
        self.assertEqual(snapshot["state"], "succeeded", snapshot)
        return snapshot

    def _assert_offline(self) -> None:
        """Every upstream the factory resolved stayed on loopback + known ports."""
        allowed = {self.tools_port, self.artifacts_port, self.run_port, self.model_port}
        for url in _WIRE:
            parsed = httpx.URL(url)
            self.assertEqual(parsed.host, "127.0.0.1", url)
            self.assertIn(parsed.port, allowed, url)
        self.assertEqual(os.environ.get("NO_PROXY"), "*")
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                     "http_proxy", "https_proxy", "all_proxy"):
            self.assertNotIn(name, os.environ)

    # ---------------------------------------------------------------- test 1
    async def test_full_turn_cross_owner_flow(self) -> None:
        # gateway -> REAL tools owner (catalog face): the model-facing tool the
        # scripted turn will call is genuinely registered by the composed owner.
        catalog = await self._gateway_call("GET", "/api/v1/tools")
        self.assertEqual(catalog.status_code, 200, catalog.text)
        self.assertIn("write_file", [tool["name"] for tool in catalog.json()["tools"]])

        created = await self._create_run()
        self.assertEqual(created["events_url"], f"/api/v1/runs/{RUN}/events")

        # gateway snapshot reflects the run terminal state and the final answer.
        snapshot = await self._wait_gateway_state()
        self.assertEqual(snapshot["state"], "succeeded", snapshot)
        self.assertEqual(snapshot["workspace_id"], WS)
        self.assertEqual(snapshot["session_id"], SESSION)
        self.assertIn(TOOL_PATH, snapshot["output"]["content"])
        self.assertIn(FINAL_ANSWER, snapshot["output"]["content"])
        self.assertEqual(snapshot["tool_calls"], 1)
        self.assertGreaterEqual(snapshot["steps"], 2)

        # Server-side principal binding: the gateway replaced the body claims with
        # the authenticated tenant scopes (without artifacts:write the real tool
        # owner would have refused the write with FORBIDDEN).
        stored = self.run_app.state.run_service.repository.get_run(RUN)
        self.assertIsNotNone(stored)
        stored_principal = stored["spec"]["principal"]
        self.assertEqual(stored_principal["principal_id"], USR)
        self.assertEqual(set(stored_principal["scopes"]), set(DEFAULT_SCOPES))
        self.assertIn("artifacts:write", stored_principal["scopes"])

        # The real tool call produced an artifact reference persisted with the run
        # (artifacts owner DTO shape validated by the run's frozen snapshot model).
        artifacts = snapshot["output"]["artifacts"]
        self.assertEqual(len(artifacts), 1, artifacts)
        ref = artifacts[0]
        self.assertRegex(ref["artifact_id"], r"^art_[0-9a-f-]{36}$")
        self.assertEqual(ref["uri"], f"artifact://{ref['artifact_id']}")
        self.assertEqual(ref["workspace_id"], WS)
        self.assertEqual(ref["created_by_run_id"], RUN)
        self.assertEqual(ref["media_type"], "text/plain")
        self.assertEqual(ref["sha256"], sha256(TOOL_CONTENT))
        self.assertEqual(ref["size_bytes"], len(TOOL_CONTENT))

        # Fake model observation: exactly one tool round. The second request
        # carries the REAL tool result as a tool message (result fed back).
        streams = self.model.stream_requests()
        self.assertEqual(len(streams), 2, [record["path"] for record in self.model.requests])
        offered = [tool["function"]["name"]
                   for tool in streams[0]["body"].get("tools", [])]
        self.assertIn("write_file", offered)
        tool_messages = [message for message in streams[1]["body"]["messages"]
                         if message["role"] == "tool"]
        self.assertTrue(tool_messages, streams[1]["body"]["messages"])
        self.assertTrue(any(TOOL_PATH in (message.get("content") or "")
                            for message in tool_messages))

        # Durable events replayed THROUGH the gateway SSE proxy (not the run
        # outbox directly): the same envelopes a real client would receive.
        events_response = await asyncio.wait_for(
            self._gateway_call("GET", f"/api/v1/runs/{RUN}/events"), timeout=25.0)
        self.assertEqual(events_response.status_code, 200, events_response.text)
        blocks = parse_sse(events_response.text)
        kinds = [block["event"] for block in blocks]
        for kind in ("run.queued", "run.tool.call", "run.tool.result", "run.succeeded"):
            self.assertIn(kind, kinds)
        self.assertEqual(kinds[0], "run.queued")
        self.assertEqual(kinds[-1], "run.succeeded")
        seqs = [block["data"]["seq"] for block in blocks]
        self.assertEqual(seqs, sorted(seqs), seqs)
        self.assertEqual(seqs[0], 1)
        for envelope in (block["data"] for block in blocks):
            self.assertEqual(envelope["run_id"], RUN)
            self.assertEqual(envelope["workspace_id"], WS)
            self.assertEqual(envelope["principal_id"], USR)
            self.assertEqual(envelope["schema_version"], 1)
            self.assertEqual(envelope["producer"], "run")
            self.assertEqual(envelope["persistence"], "durable")
        self.assertEqual(snapshot["last_seq"], seqs[-1])

        tool_result_event = next(block["data"] for block in blocks
                                 if block["event"] == "run.tool.result")
        payload = tool_result_event["payload"]
        self.assertEqual(payload["name"], "write_file")
        self.assertEqual(payload["status"], "succeeded")
        self.assertIn(TOOL_PATH, payload["result"]["text"])
        self.assertEqual(payload["result"]["effect"]["outcome"], "committed")
        self.assertEqual(payload["result"]["artifacts"][0]["artifact_id"],
                         ref["artifact_id"])

        # Artifacts owner read-back THROUGH the gateway: byte-identical to what
        # the tools owner wrote, tagged with this run as the writer.
        metadata = await self._gateway_call("GET", FILES_URL)
        self.assertEqual(metadata.status_code, 200, metadata.text)
        node = metadata.json()
        self.assertEqual(node["workspace_id"], WS)
        self.assertEqual(node["path"], TOOL_PATH)
        self.assertEqual(node["media_type"], "text/plain")
        self.assertEqual(node["size_bytes"], len(TOOL_CONTENT))
        self.assertEqual(node["sha256"], sha256(TOOL_CONTENT))
        self.assertEqual(node["updated_by_run_id"], RUN)
        content = await self._gateway_call("GET", FILES_URL, params={"content": "true"})
        self.assertEqual(content.status_code, 200, content.text)
        self.assertEqual(content.content, TOOL_CONTENT)

        # Session projection: user turn + tool result + assistant answer persisted.
        messages = (await acall(
            self.run_app, "GET", f"/internal/v1/sessions/{SESSION}/messages",
            headers=ctx_headers(),
        )).json()
        roles = [message["role"] for message in messages]
        for role in ("user", "tool", "assistant"):
            self.assertIn(role, roles)
        self.assertEqual(messages[0]["content"], USER_TURN)
        tool_texts = " ".join(message.get("content") or ""
                              for message in messages if message["role"] == "tool")
        self.assertIn(TOOL_PATH, tool_texts)
        assistant = [message for message in messages if message["role"] == "assistant"]
        self.assertTrue(assistant)
        self.assertEqual(assistant[-1]["content"], FINAL_ANSWER)

        # Durability on disk, independent of the live app: a fresh repository on
        # the same SQLite file reads back the terminal state, the durable events
        # and the session projection (tool result included).
        from services.run.repository import RunRepository
        reopened = RunRepository(self.run_config.db_path)
        persisted = reopened.get_run(RUN)
        self.assertIsNotNone(persisted)
        self.assertEqual(persisted["state"], "succeeded")
        persisted_kinds = [event["type"] for event in reopened.events(RUN)]
        self.assertIn("run.tool.result", persisted_kinds)
        self.assertIn("run.succeeded", persisted_kinds)
        history = reopened.store.history(SESSION)
        self.assertTrue(any(message["role"] == "tool"
                            and TOOL_PATH in (message.get("content") or "")
                            for message in history))
        self.assertTrue(any(message["role"] == "assistant"
                            and message.get("content") == FINAL_ANSWER
                            for message in history))

        self._assert_offline()

    # ---------------------------------------------------------------- test 2
    async def test_gateway_artifact_write_is_undoable(self) -> None:
        # The artifact must originate from the run's real tool execution.
        snapshot = await self._drive_run_to_success()
        self.assertEqual(snapshot["output"]["artifacts"][0]["sha256"],
                         sha256(TOOL_CONTENT))

        current = await self._gateway_call("GET", FILES_URL)
        self.assertEqual(current.status_code, 200, current.text)
        etag = current.json()["etag"]

        # A reversible gateway write over the tool-written artifact.
        written = await self._gateway_call(
            "PUT", FILES_URL, content=EDITED_CONTENT,
            headers={"X-Run-ID": RUN, "If-Match": etag, "Content-Type": "text/plain"},
        )
        self.assertEqual(written.status_code, 200, written.text)
        body = written.json()
        self.assertEqual(body["file"]["path"], TOOL_PATH)
        self.assertEqual(body["file"]["revision"], 2)
        self.assertEqual(body["file"]["sha256"], sha256(EDITED_CONTENT))
        self.assertEqual(body["file"]["updated_by_run_id"], RUN)

        # Entry recorded: exactly one (the run's own tool write is NOT recorded by
        # the tools owner — only gateway workspace-file writes are reversible).
        listing = await self._gateway_call("GET", "/api/undo")
        self.assertEqual(listing.status_code, 200, listing.text)
        entries = listing.json()["entries"]
        self.assertEqual(len(entries), 1, entries)
        entry = entries[0]
        self.assertRegex(entry["action_id"], r"^undo_[0-9a-f-]{36}$")
        self.assertEqual(entry["workspace_id"], WS)
        self.assertEqual(entry["run_id"], RUN)
        self.assertEqual(entry["kind"], "artifact.file_write")
        self.assertEqual(entry["target"], TOOL_PATH)
        self.assertEqual(entry["before"], content_meta(TOOL_CONTENT))
        self.assertEqual(entry["after"], content_meta(EDITED_CONTENT))
        self.assertFalse(entry["undone"])
        action_id = entry["action_id"]

        # undo -> the REAL artifacts owner restores the tool-written bytes.
        undone = await self._gateway_call("POST", f"/api/undo/{action_id}/undo")
        self.assertEqual(undone.status_code, 200, undone.text)
        self.assertTrue(undone.json()["undone"])
        restored = await self._gateway_call("GET", FILES_URL, params={"content": "true"})
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.content, TOOL_CONTENT)
        restored_meta = (await self._gateway_call("GET", FILES_URL)).json()
        self.assertEqual(restored_meta["sha256"], sha256(TOOL_CONTENT))
        self.assertEqual(restored_meta["revision"], 3)
        # The inverse reuses the run's write-audit context.
        self.assertEqual(restored_meta["updated_by_run_id"], RUN)

        # redo -> the gateway bytes are re-applied; undo is idempotent afterwards.
        redone = await self._gateway_call("POST", f"/api/undo/{action_id}/redo")
        self.assertEqual(redone.status_code, 200, redone.text)
        self.assertFalse(redone.json()["undone"])
        reapplied = await self._gateway_call("GET", FILES_URL, params={"content": "true"})
        self.assertEqual(reapplied.content, EDITED_CONTENT)
        undone_again = await self._gateway_call("POST", f"/api/undo/{action_id}/undo")
        self.assertEqual(undone_again.status_code, 200, undone_again.text)
        self.assertTrue(undone_again.json()["undone"])
        final = await self._gateway_call("GET", FILES_URL, params={"content": "true"})
        self.assertEqual(final.content, TOOL_CONTENT)

        # The reversible write never touched anything outside the artifacts owner.
        self._assert_offline()