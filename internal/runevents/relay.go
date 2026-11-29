package runevents

import (
	"sort"

	"atlas/internal/runstate"
)

// This file ports the additive relay faces of the run owner:
//
//	GET  /internal/v1/events/pending      → repository.pending_events
//	POST /internal/v1/events/mark-published → router.py validation + repository.mark_events_published
//	GET  /internal/v1/dispatch/reports/pending  → dispatch.reports_pending
//	POST /internal/v1/dispatch/reports/mark-reported → router.py validation + dispatch.reports_mark
//
// The run side owns only the input gate, the "pending/unpublished" selection and
// the {"marked": n} / {"cleared": [...]} projection. The employees-owned
// PendingReports gate (terminal-state-only add, view-before-report,
// REPORT_WITHOUT_VIEW / REPORT_UNKNOWN / idempotent mark_reported) lives in
// services/employees/loop.py and is deliberately NOT duplicated here; when that
// seam raises, the caller maps the domain error with the already-ported
// runorchestration.MapSeamError.

// PendingEvent is one durable outbox row as the pending/mark decisions need it.
// OccurredAt is the durable column (repository append wall time), not the
// envelope's occurred_at.
type PendingEvent struct {
	EventID    string
	Seq        int64
	Published  bool
	OccurredAt float64
}

// PendingEventIDs mirrors repository.pending_events:
//
//	SELECT envelope_json FROM run_events WHERE published_at IS NULL
//	ORDER BY occurred_at LIMIT ?
//
// only unpublished rows, ordered by the durable occurred_at column, capped at
// limit. SQLite leaves ties unspecified; seq order is used as the documented
// tie-break so the result is deterministic. limit <= 0 mirrors SQLite LIMIT 0
// (no rows) except that negative limits are an error in SQLite; Go returns an
// empty selection for limit <= 0.
func PendingEventIDs(events []*PendingEvent, limit int) []string {
	candidates := make([]*PendingEvent, 0, len(events))
	for _, event := range events {
		if !event.Published {
			candidates = append(candidates, event)
		}
	}
	sort.SliceStable(candidates, func(i, j int) bool {
		if candidates[i].OccurredAt != candidates[j].OccurredAt {
			return candidates[i].OccurredAt < candidates[j].OccurredAt
		}
		return candidates[i].Seq < candidates[j].Seq
	})
	if limit <= 0 {
		return []string{}
	}
	if len(candidates) > limit {
		candidates = candidates[:limit]
	}
	out := make([]string, len(candidates))
	for i, event := range candidates {
		out[i] = event.EventID
	}
	return out
}

// MarkEventsPublished mirrors repository.mark_events_published's decision:
//
//	if not event_ids: return 0
//	UPDATE run_events SET published_at=? WHERE event_id IN (...) AND published_at IS NULL
//
// returns the rowcount: distinct existing rows that were still unpublished (a
// repeated id in the list updates one row, an unknown id is not counted). The
// selected rows are flipped to Published in place; the timestamp write is
// caller I/O.
func MarkEventsPublished(events []*PendingEvent, eventIDs []string) int {
	if len(eventIDs) == 0 {
		return 0
	}
	wanted := make(map[string]bool, len(eventIDs))
	for _, eventID := range eventIDs {
		wanted[eventID] = true
	}
	marked := 0
	for _, event := range events {
		if event.Published || !wanted[event.EventID] {
			continue
		}
		event.Published = true
		marked++
	}
	return marked
}

// EventIDsFromBody mirrors router.py events_mark_published's input gate:
// body.get("event_ids") must be an array of strings, else 400 VALIDATION_FAILED
// "event_ids must be an array of strings". A non-dict body yields no value.
func EventIDsFromBody(body any) ([]string, error) {
	return stringArrayField(body, "event_ids", "event_ids must be an array of strings")
}

// ReportTaskIDsFromBody mirrors router.py reports_mark's input gate: body
// .get("task_ids") must be an array of strings, else 400 VALIDATION_FAILED
// "task_ids must be an array of strings".
func ReportTaskIDsFromBody(body any) ([]string, error) {
	return stringArrayField(body, "task_ids", "task_ids must be an array of strings")
}

// MarkedEnvelope returns the router's {"marked": n} response body.
func MarkedEnvelope(marked int) Obj {
	return Obj{{Key: "marked", Value: marked}}
}

// ClearedEnvelope returns the router's {"cleared": cleared} response body; the
// cleared ids themselves come from the employees PendingReports seam (kept in
// submission order by that owner).
func ClearedEnvelope(cleared []string) Obj {
	if cleared == nil {
		cleared = []string{} // Python list() renders [] not null
	}
	return Obj{{Key: "cleared", Value: cleared}}
}

// ValidationFailed mirrors errors.validation_failed: 400 VALIDATION_FAILED.
func ValidationFailed(message string) *runstate.Error {
	return &runstate.Error{StatusCode: 400, Code: "VALIDATION_FAILED", Message: message}
}

// ReportsSeamMissing mirrors dispatch.reports_pending/reports_mark when the flow
// seam exposes no `pending`: 503 UPSTREAM_UNAVAILABLE (retryable) with the
// verbatim message.
func ReportsSeamMissing() *runstate.Error {
	return &runstate.Error{
		StatusCode: 503,
		Code:       "UPSTREAM_UNAVAILABLE",
		Message:    "flow reports seam is not configured",
		Retryable:  true,
	}
}

func stringArrayField(body any, field, message string) ([]string, error) {
	var raw any
	switch dict := body.(type) {
	case map[string]any:
		raw = dict[field]
	case Obj:
		raw = nil
		for _, item := range dict {
			if item.Key == field {
				raw = item.Value
				break
			}
		}
	}
	switch list := raw.(type) {
	case []any:
		out := make([]string, 0, len(list))
		for _, item := range list {
			text, ok := item.(string)
			if !ok {
				return nil, ValidationFailed(message)
			}
			out = append(out, text)
		}
		return out, nil
	case []string:
		out := make([]string, len(list))
		copy(out, list)
		return out, nil
	default:
		return nil, ValidationFailed(message)
	}
}
