package runevents

import (
	"reflect"
	"testing"
)

// probe "eventlog" / "eventlog_errors" / "eventlog_trim" pins. The probe froze
// uuid.uuid4() to a constant, so every M1 event id is the same literal.

const pinnedLogEventID = "ev_00000000000070008000000000000123"

func newTestLog(t *testing.T, maxReplayPerRun int) *Log {
	t.Helper()
	clock := frozen
	return NewLog(LogOptions{
		MaxReplayPerRun: maxReplayPerRun,
		HeartbeatSec:    15.0,
		NewEventID:      func() string { return pinnedLogEventID },
		Now:             fixedClock(&clock),
	})
}

func TestEventLogPublishCrossLanguage(t *testing.T) {
	log := newTestLog(t, 1000)
	first, err := log.Publish("run_a", "run.queued", obj("attempt", 1), nil)
	if err != nil {
		t.Fatalf("Publish: %v", err)
	}
	parent := "run_parent"
	second, err := log.Publish("run_a", "run.started", obj("attempt", 1), &parent)
	if err != nil {
		t.Fatalf("Publish: %v", err)
	}
	third, err := log.Publish("run_a", "run.output.delta", obj("text", "hi"), nil)
	if err != nil {
		t.Fatalf("Publish: %v", err)
	}

	// Python-verified probe "eventlog".envelopes (insertion order).
	wantFirst := `{"event_id":"ev_00000000000070008000000000000123","run_id":"run_a","parent_run_id":null,"seq":1,"type":"run.queued","schema_version":1,"payload":{"attempt":1},"ts":1767323045.123}`
	wantSecond := `{"event_id":"ev_00000000000070008000000000000123","run_id":"run_a","parent_run_id":"run_parent","seq":2,"type":"run.started","schema_version":1,"payload":{"attempt":1},"ts":1767323045.123}`
	wantThird := `{"event_id":"ev_00000000000070008000000000000123","run_id":"run_a","parent_run_id":null,"seq":3,"type":"run.output.delta","schema_version":1,"payload":{"text":"hi"},"ts":1767323045.123}`
	for i, testCase := range []struct {
		event *LogEvent
		want  string
	}{{first, wantFirst}, {second, wantSecond}, {third, wantThird}} {
		got, err := testCase.event.ToJSON()
		if err != nil {
			t.Fatalf("envelope %d ToJSON: %v", i, err)
		}
		if got != testCase.want {
			t.Errorf("envelope %d = %q; Python-verified %q", i, got, testCase.want)
		}
	}

	// Python-verified probe "eventlog".next_seq / next_seq_unknown_run.
	if got := log.NextSeq("run_a"); got != 4 {
		t.Errorf("NextSeq(run_a) = %d; Python-verified 4", got)
	}
	if got := log.NextSeq("run_never"); got != 1 {
		t.Errorf("NextSeq(run_never) = %d; Python-verified 1", got)
	}

	// Python-verified probe "eventlog".replay_* (filter seq > after_seq, cap limit).
	if got := logSeqs(log.Events("run_a")); !reflect.DeepEqual(got, []int64{1, 2, 3}) {
		t.Errorf("replay_all seqs = %v; Python-verified [1 2 3]", got)
	}
	if events, err := log.Replay("run_a", 2, 100); err != nil {
		t.Fatalf("Replay: %v", err)
	} else if got := logSeqs(events); !reflect.DeepEqual(got, []int64{3}) {
		t.Errorf("replay_after_2 seqs = %v; Python-verified [3]", got)
	}
	if events, err := log.Replay("run_a", 0, 1); err != nil {
		t.Fatalf("Replay: %v", err)
	} else if got := logSeqs(events); !reflect.DeepEqual(got, []int64{1}) {
		t.Errorf("replay_limit_1 seqs = %v; Python-verified [1]", got)
	}
	if events, err := log.Replay("run_a", 99, 100); err != nil {
		t.Fatalf("Replay: %v", err)
	} else if len(events) != 0 {
		t.Errorf("replay_past_end = %v; Python-verified []", logSeqs(events))
	}
	if events := log.Events("run_never"); len(events) != 0 {
		t.Errorf("replay_unknown_run = %v; Python-verified []", logSeqs(events))
	}

	// Python-verified probe "eventlog".replay_limit_zero / replay_limit_negative.
	for _, limit := range []int{0, -1} {
		if _, err := log.Replay("run_a", 0, limit); err == nil || err.Error() != "limit must be positive" {
			t.Errorf("Replay(limit=%d) err = %v; Python-verified ValueError %q", limit, err, "limit must be positive")
		}
	}
}

func TestEventLogPublishErrorsCrossLanguage(t *testing.T) {
	log := newTestLog(t, 1000)
	// probe "eventlog_errors": both empty run_id and empty event_type raise the
	// identical bare ValueError text.
	cases := []struct {
		runID, eventType string
	}{
		{"", "run.queued"},
		{"run_a", ""},
	}
	for _, testCase := range cases {
		_, err := log.Publish(testCase.runID, testCase.eventType, Obj{}, nil)
		if err == nil || err.Error() != "run_id and event_type are required" {
			t.Errorf("Publish(%q,%q) err = %v; Python-verified ValueError %q",
				testCase.runID, testCase.eventType, err, "run_id and event_type are required")
		}
	}
}

func TestEventLogTrimCrossLanguage(t *testing.T) {
	// probe "eventlog_trim": max_replay_per_run=2 after 4 publishes keeps the two
	// newest events and still reports next_seq=5 (the counter never reuses seqs).
	log := newTestLog(t, 2)
	for _, eventType := range []string{"run.queued", "run.started", "run.message.completed", "run.failed"} {
		if _, err := log.Publish("run_t", eventType, obj("n", 1), nil); err != nil {
			t.Fatalf("Publish: %v", err)
		}
	}
	if got := logSeqs(log.Events("run_t")); !reflect.DeepEqual(got, []int64{3, 4}) {
		t.Errorf("trimmed seqs = %v; Python-verified [3 4]", got)
	}
	if got := log.NextSeq("run_t"); got != 5 {
		t.Errorf("NextSeq(run_t) = %d; Python-verified 5", got)
	}
}

func TestEventLogHeartbeatCrossLanguage(t *testing.T) {
	// probe "eventlog".subscribe_heartbeat / subscribe_heartbeat_empty_run:
	// seq is the caller's cursor, payload.next_seq is the next sequence number.
	log := newTestLog(t, 1000)
	for _, eventType := range []string{"run.queued", "run.started", "run.output.delta"} {
		if _, err := log.Publish("run_a", eventType, Obj{}, nil); err != nil {
			t.Fatalf("Publish: %v", err)
		}
	}
	heartbeat := log.Heartbeat("run_a", 999)
	want := `{"event_id":"ev_00000000000070008000000000000123","run_id":"run_a","parent_run_id":null,"seq":999,"type":"heartbeat","schema_version":1,"payload":{"next_seq":4},"ts":1767323045.123}`
	if got, err := heartbeat.ToJSON(); err != nil || got != want {
		t.Errorf("heartbeat = %q, %v; Python-verified %q", got, err, want)
	}
	empty := log.Heartbeat("run_never", 0)
	wantEmpty := `{"event_id":"ev_00000000000070008000000000000123","run_id":"run_never","parent_run_id":null,"seq":0,"type":"heartbeat","schema_version":1,"payload":{"next_seq":1},"ts":1767323045.123}`
	if got, err := empty.ToJSON(); err != nil || got != wantEmpty {
		t.Errorf("empty-run heartbeat = %q, %v; Python-verified %q", got, err, wantEmpty)
	}
	// probe "eventlog".subscribe_replay_then_heartbeat: after replaying seq 3 the
	// idle heartbeat keeps cursor 3.
	replayed, err := log.Replay("run_a", 2, SubscribeBatchSize)
	if err != nil || len(replayed) != 1 || replayed[0].Seq != 3 {
		t.Fatalf("replay after 2 = %v, %v; Python-verified [3]", logSeqs(replayed), err)
	}
	afterReplay := log.Heartbeat("run_a", 3)
	if afterReplay.Seq != 3 || afterReplay.Type != LogHeartbeatType {
		t.Errorf("post-replay heartbeat = %+v; Python-verified seq 3 type heartbeat", afterReplay)
	}
	if pending := log.Pending("run_a", 3); len(pending) != 0 {
		t.Errorf("Pending(after 3) = %v; Python-verified []", logSeqs(pending))
	}
	if got := SubscribeBatchSize; got != 100 {
		t.Errorf("SubscribeBatchSize = %d; Python-verified 100", got)
	}
}
