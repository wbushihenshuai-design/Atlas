"""HTTP adapter for the employees owner's public router (zero internal imports).

Implements the ``ChildDispatcher`` / ``DispatchResolver`` seams over the
employees HTTP surface (services/employees/router.py, prefix /api/v1/employees):
``execute_children`` semantics are reproduced exactly — batch all-or-nothing
check first, then ALL children created, then one concurrent start, then wait
(spec §5.4 R1/B9). Foreground wait with a timeout keeps the branches running
server-side when it expires (B4): the POST /wait request continues as a
background task and the aggregate is returned immediately.

Errors from the employees router arrive as FastAPI ``{"detail":{code,message}}``;
they are mapped to contract envelopes preserving the verbatim spec text.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from services.run.clients import BaseClient, TransportFailure, context_headers, transport_failure_error
from services.run.errors import KNOWN_CODES, RunError, upstream_error

logger = logging.getLogger("atlas.run")

_PREFIX = "/api/v1/employees"


def _map_employee_error(status_code: int, body: Any, request_id: str) -> RunError:
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict) and isinstance(detail.get("code"), str):
        code = detail["code"]
        message = str(detail.get("message") or "employee dispatch failed")[:1024]
        contract_code = code if code in KNOWN_CODES else "CONFLICT"
        return RunError(status_code, contract_code, message, details={"employee_code": code})
    return upstream_error(status_code, body, request_id)


class _LocalTurnQuota:
    """Mirror of the public DispatchQuota semantics for HTTP-only mode.

    Verbatim spec §5.4 B9 texts (0x24f05203/0x24f0522a/0x24f0678b); the
    in-process path injects the real employees DispatchQuota instead.
    """

    def __init__(self, *, batch_limit: int = 10, turn_limit: int = 20):
        self.batch_limit = batch_limit
        self.turn_limit = turn_limit
        self._turn_count = 0

    def begin_turn(self) -> None:
        self._turn_count = 0

    def check_batch(self, count: int) -> None:
        if count > self.batch_limit:
            raise RunError(
                409, "CONFLICT",
                f"错误: 一批最多 {self.batch_limit} 件，一件都没派。分两批派，或者把相近的几件合成一件。",
                details={"employee_code": "BATCH_LIMIT"},
            )

    def consume(self, count: int) -> None:
        if self._turn_count + count > self.turn_limit:
            raise RunError(
                409, "CONFLICT",
                f"错误: 这一轮已经派了 {self._turn_count} 件，再派 {count} 件超过一轮上限 {self.turn_limit} 件，一件都没派。",
                details={"employee_code": "TURN_LIMIT"},
            )
        self._turn_count += count


class EmployeesHttpSeam:
    """dispatcher + resolver over HTTP; specs stay plain dicts (no dataclasses)."""

    def __init__(self, base_url: str, *, timeout_ms: int = 30_000, transport_factory: Any = None,
                 batch_limit: int = 10, turn_limit: int = 20):
        self.client = BaseClient(base_url, timeout_ms=timeout_ms, transport_factory=transport_factory)
        self.quota = _LocalTurnQuota(batch_limit=batch_limit, turn_limit=turn_limit)
        self._wait_tasks: dict[str, asyncio.Task] = {}

    # ------------------------------------------------------------- plumbing
    def _headers(self, ctx: Any) -> dict[str, str]:
        return context_headers(
            ctx.request_id, workspace_id=ctx.workspace_id, principal_id=ctx.principal_id,
            principal_kind=ctx.principal_kind, scopes=ctx.scopes,
        )

    async def _call(self, method: str, path: str, ctx: Any, *, json_body: Any = None,
                    params: dict[str, Any] | None = None) -> Any:
        try:
            response = await self.client.request(
                method, f"{_PREFIX}{path}", headers=self._headers(ctx), json_body=json_body, params=params,
            )
        except TransportFailure as exc:
            raise transport_failure_error(exc) from None
        if response.status_code >= 400:
            try:
                body = response.json()
            except ValueError:
                body = None
            raise _map_employee_error(response.status_code, body, ctx.request_id)
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            raise RunError(503, "UPSTREAM_UNAVAILABLE", "employees returned a non-JSON response",
                           retryable=True) from None

    # ------------------------------------------------------------- resolver
    def resolve(self, *, employee: str | None = None, role: str | None = None,
                role_prompt: str | None = None, timeout_seconds: Any = None,
                ctx: Any = None) -> dict[str, Any]:
        """Sync facade over the async resolver (DispatchService awaits resolve_async)."""
        raise NotImplementedError("use resolve_async")

    async def resolve_async(self, *, employee: str | None = None, role: str | None = None,
                            role_prompt: str | None = None, timeout_seconds: Any = None,
                            ctx: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if employee is not None:
            payload["employee"] = employee
        if role is not None:
            payload["role"] = role
        if role_prompt is not None:
            payload["role_prompt"] = role_prompt
        if timeout_seconds is not None:
            payload["timeout_seconds"] = timeout_seconds
        return await self._call("POST", "/dispatch/resolve", ctx, json_body=payload)

    # ----------------------------------------------------------- dispatcher
    async def create_root_async(self, spec: dict[str, Any], ctx: Any) -> dict[str, Any]:
        return await self._call("POST", "/runs", ctx, json_body=spec)

    async def create_child_async(self, parent_run_id: str, spec: dict[str, Any], ctx: Any) -> dict[str, Any]:
        return await self._call("POST", f"/runs/{parent_run_id}/children", ctx, json_body=spec)

    async def start_async(self, root_run_id: str, ctx: Any) -> list[str]:
        data = await self._call("POST", f"/runs/{root_run_id}/start", ctx, json_body={})
        return list(data.get("started", []))

    async def wait_async(self, root_run_id: str, ctx: Any, *, timeout: float | None = None) -> dict[str, Any]:
        if timeout is None:
            return await self._call("POST", f"/runs/{root_run_id}/wait", ctx, json_body={})
        # Foreground wait (B4): the server-side wait keeps finalizing the root
        # in the background when the foreground window expires.
        task = self._wait_tasks.get(root_run_id)
        if task is None or task.done():
            task = asyncio.create_task(self._call("POST", f"/runs/{root_run_id}/wait", ctx, json_body={}))
            self._wait_tasks[root_run_id] = task
        done, _pending = await asyncio.wait({task}, timeout=timeout)
        if done:
            return task.result()
        return await self.aggregate_async(root_run_id, ctx)

    async def aggregate_async(self, root_run_id: str, ctx: Any) -> dict[str, Any]:
        return await self._call("GET", f"/runs/{root_run_id}/aggregate", ctx)

    async def cancel_async(self, run_id: str, ctx: Any, reason: str = "requested") -> list[str]:
        data = await self._call("POST", f"/runs/{run_id}/cancel", ctx, json_body={"reason": reason})
        return list(data.get("cancelled", []))

    async def review_async(self, run_id: str, approved: bool, reviewer: str, note: str, ctx: Any) -> dict[str, Any]:
        return await self._call(
            "POST", f"/runs/{run_id}/review", ctx,
            json_body={"approved": approved, "reviewer": reviewer, "note": note},
        )

    async def execute_children_async(self, parent_run_id: str, specs: list[dict[str, Any]], ctx: Any, *,
                                     batch_limit: int | None = None, quota: Any = None) -> dict[str, Any]:
        """Create ALL children first, then one concurrent start, then wait."""
        effective_quota = quota if quota is not None else self.quota
        if batch_limit is not None and len(specs) > batch_limit:
            raise RunError(
                409, "CONFLICT",
                f"错误: 一批最多 {batch_limit} 件，一件都没派。分两批派，或者把相近的几件合成一件。",
                details={"employee_code": "BATCH_LIMIT"},
            )
        check = getattr(effective_quota, "check_batch", None)
        consume = getattr(effective_quota, "consume", None)
        if check is not None:
            check(len(specs))
        if consume is not None:
            consume(len(specs))
        root = await self._call("GET", f"/runs/{parent_run_id}", ctx)
        for spec in specs:
            await self.create_child_async(parent_run_id, spec, ctx)
        await self.start_async(root["root_id"], ctx)
        return await self.wait_async(root["root_id"], ctx)

    async def events_pending_async(self, ctx: Any, limit: int = 1000) -> list[dict[str, Any]]:
        return await self._call("GET", "/events/pending", ctx, params={"limit": limit})

    async def create_card_async(self, card: dict[str, Any], ctx: Any) -> dict[str, Any]:
        return await self._call("POST", "/cards", ctx, json_body=card)

    async def get_card_async(self, employee_id: str, ctx: Any) -> dict[str, Any]:
        return await self._call("GET", f"/cards/{employee_id}", ctx)

    async def aclose(self) -> None:
        for task in self._wait_tasks.values():
            if not task.done():
                task.cancel()
        self._wait_tasks.clear()
