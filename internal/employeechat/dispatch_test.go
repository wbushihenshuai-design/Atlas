package employeechat

import (
	"fmt"
	"math"
	"testing"

	"atlas/internal/runorchestration"
)

// TestDispatchConstants pins the timeout matrices, spec texts and defaults.
func TestDispatchConstants(t *testing.T) {
	checkPin(t, "dispatch_constants", map[string]any{
		"fixed_timeouts": FixedTimeouts, "kind_timeouts": KindTimeouts,
		"temp_role": TempRoleTimeout, "temp_bare": TempBareTimeout,
		"flow_total_cap": FlowTotalCapSeconds, "foreground_switch": ForegroundSwitchSeconds,
		"default_wait": DefaultWait, "wait_min": WaitMin, "wait_max": WaitMax,
		"loop_test_min": LoopTestConfigMin, "loop_test_max": LoopTestConfigMax,
		"loop_test_default": LoopTestConfigDefault,
		"review_floor_code": ReviewFloorCode, "review_floor_research": ReviewFloorResearch,
		"batch_limit": DefaultBatchLimit, "turn_limit": DefaultTurnLimit,
		"meta_rule": DispatchMetaRule, "self_rule": DispatchSelfRule,
		"blocked_reply": SystemBlockedReply,
	})
}

// TestNormalizeTimeout pins normalize_timeout: bool/None → 0, positive ints kept,
// positive integral floats truncated, non-integral/negative/strings/containers →
// 0. (The 1e300 case is NOT pinned: Python returns a 300-digit int while Go
// saturates at MaxInt — the same documented divergence as runorchestration.)
func TestNormalizeTimeout(t *testing.T) {
	values := []struct {
		Value any
		Pin   string
	}{
		{nil, "norm_timeout[None]"}, {true, "norm_timeout[True]"}, {false, "norm_timeout[False]"},
		{0, "norm_timeout[0]"}, {1, "norm_timeout[1]"}, {300, "norm_timeout[300]"},
		{-5, "norm_timeout[-5]"}, {3.0, "norm_timeout[3.0]"}, {3.5, "norm_timeout[3.5]"},
		{0.0, "norm_timeout[0.0]"}, {math.Copysign(0, -1), "norm_timeout[-0.0]"},
		{math.Inf(1), "norm_timeout[inf]"}, {math.NaN(), "norm_timeout[nan]"},
		{"300", "norm_timeout['300']"}, {"300.0", "norm_timeout['300.0']"},
		{[]any{300}, "norm_timeout[[300]]"},
		{map[string]any{"a": 1}, "norm_timeout[{'a': 1}]"},
	}
	for _, tc := range values {
		tc := tc
		t.Run(tc.Pin, func(t *testing.T) { checkPin(t, tc.Pin, NormalizeTimeout(tc.Value)) })
	}
}

// TestDefaultTimeoutFor pins the §5.4 B2 timeout matrix over the probe's card ×
// role grid (indexed case names preserve the probe's iteration order).
func TestDefaultTimeoutFor(t *testing.T) {
	cards := []map[string]any{
		nil,
		{},
		{"custom": false, "role": "worker", "kind": "work"},
		{"custom": false, "role": "monitor", "kind": "view"},
		{"custom": false, "role": "reviewer", "kind": "review"},
		{"custom": false, "role": "unknown", "kind": "review"},
		{"custom": true, "role": "worker", "kind": "view"},
		{"custom": true, "role": "worker", "kind": "weird"},
		{"custom": true, "role": "worker"},
		{"role": "scout", "kind": "view"},
		{"custom": false, "role": "worker", "kind": "review"},
	}
	roles := []string{"", "", "scout", "worker", "reviewer", "monitor", "unknown"}
	index := 0
	for _, card := range cards {
		for _, role := range roles {
			name := fmt.Sprintf("default_timeout#%d", index)
			index++
			checkPin(t, name, DefaultTimeoutFor(card, role))
		}
	}
}

// TestResolveTimeout pins resolve_timeout: a written positive value wins,
// otherwise the card/role default applies.
func TestResolveTimeout(t *testing.T) {
	worker := map[string]any{"custom": false, "role": "worker"}
	viewCard := map[string]any{"custom": true, "kind": "view"}
	cases := []struct {
		Card    map[string]any
		Written any
	}{
		{nil, 30}, {nil, nil}, {worker, 0}, {worker, 7.0}, {worker, 1.5}, {viewCard, "abc"},
	}
	for _, tc := range cases {
		name := fmt.Sprintf("resolve_timeout[%s,%s]", pyJSON(mapOrNil(tc.Card)), pyReprAny(tc.Written))
		checkPin(t, name, ResolveTimeout(tc.Card, tc.Written, "worker"))
	}
}

// TestFlowTotalCap pins the 45-minute flow cap rule.
func TestFlowTotalCap(t *testing.T) {
	lists := [][]any{{}, {0}, {nil, 0}, {300}, {0, 3.5, nil}, {-1}, {1.0}}
	for _, timeouts := range lists {
		items := make([]any, len(timeouts))
		copy(items, timeouts)
		name := fmt.Sprintf("flow_cap[%s]", pyJSON(items))
		checkPin(t, name, FlowTotalCap(items))
	}
}

// TestBatchItemTimeouts pins the batch/item timeout merge (item wins when
// positive, otherwise the batch value).
func TestBatchItemTimeouts(t *testing.T) {
	pairs := []struct{ Outer, Item map[string]any }{
		{map[string]any{}, map[string]any{}},
		{map[string]any{"timeout_seconds": 120}, map[string]any{}},
		{map[string]any{"timeout_seconds": 120}, map[string]any{"timeout_seconds": 0}},
		{map[string]any{"timeout_seconds": 120},
			map[string]any{"timeout_seconds": 60, "test_seconds": 30}},
		{map[string]any{"timeout_seconds": 120, "test_seconds": 90, "review_seconds": 45},
			map[string]any{"timeout_seconds": 10, "test_seconds": 0, "review_seconds": nil}},
		{map[string]any{}, map[string]any{"timeout_seconds": true, "test_seconds": 2.5,
			"review_seconds": "7"}},
	}
	for index, pair := range pairs {
		checkPin(t, fmt.Sprintf("batch_timeouts#%d", index), BatchItemTimeouts(pair.Outer, pair.Item))
	}
}

// TestLoopTestTimeout pins the three-source loop-test timeout (the employees
// owner's variant, which is NOT runorchestration.LoopTestTimeout).
func TestLoopTestTimeout(t *testing.T) {
	cases := [][3]any{
		{nil, nil, nil}, {60, nil, nil}, {0, 300, 240}, {0, 0, nil}, {0, 900, nil},
		{0, 300, 900}, {0, 300, -1}, {0.5, 600, 120}, {30, 300, 300},
	}
	for _, tc := range cases {
		name := fmt.Sprintf("loop_test[%s,%s,%s]", pyReprAny(tc[0]), pyReprAny(tc[1]), pyReprAny(tc[2]))
		checkPin(t, name, LoopTestTimeout(tc[0], tc[1], tc[2]))
	}
}

// TestReviewTimeout pins the review floor by flow kind.
func TestReviewTimeout(t *testing.T) {
	cases := []struct {
		Supervisor any
		Reviewer   any
		Research   bool
	}{
		{nil, nil, false}, {0, 0, true}, {600, 240, false}, {100, 500, false},
		{"x", 240, true}, {120, nil, false},
	}
	for _, tc := range cases {
		name := fmt.Sprintf("review_timeout[%s,%s,%s]", pyReprAny(tc.Supervisor),
			pyReprAny(tc.Reviewer), pyReprAny(tc.Research))
		checkPin(t, name, ReviewTimeout(tc.Supervisor, tc.Reviewer, tc.Research))
	}
}

// TestWaitSeconds pins the wait bounds and the no_wait_cap escape.
func TestWaitSeconds(t *testing.T) {
	cases := []struct {
		Value     any
		NoWaitCap bool
	}{
		{nil, false}, {0, false}, {1, false}, {600, false}, {601, false}, {601, true},
		{300.0, false}, {3.5, false}, {"5", false},
	}
	for _, tc := range cases {
		name := fmt.Sprintf("wait[%s,%s]", pyReprAny(tc.Value), pyReprAny(tc.NoWaitCap))
		checkPin(t, name, WaitSeconds(tc.Value, tc.NoWaitCap))
	}
}

// TestShouldSwitchToBackground pins the ~9-minute / master-message switch.
func TestShouldSwitchToBackground(t *testing.T) {
	cases := []struct {
		Elapsed float64
		Arrived bool
		Pin     string
	}{
		{0, false, "switch[0,False]"}, {539.9, false, "switch[539.9,False]"},
		{540, false, "switch[540,False]"}, {541, false, "switch[541,False]"},
		{0, true, "switch[0,True]"}, {-1, false, "switch[-1,False]"},
		{1000, true, "switch[1000,True]"},
	}
	for _, tc := range cases {
		checkPin(t, tc.Pin, ShouldSwitchToBackground(tc.Elapsed, tc.Arrived))
	}
}

// TestDispatchQuota pins the §5.4 B9 batch/turn caps with their verbatim refusals.
func TestDispatchQuota(t *testing.T) {
	init := func(batchLimit, turnLimit int) map[string]any {
		return capValue(func() (any, error) {
			quota, err := NewDispatchQuota(batchLimit, turnLimit)
			if err != nil {
				return nil, err
			}
			return map[string]any{"batch_limit": quota.BatchLimit, "turn_limit": quota.TurnLimit,
				"turn_count": quota.TurnCount()}, nil
		})
	}
	for _, limits := range [][2]int{{10, 20}, {1, 1}, {0, 20}, {10, 0}, {2, 3}} {
		checkPin(t, fmt.Sprintf("quota_init[%d,%d]", limits[0], limits[1]), init(limits[0], limits[1]))
	}
	quota, err := NewDispatchQuota(10, 20)
	if err != nil {
		t.Fatalf("NewDispatchQuota: %v", err)
	}
	checkPin(t, "quota_check_batch_10", capValue(func() (any, error) { return nil, quota.CheckBatch(10) }))
	checkPin(t, "quota_check_batch_11", capValue(func() (any, error) { return nil, quota.CheckBatch(11) }))
	checkPin(t, "quota_consume_10", capValue(func() (any, error) { return nil, quota.Consume(10) }))
	checkPin(t, "quota_consume_10_again", capValue(func() (any, error) { return nil, quota.Consume(10) }))
	checkPin(t, "quota_consume_11", capValue(func() (any, error) { return nil, quota.Consume(11) }))
	checkPin(t, "quota_turn_count", quota.TurnCount())
	quota.BeginTurn()
	checkPin(t, "quota_after_begin", quota.TurnCount())
	checkPin(t, "quota_consume_20", capValue(func() (any, error) { return nil, quota.Consume(20) }))
	checkPin(t, "quota_consume_1", capValue(func() (any, error) { return nil, quota.Consume(1) }))
}

// TestQuotaMessagesMatchRunorchestration proves the employees DispatchQuota and
// the run-side employees_http mirror produce byte-identical refusals (the
// duplicated-by-owner spec text), while keeping their own error envelopes.
func TestQuotaMessagesMatchRunorchestration(t *testing.T) {
	quota, err := NewDispatchQuota(10, 20)
	if err != nil {
		t.Fatalf("NewDispatchQuota: %v", err)
	}
	if err := quota.CheckBatch(11); err == nil {
		t.Fatal("batch cap not enforced")
	} else if got, want := err.Error(), runorchestration.BatchLimitError(10).Message; got != want {
		t.Errorf("BATCH_LIMIT text diverges:\n  employees = %q\n  run       = %q", got, want)
	}
	for quota.TurnCount() < 20 {
		if err := quota.Consume(1); err != nil {
			t.Fatalf("Consume: %v", err)
		}
	}
	if err := quota.Consume(1); err == nil {
		t.Fatal("turn cap not enforced")
	} else if got, want := err.Error(), runorchestration.TurnLimitError(20, 1, 20).Message; got != want {
		t.Errorf("TURN_LIMIT text diverges:\n  employees = %q\n  run       = %q", got, want)
	}
}

// TestMaskWho pins the B16 masking (code-point length, ellipsis replacement).
func TestMaskWho(t *testing.T) {
	cases := []struct {
		Text  string
		Limit int
	}{
		{"", 20}, {"  ", 20}, {"abc", 20}, {"aaaaaaaaaaaaaaaaaaaa", 20},
		{"aaaaaaaaaaaaaaaaaaaaa", 20}, {"abcdefghij", 1}, {"abcdefghij", 0},
		{"团队名字很长很长很长", 5},
	}
	for _, tc := range cases {
		name := fmt.Sprintf("mask[%s,%d]", pyReprString(tc.Text), tc.Limit)
		checkPin(t, name, MaskWho(tc.Text, tc.Limit))
	}
}

// teamCards / teamRuns replicate probe_employeechat.py's CARDS_ROSTER/RUNS_TEAM.
func teamCards() []map[string]any {
	return []map[string]any{
		{"employee_id": "e1", "name": "阿工", "role": "worker", "kind": "work", "status": "active",
			"custom": true, "model_ref": "m1", "removed_at": nil},
		{"employee_id": "e2", "name": "阿工", "role": "worker", "kind": "work", "status": "active",
			"custom": true, "model_ref": ""},
		{"employee_id": "e3", "name": "小探", "role": "scout", "kind": "view", "status": "active",
			"custom": false, "model_ref": ""},
		{"employee_id": "e4", "name": "核对员", "role": "reviewer", "kind": "review", "custom": false,
			"model_ref": ""},
		{"employee_id": "e5", "name": "已停", "role": "worker", "kind": "work", "status": "paused",
			"custom": true, "model_ref": "m1"},
		{"employee_id": "e6", "name": "已删", "role": "worker", "kind": "work", "status": "active",
			"custom": true, "model_ref": "m1", "removed_at": 1},
		{"employee_id": "e7", "name": "STRASSE", "role": "worker", "kind": "work", "status": "active",
			"custom": true, "model_ref": "m1"},
	}
}

func teamRuns() []map[string]any {
	return []map[string]any{
		{"run_id": "r1", "parent_run_id": "root", "employee_id": "e1", "state": "running"},
		{"run_id": "r2", "parent_run_id": "root", "employee_id": "e2", "state": "waiting_approval"},
		{"run_id": "r3", "parent_run_id": "root", "employee_id": "e9", "state": "queued"},
		{"run_id": "r4", "parent_run_id": nil, "employee_id": "e1", "state": "running"},
		{"run_id": "r5", "parent_run_id": "root", "employee_id": nil, "state": "running"},
		{"run_id": "r6", "parent_run_id": "root", "employee_id": "e1", "state": "succeeded"},
		{"run_id": "r7", "parent_run_id": "root", "employee_id": "e3", "state": "failed"},
		{"run_id": "r8", "parent_run_id": "root", "employee_id": "e2", "state": "running"},
	}
}

// TestTeamSnapshot pins the team line (dedupe by name, recorded names for
// temporary/deleted helpers, waiting not busy).
func TestTeamSnapshot(t *testing.T) {
	checkPin(t, "team_snapshot", TeamSnapshot(teamCards(), teamRuns(),
		map[string]string{"e9": "临时帮手", "e2": "记录名"}))
	checkPin(t, "team_snapshot_empty", TeamSnapshot(nil, nil, nil))
}

// resolveSummary mirrors the probe's resolve_summary projection.
func resolveSummary(resolution DispatchResolution) map[string]any {
	var targetID any
	if resolution.Target != nil {
		targetID = stringOf(resolution.Target["employee_id"])
	}
	candidates := []any{}
	for _, card := range resolution.Candidates {
		candidates = append(candidates, stringOf(card["employee_id"]))
	}
	var reason any
	if resolution.RejectionReason != nil {
		reason = *resolution.RejectionReason
	}
	return map[string]any{
		"target_id": targetID, "temporary": resolution.Temporary, "candidates": candidates,
		"rejection_reason": reason, "timeout_seconds": resolution.TimeoutSeconds,
		"resolved": resolution.Resolved(),
	}
}

func strptr(value string) *string { return &value }

// TestResolveDispatchTarget pins the §5.4 R2/B3 resolver: id first, casefolded
// name second, unique match only, fixed roles vs temporary helpers, and the
// reviewer MODEL_NOT_CONFIGURED refusal.
func TestResolveDispatchTarget(t *testing.T) {
	cases := []ResolveOptions{
		{Employee: strptr("e1")},
		{Employee: strptr("阿工")},
		{Employee: strptr("阿工 ")},
		{Employee: strptr("")},
		{Employee: strptr("missing")},
		{Employee: strptr("STRASSE")},
		{Employee: strptr("strasse")},
		{Employee: strptr("Straße")},
		{Employee: strptr("已删")},
		{Employee: strptr("已停")},
		{Role: strptr("scout")},
		{Role: strptr("analyst")},
		{Role: strptr("reviewer")},
		{Role: strptr("worker")},
		{Role: strptr("unknown"), RolePrompt: strptr("自定义提示")},
		{Role: strptr("")},
		{},
		{Employee: strptr("e4")},
		{Role: strptr("reviewer")},
	}
	for index, opts := range cases {
		opts := opts
		t.Run(fmt.Sprintf("resolve#%d", index), func(t *testing.T) {
			checkPin(t, fmt.Sprintf("resolve#%d", index),
				resolveSummary(ResolveDispatchTarget(teamCards(), opts)))
		})
	}
	// Reviewer variants: the default model makes the target usable; an injected
	// model_configured callable overrides the check.
	checkPin(t, "resolve_reviewer_default_model", resolveSummary(ResolveDispatchTarget(teamCards(),
		ResolveOptions{Employee: strptr("e4"), DefaultModelRef: "dm"})))
	checkPin(t, "resolve_reviewer_configured", resolveSummary(ResolveDispatchTarget(teamCards(),
		ResolveOptions{Employee: strptr("e4"), ModelConfigured: func(map[string]any) bool { return true }})))
	checkPin(t, "resolve_reviewer_card_model", resolveSummary(ResolveDispatchTarget(teamCards(),
		ResolveOptions{Employee: strptr("e4")})))
}

// TestContinueGates pins the orchestrator's continue pre-checks in owner order
// (SERVICE_CLOSED, CONTINUE_TIMEOUT_REQUIRED, CONTINUE_PROCESS_GONE). The
// repository transition itself is employeelogic.ContinueDecision.
func TestContinueGates(t *testing.T) {
	type gate struct {
		Case     string
		Closed   bool
		Closing  bool
		Written  any
		Executed bool
	}
	gates := []gate{
		{"continue_closed", true, false, 30, false},
		{"continue_closing", false, true, 30, false},
		{"continue_bad_timeout", false, false, 0, false},
		{"continue_bad_timeout_float", false, false, 1.5, false},
		{"continue_bad_timeout_str", false, false, "30", false},
		{"continue_process_gone", false, false, 30, false},
		{"continue_timeout_wins_over_gone", false, false, 0, false},
	}
	for _, tc := range gates {
		tc := tc
		t.Run(tc.Case, func(t *testing.T) {
			seconds, err := ContinueGate(tc.Closed, tc.Closing, tc.Written, tc.Executed)
			if tc.Closed || tc.Closing || !tc.Executed {
				if err == nil {
					t.Fatalf("%s: gate accepted", tc.Case)
				}
				checkPin(t, tc.Case, errEnvelope(err))
				return
			}
			if err != nil {
				t.Fatalf("%s: %v", tc.Case, err)
			}
			if seconds <= 0 {
				t.Fatalf("%s: non-positive timeout", tc.Case)
			}
		})
	}
}

// TestRecoverGate pins the "stop owned tasks before recovery" gate; the
// interrupted-run recovery/reporting half stays in employeelogic.
func TestRecoverGate(t *testing.T) {
	checkPin(t, "recover_active", errEnvelope(RecoverGate(1)))
	if err := RecoverGate(0); err != nil {
		t.Fatalf("RecoverGate(0) = %v", err)
	}
}
