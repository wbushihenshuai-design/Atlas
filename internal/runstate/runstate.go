// Package runstate is the Go port of the pure run state-machine logic in
// services/run/registry.py (RunState, _TRANSITIONS, RunRecord.terminal,
// RunRegistry.transition/cancel/mark_cancelled), services/run/repository.py
// (TERMINAL_STATES, request_cancel, mark_terminal, mark_started, set_state,
// recover_interrupted) and the state guards embedded in services/run/service.py
// (cancel's RUN_NOT_CANCELLABLE, the parent-create and cascade guards, recover's
// terminal/registry guards, the worker pre-start check and the cancel-grace
// expiry rule).
//
// Only the pure decision/validation logic is ported. asyncio.Event/Task/Lock,
// SQLite conditional UPDATEs, outbox publishing, uuid generation and the actual
// task cancellation stay with the caller; the clocks are injected (nowTS float64
// epoch seconds) exactly like the Python owners read time.time() at the call
// site. The repository predicates mirror the WHERE-clause race semantics
// (first-writer-wins / expected-state) as pure booleans, not as SQL.
//
// Two state layers are mirrored and kept distinct:
//   - the in-process registry table (_TRANSITIONS) over the eight RunState
//     values queued/running/waiting_approval/cancelling/cancelled/succeeded/
//     failed/interrupted;
//   - the durable repository layer, whose TERMINAL_STATES is the same
//     {succeeded, failed, cancelled} triple but which also uses the
//     repository-only state "recovering" (service.py recover) and whose
//     request_cancel/mark_started bypass the registry table.
//
// Structured contract errors (errors.py RunError envelope) are mirrored for the
// service guards: 409 RUN_NOT_CANCELLABLE / CONFLICT, 422 TOOL_OUTCOME_UNKNOWN.
// registry.transition's illegal-transition failure is a bare Python ValueError
// (not a contract code); it is mirrored as a plain Go error with the IDENTICAL
// message text "illegal run transition: {from} -> {to}".
//
// Known divergences (documented, not silently "fixed"):
//   - State is a Go string, so unknown state values are representable. Python's
//     RunState enum makes _TRANSITIONS[record.state] KeyError unreachable; here
//     an unknown `from` returns a plain error (Python would raise KeyError).
//   - "interrupted" is a reserved registry state: no run-service code path ever
//     sets it (grep RunState.INTERRUPTED). It is non-terminal, yet its transition
//     set {queued, cancelled} excludes cancelling, so CancelRegistry on an
//     interrupted record raises the illegal-transition ValueError exactly like
//     Python registry.cancel would. Pinned, not "fixed".
//   - "recovering" is repository-only; it is absent from the registry table, so
//     ValidateTransition treats it as an unknown from / illegal target. The
//     repository predicates (MarkStarted, CheckRecoverSetState) handle it.
//   - RunRecord.cancellation is a bool standing in for asyncio.Event.is_set();
//     tasks/attach_task/throw_if_cancelled are I/O and stay with the caller.
//   - recovery["resumable"] truthiness uses pyTruthy (JSON-derived values);
//     json_set stores 1, JSON decode stores true/1.0 — all truthy, like Python.
package runstate

import (
	"fmt"
)

// State is a run state value (registry.RunState / repository state column).
type State string

const (
	Queued          State = "queued"
	Running         State = "running"
	WaitingApproval State = "waiting_approval"
	Cancelling      State = "cancelling"
	Cancelled       State = "cancelled"
	Succeeded       State = "succeeded"
	Failed          State = "failed"
	// Interrupted is registry-only and reserved (never set by the run service).
	Interrupted State = "interrupted"
	// Recovering is repository-only (service.py recover); not in the registry table.
	Recovering State = "recovering"
)

// terminalStates mirrors repository.TERMINAL_STATES and RunRecord.terminal:
// the mutually-exclusive durable terminal triple.
var terminalStates = map[State]bool{Cancelled: true, Succeeded: true, Failed: true}

// transitions mirrors registry._TRANSITIONS exactly (Python-verified pins).
var transitions = map[State]map[State]bool{
	Queued: {Running: true, Cancelling: true, Cancelled: true, Failed: true},
	Running: {
		WaitingApproval: true, Cancelling: true, Cancelled: true,
		Succeeded: true, Failed: true, Interrupted: true,
	},
	WaitingApproval: {Running: true, Cancelling: true, Cancelled: true, Failed: true},
	Cancelling:      {Cancelled: true, Failed: true, Interrupted: true},
	Cancelled:       {},
	Succeeded:       {},
	Failed:          {},
	Interrupted:     {Queued: true, Cancelled: true},
}

// Error mirrors services/run/errors.py RunError (contract Error envelope).
type Error struct {
	StatusCode int
	Code       string
	Message    string
	Retryable  bool
	Details    map[string]any
	RunID      string
}

func (e *Error) Error() string { return e.Message }

func newError(status int, code, message string, details map[string]any) *Error {
	if message == "" {
		message = "request failed"
	}
	if len(message) > 1024 { // contract messages here are ASCII: bytes == chars
		message = message[:1024]
	}
	return &Error{StatusCode: status, Code: code, Message: message, Details: details}
}

// Terminal mirrors RunRecord.terminal / repository.TERMINAL_STATES membership.
func Terminal(s State) bool { return terminalStates[s] }

// ValidateTransition mirrors the pure validation inside RunRegistry.transition:
//   - from == target is a no-op success (Python returns the record unchanged);
//   - target in _TRANSITIONS[from] is legal;
//   - otherwise the bare ValueError "illegal run transition: {from} -> {target}".
//
// An unknown `from` has no Python analogue (RunState enum is closed); it returns
// a plain error standing in for the KeyError _TRANSITIONS[from] would raise.
func ValidateTransition(from, target State) error {
	if from == target {
		return nil
	}
	allowed, ok := transitions[from]
	if !ok {
		return fmt.Errorf("KeyError: unknown run state %q", from)
	}
	if !allowed[target] {
		return fmt.Errorf("illegal run transition: %s -> %s", from, target)
	}
	return nil
}

// Record is the pure half of registry.RunRecord: cancellation stands in for
// asyncio.Event.is_set(); tasks and the asyncio lock stay with the caller.
type Record struct {
	RunID        string
	ParentRunID  string
	State        State
	CreatedAt    float64
	UpdatedAt    float64
	Cancellation bool
}

// CreateRecord mirrors the pure half of RunRegistry.create: state queued,
// created_at == updated_at == nowTS. run_id generation (uuid) and the
// idempotent "already exists" lookup are caller responsibilities.
func CreateRecord(runID, parentRunID string, nowTS float64) *Record {
	return &Record{
		RunID: runID, ParentRunID: parentRunID, State: Queued,
		CreatedAt: nowTS, UpdatedAt: nowTS,
	}
}

// Transition mirrors RunRegistry.transition with an injected clock: a same-state
// target returns nil WITHOUT reading the clock or touching UpdatedAt (Python
// returns the record before time.time()); a legal target sets State and
// UpdatedAt = nowTS; an illegal target returns the ValueError-text error and
// leaves the record unchanged.
func Transition(rec *Record, target State, nowTS float64) error {
	if rec.State == target {
		return nil
	}
	if err := ValidateTransition(rec.State, target); err != nil {
		return err
	}
	rec.State = target
	rec.UpdatedAt = nowTS
	return nil
}

// MarkCancelled mirrors RunRegistry.mark_cancelled: transition to cancelled.
func MarkCancelled(rec *Record, nowTS float64) error {
	return Transition(rec, Cancelled, nowTS)
}

// CancelRegistry mirrors the pure decision half of RunRegistry.cancel:
// idempotent — if the cancellation token is already set, nothing changes and no
// clock is read. Otherwise the token is set and, when the record is NOT
// terminal, it transitions to cancelling (the worker still publishes its own
// terminal state afterwards). Attached-task cancellation is I/O for the caller.
//
// Edge (pinned): a non-terminal interrupted record has no cancelling edge, so
// this returns the illegal-transition ValueError exactly like Python.
func CancelRegistry(rec *Record, nowTS float64) error {
	if rec.Cancellation {
		return nil
	}
	rec.Cancellation = true
	if !Terminal(rec.State) {
		return Transition(rec, Cancelling, nowTS)
	}
	return nil
}

// RequestCancel mirrors repository.request_cancel's conditional UPDATE
// (WHERE cancel_requested=0 AND state NOT IN terminal): won reports whether this
// caller flipped the row; newState is "cancelling" when won, else unchanged.
// This durable path bypasses the registry table (e.g. waiting_approval and
// recovering both go straight to cancelling). cancel_reason binding is caller I/O.
func RequestCancel(state State, cancelRequested bool) (won bool, newState State) {
	if cancelRequested || Terminal(state) {
		return false, state
	}
	return true, Cancelling
}

// CheckCancellable mirrors service.py cancel's terminal guard: a terminal run
// raises 409 RUN_NOT_CANCELLABLE "run is terminal; cancellation cannot override
// the result". The workspace/not-found lookup is caller I/O.
func CheckCancellable(state State) error {
	if Terminal(state) {
		return newError(409, "RUN_NOT_CANCELLABLE",
			"run is terminal; cancellation cannot override the result", nil)
	}
	return nil
}

// ParentCreateChildGuard mirrors service.py _create_run_inner: a terminal or
// cancel_requested parent cannot create children (409 CONFLICT).
func ParentCreateChildGuard(parentState State, parentCancelRequested bool) error {
	if Terminal(parentState) || parentCancelRequested {
		return newError(409, "CONFLICT", "a terminal or cancelling parent cannot create children", nil)
	}
	return nil
}

// CascadeSkipChild mirrors service.py cancel's cascade loop: children that are
// terminal or already cancel_requested are skipped (no child cancel event).
func CascadeSkipChild(childState State, childCancelRequested bool) bool {
	return Terminal(childState) || childCancelRequested
}

// MarkTerminalAllowed mirrors repository.mark_terminal: target must be a
// terminal state (else the bare ValueError "not a terminal state: {target}");
// won is the first-writer-wins race result (current state NOT IN terminal).
// The finished_at/error/output/recovery/artifact writes are caller I/O.
func MarkTerminalAllowed(current, target State) (won bool, err error) {
	if !Terminal(target) {
		return false, fmt.Errorf("not a terminal state: %s", target)
	}
	return !Terminal(current), nil
}

// MarkStarted mirrors repository.mark_started's WHERE state IN ('queued','recovering').
func MarkStarted(state State) bool {
	return state == Queued || state == Recovering
}

// SetStateWins mirrors repository.set_state's conditional UPDATE race result:
// expected == nil is unconditional (always wins when the row exists); otherwise
// the current state must be one of expected.
func SetStateWins(current State, expected []State) bool {
	if expected == nil {
		return true
	}
	for _, s := range expected {
		if current == s {
			return true
		}
	}
	return false
}

// CheckRecoverSetState mirrors service.py recover's
// set_state(run_id, "recovering", expected=("queued","failed")): only queued or
// failed may enter recovering; losing the race raises 409 CONFLICT
// "run state changed concurrently; re-read the snapshot".
func CheckRecoverSetState(state State) error {
	if SetStateWins(state, []State{Queued, Failed}) {
		return nil
	}
	return newError(409, "CONFLICT", "run state changed concurrently; re-read the snapshot", nil)
}

// RecoverStateGuard mirrors service.py recover's durable terminal guard.
// resumable_interrupted = (state == failed AND recovery["resumable"] truthy).
// A terminal run that is not a resumable interrupted failure raises:
//   - 422 TOOL_OUTCOME_UNKNOWN when recovery["reason"] == "tool_outcome_unknown";
//   - else 409 CONFLICT "run is terminal; create a new RunSpec referencing this result".
//
// The deadline precondition (runbudget.CheckRecoverDeadline) and the If-Match
// revision check are separate caller guards.
func RecoverStateGuard(state State, recovery map[string]any) error {
	resumableInterrupted := state == Failed && pyTruthy(recovery["resumable"])
	if Terminal(state) && !resumableInterrupted {
		if reason, _ := recovery["reason"].(string); reason == "tool_outcome_unknown" {
			return newError(422, "TOOL_OUTCOME_UNKNOWN",
				"tool outcome is unknown; a reconciler must confirm before recovery", nil)
		}
		return newError(409, "CONFLICT", "run is terminal; create a new RunSpec referencing this result", nil)
	}
	return nil
}

// RecoverRegistryGuard mirrors service.py recover's in-process guard: a terminal
// registry record raises 409 CONFLICT "in-process terminal registry record;
// recovery requires a fresh process". A missing record (KeyError) is created by
// the caller, not an error here.
func RecoverRegistryGuard(recordState State) error {
	if Terminal(recordState) {
		return newError(409, "CONFLICT",
			"in-process terminal registry record; recovery requires a fresh process", nil)
	}
	return nil
}

// WorkerAction is the pure pre-start decision of service.py _worker.
type WorkerAction int

const (
	// WorkerProceed: row non-terminal and no cancellation pending → run.
	WorkerProceed WorkerAction = iota
	// WorkerSkip: row already terminal → return without finalizing.
	WorkerSkip
	// WorkerFinalizeCancelled: cancellation token set or row.cancel_requested →
	// _finalize_cancelled before any model/tool work.
	WorkerFinalizeCancelled
)

// WorkerPreStart mirrors _worker's ordering: the terminal-row check comes FIRST
// (a terminal row returns even if cancel_requested), then the cancellation /
// cancel_requested check finalizes cancelled. execution/row existence lookups
// are caller I/O.
func WorkerPreStart(rowState State, cancellationSet, cancelRequested bool) WorkerAction {
	if Terminal(rowState) {
		return WorkerSkip
	}
	if cancellationSet || cancelRequested {
		return WorkerFinalizeCancelled
	}
	return WorkerProceed
}

// GraceExpiredFinalize mirrors service.py cancel's post-grace rule: a row still
// in "cancelling" after the grace window must be finalized cancelled (never stay
// stuck in cancelling, events.md #4).
func GraceExpiredFinalize(rowState State) bool { return rowState == Cancelling }

// CancelResponseCancelling mirrors the "cancelling" field of service.py cancel's
// response: state NOT IN TERMINAL_STATES.
func CancelResponseCancelling(state State) bool { return !Terminal(state) }

// RecoverInterruptedApplies mirrors repository.recover_interrupted's selection:
// every non-terminal row becomes failed + recovery.resumable=true with reason
// "interrupted_by_restart" (error code INTERNAL, "run interrupted by service
// restart"). The contract state enum has no "interrupted"; the durable marker is
// failed+resumable. The JSON writes are caller I/O.
func RecoverInterruptedApplies(state State) bool { return !Terminal(state) }

// pyTruthy mirrors Python bool() for JSON-derived recovery values (NaN truthy).
func pyTruthy(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case bool:
		return x
	case string:
		return x != ""
	case float64:
		return x != 0
	case int:
		return x != 0
	case int64:
		return x != 0
	case []any:
		return len(x) > 0
	case map[string]any:
		return len(x) > 0
	default:
		return true
	}
}

// States lists the eight registry RunState values in enum order (for callers
// that iterate the table; recovering is repository-only and excluded).
func States() []State {
	return []State{Queued, Running, WaitingApproval, Cancelling, Cancelled, Succeeded, Failed, Interrupted}
}

// AllowedTargets returns the sorted legal targets from a registry state, mirroring
// _TRANSITIONS[from]. An unknown from returns nil (Python KeyError; see
// ValidateTransition). The result is a fresh slice each call.
func AllowedTargets(from State) []State {
	allowed, ok := transitions[from]
	if !ok {
		return nil
	}
	out := make([]State, 0, len(allowed))
	for s := range allowed {
		out = append(out, s)
	}
	// sort for deterministic, Python-set-comparable output
	for i := 1; i < len(out); i++ {
		for j := i; j > 0 && out[j] < out[j-1]; j-- {
			out[j], out[j-1] = out[j-1], out[j]
		}
	}
	return out
}
