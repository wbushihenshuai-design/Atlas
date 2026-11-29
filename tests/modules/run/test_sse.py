"""SSE semantics: replay cursors, 409/410, heartbeat, terminal, backpressure.

contracts/events.md. Buffered ASGI calls cover cursor/replay semantics; real
TCP (LiveServer, port 0) covers heartbeat timing, backpressure and disconnect.
"""
from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path

import httpx

from tests.modules.run.support import (
    RUN,
    USR,
    WS,
    LiveServer,
    acall,
    ctx_headers,
    create_headers,
    fake_memory,
    fake_model,
    fake_tools,
    make_app,
    make_config,
    parse_sse,
    valid_run_spec,
    wait_state,
)
from tests.modules.run.test_dto import validator


class SseTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.model = fake_model()
        self.tools = fake_tools()
        self.memory = fake_memory()
        self._used_live = False

    def build(self, **overrides):
        config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            **overrides,
        )
        self.app = make_app(config)
        return self.app

    async def asyncTearDown(self):
        if getattr(self, "app", None) is not None and not self._used_live:
            await self.app.state.run_service.aclose()
        for fake in getattr(self, "_real_fakes", []):
            fake.stop_real()
        self._tmp.cleanup()

    def real_model(self, **kwargs):
        from tests.modules.run.support import ThreadGate

        gate = kwargs.pop("gate", None) or ThreadGate()
        self.model = fake_model(gate=gate, **kwargs)
        self.model.start_real()
        self._real_fakes = getattr(self, "_real_fakes", []) + [self.model]
        return gate

    async def create_and_finish(self, **spec_overrides):
        self.build()
        spec = valid_run_spec(**spec_overrides)
        response = await acall(self.app, "POST", "/internal/v1/runs", json=spec,
                               headers=create_headers(spec))
        self.assertEqual(response.status_code, 202)
        await wait_state(self.app, RUN, ("succeeded",))
        return spec

    async def get_events(self, *, headers=None, params=None, run_id=RUN):
        return await acall(self.app, "GET", f"/internal/v1/runs/{run_id}/events",
                           headers=headers or ctx_headers(), params=params)

    async def live_create(self, server, spec=None):
        """Create via the live server so workers and SSE share the uvicorn loop."""
        spec = spec or valid_run_spec()
        async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
            response = await client.post(f"{server.url}/internal/v1/runs", json=spec,
                                         headers=create_headers(spec))
        self.assertEqual(response.status_code, 202, response.text)
        return spec

    async def live_snapshot(self, server, run_id=RUN):
        async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
            response = await client.get(f"{server.url}/internal/v1/runs/{run_id}", headers=ctx_headers())
        return response.json()

    async def live_wait(self, server, states, run_id=RUN, timeout=8.0):
        deadline = time.monotonic() + timeout
        snapshot = {}
        while time.monotonic() < deadline:
            snapshot = await self.live_snapshot(server, run_id)
            if snapshot.get("state") in states:
                return snapshot
            await asyncio.sleep(0.03)
        raise AssertionError(f"live run did not reach {states}: {snapshot}")


class ReplayCursorTests(SseTestBase):
    async def test_after_seq_replays_only_later_events(self):
        await self.create_and_finish()
        full = parse_sse((await self.get_events()).text)
        self.assertGreaterEqual(len(full), 4)
        partial = parse_sse((await self.get_events(params={"after_seq": 2})).text)
        self.assertEqual([e["data"]["seq"] for e in partial],
                         [e["data"]["seq"] for e in full if e["data"]["seq"] > 2])
        for event in partial:
            validator("run-event.schema.json").validate(event["data"])

    async def test_last_event_id_resumes_after_that_event(self):
        await self.create_and_finish()
        full = parse_sse((await self.get_events()).text)
        anchor = full[1]
        headers = ctx_headers(**{"Last-Event-ID": anchor["id"]})
        resumed = parse_sse((await self.get_events(headers=headers)).text)
        self.assertEqual([e["data"]["seq"] for e in resumed],
                         [e["data"]["seq"] for e in full if e["data"]["seq"] > anchor["data"]["seq"]])

    async def test_header_wins_and_must_match_after_seq(self):
        await self.create_and_finish()
        full = parse_sse((await self.get_events()).text)
        anchor = full[1]
        headers = ctx_headers(**{"Last-Event-ID": anchor["id"]})
        ok = await self.get_events(headers=headers, params={"after_seq": anchor["data"]["seq"]})
        self.assertEqual(ok.status_code, 200)
        conflict = await self.get_events(headers=headers, params={"after_seq": 0})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error"]["code"], "CONFLICT")

    async def test_unknown_last_event_id_409(self):
        await self.create_and_finish()
        headers = ctx_headers(**{"Last-Event-ID": "evt_019b0000-0000-7000-8000-0000000000ff"})
        response = await self.get_events(headers=headers)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "CONFLICT")

    async def test_malformed_last_event_id_400(self):
        await self.create_and_finish()
        headers = ctx_headers(**{"Last-Event-ID": "not-an-event-id"})
        response = await self.get_events(headers=headers)
        self.assertEqual(response.status_code, 400)

    async def test_invalid_after_seq_400(self):
        await self.create_and_finish()
        response = await self.get_events(params={"after_seq": "-1"})
        self.assertEqual(response.status_code, 400)
        response = await self.get_events(params={"after_seq": "abc"})
        self.assertEqual(response.status_code, 400)

    async def test_after_seq_ahead_of_latest_409(self):
        await self.create_and_finish()
        response = await self.get_events(params={"after_seq": 9999})
        self.assertEqual(response.status_code, 409)

    async def test_evicted_window_410_with_recovery_fields(self):
        self.build(replay_capacity=3)
        spec = valid_run_spec()
        await acall(self.app, "POST", "/internal/v1/runs", json=spec, headers=create_headers(spec))
        await wait_state(self.app, RUN, ("succeeded",))
        response = await self.get_events(params={"after_seq": 0})
        self.assertEqual(response.status_code, 410)
        body = response.json()
        self.assertEqual(body["error"]["code"], "REPLAY_EXPIRED")
        self.assertEqual(body["run_id"], RUN)
        self.assertIn("oldest_available_seq", body)
        self.assertIn("latest_seq", body)
        self.assertGreater(body["oldest_available_seq"], 1)
        # Snapshot recovery flow (events.md #3): snapshot last_seq → reconnect.
        snapshot = (await acall(self.app, "GET", f"/internal/v1/runs/{RUN}", headers=ctx_headers())).json()
        self.assertEqual(snapshot["last_seq"], body["latest_seq"])
        resumed = await self.get_events(params={"after_seq": snapshot["last_seq"]})
        self.assertEqual(resumed.status_code, 200)

    async def test_evicted_last_event_id_410_not_409(self):
        self.build(replay_capacity=3)
        spec = valid_run_spec()
        await acall(self.app, "POST", "/internal/v1/runs", json=spec, headers=create_headers(spec))
        # Capture the first event id before eviction completes.
        service = self.app.state.run_service
        await wait_state(self.app, RUN, ("succeeded",))
        tombstones = service.outbox._tombstones.get(RUN, {})
        self.assertTrue(tombstones, "expected evicted event tombstones")
        evicted_id = next(iter(tombstones))
        headers = ctx_headers(**{"Last-Event-ID": evicted_id})
        response = await self.get_events(headers=headers)
        self.assertEqual(response.status_code, 410)

    async def test_terminal_reconnect_replays_same_terminal(self):
        await self.create_and_finish()
        first = parse_sse((await self.get_events()).text)
        second = parse_sse((await self.get_events()).text)
        self.assertEqual(first[-1]["event"], "run.succeeded")
        self.assertEqual(second[-1]["event"], "run.succeeded")
        self.assertEqual(first[-1]["id"], second[-1]["id"])
        snapshot = (await acall(self.app, "GET", f"/internal/v1/runs/{RUN}", headers=ctx_headers())).json()
        self.assertEqual(snapshot["last_seq"], second[-1]["data"]["seq"])

    async def test_unknown_run_events_404(self):
        self.build()
        response = await self.get_events(run_id="run_019b0000-0000-7000-8000-00000000000b")
        self.assertEqual(response.status_code, 404)


class HeartbeatTests(SseTestBase):
    async def test_subscribe_emits_transient_heartbeat_when_idle(self):
        gate = asyncio.Event()
        self.model = fake_model(gate=gate)
        self.build(heartbeat_sec=0.05)
        spec = valid_run_spec()
        await acall(self.app, "POST", "/internal/v1/runs", json=spec, headers=create_headers(spec))
        await wait_state(self.app, RUN, ("running",))
        service = self.app.state.run_service
        latest = service.outbox.latest_seq(RUN)
        stream = service.outbox.subscribe(
            RUN, after_seq=latest, request_id=spec["request_id"], workspace_id=spec["workspace_id"],
            principal_id=spec["principal"]["principal_id"], heartbeat_sec=0.05,
        )
        heartbeat = await asyncio.wait_for(stream.__anext__(), 2)
        self.assertEqual(heartbeat["type"], "stream.heartbeat")
        self.assertEqual(heartbeat["persistence"], "transient")
        self.assertEqual(heartbeat["seq"], latest)
        self.assertEqual(heartbeat["payload"]["last_committed_seq"], latest)
        self.assertIn("server_time", heartbeat["payload"])
        validator("run-event.schema.json").validate(heartbeat)
        # Heartbeats never enter the replay log nor advance Last-Event-ID.
        self.assertEqual(service.outbox.latest_seq(RUN), latest)
        await stream.aclose()
        gate.set()
        await wait_state(self.app, RUN, ("succeeded",))

    async def test_subscribe_closes_when_terminal_already_delivered(self):
        await self.create_and_finish()
        service = self.app.state.run_service
        latest = service.outbox.latest_seq(RUN)
        stream = service.outbox.subscribe(
            RUN, after_seq=latest, request_id="req_019b0000-0000-7000-8000-000000000001",
            workspace_id="ws_019b0000-0000-7000-8000-000000000002",
            principal_id="usr_019b0000-0000-7000-8000-000000000005", heartbeat_sec=0.05,
        )
        with self.assertRaises(StopAsyncIteration):
            await asyncio.wait_for(stream.__anext__(), 1)

    async def test_sse_heartbeat_has_no_id_field(self):
        gate = self.real_model()
        self.build(heartbeat_sec=0.05)
        self._used_live = True
        with LiveServer(self.app) as server:
            await self.live_create(server)
            await self.live_wait(server, ("running",))
            frames: list[str] = []
            async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                async with client.stream("GET", f"{server.url}/internal/v1/runs/{RUN}/events",
                                         headers=ctx_headers()) as response:
                    self.assertEqual(response.status_code, 200)
                    buffer = ""
                    async for chunk in response.aiter_text():
                        buffer += chunk
                        while "\n\n" in buffer:
                            block, buffer = buffer.split("\n\n", 1)
                            frames.append(block)
                        if any("stream.heartbeat" in f for f in frames):
                            break
            heartbeat = next(f for f in frames if "stream.heartbeat" in f)
            self.assertNotIn("id:", heartbeat)
            parsed = parse_sse(heartbeat + "\n\n")[0]
            self.assertIsNone(parsed["id"])
            self.assertEqual(parsed["data"]["persistence"], "transient")
            self.assertEqual(parsed["data"]["payload"]["last_committed_seq"], parsed["data"]["seq"])
            gate.set()
            await self.live_wait(server, ("succeeded",))


class BackpressureAndDisconnectTests(SseTestBase):
    async def test_backpressure_closes_and_reconnect_recovers_all_durable(self):
        # Driven at the SSE generator level (the exact body StreamingResponse
        # consumes): a stalled consumer fills the bounded queue; durable events
        # are never dropped, stream.backpressure is sent, then the stream closes.
        # Socket-buffer independent (Windows loopback autotuning absorbs MBs).
        from services.run.context import RequestContext

        big_round = [{"type": "delta", "text": "x" * 1000} for _ in range(300)]
        big_round.append({"type": "finish", "reason": "stop"})
        self.model = fake_model(rounds=[big_round])
        self.build(sse_queue_capacity=2, sse_backpressure_close_sec=0.2, heartbeat_sec=30)
        spec = valid_run_spec()
        spec["budget"]["max_output_tokens"] = 1_000_000
        await acall(self.app, "POST", "/internal/v1/runs", json=spec, headers=create_headers(spec))
        await wait_state(self.app, RUN, ("succeeded",))
        service = self.app.state.run_service
        ctx = RequestContext(request_id=spec["request_id"], workspace_id=WS, principal_id=USR,
                             scopes=["run:read"])
        stream = service.sse_stream(RUN, ctx, cursor=0, authorized_reasoning=False)
        first = await asyncio.wait_for(stream.__anext__(), 5)
        await asyncio.sleep(0.5)  # stalled consumer: the pump fills the queue and closes
        frames = [first]
        async for frame in stream:
            frames.append(frame)
        parsed = [parse_sse(f)[0] for f in frames]
        self.assertEqual(parsed[-1]["event"], "stream.backpressure")
        self.assertEqual(parsed[-1]["data"]["persistence"], "transient")
        self.assertIsNone(parsed[-1]["id"])
        durable_seqs = [e["data"]["seq"] for e in parsed if e["data"]["persistence"] == "durable"]
        self.assertTrue(durable_seqs)
        last_durable = max(durable_seqs)
        # Reconnect from the last durable position: nothing was lost.
        response = await self.get_events(params={"after_seq": last_durable})
        self.assertEqual(response.status_code, 200)
        resumed = parse_sse(response.text)
        all_seqs = sorted(set(durable_seqs) | {e["data"]["seq"] for e in resumed})
        self.assertEqual(all_seqs, list(range(1, all_seqs[-1] + 1)))
        self.assertEqual(resumed[-1]["event"], "run.succeeded")
        self.assertEqual(all_seqs[-1], service.outbox.latest_seq(RUN))

    async def test_client_disconnect_does_not_cancel_run(self):
        gate = self.real_model()
        self.build(heartbeat_sec=30)
        self._used_live = True
        with LiveServer(self.app) as server:
            await self.live_create(server)
            await self.live_wait(server, ("running",))
            async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                async with client.stream("GET", f"{server.url}/internal/v1/runs/{RUN}/events",
                                         headers=ctx_headers()) as response:
                    async for _chunk in response.aiter_bytes():
                        break  # read one chunk, then disconnect
            await asyncio.sleep(0.15)
            snapshot = await self.live_snapshot(server)
            self.assertIn(snapshot["state"], ("queued", "running"))
            gate.set()
            await self.live_wait(server, ("succeeded",))


class LiveIncrementalTests(SseTestBase):
    async def test_deltas_arrive_incrementally_not_buffered(self):
        gate = self.real_model(rounds=[[
            {"type": "delta", "text": "第一块"},
            {"type": "delta", "text": "第二块"},
            {"type": "finish", "reason": "stop"},
        ]])
        self.build(heartbeat_sec=30)
        self._used_live = True
        with LiveServer(self.app) as server:
            await self.live_create(server)
            async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
                async with client.stream("GET", f"{server.url}/internal/v1/runs/{RUN}/events",
                                         headers=ctx_headers()) as response:
                    first_delta = None
                    rest = ""
                    buffer = ""
                    gate_opened = False
                    deadline = time.monotonic() + 5
                    async for chunk in response.aiter_text():
                        buffer += chunk
                        if not gate_opened:
                            if "第一块" in buffer:
                                first_delta = buffer
                                gate.set()
                                gate_opened = True
                                rest = buffer
                            elif time.monotonic() > deadline:
                                break
                        else:
                            rest += chunk
                            if "run.succeeded" in rest:
                                break
                    self.assertIsNotNone(first_delta, "first delta must arrive before the gate opens")
                    self.assertNotIn("第二块", first_delta)
                    self.assertIn("第二块", rest)
                    self.assertIn("run.succeeded", rest)
            await self.live_wait(server, ("succeeded",))
