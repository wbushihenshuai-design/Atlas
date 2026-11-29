// Package schedulerstore is the Go port of the COMPLEMENTARY scheduler pure
// logic in services/scheduler/repository.py that internal/schedulerlogic does
// not already cover: the occurrence state machine (claim_queued, succeed/fail/
// mark_cancelled via _finish_running, mark_waiting, complete_waiting,
// request_cancel, retry, mark_interrupted), the G0 missed-run policy
// (enqueue_due's allow_run = read_only or not recovery, the existing-row
// idempotency rules, cancel_missed_queued_side_effects), the transactional
// outbox's pure half (_event envelope binding/serialization, list_events rowid
// ordering + limit guard, mark_events_published idempotent marking,
// list_occurrences ordering + state/limit guards, claim_queued ordering) and
// models.JobOutcome validation.
//
// It deliberately does NOT re-port schedulerlogic's ScheduleSpec validation,
// cron parsing, next_cron_after, initial_next, due_plan, parse_time/timestamp/
// iso_time. Those are imported and reused (Error/Spec are aliases; DuePlan and
// ISOTime are called), so there is a single source of truth for the scheduling
// math. This package is side-effect free: SQLite transactions, uuid generation
// and the poller/worker loop stay with the caller; clocks are injected (now
// float64 epoch seconds) and caller-generated ids are passed in, exactly like
// the Python owner reads time.time()/new_id() at the call site.
//
// Structured errors mirror models.SchedulerError via the schedulerlogic.Error
// alias (OCCURRENCE_NOT_CANCELLABLE / OCCURRENCE_NOT_RETRYABLE /
// STALE_OCCURRENCE_ATTEMPT / MISSED_RANGE_TOO_LARGE); router.py _http_error
// maps them to 404 (code ends NOT_FOUND) else 409 — reuse
// schedulerlogic.RouterStatus. Bare Python ValueErrors (limit/state guards,
// complete_waiting's missing error, JobOutcome validation) are mirrored as
// plain errors with identical message text (422 INVALID_REQUEST via
// RouterStatus).
//
// Known divergences (documented, not silently "fixed"):
//   - STALE_OCCURRENCE_ATTEMPT (retry's WHERE attempt=? race) is unreachable in
//     the pure single-snapshot model: the pre-read guard guarantees the
//     conditional update matches. It exists only under concurrent writers and
//     stays with the effectful owner; the guard predicate is mirrored.
//   - Python reads time.time() separately per UPDATE / occurred_at / created_at
//     site (sub-millisecond skew under a live clock). The port injects ONE now
//     per call; with a frozen clock (the probe) the values are identical.
//   - EnvelopeJSON mirrors json.dumps(envelope, separators=(",",":")) with the
//     default ensure_ascii=True (non-ASCII → lower-case \uXXXX, astral →
//     surrogate pairs, \b/\f short escapes, no HTML escaping). Payload values
//     are the owner's emitted subset: None/bool/int/str. Float payloads are not
//     emitted by this owner and are rejected (Python float repr formatting is
//     out of scope). Input strings must be valid UTF-8.
//   - SQL ORDER BY ties: occurrence_id/event_id are primary keys, so
//     (scheduled_for, occurrence_id) and rowid orderings are total; Go sorts
//     mirror them exactly. claim_queued's LIMIT is passed to SQLite by the
//     owner; negative LIMIT means "no upper bound" in SQLite (pinned), while
//     service._dispatch always clamps to max(0, ...).
//   - list_events/list_occurrences return rows, not parsed envelope dicts;
//     JSON decoding is caller I/O. The ordering/filter/limit logic is the port.
//   - Occurrence nullable columns use Go pointers (nil = SQL NULL). Python
//     distinguishes NULL from ” (e.g. complete_waiting(succeeded=True) stores
//     error_message=” while succeed() stores NULL) — mirrored, not collapsed.
package schedulerstore

import (
	"fmt"
	"sort"
	"strings"

	"atlas/internal/schedulerlogic"
)

// Error/Spec are re-exported from schedulerlogic (single source of truth:
// models.SchedulerError and the scheduling half of models.ScheduleSpec).
type (
	Error = schedulerlogic.Error
	Spec  = schedulerlogic.Spec
)

// RouterStatus is re-exported for the router._http_error mapping.
var RouterStatus = schedulerlogic.RouterStatus

// Repository binding defaults mirrored from repository.py (single-tenant dev
// baseline; the gateway binds real values in production).
const (
	LocalDevWorkspaceID = "ws_00000000-0000-7000-8000-000000000000"
	LocalDevPrincipalID = "svc_00000000-0000-7000-8000-000000000000"
)

// Occurrence states mirrored from models.OccurrenceState.
const (
	Queued      = "queued"
	Running     = "running"
	Waiting     = "waiting"
	Succeeded   = "succeeded"
	Failed      = "failed"
	Cancelled   = "cancelled"
	Interrupted = "interrupted"
)

// Terminal mirrors models.TERMINAL_STATES {succeeded, failed, cancelled}.
// "interrupted" is NOT terminal (it is retryable and cancellable).
func Terminal(state string) bool {
	return state == Succeeded || state == Failed || state == Cancelled
}

// ValidState reports membership in OccurrenceState (list_occurrences' guard).
func ValidState(state string) bool {
	switch state {
	case Queued, Running, Waiting, Succeeded, Failed, Cancelled, Interrupted:
		return true
	}
	return false
}

// Occurrence mirrors one occurrences row. Nullable columns are pointers
// (nil = SQL NULL); CancelRequested is the bool form of the INTEGER column.
type Occurrence struct {
	OccurrenceID    string
	ScheduleID      string
	ScheduledFor    float64
	State           string
	Attempt         int64
	CancelRequested bool
	Output          string
	ErrorCode       *string
	ErrorMessage    *string
	CreatedAt       float64
	StartedAt       *float64
	FinishedAt      *float64
	UpdatedAt       float64
	RequestID       *string
}

// ScheduledAt mirrors _occurrence's derived "scheduled_at" = iso_time(scheduled_for).
func (o Occurrence) ScheduledAt() (string, error) {
	return schedulerlogic.ISOTime(o.ScheduledFor)
}

func strPtr(s string) *string   { return &s }
func f64Ptr(f float64) *float64 { return &f }

// KV is one insertion-ordered payload entry (Python dict order is preserved).
type KV struct {
	Key   string
	Value any // nil | bool | int | int64 | string (the owner's emitted subset)
}

// EventPlan is the pure half of repository._event: which event type fires and
// its payload. Envelope binding/serialization is BuildEnvelope/EnvelopeJSON;
// the transactional INSERT stays with the caller.
type EventPlan struct {
	Type    string
	Payload []KV
}

// ClaimQueued mirrors claim_queued's per-row conditional UPDATE
// (WHERE attempt=? AND state='queued' AND cancel_requested=0; the attempt bind
// is the row's own attempt, so it always matches a fresh snapshot). On success:
// state=running, started_at=COALESCE(started_at, now) — a retry keeps its
// ORIGINAL started_at because retry does not reset it — finished_at=NULL,
// updated_at=now; event schedule.occurrence.started {attempt}.
func ClaimQueued(o *Occurrence, now float64) (bool, *EventPlan) {
	if o.State != Queued || o.CancelRequested {
		return false, nil
	}
	o.State = Running
	if o.StartedAt == nil {
		o.StartedAt = f64Ptr(now)
	}
	o.FinishedAt = nil
	o.UpdatedAt = now
	return true, &EventPlan{Type: "schedule.occurrence.started",
		Payload: []KV{{"attempt", o.Attempt}}}
}

// Succeed mirrors succeed → _finish_running("succeeded", output, None, None).
func Succeed(o *Occurrence, attempt int64, output string, now float64) (bool, *EventPlan) {
	return finishRunning(o, attempt, Succeeded, output, nil, nil, now)
}

// Fail mirrors fail → _finish_running("failed", "", code, message).
func Fail(o *Occurrence, attempt int64, code, message string, now float64) (bool, *EventPlan) {
	return finishRunning(o, attempt, Failed, "", strPtr(code), strPtr(message), now)
}

// MarkCancelled mirrors mark_cancelled → _finish_running("cancelled", "",
// "CANCELLED", "cancellation requested"). The cancel_requested=0 guard does
// NOT apply to the cancelled target (only succeeded/failed).
func MarkCancelled(o *Occurrence, attempt int64, now float64) (bool, *EventPlan) {
	return finishRunning(o, attempt, Cancelled, "", strPtr("CANCELLED"), strPtr("cancellation requested"), now)
}

// finishRunning mirrors _finish_running: WHERE attempt=? AND state='running'
// plus AND cancel_requested=0 when the target is succeeded/failed.
func finishRunning(o *Occurrence, attempt int64, state, output string, code, message *string, now float64) (bool, *EventPlan) {
	guard := state == Succeeded || state == Failed
	if o.State != Running || o.Attempt != attempt || (guard && o.CancelRequested) {
		return false, nil
	}
	o.State = state
	o.Output = output
	o.ErrorCode = code
	o.ErrorMessage = message
	o.FinishedAt = f64Ptr(now)
	o.UpdatedAt = now
	return true, &EventPlan{Type: "schedule.occurrence." + state,
		Payload: []KV{{"attempt", attempt}, {"error_code", deref(code)}}}
}

func deref(s *string) any {
	if s == nil {
		return nil
	}
	return *s
}

// MarkWaiting mirrors mark_waiting: running → waiting with output; NO
// finished_at write (it stays NULL); event schedule.occurrence.waiting.
func MarkWaiting(o *Occurrence, attempt int64, output string, now float64) (bool, *EventPlan) {
	if o.State != Running || o.Attempt != attempt || o.CancelRequested {
		return false, nil
	}
	o.State = Waiting
	o.Output = output
	o.UpdatedAt = now
	return true, &EventPlan{Type: "schedule.occurrence.waiting",
		Payload: []KV{{"attempt", attempt}}}
}

// CompleteWaiting mirrors complete_waiting: the bare ValueError guard first
// ("failed waiting completion requires an error"), then waiting → succeeded/
// failed with cancel_requested=0. error_code is NULL on success, "JOB_FAILED"
// on failure; error_message is the error parameter VERBATIM — ” (not NULL) on
// success. Event payload carries {"attempt", "from": "waiting"}.
func CompleteWaiting(o *Occurrence, attempt int64, succeeded bool, output, errorText string, now float64) (bool, *EventPlan, error) {
	if !succeeded && errorText == "" {
		return false, nil, fmt.Errorf("failed waiting completion requires an error")
	}
	if o.State != Waiting || o.Attempt != attempt || o.CancelRequested {
		return false, nil, nil
	}
	state := Failed
	if succeeded {
		state = Succeeded
	}
	o.State = state
	o.Output = output
	if succeeded {
		o.ErrorCode = nil
	} else {
		o.ErrorCode = strPtr("JOB_FAILED")
	}
	o.ErrorMessage = strPtr(errorText)
	o.FinishedAt = f64Ptr(now)
	o.UpdatedAt = now
	return true, &EventPlan{Type: "schedule.occurrence." + state,
		Payload: []KV{{"attempt", attempt}, {"from", "waiting"}}}, nil
}

// RequestCancel mirrors request_cancel: terminal states raise
// OCCURRENCE_NOT_CANCELLABLE "occurrence is {state}"; interrupted → cancelled
// (cancel_requested is LEFT UNCHANGED); running → cancel_requested=1 only
// (the worker finishes the cancellation); queued/waiting → cancelled with
// cancel_requested=1. error_code is always "CANCELLED", error_message the
// reason. Events: cancelled {reason} or cancel_requested {reason}.
func RequestCancel(o *Occurrence, reason string, now float64) (*EventPlan, error) {
	if Terminal(o.State) {
		return nil, &Error{Code: "OCCURRENCE_NOT_CANCELLABLE", Message: "occurrence is " + o.State}
	}
	switch o.State {
	case Interrupted:
		o.State = Cancelled
		o.ErrorCode = strPtr("CANCELLED")
		o.ErrorMessage = strPtr(reason)
		o.FinishedAt = f64Ptr(now)
		o.UpdatedAt = now
	case Running:
		o.CancelRequested = true
		o.UpdatedAt = now
		return &EventPlan{Type: "schedule.occurrence.cancel_requested",
			Payload: []KV{{"reason", reason}}}, nil
	default: // queued, waiting
		o.State = Cancelled
		o.CancelRequested = true
		o.ErrorCode = strPtr("CANCELLED")
		o.ErrorMessage = strPtr(reason)
		o.FinishedAt = f64Ptr(now)
		o.UpdatedAt = now
	}
	return &EventPlan{Type: "schedule.occurrence.cancelled",
		Payload: []KV{{"reason", reason}}}, nil
}

// Retry mirrors retry: only failed/cancelled/interrupted are retryable (else
// OCCURRENCE_NOT_RETRYABLE "cannot retry {state}"); state=queued, attempt+1,
// cancel_requested=0, output=”, error_code/message/finished_at=NULL,
// updated_at=now. started_at is NOT reset (the next claim keeps it via
// COALESCE). Event schedule.occurrence.queued {retry_attempt: attempt+1}.
// The STALE_OCCURRENCE_ATTEMPT race is concurrency-only (see package doc).
func Retry(o *Occurrence, now float64) (*EventPlan, error) {
	if o.State != Failed && o.State != Cancelled && o.State != Interrupted {
		return nil, &Error{Code: "OCCURRENCE_NOT_RETRYABLE", Message: "cannot retry " + o.State}
	}
	next := o.Attempt + 1
	o.State = Queued
	o.Attempt = next
	o.CancelRequested = false
	o.Output = ""
	o.ErrorCode = nil
	o.ErrorMessage = nil
	o.FinishedAt = nil
	o.UpdatedAt = now
	return &EventPlan{Type: "schedule.occurrence.queued",
		Payload: []KV{{"retry_attempt", next}}}, nil
}

// MarkInterrupted mirrors mark_interrupted: running → interrupted with
// error_code "INTERRUPTED" / error_message "process restart"; the attempt bind
// is optional (nil = SQL NULL → any attempt). cancel_requested is NOT checked.
func MarkInterrupted(o *Occurrence, attempt *int64, now float64) (bool, *EventPlan) {
	if o.State != Running || (attempt != nil && o.Attempt != *attempt) {
		return false, nil
	}
	o.State = Interrupted
	o.ErrorCode = strPtr("INTERRUPTED")
	o.ErrorMessage = strPtr("process restart")
	o.FinishedAt = f64Ptr(now)
	o.UpdatedAt = now
	return true, &EventPlan{Type: "schedule.occurrence.interrupted",
		Payload: []KV{{"reason", "process restart"}}}
}

// CancelMissedQueued mirrors one row of cancel_missed_queued_side_effects:
// rows whose schedule is missing or read_only are skipped; a queued
// side-effecting occurrence left over from the previous boot is cancelled with
// MISSED_SIDE_EFFECT (G0: no dispatch after restart). Event
// schedule.occurrence.cancelled {reason: MISSED_SIDE_EFFECT, phase: recovery}.
func CancelMissedQueued(o *Occurrence, scheduleMissing, readOnly bool, now float64) (bool, *EventPlan) {
	if scheduleMissing || readOnly || o.State != Queued {
		return false, nil
	}
	o.State = Cancelled
	o.ErrorCode = strPtr("MISSED_SIDE_EFFECT")
	o.ErrorMessage = strPtr("queued side-effecting occurrence missed across restart; no automatic backfill")
	o.FinishedAt = f64Ptr(now)
	o.UpdatedAt = now
	return true, &EventPlan{Type: "schedule.occurrence.cancelled",
		Payload: []KV{{"reason", "MISSED_SIDE_EFFECT"}, {"phase", "recovery"}}}
}

// EnqueueDueInput carries repository.enqueue_due's bindings. Existing is the
// row at (schedule_id, latest) or nil; the New* ids are caller-generated uuids
// used only when a fresh row is inserted.
type EnqueueDueInput struct {
	ScheduleID      string
	Spec            Spec
	ReadOnly        bool // spec.read_only (omitted from schedulerlogic.Spec)
	Enabled         bool
	NextRunAt       float64
	Now             float64
	Recovery        bool
	Existing        *Occurrence
	NewOccurrenceID string
	NewRequestID    string
}

// EnqueueDueResult mirrors enqueue_due's return dict plus the write decisions.
// Planned=false is Python's None (disabled schedule or nothing due; next_run_at
// is then NOT advanced). Inserted marks the fresh-row INSERT; CancelledExisting
// marks the recovery cancellation of an already-queued row.
type EnqueueDueResult struct {
	Planned           bool
	Occurrence        Occurrence
	Inserted          bool
	CancelledExisting bool
	DueCount          int
	Coalesced         int
	AutomaticBackfill bool
	NextRunAt         float64 // first_future from due_plan
	Event             *EventPlan
}

// EnqueueDue mirrors enqueue_due's pure decision: due_plan (schedulerlogic) →
// G0 allow_run = read_only or not recovery → insert-or-reuse the occurrence at
// the LATEST due timestamp (coalescing missed runs) → advance next_run_at →
// emit occurrence.queued (only when inserting or reusing a non-queued row) or
// missed.skipped. MISSED_RANGE_TOO_LARGE / CRON_NO_OCCURRENCE propagate from
// due_plan unchanged.
func EnqueueDue(in EnqueueDueInput) (EnqueueDueResult, error) {
	if !in.Enabled {
		return EnqueueDueResult{}, nil
	}
	plan, err := schedulerlogic.DuePlan(in.Spec, in.NextRunAt, in.Now)
	if err != nil {
		return EnqueueDueResult{}, err
	}
	if plan.Count == 0 || !plan.HasLatest {
		return EnqueueDueResult{}, nil
	}
	allowRun := in.ReadOnly || !in.Recovery
	state, code, message := Queued, (*string)(nil), (*string)(nil)
	if !allowRun {
		state = Cancelled
		code = strPtr("MISSED_SIDE_EFFECT")
		message = strPtr(fmt.Sprintf("skipped %d missed side-effecting occurrence(s); no automatic backfill", plan.Count))
	}
	res := EnqueueDueResult{
		DueCount: plan.Count, Coalesced: max(0, plan.Count-1),
		AutomaticBackfill: allowRun, NextRunAt: plan.FirstFuture,
	}
	if in.Existing == nil {
		res.Inserted = true
		res.Occurrence = Occurrence{
			OccurrenceID: in.NewOccurrenceID, ScheduleID: in.ScheduleID,
			ScheduledFor: plan.Latest, State: state, Attempt: 1,
			ErrorCode: code, ErrorMessage: message,
			CreatedAt: in.Now, UpdatedAt: in.Now, RequestID: strPtr(in.NewRequestID),
		}
	} else {
		res.Occurrence = *in.Existing
		if in.Recovery && !allowRun && in.Existing.State == Queued {
			res.CancelledExisting = true
			res.Occurrence.State = Cancelled
			res.Occurrence.ErrorCode = code
			res.Occurrence.ErrorMessage = message
			res.Occurrence.FinishedAt = f64Ptr(in.Now)
			res.Occurrence.UpdatedAt = in.Now
		}
	}
	scheduledAt, err := res.Occurrence.ScheduledAt()
	if err != nil {
		return EnqueueDueResult{}, err
	}
	if allowRun {
		if in.Existing == nil || in.Existing.State != Queued {
			res.Event = &EventPlan{Type: "schedule.occurrence.queued",
				Payload: []KV{{"scheduled_at", scheduledAt}, {"due_count", plan.Count},
					{"coalesced", res.Coalesced}, {"recovery", in.Recovery}}}
		}
	} else {
		res.Event = &EventPlan{Type: "schedule.missed.skipped",
			Payload: []KV{{"due_count", plan.Count}, {"coalesced", res.Coalesced},
				{"reason", "MISSED_SIDE_EFFECT"}}}
	}
	res.Planned = true
	return res, nil
}

// Trigger mirrors trigger's INSERT ... ON CONFLICT(schedule_id, scheduled_for)
// DO NOTHING: an existing row at scheduled_for=now is returned unchanged with
// NO event; otherwise a fresh queued row is inserted (Attempt=1, Output=”,
// CancelRequested=false are the column defaults) and occurrence.queued fires
// with {scheduled_at, trigger: true}. Trigger does NOT check enabled.
func Trigger(existing *Occurrence, scheduleID string, now float64, newOccurrenceID, newRequestID string) (Occurrence, bool, *EventPlan, error) {
	if existing != nil {
		return *existing, false, nil, nil
	}
	scheduledAt, err := schedulerlogic.ISOTime(now)
	if err != nil {
		return Occurrence{}, false, nil, err
	}
	o := Occurrence{
		OccurrenceID: newOccurrenceID, ScheduleID: scheduleID,
		ScheduledFor: now, State: Queued, Attempt: 1,
		CreatedAt: now, UpdatedAt: now, RequestID: strPtr(newRequestID),
	}
	return o, true, &EventPlan{Type: "schedule.occurrence.queued",
		Payload: []KV{{"scheduled_at", scheduledAt}, {"trigger", true}}}, nil
}

// ValidateJobOutcome mirrors models.JobOutcome.__post_init__: state must be
// succeeded/failed/waiting; a failed outcome requires a non-empty error.
func ValidateJobOutcome(state, errorText string) error {
	if state != Succeeded && state != Failed && state != Waiting {
		return fmt.Errorf("job outcome must be succeeded, failed or waiting")
	}
	if state == Failed && errorText == "" {
		return fmt.Errorf("failed outcome requires an error")
	}
	return nil
}

// EventRow mirrors one scheduler_events row. Slice order IS rowid (insertion)
// order — list_events' ordering domain.
type EventRow struct {
	EventID      string
	ScheduleID   string
	OccurrenceID *string // nullable
	EnvelopeJSON string
	PublishedAt  *float64
	CreatedAt    float64
}

// ListEvents mirrors list_events: limit guard 1..10000 (bare ValueError),
// truthy schedule_id/occurrence_id filters (” = no filter), unpublished_only
// → published_at IS NULL, ORDER BY rowid (insertion order, NOT timestamps),
// LIMIT. Rows are returned in order; envelope JSON decoding is caller I/O.
func ListEvents(rows []EventRow, scheduleID, occurrenceID string, unpublishedOnly bool, limit int) ([]EventRow, error) {
	if limit < 1 || limit > 10_000 {
		return nil, fmt.Errorf("limit must be between 1 and 10000")
	}
	out := []EventRow{}
	for _, r := range rows {
		if scheduleID != "" && r.ScheduleID != scheduleID {
			continue
		}
		if occurrenceID != "" && (r.OccurrenceID == nil || *r.OccurrenceID != occurrenceID) {
			continue
		}
		if unpublishedOnly && r.PublishedAt != nil {
			continue
		}
		out = append(out, r)
		if len(out) == limit {
			break
		}
	}
	return out, nil
}

// MarkPublished mirrors mark_events_published: empty ids → 0 without reading
// the clock; each id marks its (unique) event row only when published_at IS
// NULL, all with the SAME now; duplicates/unknown ids mark nothing. Returns
// the marked count (rowcount sum).
func MarkPublished(rows []EventRow, ids []string, now float64) int {
	if len(ids) == 0 {
		return 0
	}
	marked := 0
	for _, id := range ids {
		for i := range rows {
			if rows[i].EventID == id && rows[i].PublishedAt == nil {
				rows[i].PublishedAt = f64Ptr(now)
				marked++
				break
			}
		}
	}
	return marked
}

// ListOccurrences mirrors list_occurrences: limit guard 1..1000, state guard
// against OccurrenceState (bare ValueErrors), truthy filters, ORDER BY
// scheduled_for DESC, occurrence_id ASC, LIMIT.
func ListOccurrences(rows []Occurrence, scheduleID, state string, limit int) ([]Occurrence, error) {
	if limit < 1 || limit > 1000 {
		return nil, fmt.Errorf("limit must be between 1 and 1000")
	}
	if state != "" && !ValidState(state) {
		return nil, fmt.Errorf("invalid occurrence state")
	}
	filtered := []Occurrence{}
	for _, o := range rows {
		if scheduleID != "" && o.ScheduleID != scheduleID {
			continue
		}
		if state != "" && o.State != state {
			continue
		}
		filtered = append(filtered, o)
	}
	sort.SliceStable(filtered, func(i, j int) bool {
		if filtered[i].ScheduledFor != filtered[j].ScheduledFor {
			return filtered[i].ScheduledFor > filtered[j].ScheduledFor
		}
		return filtered[i].OccurrenceID < filtered[j].OccurrenceID
	})
	if limit < len(filtered) {
		filtered = filtered[:limit]
	}
	return filtered, nil
}

// ClaimOrder mirrors claim_queued's SELECT: state='queued' ORDER BY
// scheduled_for ASC, occurrence_id ASC LIMIT ?. The SELECT does NOT filter
// cancel_requested — that guard lives in the per-row UPDATE (ClaimQueued), so
// a cancel_requested row is selected and then rejected. SQLite negative LIMIT
// means "no upper bound" (pinned); the service always clamps to max(0, ...).
func ClaimOrder(rows []Occurrence, limit int) []Occurrence {
	filtered := []Occurrence{}
	for _, o := range rows {
		if o.State == Queued {
			filtered = append(filtered, o)
		}
	}
	sort.SliceStable(filtered, func(i, j int) bool {
		if filtered[i].ScheduledFor != filtered[j].ScheduledFor {
			return filtered[i].ScheduledFor < filtered[j].ScheduledFor
		}
		return filtered[i].OccurrenceID < filtered[j].OccurrenceID
	})
	if limit >= 0 && limit < len(filtered) {
		filtered = filtered[:limit]
	}
	return filtered
}

// EnvelopeInput carries repository._event's bindings. EventID/NewRequestID are
// caller-generated uuids; Now is the injected clock (occurred_at = iso_time).
type EnvelopeInput struct {
	ScheduleID            string
	Occurrence            *Occurrence // nil for schedule-level events
	SpecWorkspaceID       string      // spec.workspace_id ('' = None)
	SpecPrincipalID       string      // spec.principal_id ('' = None)
	ConfiguredWorkspaceID string      // repository workspace_id ('' → LocalDev)
	ConfiguredPrincipalID string      // repository principal_id ('' → LocalDev)
	EventType             string
	Payload               []KV
	Now                   float64
	EventID               string
	NewRequestID          string
}

// Envelope is the pure binding decision of _event. NeedsOccurrenceRequestID
// marks the lazy UPDATE occurrences SET request_id=? for old rows (the
// concrete uuid is the caller's NewRequestID).
type Envelope struct {
	EventID                  string
	RequestID                string
	NeedsOccurrenceRequestID bool
	WorkspaceID              string
	PrincipalID              string
	OccurredAt               string
	Type                     string
	Payload                  []KV
}

func orDefault(value, configured, localDev string) string {
	if configured == "" {
		configured = localDev
	}
	if value == "" {
		return configured
	}
	return value
}

// BuildEnvelope mirrors _event: request_id = occurrence.request_id when truthy
// (nil AND ” are falsy → regenerate + persist); occurrence=None → a fresh
// request_id per event; workspace/principal = spec value or repository binding
// (configured or LOCAL_DEV defaults); run_id/parent_run_id=None, seq=0,
// schema_version=1, producer="scheduler", persistence="durable".
func BuildEnvelope(in EnvelopeInput) (Envelope, error) {
	occurredAt, err := schedulerlogic.ISOTime(in.Now)
	if err != nil {
		return Envelope{}, err
	}
	env := Envelope{
		EventID:     in.EventID,
		WorkspaceID: orDefault(in.SpecWorkspaceID, in.ConfiguredWorkspaceID, LocalDevWorkspaceID),
		PrincipalID: orDefault(in.SpecPrincipalID, in.ConfiguredPrincipalID, LocalDevPrincipalID),
		OccurredAt:  occurredAt,
		Type:        in.EventType,
		Payload:     in.Payload,
	}
	requestID := ""
	if in.Occurrence != nil && in.Occurrence.RequestID != nil {
		requestID = *in.Occurrence.RequestID
	}
	if requestID == "" {
		requestID = in.NewRequestID
		env.NeedsOccurrenceRequestID = in.Occurrence != nil
	}
	env.RequestID = requestID
	return env, nil
}

// EnvelopeJSON mirrors json.dumps(envelope, separators=(",", ":")) — insertion
// key order, compact separators, ensure_ascii=True. See the package doc for
// the escaping contract and the float-payload limitation.
func EnvelopeJSON(env Envelope) (string, error) {
	var b strings.Builder
	b.WriteString(`{"event_id":`)
	b.WriteString(pyJSONString(env.EventID))
	b.WriteString(`,"request_id":`)
	b.WriteString(pyJSONString(env.RequestID))
	b.WriteString(`,"workspace_id":`)
	b.WriteString(pyJSONString(env.WorkspaceID))
	b.WriteString(`,"principal_id":`)
	b.WriteString(pyJSONString(env.PrincipalID))
	b.WriteString(`,"run_id":null,"parent_run_id":null,"seq":0,"type":`)
	b.WriteString(pyJSONString(env.Type))
	b.WriteString(`,"schema_version":1,"occurred_at":`)
	b.WriteString(pyJSONString(env.OccurredAt))
	b.WriteString(`,"producer":"scheduler","persistence":"durable","payload":{`)
	for i, kv := range env.Payload {
		if i > 0 {
			b.WriteByte(',')
		}
		b.WriteString(pyJSONString(kv.Key))
		b.WriteByte(':')
		v, err := pyJSONValue(kv.Value)
		if err != nil {
			return "", err
		}
		b.WriteString(v)
	}
	b.WriteString("}}")
	return b.String(), nil
}

func pyJSONValue(v any) (string, error) {
	switch t := v.(type) {
	case nil:
		return "null", nil
	case bool:
		if t {
			return "true", nil
		}
		return "false", nil
	case int:
		return fmt.Sprintf("%d", t), nil
	case int64:
		return fmt.Sprintf("%d", t), nil
	case string:
		return pyJSONString(t), nil
	default:
		return "", fmt.Errorf("unsupported event payload value type %T (owner emits None/bool/int/str only)", v)
	}
}

// pyJSONString mirrors CPython json encoder with ensure_ascii=True: short
// escapes for " \ \b \f \n \r \t, lower-case \uXXXX for everything outside
// 0x20..0x7E (including DEL and U+2028/2029), surrogate pairs for astral
// characters. No HTML escaping (unlike Go encoding/json's default).
func pyJSONString(s string) string {
	var b strings.Builder
	b.WriteByte('"')
	for _, r := range s {
		switch r {
		case '"':
			b.WriteString(`\"`)
		case '\\':
			b.WriteString(`\\`)
		case '\b':
			b.WriteString(`\b`)
		case '\f':
			b.WriteString(`\f`)
		case '\n':
			b.WriteString(`\n`)
		case '\r':
			b.WriteString(`\r`)
		case '\t':
			b.WriteString(`\t`)
		default:
			if r < 0x20 || r > 0x7e {
				if r > 0xFFFF {
					r -= 0x10000
					fmt.Fprintf(&b, `\u%04x\u%04x`, 0xD800+(r>>10), 0xDC00+(r&0x3FF))
				} else {
					fmt.Fprintf(&b, `\u%04x`, r)
				}
			} else {
				b.WriteRune(r)
			}
		}
	}
	b.WriteByte('"')
	return b.String()
}
