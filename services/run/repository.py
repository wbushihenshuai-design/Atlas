"""Run-owner SQLite repository: runs, durable event outbox, checkpoints, idempotency.

Ownership (contracts/README.md): the run service owns sessions/messages/runs/
checkpoints/run_events. Sessions and messages reuse the legacy ``store.Store``
code (read-only import of the shared monolith file, exactly like the existing
``services/run/sink_sqlite.py``) on a **run-owned database file** — the legacy
projections (``list_sessions``/``messages``/``stats``) therefore keep their
verbatim compatibility.md shapes without re-implementing them.

Wave 2 baseline: one SQLite file per service (INTEGRATION-WAVE §1). The
PostgreSQL target schema is proposed as a MigrationSpec in README.md; this
repository is the sole writer of its file. All conditional state changes use
single UPDATE … WHERE statements so terminal states are first-writer-wins
(contracts/run-model.md 状态机).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from store import Store

RUN_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  parent_run_id TEXT,
  session_id TEXT NOT NULL,
  workspace_id TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  state TEXT NOT NULL,
  spec_json TEXT NOT NULL,
  attempt INTEGER NOT NULL DEFAULT 1,
  steps INTEGER NOT NULL DEFAULT 0,
  tool_calls INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  reasoning_tokens INTEGER NOT NULL DEFAULT 0,
  cost_microusd INTEGER NOT NULL DEFAULT 0,
  output_content TEXT NOT NULL DEFAULT '',
  output_reasoning TEXT,
  artifacts_json TEXT NOT NULL DEFAULT '[]',
  error_json TEXT,
  recovery_json TEXT NOT NULL,
  checkpoint_seq INTEGER NOT NULL DEFAULT 0,
  last_seq INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  started_at REAL,
  finished_at REAL,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  cancel_reason TEXT,
  reserved_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_runs_parent ON runs(parent_run_id);
CREATE TABLE IF NOT EXISTS run_events (
  event_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  type TEXT NOT NULL,
  envelope_json TEXT NOT NULL,
  occurred_at REAL NOT NULL,
  published_at REAL,
  UNIQUE(run_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_run_events_run ON run_events(run_id, seq);
CREATE TABLE IF NOT EXISTS checkpoints (
  run_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  attempt INTEGER NOT NULL,
  messages_json TEXT NOT NULL,
  pending_tool_json TEXT,
  created_at REAL NOT NULL,
  PRIMARY KEY(run_id, seq)
);
CREATE TABLE IF NOT EXISTS idempotency_records (
  principal_id TEXT NOT NULL,
  method TEXT NOT NULL,
  canonical_route TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('in_flight','complete')),
  response_status INTEGER,
  response_body TEXT,
  operation_id TEXT,
  created_at REAL NOT NULL,
  expires_at REAL NOT NULL,
  PRIMARY KEY(principal_id, method, canonical_route, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idempotency_expires ON idempotency_records(expires_at);
"""

TERMINAL_STATES = ("succeeded", "failed", "cancelled")
ACTIVE_STATES = ("queued", "running", "waiting_approval", "cancelling", "recovering")


class RunRepository:
    def __init__(self, db_path: str | Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.path)
        self._lock = threading.RLock()

    # ------------------------------------------------------------- plumbing
    def _conn(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection

    def init(self) -> None:
        self.store.init()
        with self._lock:
            connection = self._conn()
            try:
                connection.executescript(RUN_SCHEMA)
                connection.execute("PRAGMA user_version = 1")
                connection.commit()
            finally:
                connection.close()

    def health(self) -> dict[str, Any]:
        try:
            with self._lock:
                connection = self._conn()
                try:
                    connection.execute("SELECT 1").fetchone()
                    version = connection.execute("PRAGMA user_version").fetchone()[0]
                finally:
                    connection.close()
        except sqlite3.Error:
            return {"ok": False, "schema_version": 0}
        return {"ok": version == 1, "schema_version": version}

    def close(self) -> None:
        # Store opens/closes per operation; nothing persistent to release.
        return None

    # ----------------------------------------------------------------- runs
    def create_run(self, spec: dict[str, Any], *, state: str = "queued") -> dict[str, Any]:
        now = time.time()
        row = {
            "run_id": spec["run_id"],
            "parent_run_id": spec.get("parent_run_id"),
            "session_id": spec["session_id"],
            "workspace_id": spec["workspace_id"],
            "principal_id": spec["principal"]["principal_id"],
            "state": state,
            "spec_json": json.dumps(spec, ensure_ascii=False),
            "attempt": 1,
            "recovery_json": json.dumps({"resumable": False, "checkpoint_seq": 0, "reason": None}),
            "created_at": now,
        }
        with self._lock:
            connection = self._conn()
            try:
                connection.execute(
                    """INSERT INTO runs(run_id,parent_run_id,session_id,workspace_id,principal_id,state,
                                        spec_json,attempt,recovery_json,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    tuple(row.values()),
                )
                connection.commit()
            finally:
                connection.close()
        return self.get_run(spec["run_id"])  # type: ignore[return-value]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            connection = self._conn()
            try:
                row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            finally:
                connection.close()
        return self._run_dict(row) if row is not None else None

    @staticmethod
    def _run_dict(row: sqlite3.Row) -> dict[str, Any]:
        run = dict(row)
        run["spec"] = json.loads(run.pop("spec_json"))
        run["error"] = json.loads(run["error_json"]) if run["error_json"] else None
        run["recovery"] = json.loads(run.pop("recovery_json"))
        run["reserved"] = json.loads(run.pop("reserved_json"))
        run["artifacts"] = json.loads(run.pop("artifacts_json"))
        run["cancel_requested"] = bool(run["cancel_requested"])
        return run

    def list_runs(self, *, workspace_id: str | None = None, parent_run_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM runs"
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id=?")
            params.append(workspace_id)
        if parent_run_id is not None:
            clauses.append("parent_run_id=?")
            params.append(parent_run_id)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at"
        with self._lock:
            connection = self._conn()
            try:
                rows = connection.execute(query, params).fetchall()
            finally:
                connection.close()
        return [self._run_dict(row) for row in rows]

    def children_of(self, run_id: str) -> list[dict[str, Any]]:
        return self.list_runs(parent_run_id=run_id)

    def set_state(self, run_id: str, target: str, *, expected: tuple[str, ...] | None = None) -> bool:
        """Conditional state update; returns True when this caller won the race."""
        query = "UPDATE runs SET state=? WHERE run_id=?"
        params: list[Any] = [target, run_id]
        if expected is not None:
            placeholders = ",".join("?" for _ in expected)
            query += f" AND state IN ({placeholders})"
            params.extend(expected)
        with self._lock:
            connection = self._conn()
            try:
                changed = connection.execute(query, params).rowcount
                connection.commit()
            finally:
                connection.close()
        return changed == 1

    def mark_started(self, run_id: str) -> bool:
        now = time.time()
        with self._lock:
            connection = self._conn()
            try:
                changed = connection.execute(
                    "UPDATE runs SET state='running', started_at=? WHERE run_id=? AND state IN ('queued','recovering')",
                    (now, run_id),
                ).rowcount
                connection.commit()
            finally:
                connection.close()
        return changed == 1

    def mark_terminal(
        self,
        run_id: str,
        state: str,
        *,
        error: dict[str, Any] | None = None,
        output_content: str | None = None,
        output_reasoning: str | None = None,
        recovery: dict[str, Any] | None = None,
        artifacts: list[dict[str, Any]] | None = None,
    ) -> bool:
        """First-writer-wins terminal update (contracts/run-model.md 状态机)."""
        if state not in TERMINAL_STATES:
            raise ValueError(f"not a terminal state: {state}")
        now = time.time()
        assignments = ["state=?", "finished_at=?", "error_json=?"]
        params: list[Any] = [state, now, json.dumps(error, ensure_ascii=False) if error else None]
        if output_content is not None:
            assignments.append("output_content=?")
            params.append(output_content)
        if output_reasoning is not None:
            assignments.append("output_reasoning=?")
            params.append(output_reasoning)
        if recovery is not None:
            assignments.append("recovery_json=?")
            params.append(json.dumps(recovery, ensure_ascii=False))
        if artifacts is not None:
            assignments.append("artifacts_json=?")
            params.append(json.dumps(artifacts, ensure_ascii=False))
        params.append(run_id)
        placeholders = ",".join("?" for _ in TERMINAL_STATES)
        with self._lock:
            connection = self._conn()
            try:
                changed = connection.execute(
                    f"UPDATE runs SET {', '.join(assignments)} WHERE run_id=? AND state NOT IN ({placeholders})",
                    (*params, *TERMINAL_STATES),
                ).rowcount
                connection.commit()
            finally:
                connection.close()
        return changed == 1

    def add_usage(self, run_id: str, *, steps: int = 0, tool_calls: int = 0, input_tokens: int = 0,
                  output_tokens: int = 0, reasoning_tokens: int = 0, cost_microusd: int = 0) -> None:
        with self._lock:
            connection = self._conn()
            try:
                connection.execute(
                    """UPDATE runs SET steps=steps+?, tool_calls=tool_calls+?, input_tokens=input_tokens+?,
                                       output_tokens=output_tokens+?, reasoning_tokens=reasoning_tokens+?,
                                       cost_microusd=cost_microusd+? WHERE run_id=?""",
                    (steps, tool_calls, input_tokens, output_tokens, reasoning_tokens, cost_microusd, run_id),
                )
                connection.commit()
            finally:
                connection.close()

    def set_recovery(self, run_id: str, recovery: dict[str, Any]) -> None:
        with self._lock:
            connection = self._conn()
            try:
                connection.execute("UPDATE runs SET recovery_json=? WHERE run_id=?",
                                   (json.dumps(recovery, ensure_ascii=False), run_id))
                connection.commit()
            finally:
                connection.close()

    def set_checkpoint_seq(self, run_id: str, seq: int) -> None:
        with self._lock:
            connection = self._conn()
            try:
                connection.execute("UPDATE runs SET checkpoint_seq=? WHERE run_id=?", (seq, run_id))
                connection.commit()
            finally:
                connection.close()

    def set_attempt(self, run_id: str, attempt: int) -> None:
        with self._lock:
            connection = self._conn()
            try:
                connection.execute("UPDATE runs SET attempt=? WHERE run_id=?", (attempt, run_id))
                connection.commit()
            finally:
                connection.close()

    def request_cancel(self, run_id: str, reason: str) -> bool:
        placeholders = ",".join("?" for _ in TERMINAL_STATES)
        with self._lock:
            connection = self._conn()
            try:
                changed = connection.execute(
                    f"UPDATE runs SET cancel_requested=1, cancel_reason=?, state='cancelling' "
                    f"WHERE run_id=? AND cancel_requested=0 AND state NOT IN ({placeholders})",
                    (reason, run_id, *TERMINAL_STATES),
                ).rowcount
                connection.commit()
            finally:
                connection.close()
        return changed == 1

    # ------------------------------------------------------- budget reservation
    def reserve_child_budget(self, parent_run_id: str, child_budget: dict[str, Any]) -> dict[str, Any]:
        """Atomically check the parent's remaining budget and reserve the child's.

        Parallel children reserve up front (contracts/run-model.md 预算); the
        reservation is released and actual usage settled when the child ends.
        Raises ValueError with a BUDGET_EXCEEDED-compatible message on overflow.
        """
        with self._lock:
            connection = self._conn()
            try:
                row = connection.execute("SELECT * FROM runs WHERE run_id=?", (parent_run_id,)).fetchone()
                if row is None:
                    raise ValueError("parent run not found")
                parent = self._run_dict(row)
                if parent["state"] in TERMINAL_STATES or parent["cancel_requested"]:
                    raise ValueError("a terminal or cancelling parent cannot create children")
                budget = parent["spec"]["budget"]
                reserved = parent["reserved"]
                remaining = {
                    "max_steps": budget["max_steps"] - parent["steps"] - reserved.get("max_steps", 0),
                    "max_tool_calls": budget["max_tool_calls"] - parent["tool_calls"] - reserved.get("max_tool_calls", 0),
                }
                for name in ("max_input_tokens", "max_output_tokens"):
                    if budget.get(name) is not None:
                        used = parent["input_tokens"] if name == "max_input_tokens" else parent["output_tokens"]
                        remaining[name] = budget[name] - used - reserved.get(name, 0)
                for name, limit in remaining.items():
                    wanted = child_budget.get(name)
                    if wanted is not None and wanted > limit:
                        raise ValueError(f"child budget exceeds parent remaining {name} ({wanted} > {limit})")
                merged = dict(reserved)
                for name in ("max_steps", "max_tool_calls", "max_input_tokens", "max_output_tokens"):
                    wanted = child_budget.get(name)
                    if wanted is not None:
                        merged[name] = merged.get(name, 0) + wanted
                connection.execute("UPDATE runs SET reserved_json=? WHERE run_id=?",
                                   (json.dumps(merged), parent_run_id))
                connection.commit()
                return merged
            finally:
                connection.close()

    def settle_child_budget(self, parent_run_id: str, child_budget: dict[str, Any], actual: dict[str, int]) -> None:
        """Release the child's reservation; count its actual spend into the parent."""
        with self._lock:
            connection = self._conn()
            try:
                row = connection.execute("SELECT reserved_json FROM runs WHERE run_id=?", (parent_run_id,)).fetchone()
                if row is None:
                    return
                reserved = json.loads(row["reserved_json"])
                for name in ("max_steps", "max_tool_calls", "max_input_tokens", "max_output_tokens"):
                    wanted = child_budget.get(name)
                    if wanted is not None:
                        reserved[name] = max(0, reserved.get(name, 0) - wanted)
                connection.execute(
                    """UPDATE runs SET reserved_json=?, steps=steps+?, tool_calls=tool_calls+?,
                                       input_tokens=input_tokens+?, output_tokens=output_tokens+?,
                                       reasoning_tokens=reasoning_tokens+?, cost_microusd=cost_microusd+?
                       WHERE run_id=?""",
                    (json.dumps(reserved), actual.get("steps", 0), actual.get("tool_calls", 0),
                     actual.get("input_tokens", 0), actual.get("output_tokens", 0),
                     actual.get("reasoning_tokens", 0), actual.get("cost_microusd", 0), parent_run_id),
                )
                connection.commit()
            finally:
                connection.close()

    # --------------------------------------------------------------- events
    def append_event(self, envelope: dict[str, Any]) -> None:
        """Durable outbox write; domain state and event share one transaction."""
        with self._lock:
            connection = self._conn()
            try:
                connection.execute(
                    "INSERT INTO run_events(event_id,run_id,seq,type,envelope_json,occurred_at) VALUES(?,?,?,?,?,?)",
                    (envelope["event_id"], envelope["run_id"], envelope["seq"], envelope["type"],
                     json.dumps(envelope, ensure_ascii=False), time.time()),
                )
                connection.execute("UPDATE runs SET last_seq=? WHERE run_id=?",
                                   (envelope["seq"], envelope["run_id"]))
                connection.commit()
            finally:
                connection.close()

    def events(self, run_id: str, *, after_seq: int = 0, limit: int | None = None) -> list[dict[str, Any]]:
        query = "SELECT envelope_json FROM run_events WHERE run_id=? AND seq>? ORDER BY seq"
        params: list[Any] = [run_id, after_seq]
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        with self._lock:
            connection = self._conn()
            try:
                rows = connection.execute(query, params).fetchall()
            finally:
                connection.close()
        return [json.loads(row["envelope_json"]) for row in rows]

    def event_by_id(self, run_id: str, event_id: str) -> dict[str, Any] | None:
        with self._lock:
            connection = self._conn()
            try:
                row = connection.execute(
                    "SELECT envelope_json FROM run_events WHERE run_id=? AND event_id=?", (run_id, event_id),
                ).fetchone()
            finally:
                connection.close()
        return json.loads(row["envelope_json"]) if row is not None else None

    def latest_seq(self, run_id: str) -> int:
        with self._lock:
            connection = self._conn()
            try:
                row = connection.execute("SELECT MAX(seq) AS seq FROM run_events WHERE run_id=?", (run_id,)).fetchone()
            finally:
                connection.close()
        return int(row["seq"] or 0)

    def prune_events(self, run_id: str, *, window_seconds: int, capacity: int) -> list[dict[str, Any]]:
        """Drop events beyond the replay window/capacity; return the pruned envelopes.

        Oldest first; either limit may trigger eviction (contracts/events.md).
        The terminal RunResult retention is independent of this window.
        """
        cutoff = time.time() - window_seconds
        with self._lock:
            connection = self._conn()
            try:
                rows = connection.execute(
                    "SELECT event_id, seq, occurred_at, envelope_json FROM run_events WHERE run_id=? ORDER BY seq",
                    (run_id,),
                ).fetchall()
                drop_ids: set[str] = set()
                if len(rows) > capacity:
                    drop_ids.update(row["event_id"] for row in rows[: len(rows) - capacity])
                drop_ids.update(row["event_id"] for row in rows if row["occurred_at"] < cutoff)
                dropped = [row for row in rows if row["event_id"] in drop_ids]
                if dropped:
                    connection.executemany(
                        "DELETE FROM run_events WHERE event_id=?", [(row["event_id"],) for row in dropped],
                    )
                    connection.commit()
                return [json.loads(row["envelope_json"]) for row in dropped]
            finally:
                connection.close()

    def pending_events(self, limit: int = 1000) -> list[dict[str, Any]]:
        """Outbox relay surface (Wave #4): the NATS relay is infra-owned."""
        with self._lock:
            connection = self._conn()
            try:
                rows = connection.execute(
                    "SELECT envelope_json FROM run_events WHERE published_at IS NULL ORDER BY occurred_at LIMIT ?",
                    (limit,),
                ).fetchall()
            finally:
                connection.close()
        return [json.loads(row["envelope_json"]) for row in rows]

    def mark_events_published(self, event_ids: list[str]) -> int:
        if not event_ids:
            return 0
        now = time.time()
        placeholders = ",".join("?" for _ in event_ids)
        with self._lock:
            connection = self._conn()
            try:
                changed = connection.execute(
                    f"UPDATE run_events SET published_at=? WHERE event_id IN ({placeholders}) AND published_at IS NULL",
                    (now, *event_ids),
                ).rowcount
                connection.commit()
            finally:
                connection.close()
        return changed

    # ----------------------------------------------------------- checkpoints
    def save_checkpoint(self, run_id: str, seq: int, attempt: int, messages: list[dict[str, Any]],
                        pending_tool: dict[str, Any] | None = None) -> None:
        with self._lock:
            connection = self._conn()
            try:
                connection.execute(
                    "INSERT OR REPLACE INTO checkpoints(run_id,seq,attempt,messages_json,pending_tool_json,created_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (run_id, seq, attempt, json.dumps(messages, ensure_ascii=False),
                     json.dumps(pending_tool, ensure_ascii=False) if pending_tool else None, time.time()),
                )
                connection.execute("UPDATE runs SET checkpoint_seq=? WHERE run_id=?", (seq, run_id))
                connection.commit()
            finally:
                connection.close()

    def latest_checkpoint(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            connection = self._conn()
            try:
                row = connection.execute(
                    "SELECT * FROM checkpoints WHERE run_id=? ORDER BY seq DESC LIMIT 1", (run_id,),
                ).fetchone()
            finally:
                connection.close()
        if row is None:
            return None
        return {
            "run_id": row["run_id"], "seq": row["seq"], "attempt": row["attempt"],
            "messages": json.loads(row["messages_json"]),
            "pending_tool": json.loads(row["pending_tool_json"]) if row["pending_tool_json"] else None,
        }

    # ----------------------------------------------------------- idempotency
    def idempotency_begin(self, scope: tuple[str, str, str, str], fingerprint: str, *,
                          operation_id: str | None = None, ttl_sec: int = 86_400) -> tuple[str, dict[str, Any] | None]:
        """("new"|"replay"|"in_flight"|"reused", record) — contracts/README.md."""
        now = time.time()
        with self._lock:
            connection = self._conn()
            try:
                connection.execute("DELETE FROM idempotency_records WHERE expires_at<=?", (now,))
                row = connection.execute(
                    "SELECT * FROM idempotency_records WHERE principal_id=? AND method=? AND canonical_route=? "
                    "AND idempotency_key=?", scope,
                ).fetchone()
                if row is None:
                    connection.execute(
                        "INSERT INTO idempotency_records(principal_id,method,canonical_route,idempotency_key,"
                        "fingerprint,state,operation_id,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        (*scope, fingerprint, "in_flight", operation_id, now, now + ttl_sec),
                    )
                    connection.commit()
                    return "new", None
                record = dict(row)
                if record["fingerprint"] != fingerprint:
                    return "reused", record
                if record["state"] == "in_flight":
                    return "in_flight", record
                return "replay", record
            finally:
                connection.close()

    def idempotency_complete(self, scope: tuple[str, str, str, str], status_code: int, body: Any) -> None:
        with self._lock:
            connection = self._conn()
            try:
                connection.execute(
                    "UPDATE idempotency_records SET state='complete', response_status=?, response_body=? "
                    "WHERE principal_id=? AND method=? AND canonical_route=? AND idempotency_key=?",
                    (status_code, json.dumps(body, ensure_ascii=False), *scope),
                )
                connection.commit()
            finally:
                connection.close()

    def idempotency_abort(self, scope: tuple[str, str, str, str]) -> None:
        with self._lock:
            connection = self._conn()
            try:
                connection.execute(
                    "DELETE FROM idempotency_records WHERE principal_id=? AND method=? AND canonical_route=? "
                    "AND idempotency_key=? AND state='in_flight'", scope,
                )
                connection.commit()
            finally:
                connection.close()

    # ------------------------------------------------------ startup recovery
    def recover_interrupted(self) -> list[str]:
        """After a restart, in-flight runs become failed+resumable (interrupted).

        The contract state enum has no ``interrupted``; recovery.resumable=true
        with reason marks them for POST recover (contracts/run-model.md 恢复).
        """
        placeholders = ",".join("?" for _ in TERMINAL_STATES)
        error = json.dumps({
            "code": "INTERNAL", "message": "run interrupted by service restart",
            "retryable": False, "request_id": "req_00000000-0000-7000-8000-000000000000",
        })
        with self._lock:
            connection = self._conn()
            try:
                rows = connection.execute(
                    f"SELECT run_id, checkpoint_seq FROM runs WHERE state NOT IN ({placeholders})", TERMINAL_STATES,
                ).fetchall()
                for row in rows:
                    connection.execute(
                        "UPDATE runs SET state='failed', finished_at=?, error_json=?, "
                        "recovery_json=json_set(recovery_json,'$.resumable',1,'$.reason','interrupted_by_restart') "
                        "WHERE run_id=?",
                        (time.time(), error, row["run_id"]),
                    )
                connection.commit()
            finally:
                connection.close()
        return [row["run_id"] for row in rows]

    # ------------------------------------------------- legacy projections (Store)
    def stats(self) -> dict[str, int]:
        counts = self.store.stats()
        return {"sessions": counts["sessions"], "messages": counts["messages"]}

    def run_counts(self) -> dict[str, int]:
        with self._lock:
            connection = self._conn()
            try:
                rows = connection.execute("SELECT state, COUNT(*) AS n FROM runs GROUP BY state").fetchall()
            finally:
                connection.close()
        return {row["state"]: row["n"] for row in rows}
