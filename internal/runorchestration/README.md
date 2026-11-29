# internal/runorchestration

Go port of the **pure run worker/orchestrator decisions** of `services/run` — the
parts that choose a branch or enforce a cap, with no I/O, no clock and no state
mutation. Owned Python sources (read-only during the port):

| Python owner | mirrored decisions |
| --- | --- |
| `services/run/orchestrator.py` | `AgentOrchestrator.execute`: tool-call vs final-answer routing, tool-call buffer assembly/order, the `max_steps` loop, invalid-JSON argument rejection, the `result[:16000]` publication truncation |
| `services/run/execution.py` | `RunExecution.remaining_tool_budget`, `ToolsExecutor.__call__` (budget / allowed_tools / indeterminate / APPROVAL_INVALID order), `_failed_result`, `ContractEventBridge._check_output_budget`, `RunModelAdapter`'s input-token guard, `estimate_tokens`/`messages_tokens`, `sanitize_error`, `RepositoryRunSink.finish_run`'s terminal error mapping |
| `services/run/service.py` | the non-I/O pending-tool confirmation of `_resume_messages` |
| `services/run/dispatch.py` | `_normalize_timeout`, `_local_item_timeouts`, `_local_flow_cap`, `_local_wait_seconds`, `_loop_test_timeout` fallback, `_root_spec`/`_child_spec` budgets, `_map_seam_error`, batch all-or-nothing rejection, foreground/background switch, flow root windows |
| `services/run/employees_http.py` | `_LocalTurnQuota` batch/turn caps and their verbatim spec messages, `_map_employee_error`'s structured-detail branch |

Cross-language evidence: `testdata/probe_runorchestration.py` drives the REAL
Python classes (a fake model/registry/sink/executor for the orchestrator, a fake
dispatcher/resolver for `dispatch_batch`, fake clients for `ToolsExecutor`, and
a fake outbox/repository for `RepositoryRunSink.finish_run`) with only
`dispatch.datetime` frozen IN-MEMORY to `2026-01-02T03:04:05.123Z`.
`testdata/probe_runorchestration.out.jsonl` is the committed output;
`runorchestration_test.go` hardcodes those values as pins and
`TestProbeOutputReproducible` re-reads the JSONL and re-runs the Go port for the
tokens / `repr` / flow-cap / wait / loop-test-timeout tables. uuid4-derived tool
call ids are rewritten to `call_<uuid>` and non-finite floats to a marker, so two
consecutive probe runs are byte-identical.

```bash
python internal/runorchestration/testdata/probe_runorchestration.py   # from the repo root
go test ./internal/runorchestration
```

## Deliberately NOT duplicated

- **`internal/runbudget`** owns every deadline/timeout computation and RFC 3339
  formatting (`EffectiveDeadline`, `CheckDeadline`, `CheckRecoverDeadline`,
  `RemainingSeconds`, `ClientTimeout`, `ToolTimeoutMs`, `EpochToRFC3339`). This
  package never reads a clock: spec budgets take the already-computed
  `deadline_at` string from the caller and only derive the integer limits that
  `dispatch.py` itself computes (`max(1000, int(seconds*1000))`).
- **`internal/runstate`** owns the state machine and its guards (`Transition`,
  `WorkerPreStart`, `RequestCancel`, `MarkTerminalAllowed`, `CheckRecoverSetState`,
  `RecoverStateGuard`, `CheckCancellable`, `ParentCreateChildGuard`, cascade
  predicates). The run owner's frozen `Error` envelope is **reused** from there
  (`type Error = runstate.Error`, same `services/run/errors.py RunError`) rather
  than defining a third copy.
- **`internal/runsession`** owns `_build_context`, `_recall_memories` formatting,
  `_inject_recall`, `_load_skills_context` and the checkpoint reconstruction
  prefix of `_resume_messages`. Only the pending-tool *decision* is mirrored here
  (`PendingToolResolved`, `ToolOutcomeUnknownRecovery`); the status query is I/O.
- **`internal/toolapproval`** owns approval-ref issuance/validation. The approval
  poll loop, its cadence and the `reject_required` branch stay with the caller.
- asyncio scheduling, HTTP clients, SQLite/outbox writes, uuid generation, event
  publication, message-store writes and the `ToolResult` dict assembly are I/O and
  stay with the caller (this package returns decisions, codes and messages).

## Edge cases (pinned, not "fixed")

- `finish_reason == "tool_calls"` with **no buffered call** routes to the FINAL
  ANSWER branch: the run succeeds with the streamed text (`RouteTurn`).
- `max_steps <= 0` never enters the loop (`range(0)` is empty) → the run fails
  immediately with `RuntimeError: agent exceeded max_steps=0`, mapped to
  `422 BUDGET_EXCEEDED "run exceeded max_steps"` with `details.max_steps`.
- The max_tool_calls refusal is **not counted** (it raises before
  `tool_calls += 1`); the allowed_tools refusal **is counted** (it happens after
  the increment) and returns `ERROR: tool <repr> is not allowed by this run`
  (code `FORBIDDEN`, effect `none`, `retry_safe: true`).
- The indeterminate/unknown-effect test wins over `APPROVAL_INVALID`.
- The output/input token guards are strictly `>`: `estimate == limit` passes.
- `sanitize_error` only passes four safe prefixes through; anything else becomes
  `run failed (<ExceptionType>)`, so upstream bodies/SQL/host paths never leak.
- `_normalize_timeout` rejects `bool`, `None`, non-integral floats (`3.5`), `inf`,
  `NaN`, strings and lists; `600` stays `600`, `601` caps to `600` unless
  `no_wait_cap`; an explicit `wait_seconds: 0` is still a FOREGROUND wait.
- `_flow_cap` returns `None` (uncapped) when **any** timeout is a positive
  integer; `3.5` does not count. Consequently `dispatch_batch`'s
  `max(timeouts, default=300) + 600` branch is only reachable with at least one
  positive timeout, and an all-zero batch takes the 2700s flow cap instead.
  `BatchRootSeconds` keeps the unreachable empty-list default (`900`) for
  faithfulness.
- `_root_spec` uses `n = max(1, child_count)`, so `child_count = 0` produces the
  single-child budget; `max_tool_calls` saturates at `min(200, 20n+20)`.
- `_child_spec` floors `max_elapsed_ms` at 1000, so `timeout_seconds = 0` yields a
  deadline equal to "now" with a 1000 ms elapsed floor; `int(3.9)` truncates.
- Batch/turn caps are all-or-nothing: one rejected item (or one over-limit batch)
  dispatches NOTHING, and the messages are the verbatim spec Chinese texts with
  `details.employee_code` = `BATCH_LIMIT` / `TURN_LIMIT`.
- `_map_seam_error` maps by code suffix (`*_NOT_FOUND` → 404), special cases
  (`PERMISSION_DENIED` → 403, `BUDGET_EXCEEDED` → 422, `VALIDATION_FAILED` → 400)
  and collapses every code outside `KNOWN_CODES` to `CONFLICT` while preserving
  the HTTP status and `details.employee_code`.
- `pyRepr` (the `{name!r}` in the refusal text) picks double quotes only when the
  name contains `'` and no `"`, and escapes non-printable code points as
  `\xNN` / `\uNNNN` / `\UNNNNNNNN` (`unicode.IsPrint` ≈ `str.isprintable`).

## Known divergences

- `ParseArguments` uses `encoding/json`: CPython's `json.loads` accepts the
  non-standard `NaN`/`Infinity`/`-Infinity` literals and its `JSONDecodeError`
  text differs. The pinned probe shows Python executing `{"a": NaN}`; the Go port
  rejects it and wraps Go's decoder detail. The `ValueError` prefix
  `invalid JSON arguments for <name>: ` is byte-identical.
- `Go int` is 64-bit: `1e300` saturates at `math.MaxInt` where Python returns a
  300-digit int.
- `pyInt` accepts decimal `int`/`int64`/`float64`/string only (no base prefixes);
  dispatch items are validated JSON integers, so this is out of contract.
- `EstimateTokens`/`MessagesTokens` take strings (callers coerce
  `str(content or "")`), as in `internal/runsession`.
- The caller binds `RunID`/`RequestID` on errors (Python's `stash()`), and
  `request_id` is not part of the frozen Go error struct.