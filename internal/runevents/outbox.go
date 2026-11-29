package runevents

import (
	"fmt"

	"atlas/internal/runstate"
)

// Frozen contract constants of the run event stream
// (contracts/events.md + schemas/event-envelope.schema.json).
const (
	ProducerName          = "run"
	EnvelopeSchemaVersion = 1
	PersistenceDurable    = "durable"
	PersistenceTransient  = "transient"
	// TombstoneCapacity bounds the event_id->seq tombstones kept per run so an
	// evicted Last-Event-ID yields 410 instead of 409 (outbox.py
	// _TOMBSTONE_CAPACITY; beyond it the oldest tombstones degrade to 409).
	TombstoneCapacity = 100_000
	// HeartbeatEventType is the contract's transient idle envelope.
	HeartbeatEventType = "stream.heartbeat"
	// BackpressureEventType is the contract's transient overload envelope.
	BackpressureEventType = "stream.backpressure"
	// RecoveredEventType clears the terminal guard so a recovered attempt can
	// reach a fresh terminal (the previous terminal stays as audit history).
	RecoveredEventType = "run.recovered"
)

// terminalEventTypes mirrors services/run/dto.py TERMINAL_EVENT_TYPES: exactly
// one terminal event per run, first writer wins.
var terminalEventTypes = map[string]bool{
	"run.succeeded": true,
	"run.failed":    true,
	"run.cancelled": true,
}

// IsTerminalEventType reports dto.TERMINAL_EVENT_TYPES membership.
func IsTerminalEventType(eventType string) bool { return terminalEventTypes[eventType] }

// TerminalEventTypes lists the terminal event types (sorted, for callers that
// iterate the set).
func TerminalEventTypes() []string {
	return []string{"run.cancelled", "run.failed", "run.succeeded"}
}

// Envelope is the durable contract event envelope. Field order matches the
// Python dict construction order (it is the SSE data-line order).
type Envelope struct {
	EventID       string
	RequestID     string
	WorkspaceID   string
	PrincipalID   string
	RunID         string
	ParentRunID   *string
	Seq           int64
	Type          string
	SchemaVersion int
	OccurredAt    string
	Producer      string
	Persistence   string
	Payload       Obj
}

// ToObj returns the Python dict in insertion order.
func (e *Envelope) ToObj() Obj {
	return Obj{
		{Key: "event_id", Value: e.EventID},
		{Key: "request_id", Value: e.RequestID},
		{Key: "workspace_id", Value: e.WorkspaceID},
		{Key: "principal_id", Value: e.PrincipalID},
		{Key: "run_id", Value: e.RunID},
		{Key: "parent_run_id", Value: optString(e.ParentRunID)},
		{Key: "seq", Value: e.Seq},
		{Key: "type", Value: e.Type},
		{Key: "schema_version", Value: e.SchemaVersion},
		{Key: "occurred_at", Value: e.OccurredAt},
		{Key: "producer", Value: e.Producer},
		{Key: "persistence", Value: e.Persistence},
		{Key: "payload", Value: e.Payload},
	}
}

// ToJSON encodes the envelope as the SSE data-line JSON.
func (e *Envelope) ToJSON() (string, error) { return EncodeJSON(e.ToObj()) }

// PublishMeta carries the caller's request identity into the durable envelope.
type PublishMeta struct {
	RequestID   string
	WorkspaceID string
	PrincipalID string
	ParentRunID *string
	// Persistence defaults to "durable"; the outbox rejects transient.
	Persistence string
}

// Repository is the durable outbox surface the pure decisions need. The SQLite
// implementation (run_events INSERT/DELETE, published_at) stays with the caller.
type Repository interface {
	// RunIDs mirrors repository.list_runs()' run_id projection (load hydration).
	RunIDs() []string
	// Events mirrors repository.events(run_id) (envelope_json decoded, seq order).
	Events(runID string) []*Envelope
	AppendEvent(envelope *Envelope)
	PruneEvents(runID string, windowSeconds, capacity int)
}

// OutboxOptions configures a RunEventOutbox. Numeric fields are used LITERALLY
// (Python allows 0), so start from DefaultOutboxOptions for the Python defaults.
type OutboxOptions struct {
	ReplayWindowSeconds int
	ReplayCapacity      int
	HeartbeatSec        float64
	Repository          Repository
	NewEventID          func(prefix string) string // default NewID (uuid4)
	Now                 func() float64             // default WallClock (time.time())
	// IsoNow defaults to FormatRFC3339Millis(Now()) (ids.iso_now).
	IsoNow func() string
}

// DefaultOutboxOptions returns the Python constructor defaults.
func DefaultOutboxOptions() OutboxOptions {
	return OutboxOptions{ReplayWindowSeconds: 3600, ReplayCapacity: 10_000, HeartbeatSec: 15.0}
}

// Outbox is the pure half of services/run/outbox.py RunEventOutbox: the replay
// cache, per-run sequence counter, terminal guard, tombstones and cursor
// resolution. asyncio Condition/Lock and the durable writes stay with the
// caller via Repository.
type Outbox struct {
	replayWindowSeconds int
	replayCapacity      int
	heartbeatSec        float64
	repository          Repository
	newEventID          func(prefix string) string
	now                 func() float64
	isoNow              func() string
	events              map[string][]*Envelope
	nextSeq             map[string]int64
	terminal            map[string]string
	tombstones          map[string]*tombstoneSet
	loaded              bool
}

// NewOutbox builds an outbox. Numeric fields are literal (see OutboxOptions);
// nil functions fall back to NewID / WallClock / FormatRFC3339Millis.
func NewOutbox(opts OutboxOptions) *Outbox {
	if opts.NewEventID == nil {
		opts.NewEventID = NewID
	}
	if opts.Now == nil {
		opts.Now = WallClock
	}
	outbox := &Outbox{
		replayWindowSeconds: opts.ReplayWindowSeconds,
		replayCapacity:      opts.ReplayCapacity,
		heartbeatSec:        opts.HeartbeatSec,
		repository:          opts.Repository,
		newEventID:          opts.NewEventID,
		now:                 opts.Now,
		events:              map[string][]*Envelope{},
		nextSeq:             map[string]int64{},
		terminal:            map[string]string{},
		tombstones:          map[string]*tombstoneSet{},
	}
	outbox.isoNow = opts.IsoNow
	if outbox.isoNow == nil {
		outbox.isoNow = func() string { return FormatRFC3339Millis(outbox.now()) }
	}
	return outbox
}

// ReplayWindowSeconds, ReplayCapacity and HeartbeatSec expose the configuration.
func (o *Outbox) ReplayWindowSeconds() int { return o.replayWindowSeconds }
func (o *Outbox) ReplayCapacity() int      { return o.replayCapacity }
func (o *Outbox) HeartbeatSec() float64    { return o.heartbeatSec }

// Publish mirrors RunEventOutbox.publish's pure decision half.
//
//   - persistence must be "durable" (the empty string is the Python keyword
//     default), otherwise the bare ValueError text;
//   - "run.recovered" clears the terminal guard first (a recovered attempt may
//     reach a fresh terminal; the old terminal stays in the log);
//   - a second terminal event is dropped (nil envelope, no seq consumed);
//   - the per-run seq is taken (dense from 1), terminal payloads get
//     last_seq=<own seq> (Python dict merge: replaced in place when present);
//   - the envelope is appended and the replay cache is pruned.
//
// A nil return with a nil error means "deduped". The durable INSERT and the
// condition notify are caller I/O.
func (o *Outbox) Publish(runID, eventType string, payload Obj, meta PublishMeta) (*Envelope, error) {
	persistence := meta.Persistence
	if persistence == "" {
		persistence = PersistenceDurable
	}
	if persistence != PersistenceDurable {
		return nil, fmt.Errorf("the outbox only stores durable events; heartbeats are built per connection")
	}
	if eventType == RecoveredEventType {
		delete(o.terminal, runID)
	}
	if IsTerminalEventType(eventType) {
		if _, ok := o.terminal[runID]; ok {
			return nil, nil
		}
		o.terminal[runID] = eventType
	}
	seq := o.nextSeqFor(runID)
	o.nextSeq[runID] = seq + 1
	if IsTerminalEventType(eventType) {
		payload = payload.Set("last_seq", seq)
	}
	envelope := &Envelope{
		EventID:       o.newEventID("evt"),
		RequestID:     meta.RequestID,
		WorkspaceID:   meta.WorkspaceID,
		PrincipalID:   meta.PrincipalID,
		RunID:         runID,
		ParentRunID:   meta.ParentRunID,
		Seq:           seq,
		Type:          eventType,
		SchemaVersion: EnvelopeSchemaVersion,
		OccurredAt:    o.isoNow(),
		Producer:      ProducerName,
		Persistence:   PersistenceDurable,
		Payload:       payload,
	}
	if o.repository != nil {
		o.repository.AppendEvent(envelope)
	}
	o.events[runID] = append(o.events[runID], envelope)
	if err := o.prune(runID); err != nil {
		// Python appends first and lets _prune's ValueError propagate, so the
		// event stays in the cache even though the caller sees the failure.
		return nil, err
	}
	return envelope, nil
}

// prune mirrors RunEventOutbox._prune: first drop replay_capacity overflow
// (oldest first), then keep evicting while the oldest remaining event is
// older than now-replay_window_seconds. Dropped ids become tombstones (bounded
// by TombstoneCapacity, oldest first) and the durable prune is requested.
func (o *Outbox) prune(runID string) error {
	events := o.events[runID]
	cutoff := o.now() - float64(o.replayWindowSeconds)
	dropCount := 0
	if len(events) > o.replayCapacity {
		dropCount = len(events) - o.replayCapacity
	}
	for dropCount < len(events) {
		occurred, err := ParseRFC3339Seconds(events[dropCount].OccurredAt)
		if err != nil {
			return err
		}
		if occurred >= cutoff {
			break
		}
		dropCount++
	}
	if dropCount == 0 {
		return nil
	}
	dropped := make([]*Envelope, dropCount)
	copy(dropped, events[:dropCount])
	o.events[runID] = events[dropCount:]
	tombstones := o.tombstonesFor(runID)
	for _, event := range dropped {
		tombstones.set(event.EventID, event.Seq)
	}
	tombstones.trim(TombstoneCapacity)
	if o.repository != nil {
		o.repository.PruneEvents(runID, o.replayWindowSeconds, o.replayCapacity)
	}
	return nil
}

// DurablePruneSelection mirrors repository.prune_events' row selection given
// each row's durable occurred_at value in seq order: the capacity overflow
// (oldest by seq) union every row STRICTLY older than cutoff. The dropped
// indices are returned in seq order; the DELETE and the returned envelopes are
// caller I/O.
func DurablePruneSelection(occurredAt []float64, capacity int, cutoff float64) []int {
	drop := make(map[int]bool, len(occurredAt))
	if len(occurredAt) > capacity {
		for i := 0; i < len(occurredAt)-capacity; i++ {
			drop[i] = true
		}
	}
	for i, value := range occurredAt {
		if value < cutoff {
			drop[i] = true
		}
	}
	out := make([]int, 0, len(drop))
	for i := range occurredAt {
		if drop[i] {
			out = append(out, i)
		}
	}
	return out
}

// Load mirrors RunEventOutbox.load: hydrate the replay cache once from the
// durable outbox (service startup). next_seq resumes after the last stored
// event and the terminal guard is rebuilt from the stored terminal events.
func (o *Outbox) Load() {
	if o.loaded || o.repository == nil {
		return
	}
	for _, runID := range o.repository.RunIDs() {
		events := o.repository.Events(runID)
		o.events[runID] = events
		if len(events) > 0 {
			o.nextSeq[runID] = events[len(events)-1].Seq + 1
		} else {
			o.nextSeq[runID] = 1
		}
		for _, event := range events {
			if IsTerminalEventType(event.Type) {
				o.terminal[runID] = event.Type
			}
		}
	}
	o.loaded = true
}

// Loaded reports whether hydration has already run (load is idempotent).
func (o *Outbox) Loaded() bool { return o.loaded }

// LatestSeq mirrors latest_seq: next_seq-1, 0 for an unseen run.
func (o *Outbox) LatestSeq(runID string) int64 { return o.nextSeqFor(runID) - 1 }

// OldestAvailableSeq mirrors oldest_available_seq: the first cached seq, else 0.
func (o *Outbox) OldestAvailableSeq(runID string) int64 {
	events := o.events[runID]
	if len(events) == 0 {
		return 0
	}
	return events[0].Seq
}

// IsTerminal mirrors is_terminal: run_id in the terminal guard.
func (o *Outbox) IsTerminal(runID string) bool {
	_, ok := o.terminal[runID]
	return ok
}

// TerminalType mirrors terminal_type: the guard's event type ("" when absent,
// Python None).
func (o *Outbox) TerminalType(runID string) string { return o.terminal[runID] }

// TerminalSeq mirrors the terminal_seq capture inside subscribe: the seq of the
// first cached event whose type is the current terminal type, else 0.
func (o *Outbox) TerminalSeq(runID string) int64 {
	terminalType, ok := o.terminal[runID]
	if !ok {
		return 0
	}
	for _, event := range o.events[runID] {
		if event.Type == terminalType {
			return event.Seq
		}
	}
	return 0
}

// Replay mirrors replay: cached events with seq > after_seq (no limit).
func (o *Outbox) Replay(runID string, afterSeq int64) []*Envelope {
	out := []*Envelope{}
	for _, event := range o.events[runID] {
		if event.Seq > afterSeq {
			out = append(out, event)
		}
	}
	return out
}

// Events exposes the cached events for a run.
func (o *Outbox) Events(runID string) []*Envelope { return o.Replay(runID, -1) }

// TombstoneSeq reports the evicted event_id's seq (Python tombstone lookup).
func (o *Outbox) TombstoneSeq(runID, eventID string) (int64, bool) {
	tombstones, ok := o.tombstones[runID]
	if !ok {
		return 0, false
	}
	return tombstones.get(eventID)
}

// TombstoneIDs lists the evicted event ids oldest first (test/limit inspection).
func (o *Outbox) TombstoneIDs(runID string) []string {
	tombstones, ok := o.tombstones[runID]
	if !ok {
		return nil
	}
	return tombstones.keys()
}

// ResolveCursor mirrors resolve_cursor: validate Last-Event-ID / after_seq and
// return the resume position.
//
// contracts/events.md: the header wins when both are present and must point at
// the same position; unknown/mismatched ids are 409 CONFLICT; an evicted id or
// a position that fell out of the replay window (or a log hole) is 410
// REPLAY_EXPIRED carrying run_id/oldest_available_seq/latest_seq.
//
// Both arguments are required (Python has no defaults): pass nil for absent.
func (o *Outbox) ResolveCursor(runID string, lastEventID *string, afterSeq *int64) (int64, error) {
	latest := o.LatestSeq(runID)
	oldest := o.OldestAvailableSeq(runID)
	var headerSeq *int64
	if lastEventID != nil {
		id := *lastEventID
		var match *Envelope
		for _, event := range o.events[runID] {
			if event.EventID == id {
				match = event
				break
			}
		}
		if match != nil {
			seq := match.Seq
			headerSeq = &seq
		} else if _, evicted := o.TombstoneSeq(runID, id); evicted {
			return 0, ReplayExpired(runID, oldest, latest)
		} else {
			return 0, Conflict("Last-Event-ID does not belong to this run")
		}
	}
	if headerSeq != nil {
		if afterSeq != nil && *afterSeq != *headerSeq {
			return 0, Conflict("Last-Event-ID and after_seq must point at the same position")
		}
		return *headerSeq, nil
	}
	cursor := int64(0)
	if afterSeq != nil {
		cursor = *afterSeq
	}
	if cursor < 0 {
		return 0, Conflict("after_seq must be non-negative")
	}
	if latest > 0 && cursor < oldest-1 {
		// Requested position fell out of the replay window (or a log hole).
		return 0, ReplayExpired(runID, oldest, latest)
	}
	if cursor > latest {
		return 0, Conflict("after_seq is ahead of the latest committed event")
	}
	return cursor, nil
}

// Heartbeat mirrors heartbeat(): a transient envelope at the caller's cursor
// that is never persisted and never carries an SSE id. server_time is a second
// iso_now() read, like Python.
func (o *Outbox) Heartbeat(runID string, cursor int64, meta PublishMeta) *Envelope {
	return &Envelope{
		EventID:       o.newEventID("evt"),
		RequestID:     meta.RequestID,
		WorkspaceID:   meta.WorkspaceID,
		PrincipalID:   meta.PrincipalID,
		RunID:         runID,
		ParentRunID:   meta.ParentRunID,
		Seq:           cursor,
		Type:          HeartbeatEventType,
		SchemaVersion: EnvelopeSchemaVersion,
		OccurredAt:    o.isoNow(),
		Producer:      ProducerName,
		Persistence:   PersistenceTransient,
		Payload: Obj{
			{Key: "last_committed_seq", Value: cursor},
			{Key: "server_time", Value: o.isoNow()},
		},
	}
}

// Backpressure mirrors backpressure_envelope(): the transient overload envelope
// yielded when the SSE queue stayed full past the close window.
func (o *Outbox) Backpressure(runID string, cursor int64, meta PublishMeta) *Envelope {
	return &Envelope{
		EventID:       o.newEventID("evt"),
		RequestID:     meta.RequestID,
		WorkspaceID:   meta.WorkspaceID,
		PrincipalID:   meta.PrincipalID,
		RunID:         runID,
		ParentRunID:   meta.ParentRunID,
		Seq:           cursor,
		Type:          BackpressureEventType,
		SchemaVersion: EnvelopeSchemaVersion,
		OccurredAt:    o.isoNow(),
		Producer:      ProducerName,
		Persistence:   PersistenceTransient,
		Payload:       Obj{{Key: "last_committed_seq", Value: cursor}},
	}
}

// Pending mirrors the pending batch inside subscribe: every cached event after
// the cursor (the contract subscriber has no batch limit).
func (o *Outbox) Pending(runID string, cursor int64) []*Envelope { return o.Replay(runID, cursor) }

// ShouldCloseTerminal mirrors the top of subscribe's loop: a reconnecting
// terminal run whose terminal was already delivered closes immediately
// (events.md #5: no new terminal events). terminalType/terminalSeq are the
// values captured when the subscription started (Python captures them once).
func ShouldCloseTerminal(terminalType string, terminalSeq, cursor int64) bool {
	return terminalType != "" && terminalSeq != 0 && cursor >= terminalSeq
}

func (o *Outbox) nextSeqFor(runID string) int64 {
	if seq, ok := o.nextSeq[runID]; ok {
		return seq
	}
	return 1
}

func (o *Outbox) tombstonesFor(runID string) *tombstoneSet {
	tombstones, ok := o.tombstones[runID]
	if !ok {
		tombstones = newTombstoneSet()
		o.tombstones[runID] = tombstones
	}
	return tombstones
}

// tombstoneSet keeps event_id->seq with insertion order so the oldest
// tombstones can be dropped first (Python dict order).
type tombstoneSet struct {
	order []string
	seq   map[string]int64
}

func newTombstoneSet() *tombstoneSet {
	return &tombstoneSet{seq: map[string]int64{}}
}

func (t *tombstoneSet) set(eventID string, seq int64) {
	if _, ok := t.seq[eventID]; !ok {
		t.order = append(t.order, eventID)
	}
	t.seq[eventID] = seq
}

func (t *tombstoneSet) get(eventID string) (int64, bool) {
	seq, ok := t.seq[eventID]
	return seq, ok
}

func (t *tombstoneSet) keys() []string {
	out := make([]string, len(t.order))
	copy(out, t.order)
	return out
}

func (t *tombstoneSet) trim(capacity int) {
	if len(t.order) <= capacity {
		return
	}
	drop := len(t.order) - capacity
	for _, eventID := range t.order[:drop] {
		delete(t.seq, eventID)
	}
	t.order = append([]string{}, t.order[drop:]...)
}

// ------------------------------------------------------------------- errors

// Conflict mirrors services/run/errors.py conflict(message, code="CONFLICT"):
// 409, not retryable.
func Conflict(message string) *runstate.Error {
	return &runstate.Error{StatusCode: 409, Code: "CONFLICT", Message: message}
}

// ReplayExpired mirrors errors.replay_expired: 410 with the snapshot-recovery
// fields (run_id/oldest_available_seq/latest_seq).
func ReplayExpired(runID string, oldestAvailableSeq, latestSeq int64) *runstate.Error {
	return &runstate.Error{
		StatusCode: 410,
		Code:       "REPLAY_EXPIRED",
		Message:    "replay window expired; recover from the run snapshot",
		RunID:      runID,
		Details: map[string]any{
			"run_id":               runID,
			"oldest_available_seq": oldestAvailableSeq,
			"latest_seq":           latestSeq,
		},
	}
}
