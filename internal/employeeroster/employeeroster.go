// Package employeeroster is the Go port of the employees ROSTER pure logic in
// services/employees/repository.py and services/employees/cards.py that
// internal/employeelogic, internal/employeechat and internal/employeeloop do not
// already cover.
//
// Ported here (the roster read/projection + removal helper half):
//   - _employee_dict: employee_cards row -> card DTO (skills_json/mcp_json
//     decode, commands_enabled/check_enabled/custom INTEGER -> bool) plus its
//     ordered JSON shape. Python pops skills_json/mcp_json and re-inserts them as
//     skills/mcp, so those two keys move to the END of the dict (pinned); the
//     DTO is also the shape of every get/set/remove response body.
//   - get_employee / list_employees: not-found + removed_at guards (delegated to
//     employeelogic.GetEmployee) and ORDER BY employee_id (SQLite BINARY =
//     byte order = Go string order) with the include_removed filter.
//   - set_employee_status / update_card_fields / remove_employee decisions: the
//     owner's status ValueError, the custom-only removal rule (delegated to
//     employeelogic.RemoveEmployeeDecision), the normalize_card_patch call site
//     (delegated to employeelogic.NormalizeCardPatch) and the "removed_at IS NULL"
//     conditional-update guard whose message is the BARE employee_id — unlike
//     get_employee's "unknown employee_id: …" (both pinned).
//   - the card-API remove response envelope {ok, employee_id, removed_folder}.
//   - health(): {ok, schema_version, employees (removed excluded), runs,
//     replay_window_seconds, replay_capacity}.
//   - seed_fixed_roster: the five fixed employees in cards.FIXED_EMPLOYEES order,
//     created only when the id does not exist even as a removed card.
//   - cards.py helpers not yet ported: master_name, assemble_skills,
//     _KEY_FIELD_PATTERN + _strip_key_fields/_assert_no_key_fields, write_profile's
//     pure cleanup projection (assert-then-clean, model trimmed to
//     provider/model/base_url), removed_folder_name, restore_employee_folder's id
//     derivation, resolve_subagent_model and compose_helper_prompt.
//
// Deliberately NOT re-ported: employee card validation (EmployeeCard.__post_init__
// / ValidateCard), the card-patch normalizer and MCP-name rules
// (normalize_card_patch / normalize_mcp_names / validate_dispatch_mcp /
// require_commands_permission / effective_parallel) and master_name's body all
// stay in internal/employeelogic; chat routing, dispatch targets and timeouts in
// internal/employeechat; plan/report/finalize gates in internal/employeeloop. They
// are imported and reused: Error is an alias of employeelogic.Error (same code +
// HTTPStatus mapping), Card.Guard turns the roster DTO into employeelogic.Card,
// and NormalizeCardPatch/GetEmployee/RemoveEmployeeDecision/ValidateEmployeeStatus/
// MasterName do the actual work. The ordered DTO encoder (runevents.Obj +
// EncodeJSON, CPython float repr, ensure_ascii=False) is shared with
// internal/runevents; SQLite DDL/queries, transactions, uuid generation, the wall
// clock and profile file IO stay with the caller (clocks are injected float64
// epoch seconds).
//
// Known divergences (documented, not silently "fixed"):
//   - master_name delegates to employeelogic.MasterName, which trims with Go's
//     unicode whitespace; CPython str.strip() ALSO strips U+001C..U+001F, so
//     "\x1c主人\x1e" becomes "主人" in Python but keeps the separator controls
//     here (pinned as a divergence; NBSP and U+3000 agree).
//   - _KEY_FIELD_PATTERN is a CPython re.IGNORECASE regex; Go regexp (?i) uses the
//     same simple case folding for the pinned cases (ſ→s, ABC→abc, Kelvin sign),
//     so the two agree on the probe matrix. Exotic full-case-folding differences
//     (e.g. ß vs SS) are out of scope for both.
//   - skills_json/mcp_json are decoded into []string. Python json.loads accepts
//     any JSON (then the DTO carries it verbatim); the typed port rejects a
//     non-array column (documented; the owner never writes one).
//   - write_profile's file bytes (indent=2, ensure_ascii=False, trailing newline-
//     free) are caller IO; CleanedProfile pins the ordered dict that gets written.
//   - resolve_subagent_model's model=dict(profile["model"]) raises a raw Python
//     ValueError for a non-mapping; the port returns a plain error (no Go
//     counterpart to "dictionary update sequence element #0 has length 1").
//   - The dict-vs-Go-map ordering caveat: CleanedProfile/Card/CardObj take/return
//     ordered Obj values, because Python dict order is observable in the JSON
//     response bodies. Callers holding a Go map can use runevents.ObjFromMap
//     (sorted keys), which is a documented approximation of insertion order.
package employeeroster

import (
	"encoding/json"
	"fmt"
	"math"
	"regexp"
	"sort"
	"strings"
	"time"
	"unicode/utf8"

	"atlas/internal/employeelogic"
	"atlas/internal/runevents"
)

// Error is the employees error envelope (models.EmployeeError; router._http_error
// mapping included) — single-sourced in employeelogic.
type Error = employeelogic.Error

func newError(code, message string) *Error { return &Error{Code: code, Message: message} }

// Constants mirrored from cards.py (SKILL_CHAR_LIMIT / SKILLS_TOTAL_LIMIT /
// SKILL_TRUNCATION_MARKER / HANDBACK_FORMAT / SYSTEM_BLOCKED_REPLY).
const (
	SkillCharLimit        = 4000
	SkillsTotalLimit      = 8000
	SkillTruncationMarker = "（后面省略）"
	SystemBlockedReply    = "这是系统卡着的，做不了。"
	HandbackFormat        = "交回格式＝结论（过/不过）+发现（位置/问题/证据/多严重）+改了什么/怎么验/哪些没验/哪些做法不能用" +
		"+经验（一两句，没有写「无」）；project 干活型经验前多一栏「要记进项目日志的」。"
	ProjectLogLine = "project 干活型：经验前多一栏「要记进项目日志的」。"
)

// FixedEmployee is one entry of cards.FIXED_EMPLOYEES (spec §5.4 B3: custom=False,
// cannot be removed).
type FixedEmployee struct {
	EmployeeID string
	Name       string
	Role       string
	Kind       string
}

// FixedEmployees mirrors cards.FIXED_EMPLOYEES in seeding order.
var FixedEmployees = []FixedEmployee{
	{EmployeeID: "scout", Name: "小探", Role: "scout", Kind: "view"},
	{EmployeeID: "analyst", Name: "分析师", Role: "analyst", Kind: "view"},
	{EmployeeID: "worker", Name: "阿工", Role: "worker", Kind: "work"},
	{EmployeeID: "reviewer", Name: "核对员", Role: "reviewer", Kind: "review"},
	{EmployeeID: "monitor", Name: "监视员", Role: "monitor", Kind: "view"},
}

// ---- row -> card DTO ----

// CardRow mirrors one employee_cards row (SQLite column order, INTEGER booleans).
type CardRow struct {
	EmployeeID        string
	Name              string
	Role              string
	SkillsJSON        string
	ModelRef          string
	Status            string
	CurrentRunID      *string
	ExperienceSummary string
	CreatedAt         float64
	UpdatedAt         float64
	Kind              string
	Avatar            *string
	Parallel          *int64
	CommandsEnabled   int64
	CheckEnabled      int64
	Custom            int64
	RemovedAt         *float64
	MCPJSON           string
}

// Card is the _employee_dict projection.
type Card struct {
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
	RemovedAt         *float64
	MCP               []string
}

// Guard projects the narrow roster view internal/employeelogic's guards consume
// (single source of truth for not-found/removed/custom-only decisions).
func (c Card) Guard() *employeelogic.Card {
	return &employeelogic.Card{
		EmployeeID: c.EmployeeID, Status: c.Status, Custom: c.Custom,
		RemovedAt: c.RemovedAt, ModelRef: c.ModelRef, Kind: c.Kind,
		CommandsEnabled: c.CommandsEnabled, MCP: c.MCP,
	}
}

// ProjectCard mirrors repository._employee_dict: nil row -> nil; skills_json and
// mcp_json decode into arrays (Python carries whatever json.loads returned);
// commands_enabled/check_enabled/custom INTEGER -> bool.
func ProjectCard(row *CardRow) (*Card, error) {
	if row == nil {
		return nil, nil
	}
	skills, err := decodeStringArray(row.SkillsJSON, "skills_json")
	if err != nil {
		return nil, err
	}
	mcp, err := decodeStringArray(row.MCPJSON, "mcp_json")
	if err != nil {
		return nil, err
	}
	return &Card{
		EmployeeID: row.EmployeeID, Name: row.Name, Role: row.Role, Skills: skills,
		ModelRef: row.ModelRef, Status: row.Status, CurrentRunID: row.CurrentRunID,
		ExperienceSummary: row.ExperienceSummary, CreatedAt: row.CreatedAt,
		UpdatedAt: row.UpdatedAt, Kind: row.Kind, Avatar: row.Avatar,
		Parallel: row.Parallel, CommandsEnabled: row.CommandsEnabled != 0,
		CheckEnabled: row.CheckEnabled != 0, Custom: row.Custom != 0,
		RemovedAt: row.RemovedAt, MCP: mcp,
	}, nil
}

func decodeStringArray(text, column string) ([]string, error) {
	trimmed := strings.TrimSpace(text)
	if trimmed == "" || trimmed == "null" {
		return []string{}, nil
	}
	var items []any
	if err := json.Unmarshal([]byte(trimmed), &items); err != nil {
		return nil, fmt.Errorf("employee_cards.%s is not a JSON array: %w", column, err)
	}
	out := make([]string, 0, len(items))
	for _, item := range items {
		value, ok := item.(string)
		if !ok {
			return nil, fmt.Errorf("employee_cards.%s must be a JSON array of strings", column)
		}
		out = append(out, value)
	}
	return out, nil
}

// CardObj mirrors the _employee_dict dict order: the row columns (skills_json and
// mcp_json popped) followed by the re-inserted skills and mcp — i.e.
// employee_id, name, role, model_ref, status, current_run_id,
// experience_summary, created_at, updated_at, kind, avatar, parallel,
// commands_enabled, check_enabled, custom, removed_at, skills, mcp.
func CardObj(card Card) runevents.Obj {
	return runevents.Obj{
		{Key: "employee_id", Value: card.EmployeeID},
		{Key: "name", Value: card.Name},
		{Key: "role", Value: card.Role},
		{Key: "model_ref", Value: card.ModelRef},
		{Key: "status", Value: card.Status},
		{Key: "current_run_id", Value: nilIfStr(card.CurrentRunID)},
		{Key: "experience_summary", Value: card.ExperienceSummary},
		{Key: "created_at", Value: card.CreatedAt},
		{Key: "updated_at", Value: card.UpdatedAt},
		{Key: "kind", Value: card.Kind},
		{Key: "avatar", Value: nilIfStr(card.Avatar)},
		{Key: "parallel", Value: nilIfInt(card.Parallel)},
		{Key: "commands_enabled", Value: card.CommandsEnabled},
		{Key: "check_enabled", Value: card.CheckEnabled},
		{Key: "custom", Value: card.Custom},
		{Key: "removed_at", Value: nilIfFloat(card.RemovedAt)},
		{Key: "skills", Value: strSlice(card.Skills)},
		{Key: "mcp", Value: strSlice(card.MCP)},
	}
}

// CardJSON is the response serialization of the card DTO (Starlette:
// ensure_ascii=False, separators=(",",":")).
func CardJSON(card Card) (string, error) {
	return runevents.EncodeJSON(CardObj(card))
}

func nilIfStr(p *string) any {
	if p == nil {
		return nil
	}
	return *p
}

func nilIfInt(p *int64) any {
	if p == nil {
		return nil
	}
	return *p
}

func nilIfFloat(p *float64) any {
	if p == nil {
		return nil
	}
	return *p
}

func strSlice(items []string) []string {
	if items == nil {
		return []string{}
	}
	return items
}

// ---- roster reads ----

// GetCard mirrors get_employee: nil row -> EMPLOYEE_NOT_FOUND
// "unknown employee_id: {id}"; a soft-removed card is the same error unless
// include_removed (spec §5.4 R5: a removed employee never reappears at its old
// place). The guards themselves live in employeelogic.GetEmployee.
func GetCard(row *CardRow, employeeID string, includeRemoved bool) (*Card, error) {
	card, err := ProjectCard(row)
	if err != nil {
		return nil, err
	}
	var guard *employeelogic.Card
	if card != nil {
		guard = card.Guard()
	}
	if err := employeelogic.GetEmployee(guard, employeeID, includeRemoved); err != nil {
		return nil, err
	}
	return card, nil
}

// ListRoster mirrors list_employees: ORDER BY employee_id (SQLite BINARY
// collation = UTF-8 byte order = Go string order), WHERE removed_at IS NULL
// unless include_removed, then get_employee per id (so a removed row re-raises
// when include_removed is false — unreachable through this filter, mirrored).
func ListRoster(rows []CardRow, includeRemoved bool) ([]Card, error) {
	ordered := make([]CardRow, len(rows))
	copy(ordered, rows)
	sort.SliceStable(ordered, func(i, j int) bool { return ordered[i].EmployeeID < ordered[j].EmployeeID })
	out := make([]Card, 0, len(ordered))
	for i := range ordered {
		if !includeRemoved && ordered[i].RemovedAt != nil {
			continue
		}
		card, err := GetCard(&ordered[i], ordered[i].EmployeeID, includeRemoved)
		if err != nil {
			return nil, err
		}
		out = append(out, *card)
	}
	return out, nil
}

// ---- status / update / remove decisions ----

// SetStatusDecision mirrors set_employee_status: the status ValueError first
// ("invalid employee status", 422 INVALID_REQUEST via the router), then the
// `WHERE employee_id=? AND removed_at IS NULL` rowcount guard whose
// EmployeeError message is the BARE employee_id.
func SetStatusDecision(card *Card, employeeID, status string) error {
	if err := employeelogic.ValidateEmployeeStatus(status); err != nil {
		return err
	}
	if card == nil || card.RemovedAt != nil {
		return newError("EMPLOYEE_NOT_FOUND", employeeID)
	}
	return nil
}

// UpdateFieldsDecision mirrors update_card_fields: get_employee first (the caller
// runs GetCard, whose NOT_FOUND message is the prefixed "unknown employee_id: …"),
// then normalize_card_patch — an empty patch returns the current card untouched
// without writing — then the `UPDATE … WHERE employee_id=? AND removed_at IS NULL`
// guard, whose race-only rowcount error carries the BARE employee_id (the pure
// port cannot observe that race; it stays with the caller). The returned
// assignments keep the normalizer's order.
func UpdateFieldsDecision(card *Card, employeeID string, patch map[string]any) ([]employeelogic.Assignment, bool, error) {
	if card == nil || card.RemovedAt != nil {
		// get_employee runs before normalize_card_patch in the owner.
		return nil, false, newError("EMPLOYEE_NOT_FOUND", "unknown employee_id: "+employeeID)
	}
	assignments, err := employeelogic.NormalizeCardPatch(card.Kind, patch)
	if err != nil {
		return nil, false, err
	}
	if len(assignments) == 0 {
		return nil, false, nil
	}
	return assignments, true, nil
}

// RemoveDecision mirrors remove_employee after get_employee (the caller runs
// GetCard first): the custom-only rule (EMPLOYEE_NOT_REMOVABLE, delegated), then
// the `UPDATE … WHERE employee_id=? AND removed_at IS NULL` rowcount guard whose
// message is the bare employee_id (a concurrent removal race).
func RemoveDecision(card *Card, employeeID string) error {
	if card == nil {
		return newError("EMPLOYEE_NOT_FOUND", "unknown employee_id: "+employeeID)
	}
	if err := employeelogic.RemoveEmployeeDecision(card.Guard()); err != nil {
		return err
	}
	if card.RemovedAt != nil {
		return newError("EMPLOYEE_NOT_FOUND", employeeID)
	}
	return nil
}

// RemoveResponse mirrors router.remove_card's response envelope: the route
// discards the removed card and answers {ok, employee_id, removed_folder}
// (removed_folder is nil when no workspace root is configured).
func RemoveResponse(employeeID string, removedFolder *string) runevents.Obj {
	return runevents.Obj{
		{Key: "ok", Value: true},
		{Key: "employee_id", Value: employeeID},
		{Key: "removed_folder", Value: nilIfStr(removedFolder)},
	}
}

// ---- health / seeding ----

// StateCount is one GROUP BY state pair of repository.health().
type StateCount struct {
	State string
	Count int64
}

// Health mirrors repository.health(): {ok, schema_version, employees (COUNT(*)
// WHERE removed_at IS NULL), runs (the GROUP BY pairs in caller row order),
// replay_window_seconds, replay_capacity}. The three trailing constants are
// re-used from employeelogic (same values: 2 / 3600 / 10000).
func Health(employeeCount int64, runStateCounts []StateCount) runevents.Obj {
	runs := runevents.Obj{}
	for _, pair := range runStateCounts {
		runs = append(runs, runevents.Field{Key: pair.State, Value: pair.Count})
	}
	return runevents.Obj{
		{Key: "ok", Value: true},
		{Key: "schema_version", Value: employeelogic.SchemaVersion},
		{Key: "employees", Value: employeeCount},
		{Key: "runs", Value: runs},
		{Key: "replay_window_seconds", Value: employeelogic.ReplayWindowSeconds},
		{Key: "replay_capacity", Value: employeelogic.ReplayCapacity},
	}
}

// SeedPlan mirrors seed_fixed_roster's per-definition decision: probe
// get_employee(include_removed=True) and create only when the id is absent — a
// soft-removed fixed employee is NOT recreated. Definitions stay in
// cards.FIXED_EMPLOYEES order.
func SeedPlan(existing map[string]bool) []FixedEmployee {
	out := []FixedEmployee{}
	for _, definition := range FixedEmployees {
		if existing[definition.EmployeeID] {
			continue
		}
		out = append(out, definition)
	}
	return out
}

// ---- cards.py pure helpers ----

// MasterName mirrors cards.master_name (spec §5.4 R29): trimmed configured name,
// fallback 「用户」. Delegates to employeelogic.MasterName (single copy of the
// owner body); "" stands for Python None. Known divergence: CPython str.strip()
// also strips U+001C..U+001F (see the package doc).
func MasterName(configured string) string { return employeelogic.MasterName(configured) }

// AssembleSkills mirrors cards.assemble_skills (spec §5.4 R25): each body is cut
// to SKILL_CHAR_LIMIT characters and gets the 「（后面省略）」 marker, the total is
// capped at SKILLS_TOTAL_LIMIT with the same marker, and bodies are joined with a
// blank line. Lengths are Python code points (rune counts), not bytes.
func AssembleSkills(bodies []string) string {
	parts := []string{}
	total := 0
	markerLen := utf8.RuneCountInString(SkillTruncationMarker)
	for _, body := range bodies {
		text := body
		if utf8.RuneCountInString(body) > SkillCharLimit {
			text = runePrefix(body, SkillCharLimit-markerLen) + SkillTruncationMarker
		}
		if total+utf8.RuneCountInString(text) > SkillsTotalLimit {
			room := SkillsTotalLimit - total
			if room <= markerLen {
				parts = append(parts, SkillTruncationMarker)
				break
			}
			text = runePrefix(text, room-markerLen) + SkillTruncationMarker
			parts = append(parts, text)
			break
		}
		parts = append(parts, text)
		total += utf8.RuneCountInString(text)
	}
	return strings.Join(parts, "\n\n")
}

// runePrefix mirrors Python str[:n] (code-point slicing).
func runePrefix(s string, n int) string {
	if n <= 0 {
		return ""
	}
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

// keyFieldPattern mirrors cards._KEY_FIELD_PATTERN (case-insensitive substring
// match on the key's str()).
var keyFieldPattern = regexp.MustCompile(`(?i)(api[_-]?key|secret|token|password|credential|authorization)`)

// IsKeyFieldKey reports whether a field name matches _KEY_FIELD_PATTERN.
func IsKeyFieldKey(key string) bool { return keyFieldPattern.MatchString(key) }

// StripKeyFields mirrors cards._strip_key_fields: drop matching keys from every
// object at any depth. Maps and runevents.Obj are cleaned (Obj keeps its order),
// []any is cleaned element-wise, everything else (scalars) passes through.
func StripKeyFields(value any) any {
	switch typed := value.(type) {
	case map[string]any:
		out := make(map[string]any, len(typed))
		for key, item := range typed {
			if keyFieldPattern.MatchString(key) {
				continue
			}
			out[key] = StripKeyFields(item)
		}
		return out
	case runevents.Obj:
		out := make(runevents.Obj, 0, len(typed))
		for _, field := range typed {
			if keyFieldPattern.MatchString(field.Key) {
				continue
			}
			out = append(out, runevents.Field{Key: field.Key, Value: StripKeyFields(field.Value)})
		}
		return out
	case []any:
		out := make([]any, len(typed))
		for i, item := range typed {
			out[i] = StripKeyFields(item)
		}
		return out
	default:
		return value
	}
}

// AssertNoKeyFields mirrors cards._assert_no_key_fields: raise
// PROFILE_KEY_FORBIDDEN "profile must not store keys ({where}.{key})" (or
// "{where}[{index}]" inside lists) for any key matching the pattern at any depth.
// A Go map has no insertion order, so sibling keys are visited in sorted order
// (Python follows dict order): the message names the first offender under that
// order, which is stable and pinned for the single-offender probe matrix.
func AssertNoKeyFields(value any, where string) error {
	return assertNoKeyFields(value, where)
}

func assertNoKeyFields(value any, where string) error {
	switch typed := value.(type) {
	case map[string]any:
		keys := make([]string, 0, len(typed))
		for key := range typed {
			keys = append(keys, key)
		}
		sort.Strings(keys)
		for _, key := range keys {
			if keyFieldPattern.MatchString(key) {
				return newError("PROFILE_KEY_FORBIDDEN", fmt.Sprintf("profile must not store keys (%s.%s)", where, key))
			}
			if err := assertNoKeyFields(typed[key], where+"."+key); err != nil {
				return err
			}
		}
		return nil
	case runevents.Obj:
		for _, field := range typed {
			if keyFieldPattern.MatchString(field.Key) {
				return newError("PROFILE_KEY_FORBIDDEN", fmt.Sprintf("profile must not store keys (%s.%s)", where, field.Key))
			}
			if err := assertNoKeyFields(field.Value, where+"."+field.Key); err != nil {
				return err
			}
		}
		return nil
	case []any:
		for index, item := range typed {
			if err := assertNoKeyFields(item, fmt.Sprintf("%s[%d]", where, index)); err != nil {
				return err
			}
		}
		return nil
	default:
		return nil
	}
}

// CleanedProfile mirrors write_profile's pure projection: assert no key-like
// fields anywhere (PROFILE_KEY_FORBIDDEN, never a silent strip), require
// profile.model to be an object (VALIDATION_FAILED "profile.model must be an
// object"), strip key-like fields from the rest, and replace model with a copy
// restricted to provider/model/base_url taken in that fixed order. Python's
// `cleaned["model"] = cleaned_model` keeps the key's position when it already
// existed and appends it when it did not (both pinned).
func CleanedProfile(profile runevents.Obj) (runevents.Obj, error) {
	if err := AssertNoKeyFields(profile, "profile"); err != nil {
		return nil, err
	}
	cleaned := StripKeyFields(profile).(runevents.Obj)
	rawModel, hasModel := cleaned.Get("model")
	model := runevents.Obj{}
	if hasModel && rawModel != nil {
		switch typed := rawModel.(type) {
		case runevents.Obj:
			for _, key := range []string{"provider", "model", "base_url"} {
				if value, ok := typed.Get(key); ok {
					model = append(model, runevents.Field{Key: key, Value: value})
				}
			}
		case map[string]any:
			for _, key := range []string{"provider", "model", "base_url"} {
				if value, ok := typed[key]; ok {
					model = append(model, runevents.Field{Key: key, Value: value})
				}
			}
		default:
			return nil, newError("VALIDATION_FAILED", "profile.model must be an object")
		}
	}
	if hasModel {
		cleaned = cleaned.Set("model", model)
	} else {
		cleaned = append(cleaned, runevents.Field{Key: "model", Value: model})
	}
	return cleaned, nil
}

// RemovedFolderName mirrors cards.removed_folder_name: "‹id›-‹UTC stamp›" with
// time.strftime("%Y%m%d-%H%M%S", time.gmtime(now)). time.gmtime truncates the
// fraction toward negative infinity (now=-0.5 → 1969-12-31 23:59:59, pinned).
func RemovedFolderName(employeeID string, now float64) string {
	seconds := int64(math.Floor(now))
	return employeeID + "-" + time.Unix(seconds, 0).UTC().Format("20060102-150405")
}

// RestoreTargetID mirrors restore_employee_folder's id derivation:
// `removed_name.rsplit("-", 2)[0] if removed_name.count("-") >= 2 else
// removed_name.split("-")[0]` — the two branches differ for names with exactly
// one dash ("emp_x-20260102" → "emp_x") and for 4+ parts ("a-b-c-d" → "a-b").
func RestoreTargetID(removedName string) string {
	if strings.Count(removedName, "-") >= 2 {
		parts := strings.Split(removedName, "-")
		return strings.Join(parts[:len(parts)-2], "-")
	}
	return strings.SplitN(removedName, "-", 2)[0]
}

// ResolveSubagentModel mirrors cards.resolve_subagent_model (spec §5.4 R3/B17):
// profile.model wins unless its model name is empty, then default_model; the key
// is fetched fresh on EVERY call through resolver and the returned ordered config
// is {provider, model, base_url, api_key} (provider/model str()-coerced, base_url
// "" when absent). The resolver seam keeps keys out of persisted profiles.
func ResolveSubagentModel(profile map[string]any, resolver func(provider, name string) string,
	defaultModel map[string]any) (runevents.Obj, error) {
	model := map[string]any{}
	if raw, ok := profile["model"]; ok && raw != nil {
		object, isObject := raw.(map[string]any)
		if !isObject {
			return nil, fmt.Errorf("profile.model must be an object to build a runtime config")
		}
		for key, value := range object {
			model[key] = value
		}
	}
	if !truthy(model["model"]) && defaultModel != nil {
		model = map[string]any{}
		for key, value := range defaultModel {
			model[key] = value
		}
	}
	provider := pyStr(model["provider"])
	name := pyStr(model["model"])
	if name == "" {
		return nil, newError("MODEL_NOT_CONFIGURED", "的模型没配好（没有可用的默认模型）")
	}
	key := resolver(provider, name)
	return runevents.Obj{
		{Key: "provider", Value: provider},
		{Key: "model", Value: name},
		{Key: "base_url", Value: pyStr(model["base_url"])},
		{Key: "api_key", Value: key},
	}, nil
}

// pyStr mirrors Python str() for the JSON-decoded values this owner passes
// through (None → "", bool → "True"/"False", numbers → decimal form).
func pyStr(value any) string {
	switch typed := value.(type) {
	case nil:
		return ""
	case string:
		return typed
	case bool:
		if typed {
			return "True"
		}
		return "False"
	case int64:
		return fmt.Sprintf("%d", typed)
	case int:
		return fmt.Sprintf("%d", typed)
	case float64:
		return runeventsFloat(typed)
	default:
		return fmt.Sprintf("%v", typed)
	}
}

func runeventsFloat(value float64) string {
	encoded, err := runevents.EncodeJSON(value)
	if err != nil {
		return fmt.Sprintf("%v", value)
	}
	return encoded
}

func truthy(value any) bool {
	switch typed := value.(type) {
	case nil:
		return false
	case string:
		return typed != ""
	case bool:
		return typed
	case int64:
		return typed != 0
	case int:
		return typed != 0
	case float64:
		return typed != 0
	default:
		return true
	}
}

// helperKindText mirrors cards.compose_helper_prompt's kind → text map.
var helperKindText = map[string]string{
	"view":   "查看型：只看不改、不转格式",
	"work":   "干活型：能改文件，改动都落自己的工作间",
	"review": "核对型：只看不改，专门挑错",
}

// ComposeHelperPrompt mirrors cards.compose_helper_prompt (spec §5.4 B12/B13):
// kind + workspace + rules sections, the fixed forbidden list, the handback
// format and (project only) the extra project-log line. An unknown kind raises
// KeyError in Python; the port returns a plain error with the same repr text.
func ComposeHelperPrompt(kind, workspacePath string, rules []string, project bool) (string, error) {
	kindText, ok := helperKindText[kind]
	if !ok {
		return "", fmt.Errorf("'%s'", kind)
	}
	rulesText := "（无额外规矩）"
	if len(rules) > 0 {
		rulesText = strings.Join(rules, "；")
	}
	lines := []string{
		"你是哪种帮手：" + kindText + "。",
		"你的工作间：" + workspacePath + "。改的、写的都落这里，原文件不动；不离开工作间、不往工作间外面写。",
		"规矩：" + rulesText,
		"禁止：删东西、格式化、改注册表、改服务和计划任务、装软件、改网络和防火墙、关机重启、改账号和权限、" +
			"下载了直接执行、开窗口或启动程序。",
		HandbackFormat,
	}
	if project {
		lines = append(lines, ProjectLogLine)
	}
	return strings.Join(lines, "\n"), nil
}
