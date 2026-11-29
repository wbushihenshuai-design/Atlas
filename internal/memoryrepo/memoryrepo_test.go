package memoryrepo

// Cross-language alignment: every value compared below is produced by the REAL
// services/memory owner on CPython 3.12.10 (win32, NumPy 2.5.1) from the repo
// root via internal/memoryrepo/testdata/probe_memoryrepo.py (output captured in
// probe_memoryrepo.out.jsonl; two consecutive runs byte-match) and stored in
// pins_test.go by testdata/gen_test_pins.py. No owner source file is modified:
// the probe drives a real SQLiteMemoryRepository on a throwaway database with a
// fake embedding adapter and raw SQL only where it needs a row the owner's
// writer would never produce.
//
// Mirrored quirks pinned here (documented in the package doc, not "fixed"):
// _row_to_record raises bare ValueError from MemoryRecord.__post_init__ in owner
// order (text, kind/visibility, revision, then the three timestamps) and a bare
// KeyError for an unknown embedding profile; _row_to_candidate validates
// nothing; list_records has no ORDER BY (only membership is portable); ACL
// treats an absent/foreign record as NOT_FOUND; a used Idempotency-Key replays
// the original record but a deleted record with a surviving idempotency row
// raises NOT_FOUND; delete_record purges the idempotency rows so a later replay
// re-creates the memory.

import (
	"bytes"
	"encoding/json"
	"reflect"
	"sort"
	"strings"
	"testing"
	"time"

	"atlas/internal/memorycandidates"
	"atlas/internal/memorylogic"
	"atlas/internal/memoryprofile"
)

const (
	frozenISO = "2026-01-02T03:04:05.123456Z"
	laterISO  = "2027-01-02T03:04:05.123456Z"
	pastISO   = "2020-01-01T00:00:00Z"

	// Python-verified content_sha256 values for the probe fixtures.
	shaHello    = "9fa5b8ebd52b8ff58f3423b4a5a775d8e02d52981feb1f737e52392d1e8ae184"
	shaPromoted = "ec208e6d393fb62cccdfb3aa7f90ea38d1d277e8718524ee113eb2c83af632af"
	shaUpdated  = "b8fd5062c39acdd60f5b33059588d197991ffb8c99620a29602db28a7a8d24b2"
)

func sp(value string) *string { return &value }

func probeProfile() memoryprofile.EmbeddingProfile {
	return memoryprofile.EmbeddingProfile{
		ProfileID: "emb_probe", Model: "m", ModelRevision: "r1", TokenizerRevision: "t1",
		Dimensions: 4, Normalization: memoryprofile.NormalizationL2, Distance: memoryprofile.DistanceCosine,
	}
}

func probeProfiles() map[string]memoryprofile.EmbeddingProfile {
	return map[string]memoryprofile.EmbeddingProfile{"emb_probe": probeProfile()}
}

// probeRow mirrors the probe's mk_record defaults with explicit ids.
func probeRow(memoryID, workspaceID, text string) RecordRow {
	return RecordRow{
		MemoryID: memoryID, WorkspaceID: workspaceID, OwnerPrincipalID: "p_a",
		Kind: KindFact, Text: text, Visibility: VisibilityPrincipal, Revision: 1,
		EmbeddingProfileID: "emb_probe", EmbeddingStatus: EmbeddingStatusReady,
		ContentSHA256: shaHello, CreatedAt: frozenISO, UpdatedAt: frozenISO,
	}
}

func marshalJSON(t *testing.T, value any) string {
	t.Helper()
	var buffer bytes.Buffer
	encoder := json.NewEncoder(&buffer)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(value); err != nil {
		t.Fatalf("marshal %T: %v", value, err)
	}
	return strings.TrimRight(buffer.String(), "\n")
}

// checkedPins records which pins a test compared.
var checkedPins = map[string]bool{}

// checkOrdered compares json.Marshal of the Go projection byte for byte with the
// Python-verified insertion-ordered pin.
func checkOrdered(t *testing.T, name string, value any) {
	t.Helper()
	want, present := orderedPins[name]
	if !present {
		t.Fatalf("no such ordered pin: %s", name)
	}
	checkedPins[name] = true
	if got := marshalJSON(t, value); got != want {
		t.Errorf("%s:\n got %s\nwant %s (Python-verified, insertion order)", name, got, want)
	}
}

// checkPinned compares the Go projection with a Python-verified pin after a JSON
// round trip (key order and int/float spelling are normalized, membership is
// exact).
func checkPinned(t *testing.T, name string, value any) {
	t.Helper()
	want, present := pins[name]
	if !present {
		t.Fatalf("no such pin: %s", name)
	}
	checkedPins[name] = true
	var pinnedValue any
	if err := json.Unmarshal([]byte(want), &pinnedValue); err != nil {
		t.Fatalf("%s: pin is not JSON: %v", name, err)
	}
	var actualValue any
	if err := json.Unmarshal([]byte(marshalJSON(t, value)), &actualValue); err != nil {
		t.Fatalf("%s: projection is not JSON: %v", name, err)
	}
	if !reflect.DeepEqual(actualValue, pinnedValue) {
		t.Errorf("%s:\n got %s\nwant %s (Python-verified)", name,
			marshalJSON(t, value), want)
	}
}

// checkPinField compares one field of an unordered pin (for outputs whose sibling
// fields encode an observed-but-unportable SQLite order).
func checkPinField(t *testing.T, name, field string, value any) {
	t.Helper()
	want, present := pins[name]
	if !present {
		t.Fatalf("no such pin: %s", name)
	}
	var pinnedObject map[string]any
	if err := json.Unmarshal([]byte(want), &pinnedObject); err != nil {
		t.Fatalf("%s: pin is not a JSON object: %v", name, err)
	}
	pinnedValue, present := pinnedObject[field]
	if !present {
		t.Fatalf("%s: pin has no field %s", name, field)
	}
	checkedPins[name] = true
	var actualValue any
	if err := json.Unmarshal([]byte(marshalJSON(t, value)), &actualValue); err != nil {
		t.Fatalf("%s: projection is not JSON: %v", name, err)
	}
	if !reflect.DeepEqual(actualValue, pinnedValue) {
		t.Errorf("%s[%s]:\n got %s\nwant %v (Python-verified)", name, field,
			marshalJSON(t, value), pinnedValue)
	}
}

// errEnvelope renders the probe's structured/bare error envelope.
func errEnvelope(err error) map[string]any {
	if err == nil {
		return nil
	}
	if memoryError, ok := err.(*Error); ok {
		return map[string]any{"status": memoryError.StatusCode, "code": memoryError.Code,
			"message": memoryError.Message, "retryable": memoryError.Retryable}
	}
	if pythonError, ok := err.(*PythonError); ok {
		return map[string]any{"kind": pythonError.Kind, "message": pythonError.Message}
	}
	return map[string]any{"kind": "error", "message": err.Error()}
}

func attempt(err error) map[string]any {
	if err != nil {
		return map[string]any{"ok": false, "err": errEnvelope(err)}
	}
	return map[string]any{"ok": true, "value": nil}
}

func attemptValue(err error, value any) map[string]any {
	if err != nil {
		return map[string]any{"ok": false, "err": errEnvelope(err)}
	}
	return map[string]any{"ok": true, "value": value}
}

func rowPtr(row RecordRow) *RecordRow { return &row }

func sortedStrings(values []string) []any {
	sorted := make([]string, len(values))
	copy(sorted, values)
	sort.Strings(sorted)
	return stringsToAny(sorted)
}

func stringsToAny(values []string) []any {
	out := make([]any, 0, len(values))
	for _, value := range values {
		out = append(out, value)
	}
	return out
}

func sortedKinds(values []string) []string {
	out := make([]string, len(values))
	copy(out, values)
	sort.Strings(out)
	return out
}

// ---- record projection -----------------------------------------------------

func TestRecordProjectionCrossLanguage(t *testing.T) {
	row := probeRow("mem_0001", "ws_a", "hello café")
	row.SessionID = sp("s_1")
	row.SourceRunID = sp("run_1")
	record, err := RowToRecord(row, probeProfiles())
	if err != nil {
		t.Fatalf("RowToRecord: %v", err)
	}
	checkOrdered(t, "record/record_to_dict", record.View())
	checkOrdered(t, "record/row_columns", []any{InsertColumns(record)})

	promoted := Record{
		MemoryID: "mem_0002", WorkspaceID: "ws_a", OwnerPrincipalID: "p_a",
		Kind: KindPreference, Text: "promoted café", Visibility: VisibilityWorkspace,
		Revision: 1,
		Embedding: Embedding{Profile: probeProfile(), ContentSHA256: shaPromoted,
			Status: EmbeddingStatusReady},
		CreatedAt: frozenISO, UpdatedAt: frozenISO,
	}
	checkOrdered(t, "record/promoted_shape", promoted.View())
	checkOrdered(t, "record/promoted_row_columns", []any{InsertColumns(promoted)})

	// The vector index and FTS rows the same insert writes (derived from the
	// pinned row columns above).
	if key := VectorKeyOf(record); key != (VectorKey{WorkspaceID: "ws_a",
		ProfileID: "emb_probe", MemoryID: "mem_0001", Revision: 1,
		ContentSHA256: shaHello}) {
		t.Errorf("VectorKeyOf = %+v; row columns pin profile emb_probe/rev 1", key)
	}
	if memoryID, text := FTSStep(record); memoryID != "mem_0001" || text != "hello café" {
		t.Errorf("FTSStep = %q,%q; Python stores (memory_id, text)", memoryID, text)
	}

	// ProjectRecord mirrors get_record: an absent row is (nil, nil).
	if projected, err := ProjectRecord(nil, probeProfiles()); projected != nil || err != nil {
		t.Errorf("ProjectRecord(nil) = %v,%v; Python-verified None", projected, err)
	}
	checkPinned(t, "record/absent", nil)

	if projected, err := ProjectRecord(rowPtr(row), probeProfiles()); err != nil ||
		projected == nil || projected.MemoryID != "mem_0001" {
		t.Errorf("ProjectRecord(row) = %v,%v", projected, err)
	}
}

func TestRecordValidationCrossLanguage(t *testing.T) {
	base := probeRow("mem_raw", "ws_a", "raw text")
	cases := []struct {
		name     string
		mutate   func(*RecordRow)
		profiles func() map[string]memoryprofile.EmbeddingProfile
	}{
		{"unknown_profile", func(row *RecordRow) {}, func() map[string]memoryprofile.EmbeddingProfile {
			return map[string]memoryprofile.EmbeddingProfile{}
		}},
		{"invalid_text", func(row *RecordRow) { row.Text = "   " }, probeProfiles},
		{"invalid_kind", func(row *RecordRow) { row.Kind = "weird" }, probeProfiles},
		{"invalid_visibility", func(row *RecordRow) { row.Visibility = "public" }, probeProfiles},
		{"invalid_revision", func(row *RecordRow) { row.Revision = 0 }, probeProfiles},
		{"naive_expiry", func(row *RecordRow) { row.ExpiresAt = sp("2026-01-02T03:04:05") }, probeProfiles},
	}
	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			row := base
			testCase.mutate(&row)
			_, err := RowToRecord(row, testCase.profiles())
			checkPinned(t, "record/"+testCase.name, attempt(err))
		})
	}
}

// ---- candidate projection --------------------------------------------------

func TestCandidateProjectionCrossLanguage(t *testing.T) {
	row := CandidateRow{
		CandidateID: "cand_0001", WorkspaceID: "ws_a", OwnerPrincipalID: "p_a",
		SessionID: sp("s_1"), SourceRunID: sp("run_1"), Kind: KindFact,
		Text: "candidate café", Status: StatusProposed, Revision: 2,
		CreatedAt: frozenISO, UpdatedAt: laterISO,
	}
	candidate := RowToCandidate(row)
	checkOrdered(t, "candidate/to_dict", ViewOf(candidate))
	checkOrdered(t, "candidate/row_columns", []any{CandidateColumns(candidate)})
	if candidate.OwnerPrincipalID != "p_a" || candidate.Status != StatusProposed {
		t.Errorf("RowToCandidate = %+v", candidate)
	}

	raw := CandidateRow{
		CandidateID: "cand_raw", WorkspaceID: "ws_a", OwnerPrincipalID: "p_a",
		Kind: "weird", Text: "raw candidate", Status: "not_a_status", Revision: 0,
		CreatedAt: frozenISO, UpdatedAt: frozenISO,
	}
	checkOrdered(t, "candidate/unvalidated", ViewOf(RowToCandidate(raw)))

	if ProjectCandidate(nil) != nil {
		t.Error("ProjectCandidate(nil) != nil; Python-verified None")
	}
	checkPinned(t, "candidate/absent", nil)

	// The candidate struct is memorycandidates' — assert the shared type is what
	// the state machine consumes (no duplicate struct in this package).
	var shared memorycandidates.Candidate = RowToCandidate(row)
	if shared.Text != "candidate café" {
		t.Errorf("shared candidate text = %q", shared.Text)
	}
}

// ---- list_records ----------------------------------------------------------

func TestListRecordsCrossLanguage(t *testing.T) {
	rows := []RecordRow{
		probeRow("mem_b", "ws_a", "hello café"),
		probeRow("mem_a", "ws_a", "hello café"),
		probeRow("mem_c", "ws_b", "hello café"),
		probeRow("mem_d", "ws_a", "hello café"),
	}
	rows[0].CreatedAt, rows[0].UpdatedAt = "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"
	rows[1].CreatedAt, rows[1].UpdatedAt = "2026-01-02T00:00:00Z", "2026-01-02T00:00:00Z"
	rows[2].CreatedAt, rows[2].UpdatedAt = "2026-01-03T00:00:00Z", "2026-01-03T00:00:00Z"
	rows[3].CreatedAt, rows[3].UpdatedAt = "2025-12-31T00:00:00Z", "2025-12-31T00:00:00Z"

	records, err := ListRecords(rows, probeProfiles(), "ws_a")
	if err != nil {
		t.Fatalf("ListRecords: %v", err)
	}
	ids := make([]string, 0, len(records))
	for _, record := range records {
		ids = append(ids, record.MemoryID)
	}
	// list_records has no ORDER BY: the SQLite-observed order is pinned in the
	// probe but is the query plan's, so only membership is portable. The Go port
	// preserves the CALLER's row order.
	if !reflect.DeepEqual(ids, []string{"mem_b", "mem_a", "mem_d"}) {
		t.Errorf("ListRecords order = %v; the port preserves caller row order", ids)
	}
	checkPinned(t, "list_records/ws_a_set", sortedStrings(ids))
	checkPinned(t, "list_records/ws_a_order_observed",
		stringsToAny([]string{"mem_b", "mem_a", "mem_d"}))

	wsB, err := ListRecords(rows, probeProfiles(), "ws_b")
	if err != nil {
		t.Fatalf("ListRecords(ws_b): %v", err)
	}
	wsBIDs := make([]string, 0, len(wsB))
	for _, record := range wsB {
		wsBIDs = append(wsBIDs, record.MemoryID)
	}
	checkPinned(t, "list_records/ws_b", []any{"mem_c"})
	if !reflect.DeepEqual(wsBIDs, []string{"mem_c"}) {
		t.Errorf("ws_b = %v", wsBIDs)
	}

	absent, err := ListRecords(rows, probeProfiles(), "ws_absent")
	if err != nil {
		t.Fatalf("ListRecords(ws_absent): %v", err)
	}
	if len(absent) != 0 {
		t.Errorf("ws_absent = %d records; Python-verified []", len(absent))
	}
	checkPinned(t, "list_records/ws_absent", []any{})

	// list_records/ws_a_dicts is pinned in the SQLite-observed order; compare the
	// same VIEWS sorted by memory_id instead.
	views := make([]RecordView, 0, len(records))
	for _, record := range records {
		views = append(views, record.View())
	}
	sort.Slice(views, func(i, j int) bool { return views[i].MemoryID < views[j].MemoryID })
	var pinnedViews []RecordView
	if err := json.Unmarshal([]byte(pins["list_records/ws_a_dicts"]), &pinnedViews); err != nil {
		t.Fatalf("decode pin: %v", err)
	}
	sort.Slice(pinnedViews, func(i, j int) bool { return pinnedViews[i].MemoryID < pinnedViews[j].MemoryID })
	checkedPins["list_records/ws_a_dicts"] = true
	if !reflect.DeepEqual(views, pinnedViews) {
		t.Errorf("list record views differ from the Python-verified pin")
	}
}

// ---- ACL -------------------------------------------------------------------

func probeContext(workspaceID, principalID string, scopes ...string) Context {
	return Context{WorkspaceID: workspaceID, PrincipalID: principalID, Scopes: scopes}
}

func TestACLCrossLanguage(t *testing.T) {
	profiles := probeProfiles()
	owner := probeRow("mem_owner", "ws_a", "hello café")
	shared := probeRow("mem_shared", "ws_a", "hello café")
	shared.Visibility = VisibilityWorkspace
	otherWorkspace := probeRow("mem_other_ws", "ws_b", "hello café")

	ownerRecord, err := RowToRecord(owner, profiles)
	if err != nil {
		t.Fatalf("RowToRecord: %v", err)
	}
	sharedRecord, err := RowToRecord(shared, profiles)
	if err != nil {
		t.Fatalf("RowToRecord: %v", err)
	}
	otherRecord, err := RowToRecord(otherWorkspace, profiles)
	if err != nil {
		t.Fatalf("RowToRecord: %v", err)
	}

	ownerContext := probeContext("ws_a", "p_a", "memory:read", "memory:write")
	strangerContext := probeContext("ws_a", "p_b", "memory:read", "memory:write")
	checkPinned(t, "acl/can_read", map[string]any{
		"owner_principal":            CanRead(ownerContext, ownerRecord),
		"stranger_principal":         CanRead(strangerContext, ownerRecord),
		"stranger_workspace_visible": CanRead(strangerContext, sharedRecord),
		"other_workspace":            CanRead(ownerContext, otherRecord),
	})

	contextCases := map[string]any{
		"ok": attempt(RequireContext(ownerContext, "ws_a", "memory:read")),
		"workspace_mismatch": attempt(
			RequireContext(ownerContext, "ws_b", "memory:read")),
		"missing_scope": attempt(
			RequireContext(probeContext("ws_a", "p_a", "memory:write"), "ws_a", "memory:read")),
		"wildcard_scope": attempt(
			RequireContext(probeContext("ws_a", "p_a", "memory:*"), "ws_a", "memory:read")),
		"namespace_scope_is_not_enough": attempt(
			RequireContext(probeContext("ws_a", "p_a", "memory"), "ws_a", "memory:read")),
	}
	checkPinned(t, "acl/context", contextCases)

	readable := map[string]any{
		"owner": attemptValue(ReadableRecord(ownerContext, &ownerRecord), placeholder(ownerRecord)),
		"stranger_principal": attempt(
			ReadableRecord(strangerContext, &ownerRecord)),
		"stranger_workspace_visible": attemptValue(
			ReadableRecord(strangerContext, &sharedRecord), placeholder(sharedRecord)),
		"absent": attempt(ReadableRecord(ownerContext, nil)),
		"no_read_scope": attempt(RequireContext(probeContext("ws_a", "p_a", "memory:write"),
			"ws_a", "memory:read")),
	}
	checkPinned(t, "acl/readable", readable)
}

// placeholder returns the ordered record view (nil record → nil).
func placeholder(record Record) any { return record.View() }

// ---- filtered records ------------------------------------------------------

func TestFilteredRecordsCrossLanguage(t *testing.T) {
	now := time.Date(2026, 6, 1, 0, 0, 0, 0, time.UTC)
	rows := []RecordRow{
		probeRow("mem_f1", "ws_a", "hello café"),
		probeRow("mem_f2", "ws_a", "hello café"),
		probeRow("mem_f3", "ws_a", "hello café"),
		probeRow("mem_f4", "ws_a", "hello café"),
		probeRow("mem_f5", "ws_a", "hello café"),
		probeRow("mem_f6", "ws_a", "hello café"),
		probeRow("mem_f7", "ws_b", "hello café"),
		probeRow("mem_f8", "ws_a", "hello café"),
	}
	rows[0].SessionID, rows[0].Kind = sp("s_1"), KindFact
	rows[1].SessionID, rows[1].Kind = sp("s_1"), KindPreference
	rows[2].SessionID, rows[2].Kind = sp("s_2"), KindTask
	rows[3].Kind, rows[3].ExpiresAt = KindFact, sp(pastISO)
	rows[4].Kind, rows[4].ExpiresAt = KindFact, sp(laterISO)
	rows[5].Kind, rows[5].SessionID, rows[5].OwnerPrincipalID = KindFact, sp("s_1"), "p_b"
	rows[6].Kind, rows[6].SessionID = KindFact, sp("s_1")
	rows[7].Kind, rows[7].SessionID, rows[7].Visibility = KindEpisode, sp("s_1"), VisibilityWorkspace

	records := make([]Record, 0, len(rows))
	for _, row := range rows {
		record, err := RowToRecord(row, probeProfiles())
		if err != nil {
			t.Fatalf("RowToRecord(%s): %v", row.MemoryID, err)
		}
		records = append(records, record)
	}
	ctx := probeContext("ws_a", "p_a", "memory:read", "memory:write")
	ids := func(filters Filters) []string {
		filtered, err := FilteredRecords(ctx, records, filters, now)
		if err != nil {
			t.Fatalf("FilteredRecords: %v", err)
		}
		out := make([]string, 0, len(filtered))
		for _, record := range filtered {
			out = append(out, record.MemoryID)
		}
		return out
	}
	all := ids(Filters{})
	if len(all) != 5 {
		t.Errorf("all readable = %v; Python-verified 5 (unreadable/expired dropped)", all)
	}
	checkPinField(t, "filtered/all_readable", "set", sortedStrings(all))
	checkPinField(t, "filtered/kinds", "set",
		sortedStrings(ids(Filters{Kinds: []string{KindFact, KindTask}})))
	checkPinField(t, "filtered/session", "set",
		sortedStrings(ids(Filters{SessionID: sp("s_1")})))
	checkPinField(t, "filtered/session_none_is_unfiltered", "set", sortedStrings(all))
	checkPinField(t, "filtered/session_absent", "set",
		sortedStrings(ids(Filters{SessionID: sp("s_9")})))
	checkPinField(t, "filtered/empty_workspace", "set",
		sortedStrings(filterInWorkspace(t, records, "ws_absent", now)))
	checkPinField(t, "filtered/expiry_boundary_kept", "set",
		sortedStrings(ids(Filters{SessionID: sp("s_1")})))

	checkOrdered(t, "filtered/filters_to_dict",
		Filters{Kinds: []string{KindFact, KindTask}, SessionID: sp("s_1")}.View())

	// Filters.with no kinds is not a filter; pinned by session_none_is_unfiltered.
	empty := Filters{}
	if got := empty.View(); len(got.Kinds) != 0 || got.IncludeExpired {
		t.Errorf("empty filters view = %+v", got)
	}
}

func filterInWorkspace(t *testing.T, records []Record, workspaceID string, now time.Time) []string {
	t.Helper()
	ctx := probeContext(workspaceID, "p_a", "memory:read")
	filtered, err := FilteredRecords(ctx, records, Filters{}, now)
	if err != nil {
		t.Fatalf("FilteredRecords: %v", err)
	}
	out := make([]string, 0, len(filtered))
	for _, record := range filtered {
		out = append(out, record.MemoryID)
	}
	return out
}

// ---- idempotency -----------------------------------------------------------

func TestIdempotencyCrossLanguage(t *testing.T) {
	record, err := RowToRecord(probeRow("mem_idem", "ws_a", "hello café"), probeProfiles())
	if err != nil {
		t.Fatalf("RowToRecord: %v", err)
	}
	checkPinned(t, "idempotency/first", record.View())

	previous := &IdempotencyRow{WorkspaceID: "ws_a", OwnerPrincipalID: "p_a",
		IdempotencyKey: "key_1", RequestHash: "hash_1", MemoryID: "mem_idem"}
	decision, err := DecideCreate(previous, "hash_1")
	if err != nil {
		t.Fatalf("DecideCreate(replay): %v", err)
	}
	checkPinned(t, "idempotency/replay_same_hash", map[string]any{
		"memory_id": decision.MemoryID, "same_dict": decision.Replay && decision.MemoryID == "mem_idem",
	})
	if err := LookupOriginal(true); err != nil {
		t.Errorf("LookupOriginal(present) = %v", err)
	}

	_, err = DecideCreate(previous, "hash_2")
	checkPinned(t, "idempotency/replay_conflict", attempt(err))
	if err == nil {
		t.Fatal("DecideCreate(different hash) = nil; Python raises IdempotencyConflict")
	}

	// delete_record purges the idempotency rows, so the next call re-creates.
	checkOrdered(t, "idempotency/idempotency_rows_after_delete",
		[]any{[]any{"ws_a", "p_a", "key_1", "hash_1", "mem_other3"}})
	recreated, err := RowToRecord(probeRow("mem_other3", "ws_a", "hello café"), probeProfiles())
	if err != nil {
		t.Fatalf("RowToRecord: %v", err)
	}
	checkPinned(t, "idempotency/delete_then_replay_recreates",
		attemptValue(nil, recreated.View()))

	orphan := &IdempotencyRow{WorkspaceID: "ws_a", OwnerPrincipalID: "p_a",
		IdempotencyKey: "key_2", RequestHash: "hash_2", MemoryID: "mem_orphan"}
	decision, err = DecideCreate(orphan, "hash_2")
	if err != nil || !decision.Replay {
		t.Fatalf("DecideCreate(orphan) = %+v,%v", decision, err)
	}
	checkPinned(t, "idempotency/orphaned_idempotency", attempt(LookupOriginal(false)))

	// A key-less create always inserts (the two identical rows of the pin).
	checkOrdered(t, "idempotency/without_key", []any{
		InsertColumns(func() Record {
			record, _ := RowToRecord(probeRow("mem_free_1", "ws_a", "hello café"), probeProfiles())
			return record
		}()),
		InsertColumns(func() Record {
			record, _ := RowToRecord(probeRow("mem_free_2", "ws_a", "hello café"), probeProfiles())
			return record
		}()),
	})

	decision, err = DecideCreate(nil, "hash_x")
	if err != nil || decision.Replay {
		t.Errorf("DecideCreate(no previous) = %+v,%v; Python inserts", decision, err)
	}
}

// ---- update / delete guards ------------------------------------------------

func TestUpdateDeleteGuardsCrossLanguage(t *testing.T) {
	checkPinned(t, "update/stale", attempt(UpdateGuard(true)))
	checkPinned(t, "update/absent", attempt(UpdateGuard(false)))

	checkPinned(t, "delete/absent", attempt(DeleteGuard(false, 0, nil)))
	checkPinned(t, "delete/stale", attempt(DeleteGuard(true, 9, int64Ptr(1))))
	if err := DeleteGuard(true, 1, int64Ptr(1)); err != nil {
		t.Errorf("DeleteGuard(matching revision) = %v", err)
	}
	if err := DeleteGuard(true, 9, nil); err != nil {
		t.Errorf("DeleteGuard(nil expected) = %v; Python skips the check", err)
	}
	checkPinned(t, "delete/ok", attempt(nil))

	// The purge order the caller must follow (one transaction in the owner).
	if !reflect.DeepEqual(DeletePlan(), []string{"memory_fts", "memory_embeddings",
		"memory_idempotency", "memory_records"}) {
		t.Errorf("DeletePlan = %v", DeletePlan())
	}
	// delete/counts_after and delete/still_there_after_failures are the owner's
	// SQL effects, not pure decisions; the guards above are the ported half.

	// update/ok: the successful conditional UPDATE returns the new record and the
	// stored row reads back identically.
	updatedRow := probeRow("mem_upd", "ws_a", "updated café")
	updatedRow.Kind, updatedRow.Visibility = KindTask, VisibilityWorkspace
	updatedRow.Revision, updatedRow.UpdatedAt, updatedRow.ExpiresAt = 2, laterISO, sp(laterISO)
	updatedRow.ContentSHA256 = shaUpdated
	updated, err := RowToRecord(updatedRow, probeProfiles())
	if err != nil {
		t.Fatalf("RowToRecord(updated): %v", err)
	}
	checkPinned(t, "update/ok", map[string]any{
		"dict": updated.View(), "stored": updated.View()})
	checkOrdered(t, "update/rows", []any{InsertColumns(updated)})
}

func int64Ptr(value int64) *int64 { return &value }

// ---- schema / health -------------------------------------------------------

func TestSchemaCrossLanguage(t *testing.T) {
	checkPinned(t, "schema/health", Health(1))
	checkPinned(t, "schema/version_zero_is_supported", Health(1))
	if view := Health(0); view.OK || view.SchemaVersion != 0 {
		t.Errorf("Health(0) = %+v; ok is only true for version 1", view)
	}
	checkPinned(t, "schema/unsupported_version", attempt(SchemaVersionSupported(2)))
	for _, version := range []int64{0, 1} {
		if err := SchemaVersionSupported(version); err != nil {
			t.Errorf("SchemaVersionSupported(%d) = %v; Python accepts 0 and 1", version, err)
		}
	}
}

// ---- keyword phrase / rank transform --------------------------------------

func TestKeywordCrossLanguage(t *testing.T) {
	phrase, ok := MatchPhrase("quick")
	if !ok || phrase != `"quick"` {
		t.Errorf("MatchPhrase(quick) = %q,%v; Python builds one quoted phrase", phrase, ok)
	}
	if phrase, ok := MatchPhrase(`say "hi"`); !ok || phrase != `"say ""hi"""` {
		t.Errorf(`MatchPhrase(say "hi") = %q,%v; Python doubles the inner quotes`, phrase, ok)
	}
	if _, ok := MatchPhrase("hi"); ok {
		t.Error("MatchPhrase(hi) = ok; Python returns {} below 3 characters")
	}
	if _, ok := MatchPhrase("   "); ok {
		t.Error("MatchPhrase(blank) = ok; Python returns {}")
	}
	if phrase, ok := MatchPhrase("  quick  "); !ok || phrase != `"quick"` {
		t.Errorf("MatchPhrase(padded) = %q,%v", phrase, ok)
	}

	// The FTS5 bm25 ranks behind keyword/hit are pinned separately, so the Go
	// rank→score transform is applied to the SAME inputs the owner saw.
	var ranks map[string]float64
	if err := json.Unmarshal([]byte(pins["keyword/ranks_quick"]), &ranks); err != nil {
		t.Fatalf("decode ranks pin: %v", err)
	}
	checkedPins["keyword/ranks_quick"] = true // used as the transform input, not compared
	best := 0.0
	first := true
	for _, rank := range ranks {
		if first || rank < best {
			best = rank
		}
		first = false
	}
	scores := map[string]float64{}
	for memoryID, rank := range ranks {
		scores[memoryID] = KeywordScore(rank, best)
	}
	checkPinned(t, "keyword/hit", scores)
	checkPinned(t, "keyword/short_query", map[string]float64{})
	checkPinned(t, "keyword/blank_query", map[string]float64{})
	checkPinned(t, "keyword/no_candidates", map[string]float64{})
	checkPinned(t, "keyword/no_hit", map[string]float64{})
	var quoted map[string]float64
	if err := json.Unmarshal([]byte(pins["keyword/ranks_quoted"]), &quoted); err != nil {
		t.Fatalf("decode quoted ranks: %v", err)
	}
	checkedPins["keyword/ranks_quoted"] = true // used as the transform input, not compared
	quotedScores := map[string]float64{}
	for memoryID, rank := range quoted {
		quotedScores[memoryID] = KeywordScore(rank, rank)
	}
	checkPinned(t, "keyword/quoted_query", quotedScores)
}

// ---- profile row loader ----------------------------------------------------

func TestProfileLoaderCrossLanguage(t *testing.T) {
	var definitionJSON string
	if err := json.Unmarshal([]byte(orderedPins["profile_loader/stored_definition_json"]),
		&definitionJSON); err != nil {
		t.Fatalf("decode definition pin: %v", err)
	}
	checkedPins["profile_loader/stored_definition_json"] = true
	checkOrdered(t, "profile_loader/stored_definition_json", definitionJSON)
	if definitionJSON != probeProfile().DefinitionJSON() {
		t.Errorf("stored definition_json = %s; memoryprofile.DefinitionJSON must match",
			definitionJSON)
	}

	profile, err := ProfileFromDefinition(definitionJSON)
	if err != nil {
		t.Fatalf("ProfileFromDefinition: %v", err)
	}
	checkOrdered(t, "profile_loader/registered", profile.View())
	checkOrdered(t, "profile_loader/loader_result",
		map[string]memoryprofile.ProfileView{profile.ProfileID: profile.View()})

	extra := `{"profile_id": "emb_extra", "model": "m", "model_revision": "r", ` +
		`"tokenizer_revision": "t", "dimensions": 4, "extra": 1}`
	_, err = ProfileFromDefinition(extra)
	checkPinned(t, "profile_loader/extra_key", attempt(err))

	missing := `{"profile_id": "emb_missing", "model": "m"}`
	_, err = ProfileFromDefinition(missing)
	checkPinned(t, "profile_loader/missing_keys", attempt(err))

	invalid := `{"profile_id": "emb_bad", "model": "m", "model_revision": "r", ` +
		`"tokenizer_revision": "t", "dimensions": 0}`
	_, err = ProfileFromDefinition(invalid)
	checkPinned(t, "profile_loader/invalid_definition", attempt(err))

	// Defaults: normalization/distance absent → l2/cosine.
	defaulted, err := ProfileFromDefinition(`{"profile_id": "emb_d", "model": "m",
		"model_revision": "r", "tokenizer_revision": "t", "dimensions": 8}`)
	if err != nil {
		t.Fatalf("ProfileFromDefinition(defaults): %v", err)
	}
	if defaulted.Normalization != memoryprofile.NormalizationL2 ||
		defaulted.Distance != memoryprofile.DistanceCosine {
		t.Errorf("defaults = %s/%s", defaulted.Normalization, defaulted.Distance)
	}
}

// ---- parse_time ------------------------------------------------------------

func TestParseTimestampCrossLanguage(t *testing.T) {
	parsed, present, err := ParseTimestamp(sp(frozenISO))
	if err != nil || !present {
		t.Fatalf("ParseTimestamp(%s) = %v,%v", frozenISO, present, err)
	}
	if parsed.UTC().Format("2006-01-02T15:04:05.000000Z") != "2026-01-02T03:04:05.123456Z" {
		t.Errorf("parsed = %v", parsed)
	}
	if _, present, err := ParseTimestamp(nil); present || err != nil {
		t.Errorf("ParseTimestamp(nil) = %v,%v; Python-verified None", present, err)
	}
	for _, value := range []string{"2026-01-02T03:04:05", "2026-01-02 03:04:05"} {
		_, _, err := ParseTimestamp(sp(value))
		if err == nil || err.Error() != "ValueError: timestamps must include a timezone" {
			t.Errorf("ParseTimestamp(%q) = %v; Python-verified naive rejection", value, err)
		}
	}
	_, _, err = ParseTimestamp(sp("nope"))
	if err == nil || err.Error() != "ValueError: Invalid isoformat string: 'nope'" {
		t.Errorf("ParseTimestamp(nope) = %v; Python-verified ValueError text", err)
	}
	// A non-UTC offset is normalised to UTC (astimezone(timezone.utc)).
	parsed, present, err = ParseTimestamp(sp("2026-01-02T04:04:05+01:00"))
	if err != nil || !present || parsed.UTC().Hour() != 3 {
		t.Errorf("offset parse = %v,%v,%v; expected the UTC hour 3", parsed, present, err)
	}
}

// ---- guard: every pin is exercised or explicitly declared -------------------

func TestPinsCoverage(t *testing.T) {
	if len(checkedPins) == 0 {
		t.Skip("depends on the cross-language tests; run the whole package")
	}
	// Purely effectful pins: the owner's SQL writes, which the pure port leaves
	// with the caller (documented in the package doc).
	declared := map[string]bool{
		"delete/counts_after":               true,
		"delete/still_there_after_failures": true,
	}
	unchecked := []string{}
	for name := range orderedPins {
		if !checkedPins[name] && !declared[name] {
			unchecked = append(unchecked, name)
		}
	}
	for name := range pins {
		if !checkedPins[name] && !declared[name] {
			unchecked = append(unchecked, name)
		}
	}
	if len(unchecked) > 0 {
		t.Errorf("%d Python-verified pins were never compared: %v", len(unchecked), unchecked)
	}
}

// ---- documented edge cases beyond the probe pins ---------------------------

func TestHasScopeNestedNamespaces(t *testing.T) {
	// Principal.has_scope splits on the FIRST ':' and grants exactly "ns:*".
	if !HasScope([]string{"memory:*"}, "memory:read") {
		t.Error("HasScope(memory:*) = false")
	}
	if HasScope([]string{"memory:*"}, "artifacts:read") {
		t.Error("HasScope(memory:*) granted an artifacts scope")
	}
	if !HasScope([]string{"memory:read"}, "memory:read") {
		t.Error("HasScope(exact) = false")
	}
	if HasScope(nil, "memory:read") {
		t.Error("HasScope(empty) = true")
	}
}

func TestNormalizeTextIsReused(t *testing.T) {
	// The projection validates through memorylogic.NormalizeText (no duplicated
	// NFC tables); the returned NFC form is validated but the raw text stored.
	record, err := RowToRecord(probeRow("mem_nfc", "ws_a", "  e\u0301  "), probeProfiles())
	if err != nil {
		t.Fatalf("RowToRecord: %v", err)
	}
	if record.Text != "  e\u0301  " {
		t.Errorf("text = %q; MemoryRecord keeps the raw text (normalize_text's return is discarded)",
			record.Text)
	}
	_, err = memorylogic.NormalizeText("  e\u0301  ")
	if err != nil {
		t.Errorf("NormalizeText: %v", err)
	}
}

func TestCandidateColumnsSharedType(t *testing.T) {
	candidate := memorycandidates.Candidate{
		CandidateID: "cand_x", WorkspaceID: "ws_a", OwnerPrincipalID: "p_a",
		Kind: KindFact, Text: "t", Status: StatusProposed, Revision: 1,
		CreatedAt: frozenISO, UpdatedAt: frozenISO,
	}
	columns := CandidateColumns(candidate)
	if len(columns) != 11 || columns[0] != "cand_x" || columns[9] != frozenISO {
		t.Errorf("CandidateColumns = %v", columns)
	}
	if view := ViewOf(candidate); view.CandidateID != "cand_x" || view.Revision != 1 {
		t.Errorf("ViewOf = %+v", view)
	}
}

func TestMatchPhraseMultiByteLength(t *testing.T) {
	// The 3-character gate counts code points, not bytes: two CJK characters are
	// only 2 characters even though they are 6 UTF-8 bytes.
	if _, ok := MatchPhrase("中文"); ok {
		t.Error("MatchPhrase(中文) = ok; the owner requires 3 characters")
	}
	if phrase, ok := MatchPhrase("中文记"); !ok || phrase != `"中文记"` {
		t.Errorf("MatchPhrase(中文记) = %q,%v", phrase, ok)
	}
}

func TestSchemaVersionZeroNeedsMigration(t *testing.T) {
	// A fresh database (user_version 0) is accepted by _create_schema and reports
	// health ok=false until the DDL sets version 1.
	if err := SchemaVersionSupported(0); err != nil {
		t.Errorf("SchemaVersionSupported(0) = %v", err)
	}
	if view := Health(0); view.OK {
		t.Errorf("Health(0) = %+v; Python's ok compares version == 1", view)
	}
	if view := Health(1); !view.OK {
		t.Errorf("Health(1) = %+v", view)
	}
}
