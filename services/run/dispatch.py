"""Employee dispatch operation face (additive, unfrozen) + flow joint driver.

INTEGRATION-NOTES #9: dispatch_batch/batch_status/cleanup operation exposure and
the LoopController joint wiring (on_submit→execute_task→test_step→release→take→
on_interrupt) belong to the run/main loop. This module is that wiring, speaking
only to the public seams (seams.py) — never importing employees internals.

Two execution paths:
- batch dispatch: resolve every item (timeout matrix), all-or-nothing quotas,
  create ALL children before the concurrent start (execute_children semantics),
  foreground wait with background switch (spec B4);
- flow dispatch (single code/research task): the R9 joint sequence driven
  through the injected LoopController/SlotPool/run_check/test-copy seams, with
  per-employee slots read live from cards.effective_parallel by the composed
  SlotPool.limit_for.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from services.run.config import RunConfig
from services.run.context import RequestContext
from services.run.errors import KNOWN_CODES, RunError, conflict, not_found, upstream_unavailable
from services.run.ids import new_id

logger = logging.getLogger("atlas.run")


def _map_seam_error(exc: Exception) -> RunError:
    """Employees-style domain errors (``.code``) → contract envelopes.

    The verbatim spec text is preserved in ``message``; the domain code rides
    in ``details.employee_code`` when it is not a frozen contract code.
    """
    if isinstance(exc, RunError):
        raise exc
    code = getattr(exc, "code", None)
    if not isinstance(code, str):
        raise exc
    message = str(exc)[:1024]
    status = 409
    if code.endswith("NOT_FOUND"):
        status = 404
    elif code == "PERMISSION_DENIED":
        status = 403
    elif code == "BUDGET_EXCEEDED":
        status = 422
    elif code == "VALIDATION_FAILED":
        status = 400
    contract_code = code if code in KNOWN_CODES else "CONFLICT"
    return RunError(status, contract_code, message, details={"employee_code": code})

# Documented mirrors of the public timeout defaults for HTTP-only mode (the
# in-process path injects services.employees.dispatch and uses the real ones).
FLOW_TOTAL_CAP_SECONDS = 45 * 60
DEFAULT_WAIT = 30
WAIT_MAX = 600
_HEADROOM_SECONDS = 600


def _normalize_timeout(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value if value > 0 else 0
    if isinstance(value, float) and value > 0 and value.is_integer():
        return int(value)
    return 0


def _local_flow_cap(timeouts: list[Any]) -> int | None:
    return None if any(_normalize_timeout(v) > 0 for v in timeouts) else FLOW_TOTAL_CAP_SECONDS


def _local_wait_seconds(value: Any, *, no_wait_cap: bool = False) -> int:
    written = _normalize_timeout(value)
    if written <= 0:
        return DEFAULT_WAIT
    return written if no_wait_cap else min(written, WAIT_MAX)


def _local_item_timeouts(outer: dict[str, Any], item: dict[str, Any]) -> dict[str, int]:
    merged: dict[str, int] = {}
    for key in ("timeout_seconds", "test_seconds", "review_seconds"):
        value = _normalize_timeout(item.get(key))
        if value <= 0:
            value = _normalize_timeout(outer.get(key))
        merged[key] = value
    return merged


def _deadline(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


class DispatchService:
    def __init__(self, config: RunConfig, *, dispatcher: Any = None, resolver: Any = None,
                 timeout_policy: Any = None, slots: Any = None, flow: Any = None,
                 check: Any = None, build_copy: Any = None, planner: Any = None,
                 quota: Any = None, cards: Any = None, http_seam: Any = None,
                 root_spec_factory: Any = None, child_spec_factory: Any = None):
        self.config = config
        self.dispatcher = dispatcher
        self.resolver = resolver
        self.timeout_policy = timeout_policy
        self.slots = slots
        self.flow = flow
        self.check = check
        self.build_copy = build_copy
        self.planner = planner
        self.quota = quota
        self.cards = cards
        self.http = http_seam
        self.root_spec_factory = root_spec_factory or (lambda d: d)
        self.child_spec_factory = child_spec_factory or (lambda d: d)
        self._dispatch_roots: dict[str, dict[str, Any]] = {}
        self._flow_stops: dict[str, asyncio.Event] = {}
        self._bg_tasks: set[asyncio.Task] = set()

    @property
    def wired(self) -> bool:
        return self.dispatcher is not None or self.http is not None

    def _require_wired(self) -> None:
        if not self.wired:
            raise upstream_unavailable("employees dispatch seam is not configured")

    # ------------------------------------------------------------- timeouts
    def _item_timeouts(self, outer: dict[str, Any], item: dict[str, Any]) -> dict[str, int]:
        if self.timeout_policy is not None:
            return self.timeout_policy.batch_item_timeouts(outer, item)
        return _local_item_timeouts(outer, item)

    def _flow_cap(self, timeouts: list[Any]) -> int | None:
        if self.timeout_policy is not None:
            return self.timeout_policy.flow_total_cap(timeouts)
        return _local_flow_cap(timeouts)

    def _wait_seconds(self, value: Any, *, no_wait_cap: bool = False) -> int:
        if self.timeout_policy is not None:
            return self.timeout_policy.wait_seconds(value, no_wait_cap=no_wait_cap)
        return _local_wait_seconds(value, no_wait_cap=no_wait_cap)

    def _loop_test_timeout(self, task_value: Any, supervisor: Any) -> int:
        if self.timeout_policy is not None:
            return self.timeout_policy.loop_test_timeout(task_value, None, supervisor)
        written = _normalize_timeout(task_value)
        return written if written > 0 else 300

    # ------------------------------------------------------------- resolver
    async def _resolve(self, item: dict[str, Any], ctx: RequestContext) -> dict[str, Any]:
        kwargs = {
            "employee": item.get("employee"), "role": item.get("role"),
            "role_prompt": item.get("role_prompt"), "timeout_seconds": item.get("timeout_seconds"),
        }
        if self.http is not None and self.resolver is None:
            return await self.http.resolve_async(ctx=ctx, **kwargs)
        if self.resolver is None:
            raise upstream_unavailable("employees dispatch resolver is not configured")
        resolve_fn = getattr(self.resolver, "resolve", None) or self.resolver
        result = resolve_fn(**kwargs)
        if asyncio.iscoroutine(result):
            result = await result
        return result

    async def _employee_id_for(self, resolution: dict[str, Any], ctx: RequestContext) -> str:
        target = resolution.get("target")
        if target is not None:
            return target["employee_id"]
        temporary = resolution.get("temporary")
        if temporary is None:
            raise conflict("dispatch target could not be resolved")
        if self.cards is None and self.http is None:
            raise upstream_unavailable("temporary employee dispatch requires the cards seam")
        persona = temporary.get("persona") or temporary.get("role") or "临时帮手"
        card = {
            "name": f"临时-{persona}-{new_id('tmp')[-8:]}", "role": temporary.get("role") or "temporary",
            "model_ref": "", "kind": temporary.get("kind", "work"), "custom": True,
        }
        if self.http is not None and self.cards is None:
            created = await self.http.create_card_async(card, ctx)
        else:
            created = self.cards.create_card(card)
            if asyncio.iscoroutine(created):
                created = await created
        return created["employee_id"]

    # --------------------------------------------------------------- specs
    # Per-child default budget (item fields override). The dispatch root budget
    # is scaled by the expected child count so the employees owner's up-front
    # reservation check (parent remaining ≥ Σ active children) always holds.
    CHILD_MAX_STEPS = 6
    CHILD_MAX_TOOL_CALLS = 20
    CHILD_MAX_INPUT_TOKENS = 20_000
    CHILD_MAX_OUTPUT_TOKENS = 4_000

    def _root_spec(self, ctx: RequestContext, *, deadline_seconds: float,
                   max_concurrency: int, child_count: int = 1) -> dict[str, Any]:
        n = max(1, child_count)
        return {
            "workspace_id": ctx.workspace_id,
            "principal_id": ctx.principal_id,
            "scopes": list(ctx.scopes),
            "request_id": ctx.request_id,
            "budget": {
                "deadline_at": _deadline(deadline_seconds),
                "max_elapsed_ms": max(1000, int(deadline_seconds * 1000)),
                "max_steps": self.CHILD_MAX_STEPS * n + 10,
                "max_tool_calls": min(200, self.CHILD_MAX_TOOL_CALLS * n + 20),
                "max_input_tokens": self.CHILD_MAX_INPUT_TOKENS * n + 20_000,
                "max_output_tokens": self.CHILD_MAX_OUTPUT_TOKENS * n + 8_000,
            },
            "policy": {"max_depth": 2, "max_concurrency": max(1, max_concurrency)},
        }

    def _child_spec(self, ctx: RequestContext, employee_id: str, item: dict[str, Any],
                    timeout_seconds: int) -> dict[str, Any]:
        messages = item.get("messages") or [{"role": "user", "content": item.get("message", "")}]
        return {
            "employee_id": employee_id,
            "messages": messages,
            "scopes": list(ctx.scopes),
            "allowed_tools": list(item.get("allowed_tools", [])),
            "workspace_id": ctx.workspace_id,
            "approval_policy": item.get("approval_policy", "default"),
            "requires_review": bool(item.get("requires_review", False)),
            "budget": {
                "deadline_at": _deadline(timeout_seconds),
                "max_elapsed_ms": max(1000, timeout_seconds * 1000),
                "max_steps": int(item.get("max_steps", self.CHILD_MAX_STEPS)),
                "max_tool_calls": int(item.get("max_tool_calls", self.CHILD_MAX_TOOL_CALLS)),
                "max_input_tokens": int(item.get("max_input_tokens", self.CHILD_MAX_INPUT_TOKENS)),
                "max_output_tokens": int(item.get("max_output_tokens", self.CHILD_MAX_OUTPUT_TOKENS)),
            },
        }

    async def _create_root(self, spec: dict[str, Any], ctx: RequestContext) -> dict[str, Any]:
        if self.http is not None and self.dispatcher is None:
            return await self.http.create_root_async(spec, ctx)
        return self.dispatcher.create_root(self.root_spec_factory(spec))

    async def _create_child(self, root_id: str, spec: dict[str, Any], ctx: RequestContext) -> dict[str, Any]:
        if self.http is not None and self.dispatcher is None:
            return await self.http.create_child_async(root_id, spec, ctx)
        return self.dispatcher.create_child(root_id, self.child_spec_factory(spec))

    async def _start(self, root_id: str, ctx: RequestContext) -> list[str]:
        if self.http is not None and self.dispatcher is None:
            return await self.http.start_async(root_id, ctx)
        return await self.dispatcher.start(root_id)

    async def _wait(self, root_id: str, ctx: RequestContext, *, timeout: float | None) -> dict[str, Any]:
        if self.http is not None and self.dispatcher is None:
            return await self.http.wait_async(root_id, ctx, timeout=timeout)
        return await self.dispatcher.wait(root_id, timeout=timeout)

    async def _aggregate(self, root_id: str, ctx: RequestContext) -> dict[str, Any]:
        if self.http is not None and self.dispatcher is None:
            return await self.http.aggregate_async(root_id, ctx)
        return self.dispatcher.aggregate(root_id)

    # -------------------------------------------------------- batch dispatch
    async def dispatch_batch(self, body: dict[str, Any], ctx: RequestContext) -> dict[str, Any]:
        self._require_wired()
        items = body.get("items") or []
        if not items:
            raise conflict("dispatch requires at least one item")
        resolutions: list[dict[str, Any]] = []
        rejections: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            resolution = await self._resolve(item, ctx)
            resolutions.append(resolution)
            if resolution.get("rejection_reason") or (
                resolution.get("target") is None and resolution.get("temporary") is None
            ):
                rejections.append({
                    "index": index,
                    "reason": resolution.get("rejection_reason") or "找不到员工。",
                    "candidates": resolution.get("candidates") or [],
                })
        if rejections:
            # Conservative all-or-nothing: a refused item (e.g. reviewer model
            # not configured) dispatches NOTHING (spec R2/B9 posture).
            raise conflict("dispatch refused; nothing was dispatched", details={"rejections": rejections})
        quota = self.quota if self.quota is not None else (self.http.quota if self.http is not None else None)
        try:
            if quota is not None:
                quota.check_batch(len(items))
                quota.consume(len(items))
            elif len(items) > self.config.dispatch_batch_limit:
                raise conflict(
                    f"错误: 一批最多 {self.config.dispatch_batch_limit} 件，一件都没派。分两批派，或者把相近的几件合成一件。",
                    details={"employee_code": "BATCH_LIMIT"},
                )
        except Exception as exc:
            raise _map_seam_error(exc) from None
        timeouts = [int(r.get("timeout_seconds") or 0) for r in resolutions]
        cap = self._flow_cap(timeouts)
        root_seconds = float(cap if cap is not None else max(timeouts, default=300) + _HEADROOM_SECONDS)
        try:
            root = await self._create_root(
                self._root_spec(ctx, deadline_seconds=root_seconds,
                                max_concurrency=min(self.config.dispatch_max_concurrency, len(items)),
                                child_count=len(items)),
                ctx,
            )
            root_id = root["run_id"]
            children: list[dict[str, Any]] = []
            dispatched: list[dict[str, Any]] = []
            for item, resolution, timeout_s in zip(items, resolutions, timeouts):
                employee_id = await self._employee_id_for(resolution, ctx)
                spec = self._child_spec(ctx, employee_id, item, timeout_s or 300)
                child = await self._create_child(root_id, spec, ctx)
                children.append(child)
                dispatched.append({"employee_id": employee_id, "run_id": child["run_id"],
                                   "timeout_seconds": timeout_s})
        except Exception as exc:
            raise _map_seam_error(exc) from None
        # ALL children exist before the concurrent start (execute_children order).
        wait_value = body.get("wait_seconds")
        foreground = wait_value is not None or body.get("wait", False)
        try:
            if not foreground:
                await self._start(root_id, ctx)
                self._background_finalize(root_id, ctx)
                aggregate = await self._aggregate(root_id, ctx)
                background = True
            else:
                wait_seconds = self._wait_seconds(wait_value, no_wait_cap=bool(body.get("no_wait_cap")))
                await self._start(root_id, ctx)
                aggregate = await self._wait(root_id, ctx, timeout=float(wait_seconds))
                background = aggregate.get("state") not in ("succeeded", "failed", "cancelled")
                if background:
                    # B4: branches keep running; a detached wait finalizes the
                    # root when they finish (the foreground window expired).
                    self._background_finalize(root_id, ctx)
        except Exception as exc:
            raise _map_seam_error(exc) from None
        self._dispatch_roots[root_id] = {
            "parent_run_id": body.get("parent_run_id"), "workspace_id": ctx.workspace_id,
            "created_at": time.time(), "children": [c["run_id"] for c in children],
        }
        return {
            "root_run_id": root_id, "state": aggregate.get("state"), "background": background,
            "counts": aggregate.get("counts", {}), "output": aggregate.get("output", ""),
            "results": aggregate.get("results", []), "dispatched": dispatched,
        }

    def _background_finalize(self, root_id: str, ctx: RequestContext) -> None:
        async def finalize() -> None:
            try:
                await self._wait(root_id, ctx, timeout=None)
            except Exception:
                logger.warning("background dispatch finalize failed root=%s", root_id, exc_info=True)

        task = asyncio.create_task(finalize())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def batch_status(self, root_run_id: str, ctx: RequestContext) -> dict[str, Any]:
        self._require_wired()
        try:
            aggregate = await self._aggregate(root_run_id, ctx)
        except RunError as exc:
            if exc.status_code == 404:
                raise not_found("dispatch root not found") from None
            raise
        meta = self._dispatch_roots.get(root_run_id, {})
        return {**aggregate, "parent_run_id": meta.get("parent_run_id")}

    async def interrupt(self, root_run_id: str, reason: str, ctx: RequestContext) -> dict[str, Any]:
        self._require_wired()
        try:
            if self.http is not None and self.dispatcher is None:
                cancelled = await self.http.cancel_async(root_run_id, ctx, reason=reason)
            else:
                cancelled = await self.dispatcher.cancel(root_run_id, reason)
        except Exception as exc:
            raise _map_seam_error(exc) from None
        meta = self._dispatch_roots.get(root_run_id, {})
        for task_id in meta.get("children", []):
            stop = self._flow_stops.get(task_id)
            if stop is not None:
                stop.set()
            if self.flow is not None:
                self.flow.interrupt(task_id, reason=reason)
        return {"root_run_id": root_run_id, "cancelled": cancelled}

    async def review(self, run_id: str, approved: bool, reviewer: str, note: str,
                     ctx: RequestContext) -> dict[str, Any]:
        self._require_wired()
        if self.http is not None and self.dispatcher is None:
            return await self.http.review_async(run_id, approved, reviewer, note, ctx)
        return await self.dispatcher.review(run_id, approved, reviewer, note)

    # --------------------------------------------------------- flow dispatch
    async def dispatch_flow(self, body: dict[str, Any], ctx: RequestContext) -> dict[str, Any]:
        """Single code/research task through the R9 joints (requires flow seams)."""
        self._require_wired()
        if self.flow is None or self.planner is None:
            raise upstream_unavailable("flow seams (LoopController/planner) are not configured")
        resolution = await self._resolve(body, ctx)
        if resolution.get("rejection_reason") or (
            resolution.get("target") is None and resolution.get("temporary") is None
        ):
            raise conflict("dispatch refused; nothing was dispatched",
                           details={"rejections": [{"index": 0, "reason": resolution.get("rejection_reason")}]})
        employee_id = await self._employee_id_for(resolution, ctx)
        timeouts = self._item_timeouts(body, body)
        timeout_s = timeouts["timeout_seconds"] or int(resolution.get("timeout_seconds") or 300)
        reviewer_available = False
        reviewer_resolution: dict[str, Any] | None = None
        if body.get("review", True):
            reviewer_resolution = await self._resolve({"role": "reviewer"}, ctx)
            reviewer_available = (
                reviewer_resolution.get("target") is not None
                and not reviewer_resolution.get("rejection_reason")
            )
        card = resolution.get("target") or {}
        plan = self.planner(
            writes_code=bool(body.get("writes_code", False)),
            research=bool(body.get("research", False)),
            commands_enabled=bool(body.get("commands_enabled", card.get("commands_enabled", False))),
            test_command=body.get("test_command"),
            reviewer_available=reviewer_available,
            timeouts=(timeouts["timeout_seconds"], timeouts["test_seconds"], timeouts["review_seconds"]),
        )
        cap = getattr(plan, "total_cap_seconds", None)
        # Headroom for fix rounds + reviewer branches when the flow is uncapped.
        root_seconds = float(cap if cap is not None else timeout_s * 4 + _HEADROOM_SECONDS)
        root = await self._create_root(
            self._root_spec(ctx, deadline_seconds=root_seconds, max_concurrency=2, child_count=8), ctx,
        )
        root_id = root["run_id"]
        child = await self._create_child(root_id, self._child_spec(ctx, employee_id, body, timeout_s), ctx)
        task_id = child["run_id"]
        # Register before driving so interrupt/status can find the in-flight flow.
        self._dispatch_roots[root_id] = {
            "parent_run_id": body.get("parent_run_id"), "workspace_id": ctx.workspace_id,
            "created_at": time.time(), "children": [task_id],
        }
        stop = asyncio.Event()
        self._flow_stops[task_id] = stop
        workspace = body.get("workspace")
        self.flow.submit(root_task_id=task_id, employee_id=employee_id, plan=plan, workspace=workspace)
        try:
            report = await self._drive_flow(root_id, task_id, employee_id, body, plan,
                                            reviewer_resolution, timeouts, timeout_s, stop, ctx)
        finally:
            self._flow_stops.pop(task_id, None)
        return {"root_run_id": root_id, "task_id": task_id, **report}

    async def _wait_branch(self, root_id: str, branch_id: str, ctx: RequestContext,
                           stop: asyncio.Event | None = None) -> dict[str, Any]:
        """Poll the aggregate until one branch is terminal.

        wait() would finalize the root and block later fix/reviewer children
        (PARENT_NOT_ACTIVE); the root is finalized once after the flow ends.
        """
        await self._start(root_id, ctx)
        while True:
            aggregate = await self._aggregate(root_id, ctx)
            branch = next((r for r in aggregate.get("results", []) if r["run_id"] == branch_id), None)
            if branch is not None and branch.get("state") in ("succeeded", "failed", "cancelled"):
                return branch
            if stop is not None and stop.is_set():
                return branch or {"state": "cancelled", "output": ""}
            await asyncio.sleep(0.02)

    async def _drive_flow(self, root_id: str, task_id: str, employee_id: str, body: dict[str, Any],
                          plan: Any, reviewer_resolution: dict[str, Any] | None,
                          timeouts: dict[str, int], timeout_s: int, stop: asyncio.Event,
                          ctx: RequestContext) -> dict[str, Any]:
        current_child = task_id
        test_results: list[dict[str, Any]] = []

        async def worker(loop: Any) -> dict[str, Any]:
            branch = await self._wait_branch(root_id, current_child, ctx, stop)
            return {"handback": branch.get("output") or "", "state": branch.get("state", "failed"),
                    "changed_files": int(body.get("changed_files", 0)),
                    "open_findings": int(body.get("open_findings", 0))}

        result = await self.flow.execute_task(task_id, worker)
        if stop.is_set() or getattr(self.flow.get(task_id), "stopped", False):
            # on_interrupt: the flow was stopped mid-execution; LoopController
            # already released the slot and recorded the cancelled report.
            loop = self.flow.get(task_id)
            return {"state": "cancelled", "output": result.get("handback", ""),
                    "remainder": getattr(loop, "stop_detail", "") or "",
                    "rounds": getattr(loop, "round_no", 1), "test_results": test_results}
        test_command = body.get("test_command") or result.get("test_command")
        test = await self.flow.test_step(
            task_id, test_command=test_command, run_check=self.check, build_copy=self.build_copy,
            timeout_seconds=float(self._loop_test_timeout(timeouts["test_seconds"], timeout_s)), stop=stop,
        )
        if test is not None:
            test_results.append(test)
        self.flow.release_slot(task_id)
        reviewer = self._reviewer_fn(root_id, reviewer_resolution, ctx) if getattr(plan, "review_on", False) else None
        evidence = {
            "changed_files": result.get("changed_files", 0),
            "test_passed": (test["state"] == "passed") if test is not None else None,
            "open_findings": result.get("open_findings", 0),
        }
        action = await self.flow.take(task_id, reviewer=reviewer, evidence=evidence)
        while action == "fix":
            loop = self.flow.get(task_id)
            feedback = getattr(loop, "remainder", "") or (test["summary"] if test else "")
            fix_body = {**body, "message": f"{body.get('message', '')}\n\n上一轮交回与剩余问题：\n{result.get('handback', '')}\n{feedback}"}
            fix_child = await self._create_child(root_id, self._child_spec(ctx, employee_id, fix_body, timeout_s), ctx)
            current_child = fix_child["run_id"]
            result = await self.flow.execute_task(task_id, worker)
            if stop.is_set() or getattr(self.flow.get(task_id), "stopped", False):
                loop = self.flow.get(task_id)
                return {"state": "cancelled", "output": result.get("handback", ""),
                        "remainder": getattr(loop, "stop_detail", "") or "",
                        "rounds": getattr(loop, "round_no", 1), "test_results": test_results}
            test = await self.flow.test_step(
                task_id, test_command=test_command, run_check=self.check, build_copy=self.build_copy,
                timeout_seconds=float(self._loop_test_timeout(timeouts["test_seconds"], timeout_s)), stop=stop,
            )
            if test is not None:
                test_results.append(test)
            self.flow.release_slot(task_id)
            evidence = {
                "changed_files": result.get("changed_files", 0),
                "test_passed": (test["state"] == "passed") if test is not None else None,
                "open_findings": result.get("open_findings", 0),
            }
            action = await self.flow.take(task_id, reviewer=reviewer, evidence=evidence)
        # Finalize the dispatch root once the flow is terminal.
        try:
            await self._wait(root_id, ctx, timeout=None)
        except Exception:
            logger.warning("flow root finalize failed root=%s", root_id, exc_info=True)
        loop = self.flow.get(task_id)
        return {
            "state": "succeeded" if not getattr(loop, "remainder", "") else "failed",
            "output": getattr(loop, "handback", ""), "remainder": getattr(loop, "remainder", ""),
            "rounds": getattr(loop, "round_no", 1), "test_results": test_results,
        }

    def _reviewer_fn(self, root_id: str, resolution: dict[str, Any] | None, ctx: RequestContext):
        if resolution is None or resolution.get("target") is None:
            return None
        reviewer_id = resolution["target"]["employee_id"]

        async def reviewer(loop: Any) -> str:
            handback = getattr(loop, "handback", "")
            prompt = (
                "核对下面这份交回。按发现栏（缩进更深）写问题，引用出处不算新栏；"
                "最后必须写结论（通过/不过，[严重]问题一律不过）。\n\n" + handback
            )
            spec = self._child_spec(ctx, reviewer_id, {"message": prompt},
                                    int(resolution.get("timeout_seconds") or 240))
            child = await self._create_child(root_id, spec, ctx)
            branch = await self._wait_branch(root_id, child["run_id"], ctx)
            return branch.get("output") or ""

        return reviewer

    # ------------------------------------------------------------- reports
    def reports_pending(self) -> list[dict[str, Any]]:
        pending = getattr(self.flow, "pending", None)
        if pending is None:
            raise upstream_unavailable("flow reports seam is not configured")
        try:
            return pending.view_pending()
        except Exception as exc:
            raise _map_seam_error(exc) from None

    def reports_mark(self, task_ids: list[str]) -> list[str]:
        pending = getattr(self.flow, "pending", None)
        if pending is None:
            raise upstream_unavailable("flow reports seam is not configured")
        try:
            return pending.mark_reported(task_ids)
        except Exception as exc:
            raise _map_seam_error(exc) from None

    async def aclose(self) -> None:
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()
        if self.http is not None:
            await self.http.aclose()
        if self.dispatcher is not None:
            await self.dispatcher.aclose()


__all__ = ["DispatchService"]
