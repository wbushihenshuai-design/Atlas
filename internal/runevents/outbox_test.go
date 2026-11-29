package runevents

import (
	"reflect"
	"testing"

	"atlas/internal/runstate"
)

// probe "outbox_*" pins. The id counter offsets below reproduce the probe's
// global counter so literal event ids line up (see the test file header).

const (
	pinnedQueuedID   = "evt_00000001-0000-7000-8000-000000000000"
	pinnedStartedID  = "evt_00000002-0000-7000-8000-000000000000"
	pinnedEnvPrefix  = `"request_id":"req_probe","workspace_id":"ws_probe","principal_id":"usr_probe"`
	pinnedMetaFooter = `"schema_version":1,"occurred_at":"2026-01-02T03:04:05.123Z","producer":"run"`
)

var pinnedMeta = PublishMeta{RequestID: "req_probe", WorkspaceID: "ws_probe", PrincipalID: "usr_probe"}

func newTestOutbox(t *testing.T, repo Repository, windowSeconds, capacity, startID int) (*Outbox, *float64) {
	t.Helper()
	clock := frozen
	box := NewOutbox(OutboxOptions{
		ReplayWindowSeconds: windowSeconds,
		ReplayCapacity:      capacity,
		HeartbeatSec:        15.0,
		Repository:          repo,
		NewEventID:          newIDSource(startID),
		Now:                 fixedClock(&clock),
	})
	return box, &clock
}

func checkError(t *testing.T, err error, status int, code, message string) *runstate.Error {
	t.Helper()
	runErr := asRunError(t, err)
	if runErr.StatusCode != status || runErr.Code != code || runErr.Message != message {
		t.Errorf("error = {%d %s %q}; Python-verified {%d %s %q}",
			runErr.StatusCode, runErr.Code, runErr.Message, status, code, message)
	}
	return runErr
}

func TestOutboxPublishCrossLanguage(t *testing.T) {
	repo := &recordingRepo{}
	box, _ := newTestOutbox(t, repo, 3600, 10_000, 1)
	// Python-verified probe "outbox_publish".defaults
	if box.ReplayWindowSeconds() != 3600 || box.ReplayCapacity() != 10_000 || box.HeartbeatSec() != 15.0 {
		t.Errorf("defaults = %d/%d/%.1f; Python-verified 3600/10000/15.0",
			box.ReplayWindowSeconds(), box.ReplayCapacity(), box.HeartbeatSec())
	}

	queued, err := box.Publish("run_p", "run.queued", obj("attempt", 1, "session_id", "s_probe"), pinnedMeta)
	if err != nil {
		t.Fatalf("Publish(queued): %v", err)
	}
	parent := "run_parent"
	meta := pinnedMeta
	meta.ParentRunID = &parent
	started, err := box.Publish("run_p", "run.started", obj("attempt", 1), meta)
	if err != nil {
		t.Fatalf("Publish(started): %v", err)
	}

	// probe "outbox_publish".queued_envelope / started_envelope / appended.
	wantQueued := `{"event_id":"evt_00000001-0000-7000-8000-000000000000",` + pinnedEnvPrefix +
		`,"run_id":"run_p","parent_run_id":null,"seq":1,"type":"run.queued",` + pinnedMetaFooter +
		`,"persistence":"durable","payload":{"attempt":1,"session_id":"s_probe"}}`
	wantStarted := `{"event_id":"evt_00000002-0000-7000-8000-000000000000",` + pinnedEnvPrefix +
		`,"run_id":"run_p","parent_run_id":"run_parent","seq":2,"type":"run.started",` + pinnedMetaFooter +
		`,"persistence":"durable","payload":{"attempt":1}}`
	for i, testCase := range []struct {
		envelope *Envelope
		want     string
	}{{queued, wantQueued}, {started, wantStarted}} {
		got, err := testCase.envelope.ToJSON()
		if err != nil {
			t.Fatalf("envelope %d ToJSON: %v", i, err)
		}
		if got != testCase.want {
			t.Errorf("envelope %d = %q; Python-verified %q", i, got, testCase.want)
		}
	}
	// probe "outbox_publish".envelope_keys (insertion order of the frozen contract)
	wantKeys := []string{"event_id", "request_id", "workspace_id", "principal_id", "run_id",
		"parent_run_id", "seq", "type", "schema_version", "occurred_at", "producer", "persistence", "payload"}
	if got := queued.ToObj().Keys(); !reflect.DeepEqual(got, wantKeys) {
		t.Errorf("envelope keys = %v; Python-verified %v", got, wantKeys)
	}
	if len(repo.appended) != 2 || repo.appended[0].EventID != pinnedQueuedID || repo.appended[1].EventID != pinnedStartedID {
		t.Errorf("repository appends = %v; Python-verified the two durable envelopes in seq order",
			envelopeIDs(repo.appended))
	}

	// probe "outbox_publish" reading projections
	if got := box.LatestSeq("run_p"); got != 2 {
		t.Errorf("LatestSeq(run_p) = %d; Python-verified 2", got)
	}
	if got := box.OldestAvailableSeq("run_p"); got != 1 {
		t.Errorf("OldestAvailableSeq(run_p) = %d; Python-verified 1", got)
	}
	if box.IsTerminal("run_p") {
		t.Error("IsTerminal(run_p) = true; Python-verified false")
	}
	if got := box.TerminalType("run_p"); got != "" {
		t.Errorf("TerminalType(run_p) = %q; Python-verified None", got)
	}
	if got := seqs(box.Replay("run_p", 0)); !reflect.DeepEqual(got, []int64{1, 2}) {
		t.Errorf("Replay(all) seqs = %v; Python-verified [1 2]", got)
	}
	if got := seqs(box.Replay("run_p", 1)); !reflect.DeepEqual(got, []int64{2}) {
		t.Errorf("Replay(after 1) seqs = %v; Python-verified [2]", got)
	}
	// probe "outbox_publish" unknown-run projections
	if box.LatestSeq("run_never") != 0 || box.OldestAvailableSeq("run_never") != 0 ||
		box.IsTerminal("run_never") || box.TerminalType("run_never") != "" {
		t.Error("unknown-run projections drifted; Python-verified 0/0/false/None")
	}

	// probe "outbox_publish".persistence_gate
	transient := pinnedMeta
	transient.Persistence = PersistenceTransient
	if _, err := box.Publish("run_p", "run.queued", Obj{}, transient); err == nil ||
		err.Error() != "the outbox only stores durable events; heartbeats are built per connection" {
		t.Errorf("Publish(transient) err = %v; Python-verified ValueError %q", err,
			"the outbox only stores durable events; heartbeats are built per connection")
	}
}

func envelopeIDs(envelopes []*Envelope) []string {
	out := make([]string, len(envelopes))
	for i, envelope := range envelopes {
		out[i] = envelope.EventID
	}
	return out
}

func TestOutboxTerminalGuardCrossLanguage(t *testing.T) {
	repo := &recordingRepo{}
	box, _ := newTestOutbox(t, repo, 3600, 10_000, 3) // probe ids start at 3 for this case

	first, err := box.Publish("run_s", "run.succeeded", obj("state", "succeeded", "error", nil), pinnedMeta)
	if err != nil {
		t.Fatalf("Publish(first terminal): %v", err)
	}
	// probe "outbox_terminal".first_terminal: TerminalPayload.last_seq appended.
	wantFirst := `{"event_id":"evt_00000003-0000-7000-8000-000000000000",` + pinnedEnvPrefix +
		`,"run_id":"run_s","parent_run_id":null,"seq":1,"type":"run.succeeded",` + pinnedMetaFooter +
		`,"persistence":"durable","payload":{"state":"succeeded","error":null,"last_seq":1}}`
	if got, err := first.ToJSON(); err != nil || got != wantFirst {
		t.Errorf("first terminal = %q, %v; Python-verified %q", got, err, wantFirst)
	}

	// probe "outbox_terminal".duplicate_terminal: dropped, no seq consumed.
	duplicate, err := box.Publish("run_s", "run.failed", obj("state", "failed", "error", nil), pinnedMeta)
	if err != nil || duplicate != nil {
		t.Errorf("duplicate terminal = %v, %v; Python-verified None (deduped)", duplicate, err)
	}
	// probe "outbox_terminal".after_duplicate
	if box.LatestSeq("run_s") != 1 || !box.IsTerminal("run_s") || box.TerminalType("run_s") != "run.succeeded" {
		t.Errorf("after duplicate = latest %d terminal %v %q; Python-verified 1/true/run.succeeded",
			box.LatestSeq("run_s"), box.IsTerminal("run_s"), box.TerminalType("run_s"))
	}

	// probe "outbox_terminal".recovered: run.recovered clears the guard.
	recovered, err := box.Publish("run_s", "run.recovered", obj("checkpoint_seq", 0, "attempt", 2), pinnedMeta)
	if err != nil {
		t.Fatalf("Publish(recovered): %v", err)
	}
	if got, err := recovered.ToJSON(); err != nil || !containsJSON(got, `"seq":2,"type":"run.recovered"`) {
		t.Errorf("recovered = %q, %v; Python-verified seq 2 run.recovered", got, err)
	}
	if box.IsTerminal("run_s") || box.TerminalType("run_s") != "" || box.LatestSeq("run_s") != 2 {
		t.Errorf("after recovered: latest %d terminal %v %q; Python-verified 2/false/None",
			box.LatestSeq("run_s"), box.IsTerminal("run_s"), box.TerminalType("run_s"))
	}

	// probe "outbox_terminal".failed_after_recovered
	failed, err := box.Publish("run_s", "run.failed", obj("state", "failed", "error", nil), pinnedMeta)
	if err != nil {
		t.Fatalf("Publish(failed): %v", err)
	}
	wantFailed := `{"event_id":"evt_00000005-0000-7000-8000-000000000000",` + pinnedEnvPrefix +
		`,"run_id":"run_s","parent_run_id":null,"seq":3,"type":"run.failed",` + pinnedMetaFooter +
		`,"persistence":"durable","payload":{"state":"failed","error":null,"last_seq":3}}`
	if got, err := failed.ToJSON(); err != nil || got != wantFailed {
		t.Errorf("failed after recovered = %q, %v; Python-verified %q", got, err, wantFailed)
	}
	// probe "outbox_terminal".triple_terminal: second terminal after the fresh one.
	if triple, err := box.Publish("run_s", "run.cancelled", obj("state", "cancelled", "error", nil), pinnedMeta); err != nil || triple != nil {
		t.Errorf("triple terminal = %v, %v; Python-verified None (deduped)", triple, err)
	}
	if got := seqs(box.Replay("run_s", 0)); !reflect.DeepEqual(got, []int64{1, 2, 3}) {
		t.Errorf("final seqs = %v; Python-verified [1 2 3]", got)
	}
	if got := eventTypes(box.Replay("run_s", 0)); !reflect.DeepEqual(got,
		[]string{"run.succeeded", "run.recovered", "run.failed"}) {
		t.Errorf("event types = %v; Python-verified [run.succeeded run.recovered run.failed]", got)
	}

	// probe "outbox_terminal".merge_*: Python dict merge replaces in place.
	merged := obj("state", "cancelled", "last_seq", 99, "error", nil).Set("last_seq", 7)
	if got, want := mustJSON(t, merged), `{"state":"cancelled","last_seq":7,"error":null}`; got != want {
		t.Errorf("in-place merge = %q; Python-verified %q", got, want)
	}
	if got, want := mustJSON(t, obj("state", "succeeded", "error", nil).Set("last_seq", 3)),
		`{"state":"succeeded","error":null,"last_seq":3}`; got != want {
		t.Errorf("append merge = %q; Python-verified %q", got, want)
	}
}

func eventTypes(envelopes []*Envelope) []string {
	out := make([]string, len(envelopes))
	for i, envelope := range envelopes {
		out[i] = envelope.Type
	}
	return out
}

func containsJSON(haystack, needle string) bool { return contains(haystack, needle) }

func TestOutboxPruneCrossLanguage(t *testing.T) {
	// probe "outbox_prune": replay_capacity=2 keeps the two newest events; the
	// dropped ids become tombstones (event_id -> seq) and the durable prune is
	// requested with the outbox's own window/capacity.
	repo := &recordingRepo{}
	box, _ := newTestOutbox(t, repo, 3600, 2, 6)
	published := []int64{}
	for i := 1; i <= 4; i++ {
		envelope, err := box.Publish("run_c", "run.output.delta", obj("n", i), pinnedMeta)
		if err != nil {
			t.Fatalf("Publish: %v", err)
		}
		published = append(published, envelope.Seq)
	}
	if !reflect.DeepEqual(published, []int64{1, 2, 3, 4}) {
		t.Errorf("published seqs = %v; Python-verified [1 2 3 4]", published)
	}
	if got := seqs(box.Replay("run_c", 0)); !reflect.DeepEqual(got, []int64{3, 4}) {
		t.Errorf("remaining seqs = %v; Python-verified [3 4]", got)
	}
	if box.LatestSeq("run_c") != 4 || box.OldestAvailableSeq("run_c") != 3 {
		t.Errorf("latest/oldest = %d/%d; Python-verified 4/3", box.LatestSeq("run_c"), box.OldestAvailableSeq("run_c"))
	}
	// Python-verified probe "outbox_prune".tombstones
	if seq, ok := box.TombstoneSeq("run_c", "evt_00000006-0000-7000-8000-000000000000"); !ok || seq != 1 {
		t.Errorf("tombstone[evt_00000006] = %d,%v; Python-verified 1,true", seq, ok)
	}
	if seq, ok := box.TombstoneSeq("run_c", "evt_00000007-0000-7000-8000-000000000000"); !ok || seq != 2 {
		t.Errorf("tombstone[evt_00000007] = %d,%v; Python-verified 2,true", seq, ok)
	}
	if got := box.TombstoneIDs("run_c"); !reflect.DeepEqual(got, []string{
		"evt_00000006-0000-7000-8000-000000000000", "evt_00000007-0000-7000-8000-000000000000"}) {
		t.Errorf("tombstone ids = %v; Python-verified the two evicted ids oldest first", got)
	}
	if got := seqs(repo.appended); !reflect.DeepEqual(got, []int64{1, 2, 3, 4}) {
		t.Errorf("appended seqs = %v; Python-verified [1 2 3 4] (the append happens before pruning)", got)
	}
	wantCalls := []pruneCall{{"run_c", 3600, 2}, {"run_c", 3600, 2}}
	if !reflect.DeepEqual(repo.pruneCalls, wantCalls) {
		t.Errorf("prune calls = %+v; Python-verified %+v", repo.pruneCalls, wantCalls)
	}

	// probe "outbox_prune".window: advancing the clock past the replay window
	// evicts the previously cached event even when the capacity is not reached.
	repoWindow := &recordingRepo{}
	boxWindow, clock := newTestOutbox(t, repoWindow, 10, 1000, 10)
	first, err := boxWindow.Publish("run_w", "run.output.delta", obj("n", 1), pinnedMeta)
	if err != nil {
		t.Fatalf("Publish: %v", err)
	}
	*clock = frozen + 100.0
	second, err := boxWindow.Publish("run_w", "run.output.delta", obj("n", 2), pinnedMeta)
	if err != nil {
		t.Fatalf("Publish: %v", err)
	}
	if first.OccurredAt != frozenStamp || second.OccurredAt != "2026-01-02T03:05:45.123Z" {
		t.Errorf("occurred_at = %q/%q; Python-verified %q/%q",
			first.OccurredAt, second.OccurredAt, frozenStamp, "2026-01-02T03:05:45.123Z")
	}
	if got := seqs(boxWindow.Replay("run_w", 0)); !reflect.DeepEqual(got, []int64{2}) {
		t.Errorf("window remaining seqs = %v; Python-verified [2]", got)
	}
	if seq, ok := boxWindow.TombstoneSeq("run_w", "evt_0000000a-0000-7000-8000-000000000000"); !ok || seq != 1 {
		t.Errorf("window tombstone = %d,%v; Python-verified 1,true", seq, ok)
	}
	if boxWindow.LatestSeq("run_w") != 2 || boxWindow.OldestAvailableSeq("run_w") != 2 {
		t.Errorf("window latest/oldest = %d/%d; Python-verified 2/2",
			boxWindow.LatestSeq("run_w"), boxWindow.OldestAvailableSeq("run_w"))
	}
	if want := []pruneCall{{"run_w", 10, 1000}}; !reflect.DeepEqual(repoWindow.pruneCalls, want) {
		t.Errorf("window prune calls = %+v; Python-verified %+v", repoWindow.pruneCalls, want)
	}
}

func TestOutboxResolveCursorCrossLanguage(t *testing.T) {
	box, _ := newTestOutbox(t, &recordingRepo{}, 3600, 10_000, 12)
	for i := 1; i <= 3; i++ {
		if _, err := box.Publish("run_cur", "run.output.delta", obj("n", i), pinnedMeta); err != nil {
			t.Fatalf("Publish: %v", err)
		}
	}
	eventIDs := envelopeIDs(box.Replay("run_cur", 0))
	wantIDs := []string{"evt_0000000c-0000-7000-8000-000000000000",
		"evt_0000000d-0000-7000-8000-000000000000", "evt_0000000e-0000-7000-8000-000000000000"}
	if !reflect.DeepEqual(eventIDs, wantIDs) {
		t.Fatalf("event ids = %v; probe expects %v", eventIDs, wantIDs)
	}
	header := eventIDs[1]
	cursorOf := func(value int64) *int64 { return &value }
	mustCursor := func(t *testing.T, got int64, err error, want int64) {
		t.Helper()
		if err != nil {
			t.Errorf("ResolveCursor err = %v; Python-verified %d", err, want)
			return
		}
		if got != want {
			t.Errorf("ResolveCursor = %d; Python-verified %d", got, want)
		}
	}

	// probe "outbox_cursor" successes
	got, err := box.ResolveCursor("run_cur", &header, nil)
	mustCursor(t, got, err, 2) // header_seq2
	got, err = box.ResolveCursor("run_cur", &header, cursorOf(2))
	mustCursor(t, got, err, 2) // header_and_same_after
	got, err = box.ResolveCursor("run_cur", nil, nil)
	mustCursor(t, got, err, 0) // after_none
	got, err = box.ResolveCursor("run_cur", nil, cursorOf(0))
	mustCursor(t, got, err, 0) // after_zero
	got, err = box.ResolveCursor("run_cur", nil, cursorOf(3))
	mustCursor(t, got, err, 3) // after_latest

	// probe "outbox_cursor" conflicts
	checkError(t, errOrNil(box.ResolveCursor("run_cur", &header, cursorOf(3))), 409, "CONFLICT",
		"Last-Event-ID and after_seq must point at the same position") // header_and_mismatch_after
	unknown := "evt_ffffffff-0000-7000-8000-000000000000"
	checkError(t, errOrNil(box.ResolveCursor("run_cur", &unknown, nil)), 409, "CONFLICT",
		"Last-Event-ID does not belong to this run") // header_unknown
	checkError(t, errOrNil(box.ResolveCursor("run_cur", nil, cursorOf(-1))), 409, "CONFLICT",
		"after_seq must be non-negative") // after_negative
	checkError(t, errOrNil(box.ResolveCursor("run_cur", nil, cursorOf(4))), 409, "CONFLICT",
		"after_seq is ahead of the latest committed event") // after_ahead

	// probe "outbox_cursor".header_tombstoned: an evicted id is 410, not 409.
	evictedID := "evt_ffffffff-0000-7000-8000-000000000001"
	box.tombstonesFor("run_cur").set(evictedID, 1)
	expired := checkError(t, errOrNil(box.ResolveCursor("run_cur", &evictedID, nil)), 410, "REPLAY_EXPIRED",
		"replay window expired; recover from the run snapshot")
	if expired.RunID != "run_cur" {
		t.Errorf("410 run_id = %q; Python-verified run_cur", expired.RunID)
	}
	if want := map[string]any{"run_id": "run_cur", "oldest_available_seq": int64(1), "latest_seq": int64(3)}; !reflect.DeepEqual(expired.Details, want) {
		t.Errorf("410 details = %v; Python-verified %v", expired.Details, want)
	}

	// probe "outbox_cursor" empty-run cases (latest=0, oldest=0)
	got, err = box.ResolveCursor("run_never", nil, nil)
	mustCursor(t, got, err, 0) // empty_after_none
	got, err = box.ResolveCursor("run_never", nil, cursorOf(0))
	mustCursor(t, got, err, 0) // empty_after_zero
	checkError(t, errOrNil(box.ResolveCursor("run_never", nil, cursorOf(1))), 409, "CONFLICT",
		"after_seq is ahead of the latest committed event") // empty_after_one
	checkError(t, errOrNil(box.ResolveCursor("run_never", &unknown, nil)), 409, "CONFLICT",
		"Last-Event-ID does not belong to this run") // empty_header_unknown

	// probe "outbox_cursor" evicted window: oldest=3 latest=4 so cursor <
	// oldest-1 falls out of the window, oldest-1 is still legal.
	pruned, _ := newTestOutbox(t, &recordingRepo{}, 3600, 2, 15)
	for i := 0; i < 4; i++ {
		if _, err := pruned.Publish("run_c2", "run.output.delta", obj("n", i), pinnedMeta); err != nil {
			t.Fatalf("Publish: %v", err)
		}
	}
	if pruned.OldestAvailableSeq("run_c2") != 3 || pruned.LatestSeq("run_c2") != 4 {
		t.Fatalf("evicted oldest/latest = %d/%d; Python-verified 3/4",
			pruned.OldestAvailableSeq("run_c2"), pruned.LatestSeq("run_c2"))
	}
	for _, after := range []int64{0, 1} {
		value := after
		label := "evicted_after_zero"
		if after == 1 {
			label = "evicted_after_one"
		}
		expired := checkError(t, errOrNil(pruned.ResolveCursor("run_c2", nil, &value)), 410, "REPLAY_EXPIRED",
			"replay window expired; recover from the run snapshot")
		if want := map[string]any{"run_id": "run_c2", "oldest_available_seq": int64(3), "latest_seq": int64(4)}; !reflect.DeepEqual(expired.Details, want) {
			t.Errorf("%s details = %v; Python-verified %v", label, expired.Details, want)
		}
	}
	got, err = pruned.ResolveCursor("run_c2", nil, cursorOf(2))
	mustCursor(t, got, err, 2) // evicted_after_oldest_minus_one
	got, err = pruned.ResolveCursor("run_c2", nil, cursorOf(3))
	mustCursor(t, got, err, 3) // evicted_after_oldest
}

// errOrNil keeps the two-value call readable inside checkError.
func errOrNil(cursor int64, err error) error { return err }

func TestOutboxStreamEnvelopesCrossLanguage(t *testing.T) {
	repo := &recordingRepo{}
	box, _ := newTestOutbox(t, repo, 3600, 10_000, 0x13) // probe ids 0x13/0x14
	parent := "run_parent"
	meta := pinnedMeta
	meta.ParentRunID = &parent
	heartbeat := box.Heartbeat("run_hb", 3, meta)
	wantHeartbeat := `{"event_id":"evt_00000013-0000-7000-8000-000000000000",` + pinnedEnvPrefix +
		`,"run_id":"run_hb","parent_run_id":"run_parent","seq":3,"type":"stream.heartbeat",` + pinnedMetaFooter +
		`,"persistence":"transient","payload":{"last_committed_seq":3,"server_time":"2026-01-02T03:04:05.123Z"}}`
	if got, err := heartbeat.ToJSON(); err != nil || got != wantHeartbeat {
		t.Errorf("heartbeat = %q, %v; Python-verified %q", got, err, wantHeartbeat)
	}
	backpressure := box.Backpressure("run_bp", 0, pinnedMeta)
	wantBackpressure := `{"event_id":"evt_00000014-0000-7000-8000-000000000000",` + pinnedEnvPrefix +
		`,"run_id":"run_bp","parent_run_id":null,"seq":0,"type":"stream.backpressure",` + pinnedMetaFooter +
		`,"persistence":"transient","payload":{"last_committed_seq":0}}`
	if got, err := backpressure.ToJSON(); err != nil || got != wantBackpressure {
		t.Errorf("backpressure = %q, %v; Python-verified %q", got, err, wantBackpressure)
	}

	// probe "outbox_stream".subscribe_from_start / subscribe_after_terminal.
	if _, err := box.Publish("run_ev", "run.queued", obj("attempt", 1), pinnedMeta); err != nil {
		t.Fatalf("Publish: %v", err)
	}
	terminal, err := box.Publish("run_ev", "run.succeeded", obj("state", "succeeded", "error", nil), pinnedMeta)
	if err != nil {
		t.Fatalf("Publish: %v", err)
	}
	terminalType, terminalSeq := box.TerminalType("run_ev"), box.TerminalSeq("run_ev")
	if terminalType != "run.succeeded" || terminalSeq != 2 {
		t.Fatalf("terminal capture = %q/%d; Python-verified run.succeeded/2", terminalType, terminalSeq)
	}
	if ShouldCloseTerminal(terminalType, terminalSeq, 0) {
		t.Error("subscribe from start closed early; Python-verified it replays then stops at the terminal")
	}
	if pending := box.Pending("run_ev", 0); !reflect.DeepEqual(seqs(pending), []int64{1, 2}) {
		t.Errorf("pending from start = %v; Python-verified [1 2]", seqs(pending))
	}
	if !IsTerminalEventType(terminal.Type) {
		t.Error("the second replayed event must be the terminal one (Python stops after yielding it)")
	}
	if !ShouldCloseTerminal(terminalType, terminalSeq, 2) {
		t.Error("subscribe after the terminal must close immediately; Python-verified []")
	}
	if pending := box.Pending("run_ev", 2); len(pending) != 0 {
		t.Errorf("pending after terminal = %v; Python-verified []", seqs(pending))
	}

	// probe "outbox_stream".subscribe_event_then_heartbeat: one durable event,
	// then the cursor's heartbeat with last_committed_seq=cursor.
	if _, err := box.Publish("run_hb2", "run.queued", obj("attempt", 1), pinnedMeta); err != nil {
		t.Fatalf("Publish: %v", err)
	}
	hbTerminalType := box.TerminalType("run_hb2")
	cursor := int64(0)
	if ShouldCloseTerminal(hbTerminalType, box.TerminalSeq("run_hb2"), cursor) {
		t.Fatal("non-terminal run must not close")
	}
	for _, event := range box.Pending("run_hb2", cursor) {
		cursor = event.Seq
	}
	if cursor != 1 {
		t.Fatalf("cursor after replay = %d; Python-verified 1", cursor)
	}
	idle := box.Heartbeat("run_hb2", cursor, pinnedMeta)
	if idle.Seq != 1 || idle.Type != HeartbeatEventType {
		t.Errorf("idle heartbeat = seq %d type %q; Python-verified 1/stream.heartbeat", idle.Seq, idle.Type)
	}
	if value, ok := idle.Payload.Get("last_committed_seq"); !ok || value != int64(1) {
		t.Errorf("idle heartbeat last_committed_seq = %#v; Python-verified 1", value)
	}
	if value, ok := idle.Payload.Get("server_time"); !ok || value != frozenStamp {
		t.Errorf("idle heartbeat server_time = %#v; Python-verified %q", value, frozenStamp)
	}
}

func TestOutboxLoadCrossLanguage(t *testing.T) {
	// probe "outbox_load": hydration resumes next_seq after the last stored event
	// and rebuilds the terminal guard from the LAST stored terminal event.
	hydrate := map[string][]*Envelope{
		"run_h1": {
			{EventID: "evt_0001", RunID: "run_h1", Seq: 1, Type: "run.queued", OccurredAt: frozenStamp},
			{EventID: "evt_0002", RunID: "run_h1", Seq: 2, Type: "run.started", OccurredAt: frozenStamp},
			{EventID: "evt_0003", RunID: "run_h1", Seq: 3, Type: "run.succeeded", OccurredAt: frozenStamp},
		},
		"run_h2": {},
		"run_h3": {
			{EventID: "evt_0001", RunID: "run_h3", Seq: 1, Type: "run.queued", OccurredAt: frozenStamp},
			{EventID: "evt_0002", RunID: "run_h3", Seq: 2, Type: "run.recovered", OccurredAt: frozenStamp},
			{EventID: "evt_0003", RunID: "run_h3", Seq: 3, Type: "run.failed", OccurredAt: frozenStamp},
			{EventID: "evt_0004", RunID: "run_h3", Seq: 4, Type: "run.cancelled", OccurredAt: frozenStamp},
		},
	}
	repo := &recordingRepo{hydrate: hydrate, runIDs: []string{"run_h1", "run_h2", "run_h3"}}
	box, _ := newTestOutbox(t, repo, 3600, 10_000, 1)
	box.Load()

	if got := box.LatestSeq("run_h1"); got != 3 {
		t.Errorf("run_h1 latest = %d; Python-verified 3", got)
	}
	if got := box.TerminalType("run_h1"); got != "run.succeeded" || !box.IsTerminal("run_h1") {
		t.Errorf("run_h1 terminal = %q/%v; Python-verified run.succeeded/true", got, box.IsTerminal("run_h1"))
	}
	if got := seqs(box.Replay("run_h1", 0)); !reflect.DeepEqual(got, []int64{1, 2, 3}) {
		t.Errorf("run_h1 replay seqs = %v; Python-verified [1 2 3]", got)
	}
	if box.LatestSeq("run_h2") != 0 || box.IsTerminal("run_h2") || box.TerminalType("run_h2") != "" {
		t.Errorf("run_h2 = %d/%v/%q; Python-verified 0/false/None",
			box.LatestSeq("run_h2"), box.IsTerminal("run_h2"), box.TerminalType("run_h2"))
	}
	if box.LatestSeq("run_h3") != 4 || box.TerminalType("run_h3") != "run.cancelled" {
		t.Errorf("run_h3 = %d/%q; Python-verified 4/run.cancelled (last terminal wins)",
			box.LatestSeq("run_h3"), box.TerminalType("run_h3"))
	}
	// probe "outbox_load".loaded_twice_latest: load is a no-op once hydrated.
	before := box.LatestSeq("run_h1")
	box.Load()
	if !box.Loaded() || box.LatestSeq("run_h1") != before {
		t.Errorf("second Load changed state: loaded=%v latest=%d; Python-verified no-op", box.Loaded(), box.LatestSeq("run_h1"))
	}
}

func TestOutboxPublishAfterLoadKeepsSequence(t *testing.T) {
	// Not a probe case: documents that a hydrated run continues its sequence
	// (next_seq = last stored seq + 1) instead of restarting at 1.
	hydrate := map[string][]*Envelope{
		"run_l": {
			{EventID: "evt_0001", RunID: "run_l", Seq: 1, Type: "run.queued", OccurredAt: frozenStamp},
			{EventID: "evt_0002", RunID: "run_l", Seq: 2, Type: "run.started", OccurredAt: frozenStamp},
		},
	}
	repo := &recordingRepo{hydrate: hydrate, runIDs: []string{"run_l"}}
	box, _ := newTestOutbox(t, repo, 3600, 10_000, 20)
	box.Load()
	envelope, err := box.Publish("run_l", "run.output.delta", obj("n", 1), pinnedMeta)
	if err != nil {
		t.Fatalf("Publish: %v", err)
	}
	if envelope.Seq != 3 {
		t.Errorf("resumed seq = %d; expected 3 (last stored 2 + 1)", envelope.Seq)
	}
}
