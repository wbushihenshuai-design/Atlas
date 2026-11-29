"""Own SQLite repository for employee cards, child runs, reviews and outbox events."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from services.employees.models import (
    ACTIVE_STATES,
    APPROVAL_STRICTNESS,
    Budget,
    BudgetExceeded,
    ChildSpec,
    EmployeeCard,
    EmployeeError,
    GroupPolicy,
    PermissionDenied,
    RootSpec,
    RunStatus,
    TERMINAL_STATES,
    iso_time,
    new_id,
    parse_datetime,
)

SCHEMA_VERSION = 2
MIGRATION_SPEC_V1 = {
    "migration_id": "20261121000000_init_employees",
    "service": "employees",
    "schema_name": "employees",
    "from_version": 0,
    "to_version": 1,
    "phase": "expand",
    "requires_downtime": False,
    "destructive": False,
    "prechecks": ["verify schema_version=0 and a tested restore point", "verify free disk and lock wait"],
    "steps": ["create employee cards, runs, reviews and run outbox", "verify run and event uniqueness constraints"],
    "rollback": {"strategy": "drop_expansion", "verified_by": "rollback rehearsal on an empty employees schema"},
    "owner": "employees-service-owner",
}
# Wave 1 additive proposal (spec §5.4 card fields / soft removal / outbox relay markers).
# Submitted to the main agent via services/employees/README.md; migrations/ untouched.
MIGRATION_SPEC = {
    "migration_id": "20261122000000_employees_card_fields_outbox",
    "service": "employees",
    "schema_name": "employees",
    "from_version": 1,
    "to_version": 2,
    "phase": "expand",
    "requires_downtime": False,
    "destructive": False,
    "prechecks": ["verify schema_version=1 and a tested restore point", "verify free disk and lock wait"],
    "steps": [
        "ALTER employee_cards ADD kind/avatar/parallel/commands_enabled/check_enabled/custom/removed_at/mcp_json (nullable or defaulted)",
        "ALTER run_events ADD published_at (nullable relay marker)",
        "verify old rows readable and roster excludes removed_at IS NOT NULL",
    ],
    "rollback": {"strategy": "drop_expansion", "verified_by": "v1 code ignores the added columns; rehearsal on a copy"},
    "owner": "employees-service-owner",
}
MIGRATION_SPECS = [MIGRATION_SPEC_V1, MIGRATION_SPEC]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS employee_cards (
    employee_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    skills_json TEXT NOT NULL,
    model_ref TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('active','paused','disabled')),
    current_run_id TEXT,
    experience_summary TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    kind TEXT NOT NULL DEFAULT 'work',
    avatar TEXT,
    parallel INTEGER,
    commands_enabled INTEGER NOT NULL DEFAULT 0,
    check_enabled INTEGER NOT NULL DEFAULT 0,
    custom INTEGER NOT NULL DEFAULT 1,
    removed_at REAL,
    mcp_json TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    root_id TEXT NOT NULL,
    parent_run_id TEXT REFERENCES runs(run_id),
    retry_of TEXT REFERENCES runs(run_id),
    employee_id TEXT REFERENCES employee_cards(employee_id),
    workspace_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    scopes_json TEXT NOT NULL,
    model_ref TEXT NOT NULL,
    approval_policy TEXT NOT NULL,
    requires_review INTEGER NOT NULL DEFAULT 0,
    depth INTEGER NOT NULL,
    policy_json TEXT NOT NULL,
    budget_json TEXT NOT NULL,
    initial_messages_json TEXT NOT NULL,
    messages_json TEXT NOT NULL,
    allowed_tools_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','running','waiting_approval','succeeded','failed','cancelled','interrupted')),
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    attempt INTEGER NOT NULL,
    pending_tool_json TEXT,
    output TEXT NOT NULL DEFAULT '',
    reasoning TEXT NOT NULL DEFAULT '',
    error_code TEXT,
    error_message TEXT,
    steps INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    tool_calls INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS runs_parent_idx ON runs(parent_run_id);
CREATE INDEX IF NOT EXISTS runs_root_state_idx ON runs(root_id, state);
CREATE TABLE IF NOT EXISTS reviews (
    review_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    attempt INTEGER NOT NULL,
    approved INTEGER NOT NULL,
    reviewer TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS run_events (
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    event_id TEXT UNIQUE NOT NULL,
    envelope_json TEXT NOT NULL,
    published_at REAL,
    PRIMARY KEY(run_id, seq)
);
"""
# Additive v1 -> v2 upgrade (expand phase; old code keeps working on the new columns).
_UPGRADE_V1 = (
    "ALTER TABLE employee_cards ADD COLUMN kind TEXT NOT NULL DEFAULT 'work'",
    "ALTER TABLE employee_cards ADD COLUMN avatar TEXT",
    "ALTER TABLE employee_cards ADD COLUMN parallel INTEGER",
    "ALTER TABLE employee_cards ADD COLUMN commands_enabled INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE employee_cards ADD COLUMN check_enabled INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE employee_cards ADD COLUMN custom INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE employee_cards ADD COLUMN removed_at REAL",
    "ALTER TABLE employee_cards ADD COLUMN mcp_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE run_events ADD COLUMN published_at REAL",
)
# contracts/events.md dev baseline: replay window published by /health.
REPLAY_WINDOW_SECONDS = 3600
REPLAY_CAPACITY = 10_000
_UNSET = object()


class EmployeeRepository:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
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
                raise RuntimeError(f"employees schema version {row[0]} != {SCHEMA_VERSION}")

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
    def _run_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        value = dict(row)
        for source, target in (
            ("scopes_json", "scopes"), ("policy_json", "policy"), ("budget_json", "budget"),
            ("initial_messages_json", "initial_messages"), ("messages_json", "messages"),
            ("allowed_tools_json", "allowed_tools"), ("pending_tool_json", "pending_tool"),
        ):
            value[target] = json.loads(value.pop(source)) if value[source] is not None else None
        value["requires_review"] = bool(value["requires_review"])
        value["cancel_requested"] = bool(value["cancel_requested"])
        return value

    def get_run(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        value = self._run_dict(row)
        if value is None:
            raise EmployeeError("RUN_NOT_FOUND", f"unknown run_id: {run_id}")
        return value

    def list_runs(self, root_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM runs WHERE root_id=? ORDER BY depth, created_at, run_id", (root_id,)
            ).fetchall()
        return [self._run_dict(row) for row in rows]

    def create_root(self, spec: RootSpec) -> dict[str, Any]:
        if spec.budget.max_cost_microusd is not None:
            raise BudgetExceeded("cost budget requires a priced model deployment policy")
        run_id = new_id("run")
        now = time.time()
        budget = spec.budget.effective(now=now)
        with self._tx() as db:
            db.execute(
                """INSERT INTO runs(run_id,root_id,parent_run_id,employee_id,workspace_id,principal_id,request_id,
                   scopes_json,model_ref,approval_policy,requires_review,depth,policy_json,budget_json,
                   initial_messages_json,messages_json,allowed_tools_json,state,attempt,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, run_id, None, None, spec.workspace_id, spec.principal_id, spec.request_id,
                 json.dumps(sorted(spec.scopes)), "", "default", 0, 0,
                 json.dumps({"max_depth": spec.policy.max_depth, "max_concurrency": spec.policy.max_concurrency}),
                 json.dumps(budget.to_dict()), "[]", "[]", "[]", RunStatus.QUEUED.value, 1, now, now),
            )
            self._event(db, run_id, "run.queued", {"depth": 0})
        return self.get_run(run_id)

    def create_employee(self, card: EmployeeCard) -> dict[str, Any]:
        if card.status not in {"active", "paused", "disabled"}:
            raise ValueError("invalid employee status")
        now = time.time()
        with self._tx() as db:
            db.execute(
                """INSERT INTO employee_cards(employee_id,name,role,skills_json,model_ref,status,current_run_id,
                   experience_summary,created_at,updated_at,kind,avatar,parallel,commands_enabled,check_enabled,
                   custom,removed_at,mcp_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (card.employee_id, card.name, card.role, json.dumps(list(card.skills)), card.model_ref,
                 card.status, None, card.experience_summary, now, now, card.kind, card.avatar, card.parallel,
                 int(card.commands_enabled), int(card.check_enabled), int(card.custom), None,
                 json.dumps(list(card.mcp))),
            )
        return self.get_employee(card.employee_id)

    def _employee_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        value = dict(row)
        value["skills"] = json.loads(value.pop("skills_json"))
        value["mcp"] = json.loads(value.pop("mcp_json"))
        value["commands_enabled"] = bool(value["commands_enabled"])
        value["check_enabled"] = bool(value["check_enabled"])
        value["custom"] = bool(value["custom"])
        return value

    def get_employee(self, employee_id: str, *, include_removed: bool = False) -> dict[str, Any]:
        with self._lock:
            row = self._db.execute("SELECT * FROM employee_cards WHERE employee_id=?", (employee_id,)).fetchone()
        if row is None:
            raise EmployeeError("EMPLOYEE_NOT_FOUND", f"unknown employee_id: {employee_id}")
        value = self._employee_dict(row)
        # spec §5.4 R5: a removed employee never reappears at its old place.
        if value["removed_at"] is not None and not include_removed:
            raise EmployeeError("EMPLOYEE_NOT_FOUND", f"unknown employee_id: {employee_id}")
        return value

    def list_employees(self, *, include_removed: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            if include_removed:
                ids = [r[0] for r in self._db.execute("SELECT employee_id FROM employee_cards ORDER BY employee_id")]
            else:
                ids = [r[0] for r in self._db.execute(
                    "SELECT employee_id FROM employee_cards WHERE removed_at IS NULL ORDER BY employee_id")]
        return [self.get_employee(employee_id, include_removed=include_removed) for employee_id in ids]

    def update_card_fields(self, employee_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        """spec §5.4 R4: only the card API writes avatar/parallel/commands/check; absent keys stay untouched."""
        from services.employees.cards import normalize_card_patch

        current = self.get_employee(employee_id)
        normalized = normalize_card_patch(current["kind"], patch)
        if not normalized:
            return current
        assignments = ", ".join(f"{column}=?" for column in normalized)
        params = list(normalized.values())
        with self._tx() as db:
            changed = db.execute(
                f"UPDATE employee_cards SET {assignments},updated_at=? WHERE employee_id=? AND removed_at IS NULL",
                (*params, time.time(), employee_id),
            ).rowcount
            if not changed:
                raise EmployeeError("EMPLOYEE_NOT_FOUND", employee_id)
        return self.get_employee(employee_id)

    def remove_employee(self, employee_id: str) -> dict[str, Any]:
        """spec §5.4 R5: only custom employees can be removed; soft-delete in the roster."""
        card = self.get_employee(employee_id)
        if not card["custom"]:
            raise EmployeeError("EMPLOYEE_NOT_REMOVABLE", "only custom employees can be removed")
        now = time.time()
        with self._tx() as db:
            changed = db.execute(
                "UPDATE employee_cards SET removed_at=?,current_run_id=NULL,updated_at=? WHERE employee_id=? AND removed_at IS NULL",
                (now, now, employee_id),
            ).rowcount
            if not changed:
                raise EmployeeError("EMPLOYEE_NOT_FOUND", employee_id)
        return self.get_employee(employee_id, include_removed=True)

    def seed_fixed_roster(self, default_model_ref: str = "") -> list[dict[str, Any]]:
        """Idempotently register the five fixed employees (spec §5.4 B3)."""
        from services.employees.cards import FIXED_EMPLOYEES

        created = []
        for definition in FIXED_EMPLOYEES:
            try:
                self.get_employee(definition["employee_id"], include_removed=True)
            except EmployeeError:
                created.append(self.create_employee(EmployeeCard(
                    employee_id=definition["employee_id"], name=definition["name"], role=definition["role"],
                    skills=(), model_ref=default_model_ref, kind=definition["kind"], custom=False,
                )))
        return created

    def set_employee_status(self, employee_id: str, status: str) -> dict[str, Any]:
        if status not in {"active", "paused", "disabled"}:
            raise ValueError("invalid employee status")
        with self._tx() as db:
            if not db.execute("UPDATE employee_cards SET status=?,updated_at=? WHERE employee_id=? AND removed_at IS NULL",
                              (status, time.time(), employee_id)).rowcount:
                raise EmployeeError("EMPLOYEE_NOT_FOUND", employee_id)
        return self.get_employee(employee_id)

    def _set_employee_current(self, db: sqlite3.Connection, employee_id: str | None, run_id: str | None) -> None:
        if employee_id:
            db.execute("UPDATE employee_cards SET current_run_id=?,updated_at=? WHERE employee_id=?",
                       (run_id, time.time(), employee_id))

    def create_child(self, parent_run_id: str, spec: ChildSpec, *, retry_of: str | None = None) -> dict[str, Any]:
        if spec.budget.max_cost_microusd is not None:
            raise BudgetExceeded("cost budget requires a priced model deployment policy")
        child_id = new_id("run")
        now = time.time()
        with self._tx() as db:
            parent = self._run_dict(db.execute("SELECT * FROM runs WHERE run_id=?", (parent_run_id,)).fetchone())
            if parent is None:
                raise EmployeeError("RUN_NOT_FOUND", parent_run_id)
            if parent["state"] not in ACTIVE_STATES or parent["cancel_requested"]:
                raise EmployeeError("PARENT_NOT_ACTIVE", "a terminal or cancelling parent cannot create children")
            employee = db.execute("SELECT * FROM employee_cards WHERE employee_id=?", (spec.employee_id,)).fetchone()
            if employee is None or employee["removed_at"] is not None:
                raise EmployeeError("EMPLOYEE_NOT_FOUND", spec.employee_id)
            if employee["status"] != "active":
                raise EmployeeError("EMPLOYEE_NOT_ACTIVE", f"employee is {employee['status']}")
            root = self._run_dict(db.execute("SELECT * FROM runs WHERE run_id=?", (parent["root_id"],)).fetchone())
            depth = parent["depth"] + 1
            if depth > root["policy"]["max_depth"]:
                raise BudgetExceeded(f"maximum child depth {root['policy']['max_depth']} exceeded")
            workspace = spec.workspace_id or parent["workspace_id"]
            if workspace != parent["workspace_id"]:
                raise PermissionDenied("child workspace must equal parent workspace")
            scopes = sorted(set(spec.scopes).intersection(parent["scopes"]))
            tools = sorted(set(spec.allowed_tools).intersection(parent["allowed_tools"] or spec.allowed_tools))
            if parent["depth"] > 0:
                tools = sorted(set(tools).intersection(parent["allowed_tools"]))
            strictness = APPROVAL_STRICTNESS[spec.approval_policy]
            parent_strictness = APPROVAL_STRICTNESS[parent["approval_policy"]]
            if strictness < parent_strictness:
                raise PermissionDenied("child approval policy cannot be looser than parent")
            budget = spec.budget.effective(
                now=now, parent_deadline_ts=parse_datetime(parent["budget"]["deadline_at"]).timestamp()
            )
            self._check_reservation(db, parent, spec.budget)
            initial = json.dumps(spec.messages, separators=(",", ":"))
            db.execute(
                """INSERT INTO runs(run_id,root_id,parent_run_id,retry_of,employee_id,workspace_id,principal_id,request_id,
                   scopes_json,model_ref,approval_policy,requires_review,depth,policy_json,budget_json,
                   initial_messages_json,messages_json,allowed_tools_json,state,attempt,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (child_id, parent["root_id"], parent_run_id, retry_of, spec.employee_id, workspace,
                 parent["principal_id"], parent["request_id"], json.dumps(scopes), employee["model_ref"],
                 spec.approval_policy, int(spec.requires_review), depth, json.dumps(root["policy"]),
                 json.dumps(budget.to_dict()), initial, initial, json.dumps(tools),
                 RunStatus.QUEUED.value, 1, now, now),
            )
            self._event(db, child_id, "run.queued", {"depth": depth, "retry_of": retry_of})
        return self.get_run(child_id)

    @staticmethod
    def _check_reservation(db: sqlite3.Connection, parent: dict[str, Any], requested: Budget) -> None:
        rows = db.execute("SELECT budget_json FROM runs WHERE parent_run_id=? AND state IN ('queued','running','waiting_approval')",
                          (parent["run_id"],)).fetchall()
        reserved = [json.loads(row[0]) for row in rows]
        fields = (("max_steps", "steps"), ("max_tool_calls", "tool_calls"),
                  ("max_input_tokens", "input_tokens"), ("max_output_tokens", "output_tokens"))
        for name, usage_name in fields:
            parent_limit = parent["budget"][name]
            if parent_limit is None:
                continue
            requested_limit = getattr(requested, name)
            if requested_limit is None:
                raise BudgetExceeded(f"child {name} must be finite under a finite parent budget")
            used = parent[usage_name] + sum(item[name] or 0 for item in reserved)
            if used + requested_limit > parent_limit:
                raise BudgetExceeded(f"parent {name} has {max(0, parent_limit - used)} left, requested {requested_limit}")

    def mark_root_running(self, root_id: str) -> bool:
        now = time.time()
        with self._tx() as db:
            row = db.execute("SELECT state FROM runs WHERE run_id=?", (root_id,)).fetchone()
            if row is None:
                raise EmployeeError("RUN_NOT_FOUND", root_id)
            changed = db.execute(
                """UPDATE runs SET state='running',started_at=COALESCE(started_at,?),finished_at=NULL,updated_at=?
                   WHERE run_id=? AND parent_run_id IS NULL AND state IN ('queued','waiting_approval') AND cancel_requested=0""",
                (now, now, root_id),
            ).rowcount
            if changed:
                self._event(db, root_id, "run.started", {})
            return bool(changed)

    def mark_running(self, run_id: str, attempt: int) -> bool:
        now = time.time()
        with self._tx() as db:
            changed = db.execute(
                """UPDATE runs SET state='running',started_at=COALESCE(started_at,?),finished_at=NULL,updated_at=?
                   WHERE run_id=? AND attempt=? AND state='queued' AND cancel_requested=0""",
                (now, now, run_id, attempt),
            ).rowcount
            if changed:
                employee_id = db.execute("SELECT employee_id FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
                self._set_employee_current(db, employee_id, run_id)
                self._event(db, run_id, "run.started", {"attempt": attempt})
            return bool(changed)

    def checkpoint(self, run_id: str, attempt: int, messages: list[dict[str, Any]],
                   pending_tool: Any = _UNSET) -> None:
        with self._tx() as db:
            pending_sql = "" if pending_tool is _UNSET else ",pending_tool_json=?"
            params: list[Any] = [json.dumps(messages, separators=(",", ":")), time.time()]
            if pending_tool is not _UNSET:
                params.append(None if pending_tool is None else json.dumps(pending_tool, separators=(",", ":")))
            params.extend((run_id, attempt))
            changed = db.execute(
                f"UPDATE runs SET messages_json=?,updated_at=?{pending_sql} WHERE run_id=? AND attempt=? AND state='running'",
                params,
            ).rowcount
            if not changed:
                raise EmployeeError("STALE_RUN_ATTEMPT", "checkpoint rejected for stale or non-running attempt")

    def consume_usage(self, run_id: str, *, steps: int = 0, tool_calls: int = 0,
                      input_tokens: int = 0, output_tokens: int = 0) -> None:
        delta = {"steps": steps, "tool_calls": tool_calls, "input_tokens": input_tokens, "output_tokens": output_tokens}
        delta = {key: value for key, value in delta.items() if value}
        if not delta:
            return
        if any(value < 0 for value in delta.values()):
            raise ValueError("usage deltas must be non-negative")
        with self._tx() as db:
            current_id: str | None = run_id
            while current_id:
                row = self._run_dict(db.execute("SELECT * FROM runs WHERE run_id=?", (current_id,)).fetchone())
                if row is None:
                    raise EmployeeError("RUN_NOT_FOUND", current_id)
                limits = {"steps": "max_steps", "tool_calls": "max_tool_calls",
                          "input_tokens": "max_input_tokens", "output_tokens": "max_output_tokens"}
                for usage_name, amount in delta.items():
                    limit = row["budget"][limits[usage_name]]
                    if limit is not None and row[usage_name] + amount > limit:
                        raise BudgetExceeded(f"{run_id} or ancestor {current_id} exceeded {limits[usage_name]}")
                assignments = ",".join(f"{name}={name}+?" for name in delta)
                db.execute(f"UPDATE runs SET {assignments},updated_at=? WHERE run_id=?",
                           (*delta.values(), time.time(), current_id))
                current_id = row["parent_run_id"]

    def append_event(self, run_id: str, event_type: str, payload: dict[str, Any]) -> None:
        with self._tx() as db:
            self._event(db, run_id, event_type, payload)

    def _event(self, db: sqlite3.Connection, run_id: str, event_type: str, payload: dict[str, Any]) -> None:
        run = db.execute("SELECT parent_run_id,workspace_id,principal_id,request_id FROM runs WHERE run_id=?",
                         (run_id,)).fetchone()
        if run is None:
            raise EmployeeError("RUN_NOT_FOUND", run_id)
        seq = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM run_events WHERE run_id=?", (run_id,)).fetchone()[0]
        event = {
            "event_id": new_id("evt"), "request_id": run["request_id"], "workspace_id": run["workspace_id"],
            "principal_id": run["principal_id"], "run_id": run_id, "parent_run_id": run["parent_run_id"],
            "seq": seq, "type": event_type, "schema_version": 1, "occurred_at": iso_time(time.time()),
            "producer": "employees", "persistence": "durable", "payload": payload,
        }
        db.execute("INSERT INTO run_events(run_id,seq,event_id,envelope_json) VALUES (?,?,?,?)",
                   (run_id, seq, event["event_id"], json.dumps(event, separators=(",", ":"))))

    def events(self, run_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT envelope_json FROM run_events WHERE run_id=? AND seq>? ORDER BY seq",
                                    (run_id, after_seq)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def pending_events(self, limit: int = 1000) -> list[dict[str, Any]]:
        """Outbox relay fetch: unpublished durable events, at-least-once (contracts/events.md)."""
        if limit < 1:
            raise ValueError("limit must be positive")
        with self._lock:
            rows = self._db.execute(
                "SELECT envelope_json FROM run_events WHERE published_at IS NULL ORDER BY rowid LIMIT ?", (limit,)
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def mark_events_published(self, event_ids: list[str]) -> int:
        """Relay marks after publishing; consumers dedupe by (consumer_name, event_id)."""
        if not event_ids:
            return 0
        now = time.time()
        marked = 0
        with self._tx() as db:
            for event_id in event_ids:
                marked += db.execute("UPDATE run_events SET published_at=? WHERE event_id=? AND published_at IS NULL",
                                     (now, event_id)).rowcount
        return marked

    def prune_events(self, run_id: str, *, keep_seconds: int = REPLAY_WINDOW_SECONDS,
                     keep_count: int = REPLAY_CAPACITY) -> int:
        """Evict oldest events beyond either replay limit; run rows/RunResult are kept independently."""
        cutoff = time.time() - keep_seconds
        # occurred_at is ISO-rounded to the nearest microsecond and can sit a hair ahead
        # of a later wall-clock reading; tolerate that when comparing ages.
        tolerance = 1e-6
        with self._tx() as db:
            rows = db.execute("SELECT seq, envelope_json FROM run_events WHERE run_id=? ORDER BY seq", (run_id,)).fetchall()
            keep_from = max(1, len(rows) - keep_count + 1)
            removed = 0
            for index, row in enumerate(rows, start=1):
                envelope = json.loads(row[1])
                too_old = parse_datetime(envelope["occurred_at"]).timestamp() <= cutoff + tolerance
                if index < keep_from or too_old:
                    removed += db.execute("DELETE FROM run_events WHERE run_id=? AND seq=?", (run_id, row[0])).rowcount
            return removed

    def succeed(self, run_id: str, attempt: int, output: str, reasoning: str = "") -> bool:
        return self._finish(run_id, attempt, "succeeded", output, reasoning, None, None)

    def fail(self, run_id: str, attempt: int, code: str, message: str, output: str = "") -> bool:
        return self._finish(run_id, attempt, "failed", output, "", code, message)

    def mark_cancelled(self, run_id: str, attempt: int, output: str = "") -> bool:
        return self._finish(run_id, attempt, "cancelled", output, "", "CANCELLED", "cancellation requested")

    def _finish(self, run_id: str, attempt: int, state: str, output: str, reasoning: str,
                code: str | None, message: str | None) -> bool:
        now = time.time()
        with self._tx() as db:
            previous = db.execute("SELECT employee_id,state FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if previous is None:
                return False
            guard = "AND cancel_requested=0" if state in {"succeeded", "failed"} else ""
            changed = db.execute(
                f"""UPDATE runs SET state=?,output=?,reasoning=?,error_code=?,error_message=?,finished_at=?,updated_at=?
                    WHERE run_id=? AND attempt=? AND state='running' {guard}""",
                (state, output, reasoning, code, message, now, now, run_id, attempt),
            ).rowcount
            if not changed:
                return False
            self._set_employee_current(db, previous["employee_id"], None)
            self._event(db, run_id, f"run.{state}", {"attempt": attempt, "error_code": code})
            if state == "succeeded" and previous["employee_id"]:
                summary = output.strip().replace("\n", " ")[:500]
                if summary:
                    db.execute("UPDATE employee_cards SET experience_summary=?,updated_at=? WHERE employee_id=?",
                               (f"Latest successful run {run_id}: {summary}", now, previous["employee_id"]))
            return True

    def mark_waiting(self, run_id: str, attempt: int, output: str, reasoning: str = "") -> bool:
        with self._tx() as db:
            changed = db.execute(
                """UPDATE runs SET state='waiting_approval',output=?,reasoning=?,updated_at=?
                   WHERE run_id=? AND attempt=? AND state='running' AND cancel_requested=0""",
                (output, reasoning, time.time(), run_id, attempt),
            ).rowcount
            if changed:
                self._set_employee_current(db, db.execute("SELECT employee_id FROM runs WHERE run_id=?", (run_id,)).fetchone()[0], None)
                self._event(db, run_id, "run.waiting_approval", {"attempt": attempt})
            return bool(changed)

    def review(self, run_id: str, approved: bool, reviewer: str, note: str = "") -> dict[str, Any]:
        now = time.time()
        with self._tx() as db:
            run = self._run_dict(db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone())
            if run is None or run["state"] != RunStatus.WAITING_APPROVAL.value:
                raise EmployeeError("REVIEW_NOT_PENDING", "only a waiting run can be reviewed")
            state = "succeeded" if approved else "cancelled"
            code = None if approved else "REVIEW_REJECTED"
            db.execute(
                """UPDATE runs SET state=?,error_code=?,error_message=?,finished_at=?,updated_at=?
                   WHERE run_id=? AND attempt=? AND state='waiting_approval'""",
                (state, code, note, now, now, run_id, run["attempt"]),
            )
            db.execute("INSERT INTO reviews(review_id,run_id,attempt,approved,reviewer,note,created_at) VALUES (?,?,?,?,?,?,?)",
                       (new_id("rev"), run_id, run["attempt"], int(approved), reviewer, note, now))
            self._event(db, run_id, f"run.{state}", {"reviewer": reviewer, "error_code": code})
        return self.get_run(run_id)

    def request_cancel(self, run_id: str, reason: str = "requested") -> list[str]:
        with self._tx() as db:
            root = db.execute("SELECT state FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if root is None:
                raise EmployeeError("RUN_NOT_FOUND", run_id)
            if root[0] in TERMINAL_STATES and root[0] != "cancelled":
                raise EmployeeError("RUN_NOT_CANCELLABLE", f"run is already {root[0]}")
            ids = [run_id]
            for index in range(len(ids)):
                ids.extend(row[0] for row in db.execute("SELECT run_id FROM runs WHERE parent_run_id=?", (ids[index],)))
            if root[0] == "cancelled":
                return ids
            now = time.time()
            for child_id in ids:
                row = db.execute("SELECT state,employee_id FROM runs WHERE run_id=?", (child_id,)).fetchone()
                if row["state"] in TERMINAL_STATES or row["state"] == "interrupted":
                    continue
                db.execute("UPDATE runs SET cancel_requested=1,updated_at=? WHERE run_id=?", (now, child_id))
                self._event(db, child_id, "run.cancel_requested", {"reason": reason})
                if row["state"] in {"queued", "waiting_approval"}:
                    db.execute("""UPDATE runs SET state='cancelled',error_code='CANCELLED',error_message=?,finished_at=?,updated_at=?
                                  WHERE run_id=? AND state IN ('queued','waiting_approval')""",
                               (reason, now, now, child_id))
                    self._set_employee_current(db, row["employee_id"], None)
                    self._event(db, child_id, "run.cancelled", {"reason": reason})
            return ids

    def mark_interrupted(self, run_id: str, attempt: int | None = None, message: str = "process restart") -> bool:
        now = time.time()
        with self._tx() as db:
            row = db.execute("SELECT employee_id FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                return False
            changed = db.execute(
                """UPDATE runs SET state='interrupted',error_code='INTERRUPTED',error_message=?,finished_at=?,updated_at=?
                   WHERE run_id=? AND state='running' AND (? IS NULL OR attempt=?)""",
                (message, now, now, run_id, attempt, attempt),
            ).rowcount
            if changed:
                self._set_employee_current(db, row["employee_id"], None)
                self._event(db, run_id, "run.interrupted", {"reason": message})
            return bool(changed)

    def recover(self) -> list[str]:
        with self._lock:
            ids = [row[0] for row in self._db.execute("SELECT run_id FROM runs WHERE state='running'")]
        return [run_id for run_id in ids if self.mark_interrupted(run_id)]

    def restart_reminders(self) -> list[dict[str, Any]]:
        """spec §5.4 B15: runs left 'running' by the previous boot surface as restart reminders.

        Reading them does not resume anything (flows are memory-only); retry/cancel clears them.
        """
        with self._lock:
            rows = self._db.execute(
                "SELECT run_id,root_id,employee_id,error_message,finished_at FROM runs "
                "WHERE state='interrupted' ORDER BY finished_at,run_id").fetchall()
        return [dict(row) for row in rows]

    def retry(self, run_id: str) -> dict[str, Any]:
        with self._tx() as db:
            run = self._run_dict(db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone())
            if run is None:
                raise EmployeeError("RUN_NOT_FOUND", run_id)
            if run["state"] not in {"failed", "interrupted"}:
                raise EmployeeError("RUN_NOT_RETRYABLE", f"cannot retry {run['state']}")
            if run["pending_tool"] is not None:
                raise EmployeeError("TOOL_OUTCOME_UNKNOWN", "a dispatched tool needs reconciliation before retry")
            changed = db.execute(
                """UPDATE runs SET state='queued',attempt=attempt+1,cancel_requested=0,output='',reasoning='',
                   error_code=NULL,error_message=NULL,finished_at=NULL,updated_at=?
                   WHERE run_id=? AND attempt=? AND state IN ('failed','interrupted')""",
                (time.time(), run_id, run["attempt"]),
            ).rowcount
            if not changed:
                raise EmployeeError("STALE_RUN_ATTEMPT", "retry raced with another state change")
            self._event(db, run_id, "run.queued", {"retry_attempt": run["attempt"] + 1})
        return self.get_run(run_id)

    def continue_run(self, run_id: str, timeout_seconds: int) -> dict[str, Any]:
        """spec §5.4 B7: continue a finished/timed-out run in place — same id, same workspace, new time budget."""
        if timeout_seconds < 1:
            raise EmployeeError("CONTINUE_TIMEOUT_REQUIRED",
                                "Error: continue 要写 timeout_seconds（正整数秒）：从现在起再给多久；时限没有变。")
        with self._tx() as db:
            run = self._run_dict(db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone())
            if run is None:
                raise EmployeeError("RUN_NOT_FOUND", run_id)
            if run["state"] not in {"succeeded", "failed"}:
                raise EmployeeError("RUN_NOT_CONTINUABLE", f"cannot continue {run['state']}")
            if run["parent_run_id"] is None:
                raise EmployeeError("RUN_NOT_CONTINUABLE", "continue applies to employee branch runs, not the root")
            old = run["budget"]
            remaining_steps = old["max_steps"] - run["steps"]
            remaining_tools = old["max_tool_calls"] - run["tool_calls"]
            if remaining_steps < 1 or remaining_tools < 0:
                raise BudgetExceeded("continued run has no step/tool budget left")
            remaining_input = None if old["max_input_tokens"] is None else old["max_input_tokens"] - run["input_tokens"]
            remaining_output = None if old["max_output_tokens"] is None else old["max_output_tokens"] - run["output_tokens"]
            if any(value is not None and value < 1 for value in (remaining_input, remaining_output)):
                raise BudgetExceeded("continued run has no token budget left")
            now = time.time()
            budget = Budget(
                deadline_at=iso_time(now + timeout_seconds), max_elapsed_ms=max(1000, timeout_seconds * 1000),
                max_steps=remaining_steps, max_tool_calls=remaining_tools,
                max_input_tokens=remaining_input, max_output_tokens=remaining_output,
            )
            changed = db.execute(
                """UPDATE runs SET state='queued',attempt=attempt+1,cancel_requested=0,budget_json=?,
                   error_code=NULL,error_message=NULL,finished_at=NULL,updated_at=?
                   WHERE run_id=? AND attempt=? AND state IN ('succeeded','failed')""",
                (json.dumps(budget.to_dict()), now, run_id, run["attempt"]),
            ).rowcount
            if not changed:
                raise EmployeeError("STALE_RUN_ATTEMPT", "continue raced with another state change")
            self._event(db, run_id, "run.queued", {"continue": True, "attempt": run["attempt"] + 1})
            # The aggregate root may already be terminal; reopen it so the continued branch can run.
            root = db.execute("SELECT state, attempt FROM runs WHERE run_id=?", (run["root_id"],)).fetchone()
            if root["state"] in TERMINAL_STATES:
                db.execute(
                    """UPDATE runs SET state='queued',attempt=attempt+1,cancel_requested=0,error_code=NULL,
                       error_message=NULL,finished_at=NULL,updated_at=? WHERE run_id=? AND state IN ('succeeded','failed','cancelled')""",
                    (now, run["root_id"]),
                )
                self._event(db, run["root_id"], "run.queued", {"continue_root": True, "attempt": root["attempt"] + 1})
        return self.get_run(run_id)

    def set_root_waiting(self, root_id: str) -> None:
        with self._tx() as db:
            changed = db.execute("UPDATE runs SET state='waiting_approval',updated_at=? WHERE run_id=? AND state='running'",
                                 (time.time(), root_id)).rowcount
            if changed:
                self._event(db, root_id, "run.waiting_approval", {"reason": "child review pending"})

    def resume_root(self, root_id: str) -> None:
        with self._tx() as db:
            db.execute("UPDATE runs SET state='queued',finished_at=NULL,updated_at=? WHERE run_id=? AND state='waiting_approval'",
                       (time.time(), root_id))

    def health(self) -> dict[str, Any]:
        with self._lock:
            self._db.execute("SELECT 1").fetchone()
            counts = {row[0]: row[1] for row in self._db.execute("SELECT state,COUNT(*) FROM runs GROUP BY state")}
            employees = self._db.execute(
                "SELECT COUNT(*) FROM employee_cards WHERE removed_at IS NULL").fetchone()[0]
        return {"ok": True, "schema_version": SCHEMA_VERSION, "employees": employees, "runs": counts,
                "replay_window_seconds": REPLAY_WINDOW_SECONDS, "replay_capacity": REPLAY_CAPACITY}
