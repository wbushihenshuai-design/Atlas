package employeelogic

// Cross-language alignment: every "Python-verified" value below was produced by
// running the REAL Python owner on CPython 3.12.10 (win32) from the repo root with
// no source modification, via testdata/probe_employeelogic.py (double-run byte
// identical; recorded in testdata/probe_employeelogic.out.jsonl). models.py
// functions are called directly; repository transitions run on a real in-memory
// EmployeeRepository with time.time pinned and new_id deterministic; testing.py
// run_check runs against a fake subprocess so the owner produces tail/summary.

import (
	"reflect"
	"testing"
	"time"
)

const now = 1_700_000_000.0

func isoUTC(t *testing.T, s string) time.Time {
	t.Helper()
	v, err := time.Parse(time.RFC3339Nano, s)
	if err != nil {
		t.Fatalf("bad pin time %q: %v", s, err)
	}
	return v
}

func TestConstants(t *testing.T) {
	// Python-verified: constants pin.
	if !reflect.DeepEqual(Kinds, []string{"view", "work", "review"}) {
		t.Fatalf("Kinds=%v", Kinds)
	}
	if !reflect.DeepEqual(FixedRoles, []string{"scout", "analyst", "worker", "reviewer", "monitor"}) {
		t.Fatalf("FixedRoles=%v", FixedRoles)
	}
	if !reflect.DeepEqual(RoleKind, map[string]string{"scout": "view", "analyst": "view", "worker": "work", "reviewer": "review", "monitor": "view"}) {
		t.Fatalf("RoleKind=%v", RoleKind)
	}
	if !reflect.DeepEqual(ApprovalStrictness, map[string]int{"default": 0, "always": 1, "reject_required": 2}) {
		t.Fatalf("ApprovalStrictness=%v", ApprovalStrictness)
	}
	if !reflect.DeepEqual(CardFields, []string{"avatar", "parallel", "commands", "check"}) {
		t.Fatalf("CardFields=%v", CardFields)
	}
	if !reflect.DeepEqual(CheckStates, []string{"passed", "failed", "timeout", "stopped", "error"}) {
		t.Fatalf("CheckStates=%v", CheckStates)
	}
	for _, s := range []string{"cancelled", "failed", "succeeded"} {
		if !TerminalStates[s] {
			t.Fatalf("TerminalStates missing %s", s)
		}
	}
	for _, s := range []string{"queued", "running", "waiting_approval"} {
		if !ActiveStates[s] {
			t.Fatalf("ActiveStates missing %s", s)
		}
	}
	if DefaultParallel != 5 || MaxMCP != 3 || OutputTailLines != 40 || ReplayWindowSeconds != 3600 || ReplayCapacity != 10000 || SchemaVersion != 2 {
		t.Fatalf("scalar constants mismatch")
	}
	if !IsCheckState("passed") || IsCheckState("bogus") {
		t.Fatalf("IsCheckState broken")
	}
}

func TestParseDatetime(t *testing.T) {
	// Python-verified: parse_dt[*] pins (UTC isoformat values).
	ok := map[string]string{
		"2023-11-14T22:13:20Z":           "2023-11-14T22:13:20+00:00",
		"2023-11-14T22:13:20+00:00":      "2023-11-14T22:13:20+00:00",
		"2023-11-14T22:13:20+05:30":      "2023-11-14T16:43:20+00:00",
		"20231114T221320Z":               "2023-11-14T22:13:20+00:00",
		"2023-11-14T22:13:20.123456789Z": "2023-11-14T22:13:20.123456+00:00",
	}
	for in, want := range ok {
		got, err := ParseDatetime(in)
		if err != nil || !got.Equal(isoUTC(t, want)) {
			t.Fatalf("ParseDatetime(%q)=%v,%v want %s", in, got, err, want)
		}
	}
	naive := []string{"2023-11-14T22:13:20", "2023-11-14"}
	for _, in := range naive {
		_, err := ParseDatetime(in)
		if err == nil || err.Error() != "deadline_at must include an explicit timezone" {
			t.Fatalf("ParseDatetime(%q) err=%v", in, err)
		}
	}
	_, err := ParseDatetime("bad")
	if err == nil || err.Error() != "Invalid isoformat string: 'bad'" {
		t.Fatalf("bad err=%v", err)
	}
}

func TestISOTime(t *testing.T) {
	// Python-verified: iso_time[*] pins.
	cases := map[float64]string{
		now:               "2023-11-14T22:13:20Z",
		0:                 "1970-01-01T00:00:00Z",
		1700000000.5:      "2023-11-14T22:13:20.500000Z",
		1700000000.123456: "2023-11-14T22:13:20.123456Z",
		-1:                "1969-12-31T23:59:59Z",
	}
	for ts, want := range cases {
		if got := ISOTime(ts); got != want {
			t.Fatalf("ISOTime(%v)=%q want %q", ts, got, want)
		}
	}
}

func TestValidateBudget(t *testing.T) {
	// Python-verified: budget[*] pins (ValueError messages or ok).
	cases := []struct {
		name    string
		mutate  func(*Budget)
		wantErr string
	}{
		{"default", func(b *Budget) {}, ""},
		{"elapsed999", func(b *Budget) { b.MaxElapsedMs = 999 }, "invalid max_elapsed_ms"},
		{"elapsed1000", func(b *Budget) { b.MaxElapsedMs = 1000 }, ""},
		{"elapsed0", func(b *Budget) { b.MaxElapsedMs = 0 }, "invalid max_elapsed_ms"},
		{"steps0", func(b *Budget) { b.MaxSteps = 0 }, "max_steps must be positive"},
		{"steps-1", func(b *Budget) { b.MaxSteps = -1 }, "invalid max_steps"},
		{"steps1", func(b *Budget) { b.MaxSteps = 1 }, ""},
		{"tools0", func(b *Budget) { b.MaxToolCalls = 0 }, ""},
		{"input0", func(b *Budget) { b.MaxInputTokens = i64p(0) }, "max_input_tokens must be positive"},
		{"input-1", func(b *Budget) { b.MaxInputTokens = i64p(-1) }, "invalid max_input_tokens"},
		{"inputNone", func(b *Budget) { b.MaxInputTokens = nil }, ""},
		{"output0", func(b *Budget) { b.MaxOutputTokens = i64p(0) }, "max_output_tokens must be positive"},
		{"outputNone", func(b *Budget) { b.MaxOutputTokens = nil }, ""},
		{"badDeadline", func(b *Budget) { b.DeadlineAt = "bad" }, "Invalid isoformat string: 'bad'"},
		{"naiveDeadline", func(b *Budget) { b.DeadlineAt = "2023-11-14T22:13:20" }, "deadline_at must include an explicit timezone"},
		{"cost5", func(b *Budget) { b.MaxCostMicrousd = i64p(5) }, ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			b := DefaultBudget("2023-11-14T22:13:20Z")
			tc.mutate(&b)
			err := ValidateBudget(b)
			if tc.wantErr == "" {
				if err != nil {
					t.Fatalf("unexpected err %v", err)
				}
				return
			}
			if err == nil || err.Error() != tc.wantErr {
				t.Fatalf("err=%v want %q", err, tc.wantErr)
			}
		})
	}
}

func TestBudgetToDict(t *testing.T) {
	// Python-verified: budget.to_dict pin.
	want := map[string]any{
		"deadline_at": "2023-11-14T22:13:20Z", "max_elapsed_ms": int64(60000), "max_steps": int64(6),
		"max_tool_calls": int64(20), "max_input_tokens": int64(100000), "max_output_tokens": int64(16000),
		"max_cost_microusd": nil,
	}
	if !reflect.DeepEqual(DefaultBudget("2023-11-14T22:13:20Z").ToDict(), want) {
		t.Fatalf("got %v", DefaultBudget("2023-11-14T22:13:20Z").ToDict())
	}
}

func TestBudgetEffective(t *testing.T) {
	// Python-verified: budget.effective[far]/[parent]/[passed].
	b := DefaultBudget("2023-11-14T23:13:20Z")
	far, err := b.Effective(now, nil)
	if err != nil || far.DeadlineAt != "2023-11-14T22:14:20Z" {
		t.Fatalf("far=%+v,%v", far, err)
	}
	parent := now + 30
	pw, err := b.Effective(now, &parent)
	if err != nil || pw.DeadlineAt != "2023-11-14T22:13:50Z" {
		t.Fatalf("parent=%+v,%v", pw, err)
	}
	passed := DefaultBudget("2023-11-14T22:13:19Z")
	_, err = passed.Effective(now, nil)
	ae, ok := err.(*Error)
	if !ok || ae.Code != "BUDGET_EXCEEDED" || ae.Message != "deadline has already passed" {
		t.Fatalf("passed err=%v", err)
	}
}

func TestGroupPolicy(t *testing.T) {
	// Python-verified: policy[*].
	if !reflect.DeepEqual(DefaultGroupPolicy(), (GroupPolicy{MaxDepth: 2, MaxConcurrency: 4})) {
		t.Fatalf("default policy")
	}
	for _, p := range []GroupPolicy{{0, 4}, {2, 0}} {
		err := ValidateGroupPolicy(p)
		if err == nil || err.Error() != "max_depth and max_concurrency must be positive" {
			t.Fatalf("policy%v err=%v", p, err)
		}
	}
	if err := ValidateGroupPolicy(DefaultGroupPolicy()); err != nil {
		t.Fatalf("valid policy: %v", err)
	}
}

func TestValidateChildSpec(t *testing.T) {
	// Python-verified: child[*].
	good := ChildSpec{EmployeeID: "worker", Messages: []map[string]any{{"role": "user", "content": "hi"}},
		ApprovalPolicy: "default", Budget: DefaultBudget("2023-11-14T22:13:20Z")}
	if err := ValidateChildSpec(good); err != nil {
		t.Fatalf("good: %v", err)
	}
	bad := []struct {
		name string
		s    ChildSpec
		want string
	}{
		{"empty", ChildSpec{Messages: nil, ApprovalPolicy: "default"}, "messages must contain role and content"},
		{"no-role", ChildSpec{Messages: []map[string]any{{"content": "hi"}}, ApprovalPolicy: "default"}, "messages must contain role and content"},
		{"no-content", ChildSpec{Messages: []map[string]any{{"role": "user"}}, ApprovalPolicy: "default"}, "messages must contain role and content"},
		{"bad-policy", ChildSpec{Messages: good.Messages, ApprovalPolicy: "nope"}, "unknown approval_policy"},
	}
	for _, tc := range bad {
		t.Run(tc.name, func(t *testing.T) {
			err := ValidateChildSpec(tc.s)
			if err == nil || err.Error() != tc.want {
				t.Fatalf("err=%v want %q", err, tc.want)
			}
		})
	}
}

func TestValidateCard(t *testing.T) {
	// Python-verified: card[*] pins.
	cases := []struct {
		name    string
		mutate  func(*EmployeeCard)
		wantErr string
	}{
		{"default", func(c *EmployeeCard) {}, ""},
		{"kind-nope", func(c *EmployeeCard) { c.Kind = "nope" }, "kind must be one of ('view', 'work', 'review')"},
		{"kind-view", func(c *EmployeeCard) { c.Kind = "view" }, ""},
		{"parallel0", func(c *EmployeeCard) { c.Parallel = i64p(0) }, "parallel must be an integer in 1..10 or null (default 5)"},
		{"parallel11", func(c *EmployeeCard) { c.Parallel = i64p(11) }, "parallel must be an integer in 1..10 or null (default 5)"},
		{"parallel5", func(c *EmployeeCard) { c.Parallel = i64p(5) }, ""},
		{"parallelNone", func(c *EmployeeCard) { c.Parallel = nil }, ""},
		{"commands-view", func(c *EmployeeCard) { c.CommandsEnabled = true; c.Kind = "view" }, "commands can only be enabled for work/review kind employees"},
		{"commands-work", func(c *EmployeeCard) { c.CommandsEnabled = true; c.Kind = "work" }, ""},
		{"check-review", func(c *EmployeeCard) { c.CheckEnabled = true; c.Kind = "review" }, "check can only be enabled for view/work kind employees"},
		{"check-view", func(c *EmployeeCard) { c.CheckEnabled = true; c.Kind = "view" }, ""},
		{"mcp4", func(c *EmployeeCard) { c.MCP = []string{"a", "b", "c", "d"} }, "at most 3 MCP servers per employee"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			c := DefaultCard("e1", "N", "worker", "m")
			tc.mutate(&c)
			err := ValidateCard(c)
			if tc.wantErr == "" {
				if err != nil {
					t.Fatalf("unexpected %v", err)
				}
				return
			}
			if err == nil || err.Error() != tc.wantErr {
				t.Fatalf("err=%v want %q", err, tc.wantErr)
			}
		})
	}
}

func TestCardEffectiveParallelAndToDict(t *testing.T) {
	// Python-verified: card.effective_parallel[None]/[7], card.to_dict.
	c := DefaultCard("e", "n", "worker", "m")
	if c.EffectiveParallel() != 5 {
		t.Fatalf("None parallel")
	}
	c.Parallel = i64p(7)
	if c.EffectiveParallel() != 7 {
		t.Fatalf("7 parallel")
	}
	cd := DefaultCard("e1", "N", "worker", "m")
	cd.Skills = []string{"s1"}
	cd.Kind = "view"
	cd.Parallel = i64p(3)
	cd.MCP = []string{"a"}
	want := map[string]any{
		"employee_id": "e1", "name": "N", "role": "worker", "skills": []string{"s1"}, "model_ref": "m",
		"status": "active", "current_run_id": nil, "experience_summary": "", "created_at": float64(0),
		"updated_at": float64(0), "kind": "view", "avatar": nil, "parallel": int64(3),
		"commands_enabled": false, "check_enabled": false, "custom": true, "mcp": []string{"a"},
	}
	if !reflect.DeepEqual(cd.ToDict(), want) {
		t.Fatalf("got %v\nwant %v", cd.ToDict(), want)
	}
}

func TestHTTPStatus(t *testing.T) {
	// Mirrors router._http_error.
	cases := map[string]int{
		"EMPLOYEE_NOT_FOUND": 404, "RUN_NOT_FOUND": 404, "PERMISSION_DENIED": 403,
		"BUDGET_EXCEEDED": 422, "VALIDATION_FAILED": 400, "CARD_FIELD_FORBIDDEN": 409,
		"COMMANDS_FORBIDDEN": 409, "MCP_NOT_ALLOCATED": 409, "REVIEW_NOT_PENDING": 409,
		"PARENT_NOT_ACTIVE": 409, "STALE_RUN_ATTEMPT": 409,
	}
	for code, want := range cases {
		if got := (&Error{Code: code}).HTTPStatus(); got != want {
			t.Fatalf("%s → %d want %d", code, got, want)
		}
	}
}

func TestPythonRepr(t *testing.T) {
	// Python-verified: repr probes (repr_list/repr_str_*).
	if got := pythonListRepr([]string{"Z", "a-b", "x"}); got != "['Z', 'a-b', 'x']" {
		t.Fatalf("list repr=%s", got)
	}
	if got := pythonStrRepr("it's"); got != `"it's"` {
		t.Fatalf("quote repr=%s", got)
	}
	if got := pythonStrRepr(`say "hi"`); got != `'say "hi"'` {
		t.Fatalf("dquote repr=%s", got)
	}
	if got := pythonStrRepr(`it's "x"`); got != `'it\'s "x"'` {
		t.Fatalf("both repr=%s", got)
	}
	if got := pythonTupleRepr(Kinds); got != "('view', 'work', 'review')" {
		t.Fatalf("tuple repr=%s", got)
	}
}
