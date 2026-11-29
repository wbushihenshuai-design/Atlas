"""Idempotency-Key semantics: replay, reuse, in-flight, abort, TTL, fingerprint."""
from __future__ import annotations

import asyncio
import json
import unittest

from services.gateway.idempotency import IdempotencyStore, fingerprint_payload
from tests.modules.gateway.support import (
    CALL,
    REQ,
    RUN,
    acall,
    call,
    fake_m1,
    fake_run,
    fake_tools,
    make_app,
    valid_run_spec,
    valid_tool_call,
)


class RunIdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.run = fake_run()
        self.app = make_app(run_url=self.run.url)
        self.spec = valid_run_spec()
        self.headers = {"Idempotency-Key": self.spec["idempotency_key"]}

    def create(self, headers=None, spec=None):
        return call(self.app, "POST", "/api/v1/runs",
                    json=spec if spec is not None else self.spec,
                    headers=headers if headers is not None else self.headers)

    def test_same_key_same_body_replays_first_result(self):
        first = self.create()
        self.assertEqual(first.status_code, 202)
        self.assertNotIn("replayed", first.json())
        # A retry legitimately carries a fresh X-Request-ID; the fingerprint
        # excludes transport metadata so the key still replays.
        second = self.create(headers={**self.headers, "X-Request-ID": "req_ffffffff-ffff-4fff-8fff-ffffffffffff"})
        self.assertEqual(second.status_code, 202)
        self.assertEqual(second.json()["run_id"], first.json()["run_id"])
        self.assertTrue(second.json()["replayed"])
        self.assertEqual(second.headers["idempotency-replayed"], "true")
        self.assertEqual(len(self.run.requests_to("POST", "/internal/v1/runs")), 1)

    def test_same_key_different_body_is_reused_conflict(self):
        self.create()
        changed = valid_run_spec(messages=[{"role": "user", "content": "不同的请求"}])
        response = self.create(spec=changed)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "IDEMPOTENCY_KEY_REUSED")
        self.assertFalse(response.json()["error"]["retryable"])
        self.assertEqual(len(self.run.requests_to("POST", "/internal/v1/runs")), 1)

    def test_different_keys_both_execute(self):
        self.create()
        second_spec = valid_run_spec(idempotency_key="test-run-key-0002",
                                     run_id="run_019b0000-0000-7000-8000-00000000000b")
        second = self.create(headers={"Idempotency-Key": "test-run-key-0002"}, spec=second_spec)
        self.assertEqual(second.status_code, 202)
        self.assertNotIn("replayed", second.json())
        self.assertEqual(len(self.run.requests_to("POST", "/internal/v1/runs")), 2)

    def test_invalid_keys_are_rejected(self):
        for key in ("short", "bad key!", "x" * 129, "bad|key-0001"):
            response = self.create(headers={"Idempotency-Key": key})
            self.assertEqual(response.status_code, 400, key)
            self.assertEqual(response.json()["error"]["code"], "VALIDATION_FAILED")

    def test_upstream_failure_releases_the_key(self):
        self.run.route("POST", "/internal/v1/runs", status=503, json={"error": {
            "code": "UPSTREAM_UNAVAILABLE", "message": "run service down",
            "retryable": True, "request_id": REQ,
        }})
        failed = self.create()
        self.assertEqual(failed.status_code, 503)

        def create_ok(rec):
            body = json.loads(rec["body"])
            return {"status": 202, "json": {"run_id": body["run_id"], "events_url": "x"}}

        self.run.route("POST", "/internal/v1/runs", respond=create_ok)
        retried = self.create()
        self.assertEqual(retried.status_code, 202)
        self.assertNotIn("replayed", retried.json())

    def test_in_flight_returns_202_with_operation_id_and_retry_after(self):
        async def scenario():
            started = asyncio.Event()
            release = asyncio.Event()

            async def slow_create(rec):
                started.set()
                await release.wait()
                body = json.loads(rec["body"])
                return {"status": 202, "json": {"run_id": body["run_id"], "events_url": "x"}}

            self.run.route("POST", "/internal/v1/runs", respond=slow_create)
            task = asyncio.create_task(
                acall(self.app, "POST", "/api/v1/runs", json=self.spec, headers=self.headers)
            )
            await asyncio.wait_for(started.wait(), 5)
            second = await acall(self.app, "POST", "/api/v1/runs", json=self.spec, headers=self.headers)
            self.assertEqual(second.status_code, 202)
            self.assertEqual(second.json()["status"], "in_progress")
            self.assertEqual(second.json()["run_id"], RUN)
            self.assertEqual(second.headers["retry-after"], "1")
            release.set()
            first = await asyncio.wait_for(task, 5)
            self.assertEqual(first.status_code, 202)
            self.assertEqual(len(self.run.requests_to("POST", "/internal/v1/runs")), 1)
            third = await acall(self.app, "POST", "/api/v1/runs", json=self.spec, headers=self.headers)
            self.assertTrue(third.json()["replayed"])

        asyncio.run(scenario())


class ToolIdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.tools = fake_tools()
        self.app = make_app(tools_url=self.tools.url)
        self.body = valid_tool_call()
        self.headers = {"Idempotency-Key": self.body["idempotency_key"]}

    def test_execute_replay_and_reuse(self):
        first = call(self.app, "POST", "/api/v1/tools:execute", json=self.body, headers=self.headers)
        self.assertEqual(first.status_code, 200)
        replay = call(self.app, "POST", "/api/v1/tools:execute", json=self.body, headers=self.headers)
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(replay.json()["call_id"], CALL)
        self.assertEqual(len(self.tools.requests_to("POST", "/internal/v1/tools:execute")), 1)
        changed = valid_tool_call(arguments={"path": "other.txt"})
        reused = call(self.app, "POST", "/api/v1/tools:execute", json=changed, headers=self.headers)
        self.assertEqual(reused.status_code, 409)
        self.assertEqual(reused.json()["error"]["code"], "IDEMPOTENCY_KEY_REUSED")


class LegacyToolIdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.m1 = fake_m1()
        self.app = make_app(legacy_url=self.m1.url)

    def test_legacy_invoke_with_key_replays(self):
        headers = {"Idempotency-Key": "legacy-tool-key-0001"}
        first = call(self.app, "POST", "/api/tools/list_dir", json={"path": "."}, headers=headers)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json(), {"name": "list_dir", "result": "(空目录)"})
        replay = call(self.app, "POST", "/api/tools/list_dir", json={"path": "."}, headers=headers)
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(replay.json()["result"], "(空目录)")
        self.assertEqual(len(self.m1.requests_to("POST", "/api/tools/list_dir")), 1)
        reused = call(self.app, "POST", "/api/tools/list_dir", json={"path": "sub"}, headers=headers)
        self.assertEqual(reused.status_code, 409)

    def test_legacy_invoke_without_key_still_works(self):
        response = call(self.app, "POST", "/api/tools/list_dir", json={"path": "."})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("replayed", response.json())


class IdempotencyStoreUnitTests(unittest.TestCase):
    def test_fingerprint_excludes_request_id(self):
        fp1 = fingerprint_payload("POST", "/api/v1/runs", body={"a": 1, "request_id": "req_1"})
        fp2 = fingerprint_payload("POST", "/api/v1/runs", body={"a": 1, "request_id": "req_2"})
        self.assertEqual(fp1, fp2)
        fp3 = fingerprint_payload("POST", "/api/v1/runs", body={"a": 2, "request_id": "req_1"})
        self.assertNotEqual(fp1, fp3)

    def test_ttl_expiry_frees_the_key(self):
        now = [1000.0]
        store = IdempotencyStore(ttl_sec=10, clock=lambda: now[0])
        scope = ("usr_x", "POST", "/api/v1/runs", "key-00000001")
        outcome, _ = store.begin(scope, "fp1")
        self.assertEqual(outcome, "new")
        store.complete(scope, 202, {"run_id": "run_x"})
        outcome, record = store.begin(scope, "fp1")
        self.assertEqual(outcome, "replay")
        self.assertEqual(record.status_code, 202)
        now[0] = 1011.0
        outcome, _ = store.begin(scope, "fp1")
        self.assertEqual(outcome, "new")

    def test_abort_only_releases_in_flight(self):
        store = IdempotencyStore()
        scope = ("usr_x", "POST", "/api/v1/runs", "key-00000002")
        store.begin(scope, "fp")
        store.complete(scope, 202, {"run_id": "run_x"})
        store.abort(scope)
        outcome, _ = store.begin(scope, "fp")
        self.assertEqual(outcome, "replay", "completed records must survive abort")


if __name__ == "__main__":
    unittest.main()