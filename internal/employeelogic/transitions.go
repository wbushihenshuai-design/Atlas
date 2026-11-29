package employeelogic

import (
	"fmt"
	"math"
	"sort"
	"strings"
)

// Run mirrors the runs-row fields the pure transition guards read.
type Run struct {
	RunID           string
	RootID          string
	ParentRunID     *string
	EmployeeID      *string
	WorkspaceID     string
	State           string
	CancelRequested bool
	Attempt         int64
	Depth           int64
	ApprovalPolicy  string
	Scopes          []string
	AllowedTools    []string
	Budget          Budget
	Policy          GroupPolicy
	Steps           int64
	ToolCalls       int64
	InputTokens     int64
	OutputTokens    int64
	PendingTool     any
	Output          string
	CreatedAt       float64
	FinishedAt      *float64
}

// Card mirrors the employee_cards-row fields the pure roster guards read.
type Card struct {
	EmployeeID      string
	Status          string
	Custom          bool
	RemovedAt       *float64
	ModelRef        string
	Kind            string
	CommandsEnabled bool
	MCP             []string
}

// ChildPlan mirrors the pure outcome of create_child (minus the effectful insert).
type ChildPlan struct {
	Depth          int64
	Scopes         []string
	Tools          []string
	Workspace      string
	ApprovalPolicy string
	Budget         Budget
}

func intersectSorted(a, b []string) []string {
	set := map[string]bool{}
	for _, x := range a {
		set[x] = true
	}
	var out []string
	seen := map[string]bool{}
	for _, x := range b {
		if set[x] && !seen[x] {
			seen[x] = true
			out = append(out, x)
		}
	}
	sort.Strings(out)
	return strSlice(out)
}

// ValidateEmployeeStatus mirrors create_employee/set_employee_status' ValueError.
func ValidateEmployeeStatus(status string) error {
	if !validStatus(status) {
		return fmt.Errorf("invalid employee status")
	}
	return nil
}

// GetEmployee mirrors get_employee's not-found/removed decisions.
func GetEmployee(card *Card, employeeID string, includeRemoved bool) error {
	if card == nil {
		return newError("EMPLOYEE_NOT_FOUND", fmt.Sprintf("unknown employee_id: %s", employeeID))
	}
	if card.RemovedAt != nil && !includeRemoved {
		return newError("EMPLOYEE_NOT_FOUND", fmt.Sprintf("unknown employee_id: %s", employeeID))
	}
	return nil
}

// RemoveEmployeeDecision mirrors remove_employee's custom-only guard (spec §5.4 R5).
func RemoveEmployeeDecision(card *Card) error {
	if !card.Custom {
		return newError("EMPLOYEE_NOT_REMOVABLE", "only custom employees can be removed")
	}
	return nil
}

// CreateChildDecision mirrors create_child's pure guards in owner order, then the
// scope/tool intersections, approval strictness, effective budget and reservation.
// reserved holds the budgets of the parent's active children (queued/running/
// waiting_approval). parentRunID is used for the RUN_NOT_FOUND message.
func CreateChildDecision(parentRunID string, parent *Run, root *Run, employee *Card, spec ChildSpec, reserved []Budget, now float64) (ChildPlan, error) {
	if spec.Budget.MaxCostMicrousd != nil {
		return ChildPlan{}, BudgetExceeded("cost budget requires a priced model deployment policy")
	}
	if parent == nil {
		return ChildPlan{}, newError("RUN_NOT_FOUND", parentRunID)
	}
	if !ActiveStates[parent.State] || parent.CancelRequested {
		return ChildPlan{}, newError("PARENT_NOT_ACTIVE", "a terminal or cancelling parent cannot create children")
	}
	if employee == nil || employee.RemovedAt != nil {
		return ChildPlan{}, newError("EMPLOYEE_NOT_FOUND", spec.EmployeeID)
	}
	if employee.Status != "active" {
		return ChildPlan{}, newError("EMPLOYEE_NOT_ACTIVE", fmt.Sprintf("employee is %s", employee.Status))
	}
	depth := parent.Depth + 1
	if depth > root.Policy.MaxDepth {
		return ChildPlan{}, BudgetExceeded(fmt.Sprintf("maximum child depth %d exceeded", root.Policy.MaxDepth))
	}
	workspace := spec.WorkspaceID
	if workspace == "" {
		workspace = parent.WorkspaceID
	}
	if workspace != parent.WorkspaceID {
		return ChildPlan{}, PermissionDenied("child workspace must equal parent workspace")
	}
	scopes := intersectSorted(spec.Scopes, parent.Scopes)
	parentTools := parent.AllowedTools
	if len(parentTools) == 0 {
		parentTools = spec.AllowedTools
	}
	tools := intersectSorted(spec.AllowedTools, parentTools)
	if parent.Depth > 0 {
		tools = intersectSorted(tools, parent.AllowedTools)
	}
	strictness := ApprovalStrictness[spec.ApprovalPolicy]
	parentStrictness := ApprovalStrictness[parent.ApprovalPolicy]
	if strictness < parentStrictness {
		return ChildPlan{}, PermissionDenied("child approval policy cannot be looser than parent")
	}
	parentDeadline, err := parent.Budget.DeadlineTS()
	if err != nil {
		return ChildPlan{}, err
	}
	budget, err := spec.Budget.Effective(now, &parentDeadline)
	if err != nil {
		return ChildPlan{}, err
	}
	if err := CheckReservation(parent, spec.Budget, reserved); err != nil {
		return ChildPlan{}, err
	}
	return ChildPlan{Depth: depth, Scopes: scopes, Tools: tools, Workspace: workspace,
		ApprovalPolicy: spec.ApprovalPolicy, Budget: budget}, nil
}

// CheckReservation mirrors repository._check_reservation: for each finite parent
// limit, a None child limit is refused; used = parent usage + sum of active
// children's reserved limits; used+requested > parent_limit → BUDGET_EXCEEDED.
func CheckReservation(parent *Run, requested Budget, reserved []Budget) error {
	type field struct {
		name      string
		parentLim *int64
		reqLim    *int64
		usage     int64
		reserve   func(Budget) *int64
	}
	fields := []field{
		{"max_steps", &parent.Budget.MaxSteps, &requested.MaxSteps, parent.Steps, func(b Budget) *int64 { return &b.MaxSteps }},
		{"max_tool_calls", &parent.Budget.MaxToolCalls, &requested.MaxToolCalls, parent.ToolCalls, func(b Budget) *int64 { return &b.MaxToolCalls }},
		{"max_input_tokens", parent.Budget.MaxInputTokens, requested.MaxInputTokens, parent.InputTokens, func(b Budget) *int64 { return b.MaxInputTokens }},
		{"max_output_tokens", parent.Budget.MaxOutputTokens, requested.MaxOutputTokens, parent.OutputTokens, func(b Budget) *int64 { return b.MaxOutputTokens }},
	}
	for _, f := range fields {
		if f.parentLim == nil {
			continue
		}
		if f.reqLim == nil {
			return BudgetExceeded(fmt.Sprintf("child %s must be finite under a finite parent budget", f.name))
		}
		used := f.usage
		for _, r := range reserved {
			if v := f.reserve(r); v != nil {
				used += *v
			}
		}
		if used+*f.reqLim > *f.parentLim {
			left := *f.parentLim - used
			if left < 0 {
				left = 0
			}
			return BudgetExceeded(fmt.Sprintf("parent %s has %d left, requested %d", f.name, left, *f.reqLim))
		}
	}
	return nil
}

// CanMarkRootRunning mirrors mark_root_running's UPDATE guard (root only, queued/
// waiting_approval, not cancelling). A nil run is RUN_NOT_FOUND in the owner.
func CanMarkRootRunning(run *Run) bool {
	return run != nil && run.ParentRunID == nil &&
		(run.State == "queued" || run.State == "waiting_approval") && !run.CancelRequested
}

// CanMarkRunning mirrors mark_running's UPDATE guard (attempt match, queued, not cancelling).
func CanMarkRunning(run *Run, attempt int64) bool {
	return run != nil && run.Attempt == attempt && run.State == "queued" && !run.CancelRequested
}

// Checkpoint mirrors checkpoint's stale/non-running rejection.
func Checkpoint(run *Run, attempt int64) error {
	if run == nil || run.Attempt != attempt || run.State != "running" {
		return newError("STALE_RUN_ATTEMPT", "checkpoint rejected for stale or non-running attempt")
	}
	return nil
}

// Usage holds consume_usage deltas (zero deltas are ignored by the owner).
type Usage struct {
	Steps        int64
	ToolCalls    int64
	InputTokens  int64
	OutputTokens int64
}

// ConsumeUsage mirrors consume_usage's pure checks: negative deltas → ValueError;
// walking the run chain (child first, then ancestors), any finite limit exceeded →
// BUDGET_EXCEEDED naming the run and the offending ancestor. chain must be ordered
// from the target run up through its ancestors.
func ConsumeUsage(chain []Run, runID string, delta Usage) error {
	type d struct {
		name   string
		limit  string
		amount int64
		usage  func(Run) int64
		lim    func(Budget) *int64
	}
	all := []d{
		{"steps", "max_steps", delta.Steps, func(r Run) int64 { return r.Steps }, func(b Budget) *int64 { return &b.MaxSteps }},
		{"tool_calls", "max_tool_calls", delta.ToolCalls, func(r Run) int64 { return r.ToolCalls }, func(b Budget) *int64 { return &b.MaxToolCalls }},
		{"input_tokens", "max_input_tokens", delta.InputTokens, func(r Run) int64 { return r.InputTokens }, func(b Budget) *int64 { return b.MaxInputTokens }},
		{"output_tokens", "max_output_tokens", delta.OutputTokens, func(r Run) int64 { return r.OutputTokens }, func(b Budget) *int64 { return b.MaxOutputTokens }},
	}
	var active []d
	for _, x := range all {
		if x.amount != 0 {
			active = append(active, x)
		}
	}
	if len(active) == 0 {
		return nil
	}
	for _, x := range active {
		if x.amount < 0 {
			return fmt.Errorf("usage deltas must be non-negative")
		}
	}
	for _, run := range chain {
		for _, x := range active {
			lim := x.lim(run.Budget)
			if lim != nil && x.usage(run)+x.amount > *lim {
				return BudgetExceeded(fmt.Sprintf("%s or ancestor %s exceeded %s", runID, run.RunID, x.limit))
			}
		}
	}
	return nil
}

// FinishDecision mirrors _finish's guard + experience summary. Returns whether the
// transition applies and the experience_summary to write ("" when none). The
// cancel guard applies only to succeeded/failed (cancelled is allowed while cancelling).
func FinishDecision(run *Run, attempt int64, state string, output string) (bool, string) {
	if run == nil {
		return false, ""
	}
	if run.Attempt != attempt || run.State != "running" {
		return false, ""
	}
	if (state == "succeeded" || state == "failed") && run.CancelRequested {
		return false, ""
	}
	experience := ""
	if state == "succeeded" && run.EmployeeID != nil {
		summary := runeSlice(strings.ReplaceAll(strings.TrimSpace(output), "\n", " "), 500)
		if summary != "" {
			experience = fmt.Sprintf("Latest successful run %s: %s", run.RunID, summary)
		}
	}
	return true, experience
}

// CanMarkWaiting mirrors mark_waiting's UPDATE guard.
func CanMarkWaiting(run *Run, attempt int64) bool {
	return run != nil && run.Attempt == attempt && run.State == "running" && !run.CancelRequested
}

// ReviewDecision mirrors review: only a waiting run can be reviewed; approved →
// succeeded (no code), rejected → cancelled (REVIEW_REJECTED). error_message is the
// caller's note.
func ReviewDecision(run *Run, approved bool) (string, *string, error) {
	if run == nil || run.State != "waiting_approval" {
		return "", nil, newError("REVIEW_NOT_PENDING", "only a waiting run can be reviewed")
	}
	if approved {
		return "succeeded", nil, nil
	}
	code := "REVIEW_REJECTED"
	return "cancelled", &code, nil
}

// CancelChange records one request_cancel mutation.
type CancelChange struct {
	RunID           string
	CancelRequested bool
	NewState        string // "" when the state is left unchanged (running)
}

// RequestCancel mirrors request_cancel: terminal (non-cancelled) roots are refused;
// the id tree is collected breadth-first in insertion order; a cancelled root returns
// ids without changes; terminal/interrupted descendants are skipped; queued/
// waiting_approval descendants are cancelled immediately. runs is in insertion order.
func RequestCancel(runs []Run, rootID string, reason string) ([]string, []CancelChange, error) {
	byID := map[string]*Run{}
	for i := range runs {
		byID[runs[i].RunID] = &runs[i]
	}
	root := byID[rootID]
	if root == nil {
		return nil, nil, newError("RUN_NOT_FOUND", rootID)
	}
	if TerminalStates[root.State] && root.State != "cancelled" {
		return nil, nil, newError("RUN_NOT_CANCELLABLE", fmt.Sprintf("run is already %s", root.State))
	}
	ids := []string{rootID}
	for index := 0; index < len(ids); index++ {
		for _, r := range runs {
			if r.ParentRunID != nil && *r.ParentRunID == ids[index] {
				ids = append(ids, r.RunID)
			}
		}
	}
	if root.State == "cancelled" {
		return ids, nil, nil
	}
	var changes []CancelChange
	for _, id := range ids {
		r := byID[id]
		if TerminalStates[r.State] || r.State == "interrupted" {
			continue
		}
		ch := CancelChange{RunID: id, CancelRequested: true}
		if r.State == "queued" || r.State == "waiting_approval" {
			ch.NewState = "cancelled"
		}
		changes = append(changes, ch)
	}
	return ids, changes, nil
}

// CanMarkInterrupted mirrors mark_interrupted's UPDATE guard (running; attempt
// optional). A nil run returns false in the owner.
func CanMarkInterrupted(run *Run, attempt *int64) bool {
	return run != nil && run.State == "running" && (attempt == nil || run.Attempt == *attempt)
}

// RetryDecision mirrors retry: only failed/interrupted runs; a dispatched pending
// tool needs reconciliation; attempt race → STALE_RUN_ATTEMPT. Returns the new attempt.
func RetryDecision(run *Run, runID string, attempt int64) (int64, error) {
	if run == nil {
		return 0, newError("RUN_NOT_FOUND", runID)
	}
	if run.State != "failed" && run.State != "interrupted" {
		return 0, newError("RUN_NOT_RETRYABLE", fmt.Sprintf("cannot retry %s", run.State))
	}
	if run.PendingTool != nil {
		return 0, newError("TOOL_OUTCOME_UNKNOWN", "a dispatched tool needs reconciliation before retry")
	}
	if run.Attempt != attempt {
		return 0, newError("STALE_RUN_ATTEMPT", "retry raced with another state change")
	}
	return attempt + 1, nil
}

// ContinueDecision mirrors continue_run (spec §5.4 B7): positive timeout required;
// only succeeded/failed branch runs (not the root); remaining step/tool/token budget
// must suffice. Returns the new Budget and whether the terminal root should reopen.
func ContinueDecision(run *Run, root *Run, runID string, timeoutSeconds int64, now float64) (Budget, bool, error) {
	if timeoutSeconds < 1 {
		return Budget{}, false, newError("CONTINUE_TIMEOUT_REQUIRED",
			"Error: continue 要写 timeout_seconds（正整数秒）：从现在起再给多久；时限没有变。")
	}
	if run == nil {
		return Budget{}, false, newError("RUN_NOT_FOUND", runID)
	}
	if run.State != "succeeded" && run.State != "failed" {
		return Budget{}, false, newError("RUN_NOT_CONTINUABLE", fmt.Sprintf("cannot continue %s", run.State))
	}
	if run.ParentRunID == nil {
		return Budget{}, false, newError("RUN_NOT_CONTINUABLE", "continue applies to employee branch runs, not the root")
	}
	remainingSteps := run.Budget.MaxSteps - run.Steps
	remainingTools := run.Budget.MaxToolCalls - run.ToolCalls
	if remainingSteps < 1 || remainingTools < 0 {
		return Budget{}, false, BudgetExceeded("continued run has no step/tool budget left")
	}
	var remainingInput, remainingOutput *int64
	if run.Budget.MaxInputTokens != nil {
		v := *run.Budget.MaxInputTokens - run.InputTokens
		remainingInput = &v
	}
	if run.Budget.MaxOutputTokens != nil {
		v := *run.Budget.MaxOutputTokens - run.OutputTokens
		remainingOutput = &v
	}
	if (remainingInput != nil && *remainingInput < 1) || (remainingOutput != nil && *remainingOutput < 1) {
		return Budget{}, false, BudgetExceeded("continued run has no token budget left")
	}
	elapsed := timeoutSeconds * 1000
	if elapsed < 1000 {
		elapsed = 1000
	}
	budget := Budget{DeadlineAt: ISOTime(now + float64(timeoutSeconds)), MaxElapsedMs: elapsed,
		MaxSteps: remainingSteps, MaxToolCalls: remainingTools,
		MaxInputTokens: remainingInput, MaxOutputTokens: remainingOutput}
	rootReopen := root != nil && TerminalStates[root.State]
	return budget, rootReopen, nil
}

// Event mirrors a run_events row for prune_events.
type Event struct {
	Seq        int64
	OccurredAt string
}

// PruneEvents mirrors prune_events: evict oldest events beyond either replay limit
// (keep_count) or older than now-keep_seconds (with a 1e-6 tolerance). events must be
// ordered by seq. Returns the removed seqs.
func PruneEvents(events []Event, now float64, keepSeconds int64, keepCount int) ([]int64, error) {
	cutoff := now - float64(keepSeconds)
	tolerance := 1e-6
	keepFrom := len(events) - keepCount + 1
	if keepFrom < 1 {
		keepFrom = 1
	}
	var removed []int64
	for index, ev := range events {
		ts, err := ParseDatetime(ev.OccurredAt)
		if err != nil {
			return nil, err
		}
		tooOld := unixFloat(ts) <= cutoff+tolerance
		if index+1 < keepFrom || tooOld {
			removed = append(removed, ev.Seq)
		}
	}
	return removed, nil
}

// PendingEventsLimit mirrors pending_events' ValueError.
func PendingEventsLimit(limit int64) error {
	if limit < 1 {
		return fmt.Errorf("limit must be positive")
	}
	return nil
}

// ListRunsOrder mirrors list_runs' ORDER BY depth, created_at, run_id.
func ListRunsOrder(runs []Run) []Run {
	out := append([]Run{}, runs...)
	sort.SliceStable(out, func(i, j int) bool {
		if out[i].Depth != out[j].Depth {
			return out[i].Depth < out[j].Depth
		}
		if out[i].CreatedAt != out[j].CreatedAt {
			return out[i].CreatedAt < out[j].CreatedAt
		}
		return out[i].RunID < out[j].RunID
	})
	return out
}

// RestartReminders mirrors restart_reminders: interrupted runs ordered by
// finished_at, run_id (NULL finished_at sorts first, like SQLite ASC).
func RestartReminders(runs []Run) []Run {
	var out []Run
	for _, r := range runs {
		if r.State == "interrupted" {
			out = append(out, r)
		}
	}
	fin := func(r Run) float64 {
		if r.FinishedAt == nil {
			return math.Inf(-1)
		}
		return *r.FinishedAt
	}
	sort.SliceStable(out, func(i, j int) bool {
		if fin(out[i]) != fin(out[j]) {
			return fin(out[i]) < fin(out[j])
		}
		return out[i].RunID < out[j].RunID
	})
	return out
}
