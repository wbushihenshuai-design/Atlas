package runevents

import "strings"

// SerializeSSE mirrors services/run/outbox.py serialize_sse: one SSE frame.
//
// Durable events carry an “id:“ line (the resumable Last-Event-ID); transient
// envelopes (stream.heartbeat / stream.backpressure) never do. The data line is
// the compact, insertion-ordered JSON of the whole envelope.
func SerializeSSE(envelope *Envelope) (string, error) {
	lines := make([]string, 0, 3)
	if envelope.Persistence == PersistenceDurable {
		lines = append(lines, "id: "+envelope.EventID)
	}
	lines = append(lines, "event: "+envelope.Type)
	data, err := envelope.ToJSON()
	if err != nil {
		return "", err
	}
	lines = append(lines, "data: "+data)
	return strings.Join(lines, "\n") + "\n\n", nil
}

// RedactReasoning mirrors the reasoning gate inside service.py sse_stream:
//
//	if not authorized_reasoning and isinstance(payload, dict):
//	    if "reasoning_content_delta" in payload: payload["reasoning_content_delta"] = ""
//	    payload.pop("reasoning_content", None)
//
// Raw reasoning stays internal (open question #3): an unauthorized subscriber
// sees an empty delta and no full reasoning content. Python mutates the
// envelope's payload dict in place; Obj is a slice value, so callers must use
// the returned payload. An authorized stream is returned unchanged.
func RedactReasoning(payload Obj, authorizedReasoning bool) Obj {
	if authorizedReasoning {
		return payload
	}
	redacted := payload.Clone()
	if _, ok := redacted.Get("reasoning_content_delta"); ok {
		redacted = redacted.Set("reasoning_content_delta", "")
	}
	if _, ok := redacted.Get("reasoning_content"); ok {
		out := redacted[:0]
		for _, field := range redacted {
			if field.Key != "reasoning_content" {
				out = append(out, field)
			}
		}
		redacted = out
	}
	return redacted
}

// ------------------------------------------------------------------ SSE pump
//
// The pure branches of service.py sse_stream's pump/consumer loop. The asyncio
// queue, the sleep and the connection lifetime stay with the caller.

// IsDurable reports envelope["persistence"] == "durable".
func IsDurable(persistence string) bool { return persistence == PersistenceDurable }

// ShouldDropTransient mirrors "transient items may be dropped first": a
// non-durable envelope is skipped while the queue is at capacity.
func ShouldDropTransient(persistence string, queueSize, capacity int) bool {
	return !IsDurable(persistence) && queueSize >= capacity
}

// ShouldBlockDurable mirrors the durable branch: a durable envelope waits for
// queue space (it must not be dropped) while the queue is at capacity.
func ShouldBlockDurable(persistence string, queueSize, capacity int) bool {
	return IsDurable(persistence) && queueSize >= capacity
}

// BackpressureDue mirrors the close rule: once the queue has been full for
// close_sec, a backpressure envelope is emitted and the stream ends.
func BackpressureDue(fullSince, now, closeSec float64) bool { return now-fullSince >= closeSec }

// TracksCommittedSeq mirrors "if durable: last_committed = envelope['seq']":
// only durable envelopes advance the heartbeat/backpressure cursor.
func TracksCommittedSeq(persistence string) bool { return IsDurable(persistence) }
