package runstate

// Cross-language alignment: every "Python-verified" value below was produced by
// running the REAL Python owners on CPython 3.12.10 (win32) from the repo root
// via internal/runstate/testdata/probe_runstate.py (output captured in
// probe_runstate.out.jsonl), with no source modification:
//
//   - registry.RunRegistry.create/transition/cancel/mark_cancelled and
//     RunRecord.terminal, with registry.time frozen IN-MEMORY to 1767323045.123.
//   - repository.RunRepository.request_cancel/mark_terminal/mark_started/
//     set_state against a throwaway SQLite db under testdata (auto-cleaned).
//   - service.RunService.cancel driven directly with a fake repository so the
//     terminal guard / response are the real method's output.
//   - errors.conflict()/RunError + repository.TERMINAL_STATES for the remaining
//     service guard envelopes (conditions replicated verbatim from service.py).
//
// Known limits (see package doc): State is a Go string so unknown values are
// representable (Python's closed enum makes KeyError unreachable); "interrupted"
// is reserved/never set and its missing cancelling edge is pinned, not fixed;
// "recovering" is repository-only and absent from the registry table.

import (
	"errors"
	"reflect"
	"testing"
)

const frozenTS = 1767323045.123 // Python-verified frozen registry.time()

func asError(t *testing.T, err error) *Error {
	t.Helper()
	var re *Error
	if !errors.As(err, &re) {
		t.Fatalf("expected *runstate.Error, got %T: %v", err, err)
	}
	return re
}

// pinnedTable is the literal probe "transitions_table" output (sorted targets).
var pinnedTable = map[State][]State{
	Queued:          {Cancelled, Cancelling, Failed, Running},
	Running:         {Cancelled, Cancelling, Failed, Interrupted, Succeeded, WaitingApproval},
	WaitingApproval: {Cancelled, Cancelling, Failed, Running},
	Cancelling:      {Cancelled, Failed, Interrupted},
	Cancelled:       {},
	Succeeded:       {},
	Failed:          {},
	Interrupted:     {Cancelled, Queued},
}

func TestTransitionsTableCrossLanguage(t *testing.T) {
	for _, from := range States() {
		got := AllowedTargets(from)
		want := pinnedTable[from]
		if len(want) == 0 {
			if len(got) != 0 {
				t.Errorf("AllowedTargets(%s) = %v; Python-verified empty", from, got)
			}
			continue
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("AllowedTargets(%s) = %v; Python-verified %v", from, got, want)
		}
	}
}

func TestValidateTransitionMatrixCrossLanguage(t *testing.T) {
	// All 64 registry pairs derived from the pinned table: same-state is a no-op
	// success; otherwise legal iff target in pinnedTable[from]; illegal carries
	// the exact Python ValueError text.
	allowed := map[State]map[State]bool{}
	for from, targets := range pinnedTable {
		allowed[from] = map[State]bool{}
		for _, to := range targets {
			allowed[from][to] = true
		}
	}
	for _, from := range States() {
		for _, to := range States() {
			err := ValidateTransition(from, to)
			wantOK := from == to || allowed[from][to]
			if wantOK && err != nil {
				t.Errorf("ValidateTransition(%s,%s) = %v; Python-verified ok", from, to, err)
			}
			if !wantOK {
				if err == nil {
					t.Errorf("ValidateTransition(%s,%s) = nil; Python-verified illegal", from, to)
					continue
				}
				wantMsg := "illegal run transition: " + string(from) + " -> " + string(to)
				if err.Error() != wantMsg {
					t.Errorf("ValidateTransition(%s,%s) msg = %q; Python-verified %q", from, to, err.Error(), wantMsg)
				}
			}
		}
	}
}

func TestTerminalCrossLanguage(t *testing.T) {
	// Python-verified: RunRecord.terminal (probe terminal_property) and
	// repository.TERMINAL_STATES membership (probe guards.terminal_members,
	// which also covers recovering/interrupted).
	cases := map[State]bool{
		Queued: false, Running: false, WaitingApproval: false, Cancelling: false,
		Cancelled: true, Succeeded: true, Failed: true, Interrupted: false, Recovering: false,
	}
	for s, want := range cases {
		if got := Terminal(s); got != want {
			t.Errorf("Terminal(%s) = %v; Python-verified %v", s, got, want)
		}
	}
}

func TestTransitionBehaviorCrossLanguage(t *testing.T) {
	// Python-verified probe transition_matrix samples + explicit clock pins:
	// a legal transition sets state and UpdatedAt=nowTS; a same-state no-op
	// leaves UpdatedAt untouched (clock not read).
	rec := CreateRecord("r", "", 0.0)
	if err := Transition(rec, Running, frozenTS); err != nil {
		t.Fatalf("queued->running: %v", err)
	}
	if rec.State != Running || rec.UpdatedAt != frozenTS {
		t.Errorf("legal queued->running: state=%s updated=%v; Python-verified running/%v", rec.State, rec.UpdatedAt, frozenTS)
	}
	// no-op: running->running must NOT read the clock (updated stays 0).
	rec2 := CreateRecord("r", "", frozenTS)
	rec2.State = Running
	rec2.UpdatedAt = 0.0
	if err := Transition(rec2, Running, frozenTS); err != nil || rec2.UpdatedAt != 0.0 {
		t.Errorf("noop running->running: err=%v updated=%v; Python-verified nil/0.0", err, rec2.UpdatedAt)
	}
	// illegal messages (literal Python ValueError text).
	illegal := []struct{ from, to State }{
		{Queued, WaitingApproval}, {Queued, Succeeded}, {Queued, Interrupted},
		{Running, Queued}, {Succeeded, Running}, {Cancelled, Queued}, {Interrupted, Cancelling},
	}
	for _, tc := range illegal {
		r := CreateRecord("r", "", frozenTS)
		r.State = tc.from
		err := Transition(r, tc.to, frozenTS)
		want := "illegal run transition: " + string(tc.from) + " -> " + string(tc.to)
		if err == nil || err.Error() != want {
			t.Errorf("Transition(%s,%s) = %v; Python-verified %q", tc.from, tc.to, err, want)
		}
		if r.State != tc.from {
			t.Errorf("illegal transition mutated state to %s", r.State)
		}
	}
	// legal samples across the table.
	legal := []struct{ from, to State }{
		{Queued, Running}, {Queued, Cancelling}, {Queued, Cancelled}, {Queued, Failed},
		{Running, WaitingApproval}, {WaitingApproval, Running}, {Cancelling, Interrupted},
		{Interrupted, Queued}, {Running, Succeeded},
	}
	for _, tc := range legal {
		r := CreateRecord("r", "", 0.0)
		r.State = tc.from
		if err := Transition(r, tc.to, frozenTS); err != nil || r.State != tc.to || r.UpdatedAt != frozenTS {
			t.Errorf("legal %s->%s: err=%v state=%s updated=%v; Python-verified ok/%s/%v", tc.from, tc.to, err, r.State, r.UpdatedAt, tc.to, frozenTS)
		}
	}
}

func TestRegistryCancelCrossLanguage(t *testing.T) {
	// Python-verified probe registry_cancel: first call sets the token and (when
	// non-terminal) transitions to cancelling; terminal states keep their state;
	// interrupted raises the illegal-transition ValueError but still sets the
	// token; the second call is an unchanged no-op.
	type want struct {
		raised       bool
		errMsg       string
		state        State
		cancellation bool
	}
	cases := map[State]want{
		Queued:          {false, "", Cancelling, true},
		Running:         {false, "", Cancelling, true},
		WaitingApproval: {false, "", Cancelling, true},
		Cancelling:      {false, "", Cancelling, true},
		Cancelled:       {false, "", Cancelled, true},
		Succeeded:       {false, "", Succeeded, true},
		Failed:          {false, "", Failed, true},
		Interrupted:     {true, "illegal run transition: interrupted -> cancelling", Interrupted, true},
	}
	for s, w := range cases {
		rec := CreateRecord("r", "", frozenTS)
		rec.State = s
		err := CancelRegistry(rec, frozenTS)
		if w.raised {
			if err == nil || err.Error() != w.errMsg {
				t.Errorf("CancelRegistry(%s) err = %v; Python-verified %q", s, err, w.errMsg)
			}
		} else if err != nil {
			t.Errorf("CancelRegistry(%s) err = %v; Python-verified nil", s, err)
		}
		if rec.State != w.state || rec.Cancellation != w.cancellation {
			t.Errorf("CancelRegistry(%s) state=%s cancellation=%v; Python-verified %s/%v", s, rec.State, rec.Cancellation, w.state, w.cancellation)
		}
		// idempotent second call: nothing changes.
		prevState, prevUpdated := rec.State, rec.UpdatedAt
		if err2 := CancelRegistry(rec, frozenTS+999); err2 != nil {
			t.Errorf("CancelRegistry(%s) second call err = %v; Python-verified nil", s, err2)
		}
		if rec.State != prevState || rec.UpdatedAt != prevUpdated {
			t.Errorf("CancelRegistry(%s) second call changed state/updated; Python-verified unchanged", s)
		}
	}
}

func TestMarkCancelledCrossLanguage(t *testing.T) {
	// Python-verified probe mark_cancelled: cancelling -> cancelled at frozenTS.
	rec := CreateRecord("r", "", frozenTS)
	rec.State = Cancelling
	if err := MarkCancelled(rec, frozenTS); err != nil {
		t.Fatalf("MarkCancelled: %v", err)
	}
	if rec.State != Cancelled || rec.UpdatedAt != frozenTS {
		t.Errorf("MarkCancelled state=%s updated=%v; Python-verified cancelled/%v", rec.State, rec.UpdatedAt, frozenTS)
	}
}

func TestRequestCancelCrossLanguage(t *testing.T) {
	// Python-verified probe repository.request_cancel[state] (+_again): won and
	// resulting state. Non-terminal & not-yet-requested wins → cancelling;
	// terminal loses → unchanged; a second request always loses.
	cases := []struct {
		state State
		won   bool
		new   State
	}{
		{Queued, true, Cancelling}, {Running, true, Cancelling},
		{WaitingApproval, true, Cancelling}, {Cancelling, true, Cancelling},
		{Recovering, true, Cancelling},
		{Succeeded, false, Succeeded}, {Failed, false, Failed}, {Cancelled, false, Cancelled},
	}
	for _, tc := range cases {
		won, newState := RequestCancel(tc.state, false)
		if won != tc.won || newState != tc.new {
			t.Errorf("RequestCancel(%s,false) = %v,%s; Python-verified %v,%s", tc.state, won, newState, tc.won, tc.new)
		}
		// already requested → always loses, state unchanged.
		won2, new2 := RequestCancel(tc.state, true)
		if won2 != false || new2 != tc.state {
			t.Errorf("RequestCancel(%s,true) = %v,%s; Python-verified false,%s", tc.state, won2, new2, tc.state)
		}
	}
}

func TestMarkTerminalCrossLanguage(t *testing.T) {
	// Python-verified probe repository.mark_terminal[state] (target succeeded).
	cases := []struct {
		current State
		won     bool
	}{
		{Queued, true}, {Running, true}, {WaitingApproval, true}, {Cancelling, true},
		{Recovering, true}, {Succeeded, false}, {Failed, false}, {Cancelled, false},
	}
	for _, tc := range cases {
		won, err := MarkTerminalAllowed(tc.current, Succeeded)
		if err != nil || won != tc.won {
			t.Errorf("MarkTerminalAllowed(%s,succeeded) = %v,%v; Python-verified %v,nil", tc.current, won, err, tc.won)
		}
	}
	// invalid target → bare ValueError text.
	if _, err := MarkTerminalAllowed(Running, Running); err == nil || err.Error() != "not a terminal state: running" {
		t.Errorf("MarkTerminalAllowed(running,running) err = %v; Python-verified 'not a terminal state: running'", err)
	}
}

func TestMarkStartedCrossLanguage(t *testing.T) {
	// Python-verified probe repository.mark_started[state].
	cases := map[State]bool{
		Queued: true, Running: false, WaitingApproval: false, Cancelling: false,
		Recovering: true, Succeeded: false, Failed: false, Cancelled: false,
	}
	for s, want := range cases {
		if got := MarkStarted(s); got != want {
			t.Errorf("MarkStarted(%s) = %v; Python-verified %v", s, got, want)
		}
	}
}

func TestSetStateRecoveringCrossLanguage(t *testing.T) {
	// Python-verified probe repository.set_state_recovering[state]
	// (expected=("queued","failed")).
	cases := map[State]bool{
		Queued: true, Running: false, WaitingApproval: false, Cancelling: false,
		Recovering: false, Succeeded: false, Failed: true, Cancelled: false,
	}
	for s, want := range cases {
		if got := SetStateWins(s, []State{Queued, Failed}); got != want {
			t.Errorf("SetStateWins(%s,[queued,failed]) = %v; Python-verified %v", s, got, want)
		}
		if err := CheckRecoverSetState(s); (err == nil) != want {
			t.Errorf("CheckRecoverSetState(%s) err=%v; Python-verified won=%v", s, err, want)
		}
		if !want {
			re := asError(t, CheckRecoverSetState(s))
			if re.StatusCode != 409 || re.Code != "CONFLICT" || re.Message != "run state changed concurrently; re-read the snapshot" {
				t.Errorf("CheckRecoverSetState(%s) envelope = %+v; Python-verified 409 CONFLICT", s, re)
			}
		}
	}
	// unconditional set_state (expected=None) always wins.
	if !SetStateWins(Running, nil) {
		t.Errorf("SetStateWins(running,nil) = false; Python-verified unconditional true")
	}
}

func TestServiceCancelCrossLanguage(t *testing.T) {
	// Python-verified probe service_cancel (real RunService.cancel + fake repo):
	// terminal → 409 RUN_NOT_CANCELLABLE; non-terminal → response cancelling=true.
	nonTerminal := []State{Queued, Running, WaitingApproval, Cancelling, Recovering}
	for _, s := range nonTerminal {
		if err := CheckCancellable(s); err != nil {
			t.Errorf("CheckCancellable(%s) = %v; Python-verified nil", s, err)
		}
		if !CancelResponseCancelling(s) {
			t.Errorf("CancelResponseCancelling(%s) = false; Python-verified true", s)
		}
	}
	for _, s := range []State{Succeeded, Failed, Cancelled} {
		re := asError(t, CheckCancellable(s))
		if re.StatusCode != 409 || re.Code != "RUN_NOT_CANCELLABLE" ||
			re.Message != "run is terminal; cancellation cannot override the result" || re.Retryable {
			t.Errorf("CheckCancellable(%s) = %+v; Python-verified 409 RUN_NOT_CANCELLABLE retryable=false", s, re)
		}
		if CancelResponseCancelling(s) {
			t.Errorf("CancelResponseCancelling(%s) = true; Python-verified false", s)
		}
	}
}

func TestGuardEnvelopesCrossLanguage(t *testing.T) {
	// Python-verified probe guards: real conflict()/RunError envelopes.
	check := func(name string, err error, status int, code, msg string) {
		t.Helper()
		re := asError(t, err)
		if re.StatusCode != status || re.Code != code || re.Message != msg || re.Retryable {
			t.Errorf("%s envelope = %+v; Python-verified %d %s %q retryable=false", name, re, status, code, msg)
		}
	}
	check("parent", ParentCreateChildGuard(Succeeded, false), 409, "CONFLICT", "a terminal or cancelling parent cannot create children")
	check("parent_cancel_requested", ParentCreateChildGuard(Running, true), 409, "CONFLICT", "a terminal or cancelling parent cannot create children")
	if err := ParentCreateChildGuard(Running, false); err != nil {
		t.Errorf("ParentCreateChildGuard(running,false) = %v; Python-verified nil", err)
	}
	check("recover_terminal", RecoverStateGuard(Succeeded, map[string]any{}), 409, "CONFLICT", "run is terminal; create a new RunSpec referencing this result")
	check("recover_tool_unknown", RecoverStateGuard(Failed, map[string]any{"reason": "tool_outcome_unknown"}), 422, "TOOL_OUTCOME_UNKNOWN", "tool outcome is unknown; a reconciler must confirm before recovery")
	check("recover_registry", RecoverRegistryGuard(Succeeded), 409, "CONFLICT", "in-process terminal registry record; recovery requires a fresh process")
	if err := RecoverRegistryGuard(Running); err != nil {
		t.Errorf("RecoverRegistryGuard(running) = %v; Python-verified nil", err)
	}
}

func TestRecoverStateGuardResumableCrossLanguage(t *testing.T) {
	// Python-verified probe guards.resumable[*]: resumable_interrupted is
	// (state=='failed' AND truthy recovery['resumable']). A failed+resumable run
	// passes the terminal guard; failed+not-resumable raises CONFLICT (or
	// TOOL_OUTCOME_UNKNOWN when reason set).
	truthy := []any{true, 1, 1.0, "x"}
	falsy := []any{false, 0, 0.0, "", nil}
	for _, v := range truthy {
		if err := RecoverStateGuard(Failed, map[string]any{"resumable": v}); err != nil {
			t.Errorf("RecoverStateGuard(failed,resumable=%v) = %v; Python-verified nil", v, err)
		}
	}
	for _, v := range falsy {
		re := asError(t, RecoverStateGuard(Failed, map[string]any{"resumable": v}))
		if re.Code != "CONFLICT" {
			t.Errorf("RecoverStateGuard(failed,resumable=%v) code=%s; Python-verified CONFLICT", v, re.Code)
		}
	}
	// absent resumable key → falsy.
	if err := RecoverStateGuard(Failed, map[string]any{}); err == nil {
		t.Errorf("RecoverStateGuard(failed,{}) = nil; Python-verified CONFLICT")
	}
	// succeeded is terminal regardless of resumable.
	if err := RecoverStateGuard(Succeeded, map[string]any{"resumable": true}); err == nil {
		t.Errorf("RecoverStateGuard(succeeded,resumable) = nil; Python-verified CONFLICT")
	}
	// non-terminal states pass.
	for _, s := range []State{Queued, Running, WaitingApproval, Cancelling, Recovering} {
		if err := RecoverStateGuard(s, map[string]any{}); err != nil {
			t.Errorf("RecoverStateGuard(%s) = %v; Python-verified nil", s, err)
		}
	}
}

func TestCascadeAndWorkerCrossLanguage(t *testing.T) {
	// Cascade skip mirrors service.py cancel: terminal OR cancel_requested.
	if !CascadeSkipChild(Succeeded, false) || !CascadeSkipChild(Running, true) {
		t.Errorf("CascadeSkipChild terminal/cancel_requested should skip")
	}
	if CascadeSkipChild(Running, false) {
		t.Errorf("CascadeSkipChild(running,false) should not skip")
	}
	// Worker pre-start ordering (service.py _worker): terminal row skips FIRST,
	// then cancellation/cancel_requested finalizes cancelled, else proceed.
	if WorkerPreStart(Succeeded, true, true) != WorkerSkip {
		t.Errorf("WorkerPreStart terminal should skip even when cancel_requested")
	}
	if WorkerPreStart(Running, true, false) != WorkerFinalizeCancelled ||
		WorkerPreStart(Running, false, true) != WorkerFinalizeCancelled {
		t.Errorf("WorkerPreStart cancellation/cancel_requested should finalize cancelled")
	}
	if WorkerPreStart(Running, false, false) != WorkerProceed {
		t.Errorf("WorkerPreStart clean running should proceed")
	}
	// Grace expiry: only cancelling finalizes (events.md #4).
	if !GraceExpiredFinalize(Cancelling) || GraceExpiredFinalize(Running) || GraceExpiredFinalize(Cancelled) {
		t.Errorf("GraceExpiredFinalize should be true only for cancelling")
	}
	// Restart recovery selects every non-terminal row (terminal_members pin).
	for s, term := range map[State]bool{Queued: false, Running: false, WaitingApproval: false,
		Cancelling: false, Recovering: false, Succeeded: true, Failed: true, Cancelled: true, Interrupted: false} {
		if got := RecoverInterruptedApplies(s); got != !term {
			t.Errorf("RecoverInterruptedApplies(%s) = %v; Python-verified %v", s, got, !term)
		}
	}
}

func TestUnknownStateDivergence(t *testing.T) {
	// Documented divergence: Go State is a string, so an unknown `from` returns a
	// plain error (Python's closed RunState enum makes KeyError unreachable).
	if err := ValidateTransition(State("bogus"), Running); err == nil {
		t.Errorf("ValidateTransition(bogus,running) should error like Python KeyError")
	}
	// recovering is repository-only: absent from the registry table.
	if err := ValidateTransition(Recovering, Running); err == nil {
		t.Errorf("ValidateTransition(recovering,running) should error (not in registry table)")
	}
	if err := ValidateTransition(Running, Recovering); err == nil {
		t.Errorf("ValidateTransition(running,recovering) should be illegal (not a registry target)")
	}
	if AllowedTargets(State("bogus")) != nil {
		t.Errorf("AllowedTargets(bogus) should be nil")
	}
}
