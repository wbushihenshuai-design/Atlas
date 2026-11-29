package employeelogic

import (
	"reflect"
	"testing"
)

const wsID = "ws_00000000-0000-7000-8000-000000000000"

func rootBudget() Budget {
	b := DefaultBudget("2023-11-14T23:13:20Z")
	b.MaxSteps = 10
	b.MaxToolCalls = 20
	b.MaxInputTokens = i64p(1000)
	b.MaxOutputTokens = i64p(1000)
	return b
}

func childBudget() Budget {
	b := DefaultBudget("2023-11-14T23:13:20Z")
	b.MaxSteps = 3
	b.MaxToolCalls = 5
	b.MaxInputTokens = i64p(100)
	b.MaxOutputTokens = i64p(100)
	return b
}

func rootRun() *Run {
	return &Run{RunID: "run_00000001", RootID: "run_00000001", ParentRunID: nil, State: "queued",
		Attempt: 1, Depth: 0, ApprovalPolicy: "default", Scopes: []string{"read", "write"},
		AllowedTools: []string{}, Budget: rootBudget(), Policy: DefaultGroupPolicy(), WorkspaceID: wsID}
}

func activeCard() *Card {
	return &Card{EmployeeID: "worker", Status: "active", Custom: true, ModelRef: "m", Kind: "work"}
}

func childSpec() ChildSpec {
	return ChildSpec{EmployeeID: "worker", Messages: []map[string]any{{"role": "user", "content": "hi"}},
		Scopes: []string{"read", "write", "extra"}, AllowedTools: []string{"t1", "t2"},
		Budget: childBudget(), ApprovalPolicy: "default"}
}

func errCodeMsg(t *testing.T, err error, code, msg string) {
	t.Helper()
	ae, ok := err.(*Error)
	if !ok || ae.Code != code || ae.Message != msg {
		t.Fatalf("err=%v want %s/%s", err, code, msg)
	}
}

func TestRosterDecisions(t *testing.T) {
	// Python-verified: repo.create_employee[bad-status]/set_status/remove/get pins.
	if err := ValidateEmployeeStatus("nope"); err == nil || err.Error() != "invalid employee status" {
		t.Fatalf("status err=%v", err)
	}
	if err := ValidateEmployeeStatus("paused"); err != nil {
		t.Fatalf("paused: %v", err)
	}
	errCodeMsg(t, GetEmployee(nil, "worker", false), "EMPLOYEE_NOT_FOUND", "unknown employee_id: worker")
	removed := activeCard()
	removed.RemovedAt = f64p(now)
	errCodeMsg(t, GetEmployee(removed, "worker", false), "EMPLOYEE_NOT_FOUND", "unknown employee_id: worker")
	if err := GetEmployee(removed, "worker", true); err != nil {
		t.Fatalf("include removed: %v", err)
	}
	fixed := activeCard()
	fixed.Custom = false
	errCodeMsg(t, RemoveEmployeeDecision(fixed), "EMPLOYEE_NOT_REMOVABLE", "only custom employees can be removed")
	if err := RemoveEmployeeDecision(activeCard()); err != nil {
		t.Fatalf("custom removable: %v", err)
	}
}

func f64p(v float64) *float64 { return &v }

func TestCreateChildDecision(t *testing.T) {
	// Python-verified: child[*] pins.
	t.Run("cost", func(t *testing.T) {
		s := childSpec()
		s.Budget.MaxCostMicrousd = i64p(5)
		_, err := CreateChildDecision("run_00000001", rootRun(), rootRun(), activeCard(), s, nil, now)
		errCodeMsg(t, err, "BUDGET_EXCEEDED", "cost budget requires a priced model deployment policy")
	})
	t.Run("ok", func(t *testing.T) {
		plan, err := CreateChildDecision("run_00000001", rootRun(), rootRun(), activeCard(), childSpec(), nil, now)
		if err != nil {
			t.Fatal(err)
		}
		if plan.Depth != 1 || !reflect.DeepEqual(plan.Scopes, []string{"read", "write"}) ||
			!reflect.DeepEqual(plan.Tools, []string{"t1", "t2"}) || plan.Workspace != wsID ||
			plan.ApprovalPolicy != "default" || plan.Budget.DeadlineAt != "2023-11-14T22:14:20Z" {
			t.Fatalf("plan=%+v", plan)
		}
	})
	t.Run("parent-terminal", func(t *testing.T) {
		p := rootRun()
		p.State = "succeeded"
		_, err := CreateChildDecision("run_00000001", p, rootRun(), activeCard(), childSpec(), nil, now)
		errCodeMsg(t, err, "PARENT_NOT_ACTIVE", "a terminal or cancelling parent cannot create children")
	})
	t.Run("parent-nil", func(t *testing.T) {
		_, err := CreateChildDecision("run_00000001", nil, rootRun(), activeCard(), childSpec(), nil, now)
		errCodeMsg(t, err, "RUN_NOT_FOUND", "run_00000001")
	})
	t.Run("emp-paused", func(t *testing.T) {
		c := activeCard()
		c.Status = "paused"
		_, err := CreateChildDecision("run_00000001", rootRun(), rootRun(), c, childSpec(), nil, now)
		errCodeMsg(t, err, "EMPLOYEE_NOT_ACTIVE", "employee is paused")
	})
	t.Run("emp-removed", func(t *testing.T) {
		c := activeCard()
		c.RemovedAt = f64p(now)
		_, err := CreateChildDecision("run_00000001", rootRun(), rootRun(), c, childSpec(), nil, now)
		errCodeMsg(t, err, "EMPLOYEE_NOT_FOUND", "worker")
	})
	t.Run("ws-mismatch", func(t *testing.T) {
		s := childSpec()
		s.WorkspaceID = "ws_11111111-1111-7111-8111-111111111111"
		_, err := CreateChildDecision("run_00000001", rootRun(), rootRun(), activeCard(), s, nil, now)
		errCodeMsg(t, err, "PERMISSION_DENIED", "child workspace must equal parent workspace")
	})
	t.Run("looser", func(t *testing.T) {
		p := rootRun()
		p.ApprovalPolicy = "always"
		_, err := CreateChildDecision("run_00000001", p, rootRun(), activeCard(), childSpec(), nil, now)
		errCodeMsg(t, err, "PERMISSION_DENIED", "child approval policy cannot be looser than parent")
	})
	t.Run("depth-exceeded", func(t *testing.T) {
		p := rootRun()
		p.Depth = 2
		_, err := CreateChildDecision("run_00000001", p, rootRun(), activeCard(), childSpec(), nil, now)
		errCodeMsg(t, err, "BUDGET_EXCEEDED", "maximum child depth 2 exceeded")
	})
	t.Run("reservation", func(t *testing.T) {
		reserved := []Budget{{MaxSteps: 8}}
		s := childSpec()
		s.Budget.MaxSteps = 8
		_, err := CreateChildDecision("run_00000001", rootRun(), rootRun(), activeCard(), s, reserved, now)
		errCodeMsg(t, err, "BUDGET_EXCEEDED", "parent max_steps has 2 left, requested 8")
	})
	t.Run("finite-none", func(t *testing.T) {
		s := childSpec()
		s.Budget.MaxInputTokens = nil
		_, err := CreateChildDecision("run_00000001", rootRun(), rootRun(), activeCard(), s, nil, now)
		errCodeMsg(t, err, "BUDGET_EXCEEDED", "child max_input_tokens must be finite under a finite parent budget")
	})
}

func TestMarkGuards(t *testing.T) {
	// Python-verified: mark_root_running/mark_running/checkpoint pins.
	if !CanMarkRootRunning(rootRun()) {
		t.Fatalf("queued root should mark running")
	}
	r := rootRun()
	r.State = "running"
	if CanMarkRootRunning(r) {
		t.Fatalf("running root should not re-mark")
	}
	child := &Run{RunID: "c", State: "queued", Attempt: 1}
	if !CanMarkRunning(child, 1) || CanMarkRunning(child, 99) {
		t.Fatalf("mark_running guard")
	}
	errCodeMsg(t, Checkpoint(child, 99), "STALE_RUN_ATTEMPT", "checkpoint rejected for stale or non-running attempt")
	child.State = "running"
	if err := Checkpoint(child, 1); err != nil {
		t.Fatalf("checkpoint ok: %v", err)
	}
	if !CanMarkWaiting(child, 1) {
		t.Fatalf("mark_waiting guard")
	}
	if !CanMarkInterrupted(child, nil) || CanMarkInterrupted(child, i64p(99)) {
		t.Fatalf("interrupt guard")
	}
}

func TestConsumeUsage(t *testing.T) {
	// Python-verified: consume[negative]/[exceeded]/[ok]/[ancestor] pins.
	cid := "run_00000004"
	rid := "run_00000001"
	if err := ConsumeUsage([]Run{{RunID: cid}}, cid, Usage{Steps: -1}); err == nil ||
		err.Error() != "usage deltas must be non-negative" {
		t.Fatalf("negative err=%v", err)
	}
	child := Run{RunID: cid, Budget: childBudget()}
	errCodeMsg(t, ConsumeUsage([]Run{child}, cid, Usage{Steps: 999}), "BUDGET_EXCEEDED",
		"run_00000004 or ancestor run_00000004 exceeded max_steps")
	if err := ConsumeUsage([]Run{child}, cid, Usage{Steps: 1}); err != nil {
		t.Fatalf("ok: %v", err)
	}
	bigChild := Run{RunID: cid, Budget: Budget{MaxSteps: 10, MaxToolCalls: 5}}
	root := Run{RunID: rid, Steps: 5, Budget: Budget{MaxSteps: 10, MaxToolCalls: 20}}
	errCodeMsg(t, ConsumeUsage([]Run{bigChild, root}, cid, Usage{Steps: 6}), "BUDGET_EXCEEDED",
		"run_00000004 or ancestor run_00000001 exceeded max_steps")
}

func TestFinishDecision(t *testing.T) {
	// Python-verified: succeed[wrong-attempt]/[ok]/experience/[again]/finish[cancel-guard]/[cancelled-ok].
	emp := "worker"
	run := &Run{RunID: "run_00000004", State: "running", Attempt: 1, EmployeeID: &emp}
	if ok, _ := FinishDecision(run, 99, "succeeded", "out"); ok {
		t.Fatalf("wrong attempt should not finish")
	}
	ok, exp := FinishDecision(run, 1, "succeeded", "line1\nline2")
	if !ok || exp != "Latest successful run run_00000004: line1 line2" {
		t.Fatalf("ok=%v exp=%q", ok, exp)
	}
	run.State = "succeeded"
	if ok, _ := FinishDecision(run, 1, "succeeded", "out"); ok {
		t.Fatalf("already finished")
	}
	cancelling := &Run{RunID: "c", State: "running", Attempt: 1, CancelRequested: true, EmployeeID: &emp}
	if ok, _ := FinishDecision(cancelling, 1, "succeeded", "out"); ok {
		t.Fatalf("cancel guard should block succeed")
	}
	if ok, _ := FinishDecision(cancelling, 1, "cancelled", "out"); !ok {
		t.Fatalf("cancelled allowed while cancelling")
	}
}

func TestReviewDecision(t *testing.T) {
	// Python-verified: review[not-pending]/[approved]/[rejected].
	running := &Run{State: "running"}
	_, _, err := ReviewDecision(running, true)
	errCodeMsg(t, err, "REVIEW_NOT_PENDING", "only a waiting run can be reviewed")
	waiting := &Run{State: "waiting_approval"}
	state, code, err := ReviewDecision(waiting, true)
	if err != nil || state != "succeeded" || code != nil {
		t.Fatalf("approved=%s,%v,%v", state, code, err)
	}
	state, code, err = ReviewDecision(waiting, false)
	if err != nil || state != "cancelled" || code == nil || *code != "REVIEW_REJECTED" {
		t.Fatalf("rejected=%s,%v,%v", state, code, err)
	}
}

func TestRequestCancel(t *testing.T) {
	// Python-verified: cancel[ids]/[child-state]/[terminal]/[succeeded-root].
	root := Run{RunID: "run_00000001", State: "running"}
	child := Run{RunID: "run_00000004", ParentRunID: strp("run_00000001"), State: "queued"}
	ids, changes, err := RequestCancel([]Run{root, child}, "run_00000001", "stop")
	if err != nil || !reflect.DeepEqual(ids, []string{"run_00000001", "run_00000004"}) {
		t.Fatalf("ids=%v err=%v", ids, err)
	}
	want := []CancelChange{{"run_00000001", true, ""}, {"run_00000004", true, "cancelled"}}
	if !reflect.DeepEqual(changes, want) {
		t.Fatalf("changes=%v want %v", changes, want)
	}
	// cancelled root returns ids without changes
	croot := Run{RunID: "r", State: "cancelled"}
	ids, changes, err = RequestCancel([]Run{croot}, "r", "stop")
	if err != nil || len(changes) != 0 || !reflect.DeepEqual(ids, []string{"r"}) {
		t.Fatalf("cancelled root ids=%v changes=%v err=%v", ids, changes, err)
	}
	// terminal succeeded root refused
	sroot := Run{RunID: "r", State: "succeeded"}
	_, _, err = RequestCancel([]Run{sroot}, "r", "stop")
	errCodeMsg(t, err, "RUN_NOT_CANCELLABLE", "run is already succeeded")
}

func strp(s string) *string { return &s }

func TestRetryDecision(t *testing.T) {
	// Python-verified: retry[ok-attempt]/[not-retryable]/[pending-tool].
	failed := &Run{RunID: "c", State: "failed", Attempt: 1}
	if a, err := RetryDecision(failed, "c", 1); err != nil || a != 2 {
		t.Fatalf("retry=%d,%v", a, err)
	}
	running := &Run{RunID: "r", State: "running"}
	_, err := RetryDecision(running, "r", 1)
	errCodeMsg(t, err, "RUN_NOT_RETRYABLE", "cannot retry running")
	pending := &Run{RunID: "c", State: "failed", Attempt: 1, PendingTool: map[string]any{"name": "t"}}
	_, err = RetryDecision(pending, "c", 1)
	errCodeMsg(t, err, "TOOL_OUTCOME_UNKNOWN", "a dispatched tool needs reconciliation before retry")
	_, err = RetryDecision(failed, "c", 99)
	errCodeMsg(t, err, "STALE_RUN_ATTEMPT", "retry raced with another state change")
}

func TestContinueDecision(t *testing.T) {
	// Python-verified: continue[timeout0]/[root]/[budget]/[attempt]/[state]/[no-steps].
	_, _, err := ContinueDecision(nil, nil, "c", 0, now)
	errCodeMsg(t, err, "CONTINUE_TIMEOUT_REQUIRED",
		"Error: continue 要写 timeout_seconds（正整数秒）：从现在起再给多久；时限没有变。")
	running := &Run{RunID: "r", State: "running", ParentRunID: strp("p")}
	_, _, err = ContinueDecision(running, nil, "r", 5, now)
	errCodeMsg(t, err, "RUN_NOT_CONTINUABLE", "cannot continue running")
	rootSucceeded := &Run{RunID: "r", State: "succeeded", ParentRunID: nil}
	_, _, err = ContinueDecision(rootSucceeded, nil, "r", 5, now)
	errCodeMsg(t, err, "RUN_NOT_CONTINUABLE", "continue applies to employee branch runs, not the root")

	child := &Run{RunID: "c", State: "succeeded", ParentRunID: strp("run_00000001"), Attempt: 1,
		Steps: 2, ToolCalls: 3, InputTokens: 10, OutputTokens: 20, Budget: childBudget()}
	root := &Run{RunID: "run_00000001", State: "succeeded"}
	b, reopen, err := ContinueDecision(child, root, "c", 5, now)
	if err != nil || b.MaxSteps != 1 || b.MaxToolCalls != 2 || *b.MaxInputTokens != 90 ||
		*b.MaxOutputTokens != 80 || b.MaxElapsedMs != 5000 || !reopen {
		t.Fatalf("budget=%+v reopen=%v err=%v", b, reopen, err)
	}
	exhausted := &Run{RunID: "c", State: "succeeded", ParentRunID: strp("p"), Steps: 3, Budget: childBudget()}
	_, _, err = ContinueDecision(exhausted, nil, "c", 5, now)
	errCodeMsg(t, err, "BUDGET_EXCEEDED", "continued run has no step/tool budget left")
}

func TestPruneEvents(t *testing.T) {
	// Python-verified: prune[keep2]=4 / [keep-all]=0 (6 events at now).
	var events []Event
	for i := int64(1); i <= 6; i++ {
		events = append(events, Event{Seq: i, OccurredAt: ISOTime(now)})
	}
	removed, err := PruneEvents(events, now, 3600, 2)
	if err != nil || !reflect.DeepEqual(removed, []int64{1, 2, 3, 4}) {
		t.Fatalf("keep2=%v err=%v", removed, err)
	}
	removed, err = PruneEvents(events[4:], now, 3600, 100)
	if err != nil || len(removed) != 0 {
		t.Fatalf("keep-all=%v err=%v", removed, err)
	}
	// too-old eviction
	old := []Event{{Seq: 1, OccurredAt: ISOTime(now - 7200)}, {Seq: 2, OccurredAt: ISOTime(now)}}
	removed, _ = PruneEvents(old, now, 3600, 100)
	if !reflect.DeepEqual(removed, []int64{1}) {
		t.Fatalf("too-old=%v", removed)
	}
}

func TestOrderingsAndLimit(t *testing.T) {
	// Python-verified: list_runs[order]/reminders/health constants.
	runs := []Run{
		{RunID: "run_00000006", Depth: 1, CreatedAt: now},
		{RunID: "run_00000001", Depth: 0, CreatedAt: now},
		{RunID: "run_00000004", Depth: 1, CreatedAt: now},
	}
	got := ListRunsOrder(runs)
	if got[0].RunID != "run_00000001" || got[1].RunID != "run_00000004" || got[2].RunID != "run_00000006" {
		t.Fatalf("order=%v", []string{got[0].RunID, got[1].RunID, got[2].RunID})
	}
	rem := RestartReminders([]Run{{RunID: "a", State: "interrupted", FinishedAt: f64p(now)},
		{RunID: "b", State: "running"}, {RunID: "c", State: "interrupted", FinishedAt: f64p(now - 1)}})
	if len(rem) != 2 || rem[0].RunID != "c" || rem[1].RunID != "a" {
		t.Fatalf("reminders=%v", rem)
	}
	if err := PendingEventsLimit(0); err == nil || err.Error() != "limit must be positive" {
		t.Fatalf("limit err=%v", err)
	}
	if err := PendingEventsLimit(1); err != nil {
		t.Fatalf("limit ok: %v", err)
	}
}
