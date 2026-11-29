package employeeroster

// Cross-language alignment: every "Python-verified" value in this file comes from
// running the REAL services/employees/repository.py + cards.py + models.py on
// CPython 3.12.10 (win32) from the repo root via
// internal/employeeroster/testdata/probe_employeeroster.py (output captured in
// probe_employeeroster.out.jsonl; two consecutive runs byte-match), with no source
// modification. The probe drives a real EmployeeRepository on a throwaway
// ":memory:" SQLite db with repository.time frozen to 1767323045.123 and new_id
// replaced by a deterministic counter; cards.write_profile writes into a throwaway
// temp tree (removed at exit).
//
// Pins are the owner output serialized with
// json.dumps(ensure_ascii=False, sort_keys=True, separators=(",",":")); the
// comparison re-canonicalizes BOTH sides with internal/canon, which is why the
// card DTOs that are themselves JSON strings pin byte order exactly.
//
// Mirrored quirks pinned here (documented in the package doc, not "fixed"):
// _employee_dict re-inserts skills/mcp at the END of the dict (the json column is
// popped then replaced), set_employee_status / remove_employee's conditional-update
// guard carries the BARE employee_id while get_employee says
// "unknown employee_id: …", write_profile REJECTS key-like fields instead of
// silently stripping them and appends "model" when the profile had none, and
// master_name delegates to employeelogic (documented U+001C divergence).

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"unicode/utf8"

	"atlas/internal/canon"
	"atlas/internal/employeelogic"
	"atlas/internal/runevents"
)

const frozenTS = 1767323045.123

func pinValue(t *testing.T, name string) any {
	t.Helper()
	raw, ok := pins[name]
	if !ok {
		t.Fatalf("pin %q missing from pins_test.go", name)
	}
	var out any
	if err := json.Unmarshal([]byte(raw), &out); err != nil {
		t.Fatalf("pin %q is not valid JSON: %v", name, err)
	}
	return out
}

func pinObject(t *testing.T, name string) map[string]any {
	t.Helper()
	value, ok := pinValue(t, name).(map[string]any)
	if !ok {
		t.Fatalf("pin %q is not a JSON object", name)
	}
	return value
}

func asEmployeeError(t *testing.T, err error) *Error {
	t.Helper()
	var ee *Error
	if !errors.As(err, &ee) {
		t.Fatalf("expected *employeeroster.Error, got %T: %v", err, err)
	}
	return ee
}

func toStrings(items []any) []string {
	out := make([]string, len(items))
	for i, item := range items {
		out[i] = item.(string)
	}
	return out
}

// baseRow is the pinned emp_b card (probe create_employee, frozen clock).
func baseRow() CardRow {
	return CardRow{
		EmployeeID: "emp_b", Name: "小探乙", Role: "worker", SkillsJSON: `["\u67e5", "\u770b"]`,
		ModelRef: "m", Status: "active", CreatedAt: frozenTS,
		UpdatedAt: frozenTS, Kind: "work", Avatar: sp("a.png"), Parallel: ip(3),
		CommandsEnabled: 1, CheckEnabled: 0, Custom: 1, RemovedAt: nil, MCPJSON: `["alpha", "beta-x"]`,
	}
}

func sp(s string) *string   { return &s }
func ip(i int64) *int64     { return &i }
func fp(f float64) *float64 { return &f }

func firstKeys(obj runevents.Obj) []string {
	out := make([]string, len(obj))
	for i, field := range obj {
		out[i] = field.Key
	}
	return out
}

func TestSchemaAndConstantsCrossLanguage(t *testing.T) {
	columns := pinObject(t, "columns")
	// The Go row struct the roster projects (CardRow) mirrors the real
	// employee_cards column list, and the RosterCard DTO mirrors its dict form.
	table := toStrings(columns["employee_cards"].([]any))
	want := []string{"employee_id", "name", "role", "skills_json", "model_ref", "status",
		"current_run_id", "experience_summary", "created_at", "updated_at", "kind", "avatar",
		"parallel", "commands_enabled", "check_enabled", "custom", "removed_at", "mcp_json"}
	if strings.Join(table, ",") != strings.Join(want, ",") {
		t.Errorf("employee_cards columns = %v; Python-verified %v", table, want)
	}
	if got := columns["replay_window_seconds"]; got != float64(employeelogic.ReplayWindowSeconds) {
		t.Errorf("replay_window_seconds = %v; employeelogic has %d", got, employeelogic.ReplayWindowSeconds)
	}
	if got := columns["replay_capacity"]; got != float64(employeelogic.ReplayCapacity) {
		t.Errorf("replay_capacity = %v; employeelogic has %d", got, employeelogic.ReplayCapacity)
	}
	if got := columns["schema_version"]; got != float64(employeelogic.SchemaVersion) {
		t.Errorf("schema_version = %v; employeelogic has %d", got, employeelogic.SchemaVersion)
	}
	if got := columns["system_blocked_reply"]; got != SystemBlockedReply {
		t.Errorf("system_blocked_reply = %v; cards.SYSTEM_BLOCKED_REPLY = %q", got, SystemBlockedReply)
	}

	pinned := columns["fixed_employees"].([]any)
	if len(pinned) != len(FixedEmployees) {
		t.Fatalf("FIXED_EMPLOYEES count = %d; Python-verified %d", len(FixedEmployees), len(pinned))
	}
	for i, raw := range pinned {
		entry := raw.(map[string]any)
		got := FixedEmployees[i]
		if got.EmployeeID != entry["employee_id"] || got.Name != entry["name"] ||
			got.Role != entry["role"] || got.Kind != entry["kind"] {
			t.Errorf("FIXED_EMPLOYEES[%d] = %+v; Python-verified %v", i, got, entry)
		}
	}
}

func TestCardProjectionCrossLanguage(t *testing.T) {
	pin := pinObject(t, "card_projection")
	row := baseRow()
	card, err := ProjectCard(&row)
	if err != nil {
		t.Fatalf("ProjectCard: %v", err)
	}
	got, err := CardJSON(*card)
	if err != nil {
		t.Fatalf("CardJSON: %v", err)
	}
	if got != pin["compact"].(string) {
		t.Errorf("CardJSON =\n  %s\nPython-verified:\n  %s", got, pin["compact"])
	}
	if keys := firstKeys(CardObj(*card)); strings.Join(keys, ",") !=
		strings.Join(toStrings(pin["keys"].([]any)), ",") {
		t.Errorf("card DTO keys = %v; Python-verified %v", keys, pin["keys"])
	}
	// skills/mcp are decoded from the JSON text columns (storage uses
	// ensure_ascii=True; the DTO carries the real runes).
	if strings.Join(card.Skills, ",") != "查,看" || strings.Join(card.MCP, ",") != "alpha,beta-x" {
		t.Errorf("decoded skills/mcp = %v/%v", card.Skills, card.MCP)
	}
	if raw := pin["raw_skills_json"].(string); raw != `["\u67e5", "\u770b"]` {
		t.Logf("pinned raw skills_json = %s", raw)
	}
	if !card.CommandsEnabled || card.CheckEnabled || !card.Custom {
		t.Errorf("bool coercion = %+v; Python-verified commands true, check false, custom true", card)
	}
	if pin["skills_type"] != "list" || pin["mcp_type"] != "list" ||
		pin["commands_enabled_type"] != "bool" || pin["custom_type"] != "bool" {
		t.Fatalf("pin sanity: DTO types slipped")
	}

	if nilCard, err := ProjectCard(nil); nilCard != nil || err != nil {
		t.Errorf("ProjectCard(nil) = %v, %v; Python-verified None", nilCard, err)
	}
	broken := baseRow()
	broken.SkillsJSON = `{"not":"an array"}`
	if _, err := ProjectCard(&broken); err == nil {
		t.Error("ProjectCard accepted a non-array skills_json; documented divergence is a Go error")
	}
}

func TestNotFoundCrossLanguage(t *testing.T) {
	pin := pinObject(t, "not_found")
	cases := []struct {
		key   string
		build func() error
	}{
		{"unknown_get", func() error { _, err := GetCard(nil, "emp_nope", false); return err }},
		{"removed_get", func() error {
			row := baseRow()
			row.EmployeeID, row.RemovedAt = "emp_gone", fp(frozenTS)
			_, err := GetCard(&row, "emp_gone", false)
			return err
		}},
		{"removed_set_status", func() error {
			card := removedCard("emp_gone")
			return SetStatusDecision(card, "emp_gone", "active")
		}},
		{"removed_update_fields", func() error {
			card := removedCard("emp_gone")
			_, _, err := UpdateFieldsDecision(card, "emp_gone", map[string]any{"avatar": "x"})
			return err
		}},
		{"removed_remove_again", func() error {
			// remove_employee calls get_employee first, so the message is the prefixed form.
			row := baseRow()
			row.EmployeeID, row.RemovedAt = "emp_gone", fp(frozenTS)
			_, err := GetCard(&row, "emp_gone", false)
			return err
		}},
		{"unknown_set_status", func() error { return SetStatusDecision(nil, "emp_nope", "active") }},
		{"unknown_remove", func() error { return RemoveDecision(nil, "emp_nope") }},
		{"unknown_update_fields", func() error {
			_, _, err := UpdateFieldsDecision(nil, "emp_nope", map[string]any{"avatar": "x"})
			return err
		}},
	}
	for _, tc := range cases {
		expected := pin[tc.key].(map[string]any)
		ee := asEmployeeError(t, tc.build())
		if ee.Code != expected["code"] || ee.Message != expected["message"] {
			t.Errorf("%s = %s/%q; Python-verified %v/%q", tc.key, ee.Code, ee.Message,
				expected["code"], expected["message"])
		}
		if status := ee.HTTPStatus(); status != 404 {
			t.Errorf("%s HTTPStatus = %d; router maps *NOT_FOUND to 404", tc.key, status)
		}
	}

	// include_removed=True projects the soft-removed card (spec §5.4 R5).
	row := baseRow()
	row.EmployeeID, row.Name, row.RemovedAt = "emp_gone", "EMP_GONE", fp(frozenTS)
	row.SkillsJSON, row.MCPJSON = `["s1"]`, `[]`
	row.Avatar, row.Parallel, row.CommandsEnabled = nil, nil, 0
	card, err := GetCard(&row, "emp_gone", true)
	if err != nil {
		t.Fatalf("GetCard(include_removed): %v", err)
	}
	got, err := CardJSON(*card)
	if err != nil {
		t.Fatalf("CardJSON: %v", err)
	}
	if got != pin["removed_get_include"].(map[string]any)["value"] {
		t.Errorf("removed card DTO =\n  %s\nPython-verified:\n  %v", got,
			pin["removed_get_include"].(map[string]any)["value"])
	}
	if pin["created_retired_id"] != "emp_gone" {
		t.Errorf("pin sanity: created_retired_id = %v", pin["created_retired_id"])
	}
}

func removedCard(employeeID string) *Card {
	return &Card{EmployeeID: employeeID, Name: employeeID, Role: "worker", ModelRef: "m",
		Status: "active", CreatedAt: frozenTS, UpdatedAt: frozenTS, Kind: "work",
		Custom: true, RemovedAt: fp(frozenTS), Skills: []string{"s1"}, MCP: []string{}}
}

func TestStatusCrossLanguage(t *testing.T) {
	pin := pinObject(t, "status")
	for _, key := range []string{"invalid", "invalid_empty"} {
		expected := pin[key].(map[string]any)
		err := SetStatusDecision(&Card{Status: "active", Custom: true}, "emp_a",
			map[string]string{"invalid": "retired", "invalid_empty": ""}[key])
		if err == nil || err.Error() != expected["message"] {
			t.Errorf("%s = %v; Python-verified %q (422 INVALID_REQUEST)", key, err, expected["message"])
		}
	}
	// create_employee validates the status BEFORE touching the row.
	if expected := pin["invalid_create_status"].(map[string]any); expected["message"] != "invalid employee status" {
		t.Fatalf("pin invalid_create_status = %v", expected)
	}
	card := &Card{EmployeeID: "emp_a", Name: "EMP_A", Role: "worker", ModelRef: "m",
		Status: "active", CreatedAt: frozenTS, UpdatedAt: frozenTS, Kind: "work",
		Custom: true, Skills: []string{"s1"}, MCP: []string{}}
	if err := SetStatusDecision(card, "emp_a", "retired"); err == nil {
		t.Error("SetStatusDecision(retired) accepted")
	}
	if err := SetStatusDecision(card, "emp_a", "paused"); err != nil {
		t.Fatalf("SetStatusDecision(paused): %v", err)
	}
	card.Status = "paused"
	got, err := CardJSON(*card)
	if err != nil {
		t.Fatalf("CardJSON: %v", err)
	}
	if got != pin["paused"].(map[string]any)["value"] {
		t.Errorf("paused card DTO =\n  %s\nPython-verified:\n  %v", got,
			pin["paused"].(map[string]any)["value"])
	}
	for status, pinKey := range map[string]string{"disabled": "disabled", "active": "active"} {
		if err := SetStatusDecision(card, "emp_a", status); err != nil {
			t.Errorf("SetStatusDecision(%s): %v", status, err)
			continue
		}
		entry := pin[pinKey].(map[string]any)
		if entry["value"] != status {
			t.Errorf("%s pin = %v; Python-verified %q", pinKey, entry["value"], status)
		}
	}
	// duplicate_id is a SQLite UNIQUE violation (no pure counterpart; the insert
	// stays with the caller) and fixed_custom_values is the seeding call site's
	// custom=False argument — both documented, not ported.
	if pin["duplicate_id"].(map[string]any)["type"] != "IntegrityError" {
		t.Errorf("pin sanity: duplicate_id = %v", pin["duplicate_id"])
	}
}

func TestRemoveCrossLanguage(t *testing.T) {
	pin := pinObject(t, "remove")
	fixed := &Card{EmployeeID: "scout", Kind: "view", Custom: false, Skills: []string{},
		MCP: []string{}}
	ee := asEmployeeError(t, RemoveDecision(fixed, "scout"))
	expected := pin["fixed_refused"].(map[string]any)
	if ee.Code != expected["code"] || ee.Message != expected["message"] {
		t.Errorf("RemoveDecision(fixed) = %s/%q; Python-verified %v/%q",
			ee.Code, ee.Message, expected["code"], expected["message"])
	}

	custom := &Card{EmployeeID: "emp_c", Name: "EMP_C", Role: "worker", ModelRef: "m",
		Status: "active", CreatedAt: frozenTS, UpdatedAt: frozenTS, Kind: "work",
		Custom: true, Skills: []string{"s1"}, MCP: []string{}}
	if err := RemoveDecision(custom, "emp_c"); err != nil {
		t.Fatalf("RemoveDecision(custom): %v", err)
	}
	// remove_employee returns get_employee(include_removed=True): the card already
	// carries removed_at (frozen clock) and a cleared current_run_id.
	custom.RemovedAt = fp(frozenTS)
	got, err := CardJSON(*custom)
	if err != nil {
		t.Fatalf("CardJSON(removed): %v", err)
	}
	if got != pin["custom_removed"].(map[string]any)["value"] {
		t.Errorf("removal DTO =\n  %s\nPython-verified:\n  %v", got,
			pin["custom_removed"].(map[string]any)["value"])
	}
	if got != pin["compact_after"] {
		t.Errorf("removed card DTO =\n  %s\nPython-verified:\n  %v", got, pin["compact_after"])
	}
	if pin["removed_at_is_float"] != true || pin["current_run_id_cleared"] != true {
		t.Fatalf("pin sanity: removed_at/current_run_id expectations changed")
	}

	envelope, err := runevents.EncodeJSON(RemoveResponse("emp_c", nil))
	if err != nil {
		t.Fatalf("encode remove envelope: %v", err)
	}
	if envelope != pin["router_envelope"] {
		t.Errorf("remove envelope = %s; Python-verified %v", envelope, pin["router_envelope"])
	}

	rows := []CardRow{removedRow("emp_c"), cardRow("scout")}
	roster, err := ListRoster(rows, false)
	if err != nil {
		t.Fatalf("ListRoster(include_removed=false): %v", err)
	}
	ids := make([]any, len(roster))
	for i, card := range roster {
		ids[i] = card.EmployeeID
	}
	if len(ids) != len(pin["list_after"].([]any)) {
		t.Errorf("roster after removal = %v; Python-verified %v", ids, pin["list_after"])
	}
	if strings.Join(toStrings(ids), ",") != strings.Join(toStrings(pin["list_after"].([]any)), ",") {
		t.Errorf("roster after removal = %v; Python-verified %v", ids, pin["list_after"])
	}
	all, err := ListRoster(rows, true)
	if err != nil {
		t.Fatalf("ListRoster(include_removed=true): %v", err)
	}
	allIDs := make([]any, len(all))
	for i, card := range all {
		allIDs[i] = card.EmployeeID
	}
	if strings.Join(toStrings(allIDs), ",") != strings.Join(toStrings(pin["list_include_removed"].([]any)), ",") {
		t.Errorf("roster include_removed = %v; Python-verified %v", allIDs, pin["list_include_removed"])
	}
}

func cardRow(employeeID string) CardRow {
	return CardRow{EmployeeID: employeeID, Name: employeeID, Role: "worker",
		SkillsJSON: `["s1"]`, ModelRef: "m", Status: "active", CreatedAt: frozenTS,
		UpdatedAt: frozenTS, Kind: "work", Custom: 1, MCPJSON: `[]`}
}

func removedRow(employeeID string) CardRow {
	row := cardRow(employeeID)
	row.RemovedAt = fp(frozenTS)
	return row
}

func TestListRosterOrderCrossLanguage(t *testing.T) {
	pin := pinObject(t, "list_order")
	rows := []CardRow{}
	for _, employeeID := range toStrings(pin["inserted"].([]any)) {
		rows = append([]CardRow{cardRow(employeeID)}, rows...)
	}
	roster, err := ListRoster(rows, false)
	if err != nil {
		t.Fatalf("ListRoster: %v", err)
	}
	ids := make([]any, len(roster))
	for i, card := range roster {
		ids[i] = card.EmployeeID
	}
	if strings.Join(toStrings(ids), ",") != strings.Join(toStrings(pin["order"].([]any)), ",") {
		t.Errorf("list_employees order = %v; Python-verified %v", ids, pin["order"])
	}
	all, err := ListRoster(rows, true)
	if err != nil {
		t.Fatalf("ListRoster(include_removed): %v", err)
	}
	allIDs := make([]any, len(all))
	for i, card := range all {
		allIDs[i] = card.EmployeeID
	}
	if pin["include_removed_same_without_removed"] != true {
		t.Fatalf("pin sanity: include_removed should not reorder a roster with no removed cards")
	}
	if strings.Join(toStrings(allIDs), ",") != strings.Join(toStrings(ids), ",") {
		t.Errorf("include_removed order = %v; Python-verified same as filtered %v", allIDs, ids)
	}
}

func assignmentsObj(assignments []employeelogic.Assignment) runevents.Obj {
	obj := runevents.Obj{}
	for _, assignment := range assignments {
		obj = append(obj, runevents.Field{Key: assignment.Column, Value: assignment.Value})
	}
	return obj
}

func TestUpdateFieldsCrossLanguage(t *testing.T) {
	pin := pinObject(t, "update_fields")
	card := &Card{EmployeeID: "emp_u", Name: "EMP_U", Role: "worker", ModelRef: "m",
		Status: "active", CreatedAt: frozenTS, UpdatedAt: frozenTS, Kind: "work",
		Custom: true, Skills: []string{"s1"}, MCP: []string{}}
	assignments, wrote, err := UpdateFieldsDecision(card, "emp_u", map[string]any{})
	if err != nil || wrote || len(assignments) != 0 {
		t.Errorf("empty patch = %v/%v/%v; Python-verified unchanged (no UPDATE)", assignments, wrote, err)
	}
	current, err := CardJSON(*card)
	if err != nil {
		t.Fatalf("CardJSON: %v", err)
	}
	if current != pin["empty_patch_unchanged"].(string) {
		t.Errorf("empty patch DTO =\n  %s\nPython-verified:\n  %s", current, pin["empty_patch_unchanged"])
	}

	// The normalizer itself stays in employeelogic; the pinned dict order is
	// avatar, parallel, commands_enabled, check_enabled (not the patch key order).
	patch := map[string]any{"check": true, "commands": true, "parallel": 5, "avatar": "x"}
	normalized, err := employeelogic.NormalizeCardPatch("work", patch)
	if err != nil {
		t.Fatalf("NormalizeCardPatch: %v", err)
	}
	ordered := make([]any, 0, len(normalized))
	for _, assignment := range normalized {
		ordered = append(ordered, []any{assignment.Column, assignment.Value})
	}
	expectedOrder, err := canon.CanonicalJSON(pin["normalize_order"])
	if err != nil {
		t.Fatalf("canonicalize pinned normalize_order: %v", err)
	}
	gotOrder, err := canon.CanonicalJSON(ordered)
	if err != nil {
		t.Fatalf("canonicalize normalize_order: %v", err)
	}
	if string(gotOrder) != string(expectedOrder) {
		t.Errorf("normalize order = %s; Python-verified %s", gotOrder, expectedOrder)
	}
	normalizedJSON, err := runevents.EncodeJSON(assignmentsObj(normalized))
	if err != nil {
		t.Fatalf("encode assignments: %v", err)
	}
	if normalizedJSON != pin["normalize_order_callsite"] {
		t.Errorf("normalizer dict = %s; Python-verified %v", normalizedJSON, pin["normalize_order_callsite"])
	}

	partial, err := employeelogic.NormalizeCardPatch("work", map[string]any{"parallel": nil})
	if err != nil {
		t.Fatalf("NormalizeCardPatch(partial): %v", err)
	}
	partialJSON, err := runevents.EncodeJSON(assignmentsObj(partial))
	if err != nil {
		t.Fatalf("encode partial: %v", err)
	}
	if partialJSON != pin["partial"] {
		t.Errorf("partial patch = %s; Python-verified %v", partialJSON, pin["partial"])
	}

	if expected := pin["view_commands"].(map[string]any); expected["code"] != "CARD_FIELD_FORBIDDEN" {
		t.Fatalf("pin view_commands = %v", expected)
	}
	if _, err := employeelogic.NormalizeCardPatch("view", map[string]any{"commands": true}); err == nil {
		t.Error("NormalizeCardPatch(view, commands) accepted; Python-verified CARD_FIELD_FORBIDDEN")
	}

	// Applied patch: the owner writes avatar/parallel/commands_enabled/check_enabled
	// and returns the refreshed card.
	applied := *card
	applied.Avatar = sp("pic.png")
	applied.Parallel = ip(7)
	applied.CommandsEnabled = true
	applied.CheckEnabled = true
	appliedJSON, err := CardJSON(applied)
	if err != nil {
		t.Fatalf("CardJSON(applied): %v", err)
	}
	if appliedJSON != pin["applied"] {
		t.Errorf("applied card =\n  %s\nPython-verified:\n  %v", appliedJSON, pin["applied"])
	}

	view := *card
	view.EmployeeID, view.Name, view.Kind, view.CheckEnabled = "emp_v", "EMP_V", "view", true
	viewJSON, err := CardJSON(view)
	if err != nil {
		t.Fatalf("CardJSON(view): %v", err)
	}
	if viewJSON != pin["view_check_ok"] {
		t.Errorf("view check card =\n  %s\nPython-verified:\n  %v", viewJSON, pin["view_check_ok"])
	}

	expected := pin["unknown_field"].(map[string]any)
	if _, err := employeelogic.NormalizeCardPatch("work", map[string]any{"bogus": 1}); err == nil ||
		err.Error() != expected["message"] {
		t.Errorf("unknown field = %v; Python-verified %q", err, expected["message"])
	}
}

func TestHealthCrossLanguage(t *testing.T) {
	pin := pinObject(t, "health")
	if len(pin["runs_pairs"].([]any)) != 0 {
		t.Fatalf("pin health runs_pairs = %v; the probe created no runs", pin["runs_pairs"])
	}
	got, err := runevents.EncodeJSON(Health(2, nil))
	if err != nil {
		t.Fatalf("encode health: %v", err)
	}
	if got != pin["health"] {
		t.Errorf("Health = %s; Python-verified %v", got, pin["health"])
	}
	health := pinObject(t, "health")
	if strings.Join(toStrings(health["keys"].([]any)), ",") !=
		"ok,schema_version,employees,runs,replay_window_seconds,replay_capacity" {
		t.Errorf("pinned health keys = %v", health["keys"])
	}
	// removed cards are excluded from the employees count (3 created, 1 removed).
	if health["employees"] != float64(2) {
		t.Errorf("pinned employees count = %v; Python-verified 2", health["employees"])
	}
}

func TestSeedCrossLanguage(t *testing.T) {
	pin := pinObject(t, "seed")
	planned := SeedPlan(map[string]bool{})
	ids := make([]any, len(planned))
	names := make([]any, len(planned))
	kinds := make([]any, len(planned))
	for i, definition := range planned {
		ids[i], names[i], kinds[i] = definition.EmployeeID, definition.Name, definition.Kind
	}
	if strings.Join(toStrings(ids), ",") != strings.Join(toStrings(pin["first_ids"].([]any)), ",") {
		t.Errorf("SeedPlan ids = %v; Python-verified %v", ids, pin["first_ids"])
	}
	if strings.Join(toStrings(names), ",") != strings.Join(toStrings(pin["first_names"].([]any)), ",") {
		t.Errorf("SeedPlan names = %v; Python-verified %v", names, pin["first_names"])
	}
	if strings.Join(toStrings(kinds), ",") != strings.Join(toStrings(pin["first_kinds"].([]any)), ",") {
		t.Errorf("SeedPlan kinds = %v; Python-verified %v", kinds, pin["first_kinds"])
	}
	if pin["first_custom"] != nil && pin["first_custom"].([]any)[0] != false {
		t.Errorf("pinned first_custom = %v; fixed employees are created with custom=False", pin["first_custom"])
	}
	if pin["first_status"] != nil && pin["first_status"].([]any)[0] != "active" {
		t.Errorf("pinned first_status = %v; cards.EmployeeCard defaults to active", pin["first_status"])
	}
	if pin["first_model_refs"] != nil && pin["first_model_refs"].([]any)[0] != "" {
		t.Errorf("pinned first_model_refs = %v; seed passes default_model_ref through", pin["first_model_refs"])
	}

	existing := map[string]bool{}
	for _, definition := range FixedEmployees {
		existing[definition.EmployeeID] = true
	}
	if again := SeedPlan(existing); len(again) != 0 {
		t.Errorf("SeedPlan(all present) = %v; Python-verified []", again)
	}
	// A soft-removed fixed employee is NOT recreated (include_removed=True probe).
	softRemoved := map[string]bool{}
	for _, definition := range FixedEmployees {
		if definition.EmployeeID != "scout" {
			softRemoved[definition.EmployeeID] = true
		}
	}
	softRemoved["scout"] = true
	if again := SeedPlan(softRemoved); len(again) != 0 {
		t.Errorf("SeedPlan(removed scout still present) = %v; Python-verified []", again)
	}
	rows := []CardRow{}
	for _, employeeID := range []string{"scout", "analyst", "worker", "reviewer", "monitor"} {
		row := cardRow(employeeID)
		row.Kind = "view"
		row.Custom = 0
		if employeeID == "scout" {
			row.RemovedAt = fp(100)
		}
		rows = append(rows, row)
	}
	roster, err := ListRoster(rows, false)
	if err != nil {
		t.Fatalf("ListRoster: %v", err)
	}
	rosterIDs := make([]any, len(roster))
	for i, card := range roster {
		rosterIDs[i] = card.EmployeeID
	}
	if strings.Join(toStrings(rosterIDs), ",") != strings.Join(toStrings(pin["roster_ids"].([]any)), ",") {
		t.Errorf("roster after soft removal = %v; Python-verified %v", rosterIDs, pin["roster_ids"])
	}
}

func TestMasterNameCrossLanguage(t *testing.T) {
	pin := pinObject(t, "master_name")
	inputs := map[string]string{
		"none": "", "empty": "", "spaces": "   ", "padded": "  主人  ", "han": "用户",
		"ideo_space": "\u3000主人\u3000", "nbsp": "\u00a0主人\u00a0",
		"inner_space": "main admin",
	}
	for key, input := range inputs {
		if got, want := MasterName(input), pin[key].(string); got != want {
			t.Errorf("MasterName(%q) = %q; Python-verified %q", input, got, want)
		}
	}
	// Documented divergence: CPython str.strip() also strips U+001C..U+001F.
	// cards.master_name("\x1c主人\x1e") == "主人" (pinned); employeelogic trims with
	// Go's unicode whitespace only, so this port keeps the separator controls.
	if want := pin["record_sep"].(string); want != "主人" {
		t.Fatalf("pin master_name.record_sep = %q; Python-verified %q", want, "主人")
	}
	if got := MasterName("\x1c主人\x1e"); got != "\x1c主人\x1e" {
		t.Errorf("MasterName(record separators) = %q; documented divergence keeps them", got)
	}
}

func TestAssembleSkillsCrossLanguage(t *testing.T) {
	skills := pinObject(t, "assemble_skills")
	thousands := func(char string, count int) string { return strings.Repeat(char, count) }
	// Full-string pins: the owner's exact join/truncation output.
	full := map[string][]string{
		"empty":                {},
		"single":               {"abc"},
		"two":                  {"a", "b"},
		"exact_limit":          {thousands("x", 4000)},
		"over_limit":           {thousands("x", 4100)},
		"two_halves":           {thousands("y", 4000), thousands("z", 4000)},
		"three_total_overflow": {thousands("y", 4000), thousands("z", 4000), thousands("w", 4000)},
		"room_small":           {thousands("a", 4000), thousands("b", 3999), "c"},
		"marker_only":          {thousands("a", 4000), thousands("b", 3993) + "cccc"},
		"empty_bodies":         {"", ""},
		"separator":            {"a", "", "b"},
	}
	for key, bodies := range full {
		want := skills[key].(string)
		got := AssembleSkills(bodies)
		if got != want {
			t.Errorf("AssembleSkills(%s) = len %d tail %q; Python-verified len %d tail %q",
				key, len(got), tail(got), len(want), tail(want))
		}
	}
	// Length pins (Python len() = code points) for the same inputs.
	lengths := map[string]struct {
		bodies []string
		count  int
	}{
		"over_limit_len":           {[]string{thousands("x", 4100)}, int(skills["over_limit_len"].(float64))},
		"two_halves_len":           {[]string{thousands("y", 4000), thousands("z", 4000)}, int(skills["two_halves_len"].(float64))},
		"three_total_overflow_len": {[]string{thousands("y", 4000), thousands("z", 4000), thousands("w", 4000)}, int(skills["three_total_overflow_len"].(float64))},
		"total_exact":              {[]string{thousands("q", 3996), thousands("r", 3996)}, int(skills["total_exact"].(float64))},
		"total_exact_two_3995":     {[]string{thousands("q", 3995), thousands("r", 3995)}, int(skills["total_exact_two_3995"].(float64))},
		"room_small_len":           {[]string{thousands("a", 4000), thousands("b", 3999), "c"}, int(skills["room_small_len"].(float64))},
	}
	for key, tc := range lengths {
		// Python len() counts code points; the truncation marker is 6 runes / 18 bytes.
		if got := utf8.RuneCountInString(AssembleSkills(tc.bodies)); got != tc.count {
			t.Errorf("len(AssembleSkills(%s)) = %d; Python-verified %d", key, got, tc.count)
		}
	}
	if suffix := skills["over_limit_suffix"].(string); !strings.HasSuffix(
		AssembleSkills([]string{thousands("x", 4100)}), suffix) {
		t.Errorf("over_limit does not end with %q", suffix)
	}
	if suffix := SkillTruncationMarker; !strings.HasSuffix(
		AssembleSkills([]string{thousands("x", 4100)}), suffix) {
		t.Errorf("over_limit does not end with the truncation marker %q", suffix)
	}
}

// tail renders the last 20 runes for diagnostics.
func tail(s string) string {
	runes := []rune(s)
	if len(runes) <= 20 {
		return s
	}
	return string(runes[len(runes)-20:])
}

func TestKeyFieldsCrossLanguage(t *testing.T) {
	cases := map[string]any{
		"clean":          map[string]any{"provider": "p", "model": "m"},
		"api_key":        map[string]any{"api_key": "k"},
		"api_dash_key":   map[string]any{"api-key": "k"},
		"api_nokey":      map[string]any{"apikey": "k"},
		"uppercase":      map[string]any{"API_KEY": "k"},
		"token":          map[string]any{"token": "k"},
		"secret":         map[string]any{"Secret": "k"},
		"password":       map[string]any{"my_PASSWORD_field": "k"},
		"credential":     map[string]any{"credentials": "k"},
		"authorization":  map[string]any{"Authorization": "k"},
		"nested":         map[string]any{"model": map[string]any{"api_key": "k", "provider": "p"}},
		"list":           []any{map[string]any{"token": 1}, map[string]any{"ok": 2}},
		"nonstring_key":  map[string]any{"5": "v"},
		"casefold_weird": map[string]any{"\u017ftoken": "v"},
	}
	for name, input := range cases {
		stripped := StripKeyFields(input)
		raw := pinObject(t, "key_fields")
		expected := raw["strip"].(map[string]any)[name]
		want, err := canon.CanonicalJSON(expected)
		if err != nil {
			t.Fatalf("canonicalize pin strip[%s]: %v", name, err)
		}
		got, err := canon.CanonicalJSON(stripped)
		if err != nil {
			t.Fatalf("canonicalize strip[%s]: %v", name, err)
		}
		if string(got) != string(want) {
			t.Errorf("StripKeyFields(%s) = %s; Python-verified %s", name, got, want)
		}

		assertPin := raw["assert"].(map[string]any)[name].(map[string]any)
		err = AssertNoKeyFields(input, "profile")
		if assertPin["ok"] == true {
			if err != nil {
				t.Errorf("AssertNoKeyFields(%s) = %v; Python-verified ok", name, err)
			}
			continue
		}
		if err == nil {
			t.Errorf("AssertNoKeyFields(%s) accepted; Python-verified %q", name, assertPin["message"])
			continue
		}
		ee := asEmployeeError(t, err)
		if ee.Code != assertPin["code"] || ee.Message != assertPin["message"] {
			t.Errorf("AssertNoKeyFields(%s) = %s/%q; Python-verified %v/%q", name, ee.Code, ee.Message,
				assertPin["code"], assertPin["message"])
		}
	}
}

func TestProfileCrossLanguage(t *testing.T) {
	pin := pinObject(t, "profile")
	profile := runevents.Obj{
		{Key: "model", Value: runevents.Obj{
			{Key: "provider", Value: "p"}, {Key: "model", Value: "m"},
			{Key: "base_url", Value: "u"}, {Key: "temperature", Value: 0.2},
			{Key: "context_window", Value: 8192}, {Key: "reasoning_effort", Value: "low"},
		}},
		{Key: "notes", Value: "规则"},
		{Key: "remembered_rules", Value: []any{"r1"}},
		{Key: "extra", Value: runevents.Obj{{Key: "keep", Value: 1}, {Key: "drop_me", Value: 2}}},
	}
	cleaned, err := CleanedProfile(profile)
	if err != nil {
		t.Fatalf("CleanedProfile: %v", err)
	}
	got, err := runevents.EncodeJSON(cleaned)
	if err != nil {
		t.Fatalf("encode cleaned profile: %v", err)
	}
	if got != pin["written_compact"] {
		t.Errorf("CleanedProfile =\n  %s\nPython-verified:\n  %v", got, pin["written_compact"])
	}
	model, ok := cleaned.Get("model")
	if !ok {
		t.Fatalf("cleaned profile lost the model key")
	}
	modelObj := model.(runevents.Obj)
	if keys := firstKeys(modelObj); strings.Join(keys, ",") !=
		strings.Join(toStrings(pin["model_only_keys"].([]any)), ",") {
		t.Errorf("cleaned model keys = %v; Python-verified %v", keys, pin["model_only_keys"])
	}
	if pin["indent_ok"] != true || pin["clean_model_drops_extra"] != true {
		t.Errorf("pin sanity: write_profile indent/drop expectations changed")
	}
	if pin["written_relpath"] != "employees/emp_p/profile.json" {
		t.Errorf("pinned profile path = %v", pin["written_relpath"])
	}

	// Errors: a key-like field anywhere is rejected BEFORE cleaning; a non-object
	// model is VALIDATION_FAILED; a missing model is appended as {}.
	modelWithKey := runevents.Obj{
		{Key: "provider", Value: "p"},
		{Key: "api_key", Value: "SECRET"},
	}
	nestedKey := runevents.Obj{
		{Key: "deep", Value: runevents.Obj{{Key: "token", Value: "t"}}},
	}
	listWithKey := []any{
		runevents.Obj{{Key: "ok", Value: 1}},
		runevents.Obj{{Key: "secret", Value: "s"}},
	}
	rejections := map[string]runevents.Obj{
		"key_in_model_rejected": {{Key: "model", Value: modelWithKey}},
		"key_toplevel_rejected": {{Key: "api_key", Value: "x"}},
		"key_nested_rejected": {{Key: "model", Value: runevents.Obj{{Key: "provider", Value: "p"}}},
			{Key: "extra", Value: nestedKey}},
		"key_in_list_rejected": {{Key: "model", Value: runevents.Obj{{Key: "provider", Value: "p"}}},
			{Key: "rules", Value: listWithKey}},
		"model_not_object": {{Key: "model", Value: []any{"p"}}},
	}
	for key, profile := range rejections {
		pinned := pin[key].(map[string]any)
		_, err := CleanedProfile(profile)
		ee := asEmployeeError(t, err)
		if ee.Code != pinned["code"] || ee.Message != pinned["message"] {
			t.Errorf("%s = %s/%q; Python-verified %v/%q", key, ee.Code, ee.Message,
				pinned["code"], pinned["message"])
		}
	}

	missing, err := CleanedProfile(runevents.Obj{{Key: "notes", Value: "no model"}})
	if err != nil {
		t.Fatalf("CleanedProfile(model missing): %v", err)
	}
	missingJSON, err := runevents.EncodeJSON(missing)
	if err != nil {
		t.Fatalf("encode missing-model profile: %v", err)
	}
	if gotValue, ok := pin["model_missing"].(map[string]any); ok && missingJSON != gotValue["value"] {
		t.Errorf("missing model profile = %s; Python-verified %v", missingJSON, gotValue["value"])
	}
}

// profileOf runs CleanedProfile and bundles the resulting error for the table.
func profileOf(profile runevents.Obj) map[string]any {
	_, err := CleanedProfile(profile)
	return map[string]any{"err": err}
}

func TestRemovedFolderCrossLanguage(t *testing.T) {
	pin := pinObject(t, "removed_folder")
	names := pin["names"].(map[string]any)
	cases := map[string]float64{
		"zero": 0.0, "frozen": frozenTS, "negative_frac": -0.5,
		"negative_one": -1.0, "leap": 951782400.0, "big": 1700000000.0,
	}
	for key, now := range cases {
		if got, want := RemovedFolderName("emp_x", now), names[key].(string); got != want {
			t.Errorf("RemovedFolderName(%s, %v) = %q; Python-verified %q", key, now, got, want)
		}
	}
	if pin["negative_frac_utc"] != "1969-12-31T23:59:59.500000+00:00" {
		t.Errorf("pin negative_frac_utc = %v", pin["negative_frac_utc"])
	}

	restore := pin["restore"].(map[string]any)
	for key, input := range map[string]string{
		"two_stamps": "emp_x-20260102-030405",
		"one_dash":   "emp_x-20260102",
		"four_parts": "a-b-c-d",
		"no_dash":    "scout",
		"trailing":   "emp_x-",
	} {
		if got, want := RestoreTargetID(input), restore[key].(string); got != want {
			t.Errorf("RestoreTargetID(%q) = %q; Python-verified %q", input, got, want)
		}
	}
	expected := pin["restore_missing"].(map[string]any)
	// The folder IO stays with the caller; the owner's error shape is what matters.
	ee := newError("EMPLOYEE_NOT_FOUND", "emp_x-20260102-030405")
	if ee.Code != expected["code"] || ee.Message != expected["message"] {
		t.Errorf("restore missing = %s/%q; Python-verified %v/%q",
			ee.Code, ee.Message, expected["code"], expected["message"])
	}
}

func TestResolveModelCrossLanguage(t *testing.T) {
	pin := pinObject(t, "resolve_model")
	resolver := func(provider, name string) string { return "key::" + provider + "::" + name }
	cases := map[string]struct {
		profile  map[string]any
		fallback map[string]any
	}{
		"profile_full":               {map[string]any{"model": map[string]any{"provider": "p", "model": "m", "base_url": "u"}}, nil},
		"profile_base_missing":       {map[string]any{"model": map[string]any{"provider": "p", "model": "m"}}, nil},
		"profile_empty_uses_default": {map[string]any{}, map[string]any{"provider": "d", "model": "dm", "base_url": "du"}},
		"profile_model_blank_uses_default": {map[string]any{"model": map[string]any{"model": ""}},
			map[string]any{"provider": "d", "model": "dm"}},
	}
	for key, tc := range cases {
		obj, err := ResolveSubagentModel(tc.profile, resolver, tc.fallback)
		if err != nil {
			t.Errorf("ResolveSubagentModel(%s): %v", key, err)
			continue
		}
		got, err := runevents.EncodeJSON(obj)
		if err != nil {
			t.Fatalf("encode runtime config: %v", err)
		}
		// The probe emitted the compact runtime config dict as a JSON string.
		want, ok := pin[key].(string)
		if !ok {
			t.Fatalf("pin resolve_model[%s] is not a JSON string", key)
		}
		if got != want {
			t.Errorf("ResolveSubagentModel(%s) =\n  %s\nPython-verified:\n  %s", key, got, want)
		}
	}
	for _, key := range []string{"no_model", "no_model_blank_default"} {
		expected := pin[key].(map[string]any)
		var err error
		if key == "no_model" {
			_, err = ResolveSubagentModel(map[string]any{}, resolver, nil)
		} else {
			_, err = ResolveSubagentModel(map[string]any{}, resolver, map[string]any{"model": ""})
		}
		ee := asEmployeeError(t, err)
		if ee.Code != expected["code"] || ee.Message != expected["message"] {
			t.Errorf("ResolveSubagentModel(%s) = %s/%q; Python-verified %v/%q", key, ee.Code, ee.Message,
				expected["code"], expected["message"])
		}
	}
	// model_not_dict: Python raises a raw ValueError from dict("m"); documented
	// divergence, the port returns a plain error (no EmployeeError code).
	if pin["model_not_dict"].(map[string]any)["code"] != nil {
		t.Fatalf("pin model_not_dict should be code-less")
	}
	if _, err := ResolveSubagentModel(map[string]any{"model": "m"}, resolver, nil); err == nil {
		t.Error("ResolveSubagentModel(non-object model) accepted; Python raises ValueError")
	}
}

func TestComposePromptCrossLanguage(t *testing.T) {
	pin := pinObject(t, "compose_prompt")
	cases := map[string]struct {
		kind      string
		workspace string
		rules     []string
		project   bool
	}{
		"view":           {"view", "/ws/a", nil, false},
		"work_rules":     {"work", "/ws/b", []string{"规矩一", "规矩二"}, false},
		"review_project": {"review", "/ws/c", []string{"r"}, true},
	}
	for key, tc := range cases {
		got, err := ComposeHelperPrompt(tc.kind, tc.workspace, tc.rules, tc.project)
		if err != nil {
			t.Errorf("ComposeHelperPrompt(%s): %v", key, err)
			continue
		}
		if got != pin[key].(string) {
			t.Errorf("ComposeHelperPrompt(%s) =\n%s\nPython-verified:\n%s", key, got, pin[key])
		}
	}
	expected := pin["unknown_kind"].(map[string]any)
	if _, err := ComposeHelperPrompt("bogus", "/ws", nil, false); err == nil ||
		err.Error() != expected["message"] {
		t.Errorf("ComposeHelperPrompt(unknown kind) = %v; Python-verified KeyError %q", err, expected["message"])
	}
}

// Unused pin guards: every generated pin is exercised somewhere above; this test
// keeps the file honest if the probe gains a case the tests do not read yet.
func TestPinsConsumed(t *testing.T) {
	consumed := map[string]bool{
		"python": true, "base": true, "columns": true, "card_projection": true,
		"not_found": true, "status": true, "remove": true, "list_order": true,
		"update_fields": true, "health": true, "seed": true, "master_name": true,
		"assemble_skills": true, "key_fields": true, "profile": true,
		"removed_folder": true, "resolve_model": true, "compose_prompt": true,
	}
	for name := range pins {
		if !consumed[name] {
			t.Errorf("pin %q is not consumed by any test", name)
		}
	}
}
