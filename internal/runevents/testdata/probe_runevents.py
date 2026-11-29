"""Cross-language probe for internal/runevents (Go port of the run event bridge).

Run from the repo root:  python internal/runevents/testdata/probe_runevents.py

Executes the REAL owner code with only I/O replaced IN-MEMORY (no source file is
modified):
  - services/run/events.py EventLog.publish/replay/next_seq/subscribe, with the
    module's ``uuid.uuid4`` and ``time.time`` frozen to deterministic values.
  - services/run/outbox.py RunEventOutbox.publish/load/_prune/resolve_cursor/
    heartbeat/backpressure_envelope/subscribe and serialize_sse, with
    outbox.new_id, outbox.iso_now and outbox.time.time frozen. The durable sink
    is a fake object that records append_event/prune_events calls (the real
    SQLite repository is exercised separately below).
  - services/run/repository.py RunRepository.pending_events/mark_events_published/
    prune_events against a throwaway SQLite db created under this testdata
    directory (auto-cleaned; nothing outside internal/ is touched).
  - services/run/errors.py conflict/replay_expired/validation_failed/
    upstream_unavailable and RunError.to_dict for the relay/SSE guard envelopes.
  - services/run/dto.py TERMINAL_EVENT_TYPES.
  - services/run/dispatch.py DispatchService.reports_pending/reports_mark's
    seam-missing branch, driven with a fake flow object (the employees
    PendingReports gate itself is NOT this owner and is not probed).

Two guard conditions that live inline inside async generators/methods
(service.py sse_stream's reasoning redaction, router.py's ``isinstance`` array
gate) are replicated VERBATIM in this probe; the error objects they raise are
the real Python ones.

Every asyncio object (Lock/Condition) is created and driven inside ONE event
loop per outbox/log instance, so the whole async case set runs in one
``asyncio.run``.

Each case prints one JSON line {"case", "out"}; the literal outputs are
hardcoded as alignment pins in internal/runevents/*_test.go.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import platform
import sys
import tempfile
import types
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TESTDATA = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import services.run.events as events_mod  # noqa: E402
import services.run.ids as ids  # noqa: E402
import services.run.outbox as outbox_mod  # noqa: E402
import services.run.repository as repo_mod  # noqa: E402
from services.run.dto import TERMINAL_EVENT_TYPES  # noqa: E402
from services.run.errors import (  # noqa: E402
    RunError, conflict, replay_expired, upstream_unavailable, validation_failed,
)
from services.run.events import EventLog  # noqa: E402
from services.run.outbox import RunEventOutbox, serialize_sse  # noqa: E402
from services.run.repository import RunRepository  # noqa: E402

FROZEN = 1767323045.123  # 2026-01-02T03:04:05.123Z
CLOCK = [FROZEN]


class _FixedUUID:
    hex = "00000000000070008000000000000123"

    def __str__(self) -> str:
        return "00000000-0000-7000-8000-000000000123"


_ids = itertools.count(1)


def _fixed_id(prefix: str) -> str:
    return f"{prefix}_{next(_ids):08x}-0000-7000-8000-000000000000"


def _iso_now() -> str:
    # real ids.to_rfc3339 formatting; only the clock read is replaced
    return ids.to_rfc3339(datetime.fromtimestamp(CLOCK[0], timezone.utc))


events_mod.uuid = types.SimpleNamespace(uuid4=lambda: _FixedUUID())
events_mod.time = types.SimpleNamespace(time=lambda: CLOCK[0])
outbox_mod.new_id = _fixed_id
outbox_mod.iso_now = _iso_now
outbox_mod.time = types.SimpleNamespace(time=lambda: CLOCK[0])
repo_mod.time = types.SimpleNamespace(time=lambda: CLOCK[0])


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False, sort_keys=True))


def err_dict(exc: RunError):
    return {"status": exc.status_code, "retryable": exc.retryable, "error": exc.to_dict("req_probe")}


def raised(fn):
    try:
        fn()
        return {"raised": False}
    except RunError as exc:
        return {"raised": True, **err_dict(exc)}
    except (ValueError, TypeError, KeyError) as exc:
        return {"raised": True, "kind": type(exc).__name__, "err": str(exc)}


def raised_or_value(fn):
    try:
        return {"ok": True, "value": fn()}
    except Exception as exc:  # noqa: BLE001 - probe records the real failure
        if isinstance(exc, RunError):
            return {"ok": False, **err_dict(exc)}
        return {"ok": False, "kind": type(exc).__name__, "err": str(exc)}


class FakeRepo:
    """Records the durable sink calls the outbox makes (order preserved)."""

    def __init__(self) -> None:
        self.appended: list[dict] = []
        self.prune_calls: list[dict] = []
        self.hydrate: list[tuple[str, list[dict]]] = []

    def append_event(self, envelope: dict) -> None:
        self.appended.append(envelope)

    def prune_events(self, run_id: str, *, window_seconds: int, capacity: int):
        self.prune_calls.append({"run_id": run_id, "window_seconds": window_seconds, "capacity": capacity})
        return []

    def list_runs(self, *, workspace_id=None, parent_run_id=None):
        return [{"run_id": run_id} for run_id, _ in self.hydrate]

    def events(self, run_id: str, *, after_seq: int = 0, limit=None):
        found = [e for rid, evs in self.hydrate if rid == run_id for e in evs if e["seq"] > after_seq]
        return found if limit is None else found[:limit]


def envelope(seq, event_type, *, event_id=None, run_id="run_h", occurred_at=None):
    return {
        "event_id": event_id or f"evt_{seq:04d}",
        "request_id": "req_probe", "workspace_id": "ws_probe", "principal_id": "usr_probe",
        "run_id": run_id, "parent_run_id": None, "seq": seq, "type": event_type,
        "schema_version": 1, "occurred_at": occurred_at or _iso_now(),
        "producer": "run", "persistence": "durable", "payload": {},
    }


META = dict(request_id="req_probe", workspace_id="ws_probe", principal_id="usr_probe")


# ------------------------------------------------------------------ event log
def eventlog_cases():
    log = EventLog()
    out = {}

    async def run():
        first = await log.publish("run_a", "run.queued", {"attempt": 1})
        second = await log.publish("run_a", "run.started", {"attempt": 1}, parent_run_id="run_parent")
        third = await log.publish("run_a", "run.output.delta", {"text": "hi"})
        out["envelopes"] = [first, second, third]
        out["next_seq"] = log.next_seq("run_a")
        out["next_seq_unknown_run"] = log.next_seq("run_never")
        out["replay_all"] = log.replay("run_a")
        out["replay_after_2"] = log.replay("run_a", after_seq=2)
        out["replay_limit_1"] = log.replay("run_a", limit=1)
        out["replay_past_end"] = log.replay("run_a", after_seq=99)
        out["replay_unknown_run"] = log.replay("run_never")
        out["replay_limit_zero"] = raised(lambda: log.replay("run_a", limit=0))
        out["replay_limit_negative"] = raised(lambda: log.replay("run_a", limit=-1))

        agen = log.subscribe("run_a", after_seq=999)
        try:
            out["subscribe_heartbeat"] = await agen.__anext__()
        finally:
            await agen.aclose()

        agen2 = log.subscribe("run_never")
        try:
            out["subscribe_heartbeat_empty_run"] = await agen2.__anext__()
        finally:
            await agen2.aclose()

        agen3 = log.subscribe("run_a", after_seq=2)
        try:
            replayed = await agen3.__anext__()
            out["subscribe_replay_then_heartbeat"] = {
                "replayed": replayed, "heartbeat": await agen3.__anext__(),
            }
        finally:
            await agen3.aclose()

    asyncio.run(run())
    return out


def eventlog_errors():
    """publish()'s required-field ValueError, exercised on the real function."""
    log = EventLog()
    out = {}

    async def run():
        for name, run_id, event_type in (
            ("empty_run_id", "", "run.queued"),
            ("empty_type", "run_a", ""),
        ):
            try:
                await log.publish(run_id, event_type, {})
                out[name] = {"raised": False}
            except (ValueError, TypeError, KeyError) as exc:
                out[name] = {"raised": True, "kind": type(exc).__name__, "err": str(exc)}

    asyncio.run(run())
    return out


def eventlog_trim_case():
    log = EventLog(max_replay_per_run=2)
    out = {}

    async def run():
        for event_type in ("run.queued", "run.started", "run.message.completed", "run.failed"):
            await log.publish("run_t", event_type, {"n": 1})
        out["events"] = log.replay("run_t")
        out["next_seq"] = log.next_seq("run_t")

    asyncio.run(run())
    return out


# --------------------------------------------------------------------- outbox
def outbox_publish_cases():
    repo = FakeRepo()
    box = RunEventOutbox(repo)
    out = {"defaults": {
        "replay_window_seconds": box.replay_window_seconds,
        "replay_capacity": box.replay_capacity,
        "heartbeat_sec": box.heartbeat_sec,
        "tombstone_capacity": outbox_mod._TOMBSTONE_CAPACITY,
    }}

    async def run():
        queued = await box.publish("run_p", "run.queued", {"attempt": 1, "session_id": "s_probe"}, **META)
        started = await box.publish("run_p", "run.started", {"attempt": 1}, parent_run_id="run_parent", **META)
        out["queued_envelope"] = queued
        out["started_envelope"] = started
        out["persistence_gate"] = await async_raised(
            box.publish("run_p", "run.queued", {}, persistence="transient", **META))

    asyncio.run(run())
    out["envelope_keys"] = list(out["queued_envelope"])
    out["appended"] = repo.appended
    out["latest_seq"] = box.latest_seq("run_p")
    out["oldest_available_seq"] = box.oldest_available_seq("run_p")
    out["is_terminal"] = box.is_terminal("run_p")
    out["terminal_type"] = box.terminal_type("run_p")
    out["replay_all"] = box.replay("run_p")
    out["replay_after_1"] = box.replay("run_p", after_seq=1)
    out["latest_seq_unknown_run"] = box.latest_seq("run_never")
    out["oldest_available_seq_unknown_run"] = box.oldest_available_seq("run_never")
    out["is_terminal_unknown_run"] = box.is_terminal("run_never")
    out["terminal_type_unknown_run"] = box.terminal_type("run_never")
    return out


async def async_raised(coro):
    try:
        await coro
        return {"raised": False}
    except RunError as exc:
        return {"raised": True, **err_dict(exc)}
    except (ValueError, TypeError, KeyError) as exc:
        return {"raised": True, "kind": type(exc).__name__, "err": str(exc)}


def outbox_terminal_cases():
    repo = FakeRepo()
    box = RunEventOutbox(repo)
    out = {}

    async def run():
        out["first_terminal"] = await box.publish(
            "run_s", "run.succeeded", {"state": "succeeded", "error": None}, **META)
        out["duplicate_terminal"] = await box.publish(
            "run_s", "run.failed", {"state": "failed", "error": None}, **META)
        out["after_duplicate"] = {"latest_seq": box.latest_seq("run_s"), "is_terminal": box.is_terminal("run_s"),
                                  "terminal_type": box.terminal_type("run_s")}
        out["recovered"] = await box.publish(
            "run_s", "run.recovered", {"checkpoint_seq": 0, "attempt": 2}, **META)
        out["after_recovered"] = {"latest_seq": box.latest_seq("run_s"), "is_terminal": box.is_terminal("run_s"),
                                  "terminal_type": box.terminal_type("run_s")}
        out["failed_after_recovered"] = await box.publish(
            "run_s", "run.failed", {"state": "failed", "error": None}, **META)
        out["triple_terminal"] = await box.publish(
            "run_s", "run.cancelled", {"state": "cancelled", "error": None}, **META)

    asyncio.run(run())
    out["final_seq"] = box.latest_seq("run_s")
    out["events_types"] = [e["type"] for e in box.replay("run_s")]

    # payload merge order: last_seq replaces in place when already present
    merge_payload = {"state": "cancelled", "last_seq": 99, "error": None}
    original_keys = list(merge_payload)
    merged = {**merge_payload, "last_seq": 7}
    out["merge_in_place_keys"] = list(merged)
    out["merge_in_place"] = merged
    out["merge_original_untouched"] = {"keys": original_keys, "last_seq": merge_payload["last_seq"]}
    appended = {"state": "succeeded", "error": None}
    out["merge_append_keys"] = list({**appended, "last_seq": 3})
    out["merge_append"] = {**appended, "last_seq": 3}
    return out


def outbox_prune_cases():
    repo = FakeRepo()
    box = RunEventOutbox(repo, replay_capacity=2, replay_window_seconds=3600)
    out = {}

    repo2 = FakeRepo()
    box2 = RunEventOutbox(repo2, replay_capacity=1000, replay_window_seconds=10)

    async def run():
        out["published_seqs"] = [
            (await box.publish("run_c", "run.output.delta", {"n": i}, **META))["seq"] for i in range(1, 5)
        ]
        w1 = await box2.publish("run_w", "run.output.delta", {"n": 1}, **META)
        CLOCK[0] = FROZEN + 100.0
        w2 = await box2.publish("run_w", "run.output.delta", {"n": 2}, **META)
        CLOCK[0] = FROZEN
        out["window_occurred"] = [w1["occurred_at"], w2["occurred_at"]]

    asyncio.run(run())
    out["remaining_seqs"] = [e["seq"] for e in box.replay("run_c")]
    out["latest_seq"] = box.latest_seq("run_c")
    out["oldest_available_seq"] = box.oldest_available_seq("run_c")
    out["tombstones"] = box._tombstones["run_c"]
    out["appended_seqs"] = [e["seq"] for e in repo.appended]
    out["prune_calls"] = repo.prune_calls
    out["window"] = {
        "remaining_seqs": [e["seq"] for e in box2.replay("run_w")],
        "tombstones": box2._tombstones["run_w"],
        "prune_calls": repo2.prune_calls,
        "latest_seq": box2.latest_seq("run_w"),
        "oldest_available_seq": box2.oldest_available_seq("run_w"),
    }
    return out


def outbox_cursor_cases():
    box = RunEventOutbox(FakeRepo())
    box3 = RunEventOutbox(FakeRepo(), replay_capacity=2)
    out = {}

    async def run():
        published = [await box.publish("run_cur", "run.output.delta", {"n": i}, **META)
                     for i in range(1, 4)]
        out["event_ids"] = [e["event_id"] for e in published]
        for i in range(4):
            await box3.publish("run_c2", "run.output.delta", {"n": i}, **META)

    asyncio.run(run())
    eid = out["event_ids"]
    out["latest"] = box.latest_seq("run_cur")
    out["oldest"] = box.oldest_available_seq("run_cur")
    cases = {
        "header_seq2": dict(last_event_id=eid[1]),
        "header_and_same_after": dict(last_event_id=eid[1], after_seq=2),
        "header_and_mismatch_after": dict(last_event_id=eid[1], after_seq=3),
        "header_unknown": dict(last_event_id="evt_ffffffff-0000-7000-8000-000000000000"),
        "after_none": dict(),
        "after_zero": dict(after_seq=0),
        "after_latest": dict(after_seq=3),
        "after_negative": dict(after_seq=-1),
        "after_ahead": dict(after_seq=4),
    }
    for name, kwargs in cases.items():
        out[name] = raised_or_value(lambda kwargs=kwargs: box.resolve_cursor("run_cur", **{"last_event_id": None, "after_seq": None, **kwargs}))

    box._tombstones["run_cur"]["evt_ffffffff-0000-7000-8000-000000000001"] = 1
    out["header_tombstoned"] = raised_or_value(
        lambda: box.resolve_cursor("run_cur", last_event_id="evt_ffffffff-0000-7000-8000-000000000001", after_seq=None))

    empty_cases = {
        "empty_after_none": dict(),
        "empty_after_zero": dict(after_seq=0),
        "empty_after_one": dict(after_seq=1),
        "empty_header_unknown": dict(last_event_id="evt_ffffffff-0000-7000-8000-000000000002"),
    }
    for name, kwargs in empty_cases.items():
        out[name] = raised_or_value(lambda kwargs=kwargs: box.resolve_cursor("run_never", **{"last_event_id": None, "after_seq": None, **kwargs}))

    out["evicted_oldest"] = box3.oldest_available_seq("run_c2")
    out["evicted_latest"] = box3.latest_seq("run_c2")
    out["evicted_after_zero"] = raised_or_value(lambda: box3.resolve_cursor("run_c2", last_event_id=None, after_seq=0))
    out["evicted_after_one"] = raised_or_value(lambda: box3.resolve_cursor("run_c2", last_event_id=None, after_seq=1))
    out["evicted_after_oldest_minus_one"] = raised_or_value(lambda: box3.resolve_cursor("run_c2", last_event_id=None, after_seq=2))
    out["evicted_after_oldest"] = raised_or_value(lambda: box3.resolve_cursor("run_c2", last_event_id=None, after_seq=3))
    return out


def outbox_stream_cases():
    box = RunEventOutbox(FakeRepo())
    out = {}

    async def collect(agen):
        items = []
        async for item in agen:
            items.append(item)
        return items

    async def collect_n(agen, count):
        items = []
        try:
            for _ in range(count):
                items.append(await agen.__anext__())
        finally:
            await agen.aclose()
        return items

    async def run():
        out["heartbeat"] = box.heartbeat(
            "run_hb", cursor=3, request_id="req_probe", workspace_id="ws_probe",
            principal_id="usr_probe", parent_run_id="run_parent")
        out["backpressure"] = box.backpressure_envelope(
            "run_bp", cursor=0, request_id="req_probe", workspace_id="ws_probe",
            principal_id="usr_probe", parent_run_id=None)
        await box.publish("run_ev", "run.queued", {"attempt": 1}, **META)
        await box.publish("run_ev", "run.succeeded", {"state": "succeeded", "error": None}, **META)
        await box.publish("run_hb", "run.queued", {"attempt": 1}, **META)
        out["subscribe_from_start"] = await collect(box.subscribe(
            "run_ev", after_seq=0, **META, heartbeat_sec=0.0))
        out["subscribe_after_terminal"] = await collect(box.subscribe(
            "run_ev", after_seq=2, **META, heartbeat_sec=0.0))
        # one durable event then an idle heartbeat (the generator is unbounded)
        out["subscribe_event_then_heartbeat"] = await collect_n(box.subscribe(
            "run_hb", after_seq=0, **META, heartbeat_sec=0.0), 2)
        out["subscribe_heartbeat_first"] = await collect_n(box.subscribe(
            "run_hb", after_seq=1, **META, heartbeat_sec=0.0), 1)

    asyncio.run(run())
    out["heartbeat_keys"] = list(out["heartbeat"])
    out["backpressure_keys"] = list(out["backpressure"])
    return out


def outbox_load_cases():
    repo = FakeRepo()
    repo.hydrate = [
        ("run_h1", [envelope(1, "run.queued"), envelope(2, "run.started"), envelope(3, "run.succeeded")]),
        ("run_h2", []),
        ("run_h3", [envelope(1, "run.queued"), envelope(2, "run.recovered"),
                    envelope(3, "run.failed"), envelope(4, "run.cancelled")]),
    ]
    box = RunEventOutbox(repo)
    box.load()
    out = {
        "run_h1": {"next_seq": box._next_seq["run_h1"], "latest_seq": box.latest_seq("run_h1"),
                   "terminal_type": box.terminal_type("run_h1"), "is_terminal": box.is_terminal("run_h1"),
                   "replay_seqs": [e["seq"] for e in box.replay("run_h1")]},
        "run_h2": {"next_seq": box._next_seq["run_h2"], "latest_seq": box.latest_seq("run_h2"),
                   "terminal_type": box.terminal_type("run_h2"), "is_terminal": box.is_terminal("run_h2")},
        "run_h3": {"next_seq": box._next_seq["run_h3"], "latest_seq": box.latest_seq("run_h3"),
                   "terminal_type": box.terminal_type("run_h3"), "is_terminal": box.is_terminal("run_h3")},
    }
    box.load()  # idempotent: no second hydration pass
    out["loaded_twice_latest"] = box.latest_seq("run_h1")
    return out


# ------------------------------------------------------------------- SSE bytes
def sse_cases():
    box = RunEventOutbox(FakeRepo())
    durable = asyncio.run(box.publish("run_sse", "run.message.completed", {
        "message_id": "msg_1", "text": "中文 ok <>&\u2028", "n": 1, "ratio": 0.1,
        "big": 1e16, "tiny": 1e-07, "neg_zero": -0.0,
    }, **META))
    heartbeat = box.heartbeat("run_sse", cursor=1, **META, parent_run_id=None)
    backpressure = box.backpressure_envelope("run_sse", cursor=0, **META, parent_run_id=None)
    no_persistence = {k: v for k, v in heartbeat.items() if k != "persistence"}
    return {
        "durable": serialize_sse(durable),
        "durable_envelope": durable,
        "heartbeat": serialize_sse(heartbeat),
        "backpressure": serialize_sse(backpressure),
        "no_persistence_key": serialize_sse(no_persistence),
        "nan_inf_payload": serialize_sse({**durable, "payload": {"x": float("nan"), "y": float("inf")}}),
        "control_chars": serialize_sse({**durable, "payload": {"s": "\u0001\t\n\"\\"}}),
    }


def redaction_cases():
    """service.py sse_stream lines 657-661, replicated verbatim."""
    def shape(envelope, authorized):
        if not authorized and isinstance(envelope.get("payload"), dict):
            payload = envelope["payload"]
            if "reasoning_content_delta" in payload:
                payload["reasoning_content_delta"] = ""
            payload.pop("reasoning_content", None)
        return envelope

    full = {"type": "run.output.delta", "payload": {
        "reasoning_content_delta": "thought", "reasoning_content": "raw", "text": "answer"}}
    delta_only = {"type": "run.output.delta", "payload": {"reasoning_content_delta": "thought"}}
    plain = {"type": "run.output.delta", "payload": {"text": "answer"}}
    return {
        "unauthorized_full": shape(json.loads(json.dumps(full)), False),
        "authorized_full": shape(json.loads(json.dumps(full)), True),
        "unauthorized_delta_only": shape(json.loads(json.dumps(delta_only)), False),
        "unauthorized_plain": shape(json.loads(json.dumps(plain)), False),
    }


# ------------------------------------------------------------- relay surfaces
def sse_queue_cases():
    """service.py sse_stream pump/consumer branches, replicated verbatim."""

    def decide(persistence, qsize, capacity, full_since, now, close_sec):
        durable = persistence == "durable"
        if not durable and qsize >= capacity:
            return "drop-transient"
        if durable and qsize >= capacity:
            if now - full_since >= close_sec:
                return "backpressure-close"
            return "block-until-space"
        return "emit"

    rows = []
    for persistence in ("durable", "transient"):
        for qsize in (0, 4, 5):
            for full_for in (0.0, 9.99, 10.0, 10.01):
                rows.append({
                    "persistence": persistence, "qsize": qsize, "capacity": 5,
                    "full_for": full_for,
                    "decision": decide(persistence, qsize, 5, 100.0, 100.0 + full_for, 10.0),
                    "tracks_committed": persistence == "durable",
                })
    return {"rows": rows}


def durable_prune_cases():
    """repository.prune_events selection, replicated verbatim (SQL is I/O)."""

    def select(occurred, capacity, cutoff):
        drop = set()
        if len(occurred) > capacity:
            drop.update(range(len(occurred) - capacity))
        drop.update(index for index, value in enumerate(occurred) if value < cutoff)
        return sorted(drop)

    vectors = [
        ([100.0, 200.0, 300.0, 400.0, 500.0], 3, 499.0),
        ([100.0, 200.0, 300.0], 10, 250.0),
        ([100.0, 200.0, 300.0], 10, 200.0),
        ([], 5, 0.0),
        ([1.0, 2.0], 0, 0.0),
        ([100.0, 200.0, 300.0, 400.0], 2, 401.0),
    ]
    return [{"occurred": occurred, "capacity": capacity, "cutoff": cutoff,
             "dropped": select(occurred, capacity, cutoff)}
            for occurred, capacity, cutoff in vectors]


def relay_gate_cases():
    def valid_array(value):
        return isinstance(value, list) and all(isinstance(t, str) for t in value)

    def body_value(body, key):
        return body.get(key) if isinstance(body, dict) else None

    inputs = [
        ("none", None), ("empty_object", {}), ("empty_list", []),
        ("ids_empty", {"event_ids": []}), ("ids_ok", {"event_ids": ["evt_a", "evt_b"]}),
        ("ids_mixed", {"event_ids": ["evt_a", 1]}), ("ids_string", {"event_ids": "evt_a"}),
        ("ids_null", {"event_ids": None}), ("ids_nested", {"event_ids": [["a"]]}),
        ("body_is_list", ["evt_a"]),
    ]
    return {
        "event_ids_truth_table": {
            name: {"value": body_value(body, "event_ids"), "valid": valid_array(body_value(body, "event_ids"))}
            for name, body in inputs
        },
        "task_ids_truth_table": {
            name: {"value": body_value(body, "task_ids"), "valid": valid_array(body_value(body, "task_ids"))}
            for name, body in [("none", None), ("empty", {"task_ids": []}),
                               ("ok", {"task_ids": ["t1", "t2"]}), ("int", {"task_ids": [1]}),
                               ("event_ids_only", {"event_ids": ["e"]})]
        },
        "event_ids_error": err_dict(validation_failed("event_ids must be an array of strings")),
        "task_ids_error": err_dict(validation_failed("task_ids must be an array of strings")),
        "seam_missing": err_dict(upstream_unavailable("flow reports seam is not configured")),
    }


def relay_reports_seam():
    from services.run.dispatch import DispatchService
    fake = types.SimpleNamespace(flow=types.SimpleNamespace())  # no `pending` attribute
    return {
        "reports_pending_no_seam": raised(lambda: DispatchService.reports_pending(fake)),
        "reports_mark_no_seam": raised(lambda: DispatchService.reports_mark(fake, ["t1"])),
    }


def repository_relay_cases():
    out = {}
    with tempfile.TemporaryDirectory(dir=str(TESTDATA), prefix=".probe-db-") as tmp:
        repo = RunRepository(Path(tmp) / "runs.db")
        repo.init()
        spec = {"run_id": "run_r", "session_id": "s_probe", "workspace_id": "ws_probe",
                "principal": {"principal_id": "p_probe"}, "messages": [], "budget": {"max_steps": 1},
                "model": {}}
        repo.create_run(spec)
        for seq, event_type in enumerate(("run.queued", "run.started", "run.succeeded"), start=1):
            repo.append_event(envelope(seq, event_type, event_id=f"evt_{seq:04d}", run_id="run_r"))
        out["pending_all"] = [e["event_id"] for e in repo.pending_events()]
        out["pending_limit_2"] = [e["event_id"] for e in repo.pending_events(2)]
        out["mark_empty"] = repo.mark_events_published([])
        out["mark_first"] = repo.mark_events_published(["evt_0001"])
        out["mark_first_again"] = repo.mark_events_published(["evt_0001"])
        out["mark_mixed"] = repo.mark_events_published(["evt_0002", "evt_0002", "evt_0003", "evt_missing"])
        out["mark_all_again"] = repo.mark_events_published(["evt_0001", "evt_0002", "evt_0003"])
        out["pending_after"] = [e["event_id"] for e in repo.pending_events()]
        out["latest_seq"] = repo.latest_seq("run_r")

        repo2 = RunRepository(Path(tmp) / "runs2.db")
        repo2.init()
        repo2.create_run(dict(spec, run_id="run_p"))
        for seq in range(1, 6):
            repo2.append_event(envelope(seq, "run.output.delta", event_id=f"evt_{seq:04d}", run_id="run_p"))
        dropped = repo2.prune_events("run_p", window_seconds=0, capacity=3)
        out["prune_window_zero"] = {"dropped": [e["event_id"] for e in dropped],
                                    "remaining_latest": repo2.latest_seq("run_p")}
        repo2.close()
        repo.close()
    return out


def time_cases():
    """ids.to_rfc3339 / ids.parse_rfc3339 round trip (real functions, frozen epoch input)."""
    values = [0.0, 0.5, 1767323045.0, 1767323045.123, 1767323045.1239, 1767323045.999999,
              1767323045.0005, 1767323045.9995, 1.0 / 3.0, 1e9 + 0.0004]
    out = {}
    for value in values:
        text = ids.to_rfc3339(datetime.fromtimestamp(value, timezone.utc))
        out[repr(value)] = {"rfc3339": text, "parsed_repr": repr(ids.parse_rfc3339(text).timestamp())}
    out["is_rfc3339"] = [[text, ids.is_rfc3339(text)] for text in
                         ["2026-01-02T03:04:05.123Z", "2026-01-02T03:04:05.123+00:00",
                          "2026-01-02 03:04:05.123Z", "2026-01-02T03:04:05.123", "", None]]
    return out


def constants_cases():
    return {
        "terminal_event_types": sorted(TERMINAL_EVENT_TYPES),
        "schema_version_events": 1,
        "producer": "run",
        "persistence_values": ["durable", "transient"],
        "event_log_defaults": {"max_replay_per_run": EventLog().max_replay_per_run,
                               "heartbeat_sec": EventLog().heartbeat_sec},
    }


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform})
    emit("constants", constants_cases())
    emit("time", time_cases())
    emit("eventlog", eventlog_cases())
    emit("eventlog_errors", eventlog_errors())
    emit("eventlog_trim", eventlog_trim_case())
    emit("outbox_publish", outbox_publish_cases())
    emit("outbox_terminal", outbox_terminal_cases())
    emit("outbox_prune", outbox_prune_cases())
    emit("outbox_cursor", outbox_cursor_cases())
    emit("outbox_stream", outbox_stream_cases())
    emit("outbox_load", outbox_load_cases())
    emit("sse", sse_cases())
    emit("redaction", redaction_cases())
    emit("sse_queue", sse_queue_cases())
    emit("durable_prune", durable_prune_cases())
    emit("relay_gate", relay_gate_cases())
    emit("relay_reports", relay_reports_seam())
    emit("repository_relay", repository_relay_cases())


if __name__ == "__main__":
    main()