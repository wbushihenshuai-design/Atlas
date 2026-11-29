// Package runrepo is the Go port of the run-owner repository's PURE projection /
// aggregation logic in services/run/repository.py:
//
//   - _run_dict: a `SELECT * FROM runs` row -> the run DTO the repository hands
//     to the service/router. The JSON columns are decoded with json.loads
//     semantics (`spec_json` -> `spec`, `recovery_json` -> `recovery`,
//     `reserved_json` -> `reserved`, `artifacts_json` -> `artifacts`, and a
//     truthy `error_json` -> `error`), `cancel_requested` becomes bool(int), and
//     the key ORDER is the CPython one produced by pop-then-append. A pinned
//     quirk: `error_json` is only READ (never popped), so the raw column stays in
//     the DTO next to the decoded `error`;
//   - list_runs / children_of: the optional workspace_id / parent_run_id exact
//     filters plus `ORDER BY created_at` (ties are a query-plan artifact; Go
//     keeps the caller's row order, see the package doc of internal/schedulerrepo
//     for the same convention);
//   - stats aggregation: run_counts' `SELECT state, COUNT(*) ... GROUP BY state`
//     projection and health()'s {"ok": user_version == 1, "schema_version"} —
//     the 1-row-per-state report behind /status "runs" and the readiness probe;
//   - latest_checkpoint: the checkpoint row -> {"run_id","seq","attempt",
//     "messages","pending_tool"} projection, including the falsy
//     pending_tool_json -> None rule that mirrors save_checkpoint's
//     `json.dumps(pending_tool) if pending_tool else None`;
//   - the child-budget reservation arithmetic: reserve_child_budget's remaining
//     budget (2 required + 2 conditional token limits), its exact ValueError
//     texts and first-failing-limit order, the `merged` reserved mapping's
//     dict-assignment order, and settle_child_budget's max(0, ...) release plus
//     the parent usage accumulation.
//
// The durable boundary is respected: no SQL, no sqlite3, no transaction, no
// clock, no uuid. Callers hand in the row values / projected snapshots and keep
// every conditional UPDATE (first-writer-wins SET … WHERE), the resume/outbox
// writes, and the JSON *encoding* of the write shapes (json.dumps with the
// default ", "/": " separators, which is caller I/O — Python-verified bytes are
// pinned only for the read-side projection, encoded with runevents.EncodeJSON).
//
// COMPLEMENTARY owners — deliberately NOT duplicated here:
//   - internal/runstate: the state machine (_TRANSITIONS, terminal triple),
//     mark_terminal/mark_started/set_state/request_cancel race predicates,
//     recover_interrupted's selection and the cancel/recover guards. runrepo
//     only borrows runstate.Terminal for the parent guard and mirrors the
//     service.py ValueError -> 422 BUDGET_EXCEEDED mapping;
//   - internal/runevents: the event log/outbox envelope, seq allocation,
//     replay/latest_seq, prune, relay and SSE bytes (append_event/events/
//     pending_events/mark_events_published/prune_events stay there);
//   - internal/legacysessions: the frozen M1 session/message shapes, list_sessions
//     ordering, `stats()`'s {sessions,messages} projection (which deliberately
//     drops memories) and compact/stats envelopes — the run table projection is
//     this package's job, the legacy store projection is theirs;
//   - internal/gatewaylogic: idempotency_begin's new/replay/in_flight/reused
//     classification with the lazy TTL purge (identical contract, same 4-way
//     outcome; the repository's durable copy of that algorithm is not
//     re-implemented here) and the gateway error envelope;
//   - internal/runorchestration: ChildBudget/RootBudget (building a child SPEC),
//     RemainingToolBudget (the orchestrator's own pre-call tool budget) and the
//     RunError envelope helper. The reservation below is the durable parent row
//     arithmetic (4 names, reserved_json accumulate/release) and exists nowhere
//     else; it shares only the `limit - used - reserved` shape.
//
// Known divergences (documented, not silently "fixed"):
//   - int64 bounds: CPython ints are unbounded and SQLite INTEGER is int64, so
//     run columns are int64 here; a JSON number beyond int64 in spec_json
//     decodes as float64 (runevents.DecodeObj's rule) instead of an exact int.
//   - json.loads edge literals: NaN/Infinity/-Infinity are rejected by Go's
//     decoder (CPython accepts them) and duplicate object keys keep both entries
//     in the ordered Obj (CPython keeps the last value at the first position).
//     Owner-written columns never produce either shape (json.dumps output).
//   - `Object`/`Array` order is preserved for spec/recovery/reserved/artifacts
//     (runevents.DecodeObj); CPython's dict(row) column order is fixed by the
//     schema (see ProjectRun).
//   - list_runs' `ORDER BY created_at` has no tiebreaker: the pinned tie order is
//     the observed SQLite order for the probe fixture, not a contract.
//   - run_counts/health: SQLite's GROUP BY order without ORDER BY is a
//     temp-sorter artifact (group key ascending, BINARY collation). CountStates
//     reproduces that order; RunCounts preserves whatever order the caller
//     supplies.
//   - reserved_json values are int64 (Python accepts floats/bools in that JSON,
//     e.g. True == 1; the owner only ever writes ints).
package runrepo

import (
	"encoding/json"
	"fmt"
	"sort"
	"strings"

	"atlas/internal/runevents"
	"atlas/internal/runorchestration"
	"atlas/internal/runstate"
)

// CodeBudgetExceeded is the contract code the run service uses for a rejected
// child budget (services/run/errors.py budget_exceeded -> 422).
const CodeBudgetExceeded = "BUDGET_EXCEEDED"

// BudgetExceeded mirrors errors.py budget_exceeded(message) — reached from
// service.py create_run's `except ValueError as exc: raise budget_exceeded(
// str(exc)) from None`, i.e. every ReserveChildBudget error is surfaced as this
// 422 BUDGET_EXCEEDED (non-retryable, no details), preserving the ValueError text
// verbatim.
func BudgetExceeded(message string) *runorchestration.Error {
	return runorchestration.NewError(422, CodeBudgetExceeded, message, nil)
}

// RunRow is one `SELECT * FROM runs` row: the schema columns in schema order
// (repository.RUN_SCHEMA), with SQLite's type mapping (TEXT -> string, INTEGER ->
// int64, REAL -> float64) and nil pointers for nullable columns. ProjectRun needs
// the full row, exactly like _run_dict (a narrower SELECT raises KeyError in
// Python; here the zero values would silently stand in, so callers must project
// `SELECT *` rows).
type RunRow struct {
	RunID           string
	ParentRunID     *string
	SessionID       string
	WorkspaceID     string
	PrincipalID     string
	State           string
	SpecJSON        string
	Attempt         int64
	Steps           int64
	ToolCalls       int64
	InputTokens     int64
	OutputTokens    int64
	ReasoningTokens int64
	CostMicroUSD    int64
	OutputContent   string
	OutputReasoning *string
	ArtifactsJSON   string
	ErrorJSON       *string
	RecoveryJSON    string
	CheckpointSeq   int64
	LastSeq         int64
	CreatedAt       float64
	StartedAt       *float64
	FinishedAt      *float64
	// CancelRequested is the INTEGER column (0/1 from the owner, any non-zero
	// value is truthy for bool()).
	CancelRequested int64
	CancelReason    *string
	ReservedJSON    string
}

// ProjectRun mirrors repository._run_dict exactly, including the CPython
// insertion order produced by `run = dict(row)` followed by the pop/replace
// steps:
//
//	spec_json is popped and `spec` appended;
//	`error` is appended (error_json is NOT popped, so the raw TEXT column stays);
//	recovery_json / reserved_json / artifacts_json are popped and appended;
//	cancel_requested is replaced in place by bool(...).
//
// Final key order: run_id, parent_run_id, session_id, workspace_id,
// principal_id, state, attempt, steps, tool_calls, input_tokens, output_tokens,
// reasoning_tokens, cost_microusd, output_content, output_reasoning, error_json,
// checkpoint_seq, last_seq, created_at, started_at, finished_at,
// cancel_requested, cancel_reason, spec, error, recovery, reserved, artifacts.
//
// Decode failures mirror json.JSONDecodeError escaping get_run (Python raises out
// of the projection); the error names the offending column.
func ProjectRun(row RunRow) (runevents.Obj, error) {
	spec, err := decodeJSONText(row.SpecJSON)
	if err != nil {
		return nil, fmt.Errorf("runs.spec_json: %w", err)
	}
	recovery, err := decodeJSONText(row.RecoveryJSON)
	if err != nil {
		return nil, fmt.Errorf("runs.recovery_json: %w", err)
	}
	reserved, err := decodeJSONText(row.ReservedJSON)
	if err != nil {
		return nil, fmt.Errorf("runs.reserved_json: %w", err)
	}
	artifacts, err := decodeJSONText(row.ArtifactsJSON)
	if err != nil {
		return nil, fmt.Errorf("runs.artifacts_json: %w", err)
	}
	// error = json.loads(error_json) if error_json else None (falsy column -> None)
	var runError any
	if row.ErrorJSON != nil && *row.ErrorJSON != "" {
		runError, err = decodeJSONText(*row.ErrorJSON)
		if err != nil {
			return nil, fmt.Errorf("runs.error_json: %w", err)
		}
	}
	return runevents.Obj{
		{Key: "run_id", Value: row.RunID},
		{Key: "parent_run_id", Value: optionalString(row.ParentRunID)},
		{Key: "session_id", Value: row.SessionID},
		{Key: "workspace_id", Value: row.WorkspaceID},
		{Key: "principal_id", Value: row.PrincipalID},
		{Key: "state", Value: row.State},
		{Key: "attempt", Value: row.Attempt},
		{Key: "steps", Value: row.Steps},
		{Key: "tool_calls", Value: row.ToolCalls},
		{Key: "input_tokens", Value: row.InputTokens},
		{Key: "output_tokens", Value: row.OutputTokens},
		{Key: "reasoning_tokens", Value: row.ReasoningTokens},
		{Key: "cost_microusd", Value: row.CostMicroUSD},
		{Key: "output_content", Value: row.OutputContent},
		{Key: "output_reasoning", Value: optionalString(row.OutputReasoning)},
		{Key: "error_json", Value: optionalString(row.ErrorJSON)},
		{Key: "checkpoint_seq", Value: row.CheckpointSeq},
		{Key: "last_seq", Value: row.LastSeq},
		{Key: "created_at", Value: row.CreatedAt},
		{Key: "started_at", Value: optionalFloat(row.StartedAt)},
		{Key: "finished_at", Value: optionalFloat(row.FinishedAt)},
		{Key: "cancel_requested", Value: row.CancelRequested != 0},
		{Key: "cancel_reason", Value: optionalString(row.CancelReason)},
		{Key: "spec", Value: spec},
		{Key: "error", Value: runError},
		{Key: "recovery", Value: recovery},
		{Key: "reserved", Value: reserved},
		{Key: "artifacts", Value: artifacts},
	}, nil
}

// EncodeRun renders the projected DTO with runevents' CPython-compatible compact
// encoder (the response body shape).
func EncodeRun(row RunRow) (string, error) {
	projected, err := ProjectRun(row)
	if err != nil {
		return "", err
	}
	return runevents.EncodeJSON(projected)
}

// ListRuns mirrors list_runs' predicate + ordering:
//
//	SELECT * FROM runs [WHERE workspace_id=?] [AND parent_run_id=?] ORDER BY created_at
//
// A nil filter is Python's None (clause omitted); a non-nil filter is an exact
// TEXT equality, so NULL parent_run_id rows never match a parent filter. The
// result is a new slice sorted ascending by created_at; equal created_at values
// keep the caller's row order (SQLite leaves the tie order to the query plan —
// see the divergence note). It never mutates the input.
func ListRuns(runs []RunRow, workspaceID, parentRunID *string) []RunRow {
	out := make([]RunRow, 0, len(runs))
	for _, run := range runs {
		if workspaceID != nil && run.WorkspaceID != *workspaceID {
			continue
		}
		if parentRunID != nil && (run.ParentRunID == nil || *run.ParentRunID != *parentRunID) {
			continue
		}
		out = append(out, run)
	}
	sort.SliceStable(out, func(i, j int) bool { return out[i].CreatedAt < out[j].CreatedAt })
	return out
}

// ChildrenOf mirrors `children_of(run_id) = list_runs(parent_run_id=run_id)`.
func ChildrenOf(runs []RunRow, runID string) []RunRow {
	return ListRuns(runs, nil, &runID)
}

// StateCount is one GROUP BY state row (state, COUNT(*)).
type StateCount struct {
	State string
	Count int64
}

// RunCounts mirrors run_counts' projection `{row["state"]: row["n"]}` as an
// ordered mapping: the caller supplies the GROUP BY rows in the order SQLite
// returned them, so the JSON key order matches Python's dict. Duplicate states
// keep the first position and the last value (dict assignment).
func RunCounts(groups []StateCount) runevents.Obj {
	out := make(runevents.Obj, 0, len(groups))
	for _, group := range groups {
		out = out.Set(group.State, group.Count)
	}
	return out
}

// CountStates is the pure equivalent of `SELECT state, COUNT(*) FROM runs GROUP
// BY state` over projected rows, ordered like the observed SQLite result (group
// key ascending under the BINARY collation == Go string order; the order is a
// temp-sorter artifact, not a contract). With no rows it returns an empty slice
// (Python's cursor yields no rows, so run_counts() is {}).
func CountStates(runs []RunRow) []StateCount {
	counts := make(map[string]int64, len(runs))
	states := make([]string, 0, len(runs))
	for _, run := range runs {
		if _, seen := counts[run.State]; !seen {
			states = append(states, run.State)
		}
		counts[run.State]++
	}
	sort.Strings(states)
	out := make([]StateCount, len(states))
	for index, state := range states {
		out[index] = StateCount{State: state, Count: counts[state]}
	}
	return out
}

// Health mirrors repository.health():
//
//	{"ok": version == 1, "schema_version": version}
//
// where version is `PRAGMA user_version`. The sqlite3.Error path returns the
// IDENTICAL projection for version 0 (`{"ok": False, "schema_version": 0}`), so
// the caller reports Health(0) on a storage failure; no error value is needed.
func Health(schemaVersion int64) runevents.Obj {
	return runevents.Obj{
		{Key: "ok", Value: schemaVersion == 1},
		{Key: "schema_version", Value: schemaVersion},
	}
}

// CheckpointRow is one checkpoints row (repository.RUN_SCHEMA).
type CheckpointRow struct {
	RunID           string
	Seq             int64
	Attempt         int64
	MessagesJSON    string
	PendingToolJSON *string
	// CreatedAt is the REAL column; latest_checkpoint does not project it.
	CreatedAt float64
}

// LatestCheckpoint mirrors latest_checkpoint's projection
//
//	{"run_id", "seq", "attempt", "messages": json.loads(messages_json),
//	 "pending_tool": json.loads(pending_tool_json) if pending_tool_json else None}
//
// The first return is nil when the row is nil (Python returns None); `found`
// reports that. messages_json is decoded unconditionally (NOT NULL column);
// pending_tool_json uses Python truthiness, so an empty column is None while a
// stored "null" decodes to None as well. The row selection (ORDER BY seq DESC
// LIMIT 1) is SQL and stays with the caller — the (run_id, seq) primary key makes
// "latest" unambiguous.
func LatestCheckpoint(row *CheckpointRow) (runevents.Obj, bool, error) {
	if row == nil {
		return nil, false, nil
	}
	messages, err := decodeJSONText(row.MessagesJSON)
	if err != nil {
		return nil, false, fmt.Errorf("checkpoints.messages_json: %w", err)
	}
	var pendingTool any
	if row.PendingToolJSON != nil && *row.PendingToolJSON != "" {
		pendingTool, err = decodeJSONText(*row.PendingToolJSON)
		if err != nil {
			return nil, false, fmt.Errorf("checkpoints.pending_tool_json: %w", err)
		}
	}
	return runevents.Obj{
		{Key: "run_id", Value: row.RunID},
		{Key: "seq", Value: row.Seq},
		{Key: "attempt", Value: row.Attempt},
		{Key: "messages", Value: messages},
		{Key: "pending_tool", Value: pendingTool},
	}, true, nil
}

// EncodeCheckpoint renders the projected checkpoint DTO compactly.
func EncodeCheckpoint(row *CheckpointRow) (string, error) {
	projected, found, err := LatestCheckpoint(row)
	if err != nil {
		return "", err
	}
	if !found {
		return "", fmt.Errorf("no checkpoint")
	}
	return runevents.EncodeJSON(projected)
}

// budgetNames is the four-name reservation vocabulary in the order
// reserve_child_budget/settle_child_budget iterate it (the order also decides
// which limit fails first and where new reserved_json keys are appended).
var budgetNames = [4]string{"max_steps", "max_tool_calls", "max_input_tokens", "max_output_tokens"}

// BudgetNames lists the reservation names in iteration order (fresh slice).
func BudgetNames() []string {
	out := make([]string, len(budgetNames))
	copy(out, budgetNames[:])
	return out
}

// ParentBudget is the parent spec's budget as the reservation reads it:
// budget["max_steps"] / budget["max_tool_calls"] are indexed (a KeyError in
// Python when absent — outside the RunSpec contract, dto.BudgetModel requires
// both), while the token limits use budget.get(name), so nil is None.
type ParentBudget struct {
	MaxSteps        int64
	MaxToolCalls    int64
	MaxInputTokens  *int64
	MaxOutputTokens *int64
}

// limit resolves the budget value for name (nil = the mapping has no such key).
func (b ParentBudget) limit(name string) *int64 {
	switch name {
	case "max_steps":
		return &b.MaxSteps
	case "max_tool_calls":
		return &b.MaxToolCalls
	case "max_input_tokens":
		return b.MaxInputTokens
	case "max_output_tokens":
		return b.MaxOutputTokens
	default:
		return nil
	}
}

// ChildBudget is the child's budget mapping as child_budget.get(name) reads it:
// nil means the key is absent (Python None), so the limit is neither checked nor
// added to the reservation.
type ChildBudget struct {
	MaxSteps        *int64
	MaxToolCalls    *int64
	MaxInputTokens  *int64
	MaxOutputTokens *int64
}

// want resolves the child's wanted value for name (nil = absent/None).
func (b ChildBudget) want(name string) *int64 {
	switch name {
	case "max_steps":
		return b.MaxSteps
	case "max_tool_calls":
		return b.MaxToolCalls
	case "max_input_tokens":
		return b.MaxInputTokens
	case "max_output_tokens":
		return b.MaxOutputTokens
	default:
		return nil
	}
}

// Usage is the run's consumed counters (runs.steps/tool_calls/*_tokens/
// cost_microusd).
type Usage struct {
	Steps           int64
	ToolCalls       int64
	InputTokens     int64
	OutputTokens    int64
	ReasoningTokens int64
	CostMicroUSD    int64
}

// Add returns the component-wise sum (settle's `steps=steps+?` UPDATE).
func (u Usage) Add(other Usage) Usage {
	return Usage{
		Steps:           u.Steps + other.Steps,
		ToolCalls:       u.ToolCalls + other.ToolCalls,
		InputTokens:     u.InputTokens + other.InputTokens,
		OutputTokens:    u.OutputTokens + other.OutputTokens,
		ReasoningTokens: u.ReasoningTokens + other.ReasoningTokens,
		CostMicroUSD:    u.CostMicroUSD + other.CostMicroUSD,
	}
}

// ParentSnapshot is the projected parent run row (the get_run DTO subset) the
// budget reservation reads: state/cancel_requested for the guard, the spec
// budget, the reserved_json mapping in its stored order, and the consumed
// counters.
type ParentSnapshot struct {
	State           string
	CancelRequested bool
	Budget          ParentBudget
	// Reserved is reserved_json decoded in stored order; values are int64.
	Reserved runevents.Obj
	Usage    Usage
}

// RemainingBudget mirrors the inline `remaining` dict of reserve_child_budget:
//
//	max_steps / max_tool_calls: budget[name] - used - reserved.get(name, 0)
//	the two token limits: only when budget.get(name) is not None
//
// The returned map loses the Python insertion order, which only matters for the
// error precedence inside ReserveChildBudget (it iterates BudgetNames and skips
// absent token keys).
func RemainingBudget(parent *ParentSnapshot) map[string]int64 {
	remaining := make(map[string]int64, 4)
	for _, name := range budgetNames {
		limit := parent.Budget.limit(name)
		if limit == nil {
			continue
		}
		used := int64(0)
		switch name {
		case "max_steps":
			used = parent.Usage.Steps
		case "max_tool_calls":
			used = parent.Usage.ToolCalls
		case "max_input_tokens":
			used = parent.Usage.InputTokens
		case "max_output_tokens":
			used = parent.Usage.OutputTokens
		}
		remaining[name] = *limit - used - reservedInt(parent.Reserved, name)
	}
	return remaining
}

// ReserveChildBudget mirrors the PURE half of repository.reserve_child_budget: it
// validates the parent, checks every remaining limit against the child's wanted
// value in iteration order (first failure wins) and returns the `merged` reserved
// mapping that the caller writes back as reserved_json.
//
// Errors are Python's bare ValueErrors, text for text:
//   - nil parent: "parent run not found" (get_run returned no row);
//   - terminal or cancel_requested parent: "a terminal or cancelling parent
//     cannot create children" (runstate.ParentCreateChildGuard raises the same
//     text as 409 CONFLICT one level up);
//   - overflow: "child budget exceeds parent remaining {name} ({wanted} > {limit})".
//
// service.py maps every ValueError here to BudgetExceeded(str(exc)).
//
// Edge cases mirrored: the two token limits are SKIPPED when the parent budget has
// no such key (even when the child sets them), yet the child's token values are
// still added to the returned reservation; the merged mapping keeps the parent's
// reserved order and appends new names in BudgetNames order.
func ReserveChildBudget(parent *ParentSnapshot, child ChildBudget) (runevents.Obj, error) {
	if parent == nil {
		return nil, fmt.Errorf("parent run not found")
	}
	if runstate.Terminal(runstate.State(parent.State)) || parent.CancelRequested {
		return nil, fmt.Errorf("a terminal or cancelling parent cannot create children")
	}
	remaining := RemainingBudget(parent)
	for _, name := range budgetNames {
		limit, ok := remaining[name]
		if !ok {
			continue
		}
		wanted := child.want(name)
		if wanted != nil && *wanted > limit {
			return nil, fmt.Errorf("child budget exceeds parent remaining %s (%d > %d)", name, *wanted, limit)
		}
	}
	merged := make(runevents.Obj, 0, len(parent.Reserved)+len(budgetNames))
	merged = append(merged, parent.Reserved...)
	for _, name := range budgetNames {
		wanted := child.want(name)
		if wanted == nil {
			continue
		}
		merged = merged.Set(name, reservedInt(merged, name)+*wanted)
	}
	return merged, nil
}

// SettleChildBudget mirrors the PURE half of repository.settle_child_budget: it
// releases the child's reservation with `reserved[name] = max(0,
// reserved.get(name, 0) - wanted)` for every wanted name (in BudgetNames order,
// existing keys keeping their position, missing keys appended as 0) and returns
// the parent's counters after `steps=steps+actual...`.
//
// A nil parent is the missing-row early return (Python writes nothing); found=false
// reports that. The counters are returned as a new Usage; no row is mutated.
func SettleChildBudget(parent *ParentSnapshot, child ChildBudget, actual Usage) (reserved runevents.Obj, totals Usage, found bool) {
	if parent == nil {
		return nil, Usage{}, false
	}
	released := make(runevents.Obj, 0, len(parent.Reserved)+len(budgetNames))
	released = append(released, parent.Reserved...)
	for _, name := range budgetNames {
		wanted := child.want(name)
		if wanted == nil {
			continue
		}
		next := reservedInt(released, name) - *wanted
		if next < 0 { // max(0, ...)
			next = 0
		}
		released = released.Set(name, next)
	}
	return released, parent.Usage.Add(actual), true
}

// reservedInt mirrors reserved.get(name, 0) for the int64 domain (a missing key
// and a stored 0 are indistinguishable, like Python's dict.get default).
func reservedInt(reserved runevents.Obj, name string) int64 {
	value, ok := reserved.Get(name)
	if !ok {
		return 0
	}
	switch typed := value.(type) {
	case int64:
		return typed
	case int:
		return int64(typed)
	case float64:
		return int64(typed)
	default:
		return 0
	}
}

func optionalString(value *string) any {
	if value == nil {
		return nil
	}
	return *value
}

func optionalFloat(value *float64) any {
	if value == nil {
		return nil
	}
	return *value
}

// decodeJSONText is json.loads for the run/checkpoint JSON columns.
func decodeJSONText(text string) (any, error) {
	return decodeJSONValue([]byte(text))
}

// decodeJSONValue mirrors json.loads' value mapping: JSON objects become ordered
// runevents.Obj (CPython dict), arrays stay ordered []any, integers decode to
// int64 and floats to float64 (the CPython int/float split), and true/false/null
// map to bool/nil. NaN/Infinity literals are rejected (Go's decoder), which the
// package doc lists as a divergence.
func decodeJSONValue(raw []byte) (any, error) {
	trimmed := trimSpace(raw)
	if len(trimmed) == 0 {
		return nil, fmt.Errorf("unexpected end of JSON input")
	}
	switch trimmed[0] {
	case '{':
		return runevents.DecodeObj(trimmed)
	case '[':
		var items []json.RawMessage
		if err := json.Unmarshal(trimmed, &items); err != nil {
			return nil, err
		}
		out := make([]any, len(items))
		for index, item := range items {
			value, err := decodeJSONValue(item)
			if err != nil {
				return nil, err
			}
			out[index] = value
		}
		return out, nil
	case '"':
		var text string
		if err := json.Unmarshal(trimmed, &text); err != nil {
			return nil, err
		}
		return text, nil
	case 't', 'f', 'n':
		var value any
		if err := json.Unmarshal(trimmed, &value); err != nil {
			return nil, err
		}
		return value, nil
	default:
		number := string(trimmed)
		if !hasFloatMarker(number) {
			var integer int64
			if err := json.Unmarshal(trimmed, &integer); err == nil {
				return integer, nil
			}
		}
		var floating float64
		if err := json.Unmarshal(trimmed, &floating); err != nil {
			return nil, err
		}
		return floating, nil
	}
}

func hasFloatMarker(text string) bool {
	return strings.ContainsAny(text, ".eE")
}

func trimSpace(raw []byte) []byte {
	start := 0
	for start < len(raw) && isSpaceByte(raw[start]) {
		start++
	}
	end := len(raw)
	for end > start && isSpaceByte(raw[end-1]) {
		end--
	}
	return raw[start:end]
}

func isSpaceByte(value byte) bool {
	switch value {
	case ' ', '\t', '\n', '\r':
		return true
	default:
		return false
	}
}
