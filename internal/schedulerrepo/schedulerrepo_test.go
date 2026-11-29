package schedulerrepo

// Cross-language alignment: every "Python-verified" value in this file comes from
// running the REAL services/scheduler/repository.py + models.py + service.py on
// CPython 3.12.10 (win32) from the repo root via
// internal/schedulerrepo/testdata/probe_schedulerrepo.py (output captured in
// probe_schedulerrepo.out.jsonl; two consecutive runs byte-match), with no source
// modification. The probe drives a real SchedulerRepository on a throwaway
// ":memory:" SQLite db with repository.time frozen to 1767323045.123 and new_id
// replaced by a deterministic counter; real schedule/occurrence rows are then
// projected by the owner and compared here.
//
// Pins are the owner output serialized with
// json.dumps(ensure_ascii=False, sort_keys=True, separators=(",",":")); the
// comparison re-canonicalizes BOTH sides with internal/canon, which is why the
// DTO payloads that are themselves JSON strings pin byte order exactly.
//
// Mirrored quirks pinned here (documented in the package doc, not "fixed"):
// _schedule re-inserts the decoded spec LAST (spec_json is popped then replaced by
// "spec"), _occurrence appends scheduled_at LAST, board() renders +inf
// next_run_at as JSON null, counts is a first-seen-order Counter over the limited
// occurrence page, recover_running's SELECT order is an index-plan artifact, and
// a failed enqueue_due aborts the whole poll pass.

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"sort"
	"strings"
	"testing"

	"atlas/internal/canon"
	"atlas/internal/runevents"
	"atlas/internal/schedulerlogic"
	"atlas/internal/schedulerstore"
)

const (
	baseTS    = 1767225600.0 // 2026-01-01T00:00:00Z (probe BASE)
	frozenTS  = 1767323045.123
	frozenISO = "2026-01-02T03:04:05.123000Z"
)

func sp(s string) *string   { return &s }
func fp(f float64) *float64 { return &f }
func ip(i int64) *int64     { return &i }
func bp(b bool) *bool       { return &b }

// pinValue decodes one generated pin (JSON text) into generic Go values.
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

// pinObject decodes one generated pin that must be a JSON object.
func pinObject(t *testing.T, name string) map[string]any {
	t.Helper()
	value, ok := pinValue(t, name).(map[string]any)
	if !ok {
		t.Fatalf("pin %q is not a JSON object", name)
	}
	return value
}

func asError(t *testing.T, err error) *Error {
	t.Helper()
	var se *Error
	if !errors.As(err, &se) {
		t.Fatalf("expected *schedulerrepo.Error, got %T: %v", err, err)
	}
	return se
}

func TestSchemaAndConstantsCrossLanguage(t *testing.T) {
	// Python-verified probe columns: the real PRAGMA table_info of the scheduler
	// schema. The Go row structs mirror these column lists in this exact order.
	want := map[string][]string{
		"schedules": {"schedule_id", "spec_json", "next_run_at", "enabled", "created_at", "updated_at"},
		"occurrences": {"occurrence_id", "schedule_id", "scheduled_for", "state", "attempt",
			"cancel_requested", "output", "error_code", "error_message", "created_at", "started_at",
			"finished_at", "updated_at", "request_id"},
		"scheduler_events": {"event_id", "schedule_id", "occurrence_id", "envelope_json",
			"published_at", "created_at"},
	}
	columns := pinObject(t, "columns")
	for table, expected := range want {
		pinned, ok := columns[table].([]any)
		if !ok {
			t.Fatalf("pin columns[%s] = %T, want array", table, columns[table])
		}
		got := make([]string, len(pinned))
		for i, item := range pinned {
			got[i] = item.(string)
		}
		if strings.Join(got, ",") != strings.Join(expected, ",") {
			t.Errorf("columns[%s] = %v; Python-verified %v", table, got, expected)
		}
	}

	base := pinObject(t, "base")
	iso, err := schedulerlogic.ISOTime(frozenTS)
	if err != nil {
		t.Fatalf("ISOTime(frozen): %v", err)
	}
	if iso != frozenISO || base["frozen_iso"] != frozenISO {
		t.Errorf("ISOTime(frozen) = %q / pin %q; Python-verified %q", iso, base["frozen_iso"], frozenISO)
	}
	if base["local_dev_workspace_id"] != schedulerstore.LocalDevWorkspaceID ||
		base["local_dev_principal_id"] != schedulerstore.LocalDevPrincipalID {
		t.Errorf("LOCAL_DEV bindings = %v/%v; Python-verified %v/%v",
			schedulerstore.LocalDevWorkspaceID, schedulerstore.LocalDevPrincipalID,
			base["local_dev_workspace_id"], base["local_dev_principal_id"])
	}
	if base["schema_version"] != float64(2) {
		t.Errorf("schema version pin = %v; Python-verified 2", base["schema_version"])
	}
}

func TestSpecJSONRoundTripCrossLanguage(t *testing.T) {
	for _, label := range []string{"interval", "once", "cron"} {
		pin := pinObject(t, "spec_json."+label)
		raw, ok := pin["spec_json"].(string)
		if !ok {
			t.Fatalf("spec_json.%s pin has no spec_json string", label)
		}
		if pin["roundtrip_equal"] != true {
			t.Fatalf("spec_json.%s: Python round trip was not byte equal", label)
		}
		if pin["roundtrip_json"].(string) != raw {
			t.Fatalf("spec_json.%s: pinned roundtrip_json != spec_json", label)
		}
		spec, err := SpecFromJSON(raw)
		if err != nil {
			t.Fatalf("SpecFromJSON(%s): %v", label, err)
		}
		got, err := SpecJSON(spec)
		if err != nil {
			t.Fatalf("SpecJSON(%s): %v", label, err)
		}
		if got != raw {
			t.Errorf("SpecJSON(spec[%s]) =\n  %s\nPython-verified spec_json:\n  %s", label, got, raw)
		}
		// The payload keeps its decoded content (spec_json above pins its key order).
		wantJSON, err := canon.CanonicalJSON(pin["payload"])
		if err != nil {
			t.Fatalf("canonicalize pinned payload: %v", err)
		}
		payloadJSON, err := DTOValueJSON(spec.Payload)
		if err != nil {
			t.Fatalf("serialize Go payload: %v", err)
		}
		var gotPayload any
		if err := json.Unmarshal([]byte(payloadJSON), &gotPayload); err != nil {
			t.Fatalf("decode Go payload: %v", err)
		}
		gotJSON, err := canon.CanonicalJSON(gotPayload)
		if err != nil {
			t.Fatalf("canonicalize Go payload: %v", err)
		}
		if string(gotJSON) != string(wantJSON) {
			t.Errorf("spec_json.%s payload = %s; Python-verified %s", label, gotJSON, wantJSON)
		}

		// Rebuild the row from the pinned _schedule projection, then re-project it:
		// the Go DTO must be byte-identical to the owner's dict serialization.
		projection, ok := pin["projection"].(string)
		if !ok {
			t.Fatalf("spec_json.%s pin has no projection string", label)
		}
		var fields map[string]any
		if err := json.Unmarshal([]byte(projection), &fields); err != nil {
			t.Fatalf("decode projection: %v", err)
		}
		schedule, err := ProjectSchedule(&ScheduleRow{
			ScheduleID: pin["schedule_id"].(string), SpecJSON: raw,
			NextRunAt: fields["next_run_at"].(float64),
			Enabled:   boolToInt(fields["enabled"].(bool)),
			CreatedAt: fields["created_at"].(float64), UpdatedAt: fields["updated_at"].(float64),
		})
		if err != nil {
			t.Fatalf("ProjectSchedule(%s): %v", label, err)
		}
		dto, err := DTOJSON(schedule.ToObj())
		if err != nil {
			t.Fatalf("DTOJSON(%s): %v", label, err)
		}
		if dto != projection {
			t.Errorf("ProjectSchedule(%s) =\n  %s\nPython-verified:\n  %s", label, dto, projection)
		}
	}

	disabled := pinObject(t, "spec_json.disabled")
	schedule, err := ProjectSchedule(&ScheduleRow{ScheduleID: disabled["schedule_id"].(string),
		SpecJSON: `{"name":"off","handler":"h","kind":"interval","timezone_name":"UTC",` +
			`"payload":{},"read_only":false,"once_at":null,"interval_seconds":60,"cron":null,` +
			`"start_at":null,"timeout_seconds":30.0,"workspace_id":null,"principal_id":null}`,
		NextRunAt: baseTS + 60, Enabled: 0, CreatedAt: baseTS, UpdatedAt: frozenTS})
	if err != nil {
		t.Fatalf("ProjectSchedule(disabled): %v", err)
	}
	dto, err := DTOJSON(schedule.ToObj())
	if err != nil {
		t.Fatalf("DTOJSON(disabled): %v", err)
	}
	if dto != disabled["projection"].(string) {
		t.Errorf("ProjectSchedule(disabled) =\n  %s\nPython-verified:\n  %s", dto, disabled["projection"])
	}
}

// payloadProbe was replaced by an explicit payload comparison above.
func boolToInt(value bool) int64 {
	if value {
		return 1
	}
	return 0
}

func TestOccurrenceProjectionCrossLanguage(t *testing.T) {
	rows := map[string]OccurrenceRow{
		"occ_null": {OccurrenceID: "occ_null", ScheduleID: "sch_0001", ScheduledFor: baseTS + 1,
			State: "queued", Attempt: 1, CancelRequested: 0, Output: "",
			CreatedAt: baseTS, UpdatedAt: baseTS, RequestID: nil},
		"occ_full": {OccurrenceID: "occ_full", ScheduleID: "sch_0001", ScheduledFor: baseTS + 2,
			State: "succeeded", Attempt: 3, CancelRequested: 1, Output: "ok",
			ErrorCode: sp("E"), ErrorMessage: sp("m"), CreatedAt: baseTS,
			StartedAt: fp(baseTS + 10), FinishedAt: fp(baseTS + 20), UpdatedAt: baseTS,
			RequestID: sp("req_9")},
		"occ_frac": {OccurrenceID: "occ_frac", ScheduleID: "sch_0001", ScheduledFor: baseTS + 3,
			State: "running", Attempt: 1, CancelRequested: 0, Output: "",
			CreatedAt: baseTS, StartedAt: fp(baseTS + 0.5), FinishedAt: nil, UpdatedAt: baseTS,
			RequestID: sp("req_fixed")},
	}
	for name, row := range rows {
		occurrence, err := ProjectOccurrence(&row)
		if err != nil {
			t.Fatalf("ProjectOccurrence(%s): %v", name, err)
		}
		if name == "occ_null" && occurrence.CancelRequested {
			t.Errorf("ProjectOccurrence(occ_null).CancelRequested = true; Python-verified false")
		}
		if name == "occ_full" && !occurrence.CancelRequested {
			t.Errorf("ProjectOccurrence(occ_full).CancelRequested = false; Python-verified true")
		}
		got, err := OccurrenceJSON(*occurrence)
		if err != nil {
			t.Fatalf("OccurrenceJSON(%s): %v", name, err)
		}
		if want := pinStringPin(t, "occurrence_projection."+name); got != want {
			t.Errorf("OccurrenceJSON(%s) =\n  %s\nPython-verified:\n  %s", name, got, want)
		}
	}

	if occurrence, err := ProjectOccurrence(nil); occurrence != nil || err != nil {
		t.Errorf("ProjectOccurrence(nil) = %v, %v; Python-verified None", occurrence, err)
	}
	if value := pinValue(t, "occurrence_projection.none_row"); value != nil {
		t.Errorf("pin occurrence_projection.none_row = %v; Python-verified None", value)
	}

	frac := rows["occ_frac"]
	occurrence, err := ProjectOccurrence(&frac)
	if err != nil {
		t.Fatalf("ProjectOccurrence(occ_frac): %v", err)
	}
	if got, err := occurrence.ScheduledAt(); err != nil || got != pinStringPin(t, "occurrence_projection.scheduled_at_frac") {
		t.Errorf("scheduled_at_frac = %q, %v; Python-verified %v", got, err,
			pinStringPin(t, "occurrence_projection.scheduled_at_frac"))
	}
}

// pinStringPin returns a pin whose payload is a bare JSON string.
func pinStringPin(t *testing.T, name string) string {
	t.Helper()
	raw, ok := pins[name]
	if !ok {
		t.Fatalf("pin %q missing", name)
	}
	var out string
	if err := json.Unmarshal([]byte(raw), &out); err != nil {
		t.Fatalf("pin %q is not a JSON string: %v", name, err)
	}
	return out
}

func TestListSchedulesOrderCrossLanguage(t *testing.T) {
	listOrder := pinObject(t, "list_order")
	if listOrder["none_row"] != nil {
		t.Errorf("pin list_order.none_row = %v; Python-verified None", listOrder["none_row"])
	}
	// Probe assignment: a=sch_0001(created+5), b=sch_0004(+1), c=sch_0007(+5),
	// d=sch_0010(+3) — ORDER BY created_at, schedule_id.
	rows := []ScheduleRow{
		{ScheduleID: "sch_0007", SpecJSON: specJSONFor("c"), CreatedAt: baseTS + 5},
		{ScheduleID: "sch_0001", SpecJSON: specJSONFor("a"), CreatedAt: baseTS + 5},
		{ScheduleID: "sch_0010", SpecJSON: specJSONFor("d"), CreatedAt: baseTS + 3},
		{ScheduleID: "sch_0004", SpecJSON: specJSONFor("b"), CreatedAt: baseTS + 1},
	}
	schedules, err := ListSchedules(rows)
	if err != nil {
		t.Fatalf("ListSchedules: %v", err)
	}
	got := make([]any, 0, len(schedules))
	for _, schedule := range schedules {
		got = append(got, schedule.ScheduleID)
	}
	pinnedMixed := listOrder["mixed"].([]any)
	if strings.Join(toStrings(got), ",") != strings.Join(toStrings(pinnedMixed), ",") {
		t.Errorf("list_schedules order = %v; Python-verified %v", got, pinnedMixed)
	}
	pinnedCreated := toStrings(listOrder["created_at_order"].([]any))
	if strings.Join(toStrings(got), ",") != strings.Join(pinnedCreated, ",") {
		t.Errorf("list_schedules order = %v; pinned created_at order %v", got, pinnedCreated)
	}

	// Frozen-clock ties fall back to schedule_id (the probe created four
	// schedules at the same created_at).
	tied := []ScheduleRow{}
	for _, id := range toStrings(listOrder["tie_ids"].([]any)) {
		tied = append([]ScheduleRow{{ScheduleID: id, SpecJSON: specJSONFor(id), CreatedAt: baseTS}}, tied...)
	}
	schedules, err = ListSchedules(tied)
	if err != nil {
		t.Fatalf("ListSchedules(tied): %v", err)
	}
	got = got[:0]
	for _, schedule := range schedules {
		got = append(got, schedule.ScheduleID)
	}
	if strings.Join(toStrings(got), ",") != strings.Join(toStrings(listOrder["frozen_tie_order"].([]any)), ",") {
		t.Errorf("tied order = %v; Python-verified %v", got, listOrder["frozen_tie_order"])
	}
}

func toStrings(items []any) []string {
	out := make([]string, len(items))
	for i, item := range items {
		out[i] = item.(string)
	}
	return out
}

func specJSONFor(label string) string {
	return `{"name":"` + label + `","handler":"h","kind":"interval","timezone_name":"UTC",` +
		`"payload":{},"read_only":false,"once_at":null,"interval_seconds":60,"cron":null,` +
		`"start_at":null,"timeout_seconds":30.0,"workspace_id":null,"principal_id":null}`
}

func TestNotFoundGuardsCrossLanguage(t *testing.T) {
	pin := pinObject(t, "not_found")
	cases := []struct {
		key   string
		build func() error
	}{
		{"get_schedule", func() error { return ScheduleNotFound("sch_nope") }},
		{"get_occurrence", func() error { return OccurrenceNotFound("occ_nope") }},
		{"get_schedule_deleted", func() error { return ScheduleNotFound("sch_0001") }},
	}
	for _, tc := range cases {
		expected := pin[tc.key].(map[string]any)
		se := asError(t, tc.build())
		if se.Code != expected["code"] || se.Message != expected["message"] {
			t.Errorf("%s = %s/%q; Python-verified %v/%q", tc.key, se.Code, se.Message,
				expected["code"], expected["message"])
		}
		if status := se.HTTPStatus(); status != 404 {
			t.Errorf("%s HTTPStatus = %d; router maps *NOT_FOUND to 404", tc.key, status)
		}
	}
}

// specErrorInputs reproduces the probe's ScheduleSpec.from_dict matrix as JSON.
var specErrorInputs = map[string]string{
	"empty":                `{}`,
	"only_name":            `{"name":"n"}`,
	"two_missing":          `{"name":"n","handler":"h"}`,
	"three_of_four":        `{"name":"n","handler":"h","kind":"interval"}`,
	"unknown_key":          `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":60,"bogus":1}`,
	"two_unknown":          `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":60,"bogus":1,"other":2}`,
	"name_blank":           `{"name":"","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":60}`,
	"handler_null":         `{"name":"n","handler":null,"kind":"interval","timezone_name":"UTC","interval_seconds":60}`,
	"kind_bogus":           `{"name":"n","handler":"h","kind":"weekly","timezone_name":"UTC","interval_seconds":60}`,
	"tz_unknown":           `{"name":"n","handler":"h","kind":"interval","timezone_name":"Mars/Base","interval_seconds":60}`,
	"tz_null":              `{"name":"n","handler":"h","kind":"interval","timezone_name":null,"interval_seconds":60}`,
	"tz_local":             `{"name":"n","handler":"h","kind":"interval","timezone_name":"Local","interval_seconds":60}`,
	"tz_empty":             `{"name":"n","handler":"h","kind":"interval","timezone_name":"","interval_seconds":60}`,
	"once_missing_once_at": `{"name":"n","handler":"h","kind":"once","timezone_name":"UTC","interval_seconds":null}`,
	"once_null_once_at":    `{"name":"n","handler":"h","kind":"once","timezone_name":"UTC","interval_seconds":null,"once_at":null}`,
	"interval_zero":        `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":0}`,
	"interval_null":        `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":null}`,
	"interval_missing":     `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC"}`,
	"interval_str":         `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":"60"}`,
	"interval_bool":        `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":true}`,
	"interval_frac":        `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":1.5}`,
	"cron_missing":         `{"name":"n","handler":"h","kind":"cron","timezone_name":"UTC","interval_seconds":null}`,
	"cron_bogus":           `{"name":"n","handler":"h","kind":"cron","timezone_name":"UTC","interval_seconds":null,"cron":"* * *"}`,
	"cron_step_zero":       `{"name":"n","handler":"h","kind":"cron","timezone_name":"UTC","interval_seconds":null,"cron":"*/0 * * * *"}`,
	"once_at_bad":          `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":60,"once_at":"2026-13-01T00:00:00Z"}`,
	"once_at_naive":        `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":60,"once_at":"2026-01-01T00:00:00"}`,
	"start_at_bad":         `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":60,"start_at":"nope"}`,
	"timeout_zero":         `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":60,"timeout_seconds":0}`,
	"timeout_negative":     `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":60,"timeout_seconds":-1.5}`,
	"timeout_null":         `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":60,"timeout_seconds":null}`,
	"timeout_str":          `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":60,"timeout_seconds":"x"}`,
	"valid_one_second":     `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":1,"timeout_seconds":0.5}`,
	"read_only_none":       `{"name":"n","handler":"h","kind":"interval","timezone_name":"UTC","interval_seconds":60,"read_only":null}`,
}

func TestSpecFromDictErrorMatrixCrossLanguage(t *testing.T) {
	matrix := pinObject(t, "spec_errors")
	// Documented divergences (see the package doc):
	//   interval_bool / interval_frac: Python accepts (bool is int; floats compare),
	//   the typed port rejects them — asserted below instead of text-compared.
	//   once_at_bad: CPython's fromisoformat says "month must be in 1..12" while
	//   schedulerlogic.ParseTime reports its single invalid-isoformat message.
	pythonOnly := map[string]bool{"interval_bool": true, "interval_frac": true}
	divergent := map[string]string{
		"once_at_bad": "Invalid isoformat string: '2026-13-01T00:00:00Z'",
	}
	for name, input := range specErrorInputs {
		expected, ok := matrix[name].(map[string]any)
		if !ok {
			t.Fatalf("pin spec_errors[%s] = %T, want object", name, matrix[name])
		}
		spec, err := SpecFromJSON(input)
		switch {
		case pythonOnly[name]:
			// Documented divergence: Python's bool-is-int / float comparison accepts
			// these, the typed port rejects them. Assert the rejection, do not compare
			// the text.
			if err == nil {
				t.Errorf("spec_errors[%s] accepted; documented divergence says the typed port rejects it", name)
			} else {
				t.Logf("spec_errors[%s]: %v (documented divergence; Python accepted)", name, err)
			}
		case expected["ok"] == true:
			if err != nil {
				t.Errorf("SpecFromJSON(%s) = %v; Python-verified accepted", name, err)
				continue
			}
			got, err := DTOJSON(spec.ToObj())
			if err != nil {
				t.Fatalf("DTOJSON(%s): %v", name, err)
			}
			if got != expected["compact"].(string) {
				t.Errorf("SpecFromJSON(%s) compact =\n  %s\nPython-verified:\n  %s", name, got, expected["compact"])
			}
		default:
			if err == nil {
				t.Errorf("SpecFromJSON(%s) accepted; Python-verified %v", name, expected["message"])
				continue
			}
			message := err.Error()
			if wantDivergent := divergent[name]; wantDivergent != "" {
				if message != wantDivergent {
					t.Errorf("SpecFromJSON(%s) = %q; documented divergence text %q (Python %q)",
						name, message, wantDivergent, expected["message"])
				}
				continue
			}
			if message != expected["message"] {
				t.Errorf("SpecFromJSON(%s) = %q; Python-verified %q", name, message, expected["message"])
			}
		}
	}
	if len(matrix) != len(specErrorInputs) {
		t.Errorf("pin spec_errors has %d entries, test reproduces %d; keep them in sync",
			len(matrix), len(specErrorInputs))
	}
}

func TestSpecFromJSONRejectsNonObject(t *testing.T) {
	for _, input := range []string{`[]`, `"x"`, `5`, `null`} {
		if _, err := SpecFromJSON(input); err == nil {
			t.Errorf("SpecFromJSON(%q) accepted; Python **kwargs rejects a non-mapping", input)
		}
	}
}

func dueSpec(name, kind string) Spec {
	spec := DefaultSpec(name, "h", kind, "UTC")
	switch kind {
	case "interval":
		spec.IntervalSeconds = ip(60)
	case "once":
		onceAt, err := schedulerlogic.ISOTime(baseTS)
		if err != nil {
			panic(err)
		}
		spec.OnceAt = sp(onceAt)
	}
	return spec
}

type dueSource struct {
	next      int
	lookupFor map[string]float64
}

func (d *dueSource) Existing(scheduleID string, latest float64) *schedulerstore.Occurrence {
	if d.lookupFor == nil {
		d.lookupFor = map[string]float64{}
	}
	d.lookupFor[scheduleID] = latest
	return nil
}

func (d *dueSource) NewIDs(string) (string, string) {
	d.next++
	return fmt.Sprintf("occ_%04d", d.next), fmt.Sprintf("req_%04d", d.next)
}

func TestPlanDueCrossLanguage(t *testing.T) {
	// The probe's five schedules in list_schedules order (created_at ties broken by
	// schedule_id: sch_0001 ro, sch_0004 side, sch_0007 future, sch_0010 off,
	// sch_0015 once).
	ro := dueSpec("ro", "interval")
	ro.ReadOnly = bp(true)
	schedules := []Schedule{
		{ScheduleID: "sch_0001", Spec: ro, NextRunAt: baseTS + 60, Enabled: true, CreatedAt: baseTS},
		{ScheduleID: "sch_0004", Spec: dueSpec("side", "interval"), NextRunAt: baseTS + 60, Enabled: true, CreatedAt: baseTS},
		{ScheduleID: "sch_0007", Spec: dueSpec("future", "interval"), NextRunAt: baseTS + 280, Enabled: true, CreatedAt: baseTS},
		{ScheduleID: "sch_0010", Spec: dueSpec("off", "interval"), NextRunAt: baseTS + 60, Enabled: false, CreatedAt: baseTS},
		{ScheduleID: "sch_0015", Spec: dueSpec("once", "once"), NextRunAt: baseTS, Enabled: true, CreatedAt: baseTS},
	}
	pin := pinObject(t, "due_selection")
	for _, scenario := range []string{"poll", "recovery"} {
		expected := pin[scenario].(map[string]any)
		source := &dueSource{}
		items, err := PlanDue(schedules, baseTS+180, scenario == "recovery", source)
		if err != nil {
			t.Fatalf("PlanDue(%s): %v", scenario, err)
		}
		planned := make([]any, 0, len(items))
		eventTypes := make([]any, 0, len(items))
		for _, item := range items {
			occurrence := item.Result.Occurrence
			scheduledAt, err := occurrence.ScheduledAt()
			if err != nil {
				t.Fatalf("PlanDue(%s) scheduled_at: %v", scenario, err)
			}
			planned = append(planned, map[string]any{
				"schedule_id":              item.ScheduleID,
				"name":                     item.Name,
				"due_count":                item.Result.DueCount,
				"coalesced":                item.Result.Coalesced,
				"automatic_backfill":       item.Result.AutomaticBackfill,
				"occurrence_state":         occurrence.State,
				"occurrence_scheduled_at":  scheduledAt,
				"occurrence_error_code":    nilIfStr(occurrence.ErrorCode),
				"occurrence_error_message": nilIfStr(occurrence.ErrorMessage),
				"next_run_at": map[string]any{
					"infinite": math.IsInf(item.Result.NextRunAt, 0),
					"iso":      nextRunISOOrNil(item.Result.NextRunAt),
					"value":    nextRunValue(item.Result.NextRunAt),
				},
			})
			if item.Result.Event != nil {
				eventTypes = append(eventTypes, item.Result.Event.Type)
			}
		}
		// The existing-row lookup binds the due_plan LATEST timestamp (pinned through
		// the owner's occurrence scheduled_at = 2026-01-01T00:03:00Z for the interval
		// schedules and 00:00:00Z for the once schedule), not next_run_at.
		if wantLatest := map[string]float64{
			"sch_0001": baseTS + 180, "sch_0004": baseTS + 180, "sch_0015": baseTS,
		}; len(source.lookupFor) != len(wantLatest) {
			t.Errorf("existing lookups = %v; want one per planned schedule %v", source.lookupFor, wantLatest)
		} else {
			for scheduleID, want := range wantLatest {
				if got := source.lookupFor[scheduleID]; got != want {
					t.Errorf("Existing(%s) latest = %v; due_plan latest %v", scheduleID, got, want)
				}
			}
		}
		got := map[string]any{"order": names(schedules), "planned": planned}
		skip := []any{}
		for _, name := range []string{"future", "off"} {
			found := false
			for _, item := range items {
				if item.Name == name {
					found = true
				}
			}
			if !found {
				skip = append(skip, name)
			}
		}
		got["skip_names"] = skip
		want := map[string]any{"order": expected["order"], "planned": expected["planned"], "skip_names": expected["skip_names"]}
		wantJSON, err := canon.CanonicalJSON(want)
		if err != nil {
			t.Fatalf("canonicalize pin %s: %v", scenario, err)
		}
		gotJSON, err := canon.CanonicalJSON(got)
		if err != nil {
			t.Fatalf("canonicalize %s: %v", scenario, err)
		}
		if string(gotJSON) != string(wantJSON) {
			t.Errorf("PlanDue(%s) =\n  %s\nPython-verified:\n  %s", scenario, gotJSON, wantJSON)
		}
		// The owner's events already recorded when the schedules were created are
		// not part of this pass; its tail must be exactly the events PlanDue emits.
		pinnedEvents := expected["event_types"].([]any)
		tail := pinnedEvents[len(pinnedEvents)-len(eventTypes):]
		if strings.Join(toStrings(tail), ",") != strings.Join(toStrings(eventTypes), ",") {
			t.Errorf("PlanDue(%s) events = %v; Python-verified tail %v", scenario, eventTypes, tail)
		}
	}

	limits := pin["limits"].([]any)
	for _, raw := range limits {
		entry := raw.(map[string]any)
		active := int(entry["active"].(float64))
		want := int(entry["limit"].(float64))
		if got := DispatchLimit(active, 4); got != want {
			t.Errorf("DispatchLimit(%d, 4) = %d; Python-verified %d", active, got, want)
		}
	}
}

func names(schedules []Schedule) []any {
	out := make([]any, len(schedules))
	for i, schedule := range schedules {
		out[i] = schedule.Spec.Name
	}
	return out
}

func nextRunValue(value float64) any {
	if math.IsInf(value, 0) {
		return nil
	}
	return value
}

func nextRunISOOrNil(value float64) any {
	if math.IsInf(value, 0) {
		return nil
	}
	iso, err := schedulerlogic.ISOTime(value)
	if err != nil {
		return nil
	}
	return iso
}

// PlanDue aborts the pass on the first error (the owner lets the exception
// escape, so later schedules are never visited while earlier writes stay).
func TestPlanDueAbortsOnFirstError(t *testing.T) {
	bomb := dueSpec("bomb", "cron")
	bomb.Cron = sp("* * * * *")
	schedules := []Schedule{
		{ScheduleID: "sch_1", Spec: dueSpec("ok", "interval"), NextRunAt: baseTS, Enabled: true},
		{ScheduleID: "sch_2", Spec: bomb, NextRunAt: baseTS, Enabled: true},
		{ScheduleID: "sch_3", Spec: dueSpec("later", "interval"), NextRunAt: baseTS, Enabled: true},
	}
	source := &dueSource{}
	items, err := PlanDue(schedules, baseTS+10_000_000, false, source)
	if err == nil {
		t.Fatalf("PlanDue error = nil; Python-verified MISSED_RANGE_TOO_LARGE")
	}
	se := asError(t, err)
	if se.Code != "MISSED_RANGE_TOO_LARGE" {
		t.Errorf("code = %q; Python-verified MISSED_RANGE_TOO_LARGE", se.Code)
	}
	if len(items) != 1 || items[0].ScheduleID != "sch_1" {
		t.Errorf("partial items = %v; the first schedule is planned before the failure", items)
	}
	if source.next != 1 {
		// The failing schedule raises in the pre-pass due_plan, before any id is drawn
		// (Python: enqueue_due raises before new_id).
		t.Errorf("source.NewIDs calls = %d; the pass stops at the second schedule", source.next)
	}
}

func TestBoardCrossLanguage(t *testing.T) {
	pin := pinObject(t, "board")
	schedules := []Schedule{
		{ScheduleID: "sch_0001", Spec: readOnlyInterval("间隔"), NextRunAt: baseTS + 60,
			Enabled: true, CreatedAt: baseTS, UpdatedAt: baseTS},
		{ScheduleID: "sch_0004", Spec: onceSpec(), NextRunAt: math.Inf(1), Enabled: true,
			CreatedAt: baseTS, UpdatedAt: baseTS + 100},
	}
	occurrences := []schedulerstore.Occurrence{
		{OccurrenceID: "occ_0007", ScheduleID: "sch_0004", ScheduledFor: baseTS + 7, State: "queued",
			Attempt: 1, CreatedAt: baseTS + 100, UpdatedAt: baseTS + 100, RequestID: sp("req_0008")},
		{OccurrenceID: "occ_c", ScheduleID: "sch_0004", ScheduledFor: baseTS + 4, State: "running",
			Attempt: 1, CreatedAt: baseTS, StartedAt: fp(baseTS + 5), UpdatedAt: baseTS,
			RequestID: sp("req_fixed")},
		{OccurrenceID: "occ_b", ScheduleID: "sch_0001", ScheduledFor: baseTS + 2, State: "failed",
			Attempt: 2, CreatedAt: baseTS, FinishedAt: fp(baseTS + 3), UpdatedAt: baseTS,
			ErrorCode: sp("JOB_FAILED"), ErrorMessage: sp("boom"), RequestID: sp("req_fixed")},
		{OccurrenceID: "occ_a", ScheduleID: "sch_0001", ScheduledFor: baseTS + 1, State: "queued",
			Attempt: 1, CreatedAt: baseTS, UpdatedAt: baseTS},
	}
	obj, err := Board(schedules, occurrences, 200)
	if err != nil {
		t.Fatalf("Board: %v", err)
	}
	got, err := DTOJSON(obj)
	if err != nil {
		t.Fatalf("DTOJSON(board): %v", err)
	}
	if got != pin["board"].(string) {
		t.Errorf("Board =\n  %s\nPython-verified:\n  %s", got, pin["board"])
	}

	counts, err := CountStates(occurrences)
	if err != nil {
		t.Fatalf("CountStates: %v", err)
	}
	countJSON, err := DTOJSON(counts)
	if err != nil {
		t.Fatalf("DTOJSON(counts): %v", err)
	}
	if countJSON != pin["counts"].(string) {
		t.Errorf("CountStates = %s; Python-verified %s", countJSON, pin["counts"])
	}

	if pin["next_run_infinite"] != true || pin["next_run_once_is_none"] != true {
		t.Fatalf("pin sanity: board must render +inf next_run_at as null")
	}
	if got := firstKeys(obj); strings.Join(got, ",") != "schedules,occurrences,counts" {
		t.Errorf("board keys = %v; Python-verified [schedules occurrences counts]", got)
	}
	scheduleTObj := obj[0].Value.([]any)[0].(runevents.Obj)
	if got := firstKeys(scheduleTObj); strings.Join(got, ",") !=
		strings.Join(toStrings(pin["schedule_keys"].([]any)), ",") {
		t.Errorf("board schedule keys = %v; Python-verified %v", got, pin["schedule_keys"])
	}
	occurrenceTObj := obj[1].Value.([]any)[0].(runevents.Obj)
	if got := firstKeys(occurrenceTObj); strings.Join(got, ",") !=
		strings.Join(toStrings(pin["occurrence_keys"].([]any)), ",") {
		t.Errorf("board occurrence keys = %v; Python-verified %v", got, pin["occurrence_keys"])
	}
}

func readOnlyInterval(name string) Spec {
	spec := dueSpec(name, "interval")
	spec.ReadOnly = bp(true)
	return spec
}

// onceSpec is the pinned once schedule (dataclass defaults: payload {}, timeout
// 30.0, read_only false).
func onceSpec() Spec {
	spec := DefaultSpec("once", "h", "once", "UTC")
	spec.OnceAt = sp("2026-01-01T00:00:00Z")
	return spec
}

func firstKeys(obj runevents.Obj) []string {
	out := make([]string, len(obj))
	for i, field := range obj {
		out[i] = field.Key
	}
	return out
}

func TestBoardLimitGuardCrossLanguage(t *testing.T) {
	// board() passes its limit into list_occurrences, whose 1..1000 guard lives in
	// schedulerstore (reused, not duplicated here).
	schedules := []Schedule{{ScheduleID: "s", Spec: readOnlyInterval("n"), Enabled: true}}
	occurrences := []schedulerstore.Occurrence{
		{OccurrenceID: "a", ScheduleID: "s", ScheduledFor: baseTS + 1, State: "queued", Attempt: 1},
		{OccurrenceID: "b", ScheduleID: "s", ScheduledFor: baseTS + 2, State: "queued", Attempt: 1},
	}
	obj, err := Board(schedules, occurrences, 1)
	if err != nil {
		t.Fatalf("Board(limit=1): %v", err)
	}
	for _, field := range obj {
		if field.Key != "occurrences" {
			continue
		}
		if len(field.Value.([]any)) != 1 {
			t.Errorf("Board(limit=1) occurrences = %d; list_occurrences LIMIT 1", len(field.Value.([]any)))
		}
	}
	if _, err := Board(schedules, occurrences, 0); err == nil {
		t.Error("Board(limit=0) accepted; Python ValueError limit must be between 1 and 1000")
	}
	if _, err := Board(schedules, occurrences, 1001); err == nil {
		t.Error("Board(limit=1001) accepted; Python ValueError limit must be between 1 and 1000")
	}
}

func TestHealthCrossLanguage(t *testing.T) {
	pin := pinObject(t, "health")
	pairs := make([]StateCount, 0, 4)
	for _, raw := range pin["pairs"].([]any) {
		pair := raw.([]any)
		pairs = append(pairs, StateCount{State: pair[0].(string), Count: int64(pair[1].(float64))})
	}
	got, err := DTOJSON(Health(1, pairs, 1))
	if err != nil {
		t.Fatalf("DTOJSON(health): %v", err)
	}
	if got != pin["health"].(string) {
		t.Errorf("Health = %s; Python-verified %s", got, pin["health"])
	}
	if strings.Join(toStrings(pin["keys"].([]any)), ",") !=
		"ok,schema_version,schedules,occurrences,outbox_pending" {
		t.Errorf("pinned health key order = %v", pin["keys"])
	}
}

func TestRecoverySelectionCrossLanguage(t *testing.T) {
	pin := pinObject(t, "recovery_selection")
	rows := []schedulerstore.Occurrence{}
	for _, id := range toStrings(pin["running_roworder"].([]any)) {
		rows = append(rows, schedulerstore.Occurrence{OccurrenceID: id, ScheduleID: "sch_1",
			ScheduledFor: baseTS, State: schedulerstore.Running, Attempt: 1,
			CreatedAt: baseTS, UpdatedAt: baseTS})
	}
	rows = append(rows, schedulerstore.Occurrence{OccurrenceID: "occ_q", ScheduleID: "sch_1",
		ScheduledFor: baseTS + 5, State: schedulerstore.Queued, Attempt: 1})
	ids, events := RecoverSelection(rows, frozenTS)
	if strings.Join(ids, ",") != strings.Join(toStrings(pin["recovered"].([]any)), ",") {
		t.Errorf("recover_running ids = %v; Python-verified %v", ids, pin["recovered"])
	}
	if len(events) != len(ids) {
		t.Errorf("recover_running events = %d; one per interrupted row (%d)", len(events), len(ids))
	}
	for _, event := range events {
		if event == nil || event.Type != "schedule.occurrence.interrupted" {
			t.Errorf("recover_running event = %v; Python-verified occurrence.interrupted", event)
		}
	}
	if rows[len(rows)-1].State != schedulerstore.Queued {
		t.Errorf("queued row was touched by recover_running: %+v", rows[len(rows)-1])
	}

	// cancel_missed_queued_side_effects: SELECT ... ORDER BY scheduled_for, then the
	// per-row decision stays in schedulerstore.
	queued := []schedulerstore.Occurrence{
		{OccurrenceID: "occ_m3", ScheduleID: "side", ScheduledFor: baseTS + 30, State: schedulerstore.Queued},
		{OccurrenceID: "occ_m2", ScheduleID: "side", ScheduledFor: baseTS + 20, State: schedulerstore.Queued},
		{OccurrenceID: "occ_m1", ScheduleID: "ro", ScheduledFor: baseTS + 10, State: schedulerstore.Queued},
		{OccurrenceID: "occ_m2b", ScheduleID: "ro", ScheduledFor: baseTS + 20, State: schedulerstore.Queued},
	}
	ordered := MissedQueuedOrder(queued)
	orderedIDs := make([]string, len(ordered))
	for i, occurrence := range ordered {
		orderedIDs[i] = occurrence.OccurrenceID
	}
	if strings.Join(orderedIDs, ",") != strings.Join(toStrings(pin["queued_scheduled_order"].([]any)), ",") {
		t.Errorf("missed-queued order = %v; Python-verified %v", orderedIDs, pin["queued_scheduled_order"])
	}
	cancelled := []string{}
	eventTypes := []string{}
	for i := range ordered {
		readOnly := ordered[i].ScheduleID == "ro"
		changed, event := schedulerstore.CancelMissedQueued(&ordered[i], false, readOnly, frozenTS)
		if changed {
			cancelled = append(cancelled, ordered[i].OccurrenceID)
			eventTypes = append(eventTypes, event.Type)
		}
	}
	if strings.Join(cancelled, ",") != strings.Join(toStrings(pin["cancelled"].([]any)), ",") {
		t.Errorf("cancelled = %v; Python-verified %v", cancelled, pin["cancelled"])
	}
	for _, eventType := range eventTypes {
		if eventType != "schedule.occurrence.cancelled" {
			t.Errorf("missed-queued event = %q; Python-verified schedule.occurrence.cancelled", eventType)
		}
	}
}

func TestEventDTOCrossLanguage(t *testing.T) {
	pin := pinObject(t, "event_dto")
	envelope := pin["event"].(string)
	decoded, err := EventDTO(envelope)
	if err != nil {
		t.Fatalf("EventDTO: %v", err)
	}
	var want map[string]any
	if err := json.Unmarshal([]byte(envelope), &want); err != nil {
		t.Fatalf("decode pinned event: %v", err)
	}
	wantJSON, err := canon.CanonicalJSON(want)
	if err != nil {
		t.Fatalf("canonicalize pinned event: %v", err)
	}
	gotJSON, err := canon.CanonicalJSON(decoded)
	if err != nil {
		t.Fatalf("canonicalize EventDTO: %v", err)
	}
	if string(gotJSON) != string(wantJSON) {
		t.Errorf("EventDTO =\n  %s\nPython-verified:\n  %s", gotJSON, wantJSON)
	}
	keys := make([]string, 0, len(decoded))
	for key := range decoded {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	pinnedKeys := toStrings(pin["keys"].([]any))
	sort.Strings(pinnedKeys)
	if strings.Join(keys, ",") != strings.Join(pinnedKeys, ",") {
		t.Errorf("EventDTO keys = %v; Python-verified %v", keys, pinnedKeys)
	}
	if pin["raw_has_unicode_escape"] != true {
		t.Errorf("pinned storage envelope must use ensure_ascii escapes (\\uXXXX)")
	}
	if _, err := EventDTO(`{"broken":`); err == nil {
		t.Error("EventDTO accepted malformed JSON; json.loads raises JSONDecodeError")
	}
}

// TestPinsConsumed keeps the generated pin file honest: every probe case must be
// read by a test above.
func TestPinsConsumed(t *testing.T) {
	consumed := map[string]bool{
		"python": true, "base": true, "columns": true,
		"spec_json.interval": true, "spec_json.once": true, "spec_json.cron": true,
		"spec_json.disabled":             true,
		"occurrence_projection.occ_null": true, "occurrence_projection.occ_full": true,
		"occurrence_projection.occ_frac": true, "occurrence_projection.scheduled_at_frac": true,
		"occurrence_projection.none_row": true,
		"list_order":                     true, "not_found": true, "spec_errors": true, "due_selection": true,
		"board": true, "health": true, "recovery_selection": true, "event_dto": true,
	}
	for name := range pins {
		if !consumed[name] {
			t.Errorf("pin %q is not consumed by any test", name)
		}
	}
}
