package runorchestration

// Cross-language alignment: every "Python-verified" value below was produced by
// executing the REAL Python owners on CPython 3.12.10 (win32) from the repo root
// via testdata/probe_runorchestration.py (output committed in
// testdata/probe_runorchestration.out.jsonl), with no source modification:
//
//   - orchestrator.AgentOrchestrator.execute driven end-to-end with a fake
//     model/registry sink/executor, so the tool-call vs final-answer routing,
//     the "tool_calls with no buffered call" edge, the step cap and the tool
//     result publication truncation are the real code paths' outputs;
//   - execution.estimate_tokens/messages_tokens/sanitize_error and a real
//     RunExecution for remaining_tool_budget; ContractEventBridge._check_output_budget
//     and ToolsExecutor.__call__ driven with fake clients (budget refusal,
//     allowed_tools refusal, indeterminate/unknown-effect, APPROVAL_INVALID,
//     success);
//   - dispatch.py module helpers and DispatchService._root_spec/_child_spec with
//     dispatch.datetime frozen IN-MEMORY to 2026-01-02T03:04:05.123Z (the local
//     deadline strings are probe inputs here: internal/runbudget owns that math);
//   - dispatch_batch driven with a fake dispatcher/resolver (all-or-nothing
//     rejections, batch/turn caps, foreground/background, root window);
//   - RepositoryRunSink.finish_run driven with a fake outbox/repository: the
//     terminal error selection (stashed error, the max_steps RuntimeError
//     mapping, the sanitized INTERNAL shape) and the recovery.reason pin;
//   - employees_http._LocalTurnQuota (the message texts and counter semantics)
//     and _map_employee_error.
//
// Known limits (see the package doc): encoding/json rejects the NaN/Infinity
// literals json.loads accepts and its JSONDecodeError text differs; Python ints
// are unbounded where Go saturates (1e300); pyInt covers decimal int/float/str
// only; pyRepr of non-printable Unicode uses unicode.IsPrint ≈ str.isprintable.

import (
	"encoding/json"
	"errors"
	"math"
	"os"
	"reflect"
	"strconv"
	"strings"
	"testing"
)

func asError(t *testing.T, err error) *Error {
	t.Helper()
	var re *Error
	if !errors.As(err, &re) {
		t.Fatalf("expected *runorchestration.Error, got %T: %v", err, err)
	}
	return re
}

func intPtr(v int) *int { return &v }

// jsonEqual compares a Go value against a literal JSON pin semantically.
func jsonEqual(t *testing.T, got any, wantJSON string) {
	t.Helper()
	var want any
	if err := json.Unmarshal([]byte(wantJSON), &want); err != nil {
		t.Fatalf("bad pin JSON %q: %v", wantJSON, err)
	}
	raw, err := json.Marshal(got)
	if err != nil {
		t.Fatalf("marshal %T: %v", got, err)
	}
	var gotAny any
	if err := json.Unmarshal(raw, &gotAny); err != nil {
		t.Fatalf("reparse %s: %v", raw, err)
	}
	if !reflect.DeepEqual(gotAny, want) {
		t.Errorf("got %s; Python-verified %s", raw, wantJSON)
	}
}

// ---------------------------------------------------------------------------
// turn routing / step loop
// ---------------------------------------------------------------------------

func TestRouteTurnCrossLanguage(t *testing.T) {
	// Python-verified (orchestrator probe): tool_calls + non-empty buffers routes
	// to tool execution; everything else is the final answer.
	cases := []struct {
		reason  string
		buffers int
		want    TurnRoute
	}{
		{"tool_calls", 1, RouteToolCalls},
		{"tool_calls", 3, RouteToolCalls},
		{"tool_calls", 0, RouteFinalAnswer}, // probe tool_calls_reason_no_buffers: succeeded
		{"stop", 2, RouteFinalAnswer},
		{"stop", 0, RouteFinalAnswer},
		{"length", 1, RouteFinalAnswer},
		{"", 1, RouteFinalAnswer},
		{"TOOL_CALLS", 1, RouteFinalAnswer}, // case-sensitive equality
	}
	for _, tc := range cases {
		if got := RouteTurn(tc.reason, tc.buffers); got != tc.want {
			t.Errorf("RouteTurn(%q, %d) = %v; want %v", tc.reason, tc.buffers, got, tc.want)
		}
	}
}

func TestToolCallAssemblyCrossLanguage(t *testing.T) {
	t.Run("id_fallback", func(t *testing.T) {
		// Python-verified: event.get("id") or f"call_{event['index']}".
		call := NewToolCall(7, "", "search")
		if call.ID != "call_7" || call.Type != "function" || call.Function.Name != "search" {
			t.Errorf("NewToolCall fallback = %+v", call)
		}
		if got := NewToolCall(0, "call_a", "alpha").ID; got != "call_a" {
			t.Errorf("provided id overwritten: %q", got)
		}
	})
	t.Run("argument_accumulation", func(t *testing.T) {
		call := NewToolCall(1, "c", "alpha")
		call.AppendArguments(`{"n":`)
		call.AppendArguments("1}")
		if call.Function.Arguments != `{"n":1}` {
			t.Errorf("arguments = %q", call.Function.Arguments)
		}
	})
	t.Run("sorted_indexes", func(t *testing.T) {
		// Python-verified (two_calls_order): [tool_buffers[i] for i in sorted(...)]
		// executes index 1 (alpha) BEFORE index 3 (beta) even though beta's
		// tool_call_start arrived first.
		buffers := map[int]string{3: "beta", 1: "alpha"}
		got := OrderedToolCalls(buffers)
		if !reflect.DeepEqual(got, []string{"alpha", "beta"}) {
			t.Errorf("OrderedToolCalls = %v; Python-verified [alpha beta]", got)
		}
		if got := OrderedToolCalls(map[int]string{}); len(got) != 0 {
			t.Errorf("empty buffers = %v", got)
		}
	})
}

func TestTruncateToolResultCrossLanguage(t *testing.T) {
	// Python-verified (orchestrator truncation case): a 16001-code-point result
	// (15999 'a' + "中文") publishes the first 16000 characters, whose tail is
	// "aaaa中" — a byte slice would split the rune.
	long := strings.Repeat("a", 15999) + "中文"
	got := TruncateToolResult(long)
	if n := len([]rune(got)); n != ToolResultPublishLimit {
		t.Fatalf("truncated length = %d runes; Python-verified 16000", n)
	}
	if !strings.HasSuffix(got, "aaaa中") {
		start := len(got) - 12
		if start < 0 {
			start = 0
		}
		t.Errorf("tail = %q; Python-verified %q", got[start:], "aaaa中")
	}
	if short := TruncateToolResult("abc"); short != "abc" {
		t.Errorf("short result changed: %q", short)
	}
	if empty := TruncateToolResult(""); empty != "" {
		t.Errorf("empty result changed: %q", empty)
	}
}

func TestParseArgumentsCrossLanguage(t *testing.T) {
	t.Run("valid", func(t *testing.T) {
		value, err := ParseArguments(`{"q":"x"}`, "search")
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if !reflect.DeepEqual(value, map[string]any{"q": "x"}) {
			t.Errorf("arguments = %#v", value)
		}
	})
	t.Run("empty_defaults_to_object", func(t *testing.T) {
		// Python-verified: `json.loads(... or "{}")` accepts an empty buffer.
		value, err := ParseArguments("", "search")
		if err != nil || !reflect.DeepEqual(value, map[string]any{}) {
			t.Errorf("empty arguments = %#v, %v", value, err)
		}
	})
	t.Run("invalid_prefix", func(t *testing.T) {
		// Python-verified error text starts
		// "ValueError: invalid JSON arguments for bad: Expecting value: line 1 column 6 (char 5)".
		// The decoder detail is Go's (documented divergence); the prefix is byte-identical.
		_, err := ParseArguments(`{"a":}`, "bad")
		if err == nil {
			t.Fatal("invalid JSON accepted")
		}
		if !strings.HasPrefix(err.Error(), "invalid JSON arguments for bad: ") {
			t.Errorf("error = %q; Python-verified prefix %q", err.Error(),
				"invalid JSON arguments for bad: ")
		}
	})
	t.Run("scalar_document", func(t *testing.T) {
		// Python-verified: json.loads("5") == 5 (not an object) is still valid JSON.
		value, err := ParseArguments("5", "n")
		if err != nil || value != float64(5) {
			t.Errorf("scalar = %#v, %v", value, err)
		}
	})
	t.Run("nan_divergence", func(t *testing.T) {
		// Python-verified: nan_arguments executes with {"a": NaN}; CPython's
		// json.loads accepts the non-standard literal, encoding/json does not.
		// Documented divergence, pinned as-is rather than "fixed".
		if _, err := ParseArguments(`{"a": NaN}`, "calc"); err == nil {
			t.Error("Go accepted NaN; divergence no longer pinned")
		}
	})
}

func TestStepCapCrossLanguage(t *testing.T) {
	for _, tc := range []struct {
		maxSteps int
		iters    int
	}{
		{6, 6}, {1, 1}, {0, 0}, {-2, 0},
	} {
		if got := StepIterations(tc.maxSteps); got != tc.iters {
			t.Errorf("StepIterations(%d) = %d; Python len(range()) = %d", tc.maxSteps, got, tc.iters)
		}
	}
	// Python-verified error strings (max_steps_one/zero/negative).
	if got := MaxStepsRuntimeText(1); got != "RuntimeError: agent exceeded max_steps=1" {
		t.Errorf("MaxStepsRuntimeText(1) = %q", got)
	}
	if got := MaxStepsRuntimeText(0); got != "RuntimeError: agent exceeded max_steps=0" {
		t.Errorf("MaxStepsRuntimeText(0) = %q", got)
	}
	if got := MaxStepsRuntimeText(-2); got != "RuntimeError: agent exceeded max_steps=-2" {
		t.Errorf("MaxStepsRuntimeText(-2) = %q", got)
	}
	// The finish_run prefix test is independent of the bound.
	if !IsMaxStepsRuntimeError(MaxStepsRuntimeText(99)) {
		t.Error("prefix test missed the step cap")
	}
	if IsMaxStepsRuntimeError("ValueError: invalid JSON arguments for bad: x") {
		t.Error("prefix test matched a non-step error")
	}
	e := MaxStepsBudgetError(6)
	if e.StatusCode != 422 || e.Code != CodeBudgetExceeded ||
		e.Message != "run exceeded max_steps" || e.Retryable {
		t.Errorf("MaxStepsBudgetError = %+v", e)
	}
	jsonEqual(t, e.Details, `{"max_steps": 6}`)
}

// ---------------------------------------------------------------------------
// tool-call budget / refusal
// ---------------------------------------------------------------------------

func TestRemainingToolBudgetCrossLanguage(t *testing.T) {
	// Python-verified remaining_budget (budget.max_tool_calls = 20):
	// used=0 reserved=0 → 20, 0/3 → 17, 20/0 → 0, 19/2 → -1, 25/0 → -5,
	// 5/15 → 0, 5/16 → -1; a row without the reserved key is 0.
	cases := []struct {
		max, used, reserved, want int
	}{
		{20, 0, 0, 20}, {20, 0, 3, 17}, {20, 20, 0, 0}, {20, 19, 2, -1},
		{20, 25, 0, -5}, {20, 5, 15, 0}, {20, 5, 16, -1}, {20, 5, 0, 15},
	}
	for _, tc := range cases {
		if got := RemainingToolBudget(tc.max, tc.used, tc.reserved); got != tc.want {
			t.Errorf("RemainingToolBudget(%d,%d,%d) = %d; Python-verified %d",
				tc.max, tc.used, tc.reserved, got, tc.want)
		}
	}
}

func TestPlanToolCallCrossLanguage(t *testing.T) {
	// Python-verified (ToolsExecutor.__call__ probe): the budget refusal happens
	// BEFORE the allowed_tools check and is NOT counted; the allowed_tools
	// refusal happens AFTER the increment and IS counted.
	cases := []struct {
		name      string
		allowed   []string
		remaining int
		dispo     ToolDisposition
		counted   bool
	}{
		{"search", []string{"search"}, 1, ToolExecute, true},
		{"search", []string{"search"}, 20, ToolExecute, true},
		{"other", []string{"search"}, 20, ToolRefuseForbidden, true},
		{"search", []string{"search"}, 0, ToolRefuseBudget, false},
		{"other", []string{"search"}, 0, ToolRefuseBudget, false}, // budget wins
		{"search", nil, 20, ToolRefuseForbidden, true},
		{"search", []string{"search"}, -1, ToolRefuseBudget, false},
	}
	for _, tc := range cases {
		plan := PlanToolCall(tc.name, tc.allowed, tc.remaining)
		if plan.Disposition != tc.dispo || plan.Counted != tc.counted {
			t.Errorf("PlanToolCall(%q, %v, %d) = %+v; Python-verified {%v %v}",
				tc.name, tc.allowed, tc.remaining, plan, tc.dispo, tc.counted)
		}
	}
	e := ExceededMaxToolCallsError()
	if e.StatusCode != 422 || e.Code != CodeBudgetExceeded || e.Message != "run exceeded max_tool_calls" {
		t.Errorf("ExceededMaxToolCallsError = %+v", e)
	}
}

func TestForbiddenToolFailureCrossLanguage(t *testing.T) {
	// Python-verified repr table (probe repr case) — the f-string {name!r} in
	// _failed_result, including quote selection, escapes and printable Unicode.
	cases := []struct {
		name string
		want string
	}{
		{"", "''"},
		{"x", "'x'"},
		{"it's", `"it's"`},
		{`a"b`, `'a"b'`},
		{"a'b\"c", `'a\'b"c'`},
		{`a\b`, `'a\\b'`},
		{"tab\there", `'tab\there'`},
		{"new\nline", `'new\nline'`},
		{"\x00\x7f", `'\x00\x7f'`},
		{"中", "'中'"},
		{"\u00a0", `'\xa0'`},
		{"🙂", "'🙂'"},
		{"a\rb", `'a\rb'`},
		{"\x1b", `'\x1b'`},
		{"both'\"quotes", `'both\'"quotes'`},
	}
	for _, tc := range cases {
		if got := pyRepr(tc.name); got != tc.want {
			t.Errorf("pyRepr(%q) = %s; Python-verified %s", tc.name, got, tc.want)
		}
	}
	// Python-verified forbidden case: status failed, text "ERROR: tool 'other'
	// is not allowed by this run", code FORBIDDEN, effect none + retry_safe true.
	failure := ForbiddenToolFailure("other")
	if failure.Status != "failed" || failure.Code != CodeForbidden ||
		failure.Text != "ERROR: tool 'other' is not allowed by this run" ||
		failure.Message != "tool 'other' is not allowed by this run" ||
		failure.EffectOutcome != "none" || !failure.RetrySafe {
		t.Errorf("ForbiddenToolFailure = %+v", failure)
	}
}

func TestClassifyToolResultCrossLanguage(t *testing.T) {
	// Python-verified tools_executor cases.
	cases := []struct {
		status, effect, code string
		want                 ToolOutcome
	}{
		{"succeeded", "", "", ToolOutcomeOK},
		{"indeterminate", "", "", ToolOutcomeIndeterminate},
		{"failed", "unknown", "", ToolOutcomeIndeterminate},
		{"failed", "", CodeApprovalInvalid, ToolOutcomeApprovalInvalid},
		{"failed", "", "OTHER", ToolOutcomeOK},
		{"indeterminate", "", CodeApprovalInvalid, ToolOutcomeIndeterminate}, // order
		{"queued", "", "", ToolOutcomeOK},
	}
	for _, tc := range cases {
		if got := ClassifyToolResult(tc.status, tc.effect, tc.code); got != tc.want {
			t.Errorf("ClassifyToolResult(%q,%q,%q) = %v; want %v",
				tc.status, tc.effect, tc.code, got, tc.want)
		}
	}
	unknown := ToolOutcomeUnknownError("call_x")
	if unknown.StatusCode != 422 || unknown.Code != CodeToolOutcomeUnknown ||
		unknown.Message != "tool outcome is unknown; automatic replay is forbidden" {
		t.Errorf("ToolOutcomeUnknownError = %+v", unknown)
	}
	jsonEqual(t, unknown.Details, `{"call_id": "call_x"}`)
	invalid := ApprovalInvalidError("call_y")
	if invalid.StatusCode != 422 || invalid.Code != CodeApprovalInvalid ||
		invalid.Message != "tool approval is invalid, expired or reused" {
		t.Errorf("ApprovalInvalidError = %+v", invalid)
	}
}

// ---------------------------------------------------------------------------
// token budgets
// ---------------------------------------------------------------------------

func TestEstimateTokensCrossLanguage(t *testing.T) {
	// Python-verified estimate_tokens sweep (CJK = U+3400–U+9FFF, U+F900–U+FAFF;
	// int(cjk + other/3.5) + 1; the empty string is 0).
	cases := []struct {
		text string
		want int
	}{
		{"", 0},
		{"a", 1},
		{"abc", 1},
		{"abcd", 2},
		{"中", 2},
		{"中文abc", 3},
		{"🙂", 1},
		{strings.Repeat("a", 100), 29},
		{strings.Repeat("中a", 50), 65},
		{"\u3400", 2}, // CJK extension A boundary
		{"\uf900", 2}, // compatibility ideograph boundary
		{"é", 1},
		{"e\u0301", 1},
		{"中\nabc\t", 3},
	}
	for _, tc := range cases {
		if got := EstimateTokens(tc.text); got != tc.want {
			t.Errorf("EstimateTokens(%q) = %d; Python-verified %d", tc.text, got, tc.want)
		}
	}
	// Python-verified messages_tokens: [] → 0; ["abc", "", ""] → 13;
	// one "中a"*10 message → 17.
	if got := MessagesTokens(nil); got != 0 {
		t.Errorf("MessagesTokens(nil) = %d; Python-verified 0", got)
	}
	if got := MessagesTokens([]string{"abc", "", ""}); got != 13 {
		t.Errorf("MessagesTokens(3) = %d; Python-verified 13", got)
	}
	if got := MessagesTokens([]string{strings.Repeat("中a", 10)}); got != 17 {
		t.Errorf("MessagesTokens(dict_content) = %d; Python-verified 17", got)
	}
}

func TestBudgetChecksCrossLanguage(t *testing.T) {
	// Python-verified output_budget: strict > (estimate == limit is allowed) and
	// a nil/None limit disables the check.
	outCases := []struct {
		estimate int
		limit    *int
		want     bool
	}{
		{10, intPtr(10), false},
		{11, intPtr(10), true},
		{10, nil, false},
		{0, intPtr(0), false},
		{1, intPtr(0), true},
		{999999, nil, false},
	}
	for _, tc := range outCases {
		if got := OutputBudgetExceeded(tc.estimate, tc.limit); got != tc.want {
			t.Errorf("OutputBudgetExceeded(%d, %v) = %v; want %v", tc.estimate, tc.limit, got, tc.want)
		}
	}
	for _, tc := range []struct {
		tokens int
		limit  *int
		want   bool
	}{
		{100, intPtr(100), false}, {101, intPtr(100), true}, {101, nil, false},
	} {
		if got := InputBudgetExceeded(tc.tokens, tc.limit); got != tc.want {
			t.Errorf("InputBudgetExceeded(%d, %v) = %v; want %v", tc.tokens, tc.limit, got, tc.want)
		}
	}
	out := OutputBudgetError()
	if out.StatusCode != 422 || out.Code != CodeBudgetExceeded ||
		out.Message != "model output exceeded max_output_tokens" {
		t.Errorf("OutputBudgetError = %+v", out)
	}
	in := InputBudgetError()
	if in.StatusCode != 422 || in.Code != CodeBudgetExceeded ||
		in.Message != "model input exceeds max_input_tokens; compaction required" {
		t.Errorf("InputBudgetError = %+v", in)
	}
}

// ---------------------------------------------------------------------------
// terminal error mapping / recovery
// ---------------------------------------------------------------------------

func TestSanitizeErrorCrossLanguage(t *testing.T) {
	// Python-verified sanitize_error outputs.
	cases := []struct{ in, want string }{
		{"RunError: run exceeded max_tool_calls", "RunError: run exceeded max_tool_calls"},
		{"ModelStreamError: upstream 500", "ModelStreamError: upstream 500"},
		{"BudgetExceeded: model input exceeds max_input_tokens",
			"BudgetExceeded: model input exceeds max_input_tokens"},
		{"ValueError: invalid JSON arguments for bad: Expecting property name",
			"ValueError: invalid JSON arguments for bad: Expecting property name"},
		{"Traceback: secret host path /srv/x", "run failed (Traceback)"},
		{"ValueError: something else", "run failed (ValueError)"},
		{"boom", "run failed (boom)"},
	}
	for _, tc := range cases {
		if got := SanitizeError(tc.in); got != tc.want {
			t.Errorf("SanitizeError(%q) = %q; Python-verified %q", tc.in, got, tc.want)
		}
	}
	long := "RunError: " + strings.Repeat("x", 2000)
	if got := SanitizeError(long); len([]rune(got)) != MaxErrorChars {
		t.Errorf("safe-prefix cap = %d chars; want %d", len([]rune(got)), MaxErrorChars)
	}
}

func TestTerminalErrorCrossLanguage(t *testing.T) {
	// Python-verified by driving the REAL RepositoryRunSink.finish_run (probe
	// case "sink") with a fake outbox/repository.
	t.Run("stashed_wins", func(t *testing.T) {
		stashed := OutputBudgetError()
		// Probe stashed_budget: code/message pass through verbatim (run_id is
		// bound later by the caller, so the pinned dict has none here).
		if got := TerminalError(stashed, "failed", MaxStepsRuntimeText(3), 3); got != stashed {
			t.Errorf("stashed error not returned verbatim: %+v", got)
		}
		unknown := ToolOutcomeUnknownError("call_x")
		got := TerminalError(unknown, "failed", "", 3)
		if got != unknown || got.Message != "tool outcome is unknown; automatic replay is forbidden" {
			t.Errorf("stashed TOOL_OUTCOME_UNKNOWN lost: %+v", got)
		}
		jsonEqual(t, got.Details, `{"call_id": "call_x"}`)
	})
	t.Run("step_cap_mapping", func(t *testing.T) {
		// Probe max_steps_failed: error text "RuntimeError: agent exceeded
		// max_steps=3" → {"code":"BUDGET_EXCEEDED","message":"run exceeded
		// max_steps","retryable":false,"details":{"max_steps":3}}.
		got := TerminalError(nil, "failed", MaxStepsRuntimeText(3), 3)
		if got == nil || got.Code != CodeBudgetExceeded || got.Message != "run exceeded max_steps" {
			t.Fatalf("step cap mapping = %+v", got)
		}
		jsonEqual(t, got.Details, `{"max_steps": 3}`)
	})
	t.Run("other_failure_is_internal", func(t *testing.T) {
		// Probe internal_failed/sanitized_valueerror: INTERNAL with the sanitized
		// message and stage=run.
		for _, tc := range []struct{ in, want string }{
			{"Traceback: /srv/secret", "run failed (Traceback)"},
			{"ValueError: something else", "run failed (ValueError)"},
		} {
			got := TerminalError(nil, "failed", tc.in, 3)
			if got == nil || got.Code != "INTERNAL" || got.Message != tc.want || got.StatusCode != 500 {
				t.Fatalf("internal mapping for %q = %+v", tc.in, got)
			}
			jsonEqual(t, got.Details, `{"stage": "run"}`)
		}
	})
	t.Run("non_failed_has_no_error", func(t *testing.T) {
		// Probe succeeded_with_error_text: the step-cap text on a SUCCEEDED run
		// still yields a null error, because finish_run's branches require "failed".
		if got := TerminalError(nil, "succeeded", MaxStepsRuntimeText(1), 1); got != nil {
			t.Errorf("succeeded run mapped an error: %+v", got)
		}
		if got := TerminalError(nil, "cancelled", "", 1); got != nil {
			t.Errorf("cancelled run mapped an error: %+v", got)
		}
	})
	t.Run("empty_failed_error", func(t *testing.T) {
		if got := TerminalError(nil, "failed", "", 6); got != nil {
			t.Errorf("empty error text mapped: %+v", got)
		}
	})
}

func TestRecoveryAndPendingToolCrossLanguage(t *testing.T) {
	if reason := RecoveryReason(nil); reason != nil {
		t.Errorf("RecoveryReason(nil) = %v", *reason)
	}
	if reason := RecoveryReason(OutputBudgetError()); reason != nil {
		t.Errorf("RecoveryReason(budget) = %v", *reason)
	}
	reason := RecoveryReason(ToolOutcomeUnknownError("call_x"))
	if reason == nil || *reason != "tool_outcome_unknown" {
		t.Errorf("RecoveryReason(TOOL_OUTCOME_UNKNOWN) = %v", reason)
	}
	jsonEqual(t, ToolOutcomeUnknownRecovery(0),
		`{"resumable": false, "checkpoint_seq": 0, "reason": "tool_outcome_unknown"}`)
	// Python-verified: only succeeded/failed/cancelled confirm a pending call.
	for _, status := range []string{"succeeded", "failed", "cancelled"} {
		if !PendingToolResolved(status) {
			t.Errorf("PendingToolResolved(%q) = false; Python-verified true", status)
		}
	}
	for _, status := range []string{"", "running", "queued", "approval_required", "indeterminate"} {
		if PendingToolResolved(status) {
			t.Errorf("PendingToolResolved(%q) = true; Python-verified false", status)
		}
	}
}

// ---------------------------------------------------------------------------
// dispatch timeout matrix
// ---------------------------------------------------------------------------

func TestNormalizeTimeoutCrossLanguage(t *testing.T) {
	// Python-verified _normalize_timeout sweep (bool is rejected first, None → 0,
	// non-positive numbers → 0, non-integral floats → 0, strings/lists → 0).
	cases := []struct {
		value any
		want  int
	}{
		{nil, 0}, {true, 0}, {false, 0}, {0, 0}, {-1, 0}, {5, 5},
		{3.0, 3}, {3.5, 0}, {-3.0, 0}, {-3.5, 0}, {0.0, 0},
		{math.Inf(1), 0}, {math.Inf(-1), 0}, {math.NaN(), 0},
		{"5", 0}, {[]any{5}, 0}, {1e6, 1000000},
	}
	for _, tc := range cases {
		if got := NormalizeTimeout(tc.value); got != tc.want {
			t.Errorf("NormalizeTimeout(%#v) = %d; Python-verified %d", tc.value, got, tc.want)
		}
	}
	// Python-verified 1e300 → a 300-digit int; Go saturates (documented divergence).
	if got := NormalizeTimeout(1e300); got != math.MaxInt {
		t.Errorf("NormalizeTimeout(1e300) = %d; want saturated MaxInt", got)
	}
}

func TestItemTimeoutsCrossLanguage(t *testing.T) {
	// Python-verified _local_item_timeouts with outer
	// {timeout_seconds: 10, test_seconds: 20, review_seconds: 30}.
	outer := map[string]any{"timeout_seconds": 10, "test_seconds": 20, "review_seconds": 30}
	cases := []struct {
		item map[string]any
		want map[string]int
	}{
		{map[string]any{}, map[string]int{"timeout_seconds": 10, "test_seconds": 20, "review_seconds": 30}},
		{map[string]any{"timeout_seconds": 5}, map[string]int{"timeout_seconds": 5, "test_seconds": 20, "review_seconds": 30}},
		{map[string]any{"timeout_seconds": 0, "test_seconds": -1, "review_seconds": nil},
			map[string]int{"timeout_seconds": 10, "test_seconds": 20, "review_seconds": 30}},
		// bool is not a number in Python: True → 0 → outer wins.
		{map[string]any{"timeout_seconds": 3.5, "test_seconds": true, "review_seconds": 900},
			map[string]int{"timeout_seconds": 10, "test_seconds": 20, "review_seconds": 900}},
		{map[string]any{"timeout_seconds": 7.0, "test_seconds": "9"},
			map[string]int{"timeout_seconds": 7, "test_seconds": 20, "review_seconds": 30}},
	}
	for i, tc := range cases {
		if got := ItemTimeouts(outer, tc.item); !reflect.DeepEqual(got, tc.want) {
			t.Errorf("ItemTimeouts(item%d) = %v; Python-verified %v", i, got, tc.want)
		}
	}
}

func TestFlowTotalCapCrossLanguage(t *testing.T) {
	// Python-verified _local_flow_cap: any positive integral timeout removes the
	// 45-minute cap; 3.5 is not integral, so it does NOT count.
	cases := []struct {
		timeouts []any
		capped   bool
	}{
		{[]any{}, true},
		{[]any{0}, true},
		{[]any{0, 0}, true},
		{[]any{nil, 0}, true},
		{[]any{-1}, true},
		{[]any{3.5}, true},
		{[]any{5, 0}, false},
		{[]any{0, 5}, false},
		{[]any{3.0}, false},
	}
	for _, tc := range cases {
		got := FlowTotalCap(tc.timeouts)
		if (got != nil) != tc.capped {
			t.Errorf("FlowTotalCap(%v) = %v; Python-verified capped=%v", tc.timeouts, got, tc.capped)
		}
		if got != nil && *got != FlowTotalCapSeconds {
			t.Errorf("FlowTotalCap(%v) = %d; Python-verified %d", tc.timeouts, *got, FlowTotalCapSeconds)
		}
	}
}

func TestWaitSecondsCrossLanguage(t *testing.T) {
	// Python-verified _local_wait_seconds (default 30, capped 600, no_wait_cap).
	cases := []struct {
		value    any
		capped   int
		uncapped int
	}{
		{nil, 30, 30}, {0, 30, 30}, {5, 5, 5}, {600, 600, 600}, {601, 600, 601},
		{900, 600, 900}, {-3, 30, 30}, {3.0, 3, 3}, {3.5, 30, 30}, {true, 30, 30},
		{"120", 30, 30},
	}
	for _, tc := range cases {
		if got := WaitSeconds(tc.value, false); got != tc.capped {
			t.Errorf("WaitSeconds(%#v, false) = %d; Python-verified %d", tc.value, got, tc.capped)
		}
		if got := WaitSeconds(tc.value, true); got != tc.uncapped {
			t.Errorf("WaitSeconds(%#v, true) = %d; Python-verified %d", tc.value, got, tc.uncapped)
		}
	}
}

func TestLoopTestTimeoutCrossLanguage(t *testing.T) {
	// Python-verified _loop_test_timeout local fallback: positive or 300.
	for _, tc := range []struct {
		value any
		want  int
	}{{nil, 300}, {0, 300}, {5, 5}, {3.5, 300}, {true, 300}} {
		if got := LoopTestTimeout(tc.value); got != tc.want {
			t.Errorf("LoopTestTimeout(%#v) = %d; Python-verified %d", tc.value, got, tc.want)
		}
	}
}

// ---------------------------------------------------------------------------
// dispatch spec budgets
// ---------------------------------------------------------------------------

func TestRootBudgetCrossLanguage(t *testing.T) {
	// Python-verified _root_spec budgets with deadline_seconds=2700 (the probe's
	// deadline_at is an input here: runbudget owns that computation).
	const deadline = "2026-01-02T03:49:05.123Z"
	cases := []struct {
		childCount int
		steps      int
		tools      int
		input      int
		output     int
	}{
		{0, 16, 40, 40000, 12000}, // n = max(1, 0)
		{1, 16, 40, 40000, 12000},
		{2, 22, 60, 60000, 16000},
		{5, 40, 120, 120000, 28000},
		{40, 250, 200, 820000, 168000}, // max_tool_calls capped at 200
	}
	for _, tc := range cases {
		got := RootBudget(deadline, 2700, tc.childCount)
		if got.DeadlineAt != deadline || got.MaxElapsedMs != 2700000 ||
			got.MaxSteps != tc.steps || got.MaxToolCalls != tc.tools ||
			got.MaxInputTokens != tc.input || got.MaxOutputTokens != tc.output {
			t.Errorf("RootBudget(n=%d) = %+v; Python-verified steps=%d tools=%d in=%d out=%d",
				tc.childCount, got, tc.steps, tc.tools, tc.input, tc.output)
		}
	}
	// Python-verified default: deadline_seconds=900 → 900000 ms.
	if got := RootBudget("2026-01-02T03:19:05.123Z", 900, 1); got.MaxElapsedMs != 900000 {
		t.Errorf("RootBudget(900s).MaxElapsedMs = %d; Python-verified 900000", got.MaxElapsedMs)
	}
}

func TestChildBudgetPins(t *testing.T) {
	// Python-verified _child_spec(defaults, timeout 300) → 300000/6/20/20000/4000.
	defaults, err := ChildBudget("2026-01-02T03:09:05.123Z", 300, map[string]any{})
	if err != nil {
		t.Fatalf("defaults: %v", err)
	}
	if defaults.MaxElapsedMs != 300000 || defaults.MaxSteps != 6 || defaults.MaxToolCalls != 20 ||
		defaults.MaxInputTokens != 20000 || defaults.MaxOutputTokens != 4000 {
		t.Errorf("ChildBudget defaults = %+v", defaults)
	}
	// Python-verified full item: max_steps 2, max_tool_calls 7, input 1234, output
	// 99, timeout 120 → 120000 ms.
	full, err := ChildBudget("2026-01-02T03:06:05.123Z", 120, map[string]any{
		"max_steps": 2, "max_tool_calls": 7, "max_input_tokens": 1234, "max_output_tokens": 99,
	})
	if err != nil {
		t.Fatalf("full: %v", err)
	}
	if full.MaxElapsedMs != 120000 || full.MaxSteps != 2 || full.MaxToolCalls != 7 ||
		full.MaxInputTokens != 1234 || full.MaxOutputTokens != 99 {
		t.Errorf("ChildBudget full = %+v", full)
	}
	// Python-verified timeout 0: max(1000, 0*1000) → 1000 ms.
	zero, err := ChildBudget("2026-01-02T03:04:05.123Z", 0, map[string]any{})
	if err != nil || zero.MaxElapsedMs != 1000 {
		t.Errorf("ChildBudget(timeout=0) = %+v, %v; Python-verified elapsed 1000", zero, err)
	}
	// Python-verified 3.9 → int() → 3.
	truncated, err := ChildBudget("2026-01-02T03:05:05.123Z", 60, map[string]any{"max_steps": 3.9})
	if err != nil || truncated.MaxSteps != 3 {
		t.Errorf("ChildBudget(max_steps=3.9) = %+v, %v; Python-verified 3", truncated, err)
	}
	// Explicit None is a Python TypeError (int(None)); Go reports an error.
	if _, err := ChildBudget("x", 60, map[string]any{"max_steps": nil}); err == nil {
		t.Error("ChildBudget(max_steps=None) should error like Python")
	}
}

func TestDispatchMaxConcurrency(t *testing.T) {
	// Python-verified: min(config, len(items)) then max(1, ...).
	cases := []struct{ configured, items, want int }{
		{3, 2, 2}, {3, 4, 3}, {3, 3, 3}, {0, 4, 1}, {3, 0, 1},
	}
	for _, tc := range cases {
		if got := DispatchMaxConcurrency(tc.configured, tc.items); got != tc.want {
			t.Errorf("DispatchMaxConcurrency(%d,%d) = %d; want %d", tc.configured, tc.items, got, tc.want)
		}
	}
}

func TestDispatchRootWindowsCrossLanguage(t *testing.T) {
	// Python-verified dispatch_batch root windows: any positive item timeout
	// removes the flow cap and root = max(timeouts) + 600; otherwise the
	// 45-minute flow cap wins so the max()+600 branch is never reached with an
	// all-zero list. An EMPTY list yields 900 (the `default=300`) but is
	// unreachable through dispatch_batch (an empty items list is a CONFLICT).
	capped := intPtr(FlowTotalCapSeconds)
	cases := []struct {
		timeouts []int
		cap      *int
		want     int
	}{
		{[]int{120, 120}, nil, 720},
		{[]int{0, 120}, nil, 720},
		{[]int{0, 0}, capped, 2700},
		{nil, nil, 900},
		{[]int{5}, nil, 605},
	}
	for _, tc := range cases {
		if got := BatchRootSeconds(tc.timeouts, tc.cap); got != tc.want {
			t.Errorf("BatchRootSeconds(%v, %v) = %d; Python-verified %d", tc.timeouts, tc.cap, got, tc.want)
		}
	}
	// Python-verified dispatch_flow root windows.
	flowCap := intPtr(2700)
	for _, tc := range []struct {
		timeout int
		cap     *int
		want    int
	}{{300, nil, 1800}, {120, nil, 1080}, {2700, flowCap, 2700}, {0, nil, 600}} {
		if got := FlowRootSeconds(tc.timeout, tc.cap); got != tc.want {
			t.Errorf("FlowRootSeconds(%d, %v) = %d; Python-verified %d", tc.timeout, tc.cap, got, tc.want)
		}
	}
}

func TestFlowTimeoutSecondsCrossLanguage(t *testing.T) {
	// Python-verified `timeouts["timeout_seconds"] or int(resolution.get("timeout_seconds") or 300)`.
	cases := []struct {
		itemTimeout int
		resolution  map[string]any
		want        int
	}{
		{0, map[string]any{}, 300},
		{0, map[string]any{"timeout_seconds": nil}, 300},
		{0, map[string]any{"timeout_seconds": 0}, 300},
		{0, map[string]any{"timeout_seconds": 120}, 120},
		{0, map[string]any{"timeout_seconds": 3.9}, 3},
		{0, map[string]any{"timeout_seconds": "120"}, 120},
		{0, map[string]any{"timeout_seconds": true}, 1}, // int(True) == 1
		{300, map[string]any{}, 300},
		{45, map[string]any{"timeout_seconds": 120}, 45},
	}
	for _, tc := range cases {
		got, err := FlowTimeoutSeconds(tc.itemTimeout, tc.resolution)
		if err != nil || got != tc.want {
			t.Errorf("FlowTimeoutSeconds(%d, %v) = %d, %v; Python-verified %d",
				tc.itemTimeout, tc.resolution, got, err, tc.want)
		}
	}
}

func TestChildTimeoutSecondsCrossLanguage(t *testing.T) {
	// Python-verified `timeout_s or 300`: only 0 takes the default; -5 is truthy.
	for _, tc := range []struct{ in, want int }{{0, 300}, {120, 120}, {-5, -5}} {
		if got := ChildTimeoutSeconds(tc.in); got != tc.want {
			t.Errorf("ChildTimeoutSeconds(%d) = %d; Python-verified %d", tc.in, got, tc.want)
		}
	}
}

func TestForegroundAndBackgroundCrossLanguage(t *testing.T) {
	// Python-verified: `wait_value is not None or body.get("wait", False)` — an
	// explicit 0 waits; only absent + falsy backgrounds.
	for _, tc := range []struct {
		value any
		flag  bool
		want  bool
	}{
		{nil, false, false}, {0, false, true}, {0, true, true}, {5, false, true}, {nil, true, true},
	} {
		if got := ForegroundWait(tc.value, tc.flag); got != tc.want {
			t.Errorf("ForegroundWait(%#v, %v) = %v; Python-verified %v", tc.value, tc.flag, got, tc.want)
		}
	}
	for _, state := range []string{"succeeded", "failed", "cancelled"} {
		if AggregateBackground(state) {
			t.Errorf("AggregateBackground(%q) = true; Python-verified false", state)
		}
	}
	for _, state := range []string{"running", "queued", "waiting_approval", "cancelling", "recovering", ""} {
		if !AggregateBackground(state) {
			t.Errorf("AggregateBackground(%q) = false; Python-verified true", state)
		}
	}
}

func TestFlowOutcomeCrossLanguage(t *testing.T) {
	// Python-verified: `"succeeded" if not loop.remainder else "failed"` — a
	// whitespace-only remainder still fails.
	for _, tc := range []struct{ remainder, want string }{
		{"", "succeeded"}, {"still broken", "failed"}, {" ", "failed"},
	} {
		if got := FlowFinalState(tc.remainder); got != tc.want {
			t.Errorf("FlowFinalState(%q) = %q; Python-verified %q", tc.remainder, got, tc.want)
		}
	}
	// Python-verified reviewer availability.
	if ReviewerAvailable(nil) {
		t.Error("ReviewerAvailable(nil) = true")
	}
	if !ReviewerAvailable(map[string]any{"target": map[string]any{"employee_id": "e"}}) {
		t.Error("resolved target without a reason should be available")
	}
	if !ReviewerAvailable(map[string]any{"target": map[string]any{"employee_id": "e"}, "rejection_reason": ""}) {
		t.Error("empty rejection reason is falsy")
	}
	if ReviewerAvailable(map[string]any{"target": map[string]any{"employee_id": "e"}, "rejection_reason": "offline"}) {
		t.Error("truthy rejection reason must be unavailable")
	}
}

// ---------------------------------------------------------------------------
// batch dispatch caps
// ---------------------------------------------------------------------------

func TestBatchRejectionCrossLanguage(t *testing.T) {
	cases := []struct {
		name       string
		resolution map[string]any
		rejected   bool
		reason     any
		candidates any
	}{
		{"reason_and_candidates", map[string]any{
			"target": nil, "temporary": nil, "rejection_reason": "reviewer offline",
			"candidates": []any{
				map[string]any{"employee_id": "emp_c"}, map[string]any{"employee_id": "emp_d"},
			},
		}, true, "reviewer offline", []any{
			map[string]any{"employee_id": "emp_c"}, map[string]any{"employee_id": "emp_d"},
		}},
		{"default_reason", map[string]any{"target": nil, "temporary": nil},
			true, "找不到员工。", []any{}},
		{"reason_only", map[string]any{
			"target": map[string]any{"employee_id": "emp_a"}, "rejection_reason": "nope",
		}, true, "nope", []any{}},
		{"resolved", map[string]any{"target": map[string]any{"employee_id": "emp_a"}}, false, nil, nil},
		{"temporary", map[string]any{"temporary": map[string]any{"persona": "x"}}, false, nil, nil},
		{"empty_reason_both_nil", map[string]any{
			"target": nil, "temporary": nil, "rejection_reason": "",
		}, true, "找不到员工。", []any{}},
		// Python `or` keeps a truthy non-list candidates value verbatim.
		{"weird_candidates", map[string]any{
			"target": nil, "temporary": nil, "candidates": "weird",
		}, true, "找不到员工。", "weird"},
	}
	for _, tc := range cases {
		rejection, ok := BatchRejection(2, tc.resolution)
		if ok != tc.rejected {
			t.Errorf("%s: rejected = %v; want %v", tc.name, ok, tc.rejected)
			continue
		}
		if !ok {
			continue
		}
		if rejection.Index != 2 || !reflect.DeepEqual(rejection.Reason, tc.reason) ||
			!reflect.DeepEqual(rejection.Candidates, tc.candidates) {
			t.Errorf("%s: rejection = %+v; Python-verified reason=%#v candidates=%#v",
				tc.name, rejection, tc.reason, tc.candidates)
		}
	}
}

func TestBatchRejectedErrorCrossLanguage(t *testing.T) {
	err := BatchRejectedError([]Rejection{{
		Index: 1, Reason: "reviewer offline",
		Candidates: []any{map[string]any{"employee_id": "emp_c"}, map[string]any{"employee_id": "emp_d"}},
	}})
	if err.StatusCode != 409 || err.Code != CodeConflict ||
		err.Message != "dispatch refused; nothing was dispatched" {
		t.Errorf("BatchRejectedError = %+v", err)
	}
	jsonEqual(t, err.Details, `{"rejections": [{"index": 1, "reason": "reviewer offline",
		"candidates": [{"employee_id": "emp_c"}, {"employee_id": "emp_d"}]}]}`)

	defaultReason := BatchRejectedError([]Rejection{{Index: 0, Reason: "找不到员工。", Candidates: []any{}}})
	jsonEqual(t, defaultReason.Details,
		`{"rejections": [{"index": 0, "reason": "找不到员工。", "candidates": []}]}`)
}

func TestTurnQuotaCrossLanguage(t *testing.T) {
	// Python-verified check_batch: rejected iff count > batch_limit.
	for _, tc := range []struct {
		limit, count int
		want         bool
	}{
		{2, 0, false}, {2, 1, false}, {2, 2, false}, {2, 3, true}, {2, 11, true},
		{10, 3, false}, {10, 11, true},
	} {
		quota := NewTurnQuota(tc.limit, 20)
		err := quota.CheckBatch(tc.count)
		if (err != nil) != tc.want {
			t.Errorf("CheckBatch(%d,%d) error=%v; Python-verified raised=%v",
				tc.limit, tc.count, err, tc.want)
			continue
		}
		if err == nil {
			continue
		}
		e := asError(t, err)
		if e.StatusCode != 409 || e.Code != CodeConflict ||
			e.Message != "错误: 一批最多 "+strconv.Itoa(tc.limit)+" 件，一件都没派。分两批派，或者把相近的几件合成一件。" {
			t.Errorf("BatchLimitError = %+v", e)
		}
		jsonEqual(t, e.Details, `{"employee_code": "BATCH_LIMIT"}`)
	}
	// Python-verified consume: over the cap refuses WITHOUT incrementing; the
	// message names the current count, the requested count and the cap.
	for _, tc := range []struct {
		turnLimit, start, count int
		ok                      bool
		after                   int
	}{
		{0, 0, 0, true, 0},
		{0, 0, 1, false, 0},
		{0, 0, 2, false, 0},
		{5, 0, 1, true, 1},
		{5, 4, 1, true, 5},
		{5, 4, 2, false, 4},
		{5, 5, 0, true, 5},
		{5, 5, 1, false, 5},
	} {
		quota := NewTurnQuota(10, tc.turnLimit)
		quota.TurnCount = tc.start
		err := quota.Consume(tc.count)
		if (err == nil) != tc.ok || quota.TurnCount != tc.after {
			t.Errorf("Consume(limit=%d,start=%d,count=%d) err=%v count=%d; Python-verified ok=%v after=%d",
				tc.turnLimit, tc.start, tc.count, err, quota.TurnCount, tc.ok, tc.after)
			continue
		}
		if err == nil {
			continue
		}
		e := asError(t, err)
		want := "错误: 这一轮已经派了 " + strconv.Itoa(tc.start) + " 件，再派 " +
			strconv.Itoa(tc.count) + " 件超过一轮上限 " + strconv.Itoa(tc.turnLimit) + " 件，一件都没派。"
		if e.Message != want {
			t.Errorf("TurnLimitError message = %q; Python-verified %q", e.Message, want)
		}
		jsonEqual(t, e.Details, `{"employee_code": "TURN_LIMIT"}`)
	}
	// Python-verified defaults and begin_turn reset.
	defaults := NewTurnQuota(DefaultQuotaBatchLimit, DefaultQuotaTurnLimit)
	if defaults.BatchLimit != 10 || defaults.TurnLimit != 20 {
		t.Errorf("quota defaults = %+v; Python-verified 10/20", defaults)
	}
	quota := NewTurnQuota(10, 20)
	if err := quota.Consume(3); err != nil {
		t.Fatalf("consume: %v", err)
	}
	quota.BeginTurn()
	if quota.TurnCount != 0 {
		t.Errorf("BeginTurn left count %d; Python-verified 0", quota.TurnCount)
	}
}

// ---------------------------------------------------------------------------
// dispatch error mapping
// ---------------------------------------------------------------------------

func TestMapSeamErrorCrossLanguage(t *testing.T) {
	// Python-verified _map_seam_error table. A code outside KNOWN_CODES keeps its
	// HTTP status but the contract code collapses to CONFLICT.
	cases := []struct {
		code     string
		message  string
		status   int
		contract string
	}{
		{"EMPLOYEE_NOT_FOUND", "employee emp_x not found", 404, "CONFLICT"},
		{"PERMISSION_DENIED", "not allowed", 403, "CONFLICT"},
		{"BUDGET_EXCEEDED", "parent budget exhausted", 422, "BUDGET_EXCEEDED"},
		{"VALIDATION_FAILED", "bad item", 400, "VALIDATION_FAILED"},
		{"WEIRD_CODE", "something", 409, "CONFLICT"},
		{"CONFLICT", "already", 409, "CONFLICT"},
		{"SOMETHING_NOT_FOUND", "gone", 404, "CONFLICT"}, // suffix rule
	}
	for _, tc := range cases {
		e := MapSeamError(tc.code, tc.message)
		if e.StatusCode != tc.status || e.Code != tc.contract || e.Message != tc.message || e.Retryable {
			t.Errorf("MapSeamError(%q) = %+v; Python-verified {%d %s %q}",
				tc.code, e, tc.status, tc.contract, tc.message)
		}
		jsonEqual(t, e.Details, `{"employee_code": "`+tc.code+`"}`)
	}
	// Python-verified message[:1024] truncation.
	long := MapSeamError("VALIDATION_FAILED", strings.Repeat("x", 2000))
	if len([]rune(long.Message)) != MaxErrorChars {
		t.Errorf("long seam message = %d chars; Python-verified %d", len([]rune(long.Message)), MaxErrorChars)
	}
	// An empty domain message falls back like RunError(message or "request failed").
	if got := MapSeamError("WEIRD_CODE", ""); got.Message != "request failed" {
		t.Errorf("empty seam message = %q; Python-verified %q", got.Message, "request failed")
	}
}

func TestMapEmployeeErrorCrossLanguage(t *testing.T) {
	// Python-verified _map_employee_error detail branch.
	e := MapEmployeeError(404, "EMPLOYEE_NOT_FOUND", "missing")
	if e.StatusCode != 404 || e.Code != CodeConflict || e.Message != "missing" {
		t.Errorf("MapEmployeeError = %+v", e)
	}
	jsonEqual(t, e.Details, `{"employee_code": "EMPLOYEE_NOT_FOUND"}`)
	unknown := MapEmployeeError(409, "WEIRD", "")
	if unknown.StatusCode != 409 || unknown.Code != CodeConflict ||
		unknown.Message != "employee dispatch failed" {
		t.Errorf("MapEmployeeError unknown = %+v", unknown)
	}
	known := MapEmployeeError(409, "CONFLICT", "already")
	if known.Code != CodeConflict {
		t.Errorf("known contract code collapsed: %+v", known)
	}
	long := MapEmployeeError(404, "EMPLOYEE_NOT_FOUND", strings.Repeat("y", 1100))
	if len([]rune(long.Message)) != MaxErrorChars {
		t.Errorf("employee message = %d chars; Python-verified %d", len([]rune(long.Message)), MaxErrorChars)
	}
}

// ---------------------------------------------------------------------------
// probe reproducibility: the committed JSONL must agree with the Go port
// ---------------------------------------------------------------------------

func loadProbe(t *testing.T) map[string]json.RawMessage {
	t.Helper()
	data, err := os.ReadFile("testdata/probe_runorchestration.out.jsonl")
	if err != nil {
		t.Fatalf("read probe output: %v", err)
	}
	out := map[string]json.RawMessage{}
	for _, line := range strings.Split(strings.TrimSpace(string(data)), "\n") {
		var record struct {
			Case string          `json:"case"`
			Out  json.RawMessage `json:"out"`
		}
		if err := json.Unmarshal([]byte(line), &record); err != nil {
			t.Fatalf("parse probe line: %v", err)
		}
		out[record.Case] = record.Out
	}
	return out
}

func TestProbeOutputReproducible(t *testing.T) {
	probe := loadProbe(t)
	// The probe's case list is part of the contract of this testdata file.
	wantCases := []string{
		"python", "orchestrator", "tokens", "remaining_budget", "output_budget",
		"tools_executor", "sink", "dispatch_timeouts", "dispatch_specs", "dispatch_batch",
		"dispatch_errors", "quota", "inline", "repr",
	}
	for _, name := range wantCases {
		if _, ok := probe[name]; !ok {
			t.Errorf("probe output is missing case %q", name)
		}
	}
	var header struct {
		Version  string `json:"version"`
		Platform string `json:"platform"`
	}
	if err := json.Unmarshal(probe["python"], &header); err != nil {
		t.Fatalf("python header: %v", err)
	}
	if !strings.HasPrefix(header.Version, "3.12") {
		t.Errorf("probe ran on CPython %q; pins are 3.12.10", header.Version)
	}

	// tokens.estimate_tokens keys are json.dumps(text): recompute every pin.
	var tokens struct {
		EstimateTokens map[string]int `json:"estimate_tokens"`
	}
	if err := json.Unmarshal(probe["tokens"], &tokens); err != nil {
		t.Fatalf("tokens case: %v", err)
	}
	for key, want := range tokens.EstimateTokens {
		var text string
		if err := json.Unmarshal([]byte(key), &text); err != nil {
			t.Fatalf("token key %q: %v", key, err)
		}
		if got := EstimateTokens(text); got != want {
			t.Errorf("EstimateTokens(%q) = %d; probe pinned %d", text, got, want)
		}
	}

	// repr keys are json.dumps(name); recompute pyRepr for every pin.
	var reprPins map[string]string
	if err := json.Unmarshal(probe["repr"], &reprPins); err != nil {
		t.Fatalf("repr case: %v", err)
	}
	for key, want := range reprPins {
		var name string
		if err := json.Unmarshal([]byte(key), &name); err != nil {
			t.Fatalf("repr key %q: %v", key, err)
		}
		if got := pyRepr(name); got != want {
			t.Errorf("pyRepr(%q) = %q; probe pinned %q", name, got, want)
		}
	}

	// dispatch_timeouts.flow_cap / wait_seconds / loop_test_timeout are emitted
	// as indexed keys over a fixed input list; re-run the same inputs.
	var timeouts struct {
		FlowCap     map[string]*int `json:"flow_cap"`
		WaitSeconds map[string]struct {
			Capped int `json:"capped"`
			NoCap  int `json:"no_cap"`
		} `json:"wait_seconds"`
		LoopTestTimeout map[string]int `json:"loop_test_timeout"`
	}
	if err := json.Unmarshal(probe["dispatch_timeouts"], &timeouts); err != nil {
		t.Fatalf("dispatch_timeouts case: %v", err)
	}
	capInputs := [][]any{
		{}, {0}, {0, 0}, {nil, 0}, {5, 0}, {0, 5}, {3.5}, {3.0}, {-1},
	}
	for i, inputs := range capInputs {
		pin, ok := timeouts.FlowCap["cap"+strconv.Itoa(i)]
		if !ok {
			t.Fatalf("missing flow_cap pin cap%d", i)
		}
		got := FlowTotalCap(inputs)
		if (got != nil) != (pin != nil) || (got != nil && *got != *pin) {
			t.Errorf("FlowTotalCap(%v) = %v; probe pinned %v", inputs, got, pin)
		}
	}
	waitInputs := []any{nil, 0, 5, 600, 601, 900, -3, 3.0, 3.5, true, "120"}
	for i, value := range waitInputs {
		pin, ok := timeouts.WaitSeconds["w"+strconv.Itoa(i)]
		if !ok {
			t.Fatalf("missing wait_seconds pin w%d", i)
		}
		if got := WaitSeconds(value, false); got != pin.Capped {
			t.Errorf("WaitSeconds(%#v,false) = %d; probe pinned %d", value, got, pin.Capped)
		}
		if got := WaitSeconds(value, true); got != pin.NoCap {
			t.Errorf("WaitSeconds(%#v,true) = %d; probe pinned %d", value, got, pin.NoCap)
		}
	}
	loopInputs := []any{nil, 0, 5, 3.5, true}
	for i, value := range loopInputs {
		pin, ok := timeouts.LoopTestTimeout["v"+strconv.Itoa(i)]
		if !ok {
			t.Fatalf("missing loop_test_timeout pin v%d", i)
		}
		if got := LoopTestTimeout(value); got != pin {
			t.Errorf("LoopTestTimeout(%#v) = %d; probe pinned %d", value, got, pin)
		}
	}
}
