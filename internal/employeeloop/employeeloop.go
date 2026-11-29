// Package employeeloop is the Go port of the employees loop pure logic in
// services/employees/loop.py: plan_loop (spec §5.4 R8 gates: flow/test/review
// reasons + total cap), worth_checking (R8 evidence heuristic), the R21/R22
// PendingReports registry (terminal-state-only, view-before-report,
// mark_reported idempotent), classify_stop_reason (§5.4 R26 owner/all/me/other),
// _stop_detail, and the pure LoopController decisions of on_submit /
// interrupt / interrupt_review / claim_finalize (one pending report and one
// notification per flow, exactly once) with the restart semantics of R8/R9.
//
// Only pure decisions are ported. The asyncio joints (execute_task, test_step,
// take's reviewer call, SlotPool tickets/waiter futures), workspace lock/unlock,
// the run/report dispatch seams and the AsyncIO queue stay with the caller.
// loop.py's imports of dispatch.flow_total_cap and review.parse_verdict are
// delegated/left outside this package (see below).
//
// Cross-language alignment: every pinned value in pins_test.go was produced by
// running the REAL Python owner (see testdata/probe_employeeloop.py):
// PendingReports and LoopController are driven directly (workspace=None so no
// lock/unlock), submit/claim/interrupt are the owner's own methods.
//
// Complementary to internal/employeelogic and internal/employeechat:
//   - card validation, run state transitions, ContinueDecision, RestartReminders,
//     prune/list ordering stay in employeelogic;
//   - chat routing, dispatch timeout policy and the orchestrator pre-gates stay in
//     employeechat.
//
// This package does NOT re-implement any of them. The Error envelope and
// TerminalStates are reused from employeelogic. restart_reminders' ordering
// (finished_at NULLs first, then run_id) is owned by
// employeelogic.RestartReminders; the loop side only models its own restart
// semantics: a fresh Controller has no loops, no pending reports and no
// notifications (R8 "重启不续跑"), which TestRestartSemantics pins.
//
// Duplication discipline:
//   - plan_loop's cap uses runorchestration.FlowTotalCap, the already-ported
//     equivalent of services.employees.dispatch.flow_total_cap (employeechat
//     delegates there too), instead of a third copy.
//   - LoopPlan is a value type; to_dict projections are built by the caller/test
//     from the fields, so no Python-order-sensitive map is part of the API.
//
// Known divergences (documented, not silently "fixed"):
//   - PendingReports keys are typed strings. Python's report.get("state") on a
//     missing key is None (not terminal, same error); report["root_task_id"]
//     with a missing key raises KeyError, which Go treats as the zero value ""
//     (malformed reports are a caller bug, not a decision).
//   - Python returns the SAME report dict objects from view_pending/report
//     (aliasing); Go returns the same map references, so mutations are visible
//     the same way. Report/notification maps have no insertion order in Go;
//     tests compare canonical (sorted-key) JSON, matching Python's dict content.
//   - `report.get("state")` accepts any type; a non-string state is never a
//     terminal state in either runtime.
//   - LoopPlan.TotalCapSeconds carries *int: Python None (uncapped) is nil.
//   - actor: Python accepts None; Go uses "" (falsy) — the suffix is only
//     appended for non-empty actors, the same as Python's `if actor:`.
//   - PendingEventsLimit/Event ordering are employeelogic concerns, not loop.
package employeeloop

import (
	"fmt"

	"atlas/internal/employeelogic"
	"atlas/internal/runorchestration"
)

// Error is the employees EmployeeError envelope (code + message), reused from
// internal/employeelogic (services/employees/models.py).
type Error = employeelogic.Error

// Constants mirror loop.py.
const (
	FlowCode     = "code"
	FlowResearch = "research"
	MaxRound     = 9
	MaxFixRounds = 2
)

// Stages is loop.py STAGES.
var Stages = []string{"test", "review", "fix", "wait"}

// Error codes raised by the owner (models.EmployeeError).
const (
	CodeTaskStopped       = "TASK_STOPPED"
	CodeLoopExists        = "LOOP_EXISTS"
	CodeLoopNotFound      = "LOOP_NOT_FOUND"
	CodeLoopNotActive     = "LOOP_NOT_ACTIVE"
	CodeReportNotTerminal = "REPORT_NOT_TERMINAL"
	CodeReportWithoutView = "REPORT_WITHOUT_VIEW"
	CodeReportUnknown     = "REPORT_UNKNOWN"
)

func newError(code, message string) *Error { return &Error{Code: code, Message: message} }

// pythonTruthy mirrors Python bool() for the scalar/container values plan_loop's
// test_command can carry (None/json values). NaN is truthy in Python.
func pythonTruthy(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case bool:
		return x
	case string:
		return x != ""
	case int:
		return x != 0
	case int64:
		return x != 0
	case float64:
		return x != 0 // NaN != 0 → truthy, like Python bool(float("nan"))
	case []any:
		return len(x) > 0
	case []string:
		return len(x) > 0
	case map[string]any:
		return len(x) > 0
	case map[string]string:
		return len(x) > 0
	default:
		return true
	}
}

// ---- plan_loop ----

// LoopPlan mirrors loop.py LoopPlan (frozen dataclass).
type LoopPlan struct {
	Flow            string // "" / "code" / "research"
	TestOn          bool
	TestOffReason   string
	ReviewOn        bool
	ReviewOffReason string
	TotalCapSeconds *int // nil = uncapped
}

// PlanLoop mirrors plan_loop: the flow/test/review decisions are fixed at the
// dispatch moment (spec §5.4 R8). Test reasons are checked in owner order (flow →
// commands switch → test command); review reasons are flow → reviewer. The cap is
// flow_total_cap(list(timeouts)) only when a flow exists, else None (nil).
func PlanLoop(writesCode, research, commandsEnabled bool, testCommand any, reviewerAvailable bool, timeouts []any) LoopPlan {
	flow := ""
	if writesCode {
		flow = FlowCode
	} else if research {
		flow = FlowResearch
	}
	plan := LoopPlan{Flow: flow}
	switch {
	case flow != FlowCode:
		plan.TestOffReason = "不走代码流程，不跑测试。"
	case !commandsEnabled:
		plan.TestOffReason = "没开「能跑命令」，跑不了测试。"
	case !pythonTruthy(testCommand):
		plan.TestOffReason = "没有测试命令（系统不猜），不跑测试。"
	default:
		plan.TestOn = true
	}
	switch {
	case flow == "":
		plan.ReviewOffReason = "不走流程，不派核对。"
	case !reviewerAvailable:
		plan.ReviewOffReason = "核对员不可用（模型没配好）。"
	default:
		plan.ReviewOn = true
	}
	if flow != "" {
		plan.TotalCapSeconds = runorchestration.FlowTotalCap(timeouts)
	}
	return plan
}

// SubmitStage mirrors on_submit's initial stage decision: test when a test will
// run, else review when a reviewer will be dispatched, else wait.
func SubmitStage(plan LoopPlan) string {
	if plan.TestOn {
		return "test"
	}
	if plan.ReviewOn {
		return "review"
	}
	return "wait"
}

// WorthChecking mirrors worth_checking (spec §5.4 R8): after round 1, is the
// evidence worth a reviewer pass? A failed test is always worth it; otherwise
// any changed file or open finding is.
func WorthChecking(changedFiles int, testPassed *bool, openFindings int) bool {
	if testPassed != nil && !*testPassed {
		return true
	}
	return changedFiles > 0 || openFindings > 0
}

// ---- stop classification / detail ----

// ClassifyStopReason mirrors classify_stop_reason (spec §5.4 R26): owner / all /
// me are kept, everything else collapses to "other".
func ClassifyStopReason(reason string) string {
	switch reason {
	case "owner", "all", "me":
		return reason
	}
	return "other"
}

// StopDetail mirrors _stop_detail: the human-readable step the flow was stopped
// in, by stage and round.
func StopDetail(stage string, roundNo int64) string {
	switch stage {
	case "review":
		return fmt.Sprintf("核对员看第%d轮", roundNo)
	case "test":
		return fmt.Sprintf("第%d轮测试", roundNo)
	case "fix":
		return fmt.Sprintf("阿工改第%d轮", roundNo)
	}
	return "核对员还在排队"
}

// ---- PendingReports (spec §5.4 R21/R22) ----

// PendingReport is one report dict (root_task_id/employee_id/state/output/
// remainder/rounds for flow completions; state must be a TERMINAL_STATE).
type PendingReport map[string]any

// PendingReports mirrors loop.py PendingReports: terminal-state-only add, dedupe
// against live+reported ids, view-before-report (both report and mark_reported),
// REPORT_UNKNOWN for viewed-but-gone ids, and idempotent mark_reported.
//
// Ordering decisions mirrored exactly:
//   - view_pending returns the live reports in INSERTION order (Python dict order);
//   - report(task_ids) returns the reports in the CALLER's task_ids order;
//   - mark_reported returns the cleared ids in the CALLER's task_ids order;
//   - a deleted id is removed from the insertion order without disturbing the rest.
type PendingReports struct {
	reports  map[string]PendingReport
	order    []string
	viewed   map[string]bool
	reported map[string]bool
}

// NewPendingReports returns an empty registry (a fresh one after a restart).
func NewPendingReports() *PendingReports {
	return &PendingReports{
		reports:  map[string]PendingReport{},
		viewed:   map[string]bool{},
		reported: map[string]bool{},
	}
}

// Add mirrors add: only terminal states are accepted (REPORT_NOT_TERMINAL);
// duplicate live or already-reported ids are ignored (false, nil).
func (p *PendingReports) Add(report PendingReport) (bool, error) {
	state, _ := report["state"].(string)
	if !employeelogic.TerminalStates[state] {
		return false, newError(CodeReportNotTerminal, "只认终态；status 瞥一眼不算汇报。")
	}
	taskID, _ := report["root_task_id"].(string)
	if _, live := p.reports[taskID]; live || p.reported[taskID] {
		return false, nil
	}
	p.reports[taskID] = report
	p.order = append(p.order, taskID)
	return true, nil
}

// ViewPending mirrors view_pending: marks every live report viewed and returns
// them in insertion order (the owner alias semantics are preserved).
func (p *PendingReports) ViewPending() []PendingReport {
	out := make([]PendingReport, 0, len(p.order))
	for _, taskID := range p.order {
		p.viewed[taskID] = true
		out = append(out, p.reports[taskID])
	}
	return out
}

// Report mirrors report: every requested id must have been viewed first
// (REPORT_WITHOUT_VIEW), then must still be pending (REPORT_UNKNOWN, message with
// Python's list repr of the unknown ids); reports come back in task_ids order.
func (p *PendingReports) Report(taskIDs []string) ([]PendingReport, error) {
	unviewed := make([]string, 0)
	for _, taskID := range taskIDs {
		if !p.viewed[taskID] {
			unviewed = append(unviewed, taskID)
		}
	}
	if len(unviewed) > 0 {
		return nil, newError(CodeReportWithoutView, "禁止跳过 view_pending 直接汇报。")
	}
	unknown := make([]string, 0)
	for _, taskID := range taskIDs {
		if _, live := p.reports[taskID]; !live {
			unknown = append(unknown, taskID)
		}
	}
	if len(unknown) > 0 {
		return nil, newError(CodeReportUnknown,
			fmt.Sprintf("凭空标记未查看/不存在的任务：%s", employeelogic.PythonListRepr(unknown)))
	}
	out := make([]PendingReport, 0, len(taskIDs))
	for _, taskID := range taskIDs {
		out = append(out, p.reports[taskID])
	}
	return out, nil
}

// MarkReported mirrors mark_reported: the view gate uses its own message, then
// every pending id is cleared into the reported set and returned; ids already
// cleared (or never pending) are skipped, so a repeat call returns [].
func (p *PendingReports) MarkReported(taskIDs []string) ([]string, error) {
	unviewed := make([]string, 0)
	for _, taskID := range taskIDs {
		if !p.viewed[taskID] {
			unviewed = append(unviewed, taskID)
		}
	}
	if len(unviewed) > 0 {
		return nil, newError(CodeReportWithoutView,
			"禁止跳过 mark_reported 查看前提：先 view_pending。")
	}
	cleared := make([]string, 0)
	for _, taskID := range taskIDs {
		if _, live := p.reports[taskID]; !live {
			continue
		}
		delete(p.reports, taskID)
		p.removeFromOrder(taskID)
		p.reported[taskID] = true
		cleared = append(cleared, taskID)
	}
	return cleared, nil
}

func (p *PendingReports) removeFromOrder(taskID string) {
	for i, id := range p.order {
		if id == taskID {
			p.order = append(p.order[:i], p.order[i+1:]...)
			return
		}
	}
}

// PendingIDs lists the live report ids in insertion order (test/observability
// helper; Python has no such method, it is additive and order-faithful).
func (p *PendingReports) PendingIDs() []string {
	out := make([]string, len(p.order))
	copy(out, p.order)
	return out
}

// ---- Loop + LoopController ----

// Loop mirrors the loop.py Loop dataclass fields the pure decisions read/write.
// workspace (lock/unlock), slot_ticket (SlotPool) and test_results (test_step)
// are effectful joints and stay with the caller.
type Loop struct {
	RootTaskID        string
	EmployeeID        string
	Plan              LoopPlan
	Stage             string
	RoundNo           int64
	FixRounds         int64
	Stopped           bool
	StopReason        *string
	StopDetail        *string
	Finalized         bool
	ReviewInterrupted bool
	Handback          string
	Remainder         string
}

// NewLoop mirrors Loop's field defaults for a submitted flow.
func NewLoop(rootTaskID, employeeID string, plan LoopPlan) *Loop {
	return &Loop{RootTaskID: rootTaskID, EmployeeID: employeeID, Plan: plan,
		Stage: SubmitStage(plan), RoundNo: 1}
}

// StopDetailText returns _stop_detail(loop).
func (l *Loop) StopDetailText() string { return StopDetail(l.Stage, l.RoundNo) }

// Controller mirrors LoopController's pure state: loops in insertion order plus
// the pending-report registry and the append-only notification list. A fresh
// Controller after a restart has none of them (R8 flows never resume).
type Controller struct {
	loops         map[string]*Loop
	order         []string
	Pending       *PendingReports
	Notifications []map[string]any
}

// NewController mirrors LoopController(): memory-only flow owner, empty after a
// restart.
func NewController() *Controller {
	return &Controller{loops: map[string]*Loop{}, Pending: NewPendingReports()}
}

// Get mirrors get.
func (c *Controller) Get(rootTaskID string) *Loop { return c.loops[rootTaskID] }

// ActiveLoops mirrors active_loops: insertion order, skipping stopped/finalized.
func (c *Controller) ActiveLoops() []*Loop {
	out := make([]*Loop, 0, len(c.order))
	for _, rootTaskID := range c.order {
		loop := c.loops[rootTaskID]
		if !loop.Stopped && !loop.Finalized {
			out = append(out, loop)
		}
	}
	return out
}

// Submit mirrors on_submit's pure side: LOOP_EXISTS for a duplicate id, else a
// new loop at the plan-determined stage. The workspace lock is the caller's
// effect (plan.flow == "code" && workspace is not None).
func (c *Controller) Submit(rootTaskID, employeeID string, plan LoopPlan) (*Loop, error) {
	if _, exists := c.loops[rootTaskID]; exists {
		return nil, newError(CodeLoopExists, fmt.Sprintf("flow already running for %s", rootTaskID))
	}
	loop := NewLoop(rootTaskID, employeeID, plan)
	c.loops[rootTaskID] = loop
	c.order = append(c.order, rootTaskID)
	return loop, nil
}

// ActiveLoop mirrors _active: LOOP_NOT_FOUND (the message names the restart
// semantics) or LOOP_NOT_ACTIVE with the stopped/finalized reason.
func (c *Controller) ActiveLoop(rootTaskID string) (*Loop, error) {
	loop := c.loops[rootTaskID]
	if loop == nil {
		return nil, newError(CodeLoopNotFound,
			fmt.Sprintf("no in-memory flow for %s（重启不续跑）", rootTaskID))
	}
	if loop.Stopped {
		return nil, newError(CodeLoopNotActive, "flow is stopped")
	}
	if loop.Finalized {
		return nil, newError(CodeLoopNotActive, "flow is finalized")
	}
	return loop, nil
}

// Interrupt mirrors interrupt: classify the reason, then stop every matching
// active loop (all active loops when rootTaskID is nil, else just that one).
// Each stopped loop gets stop_reason/stop_detail (+「（actor）」), one cancelled
// pending report and one flow_stopped notification appended in target order.
func (c *Controller) Interrupt(rootTaskID *string, reason, actor string) bool {
	classified := ClassifyStopReason(reason)
	var targets []*Loop
	if rootTaskID == nil {
		targets = c.ActiveLoops()
	} else {
		targets = []*Loop{c.loops[*rootTaskID]}
	}
	changed := false
	for _, loop := range targets {
		if loop == nil || loop.Stopped || loop.Finalized {
			continue
		}
		loop.Stopped = true
		loop.StopReason = strPtr(classified)
		detail := loop.StopDetailText()
		if actor != "" {
			detail += fmt.Sprintf("（%s）", actor)
		}
		loop.StopDetail = strPtr(detail)
		_, _ = c.Pending.Add(PendingReport{
			"root_task_id": loop.RootTaskID, "employee_id": loop.EmployeeID, "state": "cancelled",
			"output": loop.Handback, "remainder": detail, "rounds": loop.RoundNo,
		})
		c.Notifications = append(c.Notifications, map[string]any{
			"root_task_id": loop.RootTaskID, "kind": "flow_stopped",
			"reason": classified, "detail": detail,
		})
		changed = true
	}
	return changed
}

// InterruptReview mirrors interrupt_review (spec §5.4 R26): stopping only the
// review task does not stop the whole flow. False when the loop is missing,
// finalized or already interrupted; note a stopped loop still returns true.
func (c *Controller) InterruptReview(rootTaskID string) bool {
	loop := c.loops[rootTaskID]
	if loop == nil || loop.Finalized || loop.ReviewInterrupted {
		return false
	}
	loop.ReviewInterrupted = true
	return true
}

// ClaimFinalize mirrors claim_finalize: exactly once per flow. A finalized or
// stopped loop (or an unknown id) returns false. The completion report's state is
// "succeeded" only when the remainder is empty, otherwise "failed"; one pending
// report and one flow_finished notification are appended. The workspace unlock is
// the caller's effect.
func (c *Controller) ClaimFinalize(rootTaskID string) bool {
	loop := c.loops[rootTaskID]
	if loop == nil || loop.Finalized || loop.Stopped {
		return false
	}
	loop.Finalized = true
	state := "succeeded"
	if loop.Remainder != "" {
		state = "failed"
	}
	report := PendingReport{
		"root_task_id": rootTaskID, "employee_id": loop.EmployeeID, "state": state,
		"output": loop.Handback, "remainder": loop.Remainder, "rounds": loop.RoundNo,
	}
	_, _ = c.Pending.Add(report)
	c.Notifications = append(c.Notifications, map[string]any{
		"root_task_id": rootTaskID, "kind": "flow_finished", "report": report,
	})
	return true
}

func strPtr(v string) *string { return &v }

// TaskStopped mirrors loop.TaskStopped (raised by SlotPool.acquire when a queued
// task was stopped). The SlotPool queue itself is asyncio and not ported; the
// error envelope is provided so a future synchronous port can reuse it.
func TaskStopped(taskID string) *Error {
	return newError(CodeTaskStopped, fmt.Sprintf("排着的活被停下：%s", taskID))
}
