package gatewaylogic

// Idempotency replay window: the (principal_id, method, canonical_route, key)
// scope, the stored first response, and the lazy TTL purge that frees a key
// again (contracts/README.md: default retention 24h, same key + same
// fingerprint replays with replayed=true, a different fingerprint is a 409).

// DefaultTTLSec mirrors GatewayConfig.idempotency_ttl_sec = 86_400 (24h).
const DefaultTTLSec = 86_400

// Record states (idempotency.py IdempotencyRecord.state).
const (
	StateInFlight = "in_flight"
	StateComplete = "complete"
)

// Scope is the idempotency key: idempotency.py IdempotencyScope
// (principal_id, method, canonical_route, key). It is comparable and thus
// usable directly as a map key.
type Scope struct {
	PrincipalID    string
	Method         string
	CanonicalRoute string
	Key            string
}

// Outcome is the begin() decision (idempotency.py returns these strings).
type Outcome string

const (
	// OutcomeNew means no live record existed: execute and own the key.
	OutcomeNew Outcome = "new"
	// OutcomeReplay means a completed record with the same fingerprint exists.
	OutcomeReplay Outcome = "replay"
	// OutcomeInFlight means the first execution is still running.
	OutcomeInFlight Outcome = "in_flight"
	// OutcomeReused means the key exists with a different fingerprint.
	OutcomeReused Outcome = "reused"
)

// Record mirrors idempotency.py IdempotencyRecord. Nil StatusCode/OperationID
// stand for Python None (a zero StatusCode is preserved, because replay uses
// `status_code or 200`).
type Record struct {
	Fingerprint string
	State       string
	StatusCode  *int
	Body        any
	OperationID *string
	CreatedAt   float64
	ExpiresAt   float64
}

// Store mirrors idempotency.py IdempotencyStore: in-process records on a lazy
// TTL replay window. The clock is injected (time.time() in Python).
type Store struct {
	TTLSec  int
	Now     func() float64
	records map[Scope]*Record
}

// NewStore builds a store with the given TTL in seconds. A nil clock means the
// Python default (time.time()); tests inject a frozen clock.
func NewStore(ttlSec int, now func() float64) *Store {
	if now == nil {
		now = WallClock
	}
	return &Store{TTLSec: ttlSec, Now: now, records: map[Scope]*Record{}}
}

// Begin mirrors IdempotencyStore.begin: purge expired records first
// (expires_at <= now), then classify the scope. Only a "new" outcome creates a
// record (state in_flight, expires_at = now + ttl). The returned record is nil
// for "new" and the live record otherwise, like the Python tuple. The optional
// operationID is Python's keyword-only `operation_id=None`.
func (s *Store) Begin(scope Scope, fingerprint string, operationID ...*string) (Outcome, *Record) {
	var opID *string
	if len(operationID) > 0 {
		opID = operationID[0]
	}
	now := s.Now()
	s.purge(now)
	if record, ok := s.records[scope]; ok {
		switch {
		case record.Fingerprint != fingerprint:
			return OutcomeReused, record
		case record.State == StateInFlight:
			return OutcomeInFlight, record
		default:
			return OutcomeReplay, record
		}
	}
	record := &Record{
		Fingerprint: fingerprint,
		State:       StateInFlight,
		OperationID: opID,
		CreatedAt:   now,
		ExpiresAt:   now + float64(s.TTLSec),
	}
	s.records[scope] = record
	return OutcomeNew, nil
}

// Complete mirrors IdempotencyStore.complete: mark the stored record done with
// the first response. Unknown scopes are a no-op (the record may have expired).
func (s *Store) Complete(scope Scope, statusCode int, body any) {
	record, ok := s.records[scope]
	if !ok {
		return
	}
	record.State = StateComplete
	status := statusCode
	record.StatusCode = &status
	record.Body = body
}

// Abort mirrors IdempotencyStore.abort: release an in-flight record after an
// upstream failure so the key stays reusable. Completed records survive.
func (s *Store) Abort(scope Scope) {
	record, ok := s.records[scope]
	if !ok {
		return
	}
	if record.State == StateInFlight {
		delete(s.records, scope)
	}
}

// Len reports the live record count (Python callers/tests read _records).
func (s *Store) Len() int { return len(s.records) }

func (s *Store) purge(now float64) {
	for scope, record := range s.records {
		if record.ExpiresAt <= now {
			delete(s.records, scope)
		}
	}
}

// Response is the pure content of the gateway decision (no JSONResponse):
// HTTP status, JSON content and the headers the contract defines.
type Response struct {
	StatusCode int
	Content    any
	Headers    map[string]string
}

// ReplayResponse mirrors idempotency.py replay_response: the stored first
// result with replayed=true added for dict bodies (shallow copy; non-dict
// bodies pass through unchanged), `status_code or 200`, and the replay headers.
func ReplayResponse(record *Record, requestID string) Response {
	body := record.Body
	if dict, ok := body.(map[string]any); ok {
		copied := make(map[string]any, len(dict)+1)
		for key, value := range dict {
			copied[key] = value
		}
		copied["replayed"] = true
		body = copied
	}
	statusCode := 200
	if record.StatusCode != nil && *record.StatusCode != 0 {
		statusCode = *record.StatusCode
	}
	return Response{
		StatusCode: statusCode,
		Content:    body,
		Headers: map[string]string{
			"X-Request-ID":         requestID,
			"Idempotency-Replayed": "true",
		},
	}
}

// InFlightResponse mirrors idempotency.py in_flight_response: 202 with
// status=in_progress, the original operation id under id_field (omitted when the
// id is nil/empty, like Python truthiness) and Retry-After: 1. idField defaults
// to "run_id"; v1.py passes id_field="call_id" for tool execution.
func InFlightResponse(operationID *string, requestID string, idField ...string) Response {
	field := "run_id"
	if len(idField) > 0 {
		field = idField[0]
	}
	content := map[string]any{"status": "in_progress"}
	if operationID != nil && *operationID != "" {
		content[field] = *operationID
	}
	return Response{
		StatusCode: 202,
		Content:    content,
		Headers: map[string]string{
			"Retry-After":  "1",
			"X-Request-ID": requestID,
		},
	}
}

// HandleOutcome mirrors the post-begin branch shared by v1.py and legacy.py:
//
//	reused    -> 409 IDEMPOTENCY_KEY_REUSED
//	in_flight -> 202 + operation id + Retry-After
//	replay    -> stored response marked replayed=true
//	new       -> caller executes (handled=false)
//
// operationID is the operation id of the request being served (v1.py passes
// spec.run_id / call.call_id). A "replay" without a record is not handled, like
// Python's `outcome == "replay" and record is not None`.
func HandleOutcome(outcome Outcome, record *Record, operationID *string, requestID string) (Response, *Error, bool) {
	switch outcome {
	case OutcomeReused:
		return Response{}, ConflictReused(), true
	case OutcomeInFlight:
		return InFlightResponse(operationID, requestID), nil, true
	case OutcomeReplay:
		if record != nil {
			return ReplayResponse(record, requestID), nil, true
		}
	}
	return Response{}, nil, false
}
