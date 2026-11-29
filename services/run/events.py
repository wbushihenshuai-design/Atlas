"""In-memory event-log adapter with per-run sequence numbers and replay.

NATS is the production transport; this adapter is the deterministic contract
implementation used by local development and tests. Event semantics stay the
same regardless of transport.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from collections import defaultdict
from typing import Any, AsyncIterator, Dict, List, Optional


class EventLog:
    def __init__(self, *, max_replay_per_run: int = 1000, heartbeat_sec: float = 15.0):
        self.max_replay_per_run = max_replay_per_run
        self.heartbeat_sec = heartbeat_sec
        self._events: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        self._next_seq: Dict[str, int] = defaultdict(lambda: 1)
        self._conditions: Dict[str, asyncio.Condition] = defaultdict(asyncio.Condition)
        self._lock = asyncio.Lock()

    async def publish(
        self,
        run_id: str,
        event_type: str,
        payload: Dict[str, Any],
        *,
        parent_run_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not run_id or not event_type:
            raise ValueError("run_id and event_type are required")
        async with self._lock:
            seq = self._next_seq[run_id]
            self._next_seq[run_id] = seq + 1
            event = {
                "event_id": f"ev_{uuid.uuid4().hex}",
                "run_id": run_id,
                "parent_run_id": parent_run_id,
                "seq": seq,
                "type": event_type,
                "schema_version": 1,
                "payload": payload,
                "ts": time.time(),
            }
            events = self._events[run_id]
            events.append(event)
            if len(events) > self.max_replay_per_run:
                del events[: len(events) - self.max_replay_per_run]
        async with self._conditions[run_id]:
            self._conditions[run_id].notify_all()
        return event

    def replay(self, run_id: str, *, after_seq: int = 0, limit: int = 100) -> List[Dict[str, Any]]:
        if limit < 1:
            raise ValueError("limit must be positive")
        return [e for e in self._events.get(run_id, []) if e["seq"] > after_seq][:limit]

    def next_seq(self, run_id: str) -> int:
        return self._next_seq[run_id]

    async def subscribe(self, run_id: str, *, after_seq: int = 0) -> AsyncIterator[Dict[str, Any]]:
        """Yield replayed then live events; emit heartbeat envelopes while idle."""
        cursor = after_seq
        while True:
            pending = self.replay(run_id, after_seq=cursor, limit=100)
            if pending:
                for event in pending:
                    cursor = event["seq"]
                    yield event
                continue
            async with self._conditions[run_id]:
                # Re-check under the condition to avoid missing a publish that
                # happened between replay() and wait().
                if self.replay(run_id, after_seq=cursor, limit=1):
                    continue
                try:
                    await asyncio.wait_for(self._conditions[run_id].wait(), self.heartbeat_sec)
                except TimeoutError:
                    yield {
                        "event_id": f"ev_{uuid.uuid4().hex}",
                        "run_id": run_id,
                        "parent_run_id": None,
                        "seq": cursor,
                        "type": "heartbeat",
                        "schema_version": 1,
                        "payload": {"next_seq": self.next_seq(run_id)},
                        "ts": time.time(),
                    }
