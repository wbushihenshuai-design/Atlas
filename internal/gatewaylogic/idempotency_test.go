package gatewaylogic

// Idempotency pins: see fingerprint_test.go's header for the cross-language
// protocol (probe_gatewaylogic.py, CPython 3.12.10, injected clocks). Case names
// (id_*, rs_*, er_*) match the probe's "case" fields.

import (
	"reflect"
	"testing"
)

func probeScope() Scope {
	return Scope{
		PrincipalID:    "usr_019b0000-0000-7000-8000-0000000000aa",
		Method:         "POST",
		CanonicalRoute: "/api/v1/runs",
		Key:            "test-run-key-0001",
	}
}

// probeStore returns a store whose clock starts at start; mutate *clock to
// advance time (the probe's clock list).
func probeStore(ttl int, start float64) (*Store, *float64) {
	now := start
	return NewStore(ttl, func() float64 { return now }), &now
}

func strPtr(value string) *string { return &value }
func intPtr(value int) *int       { return &value }

func assertRecord(t *testing.T, got *Record, want *Record) {
	t.Helper()
	if (got == nil) != (want == nil) {
		t.Fatalf("record presence = %v, want %v", got == nil, want == nil)
	}
	if got == nil {
		return
	}
	if got.Fingerprint != want.Fingerprint {
		t.Errorf("fingerprint = %q, want %q", got.Fingerprint, want.Fingerprint)
	}
	if got.State != want.State {
		t.Errorf("state = %q, want %q", got.State, want.State)
	}
	switch {
	case (got.StatusCode == nil) != (want.StatusCode == nil):
		t.Errorf("status_code = %v, want %v", got.StatusCode, want.StatusCode)
	case got.StatusCode != nil && *got.StatusCode != *want.StatusCode:
		t.Errorf("status_code = %d, want %d", *got.StatusCode, *want.StatusCode)
	}
	switch {
	case (got.OperationID == nil) != (want.OperationID == nil):
		t.Errorf("operation_id = %v, want %v", got.OperationID, want.OperationID)
	case got.OperationID != nil && *got.OperationID != *want.OperationID:
		t.Errorf("operation_id = %q, want %q", *got.OperationID, *want.OperationID)
	}
	if !reflect.DeepEqual(got.Body, want.Body) {
		t.Errorf("body = %#v, want %#v", got.Body, want.Body)
	}
	if !sameFloat(got.CreatedAt, want.CreatedAt) {
		t.Errorf("created_at = %v, want %v", got.CreatedAt, want.CreatedAt)
	}
	if !sameFloat(got.ExpiresAt, want.ExpiresAt) {
		t.Errorf("expires_at = %v, want %v", got.ExpiresAt, want.ExpiresAt)
	}
}

func TestStoreNewThenReplayCrossLanguage(t *testing.T) {
	// Python-verified ids: id_new, id_replay.
	store, _ := probeStore(10, 1000.0)
	scope := probeScope()
	outcome, record := store.Begin(scope, "fp-A", strPtr(probeRun))
	if outcome != OutcomeNew || record != nil {
		t.Fatalf("first begin = (%q, %v), want (new, nil)", outcome, record)
	}
	if store.Len() != 1 {
		t.Fatalf("live records = %d, want 1", store.Len())
	}
	store.Complete(scope, 202, map[string]any{"run_id": probeRun, "events_url": "x"})

	outcome, record = store.Begin(scope, "fp-A")
	if outcome != OutcomeReplay {
		t.Fatalf("second begin outcome = %q, want replay", outcome)
	}
	want := &Record{
		Fingerprint: "fp-A",
		State:       StateComplete,
		StatusCode:  intPtr(202),
		Body:        map[string]any{"run_id": probeRun, "events_url": "x"},
		OperationID: strPtr(probeRun),
		CreatedAt:   1000.0,
		ExpiresAt:   1010.0,
	}
	assertRecord(t, record, want)
	if store.Len() != 1 {
		t.Errorf("live records = %d, want 1", store.Len())
	}
}

func TestStoreReusedCrossLanguage(t *testing.T) {
	// Python-verified id_reused: a live in_flight record with a different
	// fingerprint is a 409 decision, and the existing record is returned.
	store, _ := probeStore(10, 1000.0)
	scope := probeScope()
	store.Begin(scope, "fp-A")
	outcome, record := store.Begin(scope, "fp-B")
	if outcome != OutcomeReused {
		t.Fatalf("outcome = %q, want reused", outcome)
	}
	assertRecord(t, record, &Record{
		Fingerprint: "fp-A",
		State:       StateInFlight,
		CreatedAt:   1000.0,
		ExpiresAt:   1010.0,
	})
	if store.Len() != 1 {
		t.Errorf("live records = %d, want 1", store.Len())
	}
}

func TestStoreInFlightCrossLanguage(t *testing.T) {
	// Python-verified id_in_flight: a second begin while the first executes keeps
	// the same record and reports in_flight (no second execution).
	store, _ := probeStore(10, 1000.0)
	scope := probeScope()
	store.Begin(scope, "fp-A", strPtr(probeRun))
	outcome, record := store.Begin(scope, "fp-A", strPtr(probeRun))
	if outcome != OutcomeInFlight {
		t.Fatalf("outcome = %q, want in_flight", outcome)
	}
	assertRecord(t, record, &Record{
		Fingerprint: "fp-A",
		State:       StateInFlight,
		OperationID: strPtr(probeRun),
		CreatedAt:   1000.0,
		ExpiresAt:   1010.0,
	})
	if store.Len() != 1 {
		t.Errorf("live records = %d, want 1", store.Len())
	}
}

func TestStoreAbortCrossLanguage(t *testing.T) {
	// Python-verified id_abort_then_live/id_abort_then_begin/id_abort_keeps_complete.
	store, _ := probeStore(10, 1000.0)
	scope := probeScope()
	store.Begin(scope, "fp-A")
	store.Abort(scope)
	if store.Len() != 0 {
		t.Fatalf("live records after abort = %d, want 0", store.Len())
	}
	if outcome, record := store.Begin(scope, "fp-A"); outcome != OutcomeNew || record != nil {
		t.Errorf("after abort begin = (%q, %v), want (new, nil)", outcome, record)
	}

	// id_abort_keeps_complete: a completed record must survive abort.
	completed, _ := probeStore(10, 1000.0)
	completed.Begin(scope, "fp-A")
	completed.Complete(scope, 202, map[string]any{"run_id": probeRun})
	completed.Abort(scope)
	if outcome, record := completed.Begin(scope, "fp-A"); outcome != OutcomeReplay {
		t.Errorf("completed record after abort = %q, want replay", outcome)
	} else if record == nil || record.StatusCode == nil || *record.StatusCode != 202 {
		t.Errorf("completed record lost its response: %#v", record)
	}
	if completed.Len() != 1 {
		t.Errorf("completed live records = %d, want 1", completed.Len())
	}

	// Unknown scopes are no-ops (id_missing_scope_noop).
	store.Complete(Scope{PrincipalID: "usr_9", Method: "POST", CanonicalRoute: "/x", Key: "k"}, 200, nil)
	store.Abort(Scope{PrincipalID: "usr_9", Method: "POST", CanonicalRoute: "/x", Key: "k"})
	if store.Len() != 1 {
		t.Errorf("live records = %d, want 1 (the record created above)", store.Len())
	}
}

func TestStoreReplayWindowCrossLanguage(t *testing.T) {
	// Python-verified id_ttl_before_expiry/id_ttl_at_expiry: the purge boundary is
	// expires_at <= now, i.e. the key is reusable AT the expiry instant.
	store, clock := probeStore(10, 1000.0)
	scope := probeScope()
	store.Begin(scope, "fp-A")
	store.Complete(scope, 202, map[string]any{"run_id": probeRun})
	*clock = 1009.999
	if outcome, _ := store.Begin(scope, "fp-A"); outcome != OutcomeReplay {
		t.Errorf("at 1009.999 outcome = %q, want replay", outcome)
	}
	*clock = 1010.0
	if outcome, _ := store.Begin(scope, "fp-A"); outcome != OutcomeNew {
		t.Errorf("at 1010.0 outcome = %q, want new", outcome)
	}
	if store.Len() != 1 {
		t.Errorf("live records = %d, want 1 (the new in_flight record)", store.Len())
	}
}

func TestStoreLazyPurgeCrossLanguage(t *testing.T) {
	// Python-verified id_purge_three_live/id_purge_lazy: purge is lazy and global
	// — a begin on one scope evicts every expired record.
	store, clock := probeStore(10, 1000.0)
	scope := probeScope()
	other := Scope{PrincipalID: "usr_2", Method: "POST", CanonicalRoute: "/api/v1/tools:execute", Key: "tool-key-0001"}
	third := Scope{PrincipalID: "usr_3", Method: "GET", CanonicalRoute: "/api/v1/runs/{run_id}", Key: "key-0000003"}
	for _, s := range []Scope{scope, other, third} {
		store.Begin(s, "fp-"+s.PrincipalID)
	}
	if store.Len() != 3 {
		t.Fatalf("live records = %d, want 3", store.Len())
	}
	*clock = 1010.0
	outcome, _ := store.Begin(scope, "fp-A")
	if outcome != OutcomeNew {
		t.Errorf("outcome = %q, want new (expired record purged)", outcome)
	}
	if store.Len() != 1 {
		t.Errorf("live records = %d, want 1 (only the fresh record)", store.Len())
	}
}

func TestStoreScopeIsolationCrossLanguage(t *testing.T) {
	// Python-verified id_scope_principal_a/id_scope_principal_b: the principal is
	// part of the scope, so the same key belongs to independent replay windows.
	store, _ := probeStore(10, 1000.0)
	scopeA := Scope{PrincipalID: "usr_1", Method: "POST", CanonicalRoute: "/api/v1/runs", Key: "test-run-key-0001"}
	scopeB := Scope{PrincipalID: "usr_2", Method: "POST", CanonicalRoute: "/api/v1/runs", Key: "test-run-key-0001"}
	if outcome, _ := store.Begin(scopeA, "fp-A"); outcome != OutcomeNew {
		t.Errorf("principal A outcome = %q, want new", outcome)
	}
	if outcome, _ := store.Begin(scopeB, "fp-A"); outcome != OutcomeNew {
		t.Errorf("principal B outcome = %q, want new", outcome)
	}
	if store.Len() != 2 {
		t.Errorf("live records = %d, want 2", store.Len())
	}
}

func TestStoreOperationIDCrossLanguage(t *testing.T) {
	// Python-verified id_operation_id_none/id_operation_id_empty: None stays None
	// (JSON null) and "" is stored (it is falsy only in in_flight_response).
	store, _ := probeStore(10, 1000.0)
	scope := probeScope()
	store.Begin(scope, "fp-A")
	live := store.records[scope]
	if live.OperationID != nil {
		t.Errorf("operation_id = %v, want nil", live.OperationID)
	}

	store2, _ := probeStore(10, 1000.0)
	store2.Begin(scope, "fp-A", strPtr(""))
	if record := store2.records[scope]; record.OperationID == nil || *record.OperationID != "" {
		t.Errorf("operation_id = %v, want pointer to empty string", record.OperationID)
	}
}

func TestResponseShapingCrossLanguage(t *testing.T) {
	// Python-verified rs_* cases (real replay_response / in_flight_response).
	cases := []struct {
		name        string
		build       func() Response
		wantStatus  int
		wantContent any
		wantHeaders map[string]string
	}{
		{
			name: "rs_replay_dict",
			build: func() Response {
				store, _ := probeStore(10, 1000.0)
				scope := probeScope()
				store.Begin(scope, "fp-A", strPtr(probeRun))
				store.Complete(scope, 202, map[string]any{"run_id": probeRun, "events_url": "https://gw/events"})
				return ReplayResponse(store.records[scope], probeReq)
			},
			wantStatus: 202,
			wantContent: map[string]any{
				"run_id": probeRun, "events_url": "https://gw/events", "replayed": true,
			},
			wantHeaders: replayHeaders(),
		},
		{
			name: "rs_replay_list",
			build: func() Response {
				store, _ := probeStore(10, 1000.0)
				scope := probeScope()
				store.Begin(scope, "fp-A")
				store.Complete(scope, 200, []any{1, 2, 3})
				return ReplayResponse(store.records[scope], probeReq)
			},
			wantStatus:  200,
			wantContent: []any{1, 2, 3},
			wantHeaders: replayHeaders(),
		},
		{
			name: "rs_replay_status_zero",
			build: func() Response {
				store, _ := probeStore(10, 1000.0)
				scope := probeScope()
				store.Begin(scope, "fp-A")
				store.Complete(scope, 0, map[string]any{"run_id": probeRun})
				return ReplayResponse(store.records[scope], probeReq)
			},
			wantStatus:  200, // status_code or 200
			wantContent: map[string]any{"run_id": probeRun, "replayed": true},
			wantHeaders: replayHeaders(),
		},
		{
			name: "rs_replay_body_none",
			build: func() Response {
				store, _ := probeStore(10, 1000.0)
				scope := probeScope()
				store.Begin(scope, "fp-A")
				store.Complete(scope, 204, nil)
				return ReplayResponse(store.records[scope], probeReq)
			},
			wantStatus:  204,
			wantContent: nil,
			wantHeaders: replayHeaders(),
		},
		{
			name: "rs_replay_overwrites_replayed",
			build: func() Response {
				store, _ := probeStore(10, 1000.0)
				scope := probeScope()
				store.Begin(scope, "fp-A")
				store.Complete(scope, 200, map[string]any{
					"run_id": probeRun, "meta": map[string]any{"nested": []any{1, 2}}, "replayed": false,
				})
				return ReplayResponse(store.records[scope], probeReq)
			},
			wantStatus: 200,
			wantContent: map[string]any{
				"run_id": probeRun, "meta": map[string]any{"nested": []any{1, 2}}, "replayed": true,
			},
			wantHeaders: replayHeaders(),
		},
		{
			name:        "rs_in_flight_run_id",
			build:       func() Response { return InFlightResponse(strPtr(probeRun), probeReq) },
			wantStatus:  202,
			wantContent: map[string]any{"status": "in_progress", "run_id": probeRun},
			wantHeaders: inFlightHeaders(),
		},
		{
			name:        "rs_in_flight_none_id",
			build:       func() Response { return InFlightResponse(nil, probeReq) },
			wantStatus:  202,
			wantContent: map[string]any{"status": "in_progress"},
			wantHeaders: inFlightHeaders(),
		},
		{
			name:        "rs_in_flight_empty_id",
			build:       func() Response { return InFlightResponse(strPtr(""), probeReq) },
			wantStatus:  202,
			wantContent: map[string]any{"status": "in_progress"},
			wantHeaders: inFlightHeaders(),
		},
		{
			name: "rs_in_flight_call_field",
			build: func() Response {
				return InFlightResponse(strPtr("call_019b0000-0000-7000-8000-00000000000c"), probeReq, "call_id")
			},
			wantStatus: 202,
			wantContent: map[string]any{
				"status": "in_progress", "call_id": "call_019b0000-0000-7000-8000-00000000000c",
			},
			wantHeaders: inFlightHeaders(),
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := tc.build()
			if got.StatusCode != tc.wantStatus {
				t.Errorf("status = %d, want %d", got.StatusCode, tc.wantStatus)
			}
			if !reflect.DeepEqual(got.Content, tc.wantContent) {
				t.Errorf("content = %#v, want %#v", got.Content, tc.wantContent)
			}
			if !reflect.DeepEqual(got.Headers, tc.wantHeaders) {
				t.Errorf("headers = %#v, want %#v", got.Headers, tc.wantHeaders)
			}
		})
	}
}

func replayHeaders() map[string]string {
	return map[string]string{"X-Request-ID": probeReq, "Idempotency-Replayed": "true"}
}

func inFlightHeaders() map[string]string {
	return map[string]string{"Retry-After": "1", "X-Request-ID": probeReq}
}

func TestHandleOutcomeCrossLanguage(t *testing.T) {
	// Mirrors the post-begin branch in service/gateway/v1.py _create_run (the
	// response shapes are pinned by the rs_* probes above).
	record := &Record{
		Fingerprint: "fp-A",
		State:       StateComplete,
		StatusCode:  intPtr(202),
		Body:        map[string]any{"run_id": probeRun},
		OperationID: strPtr(probeRun),
	}

	response, gatewayError, handled := HandleOutcome(OutcomeReused, record, strPtr(probeRun), probeReq)
	if !handled || gatewayError == nil {
		t.Fatalf("reused: handled=%v error=%v", handled, gatewayError)
	}
	if gatewayError.StatusCode != 409 || gatewayError.Code != CodeIdempotencyKeyReused ||
		gatewayError.Retryable || gatewayError.Message != "Idempotency-Key reused with a different request" {
		t.Errorf("reused error = %#v", gatewayError)
	}
	if len(response.Headers) != 0 || response.StatusCode != 0 {
		t.Errorf("reused response should be empty, got %#v", response)
	}

	response, gatewayError, handled = HandleOutcome(OutcomeInFlight, record, strPtr(probeRun), probeReq)
	if !handled || gatewayError != nil || response.StatusCode != 202 ||
		!reflect.DeepEqual(response.Content, map[string]any{"status": "in_progress", "run_id": probeRun}) {
		t.Errorf("in_flight = %#v, %v, %v", response, gatewayError, handled)
	}

	response, gatewayError, handled = HandleOutcome(OutcomeReplay, record, strPtr(probeRun), probeReq)
	if !handled || gatewayError != nil || response.StatusCode != 202 ||
		!reflect.DeepEqual(response.Content, map[string]any{"run_id": probeRun, "replayed": true}) {
		t.Errorf("replay = %#v, %v, %v", response, gatewayError, handled)
	}

	if _, _, handled = HandleOutcome(OutcomeReplay, nil, nil, probeReq); handled {
		t.Error("replay without a record must fall through to execution (Python: record is not None)")
	}
	if _, _, handled = HandleOutcome(OutcomeNew, nil, nil, probeReq); handled {
		t.Error("new must fall through to execution")
	}
}
