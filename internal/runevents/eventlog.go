package runevents

import "fmt"

// LogEvent is the M1 in-process envelope shape of events.py (deliberately
// different from the durable contract Envelope: no request/workspace/principal,
// no producer/persistence, and "ev_<uuidhex>" ids).
type LogEvent struct {
	EventID       string
	RunID         string
	ParentRunID   *string
	Seq           int64
	Type          string
	SchemaVersion int
	Payload       Obj
	TS            float64
}

// ToObj returns the Python dict (insertion order: event_id, run_id,
// parent_run_id, seq, type, schema_version, payload, ts).
func (e *LogEvent) ToObj() Obj {
	return Obj{
		{Key: "event_id", Value: e.EventID},
		{Key: "run_id", Value: e.RunID},
		{Key: "parent_run_id", Value: optString(e.ParentRunID)},
		{Key: "seq", Value: e.Seq},
		{Key: "type", Value: e.Type},
		{Key: "schema_version", Value: e.SchemaVersion},
		{Key: "payload", Value: e.Payload},
		{Key: "ts", Value: e.TS},
	}
}

// ToJSON encodes the envelope exactly like serialize_sse's data line would.
func (e *LogEvent) ToJSON() (string, error) { return EncodeJSON(e.ToObj()) }

// LogHeartbeatType is the M1 idle envelope type (a different name from the
// contract's "stream.heartbeat").
const LogHeartbeatType = "heartbeat"

// SubscribeBatchSize mirrors the replay limit inside EventLog.subscribe.
const SubscribeBatchSize = 100

// LogOptions configures an EventLog. Use DefaultLogOptions and override.
type LogOptions struct {
	MaxReplayPerRun int            // EventLog(max_replay_per_run=...), default 1000
	HeartbeatSec    float64        // EventLog(heartbeat_sec=...), default 15.0
	NewEventID      func() string  // default NewEventLogID ("ev_" + 32 hex)
	Now             func() float64 // default WallClock (time.time())
}

// DefaultLogOptions returns the Python constructor defaults.
func DefaultLogOptions() LogOptions {
	return LogOptions{MaxReplayPerRun: 1000, HeartbeatSec: 15.0}
}

// Log is the pure half of services/run/events.py EventLog: the event cache, the
// per-run sequence counter, replay and the heartbeat envelope. The asyncio
// Condition/Lock and the live-subscription loop stay with the caller.
type Log struct {
	maxReplayPerRun int
	heartbeatSec    float64
	newEventID      func() string
	now             func() float64
	events          map[string][]*LogEvent
	nextSeq         map[string]int64
}

// NewLog builds an EventLog from opts. Numeric fields are used LITERALLY (a
// max_replay_per_run of 0 really trims every event, heartbeat_sec 0 really
// expires immediately), so start from DefaultLogOptions when the Python
// defaults are wanted. Nil function fields fall back to NewEventLogID/WallClock.
func NewLog(opts LogOptions) *Log {
	if opts.NewEventID == nil {
		opts.NewEventID = NewEventLogID
	}
	if opts.Now == nil {
		opts.Now = WallClock
	}
	return &Log{
		maxReplayPerRun: opts.MaxReplayPerRun,
		heartbeatSec:    opts.HeartbeatSec,
		newEventID:      opts.NewEventID,
		now:             opts.Now,
		events:          map[string][]*LogEvent{},
		nextSeq:         map[string]int64{},
	}
}

// MaxReplayPerRun exposes the configured replay cap.
func (l *Log) MaxReplayPerRun() int { return l.maxReplayPerRun }

// HeartbeatSec exposes the configured idle heartbeat interval.
func (l *Log) HeartbeatSec() float64 { return l.heartbeatSec }

// Publish mirrors EventLog.publish's pure half: empty run_id/event_type raise
// the bare ValueError text; otherwise the per-run seq is taken (starting at 1),
// the envelope is appended, and the cache is trimmed oldest-first to
// max_replay_per_run. The notify_all() wake-up is caller I/O.
func (l *Log) Publish(runID, eventType string, payload Obj, parentRunID *string) (*LogEvent, error) {
	if runID == "" || eventType == "" {
		return nil, fmt.Errorf("run_id and event_type are required")
	}
	seq := l.nextSeqFor(runID)
	l.nextSeq[runID] = seq + 1
	event := &LogEvent{
		EventID:       l.newEventID(),
		RunID:         runID,
		ParentRunID:   parentRunID,
		Seq:           seq,
		Type:          eventType,
		SchemaVersion: 1,
		Payload:       payload,
		TS:            l.now(),
	}
	events := append(l.events[runID], event)
	if len(events) > l.maxReplayPerRun {
		events = events[len(events)-l.maxReplayPerRun:]
	}
	l.events[runID] = events
	return event, nil
}

// Replay mirrors EventLog.replay: events with seq > after_seq, capped at limit.
// limit < 1 raises the bare ValueError text.
func (l *Log) Replay(runID string, afterSeq int64, limit int) ([]*LogEvent, error) {
	if limit < 1 {
		return nil, fmt.Errorf("limit must be positive")
	}
	out := make([]*LogEvent, 0, limit)
	for _, event := range l.events[runID] {
		if event.Seq > afterSeq {
			out = append(out, event)
			if len(out) == limit {
				break
			}
		}
	}
	return out, nil
}

// Pending mirrors the replay call inside EventLog.subscribe (limit=100).
func (l *Log) Pending(runID string, afterSeq int64) []*LogEvent {
	out, _ := l.Replay(runID, afterSeq, SubscribeBatchSize)
	return out
}

// NextSeq mirrors EventLog.next_seq: the seq the next event will get
// (defaultdict(lambda: 1), so an unknown run reports 1).
func (l *Log) NextSeq(runID string) int64 { return l.nextSeqFor(runID) }

// Heartbeat mirrors the envelope EventLog.subscribe yields on an idle timeout:
// seq is the caller's cursor (NOT the next seq), the type is "heartbeat" and the
// payload carries {"next_seq": <next sequence number>}.
func (l *Log) Heartbeat(runID string, cursor int64) *LogEvent {
	return &LogEvent{
		EventID:       l.newEventID(),
		RunID:         runID,
		ParentRunID:   nil,
		Seq:           cursor,
		Type:          LogHeartbeatType,
		SchemaVersion: 1,
		Payload:       Obj{{Key: "next_seq", Value: l.NextSeq(runID)}},
		TS:            l.now(),
	}
}

// nextSeqFor mirrors defaultdict(lambda: 1): an unseen run reports 1.
func (l *Log) nextSeqFor(runID string) int64 {
	if seq, ok := l.nextSeq[runID]; ok {
		return seq
	}
	return 1
}

// Events exposes a run's cached events (a copy of the slice header).
func (l *Log) Events(runID string) []*LogEvent {
	events := l.events[runID]
	out := make([]*LogEvent, len(events))
	copy(out, events)
	return out
}

func optString(value *string) any {
	if value == nil {
		return nil
	}
	return *value
}
