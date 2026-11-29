"""Own SQLite repository with occurrence idempotency, conditional state updates and a
transactional outbox (contracts/events.md: domain state + outbox in the same transaction,
relay marks after publishing, consumers dedupe by (consumer_name, event_id))."""
from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from services.scheduler.models import (
    OccurrenceState,
    ScheduleSpec,
    SchedulerError,
    TERMINAL_STATES,
    due_plan,
    initial_next,
    iso_time,
    new_id,
)

SCHEMA_VERSION = 2
MIGRATION_SPEC_V1 = {
    "migration_id": "20261121000001_init_scheduler",
    "service": "scheduler",
    "schema_name": "scheduler",
    "from_version": 0,
    "to_version": 1,
    "phase": "expand",
    "requires_downtime": False,
    "destructive": False,
    "prechecks": ["verify schema_version=0 and a tested restore point", "verify free disk and lock wait"],
    "steps": ["create schedules and occurrences", "verify schedule_id+scheduled_for uniqueness and state checks"],
    "rollback": {"strategy": "drop_expansion", "verified_by": "rollback rehearsal on an empty scheduler schema"},
    "owner": "scheduler-service-owner",
}
# Wave 1 additive proposal: occurrence request_id + scheduler outbox.
# Submitted to the main agent via services/scheduler/README.md; migrations/ untouched.
MIGRATION_SPEC = {
    "migration_id": "20261122000001_scheduler_outbox",
    "service": "scheduler",
    "schema_name": "scheduler",
    "from_version": 1,
    "to_version": 2,
    "phase": "expand",
    "requires_downtime": False,
    "destructive": False,
    "prechecks": ["verify schema_version=1 and a tested restore point", "verify free disk and lock wait"],
    "steps": [
        "ALTER occurrences ADD request_id (nullable; generated on first event for old rows)",
        "CREATE scheduler_events outbox (event_id unique, envelope JSON, published_at marker)",
        "verify lifecycle transitions emit exactly one durable event in the same transaction",
    ],
    "rollback": {"strategy": "drop_expansion", "verified_by": "v1 code ignores the added column/table; rehearsal on a copy"},
    "owner": "scheduler-service-owner",
}
MIGRATION_SPECS = [MIGRATION_SPEC_V1, MIGRATION_SPEC]

# Single-tenant dev baseline binding (Wave 1 open question #1) used only when a schedule
# carries no explicit workspace/principal; the gateway binds real values in production.
LOCAL_DEV_WORKSPACE_ID = "ws_00000000-0000-7000-8000-000000000000"
LOCAL_DEV_PRINCIPAL_ID = "svc_00000000-0000-7000-8000-000000000000"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS schedules (
    schedule_id TEXT PRIMARY KEY,
    spec_json TEXT NOT NULL,
    next_run_at REAL NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS occurrences (
    occurrence_id TEXT PRIMARY KEY,
    schedule_id TEXT NOT NULL REFERENCES schedules(schedule_id),
    scheduled_for REAL NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','running','waiting','succeeded','failed','cancelled','interrupted')),
    attempt INTEGER NOT NULL DEFAULT 1,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    output TEXT NOT NULL DEFAULT '',
    error_code TEXT,
    error_message TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    updated_at REAL NOT NULL,
    request_id TEXT,
    UNIQUE(schedule_id, scheduled_for)
);
CREATE INDEX IF NOT EXISTS occurrences_claim_idx ON occurrences(state, scheduled_for);
CREATE INDEX IF NOT EXISTS occurrences_schedule_idx ON occurrences(schedule_id, scheduled_for);
CREATE TABLE IF NOT EXISTS scheduler_events (
    event_id TEXT PRIMARY KEY,
    schedule_id TEXT NOT NULL,
    occurrence_id TEXT,
    envelope_json TEXT NOT NULL,
    published_at REAL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS scheduler_events_pending_idx ON scheduler_events(published_at, created_at);
"""
_UPGRADE_V1 = (
    "ALTER TABLE occurrences ADD COLUMN request_id TEXT",
)


class SchedulerRepository:
    def __init__(self, path: str | Path = ":memory:", *, workspace_id: str | None = None,
                 principal_id: str | None = None):
        self.path = str(path)
        self._workspace_id = workspace_id or LOCAL_DEV_WORKSPACE_ID
        self._principal_id = principal_id or LOCAL_DEV_PRINCIPAL_ID
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA journal_mode=WAL")
        with self._lock:
            self._db.executescript(_SCHEMA)
            row = self._db.execute("SELECT version FROM schema_meta").fetchone()
            if row is None:
                self._db.execute("INSERT INTO schema_meta(version) VALUES (?)", (SCHEMA_VERSION,))
            elif row[0] == 1:
                for statement in _UPGRADE_V1:
                    self._db.execute(statement)
                self._db.execute("UPDATE schema_meta SET version=?", (SCHEMA_VERSION,))
            elif row[0] != SCHEMA_VERSION:
                raise RuntimeError(f"scheduler schema version {row[0]} != {SCHEMA_VERSION}")

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            else:
                self._db.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @staticmethod
    def _schedule(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        value = dict(row)
        value["spec"] = ScheduleSpec.from_dict(json.loads(value.pop("spec_json")))
        value["enabled"] = bool(value["enabled"])
        return value

    @staticmethod
    def _occurrence(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        value = dict(row)
        value["cancel_requested"] = bool(value["cancel_requested"])
        value["scheduled_at"] = iso_time(value["scheduled_for"])
        return value

    # -- outbox ------------------------------------------------------------------
    def _event(self, db: sqlite3.Connection, schedule: dict[str, Any], occurrence: dict[str, Any] | None,
               event_type: str, payload: dict[str, Any]) -> None:
        spec: ScheduleSpec = schedule["spec"]
        request_id = (occurrence or {}).get("request_id")
        if occurrence is not None and not request_id:
            request_id = new_id("req")
            db.execute("UPDATE occurrences SET request_id=? WHERE occurrence_id=?",
                       (request_id, occurrence["occurrence_id"]))
        envelope = {
            "event_id": new_id("evt"),
            "request_id": request_id or new_id("req"),
            "workspace_id": spec.workspace_id or self._workspace_id,
            "principal_id": spec.principal_id or self._principal_id,
            "run_id": None,
            "parent_run_id": None,
            "seq": 0,
            "type": event_type,
            "schema_version": 1,
            "occurred_at": iso_time(time.time()),
            "producer": "scheduler",
            "persistence": "durable",
            "payload": payload,
        }
        db.execute(
            "INSERT INTO scheduler_events(event_id,schedule_id,occurrence_id,envelope_json,created_at) VALUES (?,?,?,?,?)",
            (envelope["event_id"], schedule["schedule_id"],
             occurrence["occurrence_id"] if occurrence else None,
             json.dumps(envelope, separators=(",", ":")), time.time()),
        )

    def list_events(self, *, schedule_id: str | None = None, occurrence_id: str | None = None,
                    unpublished_only: bool = False, limit: int = 1000) -> list[dict[str, Any]]:
        if limit < 1 or limit > 10_000:
            raise ValueError("limit must be between 1 and 10000")
        clauses, params = [], []
        if schedule_id:
            clauses.append("schedule_id=?")
            params.append(schedule_id)
        if occurrence_id:
            clauses.append("occurrence_id=?")
            params.append(occurrence_id)
        if unpublished_only:
            clauses.append("published_at IS NULL")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._db.execute(
                f"SELECT envelope_json FROM scheduler_events {where} ORDER BY rowid LIMIT ?", params
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def mark_events_published(self, event_ids: list[str]) -> int:
        if not event_ids:
            return 0
        now = time.time()
        marked = 0
        with self._tx() as db:
            for event_id in event_ids:
                marked += db.execute(
                    "UPDATE scheduler_events SET published_at=? WHERE event_id=? AND published_at IS NULL",
                    (now, event_id)).rowcount
        return marked

    # -- schedules -----------------------------------------------------------------
    def create_schedule(self, spec: ScheduleSpec, *, now: float | None = None) -> dict[str, Any]:
        current = time.time() if now is None else now
        schedule_id = new_id("sch")
        next_run = initial_next(spec, current)
        with self._tx() as db:
            db.execute("INSERT INTO schedules(schedule_id,spec_json,next_run_at,enabled,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                       (schedule_id, json.dumps(spec.to_dict(), separators=(",", ":")), next_run, 1, current, current))
            schedule = self._schedule(db.execute("SELECT * FROM schedules WHERE schedule_id=?", (schedule_id,)).fetchone())
            self._event(db, schedule, None, "schedule.created", {"name": spec.name, "kind": spec.kind,
                                                                 "read_only": spec.read_only})
        return self.get_schedule(schedule_id)

    def get_schedule(self, schedule_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._db.execute("SELECT * FROM schedules WHERE schedule_id=?", (schedule_id,)).fetchone()
        value = self._schedule(row)
        if value is None:
            raise SchedulerError("SCHEDULE_NOT_FOUND", schedule_id)
        return value

    def list_schedules(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM schedules ORDER BY created_at,schedule_id").fetchall()
        return [self._schedule(row) for row in rows]

    def set_enabled(self, schedule_id: str, enabled: bool) -> dict[str, Any]:
        with self._tx() as db:
            if not db.execute("UPDATE schedules SET enabled=?,updated_at=? WHERE schedule_id=?",
                              (int(enabled), time.time(), schedule_id)).rowcount:
                raise SchedulerError("SCHEDULE_NOT_FOUND", schedule_id)
            schedule = self._schedule(db.execute("SELECT * FROM schedules WHERE schedule_id=?", (schedule_id,)).fetchone())
            self._event(db, schedule, None, "schedule.updated", {"enabled": bool(enabled)})
        return self.get_schedule(schedule_id)

    def enqueue_due(self, schedule_id: str, *, now: float, recovery: bool) -> dict[str, Any] | None:
        with self._tx() as db:
            schedule = self._schedule(db.execute("SELECT * FROM schedules WHERE schedule_id=?", (schedule_id,)).fetchone())
            if schedule is None:
                raise SchedulerError("SCHEDULE_NOT_FOUND", schedule_id)
            if not schedule["enabled"]:
                return None
            spec: ScheduleSpec = schedule["spec"]
            count, latest, next_future = due_plan(spec, schedule["next_run_at"], now)
            if not count or latest is None:
                return None
            # G0: side-effecting missed runs are never backfilled; read-only backfills at most once.
            allow_run = spec.read_only or not recovery
            state = "queued" if allow_run else "cancelled"
            code = None if allow_run else "MISSED_SIDE_EFFECT"
            message = None if allow_run else f"skipped {count} missed side-effecting occurrence(s); no automatic backfill"
            existing = db.execute("SELECT * FROM occurrences WHERE schedule_id=? AND scheduled_for=?",
                                  (schedule_id, latest)).fetchone()
            if existing is None:
                occurrence_id = new_id("occ")
                db.execute(
                    """INSERT INTO occurrences(occurrence_id,schedule_id,scheduled_for,state,error_code,error_message,
                       created_at,updated_at,request_id) VALUES (?,?,?,?,?,?,?,?,?)""",
                    (occurrence_id, schedule_id, latest, state, code, message, now, now, new_id("req")),
                )
            else:
                occurrence_id = existing["occurrence_id"]
                if recovery and not allow_run and existing["state"] == "queued":
                    db.execute("""UPDATE occurrences SET state='cancelled',error_code=?,error_message=?,finished_at=?,updated_at=?
                                  WHERE occurrence_id=? AND state='queued'""",
                               (code, message, now, now, occurrence_id))
            db.execute("UPDATE schedules SET next_run_at=?,updated_at=? WHERE schedule_id=?", (next_future, now, schedule_id))
            occurrence = self._occurrence(db.execute("SELECT * FROM occurrences WHERE occurrence_id=?",
                                                     (occurrence_id,)).fetchone())
            if allow_run:
                if existing is None or existing["state"] != "queued":
                    self._event(db, schedule, occurrence, "schedule.occurrence.queued",
                                {"scheduled_at": occurrence["scheduled_at"], "due_count": count,
                                 "coalesced": max(0, count - 1), "recovery": recovery})
            else:
                self._event(db, schedule, occurrence, "schedule.missed.skipped",
                            {"due_count": count, "coalesced": max(0, count - 1), "reason": "MISSED_SIDE_EFFECT"})
        return {"occurrence": self.get_occurrence(occurrence_id), "due_count": count,
                "coalesced": max(0, count - 1), "automatic_backfill": allow_run}

    def trigger(self, schedule_id: str, *, now: float | None = None) -> dict[str, Any]:
        current = time.time() if now is None else now
        with self._tx() as db:
            schedule = self._schedule(db.execute("SELECT * FROM schedules WHERE schedule_id=?", (schedule_id,)).fetchone())
            if schedule is None:
                raise SchedulerError("SCHEDULE_NOT_FOUND", schedule_id)
            occurrence_id = new_id("occ")
            inserted = db.execute("""INSERT INTO occurrences(occurrence_id,schedule_id,scheduled_for,state,created_at,updated_at,request_id)
                          VALUES (?,?,?,'queued',?,?,?) ON CONFLICT(schedule_id,scheduled_for) DO NOTHING""",
                       (occurrence_id, schedule_id, current, current, current, new_id("req"))).rowcount
            row = db.execute("SELECT * FROM occurrences WHERE schedule_id=? AND scheduled_for=?",
                             (schedule_id, current)).fetchone()
            if inserted:
                self._event(db, schedule, self._occurrence(row), "schedule.occurrence.queued",
                            {"scheduled_at": iso_time(current), "trigger": True})
        return self._occurrence(row)

    def claim_queued(self, limit: int) -> list[dict[str, Any]]:
        claimed: list[dict[str, Any]] = []
        now = time.time()
        with self._tx() as db:
            rows = db.execute("SELECT * FROM occurrences WHERE state='queued' ORDER BY scheduled_for,occurrence_id LIMIT ?",
                              (limit,)).fetchall()
            for row in rows:
                changed = db.execute(
                    """UPDATE occurrences SET state='running',started_at=COALESCE(started_at,?),finished_at=NULL,updated_at=?
                       WHERE occurrence_id=? AND attempt=? AND state='queued' AND cancel_requested=0""",
                    (now, now, row["occurrence_id"], row["attempt"]),
                ).rowcount
                if changed:
                    occurrence = self.get_occurrence(row["occurrence_id"])
                    schedule = self._schedule(db.execute("SELECT * FROM schedules WHERE schedule_id=?",
                                                         (row["schedule_id"],)).fetchone())
                    self._event(db, schedule, occurrence, "schedule.occurrence.started",
                                {"attempt": occurrence["attempt"]})
                    claimed.append(occurrence)
        return claimed

    def get_occurrence(self, occurrence_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._db.execute("SELECT * FROM occurrences WHERE occurrence_id=?", (occurrence_id,)).fetchone()
        value = self._occurrence(row)
        if value is None:
            raise SchedulerError("OCCURRENCE_NOT_FOUND", occurrence_id)
        return value

    def list_occurrences(self, *, schedule_id: str | None = None, state: str | None = None,
                         limit: int = 200) -> list[dict[str, Any]]:
        if limit < 1 or limit > 1000:
            raise ValueError("limit must be between 1 and 1000")
        clauses, params = [], []
        if schedule_id:
            clauses.append("schedule_id=?")
            params.append(schedule_id)
        if state:
            if state not in {item.value for item in OccurrenceState}:
                raise ValueError("invalid occurrence state")
            clauses.append("state=?")
            params.append(state)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._db.execute(f"SELECT * FROM occurrences {where} ORDER BY scheduled_for DESC,occurrence_id LIMIT ?",
                                    params).fetchall()
        return [self._occurrence(row) for row in rows]

    def succeed(self, occurrence_id: str, attempt: int, output: str) -> bool:
        return self._finish_running(occurrence_id, attempt, "succeeded", output, None, None)

    def fail(self, occurrence_id: str, attempt: int, code: str, message: str) -> bool:
        return self._finish_running(occurrence_id, attempt, "failed", "", code, message)

    def mark_cancelled(self, occurrence_id: str, attempt: int) -> bool:
        return self._finish_running(occurrence_id, attempt, "cancelled", "", "CANCELLED", "cancellation requested")

    def _finish_running(self, occurrence_id: str, attempt: int, state: str, output: str,
                        code: str | None, message: str | None) -> bool:
        now = time.time()
        guard = "AND cancel_requested=0" if state in {"succeeded", "failed"} else ""
        with self._tx() as db:
            changed = db.execute(
                f"""UPDATE occurrences SET state=?,output=?,error_code=?,error_message=?,finished_at=?,updated_at=?
                    WHERE occurrence_id=? AND attempt=? AND state='running' {guard}""",
                (state, output, code, message, now, now, occurrence_id, attempt),
            ).rowcount
            if changed:
                occurrence = self._occurrence(db.execute("SELECT * FROM occurrences WHERE occurrence_id=?",
                                                         (occurrence_id,)).fetchone())
                schedule = self._schedule(db.execute("SELECT * FROM schedules WHERE schedule_id=?",
                                                     (occurrence["schedule_id"],)).fetchone())
                self._event(db, schedule, occurrence, f"schedule.occurrence.{state}",
                            {"attempt": attempt, "error_code": code})
            return bool(changed)

    def mark_waiting(self, occurrence_id: str, attempt: int, output: str) -> bool:
        with self._tx() as db:
            changed = db.execute(
                """UPDATE occurrences SET state='waiting',output=?,updated_at=?
                   WHERE occurrence_id=? AND attempt=? AND state='running' AND cancel_requested=0""",
                (output, time.time(), occurrence_id, attempt),
            ).rowcount
            if changed:
                occurrence = self._occurrence(db.execute("SELECT * FROM occurrences WHERE occurrence_id=?",
                                                         (occurrence_id,)).fetchone())
                schedule = self._schedule(db.execute("SELECT * FROM schedules WHERE schedule_id=?",
                                                     (occurrence["schedule_id"],)).fetchone())
                self._event(db, schedule, occurrence, "schedule.occurrence.waiting", {"attempt": attempt})
            return bool(changed)

    def complete_waiting(self, occurrence_id: str, attempt: int, *, succeeded: bool,
                         output: str = "", error: str = "") -> bool:
        if not succeeded and not error:
            raise ValueError("failed waiting completion requires an error")
        state = "succeeded" if succeeded else "failed"
        with self._tx() as db:
            changed = db.execute(
                f"""UPDATE occurrences SET state=?,output=?,error_code=?,error_message=?,finished_at=?,updated_at=?
                    WHERE occurrence_id=? AND attempt=? AND state='waiting' AND cancel_requested=0""",
                (state, output, None if succeeded else "JOB_FAILED", error, time.time(), time.time(), occurrence_id, attempt),
            ).rowcount
            if changed:
                occurrence = self._occurrence(db.execute("SELECT * FROM occurrences WHERE occurrence_id=?",
                                                         (occurrence_id,)).fetchone())
                schedule = self._schedule(db.execute("SELECT * FROM schedules WHERE schedule_id=?",
                                                     (occurrence["schedule_id"],)).fetchone())
                self._event(db, schedule, occurrence, f"schedule.occurrence.{state}",
                            {"attempt": attempt, "from": "waiting"})
            return bool(changed)

    def request_cancel(self, occurrence_id: str, reason: str = "requested") -> dict[str, Any]:
        now = time.time()
        with self._tx() as db:
            occurrence = self._occurrence(db.execute("SELECT * FROM occurrences WHERE occurrence_id=?",
                                                     (occurrence_id,)).fetchone())
            if occurrence is None:
                raise SchedulerError("OCCURRENCE_NOT_FOUND", occurrence_id)
            if occurrence["state"] in TERMINAL_STATES:
                raise SchedulerError("OCCURRENCE_NOT_CANCELLABLE", f"occurrence is {occurrence['state']}")
            schedule = self._schedule(db.execute("SELECT * FROM schedules WHERE schedule_id=?",
                                                 (occurrence["schedule_id"],)).fetchone())
            if occurrence["state"] == "interrupted":
                db.execute("""UPDATE occurrences SET state='cancelled',error_code='CANCELLED',error_message=?,finished_at=?,updated_at=?
                              WHERE occurrence_id=? AND state='interrupted'""", (reason, now, now, occurrence_id))
                self._event(db, schedule, occurrence, "schedule.occurrence.cancelled", {"reason": reason})
            elif occurrence["state"] == "running":
                db.execute("UPDATE occurrences SET cancel_requested=1,updated_at=? WHERE occurrence_id=? AND state='running'",
                           (now, occurrence_id))
                self._event(db, schedule, occurrence, "schedule.occurrence.cancel_requested", {"reason": reason})
            else:
                db.execute("""UPDATE occurrences SET state='cancelled',cancel_requested=1,error_code='CANCELLED',error_message=?,
                              finished_at=?,updated_at=? WHERE occurrence_id=? AND state IN ('queued','waiting')""",
                           (reason, now, now, occurrence_id))
                self._event(db, schedule, occurrence, "schedule.occurrence.cancelled", {"reason": reason})
        return self.get_occurrence(occurrence_id)

    def retry(self, occurrence_id: str) -> dict[str, Any]:
        with self._tx() as db:
            occurrence = self._occurrence(db.execute("SELECT * FROM occurrences WHERE occurrence_id=?",
                                                     (occurrence_id,)).fetchone())
            if occurrence is None:
                raise SchedulerError("OCCURRENCE_NOT_FOUND", occurrence_id)
            if occurrence["state"] not in {"failed", "cancelled", "interrupted"}:
                raise SchedulerError("OCCURRENCE_NOT_RETRYABLE", f"cannot retry {occurrence['state']}")
            changed = db.execute(
                """UPDATE occurrences SET state='queued',attempt=attempt+1,cancel_requested=0,output='',error_code=NULL,
                   error_message=NULL,finished_at=NULL,updated_at=? WHERE occurrence_id=? AND attempt=?
                   AND state IN ('failed','cancelled','interrupted')""",
                (time.time(), occurrence_id, occurrence["attempt"]),
            ).rowcount
            if not changed:
                raise SchedulerError("STALE_OCCURRENCE_ATTEMPT", "retry raced with another state change")
            schedule = self._schedule(db.execute("SELECT * FROM schedules WHERE schedule_id=?",
                                                 (occurrence["schedule_id"],)).fetchone())
            refreshed = self._occurrence(db.execute("SELECT * FROM occurrences WHERE occurrence_id=?",
                                                    (occurrence_id,)).fetchone())
            self._event(db, schedule, refreshed, "schedule.occurrence.queued",
                        {"retry_attempt": occurrence["attempt"] + 1})
        return self.get_occurrence(occurrence_id)

    def mark_interrupted(self, occurrence_id: str, attempt: int | None = None) -> bool:
        now = time.time()
        with self._tx() as db:
            changed = db.execute(
                """UPDATE occurrences SET state='interrupted',error_code='INTERRUPTED',error_message='process restart',
                   finished_at=?,updated_at=? WHERE occurrence_id=? AND state='running' AND (? IS NULL OR attempt=?)""",
                (now, now, occurrence_id, attempt, attempt),
            ).rowcount
            if changed:
                occurrence = self._occurrence(db.execute("SELECT * FROM occurrences WHERE occurrence_id=?",
                                                         (occurrence_id,)).fetchone())
                schedule = self._schedule(db.execute("SELECT * FROM schedules WHERE schedule_id=?",
                                                     (occurrence["schedule_id"],)).fetchone())
                self._event(db, schedule, occurrence, "schedule.occurrence.interrupted", {"reason": "process restart"})
            return bool(changed)

    def recover_running(self) -> list[str]:
        with self._lock:
            ids = [row[0] for row in self._db.execute("SELECT occurrence_id FROM occurrences WHERE state='running'")]
        return [occurrence_id for occurrence_id in ids if self.mark_interrupted(occurrence_id)]

    def cancel_missed_queued_side_effects(self) -> list[str]:
        """G0: a side-effecting occurrence left queued by the previous boot is a missed run.

        It is cancelled on recovery instead of dispatching after restart; read-only
        queued occurrences stay (they backfill at most once).
        """
        cancelled: list[str] = []
        now = time.time()
        with self._tx() as db:
            rows = db.execute("SELECT * FROM occurrences WHERE state='queued' ORDER BY scheduled_for").fetchall()
            for row in rows:
                schedule = self._schedule(db.execute("SELECT * FROM schedules WHERE schedule_id=?",
                                                     (row["schedule_id"],)).fetchone())
                if schedule is None or schedule["spec"].read_only:
                    continue
                changed = db.execute(
                    """UPDATE occurrences SET state='cancelled',error_code='MISSED_SIDE_EFFECT',
                       error_message='queued side-effecting occurrence missed across restart; no automatic backfill',
                       finished_at=?,updated_at=? WHERE occurrence_id=? AND state='queued'""",
                    (now, now, row["occurrence_id"]),
                ).rowcount
                if changed:
                    occurrence = self._occurrence(db.execute("SELECT * FROM occurrences WHERE occurrence_id=?",
                                                             (row["occurrence_id"],)).fetchone())
                    self._event(db, schedule, occurrence, "schedule.occurrence.cancelled",
                                {"reason": "MISSED_SIDE_EFFECT", "phase": "recovery"})
                    cancelled.append(row["occurrence_id"])
        return cancelled

    def health(self) -> dict[str, Any]:
        with self._lock:
            self._db.execute("SELECT 1").fetchone()
            schedules = self._db.execute("SELECT COUNT(*) FROM schedules").fetchone()[0]
            counts = {row[0]: row[1] for row in self._db.execute("SELECT state,COUNT(*) FROM occurrences GROUP BY state")}
            pending = self._db.execute("SELECT COUNT(*) FROM scheduler_events WHERE published_at IS NULL").fetchone()[0]
        return {"ok": True, "schema_version": SCHEMA_VERSION, "schedules": schedules, "occurrences": counts,
                "outbox_pending": pending}