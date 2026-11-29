package runevents

// Cross-language alignment: every "Python-verified" value used below was
// produced by running the REAL Python owners on CPython 3.12.10 (win32) from
// the repo root via internal/runevents/testdata/probe_runevents.py (output
// captured in probe_runevents.out.jsonl), with no source modification:
//
//   - services/run/events.py EventLog with events_mod.uuid (uuid4) and
//     events_mod.time.time frozen to 1767323045.123;
//   - services/run/outbox.py RunEventOutbox with outbox.new_id / outbox.iso_now
//     / outbox.time.time frozen the same way and a fake Repository recording
//     append/prune calls;
//   - services/run/repository.py pending_events/mark_events_published/
//     prune_events against a throwaway SQLite db under testdata;
//   - services/run/errors.py + dto.py for the guard envelopes and terminal set.
//
// The Python probe injected ids from a counter that ran across ALL cases; the Go
// tests inject the same counter shape per test (newIDSource(start)), and the
// start offsets are noted where a literal id is asserted. Every other pinned
// constant (seq, type, payload key order, occurred_at, tombstones, cursor
// outcomes, SSE bytes) is the literal probe output.

import (
	"errors"
	"fmt"
	"math"
	"reflect"
	"testing"

	"atlas/internal/runstate"
)

const frozen = 1767323045.123 // 2026-01-02T03:04:05.123Z (probe FROZEN)

const frozenStamp = "2026-01-02T03:04:05.123Z"

// newIDSource mirrors the probe's counter-based new_id injection.
func newIDSource(start int) func(prefix string) string {
	counter := start
	return func(prefix string) string {
		id := fmt.Sprintf("%s_%08x-0000-7000-8000-000000000000", prefix, counter)
		counter++
		return id
	}
}

// fixedClock returns a clock reading *value (the probe mutated CLOCK[0]).
func fixedClock(value *float64) func() float64 { return func() float64 { return *value } }

// obj builds an Obj from alternating key/value pairs (test convenience).
func obj(pairs ...any) Obj {
	if len(pairs)%2 != 0 {
		panic("obj: odd number of arguments")
	}
	out := make(Obj, 0, len(pairs)/2)
	for i := 0; i < len(pairs); i += 2 {
		key, ok := pairs[i].(string)
		if !ok {
			panic("obj: key is not a string")
		}
		out = append(out, Field{Key: key, Value: pairs[i+1]})
	}
	return out
}

// pruneCall mirrors the probe's recorded prune_events arguments.
type pruneCall struct {
	RunID         string
	WindowSeconds int
	Capacity      int
}

// recordingRepo mirrors the probe's FakeRepo.
type recordingRepo struct {
	appended   []*Envelope
	pruneCalls []pruneCall
	hydrate    map[string][]*Envelope
	runIDs     []string
}

func (r *recordingRepo) RunIDs() []string { return r.runIDs }

func (r *recordingRepo) Events(runID string) []*Envelope { return r.hydrate[runID] }

func (r *recordingRepo) AppendEvent(envelope *Envelope) {
	r.appended = append(r.appended, envelope)
}

func (r *recordingRepo) PruneEvents(runID string, windowSeconds, capacity int) {
	r.pruneCalls = append(r.pruneCalls, pruneCall{RunID: runID, WindowSeconds: windowSeconds, Capacity: capacity})
}

func asRunError(t *testing.T, err error) *runstate.Error {
	t.Helper()
	var runErr *runstate.Error
	if !errors.As(err, &runErr) {
		t.Fatalf("expected *runstate.Error, got %T: %v", err, err)
	}
	return runErr
}

func mustJSON(t *testing.T, value any) string {
	t.Helper()
	encoded, err := EncodeJSON(value)
	if err != nil {
		t.Fatalf("EncodeJSON: %v", err)
	}
	return encoded
}

func seqs(events []*Envelope) []int64 {
	out := make([]int64, len(events))
	for i, event := range events {
		out[i] = event.Seq
	}
	return out
}

func logSeqs(events []*LogEvent) []int64 {
	out := make([]int64, len(events))
	for i, event := range events {
		out[i] = event.Seq
	}
	return out
}

func TestConstantsCrossLanguage(t *testing.T) {
	// probe "constants"
	if got := TerminalEventTypes(); !reflect.DeepEqual(got, []string{"run.cancelled", "run.failed", "run.succeeded"}) {
		t.Errorf("TerminalEventTypes() = %v; Python-verified [run.cancelled run.failed run.succeeded]", got)
	}
	for _, eventType := range TerminalEventTypes() {
		if !IsTerminalEventType(eventType) {
			t.Errorf("IsTerminalEventType(%q) = false; Python-verified true", eventType)
		}
	}
	for _, eventType := range []string{"run.queued", "run.recovered", "run.cancel_requested", "stream.heartbeat"} {
		if IsTerminalEventType(eventType) {
			t.Errorf("IsTerminalEventType(%q) = true; Python-verified false", eventType)
		}
	}
	if EnvelopeSchemaVersion != 1 || ProducerName != "run" ||
		PersistenceDurable != "durable" || PersistenceTransient != "transient" {
		t.Errorf("envelope constants drifted from the frozen contract")
	}
	if TombstoneCapacity != 100_000 {
		t.Errorf("TombstoneCapacity = %d; Python-verified 100000 (outbox._TOMBSTONE_CAPACITY)", TombstoneCapacity)
	}
	if HeartbeatEventType != "stream.heartbeat" || BackpressureEventType != "stream.backpressure" {
		t.Errorf("transient event types drifted")
	}

	logDefaults := DefaultLogOptions()
	if logDefaults.MaxReplayPerRun != 1000 || logDefaults.HeartbeatSec != 15.0 {
		t.Errorf("DefaultLogOptions() = %+v; Python-verified max_replay_per_run=1000 heartbeat_sec=15.0", logDefaults)
	}
	outboxDefaults := DefaultOutboxOptions()
	if outboxDefaults.ReplayWindowSeconds != 3600 || outboxDefaults.ReplayCapacity != 10_000 || outboxDefaults.HeartbeatSec != 15.0 {
		t.Errorf("DefaultOutboxOptions() = %+v; Python-verified 3600/10000/15.0", outboxDefaults)
	}
	var clock = frozen
	log := NewLog(LogOptions{MaxReplayPerRun: 1000, HeartbeatSec: 15.0, NewEventID: func() string { return "ev_x" }, Now: fixedClock(&clock)})
	if log.MaxReplayPerRun() != 1000 || log.HeartbeatSec() != 15.0 {
		t.Errorf("Log accessors = %d/%.1f; Python-verified 1000/15.0", log.MaxReplayPerRun(), log.HeartbeatSec())
	}
}

func TestEncodeJSONPins(t *testing.T) {
	// Python-verified json.dumps(..., ensure_ascii=False, separators=(",",":"))
	cases := []struct {
		name  string
		value any
		want  string
	}{
		{"object_order", obj("b", int64(1), "a", "x"), `{"b":1,"a":"x"}`},
		{"map_sorted", map[string]any{"b": int64(1), "a": "x"}, `{"a":"x","b":1}`},
		{"nested", obj("outer", obj("inner", true), "list", []any{int64(1), nil}), `{"outer":{"inner":true},"list":[1,null]}`},
		{"unicode_raw", obj("text", "中文 ok <>&\u2028"), `{"text":"中文 ok <>&` + "\u2028" + `"}`},
		{"control_chars", obj("s", "\x01\t\n\"\\"), `{"s":"\u0001\t\n\"\\"}`},
		{"float_python_repr", obj("ratio", 0.1, "big", 1e16, "tiny", 1e-07, "neg_zero", math.Copysign(0, -1)),
			`{"ratio":0.1,"big":1e+16,"tiny":1e-07,"neg_zero":-0.0}`},
		{"nan_inf", obj("x", math.NaN(), "y", math.Inf(1), "z", math.Inf(-1)), `{"x":NaN,"y":Infinity,"z":-Infinity}`},
		{"strings_list", []string{"a", "b"}, `["a","b"]`},
		{"empty_object", Obj{}, `{}`},
	}
	for _, testCase := range cases {
		if got := mustJSON(t, testCase.value); got != testCase.want {
			t.Errorf("%s: EncodeJSON = %q; Python-verified %q", testCase.name, got, testCase.want)
		}
	}
	if _, err := EncodeJSON(make(chan int)); err == nil {
		t.Error("EncodeJSON(chan) = nil error; Python would need default=str (documented divergence)")
	}
	if _, err := EncodeJSON("\xff"); err == nil {
		t.Error("EncodeJSON(invalid UTF-8) = nil error; CPython raises UnicodeEncodeError")
	}
}

func TestDecodeObjPreservesOrderAndNumberTypes(t *testing.T) {
	// probe "sse".durable data line payload order + int/float split.
	input := `{"message_id":"msg_1","text":"中文 ok <>&` + "\u2028" + `","n":1,"ratio":0.1,"big":1e+16,"tiny":1e-07,"neg_zero":-0.0}`
	decoded, err := DecodeObj([]byte(input))
	if err != nil {
		t.Fatalf("DecodeObj: %v", err)
	}
	wantKeys := []string{"message_id", "text", "n", "ratio", "big", "tiny", "neg_zero"}
	if got := decoded.Keys(); !reflect.DeepEqual(got, wantKeys) {
		t.Errorf("decoded keys = %v; Python json.loads preserves %v", got, wantKeys)
	}
	if value, ok := decoded.Get("n"); !ok || value != int64(1) {
		t.Errorf("decoded n = %#v; Python json.loads gives int 1", value)
	}
	if value, ok := decoded.Get("ratio"); !ok || value != 0.1 {
		t.Errorf("decoded ratio = %#v; Python json.loads gives float 0.1", value)
	}
	reencoded, err := EncodeJSON(decoded)
	if err != nil {
		t.Fatalf("re-encode: %v", err)
	}
	if reencoded != input {
		t.Errorf("round trip = %q; Python-verified %q", reencoded, input)
	}
	if _, err := DecodeObj([]byte(`[1]`)); err == nil {
		t.Error("DecodeObj(array) = nil error; expected an object")
	}
}

func TestTimeFormatPins(t *testing.T) {
	// probe "time": ids.to_rfc3339(datetime.fromtimestamp(v, timezone.utc))
	cases := []struct {
		epoch float64
		stamp string
		parse string // Python repr(timestamp(parse(stamp))) — compare via pyFloatRepr
	}{
		{0.0, "1970-01-01T00:00:00.000Z", "0.0"},
		{0.5, "1970-01-01T00:00:00.500Z", "0.5"},
		{1.0 / 3.0, "1970-01-01T00:00:00.333Z", "0.333"},
		{1e9 + 0.0004, "2001-09-09T01:46:40.000Z", "1000000000.0"},
		{1767323045.0, "2026-01-02T03:04:05.000Z", "1767323045.0"},
		{1767323045.0005, "2026-01-02T03:04:05.000Z", "1767323045.0"},
		{frozen, frozenStamp, "1767323045.123"},
		{1767323045.1239, "2026-01-02T03:04:05.123Z", "1767323045.123"},
		{1767323045.9995, "2026-01-02T03:04:05.999Z", "1767323045.999"},
		{1767323045.999999, "2026-01-02T03:04:05.999Z", "1767323045.999"},
	}
	for _, testCase := range cases {
		if got := FormatRFC3339Millis(testCase.epoch); got != testCase.stamp {
			t.Errorf("FormatRFC3339Millis(%v) = %q; Python-verified %q", testCase.epoch, got, testCase.stamp)
		}
		parsed, err := ParseRFC3339Seconds(testCase.stamp)
		if err != nil {
			t.Fatalf("ParseRFC3339Seconds(%q): %v", testCase.stamp, err)
		}
		if got := pyFloatRepr(parsed); got != testCase.parse {
			t.Errorf("repr(parse(%q).timestamp()) = %q; Python-verified %q", testCase.stamp, got, testCase.parse)
		}
	}
	// probe "time".is_rfc3339: CPython fromisoformat accepts the space form and
	// requires an explicit timezone.
	accepted := []string{"2026-01-02T03:04:05.123Z", "2026-01-02T03:04:05.123+00:00", "2026-01-02 03:04:05.123Z"}
	for _, value := range accepted {
		if _, err := ParseRFC3339Seconds(value); err != nil {
			t.Errorf("ParseRFC3339Seconds(%q) = %v; Python-verified accepted", value, err)
		}
	}
	rejected := []string{"2026-01-02T03:04:05.123", ""}
	for _, value := range rejected {
		if _, err := ParseRFC3339Seconds(value); err == nil {
			t.Errorf("ParseRFC3339Seconds(%q) = nil error; Python-verified rejected", value)
		}
	}
}

func TestSerializeSSEPins(t *testing.T) {
	// probe "sse": the three literal frames (ids 0x1a/0x1b/0x1c in the probe's
	// counter; the envelopes here carry the same literal ids).
	durable := &Envelope{
		EventID: "evt_0000001a-0000-7000-8000-000000000000", RequestID: "req_probe",
		WorkspaceID: "ws_probe", PrincipalID: "usr_probe", RunID: "run_sse", ParentRunID: nil,
		Seq: 1, Type: "run.message.completed", SchemaVersion: 1, OccurredAt: frozenStamp,
		Producer: "run", Persistence: "durable",
		Payload: obj("message_id", "msg_1", "text", "中文 ok <>&\u2028", "n", 1,
			"ratio", 0.1, "big", 1e16, "tiny", 1e-07, "neg_zero", math.Copysign(0, -1)),
	}
	data := `{"event_id":"evt_0000001a-0000-7000-8000-000000000000","request_id":"req_probe","workspace_id":"ws_probe","principal_id":"usr_probe","run_id":"run_sse","parent_run_id":null,"seq":1,"type":"run.message.completed","schema_version":1,"occurred_at":"2026-01-02T03:04:05.123Z","producer":"run","persistence":"durable","payload":{"message_id":"msg_1","text":"中文 ok <>&` + "\u2028" + `","n":1,"ratio":0.1,"big":1e+16,"tiny":1e-07,"neg_zero":-0.0}}`
	want := "id: evt_0000001a-0000-7000-8000-000000000000\n" +
		"event: run.message.completed\n" +
		"data: " + data + "\n\n"
	got, err := SerializeSSE(durable)
	if err != nil {
		t.Fatalf("SerializeSSE: %v", err)
	}
	if got != want {
		t.Errorf("SerializeSSE(durable) = %q; Python-verified %q", got, want)
	}

	// probe "sse".heartbeat: transient envelopes never carry an SSE id line.
	heartbeat := &Envelope{
		EventID: "evt_0000001b-0000-7000-8000-000000000000", RequestID: "req_probe",
		WorkspaceID: "ws_probe", PrincipalID: "usr_probe", RunID: "run_sse", ParentRunID: nil,
		Seq: 1, Type: "stream.heartbeat", SchemaVersion: 1, OccurredAt: frozenStamp,
		Producer: "run", Persistence: "transient",
		Payload: obj("last_committed_seq", 1, "server_time", frozenStamp),
	}
	heartbeatWant := "event: stream.heartbeat\n" +
		`data: {"event_id":"evt_0000001b-0000-7000-8000-000000000000","request_id":"req_probe","workspace_id":"ws_probe","principal_id":"usr_probe","run_id":"run_sse","parent_run_id":null,"seq":1,"type":"stream.heartbeat","schema_version":1,"occurred_at":"2026-01-02T03:04:05.123Z","producer":"run","persistence":"transient","payload":{"last_committed_seq":1,"server_time":"2026-01-02T03:04:05.123Z"}}` + "\n\n"
	if got, err := SerializeSSE(heartbeat); err != nil || got != heartbeatWant {
		t.Errorf("SerializeSSE(heartbeat) = %q, %v; Python-verified %q", got, err, heartbeatWant)
	}

	// probe "sse".backpressure
	backpressure := &Envelope{
		EventID: "evt_0000001c-0000-7000-8000-000000000000", RequestID: "req_probe",
		WorkspaceID: "ws_probe", PrincipalID: "usr_probe", RunID: "run_sse", ParentRunID: nil,
		Seq: 0, Type: "stream.backpressure", SchemaVersion: 1, OccurredAt: frozenStamp,
		Producer: "run", Persistence: "transient", Payload: obj("last_committed_seq", 0),
	}
	backpressureWant := "event: stream.backpressure\n" +
		`data: {"event_id":"evt_0000001c-0000-7000-8000-000000000000","request_id":"req_probe","workspace_id":"ws_probe","principal_id":"usr_probe","run_id":"run_sse","parent_run_id":null,"seq":0,"type":"stream.backpressure","schema_version":1,"occurred_at":"2026-01-02T03:04:05.123Z","producer":"run","persistence":"transient","payload":{"last_committed_seq":0}}` + "\n\n"
	if got, err := SerializeSSE(backpressure); err != nil || got != backpressureWant {
		t.Errorf("SerializeSSE(backpressure) = %q, %v; Python-verified %q", got, err, backpressureWant)
	}

	// probe "sse".no_persistence_key: a missing persistence key means no id line.
	noPersistence := *heartbeat
	noPersistence.Persistence = ""
	frame, err := SerializeSSE(&noPersistence)
	if err != nil {
		t.Fatalf("SerializeSSE(no persistence): %v", err)
	}
	if len(frame) >= 3 && frame[:3] == "id:" {
		t.Errorf("SerializeSSE without persistence emitted an id line; Python-verified none: %q", frame)
	}

	// probe "sse".nan_inf_payload / control_chars: the JSON encoder's literals.
	nanFrame, err := SerializeSSE(&Envelope{
		EventID: durable.EventID, RequestID: durable.RequestID, WorkspaceID: durable.WorkspaceID,
		PrincipalID: durable.PrincipalID, RunID: durable.RunID, Seq: 1, Type: durable.Type,
		SchemaVersion: 1, OccurredAt: frozenStamp, Producer: "run", Persistence: "durable",
		Payload: obj("x", math.NaN(), "y", math.Inf(1)),
	})
	if err != nil {
		t.Fatalf("SerializeSSE(nan): %v", err)
	}
	if !contains(nanFrame, `"payload":{"x":NaN,"y":Infinity}`) {
		t.Errorf("NaN/Infinity literals drifted: %q", nanFrame)
	}
	controlFrame, err := SerializeSSE(&Envelope{
		EventID: durable.EventID, RequestID: durable.RequestID, WorkspaceID: durable.WorkspaceID,
		PrincipalID: durable.PrincipalID, RunID: durable.RunID, Seq: 1, Type: durable.Type,
		SchemaVersion: 1, OccurredAt: frozenStamp, Producer: "run", Persistence: "durable",
		Payload: obj("s", "\x01\t\n\"\\"),
	})
	if err != nil {
		t.Fatalf("SerializeSSE(control): %v", err)
	}
	if !contains(controlFrame, `"payload":{"s":"\u0001\t\n\"\\"}`) {
		t.Errorf("control-char escaping drifted: %q", controlFrame)
	}
}

func contains(haystack, needle string) bool {
	for i := 0; i+len(needle) <= len(haystack); i++ {
		if haystack[i:i+len(needle)] == needle {
			return true
		}
	}
	return false
}

func TestRedactReasoningPins(t *testing.T) {
	// probe "redaction" (service.py sse_stream lines 657-661).
	full := obj("reasoning_content_delta", "thought", "reasoning_content", "raw", "text", "answer")
	if got, want := mustJSON(t, RedactReasoning(full, false)), `{"reasoning_content_delta":"","text":"answer"}`; got != want {
		t.Errorf("RedactReasoning(unauthorized, full) = %q; Python-verified %q", got, want)
	}
	if got, want := mustJSON(t, RedactReasoning(full, true)), `{"reasoning_content_delta":"thought","reasoning_content":"raw","text":"answer"}`; got != want {
		t.Errorf("RedactReasoning(authorized, full) = %q; Python-verified %q", got, want)
	}
	deltaOnly := obj("reasoning_content_delta", "thought")
	if got, want := mustJSON(t, RedactReasoning(deltaOnly, false)), `{"reasoning_content_delta":""}`; got != want {
		t.Errorf("RedactReasoning(unauthorized, delta only) = %q; Python-verified %q", got, want)
	}
	plain := obj("text", "answer")
	if got, want := mustJSON(t, RedactReasoning(plain, false)), `{"text":"answer"}`; got != want {
		t.Errorf("RedactReasoning(unauthorized, plain) = %q; Python-verified %q", got, want)
	}
	// The caller's payload is not mutated (Go returns the redacted copy).
	if got, want := mustJSON(t, full), `{"reasoning_content_delta":"thought","reasoning_content":"raw","text":"answer"}`; got != want {
		t.Errorf("RedactReasoning mutated its input: %q", got)
	}
}

func TestSSEQueueDecisionsPins(t *testing.T) {
	// probe "sse_queue" rows (capacity 5) — the pure pump/consumer branches.
	type row struct {
		persistence string
		queueSize   int
		fullFor     float64
		decision    string
		tracks      bool
	}
	table := []row{
		{"durable", 0, 0.0, "emit", true},
		{"durable", 4, 9.99, "emit", true},
		{"durable", 5, 0.0, "block-until-space", true},
		{"durable", 5, 9.99, "block-until-space", true},
		{"durable", 5, 10.0, "backpressure-close", true},
		{"durable", 5, 10.01, "backpressure-close", true},
		{"transient", 0, 0.0, "emit", false},
		{"transient", 4, 10.01, "emit", false},
		{"transient", 5, 0.0, "drop-transient", false},
		{"transient", 5, 10.0, "drop-transient", false},
	}
	const capacity = 5
	const closeSec = 10.0
	const fullSince = 100.0
	for _, testCase := range table {
		var decision string
		switch {
		case ShouldDropTransient(testCase.persistence, testCase.queueSize, capacity):
			decision = "drop-transient"
		case ShouldBlockDurable(testCase.persistence, testCase.queueSize, capacity):
			if BackpressureDue(fullSince, fullSince+testCase.fullFor, closeSec) {
				decision = "backpressure-close"
			} else {
				decision = "block-until-space"
			}
		default:
			decision = "emit"
		}
		if decision != testCase.decision {
			t.Errorf("%s qsize=%d full_for=%v: decision = %q; Python-verified %q",
				testCase.persistence, testCase.queueSize, testCase.fullFor, decision, testCase.decision)
		}
		if got := TracksCommittedSeq(testCase.persistence); got != testCase.tracks {
			t.Errorf("%s tracks_committed = %v; Python-verified %v", testCase.persistence, got, testCase.tracks)
		}
	}
}

func TestDurablePruneSelectionPins(t *testing.T) {
	// probe "durable_prune" (repository.prune_events selection, replicated).
	cases := []struct {
		occurred []float64
		capacity int
		cutoff   float64
		want     []int
	}{
		{[]float64{100, 200, 300, 400, 500}, 3, 499, []int{0, 1, 2, 3}},
		{[]float64{100, 200, 300}, 10, 250, []int{0, 1}},
		{[]float64{100, 200, 300}, 10, 200, []int{0}},
		{[]float64{}, 5, 0, []int{}},
		{[]float64{1, 2}, 0, 0, []int{0, 1}},
		{[]float64{100, 200, 300, 400}, 2, 401, []int{0, 1, 2, 3}},
	}
	for _, testCase := range cases {
		got := DurablePruneSelection(testCase.occurred, testCase.capacity, testCase.cutoff)
		want := testCase.want
		if len(got) == 0 && len(want) == 0 {
			continue
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("DurablePruneSelection(%v, %d, %v) = %v; Python-verified %v",
				testCase.occurred, testCase.capacity, testCase.cutoff, got, want)
		}
	}
}
