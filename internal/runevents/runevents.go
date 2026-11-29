// Package runevents is the Go port of the run event bridge/outbox PURE logic:
//
//   - services/run/events.py: the M1 in-process EventLog (per-run sequence
//     numbers starting at 1, envelope construction, replay(filter, limit),
//     max_replay_per_run trimming, idle heartbeat envelopes);
//   - services/run/outbox.py: RunEventOutbox.publish (durable envelope,
//     first-writer-wins terminal guard, the run.recovered terminal reset,
//     TerminalPayload.last_seq injection), load hydration, _prune (capacity +
//     window eviction with event_id->seq tombstones), resolve_cursor
//     (Last-Event-ID / after_seq validation: 409 CONFLICT vs 410
//     REPLAY_EXPIRED), replay/latest_seq/oldest_available_seq, heartbeat and
//     backpressure transient envelopes, and serialize_sse (SSE framing);
//   - services/run/service.py sse_stream's pure shaping: reasoning redaction
//     for unauthorized streams and the durable/transient queue-drop decision;
//   - services/run/repository.py pending_events / mark_events_published and the
//     additive relay faces in services/run/router.py + services/run/dispatch.py
//     (event_ids/task_ids validation, {"marked"} / {"cleared"} envelopes, the
//     "flow reports seam is not configured" 503).
//
// Only the pure decision/validation logic is ported. asyncio.Lock/Condition,
// the SQLite writes (run_events INSERT/DELETE, published_at UPDATE), the NATS
// relay, uuid randomness and time.time() stay with the caller; the clock and
// the id generator are injected, exactly like the Python owners read them at
// the call site. The durable sink and hydration source are a small Repository
// interface so publish/prune call order is observable in tests.
//
// This package is COMPLEMENTARY to internal/runstate, not a duplicate: the
// event-side terminal guard here only keeps the *event log* consistent
// (“_terminal“ first-writer-wins); the state-machine legality, the
// repository mark_terminal race, cancel guards and recovery guards all stay in
// runstate. No run state value is defined or transitioned here.
//
// Structured contract errors reuse runstate.Error (the same
// services/run/errors.py RunError envelope): 409 CONFLICT, 410 REPLAY_EXPIRED,
// 400 VALIDATION_FAILED, 503 UPSTREAM_UNAVAILABLE. The bare ValueError texts of
// the Python owners are mirrored as plain Go errors with identical messages.
//
// Byte-fidelity contract for the SSE wire:
//   - envelope JSON is produced by EncodeJSON, which mirrors
//     json.dumps(v, ensure_ascii=False, separators=(",",":")) with INSERTION
//     order (the SSE data line is order-sensitive). Obj carries key order; a
//     map[string]any value is emitted with sorted keys (documented divergence,
//     see EncodeJSON).
//   - floats use CPython repr formatting (shortest round-trip, fixed for
//     -4 < decpt <= 16, otherwise scientific with a two-digit exponent) and the
//     non-standard NaN/Infinity/-Infinity literals.
//   - occurred_at uses ids.to_rfc3339 (UTC, millisecond truncation, "Z").
//
// Known divergences (documented, not silently "fixed"):
//   - JSON integers are limited to int64; CPython ints are unbounded.
//   - Strings must be valid UTF-8 (no lone-surrogate representation exists).
//   - map[string]any payloads serialize with sorted keys; Python would keep the
//     dict's insertion order. Obj is the order-preserving choice.
//   - uuid4 is crypto/rand-based (the Python values are random too); tests
//     inject a deterministic id source.
package runevents
