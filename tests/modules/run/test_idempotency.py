"""Owner-side idempotency: replay/reuse/in-flight/failure-release/TTL/scope."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from tests.modules.run.support import (
    PARENT,
    REQ,
    RUN,
    USR,
    acall,
    create_headers,
    fake_memory,
    fake_model,
    fake_tools,
    make_app,
    make_config,
    valid_run_spec,
    wait_state,
)


class IdempotencyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.model = fake_model()
        self.tools = fake_tools()
        self.memory = fake_memory()
        self.config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
        )
        self.app = make_app(self.config)

    async def asyncTearDown(self):
        await self.app.state.run_service.aclose()
        self._tmp.cleanup()

    async def create(self, spec, headers=None):
        return await acall(self.app, "POST", "/internal/v1/runs", json=spec,
                           headers=headers or create_headers(spec))

    async def test_same_key_same_fingerprint_replays_first_result(self):
        spec = valid_run_spec()
        first = await self.create(spec)
        self.assertEqual(first.status_code, 202)
        await wait_state(self.app, RUN, ("succeeded",))
        second = await self.create(spec)
        self.assertEqual(second.status_code, 202)
        self.assertTrue(second.json()["replayed"])
        self.assertEqual(second.headers["idempotency-replayed"], "true")
        self.assertEqual(second.json()["run_id"], RUN)
        # No second execution happened.
        self.assertEqual(len(self.model.requests_to("POST", "/api/v1/chat/stream")), 1)

    async def test_request_id_excluded_from_fingerprint(self):
        spec = valid_run_spec()
        await self.create(spec)
        await wait_state(self.app, RUN, ("succeeded",))
        rid = "req_019b0000-0000-7000-8000-0000000000bb"
        retry_spec = valid_run_spec(request_id=rid)
        headers = create_headers(retry_spec, **{"X-Request-ID": rid})
        retry = await self.create(retry_spec, headers=headers)
        self.assertEqual(retry.status_code, 202)
        self.assertTrue(retry.json().get("replayed"))

    async def test_same_key_different_fingerprint_409_reused(self):
        await self.create(valid_run_spec())
        changed = valid_run_spec(messages=[{"role": "user", "content": "不同的请求"}])
        response = await self.create(changed)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "IDEMPOTENCY_KEY_REUSED")

    async def test_in_flight_returns_202_with_retry_after(self):
        spec = valid_run_spec()
        first, second = await asyncio.gather(
            self.create(spec), self.create(spec),
        )
        bodies = [first.json(), second.json()]
        statuses = sorted([first.status_code, second.status_code])
        self.assertEqual(statuses, [202, 202])
        # Depending on scheduling the second request sees in_flight (202 +
        # Retry-After) or the completed replay; both are contract outcomes.
        in_progress = [b for b in bodies if b.get("status") == "in_progress"]
        replayed = [b for b in bodies if b.get("replayed")]
        self.assertEqual(len(in_progress) + len(replayed), 1)
        if in_progress:
            self.assertEqual(in_progress[0]["run_id"], RUN)
            retry_after = [r.headers.get("retry-after") for r in (first, second)]
            self.assertIn("1", retry_after)
        await wait_state(self.app, RUN, ("succeeded",))
        # The invariant: exactly one execution regardless of the race outcome.
        self.assertEqual(len(self.model.requests_to("POST", "/api/v1/chat/stream")), 1)

    async def test_repository_begin_in_flight_semantics(self):
        repository = self.app.state.run_service.repository
        scope = (USR, "POST", "/internal/v1/runs", "unit-key-0001")
        outcome, _ = repository.idempotency_begin(scope, "fp1", operation_id=RUN)
        self.assertEqual(outcome, "new")
        outcome, record = repository.idempotency_begin(scope, "fp1", operation_id=RUN)
        self.assertEqual(outcome, "in_flight")
        self.assertEqual(record["operation_id"], RUN)
        outcome, _ = repository.idempotency_begin(scope, "fp2", operation_id=RUN)
        self.assertEqual(outcome, "reused")
        repository.idempotency_complete(scope, 202, {"run_id": RUN})
        outcome, record = repository.idempotency_begin(scope, "fp1", operation_id=RUN)
        self.assertEqual(outcome, "replay")
        self.assertEqual(record["response_status"], 202)
        repository.idempotency_abort(scope)  # complete records are not aborted
        outcome, _ = repository.idempotency_begin(scope, "fp1", operation_id=RUN)
        self.assertEqual(outcome, "replay")

    async def test_failure_releases_key_for_retry(self):
        gate = asyncio.Event()
        self.model = fake_model(gate=gate)
        self.app = make_app(make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
        ))
        # Child creation against an unknown parent fails AFTER idempotency begin.
        from datetime import datetime, timedelta, timezone

        child_deadline = (datetime.now(timezone.utc) + timedelta(seconds=300)).isoformat(
            timespec="milliseconds").replace("+00:00", "Z")
        child_budget = {**valid_run_spec()["budget"], "deadline_at": child_deadline,
                        "max_elapsed_ms": 300000}
        child = valid_run_spec(run_id="run_019b0000-0000-7000-8000-00000000000b",
                               parent_run_id=PARENT, idempotency_key="child-key-0001",
                               budget=child_budget)
        headers = create_headers(child)
        first = await acall(self.app, "POST", f"/internal/v1/runs/{PARENT}/children",
                            json=child, headers=headers)
        self.assertEqual(first.status_code, 404)
        # Create the parent (kept running by the gate), then retry the SAME
        # key/body: must re-execute, not replay the stored 404.
        parent = valid_run_spec(run_id=PARENT, idempotency_key="parent-key-0001")
        response = await self.create(parent, headers=create_headers(parent))
        self.assertEqual(response.status_code, 202)
        await wait_state(self.app, PARENT, ("running",))
        retry = await acall(self.app, "POST", f"/internal/v1/runs/{PARENT}/children",
                            json=child, headers=headers)
        self.assertEqual(retry.status_code, 202)
        self.assertNotIn("replayed", retry.json())
        gate.set()
        await wait_state(self.app, PARENT, ("succeeded",))

    async def test_expired_record_is_purged(self):
        config = make_config(
            self.tmp, model_url=self.model.url, tools_url=self.tools.url, memory_url=self.memory.url,
            idempotency_ttl_sec=0,
        )
        self.app = make_app(config)
        spec = valid_run_spec()
        await self.create(spec)
        await wait_state(self.app, RUN, ("succeeded",))
        # TTL=0 purged the record: re-execution is attempted and hits the run_id guard.
        again = await self.create(spec)
        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.json()["error"]["code"], "CONFLICT")

    async def test_scope_includes_principal(self):
        spec = valid_run_spec()
        await self.create(spec)
        await wait_state(self.app, RUN, ("succeeded",))
        other_principal = "usr_019b0000-0000-7000-8000-000000000099"
        other_spec = valid_run_spec(principal={"principal_id": other_principal, "kind": "user",
                                               "scopes": ["run:write", "run:read"]})
        headers = create_headers(other_spec, **{"X-Principal-ID": other_principal})
        response = await self.create(other_spec, headers=headers)
        # Different principal = different idempotency scope: NOT a replay of the
        # first principal's 202; re-execution hits the run_id uniqueness guard.
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "CONFLICT")

    async def test_children_route_has_its_own_scope(self):
        parent = valid_run_spec(run_id=PARENT, idempotency_key="parent-key-0002")
        await self.create(parent, headers=create_headers(parent))
        await wait_state(self.app, PARENT, ("succeeded",))
        # Parent terminal: children refused regardless of key.
        child = valid_run_spec(run_id="run_019b0000-0000-7000-8000-00000000000b",
                               parent_run_id=PARENT, idempotency_key="parent-key-0002")
        response = await acall(self.app, "POST", f"/internal/v1/runs/{PARENT}/children",
                               json=child, headers=create_headers(child))
        self.assertEqual(response.status_code, 409)
