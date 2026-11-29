package employeechat

import (
	"fmt"
	"unicode/utf8"

	"atlas/internal/employeelogic"
	"atlas/internal/runorchestration"
)

// Dispatch constants mirrored from services/employees/dispatch.py (spec §5.4).
const (
	// TempRoleTimeout / TempBareTimeout are TEMP_ROLE_TIMEOUT / TEMP_BARE_TIMEOUT.
	TempRoleTimeout = 180
	TempBareTimeout = 300
	// ForegroundSwitchSeconds is FOREGROUND_SWITCH_SECONDS (~9 minutes).
	ForegroundSwitchSeconds = 9 * 60
	// WaitMin / WaitMax / DefaultWait are the spec §5.4 R20 wait bounds.
	WaitMin     = 1
	WaitMax     = 600
	DefaultWait = 30
	// LoopTest bounds (spec §5.4 R20 0x24df81e7).
	LoopTestConfigMin     = 1
	LoopTestConfigMax     = 600
	LoopTestConfigDefault = 300
	// Review floors by flow kind (spec §5.4 B2).
	ReviewFloorCode     = 300
	ReviewFloorResearch = 420
	// DefaultBatchLimit / DefaultTurnLimit are the spec §5.4 B9 defaults.
	DefaultBatchLimit = 10
	DefaultTurnLimit  = 20
)

// FixedTimeouts is FIXED_TIMEOUTS: the fixed-role timeout matrix, seconds.
var FixedTimeouts = map[string]int{
	"scout": 180, "worker": 300, "analyst": 240, "monitor": 600, "reviewer": 240,
}

// KindTimeouts is KIND_TIMEOUTS: the custom-employee timeout by kind.
var KindTimeouts = map[string]int{"view": 180, "work": 300, "review": 240}

// FlowTotalCapSeconds is FLOW_TOTAL_CAP_SECONDS (45 minutes).
const FlowTotalCapSeconds = runorchestration.FlowTotalCapSeconds

// DispatchMetaRule is DISPATCH_META_RULE (spec §5.4 R1, the meta-rule that
// outranks any example list).
const DispatchMetaRule = "派子智能体。判断标准：这件事需要我（情感/判断/跟用户对话）在场吗？不需要就派。" +
	"「必派场景列表」只是举例，元规则覆盖一切未列举的同类任务。" +
	"并行最大化：多个独立子任务一次 subagent_tool 一起派（schema 支持数组传多任务），不要串行。"

// DispatchSelfRule is DISPATCH_SELF_RULE (spec §5.4 B4): do trivial/known
// work yourself, dispatch the rest.
const DispatchSelfRule = "一步就能做完的事、我已经知道在哪的东西，我自己做；要搜好几次网页、翻好几个文件才有答案的，" +
	"派员工在后台做，我先接着跟主人说话，不让主人干等。"

// NormalizeTimeout mirrors dispatch.normalize_timeout. The four timeout helpers
// are byte-identical to run/dispatch.py's private copies, so they are delegated
// to internal/runorchestration instead of being reimplemented (see the package
// doc). bool/None → 0, positive ints kept, positive integral floats truncated,
// everything else 0; values beyond int64 saturate (Python ints are unbounded).
func NormalizeTimeout(value any) int { return runorchestration.NormalizeTimeout(value) }

// BatchItemTimeouts mirrors dispatch.batch_item_timeouts: batch-level times are
// per-item defaults, an item's own positive value wins.
func BatchItemTimeouts(outer, item map[string]any) map[string]int {
	return runorchestration.ItemTimeouts(outer, item)
}

// FlowTotalCap mirrors dispatch.flow_total_cap: any of the three times written →
// the whole flow is uncapped (nil), none written → the 45-minute cap.
func FlowTotalCap(timeouts []any) *int { return runorchestration.FlowTotalCap(timeouts) }

// WaitSeconds mirrors dispatch.wait_seconds: 1..600, bad values fall back to
// DEFAULT_WAIT, no_wait_cap lifts the 600 ceiling.
func WaitSeconds(value any, noWaitCap bool) int {
	return runorchestration.WaitSeconds(value, noWaitCap)
}

// DefaultTimeoutFor mirrors dispatch.default_timeout_for: with a card, a fixed
// (non-custom) fixed-role employee takes FIXED_TIMEOUTS, everyone else takes
// KIND_TIMEOUTS[kind] (default "work"); without a card a fixed role takes
// FIXED_TIMEOUTS, any other role 180s and a bare dispatch 300s.
// role "" stands for Python None.
func DefaultTimeoutFor(card map[string]any, role string) int {
	if card != nil {
		roleValue := stringOf(card["role"])
		if !customFlag(card) {
			if timeout, ok := FixedTimeouts[roleValue]; ok {
				return timeout
			}
		}
		if kind, ok := KindTimeouts[stringOf(card["kind"])]; ok {
			return kind
		}
		return KindTimeouts["work"]
	}
	if timeout, ok := FixedTimeouts[role]; ok {
		return timeout
	}
	if role != "" {
		return TempRoleTimeout
	}
	return TempBareTimeout
}

// customFlag mirrors `card.get("custom", True)`: the key defaults to TRUE only
// when absent; a present JSON false/0 is falsy. (The roster column is an int;
// an explicit None would read as absent here — documented.)
func customFlag(card map[string]any) bool {
	value, present := card["custom"]
	if !present {
		return true
	}
	return truthy(value)
}

// ResolveTimeout mirrors dispatch.resolve_timeout: a positive written value
// wins, otherwise the default timeout for the card/role.
func ResolveTimeout(card map[string]any, written any, role string) int {
	if explicit := NormalizeTimeout(written); explicit > 0 {
		return explicit
	}
	return DefaultTimeoutFor(card, role)
}

// LoopTestTimeout mirrors dispatch.loop_test_timeout: the task value wins;
// otherwise max(config clamped into 1..600 with a 300 default,
// min(supervisor,600) or 0 when the supervisor wrote nothing).
func LoopTestTimeout(taskValue, configValue, supervisorTimeout any) int {
	if written := NormalizeTimeout(taskValue); written > 0 {
		return written
	}
	config := NormalizeTimeout(configValue)
	if config < LoopTestConfigMin || config > LoopTestConfigMax {
		config = LoopTestConfigDefault
	}
	supervisor := NormalizeTimeout(supervisorTimeout)
	floor := 0
	if supervisor > 0 {
		floor = supervisor
		if floor > LoopTestConfigMax {
			floor = LoopTestConfigMax
		}
	}
	if floor > config {
		return floor
	}
	return config
}

// ReviewTimeout mirrors dispatch.review_timeout:
// max(supervisor timeout, reviewer default, code 300 / research 420).
func ReviewTimeout(supervisorTimeout, reviewerDefault any, research bool) int {
	floor := ReviewFloorCode
	if research {
		floor = ReviewFloorResearch
	}
	out := NormalizeTimeout(supervisorTimeout)
	if value := NormalizeTimeout(reviewerDefault); value > out {
		out = value
	}
	if floor > out {
		out = floor
	}
	return out
}

// ShouldSwitchToBackground mirrors dispatch.should_switch_to_background: the
// foreground wait yields when the master writes OR ~9 minutes elapse.
func ShouldSwitchToBackground(elapsedSeconds float64, userMessageArrived bool) bool {
	return userMessageArrived || elapsedSeconds >= ForegroundSwitchSeconds
}

// DispatchQuota mirrors dispatch.DispatchQuota (spec §5.4 B9): the batch cap is
// checked before the turn counter and exceeding either dispatches NOTHING. The
// owner's threading.Lock is the caller's concern here (pure value; callers
// serialise access).
type DispatchQuota struct {
	BatchLimit int
	TurnLimit  int
	turnCount  int
}

// NewDispatchQuota mirrors DispatchQuota.__init__ (limits must be positive;
// the ValueError is a plain error like the owner's).
func NewDispatchQuota(batchLimit, turnLimit int) (*DispatchQuota, error) {
	if batchLimit < 1 || turnLimit < 1 {
		return nil, fmt.Errorf("limits must be positive")
	}
	return &DispatchQuota{BatchLimit: batchLimit, TurnLimit: turnLimit}, nil
}

// BeginTurn mirrors begin_turn: a new user turn resets the per-turn count.
func (q *DispatchQuota) BeginTurn() { q.turnCount = 0 }

// TurnCount mirrors the turn_count property.
func (q *DispatchQuota) TurnCount() int { return q.turnCount }

// CheckBatch mirrors check_batch: BATCH_LIMIT with the verbatim spec text.
func (q *DispatchQuota) CheckBatch(count int) error {
	if count > q.BatchLimit {
		return newError("BATCH_LIMIT",
			fmt.Sprintf("错误: 一批最多 %d 件，一件都没派。分两批派，或者把相近的几件合成一件。", q.BatchLimit))
	}
	return nil
}

// Consume mirrors consume: over the turn cap refuses WITHOUT incrementing.
func (q *DispatchQuota) Consume(count int) error {
	if q.turnCount+count > q.TurnLimit {
		return newError("TURN_LIMIT",
			fmt.Sprintf("错误: 这一轮已经派了 %d 件，再派 %d 件超过一轮上限 %d 件，一件都没派。",
				q.turnCount, count, q.TurnLimit))
	}
	q.turnCount += count
	return nil
}

// MaskWho mirrors dispatch.mask_who (spec §5.4 B16): strip, then at most `limit`
// CODE POINTS with an ellipsis replacing the last one. Python's
// cleaned[:limit-1] negative-index behaviour is preserved for limit <= 0.
func MaskWho(text string, limit int) string {
	cleaned := pythonStrip(text)
	if utf8.RuneCountInString(cleaned) <= limit {
		return cleaned
	}
	return pySliceRunes(cleaned, limit-1) + "…"
}

// pySliceRunes mirrors s[:stop] on code points, negative stop included.
func pySliceRunes(s string, stop int) string {
	runes := []rune(s)
	if stop < 0 {
		stop += len(runes)
		if stop < 0 {
			stop = 0
		}
	}
	if stop > len(runes) {
		stop = len(runes)
	}
	return string(runes[:stop])
}

// TeamSnapshot mirrors dispatch.team_snapshot (spec §5.4 B16): only child runs
// count, waiting (for reviewer) is NOT busy, names are resolved from the cards
// at snapshot time with the dispatch-recorded name as the fallback for
// deleted/temporary helpers, and duplicate names collapse in first-seen order.
func TeamSnapshot(cards, runs []map[string]any, recordedNames map[string]string) map[string]any {
	byID := map[string]map[string]any{}
	for _, card := range cards {
		byID[stringOf(card["employee_id"])] = card
	}
	busyStates := map[string]bool{"queued": true, "running": true}
	recorded := recordedNames
	if recorded == nil {
		recorded = map[string]string{}
	}
	entries := []map[string]any{}
	busy := 0
	seen := map[string]bool{}
	var names []string
	for _, run := range runs {
		if run["parent_run_id"] == nil {
			continue // only child runs appear in the team line
		}
		employeeID := stringOf(run["employee_id"])
		if employeeID == "" {
			continue
		}
		card, ok := byID[employeeID]
		name := ""
		if ok {
			name = stringOf(card["name"])
		} else if recordedName, found := recorded[employeeID]; found {
			name = recordedName
		} else {
			name = employeeID
		}
		state := stringOf(run["state"])
		if busyStates[state] {
			busy++
		}
		entries = append(entries, map[string]any{
			"employee_id": employeeID, "name": name, "state": state, "run_id": run["run_id"],
		})
		if !seen[name] {
			seen[name] = true
			names = append(names, name)
		}
	}
	teamLine := "团队：（空）"
	if len(names) > 0 {
		teamLine = "团队：" + joinNames(names)
	}
	return map[string]any{"team_line": teamLine, "busy": busy, "cards": entries}
}

func joinNames(names []string) string {
	out := ""
	for i, name := range names {
		if i > 0 {
			out += "、"
		}
		out += name
	}
	return out
}

// DispatchResolution mirrors dispatch.DispatchResolution.
type DispatchResolution struct {
	Target          map[string]any
	Temporary       map[string]any
	Candidates      []map[string]any
	RejectionReason *string
	TimeoutSeconds  int
}

// Resolved mirrors the `resolved` property: a target OR a temporary helper.
func (r DispatchResolution) Resolved() bool { return r.Target != nil || r.Temporary != nil }

// ResolveOptions are dispatch.resolve_dispatch_target's keyword arguments.
// Employee/Role/RolePrompt nil stand for Python None; role "" is also treated as
// absent (Python `elif role:` is falsy for "").
type ResolveOptions struct {
	Employee        *string
	Role            *string
	RolePrompt      *string
	DefaultModelRef string
	// ModelConfigured overrides the default "her own ref else the default model
	// is configured" check (the owner's injectable model_configured callable).
	ModelConfigured func(map[string]any) bool
}

// ResolveDispatchTarget mirrors dispatch.resolve_dispatch_target (spec §5.4
// R2/B3): one resolver for single dispatch, batch dispatch and foreground
// waits. Active employees are status=active with no removed_at; an employee id
// match wins over a casefolded name match and only a UNIQUE match resolves. A
// fixed role must be a unique non-custom employee; any other role becomes a
// temporary helper. Reviewer targets whose effective model is not configured are
// refused with a reason (target nil, the target kept as a candidate).
func ResolveDispatchTarget(roster []map[string]any, opts ResolveOptions) DispatchResolution {
	active := make([]map[string]any, 0, len(roster))
	for _, card := range roster {
		status := "active"
		if value, ok := card["status"]; ok {
			status = stringOf(value)
		}
		if status == "active" && card["removed_at"] == nil {
			active = append(active, card)
		}
	}
	role := ""
	if opts.Role != nil {
		role = *opts.Role
	}
	configured := opts.ModelConfigured
	if configured == nil {
		defaultModelRef := opts.DefaultModelRef
		configured = func(card map[string]any) bool {
			return pythonStrip(stringOf(card["model_ref"])) != "" || pythonStrip(defaultModelRef) != ""
		}
	}
	var target map[string]any
	candidates := []map[string]any{}
	var reason *string

	employee := ""
	employeeGiven := false
	if opts.Employee != nil {
		employee = *opts.Employee
		employeeGiven = employee != ""
	}
	switch {
	case employeeGiven:
		byID := []map[string]any{}
		for _, card := range active {
			if stringOf(card["employee_id"]) == employee {
				byID = append(byID, card)
			}
		}
		matches := byID
		if len(matches) == 0 {
			folded := CaseFold(employee)
			for _, card := range active {
				if CaseFold(stringOf(card["name"])) == folded {
					matches = append(matches, card)
				}
			}
		}
		switch len(matches) {
		case 1:
			target = matches[0]
		case 0:
			text := fmt.Sprintf("找不到员工「%s」。", employee)
			reason = &text
		default:
			candidates = matches
			text := fmt.Sprintf("「%s」对不上唯一一个人，请写编号。", employee)
			reason = &text
		}
	case isFixedRole(role):
		for _, card := range active {
			if stringOf(card["role"]) == role && !customFlag(card) {
				candidates = append(candidates, card)
			}
		}
		switch len(candidates) {
		case 1:
			target = candidates[0]
			candidates = []map[string]any{}
		case 0:
			candidates = []map[string]any{}
			text := fmt.Sprintf("角色「%s」的固定员工不在名单里。", role)
			reason = &text
		default:
			text := fmt.Sprintf("角色「%s」对不上唯一一个人。", role)
			reason = &text
		}
	case role != "":
		persona := role
		if opts.RolePrompt != nil && *opts.RolePrompt != "" {
			persona = *opts.RolePrompt
		}
		temporary := map[string]any{
			"role": role, "kind": "work", "persona": persona,
			"timeout_seconds": TempRoleTimeout, "temporary": true,
		}
		return DispatchResolution{Temporary: temporary, TimeoutSeconds: TempRoleTimeout}
	default:
		temporary := map[string]any{
			"role": nil, "kind": "work", "persona": "执行员",
			"timeout_seconds": TempBareTimeout, "temporary": true,
		}
		return DispatchResolution{Temporary: temporary, TimeoutSeconds: TempBareTimeout}
	}

	if target != nil && (stringOf(target["role"]) == "reviewer" || stringOf(target["kind"]) == "review") {
		if !configured(target) {
			effective := pythonStrip(stringOf(target["model_ref"]))
			if effective == "" {
				effective = pythonStrip(opts.DefaultModelRef)
			}
			if effective == "" {
				effective = "默认模型"
			}
			text := fmt.Sprintf("%s的模型没配好（%s）。没有换成别的模型，这件活没派。",
				stringOf(target["name"]), effective)
			return DispatchResolution{
				Target: nil, Candidates: []map[string]any{target}, RejectionReason: &text,
				TimeoutSeconds: ResolveTimeout(target, nil, role),
			}
		}
	}
	return DispatchResolution{
		Target: target, Candidates: candidates, RejectionReason: reason,
		TimeoutSeconds: ResolveTimeout(target, nil, role),
	}
}

// isFixedRole mirrors `role in FIXED_ROLES`; the vocabulary is
// employeelogic.FixedRoles (models.py), never a second copy.
func isFixedRole(role string) bool {
	for _, fixed := range employeelogic.FixedRoles {
		if fixed == role {
			return true
		}
	}
	return false
}
