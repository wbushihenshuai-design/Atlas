// Package runorchestration is the Go port of the PURE run worker/orchestrator
// decision logic in services/run: which way a model turn routes
// (services/run/orchestrator.py AgentOrchestrator.execute), the max_steps and
// max_tool_calls enforcement decisions around it (execution.py
// RunExecution.remaining_tool_budget, ToolsExecutor.__call__,
// ContractEventBridge._check_output_budget, RunModelAdapter's input guard,
// RepositoryRunSink.finish_run's terminal error mapping) and the employee
// dispatch batch/turn cap decisions (dispatch.py DispatchService and
// employees_http.py _LocalTurnQuota, _map_employee_error).
//
// Deliberately NOT duplicated (see README.md for the full list):
//   - internal/runbudget owns every deadline/timeout computation and the
//     RFC 3339 formatting: EffectiveDeadline, CheckDeadline, CheckRecoverDeadline,
//     RemainingSeconds/ClientTimeout/ToolTimeoutMs, EpochToRFC3339. This package
//     never reads a clock and never formats a timestamp: spec budgets take the
//     already-computed deadline_at string; numeric ms fields are computed only
//     where dispatch.py itself computes them (max(1000, int(seconds*1000))).
//   - internal/runstate owns every state transition/guard: registry transitions,
//     WorkerPreStart, RequestCancel, MarkTerminalAllowed, CheckRecoverSetState,
//     RecoverStateGuard, CheckCancellable, ParentCreateChildGuard. The run
//     owner's Error envelope is REUSED from runstate (same services/run/errors.py
//     RunError) instead of defining a third copy.
//   - internal/runsession owns _build_context/_inject_recall/_load_skills_context
//     and the checkpoint reconstruction prefix of _resume_messages. Only the
//     non-I/O pending-tool decision of _resume_messages is mirrored here
//     (PendingToolResolved / ToolOutcomeUnknownRecovery).
//   - internal/toolapproval owns approval-ref issuance/validation; the approval
//     wait loop, its sleep/poll cadence and the reject_required policy branch
//     stay with the caller.
//   - asyncio scheduling, HTTP clients, SQLite/outbox writes, uuid generation,
//     event publication and message-store writes are I/O and stay with the
//     caller (fetching a call status, creating children, waiting).
//
// Turn routing mirrors orchestrator.py's condition
// `if finish_reason == "tool_calls" and tool_buffers:` exactly, including the
// edge where a provider reports finish_reason="tool_calls" with no buffered
// call: that falls through to the FINAL ANSWER branch (the run succeeds with
// the streamed text), it is not an error.
//
// Step cap mirrors `for _step in range(max_steps)` followed by
// `raise RuntimeError(f"agent exceeded max_steps={max_steps}")`: a non-positive
// max_steps never enters the body, and the terminal mapping turns that
// RuntimeError text into 422 BUDGET_EXCEEDED "run exceeded max_steps".
//
// Tool-call cap mirrors ToolsExecutor.__call__'s ORDER, which is observable:
//  1. remaining = budget.max_tool_calls - tool_calls - reserved.max_tool_calls;
//     remaining < 1 → 422 BUDGET_EXCEEDED "run exceeded max_tool_calls" and the
//     attempt is NOT counted;
//  2. otherwise the attempt is counted even when the tool is refused, so a
//     hallucinated tool cannot loop forever outside the budget;
//  3. a tool outside tool_policy.allowed_tools returns a structured failed
//     result (text "ERROR: tool <repr> is not allowed by this run", code
//     FORBIDDEN) instead of raising.
//
// Dispatch caps mirror dispatch.py/employees_http.py: the per-item timeout
// matrix (item value wins only when positive, bool/None/strings never count),
// the 45-minute uncapped flow cap, the 30s default / 600s capped foreground
// wait, the all-or-nothing batch refusal (one rejected item dispatches
// NOTHING), the batch cap and the per-turn cap with their verbatim Chinese
// messages, the root budget scaling by expected child count and the
// foreground/background switch.
//
// Known divergences (documented, not silently "fixed"):
//   - JSON argument validation uses encoding/json: CPython's json.loads accepts
//     the NaN/Infinity/-Infinity literals and its JSONDecodeError text differs,
//     so ParseArguments rejects a document Python would accept and the wrapped
//     detail text is Go's. The ValueError prefix
//     "invalid JSON arguments for <name>: " is byte-identical.
//   - Go int is 64-bit: _normalize_timeout(1e300) returns a 300-digit Python
//     int; NormalizeTimeout saturates at math.MaxInt64.
//   - string(time) of a non-str message content is Python-only: EstimateTokens
//     takes a string (callers coerce), as in internal/runsession.
//   - pyInt accepts decimal int/float/str only; Python int() also accepts
//     bases via a prefix and non-decimal whitespace forms (out of contract:
//     dispatch items are validated JSON integers).
//   - runstate.Error is a Go struct: the caller binds RunID/RequestID exactly
//     like RunError(stash()) does in Python.
package runorchestration

import (
	"encoding/json"
	"fmt"
	"math"
	"sort"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"

	"atlas/internal/runstate"
)

// Error is the run owner's frozen contract envelope (services/run/errors.py
// RunError), reused from internal/runstate so the run-family packages share one
// error type instead of keeping parallel copies.
type Error = runstate.Error

// NewError builds a contract error with the RunError constructor semantics
// mirrored: an empty message becomes "request failed" and the message is capped
// at 1024 CHARACTERS (Python slices code points). Retryable defaults to false.
func NewError(status int, code, message string, details map[string]any) *Error {
	if message == "" {
		message = "request failed"
	}
	return &Error{StatusCode: status, Code: code, Message: TruncateChars(message, MaxErrorChars), Details: details}
}

// Bounds and defaults mirrored from services/run (Python-verified).
const (
	// ToolResultPublishLimit mirrors orchestrator.py's result[:16000] applied to
	// the published contract tool_result payload (character slice, not bytes).
	ToolResultPublishLimit = 16000
	// MaxErrorChars mirrors errors.py RunError's message[:1024].
	MaxErrorChars = 1024

	// Dispatch budget defaults (dispatch.py DispatchService class constants).
	ChildMaxSteps        = 6
	ChildMaxToolCalls    = 20
	ChildMaxInputTokens  = 20_000
	ChildMaxOutputTokens = 4_000

	// FlowTotalCapSeconds is dispatch.py FLOW_TOTAL_CAP_SECONDS (45 minutes).
	FlowTotalCapSeconds = 45 * 60
	// DefaultWaitSeconds / WaitMaxSeconds are dispatch.py DEFAULT_WAIT / WAIT_MAX.
	DefaultWaitSeconds = 30
	WaitMaxSeconds     = 600
	// HeadroomSeconds is dispatch.py _HEADROOM_SECONDS.
	HeadroomSeconds = 600
	// RootPolicyMaxDepth is the constant policy.max_depth of _root_spec.
	RootPolicyMaxDepth = 2
	// DefaultQuotaBatchLimit / DefaultQuotaTurnLimit are the _LocalTurnQuota
	// constructor defaults (spec §5.4 B9 conservative defaults).
	DefaultQuotaBatchLimit = 10
	DefaultQuotaTurnLimit  = 20

	// The Code* constants are the frozen contract codes these decisions raise.
	CodeBudgetExceeded     = "BUDGET_EXCEEDED"
	CodeConflict           = "CONFLICT"
	CodeForbidden          = "FORBIDDEN"
	CodeApprovalInvalid    = "APPROVAL_INVALID"
	CodeToolOutcomeUnknown = "TOOL_OUTCOME_UNKNOWN"
)

// knownCodes mirrors errors.py KNOWN_CODES (the frozen contract vocabulary).
var knownCodes = map[string]bool{
	"VALIDATION_FAILED": true, "SCHEMA_VERSION_UNSUPPORTED": true, "UNAUTHENTICATED": true,
	"FORBIDDEN": true, "FEATURE_DISABLED": true, "NOT_FOUND": true, "CONFLICT": true,
	"REVISION_CONFLICT": true, "RUN_NOT_CANCELLABLE": true, "CANCELLED": true,
	"IDEMPOTENCY_KEY_REUSED": true, "REPLAY_EXPIRED": true, "BUDGET_EXCEEDED": true,
	"APPROVAL_INVALID": true, "TOOL_OUTCOME_UNKNOWN": true, "RATE_LIMITED": true,
	"BUDGET_RATE_LIMITED": true, "CLIENT_CLOSED": true, "INTERNAL": true,
	"UPSTREAM_UNAVAILABLE": true, "RESOURCE_EXHAUSTED": true, "DEADLINE_EXCEEDED": true,
	"UPSTREAM_TIMEOUT": true,
}

// ---------------------------------------------------------------------------
// turn routing / step loop (orchestrator.py)
// ---------------------------------------------------------------------------

// TurnRoute is the pure outcome of one streamed model turn.
type TurnRoute int

const (
	// RouteFinalAnswer: the turn's text is the answer and the run succeeds.
	RouteFinalAnswer TurnRoute = iota
	// RouteToolCalls: the buffered calls execute and the step loop continues.
	RouteToolCalls
)

// RouteTurn mirrors `if finish_reason == "tool_calls" and tool_buffers:`.
// buffers is the COUNT of buffered tool calls for the step (a non-empty dict is
// truthy in Python). A "tool_calls" finish reason with no buffered call is the
// pinned edge that falls through to the final-answer branch.
func RouteTurn(finishReason string, buffers int) TurnRoute {
	if finishReason == "tool_calls" && buffers > 0 {
		return RouteToolCalls
	}
	return RouteFinalAnswer
}

// ToolCallFunction is the OpenAI-style function object assembled per call.
type ToolCallFunction struct {
	Name      string
	Arguments string
}

// ToolCall is one assembled tool call (orchestrator.py tool_buffers value).
type ToolCall struct {
	ID       string
	Type     string
	Function ToolCallFunction
}

// NewToolCall mirrors the tool_call_start branch: id falls back to
// "call_<index>" when the provider sends a falsy id, and type is "function".
func NewToolCall(index int, callID, name string) ToolCall {
	if callID == "" {
		callID = fmt.Sprintf("call_%d", index)
	}
	return ToolCall{ID: callID, Type: "function", Function: ToolCallFunction{Name: name, Arguments: ""}}
}

// AppendArguments mirrors tool_call_delta's argument fragment accumulation.
func (c *ToolCall) AppendArguments(delta string) { c.Function.Arguments += delta }

// OrderedToolCalls mirrors `[tool_buffers[index] for index in sorted(tool_buffers)]`:
// execution order is ascending provider index, not arrival order.
func OrderedToolCalls[T any](buffers map[int]T) []T {
	indexes := make([]int, 0, len(buffers))
	for index := range buffers {
		indexes = append(indexes, index)
	}
	sort.Ints(indexes)
	out := make([]T, len(indexes))
	for i, index := range indexes {
		out[i] = buffers[index]
	}
	return out
}

// TruncateToolResult mirrors orchestrator.py's published
// `"result": result[:16000]`: a CODE POINT slice, so a multi-byte rune is never
// split. The stored tool message keeps the full result.
func TruncateToolResult(result string) string { return TruncateChars(result, ToolResultPublishLimit) }

// TruncateChars slices like Python's s[:limit] (code points).
func TruncateChars(s string, limit int) string {
	if limit < 0 {
		return ""
	}
	if len(s) <= limit { // byte length is an upper bound on the rune count
		return s
	}
	runes := []rune(s)
	if len(runes) <= limit {
		return s
	}
	return string(runes[:limit])
}

// ArgumentError is the ValueError message the orchestrator raises for invalid
// JSON tool arguments. CPython's JSONDecodeError text is not reproduced (see the
// package doc): Detail carries the Go decoder text.
type ArgumentError struct {
	ToolName string
	Detail   string
}

func (e *ArgumentError) Error() string {
	return "invalid JSON arguments for " + e.ToolName + ": " + e.Detail
}

// ParseArguments mirrors `json.loads(call["function"].get("arguments") or "{}")`
// with the ValueError wrapper. The empty argument buffer defaults to "{}".
func ParseArguments(raw, toolName string) (any, error) {
	text := raw
	if text == "" {
		text = "{}"
	}
	var value any
	if err := json.Unmarshal([]byte(text), &value); err != nil {
		return nil, &ArgumentError{ToolName: toolName, Detail: err.Error()}
	}
	return value, nil
}

// StepIterations mirrors len(range(max_steps)): Python's range never yields for
// a non-positive bound, so max_steps=0 (or negative) runs no step at all.
func StepIterations(maxSteps int) int {
	if maxSteps < 0 {
		return 0
	}
	return maxSteps
}

// ExceededMaxStepsText mirrors f"agent exceeded max_steps={max_steps}".
func ExceededMaxStepsText(maxSteps int) string {
	return fmt.Sprintf("agent exceeded max_steps=%d", maxSteps)
}

// MaxStepsRuntimeText is the full `f"{type(exc).__name__}: {exc}"` string the
// orchestrator's error branch reports: "RuntimeError: agent exceeded ...".
func MaxStepsRuntimeText(maxSteps int) string {
	return "RuntimeError: " + ExceededMaxStepsText(maxSteps)
}

// IsMaxStepsRuntimeError mirrors
// `error.startswith("RuntimeError: agent exceeded max_steps")` in
// RepositoryRunSink.finish_run (a prefix test, so the bound itself is free).
func IsMaxStepsRuntimeError(errorText string) bool {
	return strings.HasPrefix(errorText, "RuntimeError: agent exceeded max_steps")
}

// MaxStepsBudgetError mirrors finish_run's mapping of the step cap to the
// contract: 422 BUDGET_EXCEEDED "run exceeded max_steps" with details.max_steps.
func MaxStepsBudgetError(maxSteps int) *Error {
	return NewError(422, CodeBudgetExceeded, "run exceeded max_steps",
		map[string]any{"max_steps": maxSteps})
}

// ---------------------------------------------------------------------------
// tool-call budget / refusal (execution.py)
// ---------------------------------------------------------------------------

// RemainingToolBudget mirrors RunExecution.remaining_tool_budget:
// budget.max_tool_calls - tool_calls - reserved.get("max_tool_calls", 0).
// reserved is the row's reserved projection normalised by the caller; a missing
// key is 0. The result may be 0 or negative.
func RemainingToolBudget(maxToolCalls, toolCalls, reservedToolCalls int) int {
	return maxToolCalls - toolCalls - reservedToolCalls
}

// ToolDisposition is what ToolsExecutor.__call__ does with one attempt.
type ToolDisposition int

const (
	// ToolExecute: the tool runs.
	ToolExecute ToolDisposition = iota
	// ToolRefuseBudget: the max_tool_calls budget refused it (raising the
	// BUDGET_EXCEEDED error); the attempt is NOT counted.
	ToolRefuseBudget
	// ToolRefuseForbidden: the name is outside tool_policy.allowed_tools; the
	// attempt IS counted and a structured failed result is returned.
	ToolRefuseForbidden
)

// ToolCallPlan is the pure decision for one tool attempt. Counted mirrors the
// observable `exec_.tool_calls` increment: false only for the budget refusal
// (which raises before the increment).
type ToolCallPlan struct {
	Disposition ToolDisposition
	Counted     bool
}

// PlanToolCall mirrors ToolsExecutor.__call__'s check order: the budget cap is
// enforced BEFORE the allowed_tools check and before the attempt is counted;
// the allowed_tools refusal happens AFTER the counter increment.
func PlanToolCall(name string, allowedTools []string, remainingToolBudget int) ToolCallPlan {
	if remainingToolBudget < 1 {
		return ToolCallPlan{Disposition: ToolRefuseBudget, Counted: false}
	}
	for _, allowed := range allowedTools {
		if allowed == name {
			return ToolCallPlan{Disposition: ToolExecute, Counted: true}
		}
	}
	return ToolCallPlan{Disposition: ToolRefuseForbidden, Counted: true}
}

// ExceededMaxToolCallsError mirrors the 422 BUDGET_EXCEEDED raised (and stashed)
// before the counter increment.
func ExceededMaxToolCallsError() *Error {
	return NewError(422, CodeBudgetExceeded, "run exceeded max_tool_calls", nil)
}

// ToolFailure is the structured failed ToolResult that ToolsExecutor._failed_result
// builds locally (no upstream call is made).
type ToolFailure struct {
	Status        string
	Text          string
	Code          string
	Message       string
	EffectOutcome string
	RetrySafe     bool
}

// ForbiddenToolFailure mirrors _failed_result(call_id, name, "FORBIDDEN",
// f"tool {name!r} is not allowed by this run"): status failed, text prefixed
// with "ERROR: ", effect {"outcome": "none", "retry_safe": true}.
func ForbiddenToolFailure(name string) ToolFailure {
	message := "tool " + pyRepr(name) + " is not allowed by this run"
	return ToolFailure{
		Status: "failed", Text: "ERROR: " + message, Code: CodeForbidden,
		Message: message, EffectOutcome: "none", RetrySafe: true,
	}
}

// ToolOutcome is the post-execution classification of a ToolResult.
type ToolOutcome int

const (
	// ToolOutcomeOK: the result is returned to the model.
	ToolOutcomeOK ToolOutcome = iota
	// ToolOutcomeIndeterminate: status "indeterminate" or effect.outcome
	// "unknown" → 422 TOOL_OUTCOME_UNKNOWN (never blind-replayed).
	ToolOutcomeIndeterminate
	// ToolOutcomeApprovalInvalid: status failed with error.code
	// APPROVAL_INVALID → 422 APPROVAL_INVALID.
	ToolOutcomeApprovalInvalid
)

// ClassifyToolResult mirrors ToolsExecutor.__call__'s post-execution branch
// ORDER: the indeterminate/unknown-effect test wins over the approval test.
func ClassifyToolResult(status, effectOutcome, errorCode string) ToolOutcome {
	if status == "indeterminate" || effectOutcome == "unknown" {
		return ToolOutcomeIndeterminate
	}
	if status == "failed" && errorCode == CodeApprovalInvalid {
		return ToolOutcomeApprovalInvalid
	}
	return ToolOutcomeOK
}

// ToolOutcomeUnknownError mirrors the stashed 422 TOOL_OUTCOME_UNKNOWN
// "tool outcome is unknown; automatic replay is forbidden" (details.call_id).
func ToolOutcomeUnknownError(callID string) *Error {
	return NewError(422, CodeToolOutcomeUnknown,
		"tool outcome is unknown; automatic replay is forbidden",
		map[string]any{"call_id": callID})
}

// ApprovalInvalidError mirrors the stashed 422 APPROVAL_INVALID
// "tool approval is invalid, expired or reused" (details.call_id).
func ApprovalInvalidError(callID string) *Error {
	return NewError(422, CodeApprovalInvalid, "tool approval is invalid, expired or reused",
		map[string]any{"call_id": callID})
}

// ---------------------------------------------------------------------------
// token budgets (execution.py)
// ---------------------------------------------------------------------------

// EstimateTokens mirrors execution.py estimate_tokens: CJK counts one token per
// code point, everything else ~3.5 chars per token, then int(...) + 1 (and 0 for
// the empty string).
func EstimateTokens(text string) int {
	if text == "" {
		return 0
	}
	cjk := 0
	for _, r := range text {
		if (r >= 0x3400 && r <= 0x9fff) || (r >= 0xf900 && r <= 0xfaff) {
			cjk++
		}
	}
	other := utf8.RuneCountInString(text) - cjk
	return int(float64(cjk)+float64(other)/3.5) + 1
}

// MessagesTokens mirrors messages_tokens: sum(estimate_tokens(content) + 4) over
// the messages, with falsy/absent content counting as "" (callers coerce
// str(m.get("content") or "")).
func MessagesTokens(contents []string) int {
	total := 0
	for _, content := range contents {
		total += EstimateTokens(content) + 4
	}
	return total
}

// OutputBudgetExceeded mirrors `limit is not None and estimate > limit`
// (strictly greater: estimate == limit is allowed).
func OutputBudgetExceeded(estimate int, limit *int) bool {
	return limit != nil && estimate > *limit
}

// InputBudgetExceeded mirrors the model adapter's
// `limit is not None and messages_tokens(messages) > limit`.
func InputBudgetExceeded(tokens int, limit *int) bool {
	return limit != nil && tokens > *limit
}

// OutputBudgetError mirrors ContractEventBridge._check_output_budget's stashed
// 422 BUDGET_EXCEEDED.
func OutputBudgetError() *Error {
	return NewError(422, CodeBudgetExceeded, "model output exceeded max_output_tokens", nil)
}

// InputBudgetError mirrors RunModelAdapter's stashed 422 BUDGET_EXCEEDED; the
// message names compaction as the remedy.
func InputBudgetError() *Error {
	return NewError(422, CodeBudgetExceeded, "model input exceeds max_input_tokens; compaction required", nil)
}

// ---------------------------------------------------------------------------
// terminal error mapping (execution.py RepositoryRunSink.finish_run)
// ---------------------------------------------------------------------------

// safeErrorPrefixes mirrors _SAFE_ERROR_PREFIXES: error strings this service
// constructed are safe to expose verbatim.
var safeErrorPrefixes = []string{
	"RunError:", "ModelStreamError:", "BudgetExceeded:",
	"ValueError: invalid JSON arguments",
}

// SanitizeError mirrors sanitize_error: a safe prefix passes through (capped at
// 1024 chars); anything else is reduced to its exception type so no upstream
// body, SQL or host path leaks into a contract message.
func SanitizeError(message string) string {
	for _, prefix := range safeErrorPrefixes {
		if strings.HasPrefix(message, prefix) {
			return TruncateChars(message, MaxErrorChars)
		}
	}
	excType := strings.TrimSpace(strings.SplitN(message, ":", 2)[0])
	if excType == "" {
		excType = "Exception"
	}
	return "run failed (" + excType + ")"
}

// TerminalError mirrors the error selection of RepositoryRunSink.finish_run:
//  1. a stashed contract error wins verbatim;
//  2. a failed run whose error is the orchestrator's step-cap RuntimeError maps
//     to 422 BUDGET_EXCEEDED "run exceeded max_steps";
//  3. any other failed error becomes INTERNAL with the sanitized message and
//     details.stage="run";
//  4. otherwise there is no error object (nil).
//
// stateName is the terminal state ("succeeded"/"failed"/"cancelled"). The
// request_id/run_id binding is caller state, exactly like the Python dict.
func TerminalError(stashed *Error, stateName, errorText string, maxSteps int) *Error {
	if stashed != nil {
		return stashed
	}
	if stateName == "failed" && IsMaxStepsRuntimeError(errorText) {
		return MaxStepsBudgetError(maxSteps)
	}
	if stateName == "failed" && errorText != "" {
		return NewError(500, "INTERNAL", SanitizeError(errorText), map[string]any{"stage": "run"})
	}
	return nil
}

// RecoveryReason mirrors the recovery.reason selection in finish_run: only a
// stashed TOOL_OUTCOME_UNKNOWN sets "tool_outcome_unknown", everything else is
// nil (JSON null).
func RecoveryReason(stashed *Error) *string {
	if stashed != nil && stashed.Code == CodeToolOutcomeUnknown {
		reason := "tool_outcome_unknown"
		return &reason
	}
	return nil
}

// PendingToolResolved mirrors the confirmable statuses in service.py
// _resume_messages: a queried pending call with status succeeded/failed/cancelled
// is appended as a tool message; anything else (missing, running, queued,
// unknown) is TOOL_OUTCOME_UNKNOWN and automatic recovery is forbidden.
func PendingToolResolved(status string) bool {
	switch status {
	case "succeeded", "failed", "cancelled":
		return true
	default:
		return false
	}
}

// ToolOutcomeUnknownRecovery mirrors the recovery dict written when a pending
// tool cannot be confirmed: non-resumable with the reason and checkpoint seq.
func ToolOutcomeUnknownRecovery(checkpointSeq int) map[string]any {
	return map[string]any{
		"resumable":      false,
		"checkpoint_seq": checkpointSeq,
		"reason":         "tool_outcome_unknown",
	}
}

// ---------------------------------------------------------------------------
// dispatch timeout matrix (dispatch.py)
// ---------------------------------------------------------------------------

// NormalizeTimeout mirrors _normalize_timeout: bool/None → 0, positive ints kept,
// positive integral floats truncated, everything else 0 (strings, lists,
// non-integral floats, inf/NaN, non-positive values). Values beyond int64
// saturate (Python ints are unbounded; see the package doc).
func NormalizeTimeout(value any) int {
	switch v := value.(type) {
	case nil:
		return 0
	case bool:
		return 0 // isinstance(value, bool) is handled first in Python
	case int:
		if v > 0 {
			return v
		}
		return 0
	case int64:
		if v > 0 {
			if v > math.MaxInt {
				return math.MaxInt
			}
			return int(v)
		}
		return 0
	case float64:
		if v <= 0 || math.IsNaN(v) || math.IsInf(v, 0) {
			return 0 // float.is_integer() is False for inf/NaN
		}
		if v != math.Trunc(v) {
			return 0
		}
		if v >= float64(math.MaxInt) {
			return math.MaxInt
		}
		return int(v)
	case json.Number:
		parsed, err := strconv.ParseInt(v.String(), 10, 64)
		if err != nil {
			f, ferr := strconv.ParseFloat(v.String(), 64)
			if ferr != nil {
				return 0
			}
			return NormalizeTimeout(f)
		}
		return NormalizeTimeout(parsed)
	default:
		return 0
	}
}

// flowTimeoutKeys is the fixed key order of _local_item_timeouts.
var flowTimeoutKeys = []string{"timeout_seconds", "test_seconds", "review_seconds"}

// ItemTimeouts mirrors _local_item_timeouts: each key comes from the item when
// its normalised value is positive, else from the outer body.
func ItemTimeouts(outer, item map[string]any) map[string]int {
	merged := make(map[string]int, len(flowTimeoutKeys))
	for _, key := range flowTimeoutKeys {
		value := NormalizeTimeout(item[key])
		if value <= 0 {
			value = NormalizeTimeout(outer[key])
		}
		merged[key] = value
	}
	return merged
}

// FlowTotalCap mirrors _local_flow_cap: nil (uncapped) when ANY timeout is
// positive, else the 45-minute total cap. A positive value that is not an
// integral number (3.5) does not count.
func FlowTotalCap(timeouts []any) *int {
	for _, value := range timeouts {
		if NormalizeTimeout(value) > 0 {
			return nil
		}
	}
	cap := FlowTotalCapSeconds
	return &cap
}

// WaitSeconds mirrors _local_wait_seconds: unwritten/non-positive → 30s;
// otherwise min(written, 600) unless no_wait_cap keeps the written value.
func WaitSeconds(value any, noWaitCap bool) int {
	written := NormalizeTimeout(value)
	if written <= 0 {
		return DefaultWaitSeconds
	}
	if noWaitCap {
		return written
	}
	if written > WaitMaxSeconds {
		return WaitMaxSeconds
	}
	return written
}

// LoopTestTimeout mirrors the local (no timeout_policy) _loop_test_timeout
// fallback: a positive written test timeout, else 300s.
func LoopTestTimeout(value any) int {
	if written := NormalizeTimeout(value); written > 0 {
		return written
	}
	return 300
}

// ---------------------------------------------------------------------------
// dispatch spec budgets (dispatch.py _root_spec / _child_spec)
// ---------------------------------------------------------------------------

// Budget is the numeric half of a RunSpec budget. DeadlineAt is supplied by the
// caller (internal/runbudget owns the deadline computation/formatting); this
// package only decides the integer limits dispatch.py itself derives.
type Budget struct {
	DeadlineAt      string
	MaxElapsedMs    int64
	MaxSteps        int
	MaxToolCalls    int
	MaxInputTokens  int
	MaxOutputTokens int
}

// RootBudget mirrors _root_spec's budget: the expected child count scales
// max_steps/max_tool_calls/max_input_tokens/max_output_tokens (n = max(1, count))
// so the employees owner's up-front reservation check always holds.
func RootBudget(deadlineAt string, deadlineSeconds float64, childCount int) Budget {
	n := childCount
	if n < 1 {
		n = 1
	}
	return Budget{
		DeadlineAt:      deadlineAt,
		MaxElapsedMs:    maxElapsedMs(deadlineSeconds),
		MaxSteps:        ChildMaxSteps*n + 10,
		MaxToolCalls:    minInt(200, ChildMaxToolCalls*n+20),
		MaxInputTokens:  ChildMaxInputTokens*n + 20_000,
		MaxOutputTokens: ChildMaxOutputTokens*n + 8_000,
	}
}

// ChildBudget mirrors _child_spec's budget: item fields override the per-child
// defaults, max_elapsed_ms is floored at 1000, and Python int() coercion applies
// (3.9 → 3). A non-coercible item value is a Python TypeError and errors here.
func ChildBudget(deadlineAt string, timeoutSeconds int, item map[string]any) (Budget, error) {
	budget := Budget{
		DeadlineAt:      deadlineAt,
		MaxElapsedMs:    maxElapsedMs(float64(timeoutSeconds)),
		MaxSteps:        ChildMaxSteps,
		MaxToolCalls:    ChildMaxToolCalls,
		MaxInputTokens:  ChildMaxInputTokens,
		MaxOutputTokens: ChildMaxOutputTokens,
	}
	fields := []struct {
		key   string
		field *int
	}{
		{"max_steps", &budget.MaxSteps},
		{"max_tool_calls", &budget.MaxToolCalls},
		{"max_input_tokens", &budget.MaxInputTokens},
		{"max_output_tokens", &budget.MaxOutputTokens},
	}
	for _, f := range fields {
		value, present := item[f.key]
		if !present {
			continue
		}
		parsed, err := pyInt(value)
		if err != nil {
			return Budget{}, fmt.Errorf("invalid %s: %w", f.key, err)
		}
		*f.field = parsed
	}
	return budget, nil
}

// DispatchMaxConcurrency mirrors min(config.dispatch_max_concurrency, len(items))
// followed by _root_spec's max(1, ...).
func DispatchMaxConcurrency(configured, itemCount int) int {
	if configured > itemCount {
		configured = itemCount
	}
	if configured < 1 {
		return 1
	}
	return configured
}

// BatchRootSeconds mirrors dispatch_batch's root window: the uncapped flow cap
// when there is one, else max(item timeouts, default 300) + 600 headroom.
// An all-zero timeout list yields 600 (max of the list is 0); an EMPTY list
// yields 900 (the `default=300`).
func BatchRootSeconds(timeouts []int, capSeconds *int) int {
	if capSeconds != nil {
		return *capSeconds
	}
	base := 300
	if len(timeouts) > 0 {
		base = timeouts[0]
		for _, value := range timeouts[1:] {
			if value > base {
				base = value
			}
		}
	}
	return base + HeadroomSeconds
}

// FlowRootSeconds mirrors dispatch_flow's root window: the plan's
// total_cap_seconds when present, else timeout*4 + 600 headroom.
func FlowRootSeconds(timeoutSeconds int, capSeconds *int) int {
	if capSeconds != nil {
		return *capSeconds
	}
	return timeoutSeconds*4 + HeadroomSeconds
}

// FlowTimeoutSeconds mirrors dispatch_flow's
// `timeouts["timeout_seconds"] or int(resolution.get("timeout_seconds") or 300)`.
func FlowTimeoutSeconds(itemTimeout int, resolution map[string]any) (int, error) {
	if itemTimeout != 0 {
		return itemTimeout, nil
	}
	value, present := resolution["timeout_seconds"]
	if !present || !pyTruthy(value) {
		return 300, nil
	}
	return pyInt(value)
}

// ChildTimeoutSeconds mirrors the `timeout_s or 300` argument dispatch_batch
// passes to _child_spec: only a zero/absent timeout takes the 300s default (a
// negative timeout is truthy in Python and passes through unchanged).
func ChildTimeoutSeconds(timeoutSeconds int) int {
	if timeoutSeconds == 0 {
		return 300
	}
	return timeoutSeconds
}

// ForegroundWait mirrors the foreground switch:
// `wait_value is not None or body.get("wait", False)` — an explicit 0 still
// waits, only an absent value with a falsy flag backgrounds.
func ForegroundWait(waitValue any, waitFlag bool) bool {
	return waitValue != nil || waitFlag
}

// AggregateBackground mirrors `aggregate.get("state") not in
// ("succeeded","failed","cancelled")`: the B4 background switch. A missing/empty
// state counts as still running.
func AggregateBackground(state string) bool {
	switch state {
	case "succeeded", "failed", "cancelled":
		return false
	default:
		return true
	}
}

// ReviewerAvailable mirrors dispatch_flow's reviewer check: a resolved target
// without a rejection reason.
func ReviewerAvailable(resolution map[string]any) bool {
	if resolution["target"] == nil {
		return false
	}
	return !pyTruthy(resolution["rejection_reason"])
}

// FlowFinalState mirrors _drive_flow's terminal projection:
// "succeeded" if not loop.remainder else "failed". A non-empty remainder can be
// whitespace (" ") and still fails the run.
func FlowFinalState(remainder string) string {
	if remainder == "" {
		return "succeeded"
	}
	return "failed"
}

// ---------------------------------------------------------------------------
// batch dispatch caps (dispatch.py + employees_http.py)
// ---------------------------------------------------------------------------

// Rejection is one all-or-nothing refusal entry. Reason is any because Python
// passes a truthy rejection_reason through unchanged (the default is the
// Chinese "找不到员工。" string) and Candidates preserves the owner's shape.
type Rejection struct {
	Index      int
	Reason     any
	Candidates any
}

// BatchRejection mirrors dispatch_batch's rejection test:
// `resolution.get("rejection_reason") or (target is None and temporary is None)`.
// The reason defaults to "找不到员工。" and candidates to an empty list.
func BatchRejection(index int, resolution map[string]any) (Rejection, bool) {
	reason := resolution["rejection_reason"]
	rejected := pyTruthy(reason) ||
		(resolution["target"] == nil && resolution["temporary"] == nil)
	if !rejected {
		return Rejection{}, false
	}
	text := any("找不到员工。")
	if pyTruthy(reason) {
		text = reason
	}
	candidates := resolution["candidates"]
	if !pyTruthy(candidates) {
		candidates = []any{}
	}
	return Rejection{Index: index, Reason: text, Candidates: candidates}, true
}

// BatchRejectedError mirrors the conservative all-or-nothing refusal: 409
// CONFLICT "dispatch refused; nothing was dispatched" with the rejections.
func BatchRejectedError(rejections []Rejection) *Error {
	encoded := make([]map[string]any, len(rejections))
	for i, rejection := range rejections {
		encoded[i] = map[string]any{
			"index": rejection.Index, "reason": rejection.Reason, "candidates": rejection.Candidates,
		}
	}
	return NewError(409, CodeConflict, "dispatch refused; nothing was dispatched",
		map[string]any{"rejections": encoded})
}

// BatchLimitError mirrors _LocalTurnQuota.check_batch's verbatim spec text
// (0x24f05203): 409 CONFLICT, details.employee_code = BATCH_LIMIT.
func BatchLimitError(batchLimit int) *Error {
	return NewError(409, CodeConflict,
		fmt.Sprintf("错误: 一批最多 %d 件，一件都没派。分两批派，或者把相近的几件合成一件。", batchLimit),
		map[string]any{"employee_code": "BATCH_LIMIT"})
}

// TurnLimitError mirrors _LocalTurnQuota.consume's verbatim spec text
// (0x24f0522a/0x24f0678b): 409 CONFLICT, details.employee_code = TURN_LIMIT.
func TurnLimitError(turnCount, count, turnLimit int) *Error {
	return NewError(409, CodeConflict,
		fmt.Sprintf("错误: 这一轮已经派了 %d 件，再派 %d 件超过一轮上限 %d 件，一件都没派。",
			turnCount, count, turnLimit),
		map[string]any{"employee_code": "TURN_LIMIT"})
}

// TurnQuota mirrors employees_http._LocalTurnQuota: the batch cap is checked
// before the turn counter, and the turn cap counts every dispatched item of the
// current turn (BeginTurn resets it). Like the Python class, a refused consume
// leaves the counter unchanged.
type TurnQuota struct {
	BatchLimit int
	TurnLimit  int
	TurnCount  int
}

// NewTurnQuota builds a quota with the spec §5.4 B9 defaults (10 / 20).
func NewTurnQuota(batchLimit, turnLimit int) *TurnQuota {
	return &TurnQuota{BatchLimit: batchLimit, TurnLimit: turnLimit}
}

// BeginTurn mirrors begin_turn (a new user turn resets the per-turn count).
func (q *TurnQuota) BeginTurn() { q.TurnCount = 0 }

// CheckBatch mirrors check_batch: only the batch size is checked here.
func (q *TurnQuota) CheckBatch(count int) error {
	if count > q.BatchLimit {
		return BatchLimitError(q.BatchLimit)
	}
	return nil
}

// Consume mirrors consume: over the turn cap refuses WITHOUT incrementing.
func (q *TurnQuota) Consume(count int) error {
	if q.TurnCount+count > q.TurnLimit {
		return TurnLimitError(q.TurnCount, count, q.TurnLimit)
	}
	q.TurnCount += count
	return nil
}

// ---------------------------------------------------------------------------
// dispatch error mapping (dispatch.py _map_seam_error / employees_http.py)
// ---------------------------------------------------------------------------

// MapSeamError mirrors _map_seam_error for an employees-style domain error
// (any exception carrying a string .code): the status comes from the code
// suffix/special cases, a code outside the frozen vocabulary becomes CONFLICT,
// the verbatim message is capped at 1024 chars and details.employee_code keeps
// the domain code. A RunError passes through UNCHANGED, which is the caller's
// branch (an error that is already this package's *Error is returned as-is).
func MapSeamError(code, message string) *Error {
	status := 409
	switch {
	case strings.HasSuffix(code, "NOT_FOUND"):
		status = 404
	case code == "PERMISSION_DENIED":
		status = 403
	case code == "BUDGET_EXCEEDED":
		status = 422
	case code == "VALIDATION_FAILED":
		status = 400
	}
	contractCode := CodeConflict
	if knownCodes[code] {
		contractCode = code
	}
	return NewError(status, contractCode, message, map[string]any{"employee_code": code})
}

// MapEmployeeError mirrors employees_http._map_employee_error's structured
// detail branch: the HTTP status is preserved, an unknown employee code becomes
// CONFLICT, the message defaults to "employee dispatch failed" and is capped.
// The non-structured fallback (upstream_error's status table + body pruning)
// stays with the HTTP adapter.
func MapEmployeeError(statusCode int, detailCode, detailMessage string) *Error {
	contractCode := CodeConflict
	if knownCodes[detailCode] {
		contractCode = detailCode
	}
	if detailMessage == "" {
		detailMessage = "employee dispatch failed"
	}
	return NewError(statusCode, contractCode, TruncateChars(detailMessage, MaxErrorChars),
		map[string]any{"employee_code": detailCode})
}

// ---------------------------------------------------------------------------
// helpers
// ---------------------------------------------------------------------------

func maxElapsedMs(seconds float64) int64 {
	scaled := seconds * 1000 // Python int(): truncation toward zero
	// A float-to-int64 conversion outside the range is implementation-defined in
	// Go; clamp so a pathological deadline cannot wrap. Python would keep the
	// huge positive integer (documented divergence, like NormalizeTimeout).
	if math.IsNaN(scaled) || scaled < float64(math.MinInt64) {
		return 1000
	}
	if scaled >= float64(math.MaxInt64) {
		return math.MaxInt64
	}
	ms := int64(scaled)
	if ms < 1000 {
		return 1000
	}
	return ms
}

func minInt(a, b int) int {
	if a < b {
		return a
	}
	return b
}

// pyTruthy mirrors Python bool() for JSON-derived values (NaN is truthy).
func pyTruthy(value any) bool {
	switch v := value.(type) {
	case nil:
		return false
	case bool:
		return v
	case string:
		return v != ""
	case float64:
		return v != 0
	case int:
		return v != 0
	case int64:
		return v != 0
	case json.Number:
		f, err := v.Float64()
		return err == nil && f != 0
	case []any:
		return len(v) > 0
	case map[string]any:
		return len(v) > 0
	default:
		return true
	}
}

// pyInt mirrors int(value) for the validated-JSON shapes dispatch items carry:
// bool → 0/1, integral or fractional floats truncate toward zero, decimal
// strings parse (surrounding whitespace and digit underscores allowed).
func pyInt(value any) (int, error) {
	switch v := value.(type) {
	case bool:
		if v {
			return 1, nil
		}
		return 0, nil
	case int:
		return v, nil
	case int64:
		if v > math.MaxInt {
			return math.MaxInt, nil
		}
		return int(v), nil
	case float64:
		if math.IsNaN(v) || math.IsInf(v, 0) {
			return 0, fmt.Errorf("cannot convert %v to int", v)
		}
		if v >= float64(math.MaxInt) {
			return math.MaxInt, nil
		}
		if v <= float64(math.MinInt) {
			return math.MinInt, nil
		}
		return int(v), nil
	case json.Number:
		if parsed, err := strconv.ParseInt(v.String(), 10, 64); err == nil {
			return pyInt(parsed)
		}
		f, err := strconv.ParseFloat(v.String(), 64)
		if err != nil {
			return 0, fmt.Errorf("cannot convert %q to int", v.String())
		}
		return pyInt(f)
	case string:
		text := strings.TrimSpace(strings.ReplaceAll(v, "_", ""))
		parsed, err := strconv.ParseInt(text, 10, 64)
		if err != nil {
			return 0, fmt.Errorf("cannot convert %q to int", v)
		}
		return pyInt(parsed)
	default:
		return 0, fmt.Errorf("cannot convert %T to int", value)
	}
}

// pyRepr mirrors Python's repr(str) for the f-string "{name!r}" used in the
// forbidden-tool message: single quotes unless the string contains ' and no ",
// backslash/quote/control escapes, printable Unicode kept verbatim and
// non-printable escaped as \xNN / \uNNNN / \UNNNNNNNN.
func pyRepr(s string) string {
	quote := byte('\'')
	if strings.ContainsRune(s, '\'') && !strings.ContainsRune(s, '"') {
		quote = '"'
	}
	var b strings.Builder
	b.WriteByte(quote)
	for _, r := range s {
		switch {
		case r == '\\':
			b.WriteString(`\\`)
		case r == rune(quote):
			b.WriteByte('\\')
			b.WriteRune(r)
		case r == '\t':
			b.WriteString(`\t`)
		case r == '\n':
			b.WriteString(`\n`)
		case r == '\r':
			b.WriteString(`\r`)
		case unicode.IsPrint(r):
			b.WriteRune(r)
		case r <= 0xff:
			fmt.Fprintf(&b, `\x%02x`, r)
		case r <= 0xffff:
			fmt.Fprintf(&b, `\u%04x`, r)
		default:
			fmt.Fprintf(&b, `\U%08x`, r)
		}
	}
	b.WriteByte(quote)
	return b.String()
}
