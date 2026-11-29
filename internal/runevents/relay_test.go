package runevents

// probe "relay_gate" / "relay_reports" / "repository_relay" pins. The repository
// pins come from the REAL SQLite RunRepository (pending_events /
// mark_events_published / prune_events against a throwaway db under testdata),
// so the Go decisions must reproduce SQLite's selection and rowcount.

import (
	"reflect"
	"testing"
)

func TestRelayValidationCrossLanguage(t *testing.T) {
	// probe "relay_gate".event_ids_truth_table (isinstance(list) and all(str)).
	type validCase struct {
		name  string
		body  any
		valid bool
	}
	eventIDCases := []validCase{
		{"none", nil, false},
		{"empty_object", map[string]any{}, false},
		{"empty_list", []any{"evt_a"}, false},
		{"ids_empty", map[string]any{"event_ids": []any{}}, true},
		{"ids_ok", map[string]any{"event_ids": []any{"evt_a", "evt_b"}}, true},
		{"ids_mixed", map[string]any{"event_ids": []any{"evt_a", int64(1)}}, false},
		{"ids_string", map[string]any{"event_ids": "evt_a"}, false},
		{"ids_null", map[string]any{"event_ids": nil}, false},
		{"ids_nested", map[string]any{"event_ids": []any{[]any{"a"}}}, false},
		{"body_is_list", []any{"evt_a"}, false},
	}
	const eventIDsMessage = "event_ids must be an array of strings"
	for _, testCase := range eventIDCases {
		ids, err := EventIDsFromBody(testCase.body)
		if testCase.valid {
			if err != nil {
				t.Errorf("%s: EventIDsFromBody err = %v; Python-verified valid", testCase.name, err)
			}
			continue
		}
		if err == nil {
			t.Errorf("%s: EventIDsFromBody = %v; Python-verified rejected", testCase.name, ids)
			continue
		}
		runErr := asRunError(t, err)
		if runErr.StatusCode != 400 || runErr.Code != "VALIDATION_FAILED" ||
			runErr.Message != eventIDsMessage || runErr.Retryable {
			t.Errorf("%s: error = {%d %s %q retryable=%v}; Python-verified {400 VALIDATION_FAILED %q false}",
				testCase.name, runErr.StatusCode, runErr.Code, runErr.Message, runErr.Retryable, eventIDsMessage)
		}
	}
	// Python-verified ids_ok / ids_empty content.
	if ids, err := EventIDsFromBody(map[string]any{"event_ids": []any{"evt_a", "evt_b"}}); err != nil ||
		!reflect.DeepEqual(ids, []string{"evt_a", "evt_b"}) {
		t.Errorf("ids_ok = %v, %v; Python-verified [evt_a evt_b]", ids, err)
	}
	if ids, err := EventIDsFromBody(map[string]any{"event_ids": []any{}}); err != nil || len(ids) != 0 {
		t.Errorf("ids_empty = %v, %v; Python-verified []", ids, err)
	}

	// probe "relay_gate".task_ids_truth_table
	const taskIDsMessage = "task_ids must be an array of strings"
	taskIDCases := []validCase{
		{"none", nil, false},
		{"empty", map[string]any{"task_ids": []any{}}, true},
		{"ok", map[string]any{"task_ids": []any{"t1", "t2"}}, true},
		{"int", map[string]any{"task_ids": []any{int64(1)}}, false},
		{"event_ids_only", map[string]any{"event_ids": []any{"e"}}, false},
	}
	for _, testCase := range taskIDCases {
		ids, err := ReportTaskIDsFromBody(testCase.body)
		if testCase.valid {
			if err != nil {
				t.Errorf("task_ids %s: err = %v; Python-verified valid", testCase.name, err)
			}
			continue
		}
		if err == nil {
			t.Errorf("task_ids %s: = %v; Python-verified rejected", testCase.name, ids)
			continue
		}
		runErr := asRunError(t, err)
		if runErr.StatusCode != 400 || runErr.Code != "VALIDATION_FAILED" || runErr.Message != taskIDsMessage {
			t.Errorf("task_ids %s: error = {%d %s %q}; Python-verified {400 VALIDATION_FAILED %q}",
				testCase.name, runErr.StatusCode, runErr.Code, runErr.Message, taskIDsMessage)
		}
	}

	// probe "relay_gate".event_ids_error / task_ids_error (RunError.to_dict)
	if got := mustJSON(t, obj("status", 400, "retryable", false,
		"error", obj("code", "VALIDATION_FAILED", "message", eventIDsMessage,
			"request_id", "req_probe", "retryable", false))); got != `{"status":400,"retryable":false,"error":{"code":"VALIDATION_FAILED","message":"event_ids must be an array of strings","request_id":"req_probe","retryable":false}}` {
		t.Errorf("event_ids error pin drifted: %s", got)
	}
}

func TestRelaySeamMissingCrossLanguage(t *testing.T) {
	// probe "relay_reports": both dispatch entry points raise 503
	// UPSTREAM_UNAVAILABLE "flow reports seam is not configured" (retryable).
	err := ReportsSeamMissing()
	if err.StatusCode != 503 || err.Code != "UPSTREAM_UNAVAILABLE" ||
		err.Message != "flow reports seam is not configured" || !err.Retryable {
		t.Errorf("ReportsSeamMissing = {%d %s %q retryable=%v}; Python-verified {503 UPSTREAM_UNAVAILABLE %q true}",
			err.StatusCode, err.Code, err.Message, err.Retryable, "flow reports seam is not configured")
	}
	if len(err.Details) != 0 || err.RunID != "" {
		t.Errorf("seam error details/run_id = %v/%q; Python-verified None/None", err.Details, err.RunID)
	}
}

func TestRelayEnvelopesCrossLanguage(t *testing.T) {
	// router.py response bodies ({"marked": n} / {"cleared": cleared}).
	if got, want := mustJSON(t, MarkedEnvelope(2)), `{"marked":2}`; got != want {
		t.Errorf("marked envelope = %q; Python-verified %q", got, want)
	}
	if got, want := mustJSON(t, MarkedEnvelope(0)), `{"marked":0}`; got != want {
		t.Errorf("marked envelope zero = %q; Python-verified %q", got, want)
	}
	if got, want := mustJSON(t, ClearedEnvelope([]string{"t1", "t2"})), `{"cleared":["t1","t2"]}`; got != want {
		t.Errorf("cleared envelope = %q; Python-verified %q", got, want)
	}
	if got, want := mustJSON(t, ClearedEnvelope(nil)), `{"cleared":[]}`; got != want {
		t.Errorf("empty cleared envelope = %q; Python-verified %q (JSONResponse renders [])", got, want)
	}
}

func TestMarkEventsPublishedCrossLanguage(t *testing.T) {
	// probe "repository_relay" against the real SQLite repository: three
	// unpublished rows, then mark-published calls in this order.
	events := []*PendingEvent{
		{EventID: "evt_0001", Seq: 1, OccurredAt: frozen},
		{EventID: "evt_0002", Seq: 2, OccurredAt: frozen},
		{EventID: "evt_0003", Seq: 3, OccurredAt: frozen},
	}
	// probe "repository_relay".pending_all / pending_limit_2
	if got, want := PendingEventIDs(events, 1000), []string{"evt_0001", "evt_0002", "evt_0003"}; !reflect.DeepEqual(got, want) {
		t.Errorf("pending_all = %v; Python-verified %v", got, want)
	}
	if got, want := PendingEventIDs(events, 2), []string{"evt_0001", "evt_0002"}; !reflect.DeepEqual(got, want) {
		t.Errorf("pending_limit_2 = %v; Python-verified %v", got, want)
	}
	// probe "repository_relay".mark_empty / mark_first / mark_first_again
	if got := MarkEventsPublished(events, nil); got != 0 {
		t.Errorf("mark_empty = %d; Python-verified 0", got)
	}
	if got := MarkEventsPublished(events, []string{"evt_0001"}); got != 1 {
		t.Errorf("mark_first = %d; Python-verified 1", got)
	}
	if got := MarkEventsPublished(events, []string{"evt_0001"}); got != 0 {
		t.Errorf("mark_first_again = %d; Python-verified 0 (published_at IS NULL filter)", got)
	}
	// probe "repository_relay".mark_mixed: duplicates collapse, unknown ids are
	// not counted.
	if got := MarkEventsPublished(events, []string{"evt_0002", "evt_0002", "evt_0003", "evt_missing"}); got != 2 {
		t.Errorf("mark_mixed = %d; Python-verified 2", got)
	}
	if got := MarkEventsPublished(events, []string{"evt_0001", "evt_0002", "evt_0003"}); got != 0 {
		t.Errorf("mark_all_again = %d; Python-verified 0", got)
	}
	// probe "repository_relay".pending_after
	if got := PendingEventIDs(events, 1000); len(got) != 0 {
		t.Errorf("pending_after = %v; Python-verified []", got)
	}
}

func TestPendingEventIDsOrderingAndLimit(t *testing.T) {
	// probe "repository_relay".prune_window_zero documents the durable
	// occurred_at ordering; here unpublished rows sort by occurred_at with seq as
	// the documented tie-break (SQLite leaves ties unspecified).
	events := []*PendingEvent{
		{EventID: "late", Seq: 3, OccurredAt: 300, Published: false},
		{EventID: "early", Seq: 1, OccurredAt: 100, Published: false},
		{EventID: "middle", Seq: 2, OccurredAt: 200, Published: true},
		{EventID: "tie", Seq: 4, OccurredAt: 100, Published: false},
	}
	if got, want := PendingEventIDs(events, 10), []string{"early", "tie", "late"}; !reflect.DeepEqual(got, want) {
		t.Errorf("pending order = %v; expected %v (occurred_at then seq, published rows excluded)", got, want)
	}
	if got, want := PendingEventIDs(events, 0), []string{}; !reflect.DeepEqual(got, want) {
		t.Errorf("pending limit 0 = %v; expected []", got)
	}
}
