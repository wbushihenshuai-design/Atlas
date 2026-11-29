package employeeloop

// Cross-language alignment: every pin asserted below is the output of the REAL
// Python owner (services/employees/loop.py) captured by
// testdata/probe_employeeloop.py on CPython 3.12.10 (win32); two consecutive
// probe runs are byte-identical. testdata/gen_test_pins.py hardcodes the
// probe's JSON (json.dumps(out, ensure_ascii=False, sort_keys=True,
// separators=(",",":"))) as pins_test.go, and the tests compare it with
// canon.CanonicalJSON of the Go projection. PendingReports and LoopController
// are replayed through the same public operation sequence as the probe.

import (
	"encoding/json"
	"reflect"
	"testing"

	"atlas/internal/canon"
)

func canonical(t *testing.T, v any) string {
	t.Helper()
	data, err := canon.CanonicalJSON(v)
	if err != nil {
		t.Fatalf("canonical json: %v", err)
	}
	return string(data)
}

func checkPin(t *testing.T, name string, got any) {
	t.Helper()
	want, ok := pins[name]
	if !ok {
		t.Fatalf("missing Python pin %q", name)
	}
	if have := canonical(t, got); have != want {
		t.Fatalf("pin %q mismatch:\n got %s\nwant %s", name, have, want)
	}
}

func planProjection(p LoopPlan) map[string]any {
	out := map[string]any{
		"flow":              p.Flow,
		"test_on":           p.TestOn,
		"test_off_reason":   p.TestOffReason,
		"review_on":         p.ReviewOn,
		"review_off_reason": p.ReviewOffReason,
		"total_cap_seconds": nil,
	}
	if p.TotalCapSeconds != nil {
		out["total_cap_seconds"] = *p.TotalCapSeconds
	}
	return out
}

func boolPtr(v bool) *bool { return &v }

func TestConstants(t *testing.T) {
	// Python-verified: constants pin.
	got := map[string]any{
		"FLOW_CODE": FlowCode, "FLOW_RESEARCH": FlowResearch,
		"STAGES": Stages, "MAX_ROUND": MaxRound, "MAX_FIX_ROUNDS": MaxFixRounds,
	}
	checkPin(t, "constants", got)
}

func TestPlanLoop(t *testing.T) {
	// Python-verified: plan[*] pins (all flow/test/review gate branches + cap).
	cases := []struct {
		name       string
		writesCode bool
		research   bool
		commands   bool
		testCmd    any
		reviewer   bool
		timeouts   []any
	}{
		{"none", false, false, false, nil, false, nil},
		{"code-no-commands", true, false, false, nil, false, nil},
		{"code-commands-no-test", true, false, true, nil, false, nil},
		{"code-full", true, false, true, "pytest -q", true, nil},
		{"code-blank-test", true, false, true, "  ", false, nil},
		{"code-empty-list-test", true, false, true, []any{}, false, nil},
		{"code-list-test", true, false, true, []any{"pytest", "-q"}, false, nil},
		{"research", false, true, false, nil, false, nil},
		{"research-review", false, true, false, nil, true, nil},
		{"both", true, true, false, nil, false, nil},
		{"cap-none-timeout", true, false, false, nil, true, []any{nil}},
		{"cap-positive", true, false, false, nil, true, []any{300}},
		{"cap-zero-str", true, false, false, nil, false, []any{0, "abc"}},
		{"cap-zero-float", true, false, false, nil, false, []any{0.0, 0}},
		{"cap-no-flow", false, false, false, nil, false, []any{300}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			plan := PlanLoop(tc.writesCode, tc.research, tc.commands, tc.testCmd, tc.reviewer, tc.timeouts)
			checkPin(t, "plan["+tc.name+"]", planProjection(plan))
			// Stage decision is the owner's on_submit rule, exercised through the
			// controller transcript; here assert it follows the same plan fields.
			stage := SubmitStage(plan)
			switch {
			case plan.TestOn && stage != "test":
				t.Fatalf("stage %q with test_on", stage)
			case !plan.TestOn && plan.ReviewOn && stage != "review":
				t.Fatalf("stage %q with review_on", stage)
			case !plan.TestOn && !plan.ReviewOn && stage != "wait":
				t.Fatalf("stage %q without test/review", stage)
			}
		})
	}
}

func TestWorthChecking(t *testing.T) {
	// Python-verified: worth[*] pins.
	cases := []struct {
		name         string
		changedFiles int
		testPassed   *bool
		openFindings int
	}{
		{"nothing", 0, nil, 0},
		{"changed", 1, nil, 0},
		{"changed3", 3, nil, 0},
		{"open", 0, nil, 1},
		{"failed-test", 0, boolPtr(false), 0},
		{"failed-test-no-change", 0, boolPtr(false), 0},
		{"passed-test", 0, boolPtr(true), 0},
		{"passed-no-change", 0, boolPtr(true), 0},
		{"passed-changed", 2, boolPtr(true), 0},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			checkPin(t, "worth["+tc.name+"]", WorthChecking(tc.changedFiles, tc.testPassed, tc.openFindings))
		})
	}
}

func TestStopReasonAndDetail(t *testing.T) {
	// Python-verified: stop_reason[*] and stop_detail[*] pins.
	for _, reason := range []string{"owner", "all", "me", "other", "被停下", ""} {
		t.Run("reason["+reason+"]", func(t *testing.T) {
			checkPin(t, "stop_reason["+reason+"]", ClassifyStopReason(reason))
		})
	}
	for _, stage := range append(append([]string{}, Stages...), "unknown") {
		for _, round := range []int64{1, 2, 9} {
			t.Run("detail", func(t *testing.T) {
				checkPin(t, "stop_detail["+stage+","+itoa(round)+"]", StopDetail(stage, round))
			})
		}
	}
}

func itoa(v int64) string {
	if v == 0 {
		return "0"
	}
	var digits []byte
	for v > 0 {
		digits = append([]byte{byte('0' + v%10)}, digits...)
		v /= 10
	}
	return string(digits)
}

type opResult struct {
	name  string
	value any
	err   error
}

func transcript(entries []opResult) []any {
	out := make([]any, 0, len(entries))
	for _, entry := range entries {
		item := map[string]any{"op": entry.name, "ok": entry.err == nil}
		if entry.err != nil {
			var code string
			if e, ok := entry.err.(*Error); ok {
				code = e.Code
				item["message"] = e.Message
			} else {
				item["message"] = entry.err.Error()
			}
			item["code"] = code
		} else {
			item["value"] = entry.value
		}
		out = append(out, item)
	}
	return out
}

func TestPendingReportsTranscript(t *testing.T) {
	// Python-verified: pending_transcript pin (the owner's public method sequence).
	pending := NewPendingReports()
	var entries []opResult
	record := func(name string, value any, err error) {
		entries = append(entries, opResult{name: name, value: value, err: err})
	}
	ids := func(reports []PendingReport) []string {
		out := make([]string, len(reports))
		for i, report := range reports {
			out[i], _ = report["root_task_id"].(string)
		}
		return out
	}

	ok, err := pending.Add(PendingReport{"root_task_id": "t1", "state": "running"})
	record("add t1 running", ok, err)
	ok, err = pending.Add(PendingReport{"root_task_id": "t2", "state": "succeeded", "output": "done"})
	record("add t2 succeeded", ok, err)
	ok, err = pending.Add(PendingReport{"root_task_id": "t4", "state": "failed", "remainder": "x"})
	record("add t4 failed", ok, err)
	ok, err = pending.Add(PendingReport{"root_task_id": "t2", "state": "succeeded"})
	record("add t2 duplicate", ok, err)
	ok, err = pending.Add(PendingReport{"root_task_id": "t2", "state": "running"})
	record("add t2 dup non-terminal", ok, err)
	reports := pending.ViewPending()
	record("view_pending", reports, nil)
	got, err := pending.Report([]string{"t4", "t2"})
	record("report caller order", ids(got), err)
	ok, err = pending.Add(PendingReport{"root_task_id": "t5", "state": "stopped"})
	record("add t5 stopped", ok, err)
	ok, err = pending.Add(PendingReport{"root_task_id": "t10"})
	record("add t10 no state", ok, err)
	cleared, err := pending.MarkReported([]string{"t4"})
	record("mark t4", cleared, err)
	cleared, err = pending.MarkReported([]string{"t4"})
	record("mark t4 again", cleared, err)
	ok, err = pending.Add(PendingReport{"root_task_id": "t4", "state": "succeeded"})
	record("add t4 duplicate", ok, err)
	reports = pending.ViewPending()
	record("view_pending after clear", reports, nil)
	got, err = pending.Report([]string{"t4"})
	record("report cleared t4", ids(got), err)
	ok, err = pending.Add(PendingReport{"root_task_id": "t6", "state": "succeeded"})
	record("add t6", ok, err)
	ok, err = pending.Add(PendingReport{"root_task_id": "t7", "state": "succeeded"})
	record("add t7", ok, err)
	reports = pending.ViewPending()
	record("view_pending t2,t6,t7", ids(reports), nil)
	cleared, err = pending.MarkReported([]string{"t6", "t7"})
	record("mark t6,t7", cleared, err)
	cleared, err = pending.MarkReported([]string{"t2"})
	record("mark t2", cleared, err)
	reports = pending.ViewPending()
	record("view_pending empty", reports, nil)
	got, err = pending.Report([]string{"t6"})
	record("report t6 after mark", ids(got), err)
	ok, err = pending.Add(PendingReport{"root_task_id": "t8", "state": "succeeded"})
	record("add t8", ok, err)
	cleared, err = pending.MarkReported([]string{"t8"})
	record("mark t8 unviewed", cleared, err)
	reports = pending.ViewPending()
	record("view t8", ids(reports), nil)
	got, err = pending.Report([]string{"t8"})
	record("report t8 viewed", ids(got), err)
	ok, err = pending.Add(PendingReport{"root_task_id": "t9", "state": "succeeded"})
	record("add t9", ok, err)
	got, err = pending.Report([]string{"t9"})
	record("report t9 unviewed", ids(got), err)
	got, err = pending.Report([]string{"nope"})
	record("report unknown unviewed", ids(got), err)
	cleared, err = pending.MarkReported([]string{"nope"})
	record("mark unknown unviewed", cleared, err)
	got, err = pending.Report([]string{})
	record("report empty", got, err)
	cleared, err = pending.MarkReported([]string{})
	record("mark empty", cleared, err)

	checkPin(t, "pending_transcript", transcript(entries))
}

func loopProjection(loop *Loop) any {
	if loop == nil {
		return nil
	}
	out := map[string]any{
		"root_task_id": loop.RootTaskID, "employee_id": loop.EmployeeID,
		"stage": loop.Stage, "round_no": loop.RoundNo, "fix_rounds": loop.FixRounds,
		"stopped": loop.Stopped, "stop_reason": nil, "stop_detail": nil,
		"finalized": loop.Finalized, "review_interrupted": loop.ReviewInterrupted,
		"handback": loop.Handback, "remainder": loop.Remainder,
		"plan": planProjection(loop.Plan),
	}
	if loop.StopReason != nil {
		out["stop_reason"] = *loop.StopReason
	}
	if loop.StopDetail != nil {
		out["stop_detail"] = *loop.StopDetail
	}
	return out
}

func reportIDs(reports []PendingReport) []string {
	out := make([]string, len(reports))
	for i, report := range reports {
		out[i], _ = report["root_task_id"].(string)
	}
	return out
}

func TestControllerTranscript(t *testing.T) {
	// Python-verified: controller_transcript pin (submit/active/interrupt/
	// interrupt_review/claim_finalize decisions + pending/notification order).
	controller := NewController()
	full := PlanLoop(true, false, true, "pytest -q", true, []any{nil})
	bare := PlanLoop(false, false, false, nil, false, nil)
	var entries []opResult
	record := func(name string, value any, err error) {
		entries = append(entries, opResult{name: name, value: value, err: err})
	}
	submit := func(name, rootTaskID string, plan LoopPlan) {
		loop, err := controller.Submit(rootTaskID, "worker", plan)
		record(name, loopProjection(loop), err)
	}
	activeIDs := func() []string {
		loops := controller.ActiveLoops()
		out := make([]string, len(loops))
		for i, loop := range loops {
			out[i] = loop.RootTaskID
		}
		return out
	}

	submit("submit t1", "t1", full)
	submit("submit t1 duplicate", "t1", full)
	submit("submit t2", "t2", bare)
	record("active ids", activeIDs(), nil)
	record("get missing", loopProjection(controller.Get("nope")), nil)
	loop, err := controller.ActiveLoop("t1")
	record("active t1", loopProjection(loop), err)
	loop, err = controller.ActiveLoop("nope")
	record("active missing", loopProjection(loop), err)
	record("claim t2", controller.ClaimFinalize("t2"), nil)
	record("pending after claim", controller.Pending.ViewPending(), nil)
	record("claim t2 again", controller.ClaimFinalize("t2"), nil)
	loop, err = controller.ActiveLoop("t2")
	record("active t2 finalized", loopProjection(loop), err)
	record("interrupt t2 finalized", controller.Interrupt(strPtr("t2"), "me", ""), nil)
	submit("submit t3", "t3", full)
	controller.Get("t3").Handback = "hb"
	record("t3 handback", "hb", nil)
	record("interrupt t3 owner actor", controller.Interrupt(strPtr("t3"), "owner", "老板"), nil)
	record("t3 state", loopProjection(controller.Get("t3")), nil)
	loop, err = controller.ActiveLoop("t3")
	record("active t3 stopped", loopProjection(loop), err)
	record("pending ids after t3", reportIDs(controller.Pending.ViewPending()), nil)
	record("notifications after t3", controller.Notifications, nil)
	record("interrupt t3 again", controller.Interrupt(strPtr("t3"), "me", ""), nil)
	submit("submit t4", "t4", bare)
	submit("submit t5", "t5", bare)
	record("interrupt all", controller.Interrupt(nil, "all", ""), nil)
	record("active ids after all", activeIDs(), nil)
	record("notifications after all", controller.Notifications, nil)
	record("interrupt all again", controller.Interrupt(nil, "all", ""), nil)
	record("interrupt_review t1", controller.InterruptReview("t1"), nil)
	record("interrupt_review t1 again", controller.InterruptReview("t1"), nil)
	record("interrupt_review missing", controller.InterruptReview("nope"), nil)
	submit("submit t6", "t6", bare)
	record("interrupt_review t6", controller.InterruptReview("t6"), nil)
	record("claim t6", controller.ClaimFinalize("t6"), nil)
	record("interrupt_review t6 finalized", controller.InterruptReview("t6"), nil)
	record("t6 state", loopProjection(controller.Get("t6")), nil)

	stageSet := func(name, rootTaskID, stage string, roundNo int64) {
		controller.Get(rootTaskID).Stage = stage
		controller.Get(rootTaskID).RoundNo = roundNo
		record(name, stage, nil)
	}
	submit("submit t7", "t7", full)
	stageSet("set t7 review 2", "t7", "review", 2)
	record("interrupt t7", controller.Interrupt(strPtr("t7"), "me", ""), nil)
	record("t7 state", loopProjection(controller.Get("t7")), nil)
	submit("submit t8", "t8", full)
	stageSet("set t8 fix 9", "t8", "fix", 9)
	record("interrupt t8 no reason", controller.Interrupt(strPtr("t8"), "me", ""), nil)
	record("t8 state", loopProjection(controller.Get("t8")), nil)
	submit("submit t9", "t9", full)
	stageSet("set t9 wait 1", "t9", "wait", 1)
	record("interrupt t9 actor empty", controller.Interrupt(strPtr("t9"), "me", ""), nil)
	record("t9 state", loopProjection(controller.Get("t9")), nil)
	submit("submit t10", "t10", full)
	stageSet("set t10 test 3", "t10", "test", 3)
	record("interrupt t10 weird", controller.Interrupt(strPtr("t10"), "weird", ""), nil)
	record("t10 state", loopProjection(controller.Get("t10")), nil)
	submit("submit t11", "t11", full)
	controller.Get("t11").Remainder = "改满2轮测试还没全过，还剩：x"
	record("t11 remainder", controller.Get("t11").Remainder, nil)
	record("claim t11 failed", controller.ClaimFinalize("t11"), nil)
	all := controller.Pending.ViewPending()
	t11 := make([]PendingReport, 0, 1)
	for _, report := range all {
		if report["root_task_id"] == "t11" {
			t11 = append(t11, report)
		}
	}
	record("pending t11 report", t11, nil)
	record("final active ids", activeIDs(), nil)
	record("final pending ids", reportIDs(controller.Pending.ViewPending()), nil)
	record("final notifications", controller.Notifications, nil)

	checkPin(t, "controller_transcript", transcript(entries))
}

// TestRestartSemantics pins R8/R9: flows and pending reports are memory-only, so a
// fresh controller after a restart is empty; a second submit of the same id is
// then accepted (no stale LOOP_EXISTS). Restart REMINDERS (the interrupted-run
// ordering: finished_at NULLs first, then run_id) are employeelogic's
// RestartReminders and are deliberately not re-implemented or re-tested here.
func TestRestartSemantics(t *testing.T) {
	before := NewController()
	plan := PlanLoop(false, false, false, nil, false, nil)
	if _, err := before.Submit("t1", "worker", plan); err != nil {
		t.Fatal(err)
	}
	before.ClaimFinalize("t1")
	if len(before.Pending.ViewPending()) != 1 {
		t.Fatal("expected one pending report before restart")
	}

	after := NewController() // restart: a brand new in-memory owner
	if after.Get("t1") != nil {
		t.Fatal("a restart must not resume flows (R8)")
	}
	if len(after.Pending.ViewPending()) != 0 {
		t.Fatal("a restart must not keep pending reports")
	}
	if len(after.Notifications) != 0 {
		t.Fatal("a restart must not keep notifications")
	}
	if _, err := after.Submit("t1", "worker", plan); err != nil {
		t.Fatalf("re-submitting after restart: %v", err)
	}
}

// TestPendingReportAliasing documents the owner's aliasing semantics: view_pending
// and report return the SAME report objects, so a mutation is visible (the probe
// pins the JSON content; this pins the identity contract).
func TestPendingReportAliasing(t *testing.T) {
	pending := NewPendingReports()
	report := PendingReport{"root_task_id": "t1", "state": "succeeded", "output": "done"}
	if ok, err := pending.Add(report); !ok || err != nil {
		t.Fatalf("add: %v %v", ok, err)
	}
	viewed := pending.ViewPending()
	report["output"] = "changed"
	if got := viewed[0]["output"]; got != "changed" {
		t.Fatalf("view_pending must alias the stored report, got %v", got)
	}
	again, err := pending.Report([]string{"t1"})
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(map[string]any(again[0]), map[string]any(report)) {
		t.Fatalf("report alias mismatch: %v vs %v", again[0], report)
	}
}

// TestTaskStoppedEnvelope pins TaskStopped's code/message format from loop.py
// (the SlotPool async queue is not ported; the envelope is).
func TestTaskStoppedEnvelope(t *testing.T) {
	err := TaskStopped("t9")
	if err.Code != "TASK_STOPPED" || err.Message != "排着的活被停下：t9" {
		t.Fatalf("TaskStopped = %+v", *err)
	}
	if data, _ := json.Marshal(err.HTTPStatus()); string(data) != "409" {
		t.Fatalf("HTTPStatus = %s", data)
	}
}
