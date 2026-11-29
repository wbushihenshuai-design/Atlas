"""v1 run routes: creation, snapshot, SSE events, cancel, recover, children."""
from __future__ import annotations

import asyncio
import json
import threading
import unittest

import httpx

from tests.modules.gateway.support import (
    EVT1,
    EVT2,
    EVT3,
    PARENT_RUN,
    PRINCIPAL,
    REQ,
    RUN,
    SESSION,
    WORKSPACE,
    LiveGateway,
    call,
    closed_port_url,
    default_run_events,
    fake_run,
    make_app,
    parse_sse,
    run_event,
    valid_run_spec,
)

KEY = "test-run-key-0001"


class RunCreationTests(unittest.TestCase):
    def setUp(self):
        self.run = fake_run()
        self.app = make_app(run_url=self.run.url)

    def create(self, spec=None, headers=None):
        spec = spec if spec is not None else valid_run_spec()
        base = {"Idempotency-Key": spec["idempotency_key"], "X-Request-ID": REQ}
        if headers:
            base.update(headers)
        return call(self.app, "POST", "/api/v1/runs", json=spec, headers=base)

    def test_create_run_returns_202_and_binds_context(self):
        response = self.create()
        self.assertEqual(response.status_code, 202)
        body = response.json()
        self.assertEqual(body["run_id"], RUN)
        self.assertEqual(body["events_url"], f"/api/v1/runs/{RUN}/events")
        self.assertEqual(response.headers["x-request-id"], REQ)
        recorded = self.run.requests_to("POST", "/internal/v1/runs")[0]
        forwarded = json.loads(recorded["body"])
        self.assertEqual(forwarded["request_id"], REQ)
        self.assertEqual(forwarded["principal"]["principal_id"], PRINCIPAL)
        self.assertEqual(forwarded["workspace_id"], WORKSPACE)
        self.assertEqual(forwarded["session_id"], SESSION)
        self.assertEqual(recorded["headers"]["x-request-id"], REQ)
        self.assertEqual(recorded["headers"]["x-run-id"], RUN)
        self.assertEqual(recorded["headers"]["x-workspace-id"], WORKSPACE)
        self.assertEqual(recorded["headers"]["idempotency-key"], KEY)
        self.assertIn("run:write", recorded["headers"]["x-scopes"])

    def test_create_run_requires_idempotency_key(self):
        response = call(self.app, "POST", "/api/v1/runs", json=valid_run_spec())
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "VALIDATION_FAILED")
        self.assertEqual(self.run.requests_to("POST", "/internal/v1/runs"), [])

    def test_create_run_header_key_must_match_spec(self):
        response = self.create(headers={"Idempotency-Key": "different-key-0002"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "VALIDATION_FAILED")

    def test_unknown_json_field_is_rejected(self):
        response = self.create(spec=valid_run_spec(surprise_field=1))
        self.assertEqual(response.status_code, 400)
        error = response.json()["error"]
        self.assertEqual(error["code"], "VALIDATION_FAILED")
        self.assertIn("fields", error["details"])

    def test_invalid_budget_is_rejected(self):
        for budget in (
            {"max_steps": 0}, {"max_steps": 101}, {"max_elapsed_ms": 999},
            {"max_elapsed_ms": 3600001}, {"max_tool_calls": -1}, {"max_output_tokens": 0},
        ):
            spec = valid_run_spec()
            spec["budget"].update(budget)
            response = self.create(spec=spec)
            self.assertEqual(response.status_code, 400, budget)
            self.assertEqual(response.json()["error"]["code"], "VALIDATION_FAILED")

    def test_invalid_deadline_format_is_rejected(self):
        spec = valid_run_spec()
        spec["budget"]["deadline_at"] = "yesterday"
        response = self.create(spec=spec)
        self.assertEqual(response.status_code, 400)

    def test_invalid_ids_are_rejected(self):
        for overrides in ({"run_id": "run_xyz"}, {"session_id": "bogus"},
                          {"workspace_id": "ws_123"}, {"parent_run_id": "nope"}):
            response = self.create(spec=valid_run_spec(**overrides))
            self.assertEqual(response.status_code, 400, overrides)

    def test_legacy_session_id_shape_is_accepted(self):
        response = self.create(spec=valid_run_spec(session_id="s_aaaaaaaaaaaa"))
        self.assertEqual(response.status_code, 202)

    def test_workspace_mismatch_is_forbidden(self):
        response = self.create(spec=valid_run_spec(
            workspace_id="ws_ffffffff-ffff-4fff-8fff-ffffffffffff",
        ))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "FORBIDDEN")

    def test_client_principal_claim_is_overridden(self):
        spec = valid_run_spec()
        spec["principal"] = {"principal_id": "usr_ffffffff-ffff-4fff-8fff-ffffffffffff",
                             "kind": "service", "scopes": ["run:write"]}
        response = self.create(spec=spec)
        self.assertEqual(response.status_code, 202)
        forwarded = json.loads(self.run.requests_to("POST", "/internal/v1/runs")[0]["body"])
        self.assertEqual(forwarded["principal"]["principal_id"], PRINCIPAL)
        self.assertEqual(forwarded["principal"]["kind"], "user")

    def test_missing_required_field_is_rejected(self):
        spec = valid_run_spec()
        del spec["budget"]
        response = self.create(spec=spec)
        self.assertEqual(response.status_code, 400)

    def test_empty_messages_is_rejected(self):
        response = self.create(spec=valid_run_spec(messages=[]))
        self.assertEqual(response.status_code, 400)

    def test_invalid_json_body_is_rejected(self):
        response = call(self.app, "POST", "/api/v1/runs", content=b"{not-json",
                        headers={"Content-Type": "application/json", "Idempotency-Key": KEY})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "VALIDATION_FAILED")

    def test_children_route_binds_parent(self):
        spec = valid_run_spec(parent_run_id=PARENT_RUN, run_id="run_019b0000-0000-7000-8000-00000000000b")
        response = call(self.app, "POST", f"/api/v1/runs/{PARENT_RUN}/children", json=spec,
                        headers={"Idempotency-Key": spec["idempotency_key"]})
        self.assertEqual(response.status_code, 202)
        recorded = self.run.requests_to("POST", f"/internal/v1/runs/{PARENT_RUN}/children")
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["headers"]["x-parent-run-id"], PARENT_RUN)

    def test_children_parent_mismatch_is_rejected(self):
        spec = valid_run_spec(parent_run_id=RUN)
        response = call(self.app, "POST", f"/api/v1/runs/{PARENT_RUN}/children", json=spec,
                        headers={"Idempotency-Key": spec["idempotency_key"]})
        self.assertEqual(response.status_code, 400)

    def test_run_upstream_down_maps_to_envelope(self):
        app = make_app(run_url=closed_port_url(), upstream_timeout_ms=1000)
        response = call(app, "POST", "/api/v1/runs", json=valid_run_spec(),
                        headers={"Idempotency-Key": KEY})
        self.assertIn(response.status_code, (503, 504))
        self.assertIn(response.json()["error"]["code"], ("UPSTREAM_UNAVAILABLE", "UPSTREAM_TIMEOUT"))
        self.assertTrue(response.json()["error"]["retryable"])


class RunSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.run = fake_run()
        self.app = make_app(run_url=self.run.url)

    def test_snapshot_strips_raw_reasoning_by_default(self):
        response = call(self.app, "GET", f"/api/v1/runs/{RUN}")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["run_id"], RUN)
        self.assertEqual(body["output"]["content"], "你好！")
        self.assertEqual(body["output"]["reasoning_summary"], "已生成简短中文问候。")
        self.assertNotIn("reasoning_content", body["output"])
        self.assertNotIn("内部推理", response.text)

    def test_snapshot_keeps_reasoning_with_flag_and_scope(self):
        app = make_app(run_url=self.run.url,
                       feature_flags={"reasoning.raw_internal": True},
                       scopes=("run:read", "reasoning:read"))
        response = call(app, "GET", f"/api/v1/runs/{RUN}")
        self.assertEqual(response.status_code, 200)
        self.assertIn("reasoning_content", response.json()["output"])

    def test_snapshot_strips_reasoning_when_flag_on_but_scope_missing(self):
        app = make_app(run_url=self.run.url, feature_flags={"reasoning.raw_internal": True})
        response = call(app, "GET", f"/api/v1/runs/{RUN}")
        self.assertNotIn("reasoning_content", response.json()["output"])

    def test_invalid_run_id_is_rejected(self):
        response = call(self.app, "GET", "/api/v1/runs/not-a-run-id")
        self.assertEqual(response.status_code, 400)

    def test_upstream_not_found_envelope_is_propagated(self):
        self.run.route("GET", f"/internal/v1/runs/{RUN}", status=404, json={"error": {
            "code": "NOT_FOUND", "message": "run missing", "retryable": False,
            "request_id": "req_ffffffff-ffff-4fff-8fff-ffffffffffff",
        }})
        response = call(self.app, "GET", f"/api/v1/runs/{RUN}", headers={"X-Request-ID": REQ})
        self.assertEqual(response.status_code, 404)
        error = response.json()["error"]
        self.assertEqual(error["code"], "NOT_FOUND")
        self.assertEqual(error["message"], "run missing")
        self.assertEqual(error["request_id"], REQ)


class RunEventsTests(unittest.TestCase):
    def setUp(self):
        self.run = fake_run()
        self.app = make_app(run_url=self.run.url)

    def test_events_stream_full_envelopes_and_strip_reasoning(self):
        response = call(self.app, "GET", f"/api/v1/runs/{RUN}/events")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        events = parse_sse(response.text)
        self.assertEqual([e["id"] for e in events], [EVT1, EVT2, EVT3])
        self.assertEqual([e["event"] for e in events],
                         ["run.queued", "run.output.delta", "run.succeeded"])
        delta = events[1]["data"]
        self.assertEqual(delta["event_id"], EVT2)
        self.assertEqual(delta["run_id"], RUN)
        self.assertEqual(delta["workspace_id"], WORKSPACE)
        self.assertEqual(delta["schema_version"], 1)
        self.assertEqual(delta["payload"]["content_delta"], "你好")
        self.assertEqual(delta["payload"]["reasoning_content_delta"], "")
        self.assertNotIn("内部推理增量", response.text)
        self.assertEqual(events[2]["data"]["payload"]["state"], "succeeded")

    def test_events_keep_reasoning_when_authorized(self):
        app = make_app(run_url=self.run.url,
                       feature_flags={"reasoning.raw_internal": True},
                       scopes=("run:read", "reasoning:read"))
        response = call(app, "GET", f"/api/v1/runs/{RUN}/events")
        events = parse_sse(response.text)
        self.assertEqual(events[1]["data"]["payload"]["reasoning_content_delta"], "内部推理增量")

    def test_after_seq_is_forwarded_and_replays_tail(self):
        response = call(self.app, "GET", f"/api/v1/runs/{RUN}/events", params={"after_seq": 2})
        events = parse_sse(response.text)
        self.assertEqual([e["id"] for e in events], [EVT3])
        recorded = self.run.requests_to("GET", f"/internal/v1/runs/{RUN}/events")[0]
        self.assertEqual(recorded["query"], {"after_seq": ["2"]})

    def test_last_event_id_is_forwarded(self):
        response = call(self.app, "GET", f"/api/v1/runs/{RUN}/events",
                        headers={"Last-Event-ID": EVT1})
        events = parse_sse(response.text)
        self.assertEqual([e["id"] for e in events], [EVT2, EVT3])
        recorded = self.run.requests_to("GET", f"/internal/v1/runs/{RUN}/events")[0]
        self.assertEqual(recorded["headers"]["last-event-id"], EVT1)

    def test_invalid_replay_parameters_are_rejected(self):
        bad_seq = call(self.app, "GET", f"/api/v1/runs/{RUN}/events", params={"after_seq": "-1"})
        self.assertEqual(bad_seq.status_code, 400)
        bad_id = call(self.app, "GET", f"/api/v1/runs/{RUN}/events",
                      headers={"Last-Event-ID": "evt_bogus"})
        self.assertEqual(bad_id.status_code, 400)

    def test_410_replay_window_response_passes_through(self):
        self.run.route("GET", f"/internal/v1/runs/{RUN}/events", status=410, json={
            "run_id": RUN, "oldest_available_seq": 5, "latest_seq": 9,
        })
        response = call(self.app, "GET", f"/api/v1/runs/{RUN}/events")
        self.assertEqual(response.status_code, 410)
        self.assertEqual(response.json(), {"run_id": RUN, "oldest_available_seq": 5, "latest_seq": 9})

    def test_409_conflict_envelope_passes_through(self):
        self.run.route("GET", f"/internal/v1/runs/{RUN}/events", status=409, json={"error": {
            "code": "CONFLICT", "message": "unknown Last-Event-ID", "retryable": False,
            "request_id": REQ,
        }})
        response = call(self.app, "GET", f"/api/v1/runs/{RUN}/events")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "CONFLICT")

    def test_heartbeat_has_no_sse_id_and_passes_through(self):
        heartbeat = run_event(3, "evt_ffffffff-ffff-4fff-8fff-ffffffffffff", "stream.heartbeat",
                              {"last_committed_seq": 2, "server_time": "2026-11-20T12:00:02Z"},
                              persistence="transient")
        envelopes = default_run_events()[:2] + [heartbeat, default_run_events()[2]]
        run = fake_run(events=envelopes)
        app = make_app(run_url=run.url)
        response = call(app, "GET", f"/api/v1/runs/{RUN}/events")
        events = parse_sse(response.text)
        hb = next(e for e in events if e["event"] == "stream.heartbeat")
        self.assertIsNone(hb["id"], "heartbeat must not carry an SSE id (no Last-Event-ID advance)")
        self.assertEqual(hb["data"]["persistence"], "transient")

    def test_events_stream_incrementally(self):
        # Real TCP end-to-end: the ASGI fake transport buffers whole bodies, so
        # incremental assertions need a real upstream socket + live gateway.
        run = fake_run().start_real()
        self.addCleanup(run.stop_real)
        app = make_app(run_url=run.url, upstream_timeout_ms=3000)
        envelopes = default_run_events()

        for attempt in range(2):
            gate = threading.Event()
            observed = {}

            def sse(write, record):
                first = envelopes[0]
                write(first["type"], first, id=first["event_id"])
                observed["incremental"] = gate.wait(5.0)
                for envelope in envelopes[1:]:
                    write(envelope["type"], envelope, id=envelope["event_id"])

            run.route("GET", f"/internal/v1/runs/{RUN}/events", sse=sse)

            async def scenario():
                with LiveGateway(app) as live:
                    chunks = []
                    async with httpx.AsyncClient(base_url=live.url, timeout=20, trust_env=False) as client:
                        async with client.stream("GET", f"/api/v1/runs/{RUN}/events") as response:
                            status = response.status_code
                            async for chunk in response.aiter_bytes():
                                chunks.append(chunk)
                                if EVT1.encode() in chunk:
                                    gate.set()
                    return status, b"".join(chunks)

            status, body = asyncio.run(scenario())
            if status in (503, 504) and attempt == 0:
                # Transient Windows loopback connect flake under socket churn;
                # retry once. The incrementality assertion below is the real test.
                continue
            break

        self.assertEqual(status, 200)
        self.assertTrue(observed.get("incremental"), "v1 events were buffered instead of streamed")
        events = parse_sse(body.decode("utf-8"))
        self.assertEqual([e["id"] for e in events], [EVT1, EVT2, EVT3])


class RunCancelRecoverTests(unittest.TestCase):
    def setUp(self):
        self.run = fake_run()
        self.app = make_app(run_url=self.run.url)

    def test_cancel_forwards_reason_and_deadline(self):
        response = call(self.app, "POST", f"/api/v1/runs/{RUN}/cancel",
                        json={"reason": "用户从工作台停止", "deadline_at": "2026-11-20T12:00:05Z"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["state"], "cancelling")
        recorded = self.run.requests_to("POST", f"/internal/v1/runs/{RUN}/cancel")[0]
        self.assertEqual(json.loads(recorded["body"])["reason"], "用户从工作台停止")
        self.assertEqual(recorded["headers"]["x-run-id"], RUN)

    def test_cancel_rejects_unknown_fields(self):
        response = call(self.app, "POST", f"/api/v1/runs/{RUN}/cancel", json={"force": True})
        self.assertEqual(response.status_code, 400)

    def test_cancel_not_cancellable_envelope_propagates(self):
        self.run.route("POST", f"/internal/v1/runs/{RUN}/cancel", status=409, json={"error": {
            "code": "RUN_NOT_CANCELLABLE", "message": "run already succeeded",
            "retryable": False, "request_id": REQ,
        }})
        response = call(self.app, "POST", f"/api/v1/runs/{RUN}/cancel", json={})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "RUN_NOT_CANCELLABLE")

    def test_recover_requires_if_match(self):
        response = call(self.app, "POST", f"/api/v1/runs/{RUN}/recover", json={})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "VALIDATION_FAILED")

    def test_recover_forwards_if_match(self):
        response = call(self.app, "POST", f"/api/v1/runs/{RUN}/recover", json={},
                        headers={"If-Match": '"3"'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["run_id"], RUN)
        recorded = self.run.requests_to("POST", f"/internal/v1/runs/{RUN}/recover")[0]
        self.assertEqual(recorded["headers"]["if-match"], '"3"')

    def test_recover_rejects_malformed_if_match(self):
        response = call(self.app, "POST", f"/api/v1/runs/{RUN}/recover", json={},
                        headers={"If-Match": "weak"})
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()