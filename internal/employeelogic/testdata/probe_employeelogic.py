"""Cross-language probe for internal/employeelogic (employees pure logic port).

Run from the repo root:  python internal/employeelogic/testdata/probe_employeelogic.py

Executes the REAL owner code with no source modification:
  - models.py: parse_datetime, iso_time, Budget/GroupPolicy/ChildSpec/EmployeeCard
    validation + effective_parallel + to_dict + Budget.effective.
  - cards.py: normalize_card_patch, normalize_mcp_names, validate_dispatch_mcp,
    require_commands_permission, effective_parallel, master_name.
  - testing.py: resolve_test_command, _split_command (both posix modes), and the
    REAL run_check state machine driven by a fake subprocess (passed/failed/
    timeout/stopped/error) so output_tail/summary are produced by the owner.
  - repository.py: state transitions on a REAL in-memory EmployeeRepository with
    time.time pinned to a fixed epoch and new_id made deterministic; only the
    pure decisions (error code/message, bool returns, states, attempts, computed
    scopes/tools/depth/budget remainders, summaries, cancel ids, prune counts)
    are emitted.

Each case prints one JSON line {"case","out"}; outputs are hardcoded as pins in
the employeelogic *_test.go files. Double-run byte identical.
"""
from __future__ import annotations

import asyncio
import json
import os
import platform
import shlex
import sys
import time as _time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

NOW = 1_700_000_000.0
_time.time = lambda: NOW  # pin wall clock for deterministic repo transitions

from services.employees import models as M  # noqa: E402
from services.employees import cards as C  # noqa: E402
from services.employees import testing as T  # noqa: E402
from services.employees import repository as R  # noqa: E402

_counter = [0]
def _det_id(prefix):
    _counter[0] += 1
    return f"{prefix}_{_counter[0]:08d}"
R.new_id = _det_id
M.new_id = _det_id


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def cap(fn, *a, **k):
    try:
        return {"ok": True, "value": fn(*a, **k)}
    except M.EmployeeError as e:
        return {"ok": False, "kind": "EmployeeError", "code": e.code, "message": str(e)}
    except ValueError as e:
        return {"ok": False, "kind": "ValueError", "message": str(e)}
    except TypeError as e:
        return {"ok": False, "kind": "TypeError", "message": str(e)}


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform, "os_name": os.name})

    # ---- constants ----
    emit("constants", {"KINDS": list(M.KINDS), "ROLE_KIND": M.ROLE_KIND, "FIXED_ROLES": list(M.FIXED_ROLES),
                       "TERMINAL_STATES": sorted(M.TERMINAL_STATES), "ACTIVE_STATES": sorted(M.ACTIVE_STATES),
                       "APPROVAL_STRICTNESS": M.APPROVAL_STRICTNESS, "CARD_FIELDS": list(M.CARD_FIELDS),
                       "DEFAULT_PARALLEL": M.DEFAULT_PARALLEL, "MAX_MCP": M.MAX_MCP,
                       "CHECK_STATES": list(T.CHECK_STATES), "OUTPUT_TAIL_LINES": T.OUTPUT_TAIL_LINES,
                       "REPLAY_WINDOW_SECONDS": R.REPLAY_WINDOW_SECONDS, "REPLAY_CAPACITY": R.REPLAY_CAPACITY})

    # ---- parse_datetime / iso_time ----
    for v in ["2023-11-14T22:13:20Z", "2023-11-14T22:13:20+00:00", "2023-11-14T22:13:20+05:30",
              "2023-11-14T22:13:20", "2023-11-14", "20231114T221320Z", "2023-11-14T22:13:20.123456789Z", "bad"]:
        emit(f"parse_dt[{v}]", _parse(v))
    for ts in [NOW, 0, 1700000000.5, 1700000000.123456, -1]:
        emit(f"iso_time[{ts}]", M.iso_time(ts))

    # ---- Budget validation ----
    def budget(**kw):
        base = dict(deadline_at="2023-11-14T22:13:20Z")
        base.update(kw)
        try:
            return {"ok": True, "value": M.Budget(**base).to_dict()}
        except (ValueError, TypeError) as e:
            return {"ok": False, "kind": type(e).__name__, "message": str(e)}
    emit("budget[default]", budget())
    for kw in [{"max_elapsed_ms": 999}, {"max_elapsed_ms": 1000}, {"max_elapsed_ms": 0},
               {"max_steps": 0}, {"max_steps": -1}, {"max_steps": 1}, {"max_tool_calls": 0},
               {"max_input_tokens": 0}, {"max_input_tokens": -1}, {"max_input_tokens": None},
               {"max_output_tokens": 0}, {"max_output_tokens": None}, {"deadline_at": "bad"},
               {"deadline_at": "2023-11-14T22:13:20"}, {"max_cost_microusd": 5}]:
        emit(f"budget[{kw}]", budget(**kw))
    # effective
    b = M.Budget(deadline_at="2023-11-14T23:13:20Z", max_elapsed_ms=60000)
    emit("budget.effective[far]", cap(lambda: b.effective(now=NOW).to_dict()))
    b2 = M.Budget(deadline_at="2023-11-14T23:13:20Z", max_elapsed_ms=60000)
    emit("budget.effective[parent]", cap(lambda: b2.effective(now=NOW, parent_deadline_ts=NOW + 30).to_dict()))
    b3 = M.Budget(deadline_at="2023-11-14T22:13:19Z", max_elapsed_ms=60000)
    emit("budget.effective[passed]", cap(lambda: b3.effective(now=NOW).to_dict()))
    emit("budget.to_dict", M.Budget(deadline_at="2023-11-14T22:13:20Z").to_dict())

    # ---- GroupPolicy / ChildSpec ----
    emit("policy[default]", cap(lambda: M.GroupPolicy().__dict__))
    emit("policy[0depth]", cap(M.GroupPolicy, max_depth=0))
    emit("policy[0conc]", cap(M.GroupPolicy, max_concurrency=0))
    def child(**kw):
        base = dict(employee_id="worker", messages=({"role": "user", "content": "hi"},),
                    scopes=frozenset(), allowed_tools=frozenset(),
                    budget=M.Budget(deadline_at="2023-11-14T22:13:20Z"))
        base.update(kw)
        try:
            M.ChildSpec(**base)
            return {"ok": True}
        except (ValueError, TypeError) as e:
            return {"ok": False, "kind": type(e).__name__, "message": str(e)}
    emit("child[default]", child())
    emit("child[empty-msgs]", child(messages=()))
    emit("child[no-role]", child(messages=({"content": "hi"},)))
    emit("child[no-content]", child(messages=({"role": "user"},)))
    emit("child[bad-policy]", child(approval_policy="nope"))

    # ---- EmployeeCard ----
    def card(**kw):
        base = dict(employee_id="e1", name="N", role="worker", skills=(), model_ref="m")
        base.update(kw)
        try:
            return {"ok": True, "value": M.EmployeeCard(**base).to_dict()}
        except (ValueError, TypeError) as e:
            return {"ok": False, "kind": type(e).__name__, "message": str(e)}
    emit("card[default]", card())
    for kw in [{"kind": "nope"}, {"kind": "view"}, {"parallel": 0}, {"parallel": 11}, {"parallel": True},
               {"parallel": 5}, {"parallel": None}, {"commands_enabled": True, "kind": "view"},
               {"commands_enabled": True, "kind": "work"}, {"check_enabled": True, "kind": "review"},
               {"check_enabled": True, "kind": "view"}, {"mcp": ("a", "b", "c", "d")}]:
        emit(f"card[{kw}]", card(**kw))
    emit("card.effective_parallel[None]", M.EmployeeCard(employee_id="e", name="n", role="worker", skills=(), model_ref="m").effective_parallel)
    emit("card.effective_parallel[7]", M.EmployeeCard(employee_id="e", name="n", role="worker", skills=(), model_ref="m", parallel=7).effective_parallel)
    emit("card.to_dict", M.EmployeeCard(employee_id="e1", name="N", role="worker", skills=("s1",), model_ref="m",
                                        kind="view", parallel=3, mcp=("a",)).to_dict())

    # ---- cards.py ----
    for kind, patch in [("work", {"parallel": 5}), ("view", {"commands": True}), ("work", {"commands": True}),
                        ("review", {"check": True}), ("view", {"check": True}), ("nope", {}),
                        ("work", {"bogus": 1}), ("work", {"avatar": 5}), ("work", {"avatar": None}),
                        ("work", {"parallel": True}), ("work", {"parallel": 0}), ("work", {"commands": 1}),
                        ("work", {"check": "yes"}), ("work", {"avatar": "x", "parallel": 2, "commands": True, "check": False})]:
        emit(f"patch[{kind},{patch}]", cap(C.normalize_card_patch, kind, patch))
    for names in [None, "solo", ["a", " b ", "a", "bad name", "c_d", "9x", "_bad", ""], ["a", "b", "c", "d"], 5]:
        emit(f"mcp[{names}]", cap(C.normalize_mcp_names, names))
    emit("dispatch_mcp[ok]", cap(C.validate_dispatch_mcp, {"mcp": ["a", "b"]}, ["a"]))
    emit("dispatch_mcp[outside]", cap(C.validate_dispatch_mcp, {"mcp": ["a"]}, ["a", "z"]))
    for card_d, temp in [({"commands_enabled": True, "kind": "work"}, False), ({"commands_enabled": True, "kind": "view"}, False),
                         ({"commands_enabled": False, "kind": "work"}, False), ({"commands_enabled": True, "kind": "work"}, True)]:
        emit(f"cmd_perm[{card_d},{temp}]", cap(C.require_commands_permission, card_d, temporary=temp))
    emit("master_name[None]", C.master_name(None))
    emit("master_name[blank]", C.master_name("   "))
    emit("master_name[set]", C.master_name(" 老板 "))

    # ---- testing.py ----
    emit("resolve[task-str]", cap(T.resolve_test_command, {"test_command": "pytest -q"}, None))
    emit("resolve[task-list]", cap(T.resolve_test_command, {"test_command": ["pytest", "-q"]}, None))
    emit("resolve[handback]", cap(T.resolve_test_command, None, {"test_command": "echo hi"}))
    emit("resolve[task-blank]", cap(T.resolve_test_command, {"test_command": "   "}, {"test_command": "echo hi"}))
    emit("resolve[none]", cap(T.resolve_test_command, None, None))
    emit("resolve[task-empty-list]", cap(T.resolve_test_command, {"test_command": []}, {"test_command": "echo hi"}))
    for cmd in ['pytest -q', 'echo "hello world"', "echo 'hi'", 'a b\\ c', 'x "unclosed', "  ", "a#b", "écho café"]:
        for posix in (True, False):
            emit(f"split[{cmd!r},{posix}]", cap(shlex.split, cmd, posix=posix))
    # run_check via fake subprocess
    emit("run_check", _run_check_cases())
    # output tail / splitlines
    for s in ["a\nb\rc\r\nd\ve\ff\x1cg\x1dh\x1ei\x85j\u2028k\u2029l", "", "a\n", "\n".join(str(i) for i in range(50))]:
        lines = s.splitlines()
        emit(f"tail[{s[:12]!r}]", {"lines": len(lines), "tail": "\n".join(lines[-T.OUTPUT_TAIL_LINES:])})
    for v in [0.25, 1, 2.5, 30, 20000, 1e-7, 1234567, 0.0001, 100000, 1000000, 123456.789, 0.0, 1e20, 999999.5]:
        emit(f"g[{v}]", format(v, "g"))

    # ---- repository transitions ----
    _repo_cases()


def _parse(v):
    try:
        d = M.parse_datetime(v)
        return {"ok": True, "value": d.isoformat()}
    except ValueError as e:
        return {"ok": False, "kind": "ValueError", "message": str(e)}


def _run_check_cases():
    out = {}
    class FakeProc:
        def __init__(self, rc, data): self.returncode = rc; self._data = data; self.pid = 123
        @property
        def stdout(self):
            data = self._data
            class S:
                async def read(self): return data
            return S()
        async def wait(self): return self.returncode
        def kill(self): pass
    async def fake_exec(*argv, **kw):
        if argv and argv[0] == "BOOM":
            raise FileNotFoundError("nope")
        rc = 0 if (argv and argv[0] == "OK") else 1
        return FakeProc(rc, b"line1\nline2\nline3")
    async def fake_kill(proc): return None
    orig_exec = asyncio.create_subprocess_exec
    orig_kill = T._kill_tree
    asyncio.create_subprocess_exec = fake_exec
    T._kill_tree = fake_kill
    async def run():
        out["passed"] = await T.run_check(["OK"], cwd=".", timeout_seconds=30)
        out["failed"] = await T.run_check(["BAD"], cwd=".", timeout_seconds=30)
        out["error"] = await T.run_check(["BOOM"], cwd=".", timeout_seconds=30)
        out["timeout"] = await T.run_check(["OK"], cwd=".", timeout_seconds=0)
        stop = asyncio.Event(); stop.set()
        out["stopped"] = await T.run_check(["OK"], cwd=".", timeout_seconds=30, stop=stop)
        out["empty-argv"] = None
        try:
            await T.run_check([], cwd=".", timeout_seconds=30)
        except ValueError as e:
            out["empty-argv"] = {"kind": "ValueError", "message": str(e)}
    try:
        asyncio.run(run())
    finally:
        asyncio.create_subprocess_exec = orig_exec
        T._kill_tree = orig_kill
    return out


def _fresh():
    _counter[0] = 0
    repo = R.EmployeeRepository(":memory:")
    budget = M.Budget(deadline_at="2023-11-14T23:13:20Z", max_steps=10, max_tool_calls=20,
                      max_input_tokens=1000, max_output_tokens=1000)
    root = repo.create_root(M.RootSpec(workspace_id="ws_00000000-0000-7000-8000-000000000000",
                                       principal_id="p", scopes=frozenset({"read", "write"}), budget=budget,
                                       policy=M.GroupPolicy(max_depth=2, max_concurrency=4), request_id="req_1"))
    emp = repo.create_employee(M.EmployeeCard(employee_id="worker", name="阿工", role="worker", skills=(),
                                              model_ref="m", kind="work", custom=True))
    return repo, root, emp


def _repo_cases():
    WS = "ws_00000000-0000-7000-8000-000000000000"
    # create_employee invalid status
    repo, root, emp = _fresh()
    emit("repo.create_employee[bad-status]", cap(repo.create_employee,
         M.EmployeeCard(employee_id="x", name="n", role="worker", skills=(), model_ref="m", status="nope")))
    emit("repo.set_status[bad]", cap(repo.set_employee_status, "worker", "nope"))
    emit("repo.set_status[ok]", cap(lambda: repo.set_employee_status("worker", "paused")["status"]))
    # remove non-custom
    repo.create_employee(M.EmployeeCard(employee_id="fixed", name="f", role="scout", skills=(), model_ref="m", kind="view", custom=False))
    emit("repo.remove[non-custom]", cap(repo.remove_employee, "fixed"))
    emit("repo.remove[custom]", cap(lambda: repo.remove_employee("worker")["removed_at"] is not None))
    emit("repo.get[removed]", cap(repo.get_employee, "worker"))
    emit("repo.get[removed-include]", cap(lambda: repo.get_employee("worker", include_removed=True)["employee_id"]))

    # create_child guards
    def child_spec(**kw):
        base = dict(employee_id="worker", messages=({"role": "user", "content": "hi"},),
                    scopes=frozenset({"read", "write", "extra"}), allowed_tools=frozenset({"t1", "t2"}),
                    budget=M.Budget(deadline_at="2023-11-14T23:13:20Z", max_steps=3, max_tool_calls=5,
                                    max_input_tokens=100, max_output_tokens=100))
        base.update(kw)
        return M.ChildSpec(**base)
    repo, root, emp = _fresh()
    rid = root["run_id"]
    emit("child[cost-budget]", cap(repo.create_child, rid, child_spec(budget=M.Budget(deadline_at="2023-11-14T22:13:20Z", max_cost_microusd=5))))
    def _child_ok():
        ch = repo.create_child(rid, child_spec())
        return {k: ch[k] for k in ("depth", "scopes", "allowed_tools", "approval_policy", "workspace_id")}
    emit("child[ok]", cap(_child_ok))
    # parent terminal
    repo.mark_root_running(rid); repo.succeed(rid, 1, "done")
    emit("child[parent-terminal]", cap(repo.create_child, rid, child_spec()))
    # employee paused
    repo, root, emp = _fresh(); rid = root["run_id"]
    repo.set_employee_status("worker", "paused")
    emit("child[emp-paused]", cap(repo.create_child, rid, child_spec()))
    # workspace mismatch (reset employee to active so the workspace guard is reached)
    repo.set_employee_status("worker", "active")
    emit("child[ws-mismatch]", cap(repo.create_child, rid, child_spec(workspace_id="ws_11111111-1111-7111-8111-111111111111")))
    # looser approval (parent default=0, child reject_required=2 ok; parent always=1 child default=0 looser)
    repo, root, emp = _fresh(); rid = root["run_id"]
    # set parent approval_policy via a child? root is 'default'. Make child always then grandchild default.
    c1 = repo.create_child(rid, child_spec(approval_policy="always"))
    emit("child[looser]", cap(repo.create_child, c1["run_id"], child_spec(approval_policy="default")))
    # depth exceeded: root max_depth=2; child depth1, grandchild depth2, great depth3 > 2
    repo, root, emp = _fresh(); rid = root["run_id"]
    c1 = repo.create_child(rid, child_spec())
    c2 = repo.create_child(c1["run_id"], child_spec())
    emit("child[depth-exceeded]", cap(repo.create_child, c2["run_id"], child_spec()))
    # reservation exceeded: parent max_steps=10, child requests 3; create children until reserved+req>10
    repo, root, emp = _fresh(); rid = root["run_id"]
    repo.mark_root_running(rid)
    a = repo.create_child(rid, child_spec(budget=M.Budget(deadline_at="2023-11-14T23:13:20Z", max_steps=8, max_tool_calls=5, max_input_tokens=100, max_output_tokens=100)))
    emit("child[reservation]", cap(repo.create_child, rid, child_spec(budget=M.Budget(deadline_at="2023-11-14T23:13:20Z", max_steps=8, max_tool_calls=5, max_input_tokens=100, max_output_tokens=100))))
    emit("child[reservation-msg]", cap(repo.create_child, rid, child_spec(budget=M.Budget(deadline_at="2023-11-14T23:13:20Z", max_steps=8, max_tool_calls=5, max_input_tokens=100, max_output_tokens=100))))

    # mark_running / checkpoint / consume_usage / finish
    repo, root, emp = _fresh(); rid = root["run_id"]
    emit("mark_root_running[queued]", repo.mark_root_running(rid))
    emit("mark_root_running[again]", repo.mark_root_running(rid))
    c = repo.create_child(rid, child_spec())
    cid = c["run_id"]
    emit("mark_running[wrong-attempt]", repo.mark_running(cid, 99))
    emit("mark_running[ok]", repo.mark_running(cid, 1))
    emit("checkpoint[stale]", cap(repo.checkpoint, cid, 99, []))
    emit("checkpoint[ok]", cap(repo.checkpoint, cid, 1, [{"role": "user", "content": "x"}]))
    emit("consume[negative]", cap(repo.consume_usage, cid, steps=-1))
    emit("consume[exceeded]", cap(repo.consume_usage, cid, steps=999))
    emit("consume[ok]", cap(repo.consume_usage, cid, steps=1))
    emit("succeed[wrong-attempt]", repo.succeed(cid, 99, "out"))
    emit("succeed[ok]", repo.succeed(cid, 1, "line1\nline2"))
    emit("experience", repo.get_employee("worker")["experience_summary"])
    emit("succeed[again]", repo.succeed(cid, 1, "out"))

    # review
    repo, root, emp = _fresh(); rid = root["run_id"]
    repo.mark_root_running(rid)
    c = repo.create_child(rid, child_spec()); cid = c["run_id"]
    repo.mark_running(cid, 1)
    emit("review[not-pending]", cap(repo.review, cid, True, "boss"))
    repo.mark_waiting(cid, 1, "pending")
    emit("review[approved]", cap(lambda: repo.review(cid, True, "boss", "ok")["state"]))
    repo, root, emp = _fresh(); rid = root["run_id"]; repo.mark_root_running(rid)
    c = repo.create_child(rid, child_spec()); cid = c["run_id"]; repo.mark_running(cid, 1); repo.mark_waiting(cid, 1, "p")
    def _review_rejected():
        rr = repo.review(cid, False, "boss", "no")
        return {k: rr[k] for k in ("state", "error_code", "error_message")}
    emit("review[rejected]", cap(_review_rejected))

    # request_cancel
    repo, root, emp = _fresh(); rid = root["run_id"]; repo.mark_root_running(rid)
    c = repo.create_child(rid, child_spec()); cid = c["run_id"]
    emit("cancel[ids]", repo.request_cancel(rid, "stop"))
    emit("cancel[child-state]", repo.get_run(cid)["state"])
    emit("cancel[terminal]", cap(repo.request_cancel, cid, "stop"))

    # retry
    repo, root, emp = _fresh(); rid = root["run_id"]; repo.mark_root_running(rid)
    c = repo.create_child(rid, child_spec()); cid = c["run_id"]; repo.mark_running(cid, 1)
    repo.fail(cid, 1, "ERR", "boom")
    emit("retry[ok-attempt]", cap(lambda: repo.retry(cid)["attempt"]))
    emit("retry[not-retryable]", cap(repo.retry, rid))
    repo, root, emp = _fresh(); rid = root["run_id"]; repo.mark_root_running(rid)
    c = repo.create_child(rid, child_spec()); cid = c["run_id"]; repo.mark_running(cid, 1)
    repo.checkpoint(cid, 1, [], pending_tool={"name": "t"})
    repo.fail(cid, 1, "E", "m")
    emit("retry[pending-tool]", cap(repo.retry, cid))

    # continue_run
    repo, root, emp = _fresh(); rid = root["run_id"]; repo.mark_root_running(rid)
    c = repo.create_child(rid, child_spec()); cid = c["run_id"]; repo.mark_running(cid, 1)
    repo.consume_usage(cid, steps=2, tool_calls=3, input_tokens=10, output_tokens=20)
    repo.succeed(cid, 1, "done")
    emit("continue[timeout0]", cap(repo.continue_run, cid, 0))
    emit("continue[root]", cap(repo.continue_run, rid, 5))
    cont = repo.continue_run(cid, 5)
    emit("continue[budget]", {k: cont["budget"][k] for k in ("max_steps", "max_tool_calls", "max_input_tokens", "max_output_tokens", "max_elapsed_ms")})
    emit("continue[attempt]", cont["attempt"])
    emit("continue[state]", cont["state"])

    # mark_interrupted / recover
    repo, root, emp = _fresh(); rid = root["run_id"]; repo.mark_root_running(rid)
    c = repo.create_child(rid, child_spec()); cid = c["run_id"]; repo.mark_running(cid, 1)
    emit("interrupt[ok]", repo.mark_interrupted(cid))
    emit("interrupt[again]", repo.mark_interrupted(cid))
    emit("interrupt[retryable]", cap(lambda: repo.retry(cid)["state"]))

    # prune_events
    repo, root, emp = _fresh(); rid = root["run_id"]
    for i in range(5):
        repo.append_event(rid, "run.tick", {"i": i})
    emit("prune[keep2]", repo.prune_events(rid, keep_seconds=3600, keep_count=2))
    emit("prune[keep-all]", repo.prune_events(rid, keep_seconds=3600, keep_count=100))

    # list_runs ordering / restart_reminders
    repo, root, emp = _fresh(); rid = root["run_id"]; repo.mark_root_running(rid)
    c1 = repo.create_child(rid, child_spec()); c2 = repo.create_child(rid, child_spec())
    emit("list_runs[order]", [r["run_id"] for r in repo.list_runs(rid)])
    repo.mark_running(c1["run_id"], 1); repo.mark_interrupted(c1["run_id"])
    emit("reminders", [r["run_id"] for r in repo.restart_reminders()])
    emit("health", {k: repo.health()[k] for k in ("ok", "schema_version", "replay_window_seconds", "replay_capacity")})

    # ---- supplementary guard pins ----
    # finite parent + None child limit
    repo, root, emp = _fresh(); rid = root["run_id"]
    emit("child[finite-none]", cap(repo.create_child, rid, child_spec(budget=M.Budget(deadline_at="2023-11-14T23:13:20Z", max_steps=3, max_tool_calls=5, max_input_tokens=None, max_output_tokens=100))))
    # continue with no step budget left
    repo, root, emp = _fresh(); rid = root["run_id"]; repo.mark_root_running(rid)
    c = repo.create_child(rid, child_spec()); cid = c["run_id"]; repo.mark_running(cid, 1)
    repo.consume_usage(cid, steps=3)
    repo.succeed(cid, 1, "done")
    emit("continue[no-steps]", cap(repo.continue_run, cid, 5))
    # finish cancel guard: running + cancel_requested → succeed refused
    repo, root, emp = _fresh(); rid = root["run_id"]; repo.mark_root_running(rid)
    c = repo.create_child(rid, child_spec()); cid = c["run_id"]; repo.mark_running(cid, 1)
    repo.request_cancel(cid, "stop")  # running child → cancel_requested=1, stays running
    emit("finish[cancel-guard]", repo.succeed(cid, 1, "out"))
    emit("finish[cancelled-ok]", repo.mark_cancelled(cid, 1, "out"))
    # terminal succeeded root not cancellable
    repo, root, emp = _fresh(); rid = root["run_id"]; repo.mark_root_running(rid); repo.succeed(rid, 1, "done")
    emit("cancel[succeeded-root]", cap(repo.request_cancel, rid, "stop"))
    # consume ancestor exceed: child limit fits, but parent usage (raised after
    # creation) plus the child delta exceeds the parent limit.
    repo, root, emp = _fresh(); rid = root["run_id"]; repo.mark_root_running(rid)
    c = repo.create_child(rid, child_spec(budget=M.Budget(deadline_at="2023-11-14T23:13:20Z", max_steps=10, max_tool_calls=5, max_input_tokens=100, max_output_tokens=100)))
    cid = c["run_id"]; repo.mark_running(cid, 1)
    repo.consume_usage(rid, steps=5)
    emit("consume[ancestor]", cap(repo.consume_usage, cid, steps=6))


if __name__ == "__main__":
    main()