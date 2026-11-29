"""Cross-language probe for internal/schedulerstore (occurrence/event pure logic).

Run from the repo root:  python internal/schedulerstore/testdata/probe_schedulerstore.py

Executes the REAL owner code in services/scheduler/repository.py + models.py with
only I/O replaced IN-MEMORY (no source file is modified):
  - SchedulerRepository runs on a throwaway ":memory:" SQLite db (nothing on disk).
  - repository.time is frozen to 1767323045.123 (2026-01-02T03:04:05.123Z) via
    module-attribute substitution; repository.new_id is replaced by a deterministic
    counter (reset per scenario) so uuid-bearing outputs are reproducible.
  - Occurrence rows for the transition matrix are inserted directly (controlled
    state/attempt/cancel_requested/started_at/finished_at/request_id), then the
    REAL methods (claim_queued/succeed/fail/mark_cancelled/mark_waiting/
    complete_waiting/request_cancel/retry/mark_interrupted/enqueue_due/trigger/
    cancel_missed_queued_side_effects/list_events/mark_events_published/
    list_occurrences) produce the pinned outputs.
  - models.JobOutcome validation is exercised directly.

Each case prints one JSON line {"case", "out"}; the literal outputs are hardcoded
as alignment pins in internal/schedulerstore/schedulerstore_test.go. Infinity
appears as JSON Infinity (Python json default) and maps to math.Inf pins.
"""
from __future__ import annotations

import json
import platform
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import services.scheduler.repository as repo_mod  # noqa: E402
from services.scheduler.models import (  # noqa: E402
    JobOutcome, OccurrenceState, ScheduleSpec, SchedulerError, TERMINAL_STATES, iso_time,
)
from services.scheduler.repository import SchedulerRepository  # noqa: E402

FROZEN = 1767323045.123  # 2026-01-02T03:04:05.123Z
BASE = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()  # 1767225600.0

repo_mod.time = types.SimpleNamespace(time=lambda: FROZEN)


class Ids:
    def __init__(self):
        self.n = 0

    def reset(self):
        self.n = 0

    def __call__(self, prefix):
        self.n += 1
        return f"{prefix}_{self.n:04d}"


ids = Ids()
repo_mod.new_id = ids


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def row_dict(row):
    if row is None:
        return None
    value = dict(row)
    value["cancel_requested"] = bool(value["cancel_requested"])
    value["scheduled_at"] = iso_time(value["scheduled_for"])
    return value


def get_row(repo, oid):
    return row_dict(repo._db.execute("SELECT * FROM occurrences WHERE occurrence_id=?", (oid,)).fetchone())


def fresh_repo(**kwargs):
    ids.reset()
    return SchedulerRepository(":memory:", **kwargs)


def mk_schedule(repo, kind="interval", interval=60, read_only=False, name="n",
                workspace_id=None, principal_id=None, next_run=None):
    spec = ScheduleSpec(name=name, handler="h", kind=kind, timezone_name="UTC",
                        interval_seconds=interval if kind == "interval" else None,
                        once_at=iso_time(BASE) if kind == "once" else None,
                        cron="* * * * *" if kind == "cron" else None,
                        read_only=read_only, workspace_id=workspace_id, principal_id=principal_id)
    sch = repo.create_schedule(spec, now=BASE)
    if next_run is not None:
        repo._db.execute("UPDATE schedules SET next_run_at=? WHERE schedule_id=?",
                         (next_run, sch["schedule_id"]))
        sch = repo.get_schedule(sch["schedule_id"])
    return sch


def mk_occ(repo, schedule_id, oid, state, scheduled_for=BASE, attempt=1, cancel=0,
           output="", error_code=None, error_message=None, started=None, finished=None,
           request_id="req_fixed"):
    repo._db.execute(
        """INSERT INTO occurrences(occurrence_id,schedule_id,scheduled_for,state,attempt,cancel_requested,
           output,error_code,error_message,created_at,started_at,finished_at,updated_at,request_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (oid, schedule_id, scheduled_for, state, attempt, cancel, output, error_code, error_message,
         BASE, started, finished, BASE, request_id))
    return oid


def spec_of(sch):
    return sch["spec"]


def job_outcome_cases():
    out = {}
    for state in ["succeeded", "failed", "waiting", "queued", "running", "cancelled", "interrupted", ""]:
        for error in ["", "boom"]:
            try:
                JobOutcome(state, error=error)
                out[f"{state}|{error}"] = {"ok": True}
            except ValueError as exc:
                out[f"{state}|{error}"] = {"ok": False, "err": str(exc)}
    return out


def transition_matrix():
    repo = fresh_repo()
    sch = mk_schedule(repo)
    sid = sch["schedule_id"]
    out = {}
    slot = [0]
    methods = ["succeed", "succeed_stale", "fail", "mark_cancelled", "mark_waiting",
               "complete_ok", "complete_fail", "complete_noerr", "interrupt_any",
               "interrupt_match", "interrupt_mismatch", "request_cancel", "retry"]
    for state in [s.value for s in OccurrenceState]:
        for cancel in (0, 1):
            for meth in methods:
                oid = f"occ_{state}_{cancel}_{meth}"
                started = BASE + 1 if state != "queued" else None
                finished = BASE + 2 if state in ("succeeded", "failed", "cancelled", "interrupted") else None
                slot[0] += 1  # UNIQUE(schedule_id, scheduled_for): one slot per row
                mk_occ(repo, sid, oid, state, scheduled_for=BASE + slot[0], cancel=cancel,
                       started=started, finished=finished)
                n_before = len(repo.list_events(limit=10000))
                try:
                    if meth == "succeed":
                        r = repo.succeed(oid, 1, "out")
                    elif meth == "succeed_stale":
                        r = repo.succeed(oid, 2, "out")
                    elif meth == "fail":
                        r = repo.fail(oid, 1, "JOB_FAILED", "boom")
                    elif meth == "mark_cancelled":
                        r = repo.mark_cancelled(oid, 1)
                    elif meth == "mark_waiting":
                        r = repo.mark_waiting(oid, 1, "partial")
                    elif meth == "complete_ok":
                        r = repo.complete_waiting(oid, 1, succeeded=True, output="done")
                    elif meth == "complete_fail":
                        r = repo.complete_waiting(oid, 1, succeeded=False, error="late boom")
                    elif meth == "complete_noerr":
                        r = repo.complete_waiting(oid, 1, succeeded=False)
                    elif meth == "interrupt_any":
                        r = repo.mark_interrupted(oid)
                    elif meth == "interrupt_match":
                        r = repo.mark_interrupted(oid, 1)
                    elif meth == "interrupt_mismatch":
                        r = repo.mark_interrupted(oid, 2)
                    elif meth == "request_cancel":
                        r = repo.request_cancel(oid, "stop now")
                    else:
                        r = repo.retry(oid)
                    res = {"changed": r} if isinstance(r, bool) else {"ok": True}
                except SchedulerError as exc:
                    res = {"ok": False, "code": exc.code, "message": str(exc)}
                except ValueError as exc:
                    res = {"ok": False, "value_error": str(exc)}
                res["row"] = get_row(repo, oid)
                res["events"] = repo.list_events(limit=10000)[n_before:]
                out[f"{state}|{cancel}|{meth}"] = res
    return out


def claim_cases():
    out = {}
    repo = fresh_repo()
    sch = mk_schedule(repo)
    sid = sch["schedule_id"]
    sch2 = mk_schedule(repo)  # UNIQUE(schedule_id, scheduled_for): ties need two schedules
    mk_occ(repo, sid, "occ_b", "queued", scheduled_for=BASE + 10)
    mk_occ(repo, sch2["schedule_id"], "occ_z", "queued", scheduled_for=BASE + 5)
    mk_occ(repo, sid, "occ_a", "queued", scheduled_for=BASE + 5)
    mk_occ(repo, sid, "occ_m", "queued", scheduled_for=BASE + 20, cancel=1)
    mk_occ(repo, sid, "occ_run", "running", scheduled_for=BASE + 1, started=BASE)
    mk_occ(repo, sid, "occ_keep", "queued", scheduled_for=BASE + 30, started=BASE + 7)
    for limit in (0, 2, 100):
        claimed = repo.claim_queued(limit)
        out[f"limit{limit}"] = {
            "claimed": [c["occurrence_id"] for c in claimed],
            "rows": {c["occurrence_id"]: get_row(repo, c["occurrence_id"]) for c in claimed},
            "events": repo.list_events(limit=10000),
        }
    # negative LIMIT: SQLite semantics (service clamps to max(0, ...) in production)
    for limit in (-1, -2):
        repo2 = fresh_repo()
        sch2 = mk_schedule(repo2)
        mk_occ(repo2, sch2["schedule_id"], "occ_x", "queued", scheduled_for=BASE + 1)
        mk_occ(repo2, sch2["schedule_id"], "occ_y", "queued", scheduled_for=BASE + 2)
        try:
            claimed = repo2.claim_queued(limit)
            out[f"limit{limit}"] = {"claimed": [c["occurrence_id"] for c in claimed]}
        except Exception as exc:
            out[f"limit{limit}"] = {"err": f"{type(exc).__name__}: {exc}"}
    # retry keeps started_at: fail -> retry -> claim must COALESCE to the ORIGINAL start
    repo3 = fresh_repo()
    sch3 = mk_schedule(repo3)
    oid = mk_occ(repo3, sch3["schedule_id"], "occ_flow", "running", started=BASE + 1)
    repo3.fail(oid, 1, "JOB_FAILED", "boom")
    retried = repo3.retry(oid)
    claimed = repo3.claim_queued(10)
    out["retry_claim_started_at"] = {
        "retry_row": get_row(repo3, oid),
        "retry_attempt": retried["attempt"],
        "claimed_started_at": claimed[0]["started_at"],
        "claimed_attempt": claimed[0]["attempt"],
        "claimed_finished_at": claimed[0]["finished_at"],
    }
    return out


def enqueue_cases():
    out = {}
    now = BASE + 180  # interval 60, next_run BASE -> count 4, latest BASE+180, future BASE+240

    def scenario(key, read_only, recovery, existing_state=None, kind="interval",
                 next_run=BASE, at=now, enabled=True):
        repo = fresh_repo()
        sch = mk_schedule(repo, kind=kind, read_only=read_only, next_run=next_run)
        sid = sch["schedule_id"]
        if not enabled:
            repo.set_enabled(sid, False)
        if existing_state is not None:
            latest = next_run if kind == "once" else BASE + 180
            mk_occ(repo, sid, "occ_existing", existing_state, scheduled_for=latest,
                   started=BASE + 1 if existing_state != "queued" else None)
        n_before = len(repo.list_events(limit=10000))
        try:
            res = repo.enqueue_due(sid, now=at, recovery=recovery)
            if res is None:
                entry = {"planned": False}
            else:
                entry = {"planned": True, "occurrence": res["occurrence"],
                         "due_count": res["due_count"], "coalesced": res["coalesced"],
                         "automatic_backfill": res["automatic_backfill"]}
            entry["events"] = repo.list_events(limit=10000)[n_before:]
        except SchedulerError as exc:
            entry = {"ok": False, "code": exc.code, "message": str(exc)}
        entry["next_run_at"] = repo.get_schedule(sid)["next_run_at"]
        out[key] = entry

    scenario("poll_side_effect", False, False)
    scenario("recover_side_effect", False, True)
    scenario("recover_read_only", True, True)
    scenario("poll_read_only", True, False)
    scenario("once_due", False, False, kind="once")
    scenario("nothing_due", False, False, next_run=BASE + 100, at=BASE)
    scenario("disabled", False, False, enabled=False)
    for existing_state in ("queued", "running", "succeeded", "cancelled"):
        for recovery in (False, True):
            for read_only in (False, True):
                scenario(f"existing_{existing_state}_r{int(recovery)}_ro{int(read_only)}",
                         read_only, recovery, existing_state=existing_state)
    # cron missed range > 10000 -> MISSED_RANGE_TOO_LARGE (real due_plan)
    repo = fresh_repo()
    sch = mk_schedule(repo, kind="cron", next_run=BASE)
    try:
        repo.enqueue_due(sch["schedule_id"], now=BASE + 10001 * 60, recovery=False)
        out["cron_too_large"] = {"raised": False}
    except SchedulerError as exc:
        out["cron_too_large"] = {"raised": True, "code": exc.code, "message": str(exc)}
    return out


def trigger_cases():
    repo = fresh_repo()
    sch = mk_schedule(repo)
    sid = sch["schedule_id"]
    first = repo.trigger(sid, now=BASE + 50)
    n_after_first = len(repo.list_events(limit=10000))
    second = repo.trigger(sid, now=BASE + 50)
    out = {
        "first": first,
        "first_events": repo.list_events(limit=10000),
        "second_same_row": second["occurrence_id"] == first["occurrence_id"],
        "second_new_events": len(repo.list_events(limit=10000)) - n_after_first,
    }
    repo.set_enabled(sid, False)
    third = repo.trigger(sid, now=BASE + 60)
    out["disabled_still_triggers"] = third["state"]
    return out


def cancel_missed_cases():
    repo = fresh_repo()
    ro = mk_schedule(repo, read_only=True)
    side = mk_schedule(repo, read_only=False)
    side2 = mk_schedule(repo, read_only=False)
    mk_occ(repo, ro["schedule_id"], "occ_ro", "queued", scheduled_for=BASE + 1)
    mk_occ(repo, side["schedule_id"], "occ_side", "queued", scheduled_for=BASE + 2)
    mk_occ(repo, side2["schedule_id"], "occ_side2", "queued", scheduled_for=BASE + 3)
    mk_occ(repo, side["schedule_id"], "occ_running", "running", scheduled_for=BASE + 4, started=BASE)
    # orphan: schedule removed (FK enforcement lifted probe-side only)
    mk_occ(repo, side2["schedule_id"], "occ_orphan", "queued", scheduled_for=BASE + 5)
    repo._db.execute("PRAGMA foreign_keys=OFF")
    repo._db.execute("DELETE FROM schedules WHERE schedule_id=?", (side2["schedule_id"],))
    repo._db.execute("PRAGMA foreign_keys=ON")
    cancelled = repo.cancel_missed_queued_side_effects()
    return {
        "cancelled": cancelled,
        "rows": {oid: get_row(repo, oid) for oid in ("occ_ro", "occ_side", "occ_side2", "occ_running", "occ_orphan")},
        "events": repo.list_events(limit=10000),
    }


def outbox_cases():
    repo = fresh_repo()
    s1 = mk_schedule(repo, name="alpha")
    s2 = mk_schedule(repo, name="beta")
    o1 = mk_occ(repo, s1["schedule_id"], "occ_o1", "running", started=BASE)
    repo.succeed(o1, 1, "ok")           # event: occurrence.succeeded (occ_o1)
    repo.set_enabled(s2["schedule_id"], False)  # event: schedule.updated (s2, no occurrence)
    o2 = mk_occ(repo, s1["schedule_id"], "occ_o2", "queued", scheduled_for=BASE + 1)
    repo.claim_queued(10)               # event: occurrence.started (occ_o2)
    all_events = repo.list_events(limit=10000)
    out = {
        "rowid_order": [(e["type"], e["event_id"]) for e in all_events],
        "by_schedule_s1": [e["event_id"] for e in repo.list_events(schedule_id=s1["schedule_id"])],
        "by_occurrence_o1": [e["event_id"] for e in repo.list_events(occurrence_id="occ_o1")],
        "empty_filters_mean_all": len(repo.list_events(schedule_id="", occurrence_id="")),
    }
    for limit in (0, -1, 10001):
        try:
            repo.list_events(limit=limit)
            out[f"limit{limit}"] = {"raised": False}
        except ValueError as exc:
            out[f"limit{limit}"] = {"raised": True, "err": str(exc)}
    out["limit1"] = [e["event_id"] for e in repo.list_events(limit=1)]
    out["limit10000_count"] = len(repo.list_events(limit=10000))
    # mark-published: idempotent, duplicates/unknown mark nothing, one shared now
    evids = [e["event_id"] for e in all_events]
    out["mark_empty"] = repo.mark_events_published([])
    out["mark_first"] = repo.mark_events_published([evids[0], evids[0], "evt_unknown"])
    out["mark_again"] = repo.mark_events_published([evids[0]])
    out["mark_rest"] = repo.mark_events_published(evids[1:])
    rows = repo._db.execute("SELECT event_id,published_at FROM scheduler_events ORDER BY rowid").fetchall()
    out["published_at"] = {r["event_id"]: r["published_at"] for r in rows}
    out["unpublished_after"] = repo.list_events(unpublished_only=True)
    # envelope JSON bytes: unicode name + escapes (ensure_ascii=True pin)
    repo2 = fresh_repo()
    weird = '提醒 "quoted" \\ back\nline\ttab\b\f\r☕𝄞'
    sch = mk_schedule(repo2, name=weird)
    raw = repo2._db.execute("SELECT envelope_json FROM scheduler_events ORDER BY rowid").fetchall()
    out["created_envelope_json"] = [r["envelope_json"] for r in raw]
    oid = mk_occ(repo2, sch["schedule_id"], "occ_uni", "running", started=BASE)
    repo2.request_cancel(oid, '取消 "x" \\ \n ☕')
    raw = repo2._db.execute("SELECT envelope_json FROM scheduler_events ORDER BY rowid").fetchall()
    out["cancel_envelope_json"] = raw[-1]["envelope_json"]
    # lazy request_id generation on a v1 row (NULL request_id), then reuse
    repo3 = fresh_repo()
    sch3 = mk_schedule(repo3)
    oid3 = mk_occ(repo3, sch3["schedule_id"], "occ_v1", "running", started=BASE, request_id=None)
    repo3.request_cancel(oid3, "r1")
    repo3.mark_cancelled(oid3, 1)
    out["lazy_request_id"] = {
        "row_request_id": get_row(repo3, oid3)["request_id"],
        "envelopes": repo3.list_events(limit=10000),
    }
    # workspace/principal binding: spec value or configured or LOCAL_DEV
    repo4 = fresh_repo(workspace_id="ws_custom", principal_id="svc_custom")
    mk_schedule(repo4, name="bound")
    mk_schedule(repo4, name="spec_bound", workspace_id="ws_spec", principal_id="svc_spec")
    out["binding_custom"] = [
        {k: e[k] for k in ("workspace_id", "principal_id")} for e in repo4.list_events(limit=10000)
    ]
    repo5 = fresh_repo()
    mk_schedule(repo5, name="default")
    out["binding_default"] = [
        {k: e[k] for k in ("workspace_id", "principal_id")} for e in repo5.list_events(limit=10000)
    ]
    return out


def list_occurrences_cases():
    repo = fresh_repo()
    s1 = mk_schedule(repo)
    s2 = mk_schedule(repo)
    mk_occ(repo, s1["schedule_id"], "occ_a", "queued", scheduled_for=BASE + 5)
    mk_occ(repo, s2["schedule_id"], "occ_b", "running", scheduled_for=BASE + 5, started=BASE)
    mk_occ(repo, s2["schedule_id"], "occ_c", "queued", scheduled_for=BASE + 10)
    mk_occ(repo, s1["schedule_id"], "occ_d", "succeeded", scheduled_for=BASE + 1,
           started=BASE, finished=BASE + 1)
    out = {
        "order": [o["occurrence_id"] for o in repo.list_occurrences(limit=200)],
        "by_schedule": [o["occurrence_id"] for o in repo.list_occurrences(schedule_id=s1["schedule_id"])],
        "by_state": [o["occurrence_id"] for o in repo.list_occurrences(state="queued")],
        "limit1": [o["occurrence_id"] for o in repo.list_occurrences(limit=1)],
    }
    for limit in (0, 1001):
        try:
            repo.list_occurrences(limit=limit)
            out[f"limit{limit}"] = {"raised": False}
        except ValueError as exc:
            out[f"limit{limit}"] = {"raised": True, "err": str(exc)}
    for state in ("bogus", "RUNNING", ""):
        try:
            rows = repo.list_occurrences(state=state)
            out[f"state[{state}]"] = {"raised": False, "count": len(rows)}
        except ValueError as exc:
            out[f"state[{state}]"] = {"raised": True, "err": str(exc)}
    return out


def escape_pins():
    # json.dumps ensure_ascii=True escaping edges beyond the happy path
    out = {}
    for s in ["\x7f", "\u2028\u2029", "\x00\x01\x1f", "𝄞", "\b\f", "a\"b\\c", "'"]:
        out[s] = json.dumps({"reason": s}, separators=(",", ":"))
    return out


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform})
    emit("base", {"BASE": BASE, "FROZEN": FROZEN, "frozen_iso": iso_time(FROZEN),
                  "terminal_states": sorted(TERMINAL_STATES),
                  "states": [s.value for s in OccurrenceState]})
    emit("job_outcome", job_outcome_cases())
    emit("transitions", transition_matrix())
    emit("claim", claim_cases())
    emit("enqueue", enqueue_cases())
    emit("trigger", trigger_cases())
    emit("cancel_missed", cancel_missed_cases())
    emit("outbox", outbox_cases())
    emit("list_occurrences", list_occurrences_cases())
    emit("escape_pins", escape_pins())


if __name__ == "__main__":
    main()
