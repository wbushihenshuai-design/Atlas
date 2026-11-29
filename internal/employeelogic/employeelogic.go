// Package employeelogic is the Go port of the employees pure logic in
// services/employees/models.py (EmployeeError/BudgetExceeded/PermissionDenied,
// parse_datetime, iso_time, Budget/GroupPolicy/ChildSpec/EmployeeCard validation,
// Budget.effective, effective_parallel, to_dict), services/employees/cards.py
// (normalize_card_patch, normalize_mcp_names, validate_dispatch_mcp,
// require_commands_permission, master_name), services/employees/repository.py
// (the pure state-transition guards behind create_child/_check_reservation,
// mark_*/checkpoint/consume_usage/_finish/review/request_cancel/retry/
// continue_run/prune_events and the roster decisions) and services/employees/
// testing.py (CHECK_STATES, resolve_test_command, shlex.split, run_check's
// output-tail/summary/state decisions).
//
// Only pure decisions are ported. SQLite persistence, threading, asyncio
// subprocess execution, uuid generation and the wall clock stay with the caller
// (functions take an explicit `now`). Error codes/messages mirror models.EmployeeError;
// HTTPStatus mirrors router._http_error. ValueError/TypeError mirrors are returned
// as plain errors (the router maps them to 422 INVALID_REQUEST), distinct from
// *Error (EmployeeError).
//
// Cross-language alignment: every pinned test value was produced by running the
// REAL Python owner (see the *_test.go headers and testdata/probe_employeelogic.py).
//
// Known divergences (documented, not silently "fixed"):
//   - Go typed fields cannot carry Python's untyped JSON: EmployeeCard.Parallel is
//     *int64, so the isinstance(parallel, bool) rejection is unreachable there (it
//     IS mirrored in NormalizeCardPatch, whose patch is map[string]any). Budget
//     non-nullable ints cannot be None (Python None max_steps raises TypeError).
//   - NormalizeCardPatch/NormalizeMCPNames accept integral float64 as ints (JSON
//     "5" decodes to float64 in Go but int in Python); a non-integral float64 is
//     rejected. Python json.loads would reject "5.0" (float) — Go cannot distinguish
//     it from "5" after decoding.
//   - ParseDatetime mirrors the CPython fromisoformat common subset (like
//     internal/toolslogic); exotic ISO forms (week dates, ordinal dates, lowercase
//     't') are not mirrored. Sub-µs fractions are truncated like datetime.
//   - pythonStrRepr mirrors Python repr for the common printable/ASCII case; exotic
//     non-printable Unicode escape forms may differ.
//   - _finish experience summary slices [:500] by rune (Python code points), not byte.
//   - run_check's subprocess/kill-tree/stop-flag polling is effectful; only the
//     state decision, output tail (str.splitlines) and summary strings are ported.
package employeelogic

import (
	"fmt"
	"math"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

// Error mirrors services/employees/models.py EmployeeError (code + message).
type Error struct {
	Code    string
	Message string
}

func (e *Error) Error() string { return e.Message }

func newError(code, message string) *Error { return &Error{Code: code, Message: message} }

// BudgetExceeded mirrors models.BudgetExceeded (code BUDGET_EXCEEDED).
func BudgetExceeded(message string) *Error { return newError("BUDGET_EXCEEDED", message) }

// PermissionDenied mirrors models.PermissionDenied (code PERMISSION_DENIED).
func PermissionDenied(message string) *Error { return newError("PERMISSION_DENIED", message) }

// HTTPStatus mirrors router._http_error: 404 for *NOT_FOUND else 409, with
// PERMISSION_DENIED→403, BUDGET_EXCEEDED→422, VALIDATION_FAILED→400.
func (e *Error) HTTPStatus() int {
	status := 409
	if strings.HasSuffix(e.Code, "NOT_FOUND") {
		status = 404
	}
	switch e.Code {
	case "PERMISSION_DENIED":
		status = 403
	case "BUDGET_EXCEEDED":
		status = 422
	case "VALIDATION_FAILED":
		status = 400
	}
	return status
}

// Constants mirror models.py / testing.py / repository.py.
var (
	Kinds              = []string{"view", "work", "review"}
	RoleKind           = map[string]string{"scout": "view", "analyst": "view", "worker": "work", "reviewer": "review", "monitor": "view"}
	FixedRoles         = []string{"scout", "analyst", "worker", "reviewer", "monitor"}
	TerminalStates     = map[string]bool{"succeeded": true, "failed": true, "cancelled": true}
	ActiveStates       = map[string]bool{"queued": true, "running": true, "waiting_approval": true}
	ApprovalStrictness = map[string]int{"default": 0, "always": 1, "reject_required": 2}
	CardFields         = []string{"avatar", "parallel", "commands", "check"}
	CheckStates        = []string{"passed", "failed", "timeout", "stopped", "error"}
)

const (
	DefaultParallel     = 5
	MaxMCP              = 3
	OutputTailLines     = 40
	ReplayWindowSeconds = 3600
	ReplayCapacity      = 10000
	SchemaVersion       = 2
)

// IsCheckState reports membership in testing.CHECK_STATES.
func IsCheckState(s string) bool {
	for _, c := range CheckStates {
		if c == s {
			return true
		}
	}
	return false
}

func validStatus(s string) bool { return s == "active" || s == "paused" || s == "disabled" }

// ---- Python repr helpers (for error messages that embed repr) ----

func pythonStrRepr(s string) string {
	quote := byte('\'')
	if strings.ContainsRune(s, '\'') && !strings.ContainsRune(s, '"') {
		quote = '"'
	}
	var b strings.Builder
	b.WriteByte(quote)
	for _, r := range s {
		switch {
		case r == rune(quote) || r == '\\':
			b.WriteByte('\\')
			b.WriteRune(r)
		case r == '\n':
			b.WriteString("\\n")
		case r == '\r':
			b.WriteString("\\r")
		case r == '\t':
			b.WriteString("\\t")
		case unicode.IsPrint(r):
			b.WriteRune(r)
		case r < 0x100:
			fmt.Fprintf(&b, "\\x%02x", r)
		case r < 0x10000:
			fmt.Fprintf(&b, "\\u%04x", r)
		default:
			fmt.Fprintf(&b, "\\U%08x", r)
		}
	}
	b.WriteByte(quote)
	return b.String()
}

func pythonListRepr(items []string) string {
	parts := make([]string, len(items))
	for i, s := range items {
		parts[i] = pythonStrRepr(s)
	}
	return "[" + strings.Join(parts, ", ") + "]"
}

// PythonListRepr mirrors Python's list repr ["a", "b"] for owner messages that
// embed a list (e.g. loop.REPORT_UNKNOWN). Additive export: internal/employeeloop
// reuses this instead of duplicating the repr rules.
func PythonListRepr(items []string) string { return pythonListRepr(items) }

func pythonTupleRepr(items []string) string {
	parts := make([]string, len(items))
	for i, s := range items {
		parts[i] = pythonStrRepr(s)
	}
	if len(items) == 1 {
		return "(" + parts[0] + ",)"
	}
	return "(" + strings.Join(parts, ", ") + ")"
}

// ---- parse_datetime / iso_time ----

var parseLayouts = []string{
	"2006-01-02T15:04:05.999999-07:00",
	"2006-01-02T15:04:05-07:00",
	"2006-01-02T15:04:05.999999-0700",
	"2006-01-02T15:04:05-0700",
	"2006-01-02T15:04:05.999999-07",
	"2006-01-02T15:04:05-07",
	"2006-01-02T15:04-07:00",
	"2006-01-02T15:04-0700",
	"2006-01-02T15:04-07",
	"20060102T150405.999999-07:00",
	"20060102T150405-07:00",
	"20060102T150405.999999-0700",
	"20060102T150405-0700",
	"20060102T150405.999999-07",
	"20060102T150405-07",
}

var naiveLayouts = []string{
	"2006-01-02T15:04:05.999999",
	"2006-01-02T15:04:05",
	"2006-01-02T15:04",
	"2006-01-02",
	"20060102T150405.999999",
	"20060102T150405",
	"20060102T1504",
	"20060102",
}

// ParseDatetime mirrors models.parse_datetime: fromisoformat(value.replace("Z",
// "+00:00")), an explicit offset is required (naive → ValueError "deadline_at must
// include an explicit timezone"), normalized to UTC. Parse failure → ValueError
// "Invalid isoformat string: <repr>". Sub-µs fractions truncated like datetime.
func ParseDatetime(value string) (time.Time, error) {
	s := strings.ReplaceAll(value, "Z", "+00:00")
	if i := strings.IndexAny(s, ".,"); i >= 0 {
		j := i + 1
		for j < len(s) && s[j] >= '0' && s[j] <= '9' {
			j++
		}
		if j-(i+1) > 6 {
			s = s[:i+7] + s[j:]
		}
		if s[i] == ',' {
			s = s[:i] + "." + s[i+1:]
		}
	}
	for _, layout := range parseLayouts {
		if t, err := time.Parse(layout, s); err == nil {
			return t.UTC(), nil
		}
	}
	for _, layout := range naiveLayouts {
		if _, err := time.Parse(layout, s); err == nil {
			return time.Time{}, fmt.Errorf("deadline_at must include an explicit timezone")
		}
	}
	return time.Time{}, fmt.Errorf("Invalid isoformat string: %s", pythonStrRepr(value))
}

// ISOTime mirrors models.iso_time: datetime.fromtimestamp(ts, utc).isoformat()
// with "+00:00"→"Z"; microseconds included only when nonzero (6 digits).
func ISOTime(ts float64) string {
	micros := int64(math.Round(ts * 1e6))
	sec := micros / 1e6
	micro := micros % 1e6
	if micro < 0 {
		micro += 1e6
		sec--
	}
	t := time.Unix(sec, micro*1000).UTC()
	base := t.Format("2006-01-02T15:04:05")
	if micro != 0 {
		base += fmt.Sprintf(".%06d", micro)
	}
	return base + "Z"
}

func unixFloat(t time.Time) float64 {
	return float64(t.Unix()) + float64(t.Nanosecond())/1e9
}

// ---- Budget ----

// Budget mirrors models.Budget. Nullable Python ints are *int64.
type Budget struct {
	DeadlineAt      string
	MaxElapsedMs    int64
	MaxSteps        int64
	MaxToolCalls    int64
	MaxInputTokens  *int64
	MaxOutputTokens *int64
	MaxCostMicrousd *int64
}

func i64p(v int64) *int64 { return &v }

// DefaultBudget mirrors the Budget field defaults (deadline_at required).
func DefaultBudget(deadlineAt string) Budget {
	return Budget{DeadlineAt: deadlineAt, MaxElapsedMs: 60000, MaxSteps: 6, MaxToolCalls: 20,
		MaxInputTokens: i64p(100000), MaxOutputTokens: i64p(16000), MaxCostMicrousd: nil}
}

// ValidateBudget mirrors Budget.__post_init__ (same check order/messages).
func ValidateBudget(b Budget) error {
	if _, err := ParseDatetime(b.DeadlineAt); err != nil {
		return err
	}
	if b.MaxElapsedMs < 1000 {
		return fmt.Errorf("invalid max_elapsed_ms")
	}
	if b.MaxSteps < 0 {
		return fmt.Errorf("invalid max_steps")
	}
	if b.MaxToolCalls < 0 {
		return fmt.Errorf("invalid max_tool_calls")
	}
	if b.MaxInputTokens != nil && *b.MaxInputTokens < 0 {
		return fmt.Errorf("invalid max_input_tokens")
	}
	if b.MaxOutputTokens != nil && *b.MaxOutputTokens < 0 {
		return fmt.Errorf("invalid max_output_tokens")
	}
	if b.MaxSteps < 1 {
		return fmt.Errorf("max_steps must be positive")
	}
	if b.MaxInputTokens != nil && *b.MaxInputTokens < 1 {
		return fmt.Errorf("max_input_tokens must be positive")
	}
	if b.MaxOutputTokens != nil && *b.MaxOutputTokens < 1 {
		return fmt.Errorf("max_output_tokens must be positive")
	}
	return nil
}

// DeadlineTS mirrors Budget.deadline_ts.
func (b Budget) DeadlineTS() (float64, error) {
	t, err := ParseDatetime(b.DeadlineAt)
	if err != nil {
		return 0, err
	}
	return unixFloat(t), nil
}

// Effective mirrors Budget.effective(now, parent_deadline_ts): deadline =
// min(deadline_ts, now+max_elapsed_ms/1000, parent_deadline); deadline<=now →
// BudgetExceeded("deadline has already passed"); returns a new Budget with the
// clamped deadline (ISOTime) and unchanged limits.
func (b Budget) Effective(now float64, parentDeadlineTS *float64) (Budget, error) {
	dts, err := b.DeadlineTS()
	if err != nil {
		return Budget{}, err
	}
	deadline := math.Min(dts, now+float64(b.MaxElapsedMs)/1000)
	if parentDeadlineTS != nil {
		deadline = math.Min(deadline, *parentDeadlineTS)
	}
	if deadline <= now {
		return Budget{}, BudgetExceeded("deadline has already passed")
	}
	out := b
	out.DeadlineAt = ISOTime(deadline)
	return out, nil
}

// ToDict mirrors Budget.to_dict (nullable fields → nil).
func (b Budget) ToDict() map[string]any {
	return map[string]any{
		"deadline_at": b.DeadlineAt, "max_elapsed_ms": b.MaxElapsedMs, "max_steps": b.MaxSteps,
		"max_tool_calls": b.MaxToolCalls, "max_input_tokens": nilIfNil(b.MaxInputTokens),
		"max_output_tokens": nilIfNil(b.MaxOutputTokens), "max_cost_microusd": nilIfNil(b.MaxCostMicrousd),
	}
}

func nilIfNil(p *int64) any {
	if p == nil {
		return nil
	}
	return *p
}

// ---- GroupPolicy ----

type GroupPolicy struct {
	MaxDepth       int64
	MaxConcurrency int64
}

func DefaultGroupPolicy() GroupPolicy { return GroupPolicy{MaxDepth: 2, MaxConcurrency: 4} }

func ValidateGroupPolicy(p GroupPolicy) error {
	if p.MaxDepth < 1 || p.MaxConcurrency < 1 {
		return fmt.Errorf("max_depth and max_concurrency must be positive")
	}
	return nil
}

// ---- ChildSpec ----

type ChildSpec struct {
	EmployeeID     string
	Messages       []map[string]any
	Scopes         []string
	AllowedTools   []string
	Budget         Budget
	WorkspaceID    string // "" stands for Python None
	ApprovalPolicy string
	RequiresReview bool
}

// ValidateChildSpec mirrors ChildSpec.__post_init__.
func ValidateChildSpec(s ChildSpec) error {
	if len(s.Messages) == 0 {
		return fmt.Errorf("messages must contain role and content")
	}
	for _, m := range s.Messages {
		role, hasRole := m["role"]
		_, hasContent := m["content"]
		if !hasRole || !truthy(role) || !hasContent {
			return fmt.Errorf("messages must contain role and content")
		}
	}
	if _, ok := ApprovalStrictness[s.ApprovalPolicy]; !ok {
		return fmt.Errorf("unknown approval_policy")
	}
	return nil
}

func truthy(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case string:
		return x != ""
	case bool:
		return x
	case int:
		return x != 0
	case int64:
		return x != 0
	case float64:
		return x != 0
	default:
		return true
	}
}

// ---- EmployeeCard ----

type EmployeeCard struct {
	EmployeeID        string
	Name              string
	Role              string
	Skills            []string
	ModelRef          string
	Status            string
	CurrentRunID      *string
	ExperienceSummary string
	CreatedAt         float64
	UpdatedAt         float64
	Kind              string
	Avatar            *string
	Parallel          *int64
	CommandsEnabled   bool
	CheckEnabled      bool
	Custom            bool
	MCP               []string
}

// DefaultCard mirrors the EmployeeCard field defaults (required fields supplied).
func DefaultCard(employeeID, name, role, modelRef string) EmployeeCard {
	return EmployeeCard{EmployeeID: employeeID, Name: name, Role: role, Skills: []string{}, ModelRef: modelRef,
		Status: "active", Kind: "work", Custom: true, MCP: []string{}}
}

// ValidateCard mirrors EmployeeCard.__post_init__ (same order/messages). The
// isinstance(parallel, bool) rejection is unreachable for the typed *int64 field
// (documented divergence); it is mirrored in NormalizeCardPatch.
func ValidateCard(c EmployeeCard) error {
	if !contains(Kinds, c.Kind) {
		return fmt.Errorf("kind must be one of %s", pythonTupleRepr(Kinds))
	}
	if c.Parallel != nil && (*c.Parallel < 1 || *c.Parallel > 10) {
		return fmt.Errorf("parallel must be an integer in 1..10 or null (default 5)")
	}
	if c.CommandsEnabled && c.Kind != "work" && c.Kind != "review" {
		return fmt.Errorf("commands can only be enabled for work/review kind employees")
	}
	if c.CheckEnabled && c.Kind != "view" && c.Kind != "work" {
		return fmt.Errorf("check can only be enabled for view/work kind employees")
	}
	if len(c.MCP) > MaxMCP {
		return fmt.Errorf("at most %d MCP servers per employee", MaxMCP)
	}
	return nil
}

// EffectiveParallel mirrors EmployeeCard.effective_parallel.
func (c EmployeeCard) EffectiveParallel() int64 {
	if c.Parallel == nil {
		return DefaultParallel
	}
	return *c.Parallel
}

// ToDict mirrors EmployeeCard.to_dict (skills/mcp as lists, nullable → nil).
func (c EmployeeCard) ToDict() map[string]any {
	return map[string]any{
		"employee_id": c.EmployeeID, "name": c.Name, "role": c.Role, "skills": strSlice(c.Skills),
		"model_ref": c.ModelRef, "status": c.Status, "current_run_id": nilIfStrNil(c.CurrentRunID),
		"experience_summary": c.ExperienceSummary, "created_at": c.CreatedAt, "updated_at": c.UpdatedAt,
		"kind": c.Kind, "avatar": nilIfStrNil(c.Avatar), "parallel": nilIfNil(c.Parallel),
		"commands_enabled": c.CommandsEnabled, "check_enabled": c.CheckEnabled, "custom": c.Custom,
		"mcp": strSlice(c.MCP),
	}
}

func nilIfStrNil(p *string) any {
	if p == nil {
		return nil
	}
	return *p
}

func strSlice(s []string) []string {
	if s == nil {
		return []string{}
	}
	return s
}

func contains(list []string, s string) bool {
	for _, x := range list {
		if x == s {
			return true
		}
	}
	return false
}

// runeSlice mirrors Python str[:n] (code-point slicing).
func runeSlice(s string, n int) string {
	if utf8.RuneCountInString(s) <= n {
		return s
	}
	count := 0
	for i := range s {
		if count == n {
			return s[:i]
		}
		count++
	}
	return s
}
