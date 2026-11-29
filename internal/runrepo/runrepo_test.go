package runrepo

// Cross-language alignment: every expected value in this file is a literal pin
// produced by running the REAL services/run/repository.py on CPython 3.12.10
// (win32) from the repo root via internal/runrepo/testdata/probe_runrepo.py
// (output captured in testdata/probe_runrepo.out.jsonl; two consecutive runs
// byte-match). No owner source file is modified: the probe runs a real
// RunRepository on a throwaway SQLite file with repository.time frozen to
// 1767323045.123 and ids supplied through the spec.
//
// Pins in pins_test.go are the probe's `out` objects verbatim (sorted keys).
// Order-sensitive payloads are pinned as the exact compact JSON bytes and
// compared against runevents.EncodeJSON of the Go projection.
//
// Mirrored quirks pinned here (documented in the package doc, not "fixed"):
// _run_dict's pop-then-append key order leaves the raw error_json column in the
// DTO next to the decoded `error`; a truthy error_json of "null" decodes to None;
// list_runs' ORDER BY created_at has no tiebreaker; run_counts' GROUP BY order is
// a temp-sorter artifact; save_checkpoint stores SQL NULL for a falsy
// pending_tool ({} and None alike) while a stored "null" also projects to None;
// the two token limits are skipped when the parent budget has no such key yet the
// child's token values are still reserved; and a wanted 0 is rejected when the
// remaining budget is negative.

import (
	"encoding/json"
	"reflect"
	"testing"

	"atlas/internal/runevents"
)

// probePins assembles the generated flat (case, out) list into a lookup map.
var probePins = func() map[string]string {
	pins := make(map[string]string, len(probePinList)/2)
	for index := 0; index+1 < len(probePinList); index += 2 {
		pins[probePinList[index]] = probePinList[index+1]
	}
	return pins
}()

func decodePin(t *testing.T, name string, target any) {
	t.Helper()
	raw, ok := probePins[name]
	if !ok {
		t.Fatalf("no probe pin for case %q", name)
	}
	if err := json.Unmarshal([]byte(raw), target); err != nil {
		t.Fatalf("probe pin %q does not decode: %v", name, err)
	}
}

func strPtr(value string) *string   { return &value }
func f64Ptr(value float64) *float64 { return &value }
func i64Ptr(value int64) *int64     { return &value }

const (
	probeFrozenTS     = 1767323045.123
	probeSessionID    = "s_0123456789ab"
	probeDeadline     = "2026-01-02T03:04:05.123Z"
	probeMaxElapsedMS = 60000
)

// probeBudgetJSON is the fixture spec budget (mk_spec's default mapping order).
func probeBudgetJSON(withTokens bool) runevents.Obj {
	budget := runevents.Obj{
		{Key: "deadline_at", Value: probeDeadline},
		{Key: "max_elapsed_ms", Value: int64(probeMaxElapsedMS)},
		{Key: "max_steps", Value: int64(10)},
		{Key: "max_tool_calls", Value: int64(5)},
	}
	if withTokens {
		budget = append(budget,
			runevents.Field{Key: "max_input_tokens", Value: int64(100)},
			runevents.Field{Key: "max_output_tokens", Value: int64(50)},
		)
	}
	return budget
}

// probeSpecJSON rebuilds mk_spec's spec mapping exactly (order included) and
// encodes it compactly; ProjectRun only depends on the decoded value, so the
// input byte formatting is irrelevant.
func probeSpecJSON(t *testing.T, runID, workspaceID, principalID string, parent *string, withTokens bool) string {
	t.Helper()
	spec := runevents.Obj{
		{Key: "run_id", Value: runID},
		{Key: "session_id", Value: probeSessionID},
		{Key: "workspace_id", Value: workspaceID},
		{Key: "principal", Value: runevents.Obj{
			{Key: "principal_id", Value: principalID},
			{Key: "scopes", Value: []any{"run:write", "run:read"}},
		}},
		{Key: "budget", Value: probeBudgetJSON(withTokens)},
		{Key: "messages", Value: []any{runevents.Obj{
			{Key: "role", Value: "user"},
			{Key: "content", Value: "hi"},
		}}},
		{Key: "idempotency_key", Value: "idem-" + runID},
	}
	if parent != nil {
		spec = append(spec, runevents.Field{Key: "parent_run_id", Value: *parent})
	}
	encoded, err := runevents.EncodeJSON(spec)
	if err != nil {
		t.Fatalf("encode spec: %v", err)
	}
	return encoded
}

func freshRow(t *testing.T) RunRow {
	t.Helper()
	return RunRow{
		RunID:         "run_fresh",
		SessionID:     probeSessionID,
		WorkspaceID:   "ws_a",
		PrincipalID:   "p_a",
		State:         "queued",
		SpecJSON:      probeSpecJSON(t, "run_fresh", "ws_a", "p_a", nil, true),
		Attempt:       1,
		RecoveryJSON:  `{"resumable": false, "checkpoint_seq": 0, "reason": null}`,
		CreatedAt:     probeFrozenTS,
		ReservedJSON:  "{}",
		ArtifactsJSON: "[]",
	}
}

// ------------------------------------------------------- run row -> DTO pins

type projectPin struct {
	Payload string   `json:"payload"`
	Keys    []string `json:"keys"`
}

func TestProjectRunFreshCrossLanguage(t *testing.T) {
	var pin struct {
		projectPin
		CancelRequested bool           `json:"cancel_requested"`
		ErrorIsNone     bool           `json:"error_is_none"`
		ErrorJSON       *string        `json:"error_json"`
		Artifacts       []any          `json:"artifacts"`
		Reserved        map[string]any `json:"reserved"`
		Recovery        map[string]any `json:"recovery"`
		SpecKeys        []string       `json:"spec_keys"`
		ClockCalls      int            `json:"clock_calls"`
	}
	decodePin(t, "project/fresh", &pin)
	row := freshRow(t)
	encoded, err := EncodeRun(row)
	if err != nil {
		t.Fatalf("encode: %v", err)
	}
	if encoded != pin.Payload {
		t.Errorf("Go   %s\nPython %s", encoded, pin.Payload)
	}
	projected, err := ProjectRun(row)
	if err != nil {
		t.Fatalf("project: %v", err)
	}
	if got := projected.Keys(); !reflect.DeepEqual(got, pin.Keys) {
		t.Errorf("key order %v\nPython %v", got, pin.Keys)
	}
	if pin.CancelRequested {
		t.Error("pinned cancel_requested must be bool(0) = false")
	}
	if !pin.ErrorIsNone || pin.ErrorJSON != nil {
		t.Error("a NULL error_json projects to None")
	}
	if got := pin.Artifacts; len(got) != 0 {
		t.Errorf("pinned artifacts %v, want []", got)
	}
	if got := pin.Recovery["resumable"]; got != false {
		t.Errorf("pinned recovery.resumable %v", got)
	}
	if pin.ClockCalls != 1 { // create_run reads time.time() exactly once
		t.Errorf("pinned create_run clock calls = %d, want 1", pin.ClockCalls)
	}
	if got := pin.SpecKeys; !reflect.DeepEqual(got, []string{
		"run_id", "session_id", "workspace_id", "principal", "budget", "messages", "idempotency_key",
	}) {
		t.Errorf("pinned spec key order %v", got)
	}
}

func TestProjectRunFullCrossLanguage(t *testing.T) {
	var pin struct {
		projectPin
		ErrorJSON      string         `json:"error_json"`
		Error          map[string]any `json:"error"`
		CancelRequest  bool           `json:"cancel_requested"`
		CancelReason   string         `json:"cancel_reason"`
		ArtifactsCount int            `json:"artifacts_count"`
		ArtifactsFirst map[string]any `json:"artifacts_first"`
		ReservedKeys   []string       `json:"reserved_keys"`
		Recovery       map[string]any `json:"recovery"`
		State          string         `json:"state"`
		ParentRunID    string         `json:"parent_run_id"`
		StartedAt      float64        `json:"started_at"`
		FinishedAt     float64        `json:"finished_at"`
	}
	decodePin(t, "project/full", &pin)
	parent := "run_p"
	row := RunRow{
		RunID:           "run_full",
		ParentRunID:     &parent,
		SessionID:       probeSessionID,
		WorkspaceID:     "ws_b",
		PrincipalID:     "p_b",
		State:           "failed",
		SpecJSON:        probeSpecJSON(t, "run_full", "ws_b", "p_b", &parent, true),
		Attempt:         2,
		Steps:           3,
		ToolCalls:       4,
		InputTokens:     120,
		OutputTokens:    80,
		ReasoningTokens: 11,
		CostMicroUSD:    1234,
		OutputContent:   "done",
		OutputReasoning: strPtr("thinking"),
		ArtifactsJSON:   `[{"artifact_id": "art_1", "kind": "docx", "size": 10}, {"artifact_id": "art_2"}]`,
		ErrorJSON:       strPtr(`{"code": "INTERNAL", "message": "boom", "retryable": false}`),
		RecoveryJSON:    `{"resumable": true, "checkpoint_seq": 2, "reason": "interrupted_by_restart"}`,
		CheckpointSeq:   2,
		LastSeq:         7,
		CreatedAt:       1767323045.5,
		StartedAt:       f64Ptr(1767323046.25),
		FinishedAt:      f64Ptr(1767323047.75),
		CancelRequested: 2, // bool(2) -> true
		CancelReason:    strPtr("user asked"),
		ReservedJSON:    `{"max_steps": 2, "max_tool_calls": 1}`,
	}
	encoded, err := EncodeRun(row)
	if err != nil {
		t.Fatalf("encode: %v", err)
	}
	if encoded != pin.Payload {
		t.Errorf("Go   %s\nPython %s", encoded, pin.Payload)
	}
	projected, err := ProjectRun(row)
	if err != nil {
		t.Fatalf("project: %v", err)
	}
	if got := projected.Keys(); !reflect.DeepEqual(got, pin.Keys) {
		t.Errorf("key order %v\nPython %v", got, pin.Keys)
	}
	// The raw column stays in the DTO (Python never pops error_json) AND the
	// decoded value is appended as `error` after `spec`.
	if rawError, ok := projected.Get("error_json"); !ok || rawError != pin.ErrorJSON {
		t.Errorf("error_json = %v, want the raw column %q", rawError, pin.ErrorJSON)
	}
	if decoded, ok := projected.Get("error"); !ok {
		t.Error("error missing from the DTO")
	} else if encodedError, err := runevents.EncodeJSON(decoded); err != nil || encodedError != mustEncode(t, pin.Error) {
		t.Errorf("decoded error = %v (%v), Python %v", encodedError, err, pin.Error)
	}
	if !pin.CancelRequest || pin.CancelReason != "user asked" {
		t.Errorf("pinned cancel %v/%q", pin.CancelRequest, pin.CancelReason)
	}
	if pin.ArtifactsCount != 2 || pin.ArtifactsFirst["artifact_id"] != "art_1" {
		t.Errorf("pinned artifacts %d/%v", pin.ArtifactsCount, pin.ArtifactsFirst)
	}
	if !reflect.DeepEqual(pin.ReservedKeys, []string{"max_steps", "max_tool_calls"}) {
		t.Errorf("pinned reserved keys %v", pin.ReservedKeys)
	}
	if pin.Recovery["reason"] != "interrupted_by_restart" || pin.State != "failed" {
		t.Errorf("pinned recovery/state %v/%q", pin.Recovery, pin.State)
	}
	if pin.ParentRunID != parent || pin.StartedAt != 1767323046.25 || pin.FinishedAt != 1767323047.75 {
		t.Errorf("pinned parent/times %q/%v/%v", pin.ParentRunID, pin.StartedAt, pin.FinishedAt)
	}
}

func mustEncode(t *testing.T, value any) string {
	t.Helper()
	encoded, err := runevents.EncodeJSON(value)
	if err != nil {
		t.Fatalf("encode: %v", err)
	}
	return encoded
}

func TestProjectRunErrorShapesCrossLanguage(t *testing.T) {
	var pin map[string]struct {
		ErrorJSON   string `json:"error_json"`
		Error       any    `json:"error"`
		ErrorIsNone bool   `json:"error_is_none"`
	}
	decodePin(t, "project/error_shapes", &pin)
	for label, expected := range pin {
		row := freshRow(t)
		row.ErrorJSON = strPtr(expected.ErrorJSON)
		projected, err := ProjectRun(row)
		if err != nil {
			t.Fatalf("%s: project: %v", label, err)
		}
		value, _ := projected.Get("error")
		if (value == nil) != expected.ErrorIsNone {
			t.Errorf("%s: error = %v, Python error_is_none %v", label, value, expected.ErrorIsNone)
		}
		// A falsy column ("") and a literal "null" both decode to None; the raw
		// text still appears in error_json.
		rawValue, _ := projected.Get("error_json")
		if rawValue != expected.ErrorJSON {
			t.Errorf("%s: error_json = %v, Python %q", label, rawValue, expected.ErrorJSON)
		}
	}
}

func TestProjectRunSpecShapesCrossLanguage(t *testing.T) {
	var pin map[string]struct {
		Payload     string `json:"payload"`
		Raised      string `json:"raised"`
		Message     string `json:"message"`
		Spec        any    `json:"spec"`
		ValueIsNone bool   `json:"value_is_none"`
	}
	decodePin(t, "project/spec_shapes", &pin)

	// spec_json='null' -> spec None (the rest of the DTO is unchanged).
	row := freshRow(t)
	row.RunID = "run_spec_null"
	row.SpecJSON = "null"
	encoded, err := EncodeRun(row)
	if err != nil {
		t.Fatalf("null spec: %v", err)
	}
	if want := pin["null"]; encoded != want.Payload {
		t.Errorf("spec null: Go %s\nPython %s", encoded, want.Payload)
	}
	// spec_json='42' -> spec 42 (json.loads accepts any JSON value).
	row = freshRow(t)
	row.RunID = "run_spec_scalar"
	row.SpecJSON = "42"
	encoded, err = EncodeRun(row)
	if err != nil {
		t.Fatalf("scalar spec: %v", err)
	}
	if want := pin["scalar"]; encoded != want.Payload {
		t.Errorf("spec scalar: Go %s\nPython %s", encoded, want.Payload)
	}
	// spec_json='not json' -> Python lets json.JSONDecodeError escape get_run; Go
	// reports its own decoder text (the CPython message is not a contract string,
	// so only "an error is returned" is asserted).
	row = freshRow(t)
	row.RunID = "run_spec_broken"
	row.SpecJSON = "not json"
	if _, err := ProjectRun(row); err == nil {
		t.Errorf("broken spec must error like Python %s: %q", pin["broken"].Raised, pin["broken"].Message)
	}
	// The missing-row case (get_run -> None) has no ProjectRun input; the service
	// layer keeps the nil check.
	if !pin["missing"].ValueIsNone {
		t.Error("pinned get_run(missing) must be None")
	}
}

// --------------------------------------------------------- list ordering pins

func TestListRunsCrossLanguage(t *testing.T) {
	var pin struct {
		All                []string           `json:"all"`
		WorkspaceA         []string           `json:"workspace_a"`
		WorkspaceB         []string           `json:"workspace_b"`
		WorkspaceMissing   []string           `json:"workspace_missing"`
		ChildrenOfC        []string           `json:"children_of_c"`
		ChildrenOfAbsent   []string           `json:"children_of_absent"`
		BothFilters        []string           `json:"both_filters"`
		BothFiltersNoMatch []string           `json:"both_filters_no_match"`
		CreatedAt          map[string]float64 `json:"created_at"`
	}
	decodePin(t, "list/ordering", &pin)

	parent := "run_c"
	// Creation order (rowid) is c, a, b, d, e; created_at forces the sort order
	// and d/e tie (SQLite returned them in insertion order for this fixture).
	runs := []RunRow{
		{RunID: "run_c", WorkspaceID: "ws_a", CreatedAt: 200.0},
		{RunID: "run_a", WorkspaceID: "ws_a", CreatedAt: 100.0},
		{RunID: "run_b", WorkspaceID: "ws_b", CreatedAt: 300.0},
		{RunID: "run_d", WorkspaceID: "ws_b", ParentRunID: &parent, CreatedAt: 400.0},
		{RunID: "run_e", WorkspaceID: "ws_a", ParentRunID: &parent, CreatedAt: 400.0},
	}
	ids := func(rows []RunRow) []string {
		out := make([]string, len(rows))
		for index, row := range rows {
			out[index] = row.RunID
		}
		return out
	}
	workspaceA, workspaceB, workspaceMissing := "ws_a", "ws_b", "ws_zzz"
	absentParent := "run_zzz"
	scenarios := []struct {
		name string
		got  []string
		want []string
	}{
		{"all", ids(ListRuns(runs, nil, nil)), pin.All},
		{"workspace_a", ids(ListRuns(runs, &workspaceA, nil)), pin.WorkspaceA},
		{"workspace_b", ids(ListRuns(runs, &workspaceB, nil)), pin.WorkspaceB},
		{"workspace_missing", ids(ListRuns(runs, &workspaceMissing, nil)), pin.WorkspaceMissing},
		{"children_of_c", ids(ChildrenOf(runs, "run_c")), pin.ChildrenOfC},
		{"children_of_absent", ids(ChildrenOf(runs, "run_zzz")), pin.ChildrenOfAbsent},
		{"both_filters", ids(ListRuns(runs, &workspaceA, &parent)), pin.BothFilters},
		{"both_filters_no_match", ids(ListRuns(runs, &workspaceB, &absentParent)), pin.BothFiltersNoMatch},
	}
	for _, scenario := range scenarios {
		if !reflect.DeepEqual(scenario.got, scenario.want) || len(scenario.got) != len(scenario.want) {
			t.Errorf("%s: Go %v, Python %v", scenario.name, scenario.got, scenario.want)
		}
	}
	for runID, want := range pin.CreatedAt {
		found := false
		for _, row := range runs {
			if row.RunID == runID {
				found = true
				if row.CreatedAt != want {
					t.Errorf("%s created_at %v, Python %v", runID, row.CreatedAt, want)
				}
			}
		}
		if !found {
			t.Errorf("pinned run %q missing from the fixture", runID)
		}
	}
	// ListRuns never mutates the caller's slice order.
	if got := ids(runs); !reflect.DeepEqual(got, []string{"run_c", "run_a", "run_b", "run_d", "run_e"}) {
		t.Errorf("ListRuns mutated the input: %v", got)
	}
}

func TestListRunsNilFilterVsNilParent(t *testing.T) {
	parent := "p"
	runs := []RunRow{{RunID: "root"}, {RunID: "child", ParentRunID: &parent}}
	if got := len(ListRuns(runs, nil, nil)); got != 2 {
		t.Errorf("nil filters selected %d rows, want 2", got)
	}
	// `parent_run_id=?` never matches a NULL parent (SQL NULL comparison).
	if got := ChildrenOf(runs, "p"); len(got) != 1 || got[0].RunID != "child" {
		t.Errorf("ChildrenOf(p) = %v", got)
	}
	if got := len(ListRuns(runs, nil, strPtr(""))); got != 0 {
		t.Errorf("empty-string parent filter selected %d rows, want 0", got)
	}
}

// ----------------------------------------------------- stats aggregation pins

func TestRunCountsCrossLanguage(t *testing.T) {
	var pin struct {
		Payload string   `json:"payload"`
		Keys    []string `json:"keys"`
		Total   int64    `json:"total"`
	}
	decodePin(t, "counts/states", &pin)
	// The probe set these states on seven runs; SQLite's GROUP BY returned them in
	// group-key order (a temp-sorter artifact, not a contract).
	groups := []StateCount{
		{State: "cancelled", Count: 1},
		{State: "failed", Count: 1},
		{State: "queued", Count: 2},
		{State: "running", Count: 1},
		{State: "succeeded", Count: 1},
		{State: "waiting_approval", Count: 1},
	}
	projection := RunCounts(groups)
	if got := projection.Keys(); !reflect.DeepEqual(got, pin.Keys) {
		t.Errorf("key order %v, Python %v", got, pin.Keys)
	}
	if encoded := mustEncode(t, projection); encoded != pin.Payload {
		t.Errorf("Go %s\nPython %s", encoded, pin.Payload)
	}
	if total := pin.Total; total != 7 {
		t.Errorf("pinned total %d, want 7", total)
	}
	// CountStates reproduces the same group-key order from projected rows.
	runs := []RunRow{
		{State: "queued"}, {State: "queued"}, {State: "running"}, {State: "succeeded"},
		{State: "failed"}, {State: "cancelled"}, {State: "waiting_approval"},
	}
	counts := CountStates(runs)
	encoded := mustEncode(t, RunCounts(counts))
	if encoded != pin.Payload {
		t.Errorf("CountStates projection %s\nPython %s", encoded, pin.Payload)
	}
	if len(counts) != len(groups) {
		t.Errorf("CountStates rows %d, want %d", len(counts), len(groups))
	}
}

func TestRunCountsEmptyCrossLanguage(t *testing.T) {
	var pin struct {
		Payload string   `json:"payload"`
		Keys    []string `json:"keys"`
	}
	decodePin(t, "counts/empty", &pin)
	encoded := mustEncode(t, RunCounts(CountStates(nil)))
	if encoded != pin.Payload {
		t.Errorf("empty counts = %s, Python %s", encoded, pin.Payload)
	}
	if len(pin.Keys) != 0 {
		t.Errorf("pinned keys %v, want none", pin.Keys)
	}
}

func TestHealthCrossLanguage(t *testing.T) {
	var pin map[string]struct {
		Payload string   `json:"payload"`
		Keys    []string `json:"keys"`
	}
	decodePin(t, "health", &pin)
	scenarios := map[string]int64{"initialized": 1, "uninitialized": 0, "version_2": 2}
	for label, version := range scenarios {
		expected, ok := pin[label]
		if !ok {
			t.Fatalf("probe pin for %q missing", label)
		}
		projection := Health(version)
		if got := projection.Keys(); !reflect.DeepEqual(got, expected.Keys) {
			t.Errorf("%s: key order %v, Python %v", label, got, expected.Keys)
		}
		if encoded := mustEncode(t, projection); encoded != expected.Payload {
			t.Errorf("%s: Go %s\nPython %s", label, encoded, expected.Payload)
		}
	}
	// The sqlite error path projects exactly Health(0).
	if encoded, want := mustEncode(t, Health(0)), pin["uninitialized"].Payload; encoded != want {
		t.Errorf("error path %s, want %s", encoded, want)
	}
}

// ------------------------------------------------- checkpoint projection pins

func TestLatestCheckpointCrossLanguage(t *testing.T) {
	var pin struct {
		Latest struct {
			Payload     string   `json:"payload"`
			Keys        []string `json:"keys"`
			PendingTool any      `json:"pending_tool"`
		} `json:"latest"`
		StoredJSONNull struct {
			Payload           string `json:"payload"`
			PendingToolIsNone bool   `json:"pending_tool_is_none"`
		} `json:"stored_json_null"`
		Columns []struct {
			Seq             int64   `json:"seq"`
			Attempt         int64   `json:"attempt"`
			PendingToolJSON *string `json:"pending_tool_json"`
			MessagesJSON    string  `json:"messages_json"`
		} `json:"columns"`
		MissingRun       any   `json:"missing_run"`
		RunCheckpointSeq int64 `json:"run_checkpoint_seq"`
		BrokenMessages   struct {
			Raised  string `json:"raised"`
			Message string `json:"message"`
		} `json:"broken_messages"`
	}
	decodePin(t, "checkpoint", &pin)

	// latest_checkpoint selects ORDER BY seq DESC LIMIT 1; seq 3 is the projection.
	row := &CheckpointRow{
		RunID:        "run_cp",
		Seq:          3,
		Attempt:      2,
		MessagesJSON: `[{"role": "system", "content": "s"}]`,
	}
	projected, found, err := LatestCheckpoint(row)
	if err != nil || !found {
		t.Fatalf("LatestCheckpoint: found=%v err=%v", found, err)
	}
	if got := projected.Keys(); !reflect.DeepEqual(got, pin.Latest.Keys) {
		t.Errorf("key order %v, Python %v", got, pin.Latest.Keys)
	}
	if encoded := mustEncode(t, projected); encoded != pin.Latest.Payload {
		t.Errorf("Go %s\nPython %s", encoded, pin.Latest.Payload)
	}
	if pin.Latest.PendingTool != nil {
		t.Errorf("pinned pending_tool %v, want None", pin.Latest.PendingTool)
	}
	if pin.RunCheckpointSeq != 3 {
		t.Errorf("pinned checkpoint_seq %d", pin.RunCheckpointSeq)
	}
	// A stored literal "null" decodes to None as well (truthy column, json.loads).
	nullRow := *row
	nullRow.PendingToolJSON = strPtr("null")
	projected, _, err = LatestCheckpoint(&nullRow)
	if err != nil {
		t.Fatalf("stored null: %v", err)
	}
	if encoded := mustEncode(t, projected); encoded != pin.StoredJSONNull.Payload {
		t.Errorf("stored null: Go %s\nPython %s", encoded, pin.StoredJSONNull.Payload)
	}
	if !pin.StoredJSONNull.PendingToolIsNone {
		t.Error("pinned stored-null projection must be None")
	}
	// The write shape: save_checkpoint's json.dumps default separators; seq 2 was
	// saved with pending_tool={} and stored SQL NULL.
	for _, column := range pin.Columns {
		switch column.Seq {
		case 2:
			if column.PendingToolJSON != nil {
				t.Errorf("pending_tool={} must store NULL, Python %q", *column.PendingToolJSON)
			}
		case 3:
			if column.PendingToolJSON == nil || *column.PendingToolJSON != "null" {
				t.Errorf("raw SQL 'null' column pin = %v", column.PendingToolJSON)
			}
		}
	}
	// No row -> None (the caller's row lookup, not an error).
	if _, found, err := LatestCheckpoint(nil); found || err != nil {
		t.Errorf("nil row: found=%v err=%v", found, err)
	}
	if pin.MissingRun != nil {
		t.Errorf("pinned missing_run %v, want null", pin.MissingRun)
	}
	// A broken messages_json escapes json.loads in Python; Go reports its own
	// decoder text (not a contract string, so only the failure is asserted).
	broken := *row
	broken.MessagesJSON = "nope"
	if _, _, err := LatestCheckpoint(&broken); err == nil {
		t.Errorf("broken messages must error like Python %s: %q",
			pin.BrokenMessages.Raised, pin.BrokenMessages.Message)
	}
}

func TestLatestCheckpointPendingToolTruthiness(t *testing.T) {
	var pin struct {
		Columns []struct {
			Seq             int64   `json:"seq"`
			PendingToolJSON *string `json:"pending_tool_json"`
		} `json:"columns"`
		NoneIsNull  bool `json:"none_is_null"`
		EmptyIsNull bool `json:"empty_is_null"`
		Projection  struct {
			Seq3Pending any    `json:"seq3_pending"`
			Payload     string `json:"payload"`
		} `json:"projection"`
	}
	decodePin(t, "checkpoint/pending_tool", &pin)
	if !pin.NoneIsNull || !pin.EmptyIsNull {
		t.Errorf("pinned NULL rules %v/%v", pin.NoneIsNull, pin.EmptyIsNull)
	}
	for _, column := range pin.Columns {
		if column.Seq == 3 {
			if column.PendingToolJSON == nil {
				t.Fatal("seq3 must carry the pending tool")
			}
			row := &CheckpointRow{
				RunID: "run_pt", Seq: 3, Attempt: 1,
				MessagesJSON:    `[{"role": "user", "content": "c"}]`,
				PendingToolJSON: column.PendingToolJSON,
			}
			projected, _, err := LatestCheckpoint(row)
			if err != nil {
				t.Fatalf("project: %v", err)
			}
			if encoded := mustEncode(t, projected); encoded != pin.Projection.Payload {
				t.Errorf("Go %s\nPython %s", encoded, pin.Projection.Payload)
			}
		}
	}
}

// ------------------------------------------------------ reservation + settle

func fullParent(usage Usage, reserved runevents.Obj) *ParentSnapshot {
	return &ParentSnapshot{
		State:    "queued",
		Budget:   ParentBudget{MaxSteps: 10, MaxToolCalls: 5, MaxInputTokens: i64Ptr(100), MaxOutputTokens: i64Ptr(50)},
		Reserved: reserved,
		Usage:    usage,
	}
}

func noTokenParent(usage Usage, reserved runevents.Obj) *ParentSnapshot {
	return &ParentSnapshot{
		State:    "queued",
		Budget:   ParentBudget{MaxSteps: 10, MaxToolCalls: 5},
		Reserved: reserved,
		Usage:    usage,
	}
}

func childBudget(steps, toolCalls, inputTokens, outputTokens *int64) ChildBudget {
	return ChildBudget{
		MaxSteps: steps, MaxToolCalls: toolCalls,
		MaxInputTokens: inputTokens, MaxOutputTokens: outputTokens,
	}
}

func fullChild() ChildBudget {
	return childBudget(i64Ptr(3), i64Ptr(2), i64Ptr(7), i64Ptr(4))
}

func TestReserveChildBudgetCrossLanguage(t *testing.T) {
	var pin map[string]json.RawMessage
	decodePin(t, "reserve", &pin)
	merged := func(label string) string {
		t.Helper()
		var entry struct {
			Merged     string   `json:"merged"`
			MergedKeys []string `json:"merged_keys"`
		}
		if err := json.Unmarshal(pin[label], &entry); err != nil {
			t.Fatalf("%s: %v", label, err)
		}
		return entry.Merged
	}
	message := func(label string) string {
		t.Helper()
		var entry struct {
			Message string `json:"message"`
		}
		if err := json.Unmarshal(pin[label], &entry); err != nil {
			t.Fatalf("%s: %v", label, err)
		}
		return entry.Message
	}
	reserved := func() runevents.Obj {
		return runevents.Obj{{Key: "max_steps", Value: int64(1)}}
	}
	usage := Usage{Steps: 2, ToolCalls: 1, InputTokens: 10, OutputTokens: 5}

	// ok: reserved {max_steps:1} + child (3,2,7,4) -> (4,2,7,4).
	got, err := ReserveChildBudget(fullParent(usage, reserved()), fullChild())
	if err != nil {
		t.Fatalf("ok: %v", err)
	}
	if encoded := mustEncode(t, got); encoded != merged("ok") {
		t.Errorf("ok: Go %s\nPython %s", encoded, merged("ok"))
	}
	if want := []string{"max_steps", "max_tool_calls", "max_input_tokens", "max_output_tokens"}; !reflect.DeepEqual(got.Keys(), want) {
		t.Errorf("ok keys %v, want %v", got.Keys(), want)
	}

	// Overflow matrix: remaining is (10-2-1, 5-1-0, 100-10-0, 50-5-0).
	overflows := map[string]ChildBudget{
		"overflow_steps":         childBudget(i64Ptr(100), nil, nil, nil),
		"overflow_tool_calls":    childBudget(nil, i64Ptr(9), nil, nil),
		"overflow_input_tokens":  childBudget(nil, nil, i64Ptr(91), nil),
		"overflow_output_tokens": childBudget(nil, nil, nil, i64Ptr(46)),
	}
	for label, child := range overflows {
		_, err := ReserveChildBudget(fullParent(usage, reserved()), child)
		if err == nil {
			t.Errorf("%s: expected an error", label)
			continue
		}
		if err.Error() != message(label) {
			t.Errorf("%s: Go %q\nPython %q", label, err.Error(), message(label))
		}
	}
	// First failing limit in BudgetNames order wins.
	if _, err := ReserveChildBudget(fullParent(usage, reserved()),
		childBudget(i64Ptr(100), i64Ptr(100), i64Ptr(100), nil)); err == nil ||
		err.Error() != message("first_failure_wins") {
		t.Errorf("first failure: %v, Python %q", err, message("first_failure_wins"))
	}
	// A limit exactly equal to the remaining budget is allowed.
	boundary, err := ReserveChildBudget(fullParent(usage, reserved()),
		childBudget(i64Ptr(7), i64Ptr(4), i64Ptr(90), i64Ptr(45)))
	if err != nil {
		t.Fatalf("boundary: %v", err)
	}
	if encoded := mustEncode(t, boundary); encoded != merged("boundary_equal_is_allowed") {
		t.Errorf("boundary: Go %s\nPython %s", encoded, merged("boundary_equal_is_allowed"))
	}

	// Missing / terminal / cancelling parents keep the exact ValueError text.
	if _, err := ReserveChildBudget(nil, fullChild()); err == nil || err.Error() != message("missing_parent") {
		t.Errorf("missing parent: %v", err)
	}
	terminal := fullParent(Usage{}, nil)
	terminal.State = "succeeded"
	if _, err := ReserveChildBudget(terminal, fullChild()); err == nil || err.Error() != message("terminal_parent") {
		t.Errorf("terminal parent: %v", err)
	}
	cancelling := fullParent(Usage{}, nil)
	cancelling.CancelRequested = true
	if _, err := ReserveChildBudget(cancelling, fullChild()); err == nil || err.Error() != message("cancelling_parent") {
		t.Errorf("cancelling parent: %v", err)
	}

	// No token limits in the parent budget: the token checks are skipped, but the
	// child's token values are still reserved.
	got, err = ReserveChildBudget(noTokenParent(Usage{}, nil), fullChild())
	if err != nil {
		t.Fatalf("no token limits: %v", err)
	}
	if encoded := mustEncode(t, got); encoded != merged("no_token_limits_skips_check_but_reserves") {
		t.Errorf("no token limits: Go %s\nPython %s", encoded,
			merged("no_token_limits_skips_check_but_reserves"))
	}
	large, err := ReserveChildBudget(noTokenParent(Usage{}, nil), childBudget(nil, nil, i64Ptr(1000000), nil))
	if err != nil {
		t.Fatalf("large child: %v", err)
	}
	if encoded := mustEncode(t, large); encoded != merged("no_token_limits_large_child") {
		t.Errorf("large child: Go %s\nPython %s", encoded, merged("no_token_limits_large_child"))
	}
	empty, err := ReserveChildBudget(noTokenParent(Usage{}, nil), ChildBudget{})
	if err != nil {
		t.Fatalf("empty child: %v", err)
	}
	if encoded := mustEncode(t, empty); encoded != merged("empty_child_budget") {
		t.Errorf("empty child: Go %s\nPython %s", encoded, merged("empty_child_budget"))
	}

	// Successive reservations accumulate (reserved_json is written back).
	var successive struct {
		First        string   `json:"first"`
		Second       string   `json:"second"`
		SecondKeys   []string `json:"second_keys"`
		MessageAfter string   `json:"message_after"`
	}
	if err := json.Unmarshal(pin["successive_reservations_accumulate"], &successive); err != nil {
		t.Fatalf("successive: %v", err)
	}
	first, err := ReserveChildBudget(noTokenParent(Usage{}, nil), childBudget(i64Ptr(3), nil, nil, nil))
	if err != nil {
		t.Fatalf("successive first: %v", err)
	}
	if encoded := mustEncode(t, first); encoded != successive.First {
		t.Errorf("first: Go %s\nPython %s", encoded, successive.First)
	}
	second, err := ReserveChildBudget(noTokenParent(Usage{}, first), childBudget(i64Ptr(2), i64Ptr(1), nil, nil))
	if err != nil {
		t.Fatalf("successive second: %v", err)
	}
	if encoded := mustEncode(t, second); encoded != successive.Second {
		t.Errorf("second: Go %s\nPython %s", encoded, successive.Second)
	}
	if !reflect.DeepEqual(second.Keys(), successive.SecondKeys) {
		t.Errorf("second keys %v, Python %v", second.Keys(), successive.SecondKeys)
	}
	if _, err := ReserveChildBudget(noTokenParent(Usage{}, second), childBudget(i64Ptr(6), nil, nil, nil)); err == nil ||
		err.Error() != successive.MessageAfter {
		t.Errorf("after: %v, Python %q", err, successive.MessageAfter)
	}

	// Negative remaining budget: positive and even zero wanted values are rejected.
	over := fullParent(Usage{Steps: 20}, nil)
	var negative struct {
		Message         string `json:"message"`
		MergedZeroSteps string `json:"merged_zero_steps"`
		MessageZero     struct {
			Message string `json:"message"`
		} `json:"zero_wanted_rejected"`
	}
	if err := json.Unmarshal(pin["negative_remaining"], &negative); err != nil {
		t.Fatalf("negative: %v", err)
	}
	if _, err := ReserveChildBudget(over, childBudget(i64Ptr(1), nil, nil, nil)); err == nil ||
		err.Error() != negative.Message {
		t.Errorf("negative: %v, Python %q", err, negative.Message)
	}
	zero, err := ReserveChildBudget(over, childBudget(i64Ptr(0), nil, nil, nil))
	if err == nil || err.Error() != negative.MessageZero.Message {
		t.Errorf("zero wanted: %v, Python %q", err, negative.MessageZero)
	}
	_ = zero
}

func TestSettleChildBudgetCrossLanguage(t *testing.T) {
	var pin map[string]json.RawMessage
	decodePin(t, "settle", &pin)
	var ok struct {
		Reserved        string   `json:"reserved"`
		ReservedKeys    []string `json:"reserved_keys"`
		Steps           int64    `json:"steps"`
		ToolCalls       int64    `json:"tool_calls"`
		InputTokens     int64    `json:"input_tokens"`
		OutputTokens    int64    `json:"output_tokens"`
		ReasoningTokens int64    `json:"reasoning_tokens"`
		CostMicroUSD    int64    `json:"cost_microusd"`
	}
	if err := json.Unmarshal(pin["ok"], &ok); err != nil {
		t.Fatalf("ok: %v", err)
	}
	reserved := runevents.Obj{
		{Key: "max_steps", Value: int64(4)},
		{Key: "max_tool_calls", Value: int64(3)},
		{Key: "max_input_tokens", Value: int64(20)},
		{Key: "max_output_tokens", Value: int64(10)},
	}
	parent := &ParentSnapshot{
		State:    "queued",
		Reserved: reserved,
		Usage:    Usage{Steps: 1, ToolCalls: 1, InputTokens: 5, OutputTokens: 5},
	}
	released, totals, found := SettleChildBudget(parent, fullChild(),
		Usage{Steps: 2, ToolCalls: 1, InputTokens: 7, OutputTokens: 4, ReasoningTokens: 3, CostMicroUSD: 500})
	if !found {
		t.Fatal("settle must report the row was found")
	}
	if encoded := mustEncode(t, released); encoded != ok.Reserved {
		t.Errorf("ok reserved: Go %s\nPython %s", encoded, ok.Reserved)
	}
	if !reflect.DeepEqual(released.Keys(), ok.ReservedKeys) {
		t.Errorf("ok reserved keys %v, Python %v", released.Keys(), ok.ReservedKeys)
	}
	want := Usage{Steps: ok.Steps, ToolCalls: ok.ToolCalls, InputTokens: ok.InputTokens,
		OutputTokens: ok.OutputTokens, ReasoningTokens: ok.ReasoningTokens, CostMicroUSD: ok.CostMicroUSD}
	if totals != want {
		t.Errorf("totals %+v, Python %+v", totals, want)
	}

	// max(0, ...) clamp and a missing key appended as 0.
	var clampPin struct {
		Reserved     string   `json:"reserved"`
		ReservedKeys []string `json:"reserved_keys"`
		Steps        int64    `json:"steps"`
	}
	if err := json.Unmarshal(pin["clamp_and_append"], &clampPin); err != nil {
		t.Fatalf("clamp: %v", err)
	}
	clampParent := &ParentSnapshot{Reserved: runevents.Obj{{Key: "max_steps", Value: int64(1)}}}
	clamped, clampTotals, _ := SettleChildBudget(clampParent,
		childBudget(i64Ptr(5), i64Ptr(2), nil, nil), Usage{})
	if encoded := mustEncode(t, clamped); encoded != clampPin.Reserved {
		t.Errorf("clamp: Go %s\nPython %s", encoded, clampPin.Reserved)
	}
	if !reflect.DeepEqual(clamped.Keys(), clampPin.ReservedKeys) {
		t.Errorf("clamp keys %v, Python %v", clamped.Keys(), clampPin.ReservedKeys)
	}
	if clampTotals.Steps != clampPin.Steps {
		t.Errorf("clamp steps %d, Python %d", clampTotals.Steps, clampPin.Steps)
	}

	// Empty child + empty actual: nothing released, counters untouched.
	var defaults struct {
		Reserved string `json:"reserved"`
	}
	if err := json.Unmarshal(pin["empty_actual_and_child"], &defaults); err != nil {
		t.Fatalf("defaults: %v", err)
	}
	untouched, zeros, _ := SettleChildBudget(&ParentSnapshot{}, ChildBudget{}, Usage{})
	if encoded := mustEncode(t, untouched); encoded != defaults.Reserved {
		t.Errorf("defaults: Go %s\nPython %s", encoded, defaults.Reserved)
	}
	if zeros != (Usage{}) {
		t.Errorf("defaults totals %+v, want zero", zeros)
	}

	// Missing row: Python returns early without writing.
	if _, _, found := SettleChildBudget(nil, fullChild(), Usage{Steps: 1}); found {
		t.Error("nil parent must report found=false")
	}
}

// ------------------------------------------------------------ error envelope

func TestBudgetExceededCrossLanguage(t *testing.T) {
	var pin struct {
		StatusCode     int      `json:"status_code"`
		Code           string   `json:"code"`
		Message        string   `json:"message"`
		Retryable      bool     `json:"retryable"`
		Details        any      `json:"details"`
		RunID          any      `json:"run_id"`
		TerminalStates []string `json:"terminal_states"`
	}
	decodePin(t, "budget_error_mapping", &pin)
	error := BudgetExceeded(pin.Message)
	if error.StatusCode != pin.StatusCode || error.Code != pin.Code || error.Message != pin.Message {
		t.Errorf("BudgetExceeded = %d/%s/%q, Python %d/%s/%q",
			error.StatusCode, error.Code, error.Message, pin.StatusCode, pin.Code, pin.Message)
	}
	if error.Retryable != pin.Retryable {
		t.Errorf("retryable %v, Python %v", error.Retryable, pin.Retryable)
	}
	if pin.Details != nil || pin.RunID != nil {
		t.Errorf("pinned details/run_id must be null, got %v/%v", pin.Details, pin.RunID)
	}
	if error.Details != nil {
		t.Errorf("Go details %v, want nil", error.Details)
	}
	if !reflect.DeepEqual(pin.TerminalStates, []string{"succeeded", "failed", "cancelled"}) {
		t.Errorf("pinned TERMINAL_STATES %v", pin.TerminalStates)
	}
	// The empty-message default comes from the shared run error envelope helper.
	if got := BudgetExceeded(""); got.Message != "request failed" {
		t.Errorf("empty message default = %q, want \"request failed\"", got.Message)
	}
}

// ------------------------------------------------------------ helper unit tests

func TestBudgetNamesOrder(t *testing.T) {
	want := []string{"max_steps", "max_tool_calls", "max_input_tokens", "max_output_tokens"}
	if got := BudgetNames(); !reflect.DeepEqual(got, want) {
		t.Errorf("BudgetNames = %v, want %v", got, want)
	}
	names := BudgetNames()
	names[0] = "mutated"
	if BudgetNames()[0] != "max_steps" {
		t.Error("BudgetNames must return a fresh slice")
	}
}

func TestRemainingBudgetArithmetic(t *testing.T) {
	parent := fullParent(Usage{Steps: 2, ToolCalls: 1, InputTokens: 10, OutputTokens: 5},
		runevents.Obj{{Key: "max_steps", Value: int64(1)}})
	remaining := RemainingBudget(parent)
	want := map[string]int64{
		"max_steps": 7, "max_tool_calls": 4, "max_input_tokens": 90, "max_output_tokens": 45,
	}
	if !reflect.DeepEqual(remaining, want) {
		t.Errorf("RemainingBudget = %v, want %v", remaining, want)
	}
	// The two token limits exist only when the parent budget has them.
	withoutTokens := RemainingBudget(noTokenParent(Usage{}, nil))
	if _, ok := withoutTokens["max_input_tokens"]; ok {
		t.Error("a parent budget without max_input_tokens must not produce that key")
	}
	if len(withoutTokens) != 2 {
		t.Errorf("remaining without tokens = %v, want two names", withoutTokens)
	}
}

func TestDecodeJSONValueMapping(t *testing.T) {
	cases := []struct {
		raw  string
		want any
	}{
		{` 42 `, int64(42)},
		{`-0`, int64(0)},
		{`1.5`, 1.5},
		{`1e3`, 1000.0},
		{`"x"`, "x"},
		{`true`, true},
		{`false`, false},
		{`null`, nil},
	}
	for _, testCase := range cases {
		got, err := decodeJSONText(testCase.raw)
		if err != nil {
			t.Fatalf("%s: %v", testCase.raw, err)
		}
		if !reflect.DeepEqual(got, testCase.want) {
			t.Errorf("%s -> %#v, want %#v", testCase.raw, got, testCase.want)
		}
	}
	// Arrays keep order and recurse into ordered objects.
	got, err := decodeJSONText(`[{"b": 1, "a": 2}, 3, [true, null]]`)
	if err != nil {
		t.Fatalf("nested: %v", err)
	}
	encoded := mustEncode(t, got)
	if want := `[{"b":1,"a":2},3,[true,null]]`; encoded != want {
		t.Errorf("nested = %s, want %s", encoded, want)
	}
	// Broken / empty payloads surface an error (Python JSONDecodeError).
	for _, raw := range []string{"", "  ", "nope", "{"} {
		if _, err := decodeJSONText(raw); err == nil {
			t.Errorf("%q must error", raw)
		}
	}
}

func TestReservedIntDefault(t *testing.T) {
	reserved := runevents.Obj{{Key: "max_steps", Value: int64(3)}}
	if got := reservedInt(reserved, "max_steps"); got != 3 {
		t.Errorf("reservedInt = %d, want 3", got)
	}
	if got := reservedInt(reserved, "max_missing"); got != 0 {
		t.Errorf("missing key = %d, want 0 (dict.get default)", got)
	}
}

func TestProjectRunCancelRequestedBool(t *testing.T) {
	for value, want := range map[int64]bool{0: false, 1: true, 2: true, -1: true} {
		row := freshRow(t)
		row.CancelRequested = value
		projected, err := ProjectRun(row)
		if err != nil {
			t.Fatalf("%d: %v", value, err)
		}
		got, _ := projected.Get("cancel_requested")
		if got != want {
			t.Errorf("bool(%d) = %v, want %v", value, got, want)
		}
	}
}
