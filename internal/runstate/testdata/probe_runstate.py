"""Cross-language probe for internal/runstate (Go port of the run state machine).

Run from the repo root:  python internal/runstate/testdata/probe_runstate.py

Executes the REAL owner code with only I/O replaced IN-MEMORY (no source file is
modified):
  - services/run/registry.py RunRegistry.create/transition/cancel/mark_cancelled
    and RunRecord.terminal, with registry.time frozen to 1767323045.123
    (2026-01-02T03:04:05.123Z) via module-attribute substitution.
  - services/run/repository.py RunRepository.request_cancel/mark_terminal/
    mark_started/set_state against a throwaway SQLite db created under this
    testdata directory (auto-cleaned; nothing outside internal/ is touched).
  - services/run/service.py RunService.cancel driven directly with a fake
    repository (SimpleNamespace) so the terminal guard / response are the real
    method's output.
  - services/run/errors.py conflict()/RunError and repository.TERMINAL_STATES
    used to pin the remaining service guard envelopes (parent-create, recover
    terminal/registry/state-change). Those guard CONDITIONS are replicated
    verbatim from service.py (read-only); the error objects are real Python.

Each case prints one JSON line {"case", "out"}; the literal outputs are hardcoded
as alignment pins in internal/runstate/runstate_test.go.
"""
from __future__ import annotations

import asyncio
import json
import platform
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TESTDATA = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import services.run.registry as reg_mod  # noqa: E402
from services.run.registry import RunRegistry, RunRecord, RunState, _TRANSITIONS  # noqa: E402
from services.run.repository import RunRepository, TERMINAL_STATES  # noqa: E402
from services.run.errors import RunError, conflict  # noqa: E402
from services.run.service import RunService  # noqa: E402

FROZEN = 1767323045.123  # 2026-01-02T03:04:05.123Z
reg_mod.time = types.SimpleNamespace(time=lambda: FROZEN)


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def err_dict(exc: RunError):
    return {"status": exc.status_code, "retryable": exc.retryable, "error": exc.to_dict("req_probe")}


def minimal_spec(run_id):
    return {
        "run_id": run_id, "session_id": "s_probe", "workspace_id": "ws_probe",
        "principal": {"principal_id": "p_probe"}, "messages": [],
        "budget": {"max_steps": 1}, "model": {},
    }


def registry_transition_matrix():
    reg = RunRegistry()

    async def run():
        rec = await reg.create(run_id="r")
        out = {}
        for frm in RunState:
            for to in RunState:
                rec.state = frm
                rec.updated_at = FROZEN
                before = rec.updated_at
                try:
                    await reg.transition("r", to)
                    out[f"{frm.value}->{to.value}"] = {
                        "ok": True, "noop": frm == to, "state": rec.state.value,
                        "updated_changed": rec.updated_at != before, "updated_at": rec.updated_at,
                    }
                except ValueError as exc:
                    out[f"{frm.value}->{to.value}"] = {"ok": False, "err": str(exc)}
                except KeyError as exc:
                    out[f"{frm.value}->{to.value}"] = {"ok": False, "keyerr": str(exc)}
        return out

    return asyncio.run(run())


def registry_cancel_cases():
    out = {}
    for s in RunState:
        reg = RunRegistry()

        async def run(s=s):
            rec = await reg.create(run_id="r")
            rec.state = s
            try:
                await reg.cancel("r")
                first = {"cancellation": rec.cancellation.is_set(), "state": rec.state.value}
                # idempotent second call must not change anything
                prev_state, prev_updated = rec.state, rec.updated_at
                await reg.cancel("r")
                second = {"state": rec.state.value, "unchanged": rec.state == prev_state and rec.updated_at == prev_updated}
                return {"raised": False, "first": first, "second": second}
            except ValueError as exc:
                return {"raised": True, "err": str(exc), "cancellation": rec.cancellation.is_set(), "state": rec.state.value}

        out[s.value] = asyncio.run(run())
    return out


def repository_cases():
    out = {}
    with tempfile.TemporaryDirectory(dir=str(TESTDATA), prefix=".probe-db-") as tmp:
        repo = RunRepository(Path(tmp) / "runs.db")
        repo.init()
        states = ["queued", "running", "waiting_approval", "cancelling", "recovering",
                  "succeeded", "failed", "cancelled"]
        for i, s in enumerate(states):
            rid = f"run_{i}"
            repo.create_run(minimal_spec(rid), state=s)
            won = repo.request_cancel(rid, "probe")
            row = repo.get_run(rid)
            out[f"request_cancel[{s}]"] = {"won": won, "state": row["state"], "cancel_requested": row["cancel_requested"]}
            # second request_cancel must lose (cancel_requested already 1)
            won2 = repo.request_cancel(rid, "probe2")
            out[f"request_cancel_again[{s}]"] = {"won": won2, "state": repo.get_run(rid)["state"]}
        for i, s in enumerate(states):
            rid = f"mt_{i}"
            repo.create_run(minimal_spec(rid), state=s)
            won = repo.mark_terminal(rid, "succeeded")
            out[f"mark_terminal[{s}]"] = {"won": won, "state": repo.get_run(rid)["state"]}
        # invalid terminal target
        repo.create_run(minimal_spec("mt_bad"), state="running")
        try:
            repo.mark_terminal("mt_bad", "running")
            out["mark_terminal_invalid"] = {"raised": False}
        except ValueError as exc:
            out["mark_terminal_invalid"] = {"raised": True, "err": str(exc)}
        for i, s in enumerate(states):
            rid = f"ms_{i}"
            repo.create_run(minimal_spec(rid), state=s)
            won = repo.mark_started(rid)
            out[f"mark_started[{s}]"] = {"won": won, "state": repo.get_run(rid)["state"]}
        for i, s in enumerate(states):
            rid = f"ss_{i}"
            repo.create_run(minimal_spec(rid), state=s)
            won = repo.set_state(rid, "recovering", expected=("queued", "failed"))
            out[f"set_state_recovering[{s}]"] = {"won": won, "state": repo.get_run(rid)["state"]}
        repo.close()
    return out


def service_cancel_cases():
    out = {}
    states = ["queued", "running", "waiting_approval", "cancelling", "recovering",
              "succeeded", "failed", "cancelled"]
    for s in states:
        row = {"run_id": "run_x", "workspace_id": "ws_probe", "state": s,
               "parent_run_id": None, "cancel_requested": False}
        fake = types.SimpleNamespace(repository=types.SimpleNamespace(
            get_run=lambda rid, row=row: dict(row),
            request_cancel=lambda rid, reason: False,
        ))
        ctx = types.SimpleNamespace(workspace_id="ws_probe", principal_id="p_probe", request_id="req_probe")
        try:
            res = asyncio.run(RunService.cancel(fake, "run_x", ctx))
            out[s] = {"raised": False, "out": res}
        except RunError as exc:
            out[s] = {"raised": True, **err_dict(exc)}
    return out


def guard_envelopes():
    # Real error objects constructed exactly as service.py does; conditions
    # evaluated against the real TERMINAL_STATES.
    out = {}
    out["parent_terminal"] = err_dict(conflict("a terminal or cancelling parent cannot create children"))
    out["recover_terminal"] = err_dict(conflict("run is terminal; create a new RunSpec referencing this result"))
    out["recover_tool_unknown"] = err_dict(RunError(
        422, "TOOL_OUTCOME_UNKNOWN", "tool outcome is unknown; a reconciler must confirm before recovery"))
    out["recover_registry"] = err_dict(conflict("in-process terminal registry record; recovery requires a fresh process"))
    out["recover_state_change"] = err_dict(conflict("run state changed concurrently; re-read the snapshot"))
    # condition pins against real TERMINAL_STATES
    out["terminal_members"] = {s: (s in TERMINAL_STATES) for s in
                               ["queued", "running", "waiting_approval", "cancelling", "recovering",
                                "succeeded", "failed", "cancelled", "interrupted"]}
    out["parent_guard"] = {s: (s in TERMINAL_STATES) for s in ["queued", "running", "succeeded", "failed", "cancelled"]}
    # resumable_interrupted condition: state=='failed' and recovery.get('resumable')
    for rec in [{"resumable": True}, {"resumable": 1}, {"resumable": False}, {"resumable": 0}, {}, {"resumable": None}]:
        key = json.dumps(rec, sort_keys=True)
        out[f"resumable[{key}]"] = {
            "failed": ("failed" == "failed" and bool(rec.get("resumable"))),
            "succeeded": ("succeeded" == "failed" and bool(rec.get("resumable"))),
        }
    return out


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform})
    emit("transitions_table", {s.value: sorted(t.value for t in _TRANSITIONS[s]) for s in RunState})
    emit("terminal_property", {s.value: RunRecord(run_id="r", parent_run_id=None, state=s,
                                                 created_at=0.0, updated_at=0.0).terminal for s in RunState})
    emit("transition_matrix", registry_transition_matrix())
    emit("registry_cancel", registry_cancel_cases())

    async def mark_cancelled_case():
        reg = RunRegistry()
        rec = await reg.create(run_id="r")
        await reg.transition("r", RunState.RUNNING)
        await reg.transition("r", RunState.CANCELLING)
        await reg.mark_cancelled("r")
        return {"state": rec.state.value, "updated_at": rec.updated_at}

    emit("mark_cancelled", asyncio.run(mark_cancelled_case()))
    emit("repository", repository_cases())
    emit("service_cancel", service_cancel_cases())
    emit("guards", guard_envelopes())


if __name__ == "__main__":
    main()