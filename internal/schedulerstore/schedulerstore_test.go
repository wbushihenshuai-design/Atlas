package schedulerstore

// Cross-language alignment: every "Python-verified" value below was produced by
// running the REAL services/scheduler/repository.py + models.py on CPython
// 3.12.10 (win32) from the repo root via
// internal/schedulerstore/testdata/probe_schedulerstore.py (output captured in
// probe_schedulerstore.out.jsonl; two consecutive runs byte-match), with no
// source modification. The probe drives a real SchedulerRepository on a
// throwaway ":memory:" SQLite db with repository.time frozen to
// 1767323045.123 (2026-01-02T03:04:05.123Z) and new_id replaced by a
// deterministic counter; occurrence rows are inserted directly, then the real
// methods produce the pinned outputs. TestTransitionMatrixReplay additionally
// replays ALL 182 state×cancel×method cases from the capture.
//
// Mirrored quirks pinned here (documented in the package doc, not "fixed"):
// complete_waiting(succeeded=True) stores error_message='' while succeed()
// stores NULL; request_cancel on interrupted leaves cancel_requested
// unchanged; retry does not reset started_at (claim COALESCEs to the original
// start); enqueue_due re-emits occurrence.queued for a non-queued existing row;
// SQLite negative LIMIT means "no upper bound".

import (
	"encoding/json"
	"errors"
	"math"
	"os"
	"reflect"
	"strings"
	"testing"
)

const (
	baseTS    = 1767225600.0 // 2026-01-01T00:00:00Z (probe BASE)
	frozenTS  = 1767323045.123
	frozenISO = "2026-01-02T03:04:05.123000Z"
	devWS     = "ws_00000000-0000-7000-8000-000000000000"
	devSvc    = "svc_00000000-0000-7000-8000-000000000000"
)

func sp(s string) *string   { return &s }
func fp(f float64) *float64 { return &f }
func ip(i int64) *int64     { return &i }

// mkOcc mirrors the probe's transition-matrix row construction.
func mkOcc(state string, cancel bool) Occurrence {
	o := Occurrence{
		OccurrenceID: "occ_x", ScheduleID: "sch_0001", ScheduledFor: baseTS + 1,
		State: state, Attempt: 1, CancelRequested: cancel,
		CreatedAt: baseTS, UpdatedAt: baseTS, RequestID: sp("req_fixed"),
	}
	if state != Queued {
		o.StartedAt = fp(baseTS + 1)
	}
	if state == Succeeded || state == Failed || state == Cancelled || state == Interrupted {
		o.FinishedAt = fp(baseTS + 2)
	}
	return o
}

func asError(t *testing.T, err error) *Error {
	t.Helper()
	var se *Error
	if !errors.As(err, &se) {
		t.Fatalf("expected *schedulerstore.Error, got %T: %v", err, err)
	}
	return se
}

func checkEvent(t *testing.T, ev *EventPlan, wantType string, wantPayload []KV) {
	t.Helper()
	if ev == nil {
		if wantType != "" {
			t.Errorf("event = nil; Python-verified %q", wantType)
		}
		return
	}
	if wantType == "" {
		t.Errorf("event = %q; Python-verified none", ev.Type)
		return
	}
	if ev.Type != wantType || !reflect.DeepEqual(ev.Payload, wantPayload) {
		t.Errorf("event = %q %v; Python-verified %q %v", ev.Type, ev.Payload, wantType, wantPayload)
	}
}

func TestStatesCrossLanguage(t *testing.T) {
	// Python-verified probe base: TERMINAL_STATES + OccurrenceState values.
	for _, s := range []string{"cancelled", "failed", "succeeded"} {
		if !Terminal(s) {
			t.Errorf("Terminal(%q) = false; Python-verified true", s)
		}
	}
	for _, s := range []string{"queued", "running", "waiting", "interrupted"} {
		if Terminal(s) {
			t.Errorf("Terminal(%q) = true; Python-verified false", s)
		}
	}
	for _, s := range []string{"queued", "running", "waiting", "succeeded", "failed", "cancelled", "interrupted"} {
		if !ValidState(s) {
			t.Errorf("ValidState(%q) = false; Python-verified true", s)
		}
	}
	for _, s := range []string{"bogus", "RUNNING", ""} {
		if ValidState(s) {
			t.Errorf("ValidState(%q) = true; Python-verified false", s)
		}
	}
}

func TestValidateJobOutcomeCrossLanguage(t *testing.T) {
	// Python-verified probe job_outcome[*]: exact ValueError text.
	cases := []struct {
		state, errorText, want string
	}{
		{"succeeded", "", ""}, {"succeeded", "boom", ""},
		{"failed", "", "failed outcome requires an error"}, {"failed", "boom", ""},
		{"waiting", "", ""}, {"waiting", "boom", ""},
		{"queued", "", "job outcome must be succeeded, failed or waiting"},
		{"queued", "boom", "job outcome must be succeeded, failed or waiting"},
		{"running", "", "job outcome must be succeeded, failed or waiting"},
		{"running", "boom", "job outcome must be succeeded, failed or waiting"},
		{"cancelled", "", "job outcome must be succeeded, failed or waiting"},
		{"cancelled", "boom", "job outcome must be succeeded, failed or waiting"},
		{"interrupted", "", "job outcome must be succeeded, failed or waiting"},
		{"interrupted", "boom", "job outcome must be succeeded, failed or waiting"},
		{"", "", "job outcome must be succeeded, failed or waiting"},
		{"", "boom", "job outcome must be succeeded, failed or waiting"},
	}
	for _, tc := range cases {
		err := ValidateJobOutcome(tc.state, tc.errorText)
		if tc.want == "" {
			if err != nil {
				t.Errorf("ValidateJobOutcome(%q,%q) = %v; Python-verified ok", tc.state, tc.errorText, err)
			}
			continue
		}
		if err == nil || err.Error() != tc.want {
			t.Errorf("ValidateJobOutcome(%q,%q) = %v; Python-verified %q", tc.state, tc.errorText, err, tc.want)
		}
	}
}

func TestFinishRunningCrossLanguage(t *testing.T) {
	// Python-verified probe transitions[running|0|succeed] etc.
	o := mkOcc(Running, false)
	changed, ev := Succeed(&o, 1, "out", frozenTS)
	if !changed || o.State != Succeeded || o.Output != "out" || o.ErrorCode != nil || o.ErrorMessage != nil ||
		o.FinishedAt == nil || *o.FinishedAt != frozenTS || o.UpdatedAt != frozenTS ||
		o.StartedAt == nil || *o.StartedAt != baseTS+1 {
		t.Errorf("Succeed row = %+v; Python-verified succeeded/out/NULL/NULL/finished=%v", o, frozenTS)
	}
	checkEvent(t, ev, "schedule.occurrence.succeeded", []KV{{"attempt", int64(1)}, {"error_code", nil}})

	o = mkOcc(Running, true) // cancel_requested=1 blocks succeeded/failed
	if changed, ev = Succeed(&o, 1, "out", frozenTS); changed || ev != nil || o.State != Running {
		t.Errorf("Succeed(cancel=1) changed=%v; Python-verified false", changed)
	}
	o = mkOcc(Running, false)
	if changed, _ = Succeed(&o, 2, "out", frozenTS); changed {
		t.Error("Succeed stale attempt changed=true; Python-verified false")
	}
	o = mkOcc(Queued, false)
	if changed, _ = Succeed(&o, 1, "out", frozenTS); changed {
		t.Error("Succeed on queued changed=true; Python-verified false")
	}

	o = mkOcc(Running, false)
	changed, ev = Fail(&o, 1, "JOB_FAILED", "boom", frozenTS)
	if !changed || o.State != Failed || o.Output != "" || o.ErrorCode == nil || *o.ErrorCode != "JOB_FAILED" ||
		o.ErrorMessage == nil || *o.ErrorMessage != "boom" {
		t.Errorf("Fail row = %+v; Python-verified failed/JOB_FAILED/boom", o)
	}
	checkEvent(t, ev, "schedule.occurrence.failed", []KV{{"attempt", int64(1)}, {"error_code", "JOB_FAILED"}})

	o = mkOcc(Running, true) // cancelled target IGNORES cancel_requested
	changed, ev = MarkCancelled(&o, 1, frozenTS)
	if !changed || o.State != Cancelled || !o.CancelRequested || o.ErrorCode == nil || *o.ErrorCode != "CANCELLED" ||
		o.ErrorMessage == nil || *o.ErrorMessage != "cancellation requested" {
		t.Errorf("MarkCancelled(cancel=1) row = %+v; Python-verified cancelled", o)
	}
	checkEvent(t, ev, "schedule.occurrence.cancelled", []KV{{"attempt", int64(1)}, {"error_code", "CANCELLED"}})
}

func TestMarkWaitingCrossLanguage(t *testing.T) {
	// Python-verified probe transitions[running|0|mark_waiting]: no finished_at write.
	o := mkOcc(Running, false)
	changed, ev := MarkWaiting(&o, 1, "partial", frozenTS)
	if !changed || o.State != Waiting || o.Output != "partial" || o.FinishedAt != nil || o.UpdatedAt != frozenTS {
		t.Errorf("MarkWaiting row = %+v; Python-verified waiting/partial/finished NULL", o)
	}
	checkEvent(t, ev, "schedule.occurrence.waiting", []KV{{"attempt", int64(1)}})
	o = mkOcc(Running, true)
	if changed, _ = MarkWaiting(&o, 1, "partial", frozenTS); changed {
		t.Error("MarkWaiting(cancel=1) changed=true; Python-verified false")
	}
	o = mkOcc(Waiting, false)
	if changed, _ = MarkWaiting(&o, 1, "partial", frozenTS); changed {
		t.Error("MarkWaiting on waiting changed=true; Python-verified false")
	}
}

func TestCompleteWaitingCrossLanguage(t *testing.T) {
	// Python-verified probe transitions[waiting|0|complete_ok]: error_message=''
	// (empty STRING, not NULL) on success — distinct from succeed()'s NULL.
	o := mkOcc(Waiting, false)
	changed, ev, err := CompleteWaiting(&o, 1, true, "done", "", frozenTS)
	if err != nil || !changed || o.State != Succeeded || o.Output != "done" || o.ErrorCode != nil ||
		o.ErrorMessage == nil || *o.ErrorMessage != "" || o.FinishedAt == nil || *o.FinishedAt != frozenTS {
		t.Errorf("CompleteWaiting(ok) row = %+v err=%v; Python-verified succeeded/done/NULL/''", o, err)
	}
	checkEvent(t, ev, "schedule.occurrence.succeeded", []KV{{"attempt", int64(1)}, {"from", "waiting"}})

	o = mkOcc(Waiting, false)
	changed, ev, err = CompleteWaiting(&o, 1, false, "", "late boom", frozenTS)
	if err != nil || !changed || o.State != Failed || o.ErrorCode == nil || *o.ErrorCode != "JOB_FAILED" ||
		o.ErrorMessage == nil || *o.ErrorMessage != "late boom" {
		t.Errorf("CompleteWaiting(fail) row = %+v err=%v; Python-verified failed/JOB_FAILED/late boom", o, err)
	}
	checkEvent(t, ev, "schedule.occurrence.failed", []KV{{"attempt", int64(1)}, {"from", "waiting"}})

	// ValueError guard fires BEFORE the state guard (even on a queued row).
	o = mkOcc(Queued, false)
	changed, _, err = CompleteWaiting(&o, 1, false, "", "", frozenTS)
	if changed || err == nil || err.Error() != "failed waiting completion requires an error" || o.State != Queued {
		t.Errorf("CompleteWaiting(noerr) = %v,%v; Python-verified ValueError on unchanged queued row", changed, err)
	}
	o = mkOcc(Waiting, true)
	if changed, _, _ = CompleteWaiting(&o, 1, true, "done", "", frozenTS); changed {
		t.Error("CompleteWaiting(cancel=1) changed=true; Python-verified false")
	}
}

func TestRequestCancelCrossLanguage(t *testing.T) {
	// Python-verified probe transitions[*|*|request_cancel].
	o := mkOcc(Queued, false)
	ev, err := RequestCancel(&o, "stop now", frozenTS)
	if err != nil || o.State != Cancelled || !o.CancelRequested || o.ErrorCode == nil || *o.ErrorCode != "CANCELLED" ||
		o.ErrorMessage == nil || *o.ErrorMessage != "stop now" || o.FinishedAt == nil || *o.FinishedAt != frozenTS {
		t.Errorf("RequestCancel(queued) row = %+v err=%v; Python-verified cancelled+cancel_requested", o, err)
	}
	checkEvent(t, ev, "schedule.occurrence.cancelled", []KV{{"reason", "stop now"}})

	o = mkOcc(Running, false)
	ev, err = RequestCancel(&o, "stop now", frozenTS)
	if err != nil || o.State != Running || !o.CancelRequested || o.FinishedAt != nil || o.UpdatedAt != frozenTS {
		t.Errorf("RequestCancel(running) row = %+v; Python-verified running+cancel_requested only", o)
	}
	checkEvent(t, ev, "schedule.occurrence.cancel_requested", []KV{{"reason", "stop now"}})

	o = mkOcc(Interrupted, false)
	ev, err = RequestCancel(&o, "stop now", frozenTS)
	if err != nil || o.State != Cancelled || o.CancelRequested || o.ErrorCode == nil || *o.ErrorCode != "CANCELLED" {
		t.Errorf("RequestCancel(interrupted) row = %+v; Python-verified cancelled, cancel_requested UNCHANGED (false)", o)
	}
	checkEvent(t, ev, "schedule.occurrence.cancelled", []KV{{"reason", "stop now"}})

	o = mkOcc(Waiting, false)
	ev, err = RequestCancel(&o, "stop now", frozenTS)
	if err != nil || o.State != Cancelled || !o.CancelRequested {
		t.Errorf("RequestCancel(waiting) row = %+v; Python-verified cancelled+cancel_requested", o)
	}
	checkEvent(t, ev, "schedule.occurrence.cancelled", []KV{{"reason", "stop now"}})

	for _, state := range []string{Succeeded, Failed, Cancelled} {
		o = mkOcc(state, false)
		_, err = RequestCancel(&o, "stop now", frozenTS)
		se := asError(t, err)
		if se.Code != "OCCURRENCE_NOT_CANCELLABLE" || se.Message != "occurrence is "+state {
			t.Errorf("RequestCancel(%s) = %v; Python-verified OCCURRENCE_NOT_CANCELLABLE 'occurrence is %s'", state, err, state)
		}
		if se.HTTPStatus() != 409 {
			t.Errorf("HTTPStatus = %d; router maps non-NOT_FOUND SchedulerError to 409", se.HTTPStatus())
		}
	}
}

func TestRetryCrossLanguage(t *testing.T) {
	// Python-verified probe transitions[failed|0|retry]: started_at NOT reset.
	for _, state := range []string{Failed, Cancelled, Interrupted} {
		o := mkOcc(state, true)
		ev, err := Retry(&o, frozenTS)
		if err != nil || o.State != Queued || o.Attempt != 2 || o.CancelRequested || o.Output != "" ||
			o.ErrorCode != nil || o.ErrorMessage != nil || o.FinishedAt != nil || o.UpdatedAt != frozenTS ||
			o.StartedAt == nil || *o.StartedAt != baseTS+1 {
			t.Errorf("Retry(%s) row = %+v err=%v; Python-verified queued/attempt2/started kept", state, o, err)
		}
		checkEvent(t, ev, "schedule.occurrence.queued", []KV{{"retry_attempt", int64(2)}})
	}
	for _, state := range []string{Queued, Running, Waiting, Succeeded} {
		o := mkOcc(state, false)
		_, err := Retry(&o, frozenTS)
		se := asError(t, err)
		if se.Code != "OCCURRENCE_NOT_RETRYABLE" || se.Message != "cannot retry "+state {
			t.Errorf("Retry(%s) = %v; Python-verified OCCURRENCE_NOT_RETRYABLE 'cannot retry %s'", state, err, state)
		}
	}
}

func TestMarkInterruptedCrossLanguage(t *testing.T) {
	// Python-verified probe transitions[running|0|interrupt_*].
	o := mkOcc(Running, false)
	changed, ev := MarkInterrupted(&o, nil, frozenTS)
	if !changed || o.State != Interrupted || o.ErrorCode == nil || *o.ErrorCode != "INTERRUPTED" ||
		o.ErrorMessage == nil || *o.ErrorMessage != "process restart" || o.FinishedAt == nil || *o.FinishedAt != frozenTS {
		t.Errorf("MarkInterrupted(any) row = %+v; Python-verified interrupted/INTERRUPTED/process restart", o)
	}
	checkEvent(t, ev, "schedule.occurrence.interrupted", []KV{{"reason", "process restart"}})

	o = mkOcc(Running, true) // cancel_requested is NOT checked
	if changed, _ = MarkInterrupted(&o, ip(1), frozenTS); !changed || o.State != Interrupted {
		t.Error("MarkInterrupted(cancel=1, match) changed=false; Python-verified true")
	}
	o = mkOcc(Running, false)
	if changed, _ = MarkInterrupted(&o, ip(2), frozenTS); changed || o.State != Running {
		t.Error("MarkInterrupted mismatch changed=true; Python-verified false")
	}
	o = mkOcc(Queued, false)
	if changed, _ = MarkInterrupted(&o, nil, frozenTS); changed {
		t.Error("MarkInterrupted on queued changed=true; Python-verified false")
	}
}

func TestClaimCrossLanguage(t *testing.T) {
	// Python-verified probe claim: ordering (scheduled_for, occurrence_id),
	// cancel_requested/running skips, COALESCE(started_at, now), negative LIMIT.
	rows := []Occurrence{
		{OccurrenceID: "occ_b", ScheduleID: "sch_0001", ScheduledFor: baseTS + 10, State: Queued, Attempt: 1},
		{OccurrenceID: "occ_z", ScheduleID: "sch_0004", ScheduledFor: baseTS + 5, State: Queued, Attempt: 1},
		{OccurrenceID: "occ_a", ScheduleID: "sch_0001", ScheduledFor: baseTS + 5, State: Queued, Attempt: 1},
		{OccurrenceID: "occ_m", ScheduleID: "sch_0001", ScheduledFor: baseTS + 20, State: Queued, Attempt: 1, CancelRequested: true},
		{OccurrenceID: "occ_run", ScheduleID: "sch_0001", ScheduledFor: baseTS + 1, State: Running, Attempt: 1, StartedAt: fp(baseTS)},
		{OccurrenceID: "occ_keep", ScheduleID: "sch_0001", ScheduledFor: baseTS + 30, State: Queued, Attempt: 1, StartedAt: fp(baseTS + 7)},
	}
	ids := func(os []Occurrence) []string {
		out := []string{}
		for _, o := range os {
			out = append(out, o.OccurrenceID)
		}
		return out
	}
	if got := ids(ClaimOrder(rows, 0)); len(got) != 0 {
		t.Errorf("ClaimOrder(0) = %v; Python-verified []", got)
	}
	if got := ids(ClaimOrder(rows, 2)); !reflect.DeepEqual(got, []string{"occ_a", "occ_z"}) {
		t.Errorf("ClaimOrder(2) = %v; Python-verified [occ_a occ_z]", got)
	}
	// SELECT mirrors WHERE state='queued' ONLY — cancel_requested rows are
	// selected, then rejected by the per-row UPDATE guard (ClaimQueued).
	if got := ids(ClaimOrder(rows, 100)); !reflect.DeepEqual(got, []string{"occ_a", "occ_z", "occ_b", "occ_m", "occ_keep"}) {
		t.Errorf("ClaimOrder(100) = %v; Python-verified SELECT includes cancel_requested row occ_m", got)
	}
	// Probe sequence: limit2 claimed occ_a/occ_z first; limit100 then claims the
	// remaining eligible rows → [occ_b occ_keep] (occ_m blocked by the UPDATE).
	claimed := []string{}
	for _, o := range ClaimOrder(rows, 2) {
		oc := o
		if ok, _ := ClaimQueued(&oc, frozenTS); ok {
			claimed = append(claimed, oc.OccurrenceID)
		}
	}
	if !reflect.DeepEqual(claimed, []string{"occ_a", "occ_z"}) {
		t.Errorf("claim limit2 = %v; Python-verified [occ_a occ_z]", claimed)
	}
	for i := range rows {
		if rows[i].OccurrenceID == "occ_a" || rows[i].OccurrenceID == "occ_z" {
			rows[i].State = Running
		}
	}
	claimed = []string{}
	for _, o := range ClaimOrder(rows, 100) {
		oc := o
		if ok, _ := ClaimQueued(&oc, frozenTS); ok {
			claimed = append(claimed, oc.OccurrenceID)
		}
	}
	if !reflect.DeepEqual(claimed, []string{"occ_b", "occ_keep"}) {
		t.Errorf("claim limit100 = %v; Python-verified [occ_b occ_keep]", claimed)
	}
	for _, limit := range []int{-1, -2} {
		fresh := []Occurrence{
			{OccurrenceID: "occ_x", ScheduledFor: baseTS + 1, State: Queued},
			{OccurrenceID: "occ_y", ScheduledFor: baseTS + 2, State: Queued},
		}
		if got := ids(ClaimOrder(fresh, limit)); !reflect.DeepEqual(got, []string{"occ_x", "occ_y"}) {
			t.Errorf("ClaimOrder(%d) = %v; Python-verified all queued (SQLite negative LIMIT = unbounded)", limit, got)
		}
	}
	// claim transition: fresh start vs COALESCE keep (fresh rows — the probe
	// sequence above already mutated the shared slice)
	o := Occurrence{OccurrenceID: "occ_a", ScheduledFor: baseTS + 5, State: Queued, Attempt: 1}
	changed, ev := ClaimQueued(&o, frozenTS)
	if !changed || o.State != Running || o.StartedAt == nil || *o.StartedAt != frozenTS || o.FinishedAt != nil || o.UpdatedAt != frozenTS {
		t.Errorf("ClaimQueued(occ_a) row = %+v; Python-verified running/started=%v", o, frozenTS)
	}
	checkEvent(t, ev, "schedule.occurrence.started", []KV{{"attempt", int64(1)}})
	o = Occurrence{OccurrenceID: "occ_keep", ScheduledFor: baseTS + 30, State: Queued, Attempt: 1, StartedAt: fp(baseTS + 7)}
	changed, _ = ClaimQueued(&o, frozenTS)
	if !changed || o.StartedAt == nil || *o.StartedAt != baseTS+7 {
		t.Errorf("ClaimQueued(occ_keep) started_at = %v; Python-verified %v (COALESCE)", o.StartedAt, baseTS+7)
	}
	o = Occurrence{OccurrenceID: "occ_m", ScheduledFor: baseTS + 20, State: Queued, Attempt: 1, CancelRequested: true}
	if changed, _ = ClaimQueued(&o, frozenTS); changed {
		t.Error("ClaimQueued(cancel_requested) changed=true; Python-verified false")
	}
	// retry → claim flow: attempt 2, ORIGINAL started_at, finished_at NULL
	o = mkOcc(Running, false)
	Fail(&o, 1, "JOB_FAILED", "boom", frozenTS)
	if _, err := Retry(&o, frozenTS); err != nil {
		t.Fatal(err)
	}
	changed, _ = ClaimQueued(&o, frozenTS)
	if !changed || o.Attempt != 2 || o.StartedAt == nil || *o.StartedAt != baseTS+1 || o.FinishedAt != nil {
		t.Errorf("retry→claim row = %+v; Python-verified attempt2/started=%v/finished NULL", o, baseTS+1)
	}
}

func intervalSpec() Spec {
	return Spec{Name: "n", Handler: "h", Kind: "interval", TimezoneName: "UTC", IntervalSeconds: 60, TimeoutSeconds: 30}
}

func TestEnqueueDueCrossLanguage(t *testing.T) {
	// Python-verified probe enqueue: interval 60, next_run BASE, now BASE+180
	// → count 4, latest BASE+180, first_future BASE+240, coalesced 3.
	now := baseTS + 180
	base := EnqueueDueInput{
		ScheduleID: "sch_0001", Spec: intervalSpec(), Enabled: true, NextRunAt: baseTS, Now: now,
		NewOccurrenceID: "occ_0004", NewRequestID: "req_0005",
	}

	res, err := EnqueueDue(base)
	if err != nil || !res.Planned || !res.Inserted || res.DueCount != 4 || res.Coalesced != 3 ||
		!res.AutomaticBackfill || res.NextRunAt != baseTS+240 {
		t.Fatalf("EnqueueDue(poll) = %+v,%v; Python-verified count4/coal3/backfill/next BASE+240", res, err)
	}
	o := res.Occurrence
	if o.OccurrenceID != "occ_0004" || o.State != Queued || o.ScheduledFor != baseTS+180 || o.Attempt != 1 ||
		o.ErrorCode != nil || o.ErrorMessage != nil || o.CreatedAt != now || o.UpdatedAt != now ||
		o.RequestID == nil || *o.RequestID != "req_0005" {
		t.Errorf("enqueue occurrence = %+v; Python-verified fresh queued row", o)
	}
	checkEvent(t, res.Event, "schedule.occurrence.queued",
		[]KV{{"scheduled_at", "2026-01-01T00:03:00Z"}, {"due_count", 4}, {"coalesced", 3}, {"recovery", false}})

	in := base
	in.Recovery = true
	res, err = EnqueueDue(in)
	if err != nil || res.AutomaticBackfill || res.Occurrence.State != Cancelled ||
		res.Occurrence.ErrorCode == nil || *res.Occurrence.ErrorCode != "MISSED_SIDE_EFFECT" ||
		res.Occurrence.ErrorMessage == nil ||
		*res.Occurrence.ErrorMessage != "skipped 4 missed side-effecting occurrence(s); no automatic backfill" {
		t.Fatalf("EnqueueDue(recover side-effect) = %+v,%v; Python-verified cancelled/MISSED_SIDE_EFFECT", res, err)
	}
	checkEvent(t, res.Event, "schedule.missed.skipped",
		[]KV{{"due_count", 4}, {"coalesced", 3}, {"reason", "MISSED_SIDE_EFFECT"}})

	in = base
	in.Recovery, in.ReadOnly = true, true
	res, _ = EnqueueDue(in)
	if res.Occurrence.State != Queued || !res.AutomaticBackfill {
		t.Errorf("EnqueueDue(recover read-only) state=%s; Python-verified queued (G0 backfill once)", res.Occurrence.State)
	}
	checkEvent(t, res.Event, "schedule.occurrence.queued",
		[]KV{{"scheduled_at", "2026-01-01T00:03:00Z"}, {"due_count", 4}, {"coalesced", 3}, {"recovery", true}})

	// once: count 1, first_future = +Inf
	in = base
	in.Spec = Spec{Name: "n", Handler: "h", Kind: "once", TimezoneName: "UTC", OnceAt: "2026-01-01T00:00:00Z", TimeoutSeconds: 30}
	res, err = EnqueueDue(in)
	if err != nil || res.DueCount != 1 || res.Coalesced != 0 || !math.IsInf(res.NextRunAt, 1) {
		t.Errorf("EnqueueDue(once) = %+v,%v; Python-verified count1/coal0/next +Inf", res, err)
	}
	checkEvent(t, res.Event, "schedule.occurrence.queued",
		[]KV{{"scheduled_at", "2026-01-01T00:00:00Z"}, {"due_count", 1}, {"coalesced", 0}, {"recovery", false}})

	// nothing due / disabled → None, next_run_at NOT advanced
	in = base
	in.NextRunAt = baseTS + 100
	in.Now = baseTS
	res, _ = EnqueueDue(in)
	if res.Planned || res.Event != nil {
		t.Errorf("EnqueueDue(nothing due) = %+v; Python-verified None", res)
	}
	in = base
	in.Enabled = false
	res, _ = EnqueueDue(in)
	if res.Planned {
		t.Error("EnqueueDue(disabled) planned=true; Python-verified None")
	}
	in = base
	in.Enabled = true

	// cron missed range > 10000 → MISSED_RANGE_TOO_LARGE (real due_plan)
	in.Spec = Spec{Name: "n", Handler: "h", Kind: "cron", TimezoneName: "UTC", Cron: "* * * * *", TimeoutSeconds: 30}
	in.Now = baseTS + 10001*60
	_, err = EnqueueDue(in)
	se := asError(t, err)
	if se.Code != "MISSED_RANGE_TOO_LARGE" || se.Message != "move start_at forward before recovering this cron" {
		t.Errorf("EnqueueDue(cron too large) = %v; Python-verified MISSED_RANGE_TOO_LARGE", err)
	}
}

func TestEnqueueDueExistingCrossLanguage(t *testing.T) {
	// Python-verified probe enqueue[existing_*]: the full 4×2×2 matrix.
	now := baseTS + 180
	queuedPayload := []KV{{"scheduled_at", "2026-01-01T00:03:00Z"}, {"due_count", 4}, {"coalesced", 3}}
	missedPayload := []KV{{"due_count", 4}, {"coalesced", 3}, {"reason", "MISSED_SIDE_EFFECT"}}
	cases := []struct {
		state               string
		recovery, readOnly  bool
		wantEvent           string // "" = no event
		wantCancelled       bool
		wantState           string
		wantFinishedUpdated bool // finished_at=updated_at=now when cancelled
	}{
		{Queued, false, false, "", false, Queued, false},
		{Queued, false, true, "", false, Queued, false},
		{Queued, true, false, "schedule.missed.skipped", true, Cancelled, true},
		{Queued, true, true, "", false, Queued, false},
		{Running, false, false, "schedule.occurrence.queued", false, Running, false},
		{Running, false, true, "schedule.occurrence.queued", false, Running, false},
		{Running, true, false, "schedule.missed.skipped", false, Running, false},
		{Running, true, true, "schedule.occurrence.queued", false, Running, false},
		{Succeeded, false, false, "schedule.occurrence.queued", false, Succeeded, false},
		{Succeeded, false, true, "schedule.occurrence.queued", false, Succeeded, false},
		{Succeeded, true, false, "schedule.missed.skipped", false, Succeeded, false},
		{Succeeded, true, true, "schedule.occurrence.queued", false, Succeeded, false},
		{Cancelled, false, false, "schedule.occurrence.queued", false, Cancelled, false},
		{Cancelled, false, true, "schedule.occurrence.queued", false, Cancelled, false},
		{Cancelled, true, false, "schedule.missed.skipped", false, Cancelled, false},
		{Cancelled, true, true, "schedule.occurrence.queued", false, Cancelled, false},
	}
	for _, tc := range cases {
		existing := mkOcc(tc.state, false)
		existing.OccurrenceID = "occ_existing"
		existing.ScheduledFor = baseTS + 180
		existing.CreatedAt, existing.UpdatedAt = baseTS, baseTS
		in := EnqueueDueInput{
			ScheduleID: "sch_0001", Spec: intervalSpec(), ReadOnly: tc.readOnly, Enabled: true,
			NextRunAt: baseTS, Now: now, Recovery: tc.recovery, Existing: &existing,
		}
		res, err := EnqueueDue(in)
		if err != nil || !res.Planned || res.Inserted || res.CancelledExisting != tc.wantCancelled ||
			res.Occurrence.State != tc.wantState || res.NextRunAt != baseTS+240 {
			t.Errorf("existing %s r=%v ro=%v = %+v,%v; Python-verified state %s cancelled=%v",
				tc.state, tc.recovery, tc.readOnly, res, err, tc.wantState, tc.wantCancelled)
			continue
		}
		if tc.wantFinishedUpdated {
			if res.Occurrence.FinishedAt == nil || *res.Occurrence.FinishedAt != now || res.Occurrence.UpdatedAt != now ||
				res.Occurrence.ErrorCode == nil || *res.Occurrence.ErrorCode != "MISSED_SIDE_EFFECT" {
				t.Errorf("existing %s recovery cancel fields = %+v; Python-verified finished/updated=now", tc.state, res.Occurrence)
			}
		} else if res.Occurrence.UpdatedAt != baseTS {
			t.Errorf("existing %s updated_at = %v; Python-verified unchanged BASE", tc.state, res.Occurrence.UpdatedAt)
		}
		switch tc.wantEvent {
		case "":
			checkEvent(t, res.Event, "", nil)
		case "schedule.missed.skipped":
			checkEvent(t, res.Event, tc.wantEvent, missedPayload)
		default:
			checkEvent(t, res.Event, tc.wantEvent, append(append([]KV{}, queuedPayload...), KV{"recovery", tc.recovery}))
		}
	}
}

func TestTriggerCrossLanguage(t *testing.T) {
	// Python-verified probe trigger: ON CONFLICT DO NOTHING, event only on insert.
	now := baseTS + 50
	o, inserted, ev, err := Trigger(nil, "sch_0001", now, "occ_0004", "req_0005")
	if err != nil || !inserted || o.OccurrenceID != "occ_0004" || o.State != Queued || o.ScheduledFor != now ||
		o.Attempt != 1 || o.Output != "" || o.CancelRequested || o.CreatedAt != now || o.UpdatedAt != now ||
		o.RequestID == nil || *o.RequestID != "req_0005" {
		t.Fatalf("Trigger(new) = %+v,%v,%v; Python-verified fresh queued row at now", o, inserted, err)
	}
	checkEvent(t, ev, "schedule.occurrence.queued", []KV{{"scheduled_at", "2026-01-01T00:00:50Z"}, {"trigger", true}})
	o2, inserted2, ev2, err := Trigger(&o, "sch_0001", now, "occ_unused", "req_unused")
	if err != nil || inserted2 || ev2 != nil || o2.OccurrenceID != "occ_0004" {
		t.Errorf("Trigger(existing) = %v,%v; Python-verified same row, no event", inserted2, ev2)
	}
}

func TestCancelMissedQueuedCrossLanguage(t *testing.T) {
	// Python-verified probe cancel_missed: only side-effecting queued rows cancel.
	o := mkOcc(Queued, false)
	changed, ev := CancelMissedQueued(&o, false, false, frozenTS)
	if !changed || o.State != Cancelled || o.ErrorCode == nil || *o.ErrorCode != "MISSED_SIDE_EFFECT" ||
		o.ErrorMessage == nil ||
		*o.ErrorMessage != "queued side-effecting occurrence missed across restart; no automatic backfill" ||
		o.FinishedAt == nil || *o.FinishedAt != frozenTS {
		t.Errorf("CancelMissedQueued row = %+v; Python-verified cancelled/MISSED_SIDE_EFFECT", o)
	}
	checkEvent(t, ev, "schedule.occurrence.cancelled", []KV{{"reason", "MISSED_SIDE_EFFECT"}, {"phase", "recovery"}})
	o = mkOcc(Queued, false)
	if changed, _ = CancelMissedQueued(&o, false, true, frozenTS); changed || o.State != Queued {
		t.Error("CancelMissedQueued(read_only) changed=true; Python-verified skipped")
	}
	o = mkOcc(Queued, false)
	if changed, _ = CancelMissedQueued(&o, true, false, frozenTS); changed || o.State != Queued {
		t.Error("CancelMissedQueued(missing schedule) changed=true; Python-verified skipped")
	}
	o = mkOcc(Running, false)
	if changed, _ = CancelMissedQueued(&o, false, false, frozenTS); changed {
		t.Error("CancelMissedQueued(running) changed=true; Python-verified skipped")
	}
}

func mkEvents() []EventRow {
	// Python-verified probe outbox rowid_order (insertion order).
	return []EventRow{
		{EventID: "evt_0002", ScheduleID: "sch_0001", OccurrenceID: nil, CreatedAt: frozenTS},
		{EventID: "evt_0005", ScheduleID: "sch_0004", OccurrenceID: nil, CreatedAt: frozenTS},
		{EventID: "evt_0007", ScheduleID: "sch_0001", OccurrenceID: sp("occ_o1"), CreatedAt: frozenTS},
		{EventID: "evt_0008", ScheduleID: "sch_0004", OccurrenceID: nil, CreatedAt: frozenTS},
		{EventID: "evt_0010", ScheduleID: "sch_0001", OccurrenceID: sp("occ_o2"), CreatedAt: frozenTS},
	}
}

func eventIDs(rows []EventRow) []string {
	out := []string{}
	for _, r := range rows {
		out = append(out, r.EventID)
	}
	return out
}

func TestListEventsCrossLanguage(t *testing.T) {
	rows := mkEvents()
	got, err := ListEvents(rows, "", "", false, 1000)
	if err != nil || !reflect.DeepEqual(eventIDs(got), []string{"evt_0002", "evt_0005", "evt_0007", "evt_0008", "evt_0010"}) {
		t.Errorf("ListEvents rowid order = %v,%v; Python-verified insertion order", eventIDs(got), err)
	}
	got, _ = ListEvents(rows, "sch_0001", "", false, 1000)
	if !reflect.DeepEqual(eventIDs(got), []string{"evt_0002", "evt_0007", "evt_0010"}) {
		t.Errorf("ListEvents by schedule = %v; Python-verified [evt_0002 evt_0007 evt_0010]", eventIDs(got))
	}
	got, _ = ListEvents(rows, "", "occ_o1", false, 1000)
	if !reflect.DeepEqual(eventIDs(got), []string{"evt_0007"}) {
		t.Errorf("ListEvents by occurrence = %v; Python-verified [evt_0007]", eventIDs(got))
	}
	got, _ = ListEvents(rows, "", "", false, 1)
	if !reflect.DeepEqual(eventIDs(got), []string{"evt_0002"}) {
		t.Errorf("ListEvents limit1 = %v; Python-verified [evt_0002]", eventIDs(got))
	}
	for _, limit := range []int{0, -1, 10001} {
		_, err := ListEvents(rows, "", "", false, limit)
		if err == nil || err.Error() != "limit must be between 1 and 10000" {
			t.Errorf("ListEvents(limit=%d) err = %v; Python-verified ValueError", limit, err)
		}
	}
}

func TestMarkPublishedCrossLanguage(t *testing.T) {
	// Python-verified probe outbox mark_*: idempotent, shared now, duplicates no-op.
	rows := mkEvents()
	if n := MarkPublished(rows, nil, frozenTS); n != 0 {
		t.Errorf("MarkPublished([]) = %d; Python-verified 0", n)
	}
	if n := MarkPublished(rows, []string{"evt_0002", "evt_0002", "evt_unknown"}, frozenTS); n != 1 {
		t.Errorf("MarkPublished([first,first,unknown]) = %d; Python-verified 1", n)
	}
	if n := MarkPublished(rows, []string{"evt_0002"}, frozenTS); n != 0 {
		t.Errorf("MarkPublished(already) = %d; Python-verified 0", n)
	}
	if n := MarkPublished(rows, []string{"evt_0005", "evt_0007", "evt_0008", "evt_0010"}, frozenTS); n != 4 {
		t.Errorf("MarkPublished(rest) = %d; Python-verified 4", n)
	}
	for _, r := range rows {
		if r.PublishedAt == nil || *r.PublishedAt != frozenTS {
			t.Errorf("published_at[%s] = %v; Python-verified all %v", r.EventID, r.PublishedAt, frozenTS)
		}
	}
	got, _ := ListEvents(rows, "", "", true, 1000)
	if len(got) != 0 {
		t.Errorf("unpublished after = %v; Python-verified []", eventIDs(got))
	}
}

func TestBuildEnvelopeCrossLanguage(t *testing.T) {
	// Python-verified probe outbox binding_* + lazy_request_id.
	in := EnvelopeInput{
		ScheduleID: "sch_0001", EventType: "schedule.created", Now: frozenTS,
		EventID: "evt_0002", NewRequestID: "req_0003",
		Payload: []KV{{"name", "n"}, {"kind", "interval"}, {"read_only", false}},
	}
	env, err := BuildEnvelope(in)
	if err != nil || env.WorkspaceID != devWS || env.PrincipalID != devSvc || env.OccurredAt != frozenISO ||
		env.RequestID != "req_0003" || env.NeedsOccurrenceRequestID {
		t.Errorf("BuildEnvelope(default) = %+v,%v; Python-verified LOCAL_DEV binding, fresh req, no row write", env, err)
	}
	in.ConfiguredWorkspaceID, in.ConfiguredPrincipalID = "ws_custom", "svc_custom"
	env, _ = BuildEnvelope(in)
	if env.WorkspaceID != "ws_custom" || env.PrincipalID != "svc_custom" {
		t.Errorf("BuildEnvelope(configured) = %s/%s; Python-verified ws_custom/svc_custom", env.WorkspaceID, env.PrincipalID)
	}
	in.SpecWorkspaceID, in.SpecPrincipalID = "ws_spec", "svc_spec"
	env, _ = BuildEnvelope(in)
	if env.WorkspaceID != "ws_spec" || env.PrincipalID != "svc_spec" {
		t.Errorf("BuildEnvelope(spec) = %s/%s; Python-verified ws_spec/svc_spec", env.WorkspaceID, env.PrincipalID)
	}
	// occurrence with request_id → reuse, no lazy write
	in.Occurrence = &Occurrence{RequestID: sp("req_fixed")}
	env, _ = BuildEnvelope(in)
	if env.RequestID != "req_fixed" || env.NeedsOccurrenceRequestID {
		t.Errorf("BuildEnvelope(existing req) = %+v; Python-verified reuse req_fixed", env)
	}
	// v1 row (NULL request_id) → generate + persist decision; '' is falsy too
	in.Occurrence = &Occurrence{RequestID: nil}
	env, _ = BuildEnvelope(in)
	if env.RequestID != "req_0003" || !env.NeedsOccurrenceRequestID {
		t.Errorf("BuildEnvelope(NULL req) = %+v; Python-verified lazy req_0003 + row write", env)
	}
	in.Occurrence = &Occurrence{RequestID: sp("")}
	env, _ = BuildEnvelope(in)
	if env.RequestID != "req_0003" || !env.NeedsOccurrenceRequestID {
		t.Errorf("BuildEnvelope('' req) = %+v; Python-verified '' is falsy → regenerate", env)
	}
}

func TestEnvelopeJSONCrossLanguage(t *testing.T) {
	// Python-verified probe outbox created_envelope_json / cancel_envelope_json:
	// byte-exact json.dumps(envelope, separators=(",",":")) with ensure_ascii=True.
	weirdName := "提醒 \"quoted\" \\ back\nline\ttab\b\f\r☕𝄞"
	env := Envelope{
		EventID: "evt_0002", RequestID: "req_0003", WorkspaceID: devWS, PrincipalID: devSvc,
		OccurredAt: frozenISO, Type: "schedule.created",
		Payload: []KV{{"name", weirdName}, {"kind", "interval"}, {"read_only", false}},
	}
	got, err := EnvelopeJSON(env)
	want := `{"event_id":"evt_0002","request_id":"req_0003","workspace_id":"ws_00000000-0000-7000-8000-000000000000","principal_id":"svc_00000000-0000-7000-8000-000000000000","run_id":null,"parent_run_id":null,"seq":0,"type":"schedule.created","schema_version":1,"occurred_at":"2026-01-02T03:04:05.123000Z","producer":"scheduler","persistence":"durable","payload":{"name":"\u63d0\u9192 \"quoted\" \\ back\nline\ttab\b\f\r\u2615\ud834\udd1e","kind":"interval","read_only":false}}`
	if err != nil || got != want {
		t.Errorf("EnvelopeJSON(created) =\n%s\nPython-verified:\n%s", got, want)
	}
	env2 := Envelope{
		EventID: "evt_0004", RequestID: "req_fixed", WorkspaceID: devWS, PrincipalID: devSvc,
		OccurredAt: frozenISO, Type: "schedule.occurrence.cancel_requested",
		Payload: []KV{{"reason", "取消 \"x\" \\ \n ☕"}},
	}
	got, err = EnvelopeJSON(env2)
	want = `{"event_id":"evt_0004","request_id":"req_fixed","workspace_id":"ws_00000000-0000-7000-8000-000000000000","principal_id":"svc_00000000-0000-7000-8000-000000000000","run_id":null,"parent_run_id":null,"seq":0,"type":"schedule.occurrence.cancel_requested","schema_version":1,"occurred_at":"2026-01-02T03:04:05.123000Z","producer":"scheduler","persistence":"durable","payload":{"reason":"\u53d6\u6d88 \"x\" \\ \n \u2615"}}`
	if err != nil || got != want {
		t.Errorf("EnvelopeJSON(cancel) =\n%s\nPython-verified:\n%s", got, want)
	}
	// Python-verified probe escape_pins: ensure_ascii edges (DEL, U+2028/29,
	// NUL/controls, astral surrogate pair, \b\f, quote/backslash, single quote).
	escapes := []struct{ in, want string }{
		{"\x7f", `{"reason":"\u007f"}`},
		{"\u2028\u2029", `{"reason":"\u2028\u2029"}`},
		{"\x00\x01\x1f", `{"reason":"\u0000\u0001\u001f"}`},
		{"𝄞", `{"reason":"\ud834\udd1e"}`},
		{"\b\f", `{"reason":"\b\f"}`},
		{"a\"b\\c", `{"reason":"a\"b\\c"}`},
		{"'", `{"reason":"'"}`},
	}
	for _, tc := range escapes {
		env := Envelope{Payload: []KV{{"reason", tc.in}}}
		got, err := EnvelopeJSON(env)
		wantSuffix := `"payload":` + tc.want + `}`
		if err != nil || !strings.HasSuffix(got, wantSuffix) {
			t.Errorf("EnvelopeJSON(escape %q) suffix = %q; Python-verified %q", tc.in, got, wantSuffix)
		}
	}
	// float payloads are not emitted by this owner → explicit error, not silent skew
	if _, err := EnvelopeJSON(Envelope{Payload: []KV{{"x", 1.5}}}); err == nil {
		t.Error("EnvelopeJSON(float) err = nil; documented limitation requires an error")
	}
}

func TestListOccurrencesCrossLanguage(t *testing.T) {
	// Python-verified probe list_occurrences: DESC scheduled_for, id tie-break.
	rows := []Occurrence{
		{OccurrenceID: "occ_a", ScheduleID: "sch_0001", ScheduledFor: baseTS + 5, State: Queued},
		{OccurrenceID: "occ_b", ScheduleID: "sch_0004", ScheduledFor: baseTS + 5, State: Running},
		{OccurrenceID: "occ_c", ScheduleID: "sch_0004", ScheduledFor: baseTS + 10, State: Queued},
		{OccurrenceID: "occ_d", ScheduleID: "sch_0001", ScheduledFor: baseTS + 1, State: Succeeded},
	}
	ids := func(os []Occurrence) []string {
		out := []string{}
		for _, o := range os {
			out = append(out, o.OccurrenceID)
		}
		return out
	}
	got, err := ListOccurrences(rows, "", "", 200)
	if err != nil || !reflect.DeepEqual(ids(got), []string{"occ_c", "occ_a", "occ_b", "occ_d"}) {
		t.Errorf("ListOccurrences order = %v,%v; Python-verified [occ_c occ_a occ_b occ_d]", ids(got), err)
	}
	got, _ = ListOccurrences(rows, "sch_0001", "", 200)
	if !reflect.DeepEqual(ids(got), []string{"occ_a", "occ_d"}) {
		t.Errorf("by schedule = %v; Python-verified [occ_a occ_d]", ids(got))
	}
	got, _ = ListOccurrences(rows, "", "queued", 200)
	if !reflect.DeepEqual(ids(got), []string{"occ_c", "occ_a"}) {
		t.Errorf("by state = %v; Python-verified [occ_c occ_a]", ids(got))
	}
	got, _ = ListOccurrences(rows, "", "", 1)
	if !reflect.DeepEqual(ids(got), []string{"occ_c"}) {
		t.Errorf("limit1 = %v; Python-verified [occ_c]", ids(got))
	}
	for _, limit := range []int{0, 1001} {
		_, err := ListOccurrences(rows, "", "", limit)
		if err == nil || err.Error() != "limit must be between 1 and 1000" {
			t.Errorf("ListOccurrences(limit=%d) err = %v; Python-verified ValueError", limit, err)
		}
	}
	for _, state := range []string{"bogus", "RUNNING"} {
		_, err := ListOccurrences(rows, "", state, 200)
		if err == nil || err.Error() != "invalid occurrence state" {
			t.Errorf("ListOccurrences(state=%q) err = %v; Python-verified ValueError", state, err)
		}
	}
	got, err = ListOccurrences(rows, "", "", 200)
	if err != nil || len(got) != 4 {
		t.Errorf("state='' count = %d; Python-verified 4 (no filter)", len(got))
	}
}

func TestRouterStatusMapping(t *testing.T) {
	// router._http_error via the re-exported schedulerlogic.RouterStatus.
	if s, c := RouterStatus(&Error{Code: "OCCURRENCE_NOT_CANCELLABLE", Message: "x"}); s != 409 || c != "OCCURRENCE_NOT_CANCELLABLE" {
		t.Errorf("RouterStatus(SchedulerError) = %d,%s; Python-verified 409", s, c)
	}
	if s, c := RouterStatus(&Error{Code: "OCCURRENCE_NOT_FOUND", Message: "x"}); s != 404 || c != "OCCURRENCE_NOT_FOUND" {
		t.Errorf("RouterStatus(NOT_FOUND) = %d,%s; Python-verified 404", s, c)
	}
	if s, c := RouterStatus(errors.New("limit must be between 1 and 1000")); s != 422 || c != "INVALID_REQUEST" {
		t.Errorf("RouterStatus(ValueError) = %d,%s; Python-verified 422 INVALID_REQUEST", s, c)
	}
	if s, _ := RouterStatus(nil); s != 200 {
		t.Errorf("RouterStatus(nil) = %d; want 200", s)
	}
}

// ---- full-matrix replay against the captured real-Python output ----

func occMap(o Occurrence) map[string]any {
	sa, _ := o.ScheduledAt()
	return map[string]any{
		"occurrence_id": o.OccurrenceID, "schedule_id": o.ScheduleID,
		"scheduled_for": o.ScheduledFor, "state": o.State, "attempt": o.Attempt,
		"cancel_requested": o.CancelRequested, "output": o.Output,
		"error_code": deref(o.ErrorCode), "error_message": deref(o.ErrorMessage),
		"created_at": o.CreatedAt, "started_at": derefF(o.StartedAt), "finished_at": derefF(o.FinishedAt),
		"updated_at": o.UpdatedAt, "request_id": deref(o.RequestID), "scheduled_at": sa,
	}
}

func derefF(f *float64) any {
	if f == nil {
		return nil
	}
	return *f
}

// normJSON round-trips through encoding/json so ints/floats compare like the
// Python JSON capture (all numbers become float64).
func normJSON(t *testing.T, v any) map[string]any {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	var m map[string]any
	if err := json.Unmarshal(b, &m); err != nil {
		t.Fatal(err)
	}
	return m
}

func payloadMap(ev *EventPlan) map[string]any {
	m := map[string]any{}
	for _, kv := range ev.Payload {
		m[kv.Key] = kv.Value
	}
	return m
}

func TestTransitionMatrixReplay(t *testing.T) {
	data, err := os.ReadFile("testdata/probe_schedulerstore.out.jsonl")
	if err != nil {
		t.Skip("probe capture absent; run testdata/probe_schedulerstore.py")
	}
	var transitions map[string]struct {
		Changed    *bool            `json:"changed"`
		OK         *bool            `json:"ok"`
		Code       string           `json:"code"`
		Message    string           `json:"message"`
		ValueError string           `json:"value_error"`
		Row        map[string]any   `json:"row"`
		Events     []map[string]any `json:"events"`
	}
	// Only the transitions line is parsed: other groups contain Python's
	// non-standard JSON Infinity literal (once next_run_at), which strict
	// encoding/json rejects; the transitions capture is plain JSON.
	for _, line := range strings.Split(string(data), "\n") {
		if !strings.HasPrefix(line, `{"case": "transitions",`) {
			continue
		}
		var rec struct {
			Case string          `json:"case"`
			Out  json.RawMessage `json:"out"`
		}
		if err := json.Unmarshal([]byte(line), &rec); err != nil {
			t.Fatal(err)
		}
		if err := json.Unmarshal(rec.Out, &transitions); err != nil {
			t.Fatal(err)
		}
	}
	if transitions == nil {
		t.Fatal("transitions capture missing")
	}
	// Probe construction order: states × cancel × methods, one scheduled_for slot each.
	states := []string{Queued, Running, Waiting, Succeeded, Failed, Cancelled, Interrupted}
	methods := []string{"succeed", "succeed_stale", "fail", "mark_cancelled", "mark_waiting",
		"complete_ok", "complete_fail", "complete_noerr", "interrupt_any", "interrupt_match",
		"interrupt_mismatch", "request_cancel", "retry"}
	slot := 0
	for _, state := range states {
		for _, cancel := range []bool{false, true} {
			for _, meth := range methods {
				slot++
				key := state + "|" + map[bool]string{false: "0", true: "1"}[cancel] + "|" + meth
				want, ok := transitions[key]
				if !ok {
					t.Fatalf("capture missing case %s", key)
				}
				o := mkOcc(state, cancel)
				o.OccurrenceID = "occ_" + state + "_" + map[bool]string{false: "0", true: "1"}[cancel] + "_" + meth
				o.ScheduledFor = baseTS + float64(slot)
				var changed bool
				var ev *EventPlan
				var callErr error
				switch meth {
				case "succeed":
					changed, ev = Succeed(&o, 1, "out", frozenTS)
				case "succeed_stale":
					changed, ev = Succeed(&o, 2, "out", frozenTS)
				case "fail":
					changed, ev = Fail(&o, 1, "JOB_FAILED", "boom", frozenTS)
				case "mark_cancelled":
					changed, ev = MarkCancelled(&o, 1, frozenTS)
				case "mark_waiting":
					changed, ev = MarkWaiting(&o, 1, "partial", frozenTS)
				case "complete_ok":
					changed, ev, callErr = CompleteWaiting(&o, 1, true, "done", "", frozenTS)
				case "complete_fail":
					changed, ev, callErr = CompleteWaiting(&o, 1, false, "", "late boom", frozenTS)
				case "complete_noerr":
					changed, ev, callErr = CompleteWaiting(&o, 1, false, "", "", frozenTS)
				case "interrupt_any":
					changed, ev = MarkInterrupted(&o, nil, frozenTS)
				case "interrupt_match":
					changed, ev = MarkInterrupted(&o, ip(1), frozenTS)
				case "interrupt_mismatch":
					changed, ev = MarkInterrupted(&o, ip(2), frozenTS)
				case "request_cancel":
					ev, callErr = RequestCancel(&o, "stop now", frozenTS)
				case "retry":
					ev, callErr = Retry(&o, frozenTS)
				}
				if want.Changed != nil && changed != *want.Changed {
					t.Errorf("%s changed = %v; Python-verified %v", key, changed, *want.Changed)
				}
				if want.OK != nil {
					if (callErr == nil) != *want.OK {
						t.Errorf("%s ok = %v; Python-verified %v (err=%v)", key, callErr == nil, *want.OK, callErr)
					}
					if !*want.OK && want.Code != "" {
						se := asError(t, callErr)
						if se.Code != want.Code || se.Message != want.Message {
							t.Errorf("%s err = %s/%s; Python-verified %s/%s", key, se.Code, se.Message, want.Code, want.Message)
						}
					}
				}
				if want.ValueError != "" && (callErr == nil || callErr.Error() != want.ValueError) {
					t.Errorf("%s value_error = %v; Python-verified %q", key, callErr, want.ValueError)
				}
				if got, wantRow := normJSON(t, occMap(o)), normJSON(t, want.Row); !reflect.DeepEqual(got, wantRow) {
					t.Errorf("%s row =\n%v\nPython-verified:\n%v", key, got, wantRow)
				}
				if len(want.Events) != 0 {
					if ev == nil {
						t.Errorf("%s event = nil; Python-verified %v", key, want.Events[0]["type"])
						continue
					}
					if ev.Type != want.Events[0]["type"] {
						t.Errorf("%s event type = %s; Python-verified %v", key, ev.Type, want.Events[0]["type"])
					}
					if got, wantP := normJSON(t, payloadMap(ev)), normJSON(t, want.Events[0]["payload"]); !reflect.DeepEqual(got, wantP) {
						t.Errorf("%s payload = %v; Python-verified %v", key, got, wantP)
					}
				} else if ev != nil {
					t.Errorf("%s event = %s; Python-verified none", key, ev.Type)
				}
			}
		}
	}
	if len(transitions) != slot {
		t.Errorf("replayed %d cases; capture has %d", slot, len(transitions))
	}
}
