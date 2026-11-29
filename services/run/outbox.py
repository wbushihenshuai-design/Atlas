"""Durable run-event outbox with the frozen contract envelope and SSE semantics.

Additive HTTP-facing wrapper around the run primitives: the M1 in-process
``services/run/events.py`` EventLog keeps its internal shape and behavior
untouched; this outbox is the contract surface (contracts/events.md +
schemas/event-envelope.schema.json + schemas/run-event.schema.json).

Guarantees:
- durable events are written to ``run.run_events`` (same transaction as the
  domain state update) before they become SSE-visible;
- ``seq`` is per-run, dense from 1; ``event_id`` is ``evt_<uuid>``;
- exactly one terminal event per run (first writer wins);
- replay window: >= ``replay_window_seconds`` AND last ``replay_capacity``
  events; eviction is oldest-first and reported via 410 REPLAY_EXPIRED;
- Last-Event-ID resolves to a seq; unknown/mismatched IDs are 409 CONFLICT,
  evicted positions are 410 with run_id/oldest_available_seq/latest_seq;
- heartbeats are transient envelopes (seq=last_committed_seq) that never enter
  the replay log and never carry an SSE ``id:``;
- replay→live handoff uses one atomic cursor under the per-run condition so no
  boundary event is missed.
"""
from __future__ import annotations

import asyncio
import json
import time
from collections import defaultdict
from typing import Any, AsyncIterator

from services.run.dto import TERMINAL_EVENT_TYPES
from services.run.errors import conflict, replay_expired
from services.run.ids import iso_now, new_id, parse_rfc3339
from services.run.repository import RunRepository

# Tombstones keep evicted event_id→seq so an evicted Last-Event-ID yields 410
# (not 409). Bounded per run; beyond the bound the oldest tombstones are dropped
# and those IDs degrade to 409 (documented dev-baseline limit).
_TOMBSTONE_CAPACITY = 100_000


class RunEventOutbox:
    def __init__(self, repository: RunRepository, *, replay_window_seconds: int = 3600,
                 replay_capacity: int = 10_000, heartbeat_sec: float = 15.0):
        self.repository = repository
        self.replay_window_seconds = replay_window_seconds
        self.replay_capacity = replay_capacity
        self.heartbeat_sec = heartbeat_sec
        self._events: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._next_seq: dict[str, int] = defaultdict(lambda: 1)
        self._terminal: dict[str, str] = {}
        self._tombstones: dict[str, dict[str, int]] = defaultdict(dict)
        self._conditions: dict[str, asyncio.Condition] = defaultdict(asyncio.Condition)
        self._lock = asyncio.Lock()
        self._loaded = False

    # ------------------------------------------------------------- lifecycle
    def load(self) -> None:
        """Hydrate the replay cache from the durable outbox (service startup)."""
        if self._loaded:
            return
        for run in self.repository.list_runs():
            run_id = run["run_id"]
            events = self.repository.events(run_id)
            self._events[run_id] = events
            self._next_seq[run_id] = (events[-1]["seq"] + 1) if events else 1
            for event in events:
                if event["type"] in TERMINAL_EVENT_TYPES:
                    self._terminal[run_id] = event["type"]
        self._loaded = True

    # -------------------------------------------------------------- publishing
    async def publish(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        request_id: str,
        workspace_id: str,
        principal_id: str,
        parent_run_id: str | None = None,
        persistence: str = "durable",
    ) -> dict[str, Any] | None:
        """Append one durable contract envelope; returns None when deduped.

        Terminal events are first-writer-wins: a second terminal publish for the
        same run is dropped (the registry/repository conditional updates already
        guarantee the state race; this keeps the event log consistent with it).
        """
        if persistence != "durable":
            raise ValueError("the outbox only stores durable events; heartbeats are built per connection")
        async with self._lock:
            if event_type == "run.recovered":
                # A recovered attempt may reach a fresh terminal; the previous
                # attempt's terminal (if any) stays in the log as audit history.
                self._terminal.pop(run_id, None)
            if event_type in TERMINAL_EVENT_TYPES:
                if run_id in self._terminal:
                    return None
                self._terminal[run_id] = event_type
            seq = self._next_seq[run_id]
            self._next_seq[run_id] = seq + 1
            if event_type in TERMINAL_EVENT_TYPES:
                # TerminalPayload.last_seq points at the terminal event itself.
                payload = {**payload, "last_seq": seq}
            envelope = {
                "event_id": new_id("evt"),
                "request_id": request_id,
                "workspace_id": workspace_id,
                "principal_id": principal_id,
                "run_id": run_id,
                "parent_run_id": parent_run_id,
                "seq": seq,
                "type": event_type,
                "schema_version": 1,
                "occurred_at": iso_now(),
                "producer": "run",
                "persistence": "durable",
                "payload": payload,
            }
            self.repository.append_event(envelope)
            self._events[run_id].append(envelope)
            self._prune(run_id)
        async with self._conditions[run_id]:
            self._conditions[run_id].notify_all()
        return envelope

    def _prune(self, run_id: str) -> None:
        events = self._events[run_id]
        cutoff = time.time() - self.replay_window_seconds
        drop_count = 0
        if len(events) > self.replay_capacity:
            drop_count = len(events) - self.replay_capacity
        while drop_count < len(events):
            occurred = parse_rfc3339(events[drop_count]["occurred_at"]).timestamp()
            if occurred >= cutoff:
                break
            drop_count += 1
        if drop_count:
            dropped = events[:drop_count]
            del events[:drop_count]
            tombstones = self._tombstones[run_id]
            for event in dropped:
                tombstones[event["event_id"]] = event["seq"]
            if len(tombstones) > _TOMBSTONE_CAPACITY:
                for key in list(tombstones)[: len(tombstones) - _TOMBSTONE_CAPACITY]:
                    del tombstones[key]
            self.repository.prune_events(
                run_id, window_seconds=self.replay_window_seconds, capacity=self.replay_capacity,
            )

    # ---------------------------------------------------------------- reading
    def latest_seq(self, run_id: str) -> int:
        return self._next_seq[run_id] - 1

    def oldest_available_seq(self, run_id: str) -> int:
        events = self._events.get(run_id, [])
        return events[0]["seq"] if events else 0

    def is_terminal(self, run_id: str) -> bool:
        return run_id in self._terminal

    def terminal_type(self, run_id: str) -> str | None:
        return self._terminal.get(run_id)

    def replay(self, run_id: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        return [event for event in self._events.get(run_id, []) if event["seq"] > after_seq]

    def resolve_cursor(self, run_id: str, *, last_event_id: str | None, after_seq: int | None) -> int:
        """Validate Last-Event-ID / after_seq and return the resume cursor.

        contracts/events.md: Header wins when both are present and must point
        at the same position; unknown/mismatched ID → 409; evicted position or
        log hole → 410 with the snapshot-recovery fields.
        """
        latest = self.latest_seq(run_id)
        oldest = self.oldest_available_seq(run_id)
        header_seq: int | None = None
        if last_event_id is not None:
            match = next((e for e in self._events.get(run_id, []) if e["event_id"] == last_event_id), None)
            if match is not None:
                header_seq = match["seq"]
            elif last_event_id in self._tombstones.get(run_id, {}):
                raise replay_expired(run_id, oldest, latest)
            else:
                raise conflict("Last-Event-ID does not belong to this run", code="CONFLICT")
        if header_seq is not None:
            if after_seq is not None and after_seq != header_seq:
                raise conflict("Last-Event-ID and after_seq must point at the same position", code="CONFLICT")
            return header_seq
        cursor = after_seq if after_seq is not None else 0
        if cursor < 0:
            raise conflict("after_seq must be non-negative", code="CONFLICT")
        if latest > 0 and cursor < oldest - 1:
            # Requested position fell out of the replay window (or a log hole).
            raise replay_expired(run_id, oldest, latest)
        if cursor > latest:
            raise conflict("after_seq is ahead of the latest committed event", code="CONFLICT")
        return cursor

    def heartbeat(self, run_id: str, *, cursor: int, request_id: str, workspace_id: str,
                  principal_id: str, parent_run_id: str | None) -> dict[str, Any]:
        """Transient heartbeat envelope: never persisted, never an SSE id."""
        return {
            "event_id": new_id("evt"),
            "request_id": request_id,
            "workspace_id": workspace_id,
            "principal_id": principal_id,
            "run_id": run_id,
            "parent_run_id": parent_run_id,
            "seq": cursor,
            "type": "stream.heartbeat",
            "schema_version": 1,
            "occurred_at": iso_now(),
            "producer": "run",
            "persistence": "transient",
            "payload": {"last_committed_seq": cursor, "server_time": iso_now()},
        }

    # ------------------------------------------------------------ subscription
    async def subscribe(
        self,
        run_id: str,
        *,
        after_seq: int,
        request_id: str,
        workspace_id: str,
        principal_id: str,
        parent_run_id: str | None = None,
        heartbeat_sec: float | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Replay durable events after the cursor, then switch to live atomically.

        Yields the terminal event and stops; heartbeats are emitted while idle.
        The caller (SSE endpoint) owns backpressure and connection lifetime.
        """
        interval = self.heartbeat_sec if heartbeat_sec is None else heartbeat_sec
        cursor = after_seq
        terminal_type = self._terminal.get(run_id)
        terminal_seq = 0
        if terminal_type:
            terminal_seq = next(
                (e["seq"] for e in self._events.get(run_id, []) if e["type"] == terminal_type), 0,
            )
        while True:
            # Reconnecting a terminal run whose terminal was already delivered
            # closes immediately (events.md #5: no new terminal events).
            if terminal_type and terminal_seq and cursor >= terminal_seq:
                return
            pending = [e for e in self._events.get(run_id, []) if e["seq"] > cursor]
            if pending:
                for event in pending:
                    cursor = event["seq"]
                    yield event
                    if event["type"] in TERMINAL_EVENT_TYPES:
                        return
                continue
            async with self._conditions[run_id]:
                # Re-check under the condition: a publish between replay and
                # wait() must not be missed (atomic replay→live cursor).
                if any(e["seq"] > cursor for e in self._events.get(run_id, [])):
                    continue
                try:
                    await asyncio.wait_for(self._conditions[run_id].wait(), interval)
                except (TimeoutError, asyncio.TimeoutError):
                    yield self.heartbeat(
                        run_id, cursor=cursor, request_id=request_id, workspace_id=workspace_id,
                        principal_id=principal_id, parent_run_id=parent_run_id,
                    )

    def backpressure_envelope(self, run_id: str, *, cursor: int, request_id: str, workspace_id: str,
                              principal_id: str, parent_run_id: str | None) -> dict[str, Any]:
        return {
            "event_id": new_id("evt"),
            "request_id": request_id,
            "workspace_id": workspace_id,
            "principal_id": principal_id,
            "run_id": run_id,
            "parent_run_id": parent_run_id,
            "seq": cursor,
            "type": "stream.backpressure",
            "schema_version": 1,
            "occurred_at": iso_now(),
            "producer": "run",
            "persistence": "transient",
            "payload": {"last_committed_seq": cursor},
        }


def serialize_sse(envelope: dict[str, Any]) -> str:
    """One SSE frame; durable events carry ``id:``, transient ones never do."""
    lines: list[str] = []
    if envelope.get("persistence") == "durable":
        lines.append(f"id: {envelope['event_id']}")
    lines.append(f"event: {envelope['type']}")
    lines.append("data: " + json.dumps(envelope, ensure_ascii=False, separators=(",", ":")))
    return "\n".join(lines) + "\n\n"


__all__ = ["RunEventOutbox", "serialize_sse"]
