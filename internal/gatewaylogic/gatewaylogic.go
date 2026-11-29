// Package gatewaylogic is the Go port of the gateway idempotency + rate-limit
// PURE logic:
//
//   - services/gateway/idempotency.py: fingerprint_payload (canonical SHA-256
//     over the business request, request_id excluded), IdempotencyStore
//     begin/complete/abort with the lazy 24h replay window, replay_response and
//     in_flight_response body/status/header shaping;
//   - services/gateway/ratelimit.py: TokenBucket.consume (refill + one-token
//     take) and RateLimiter.check (one lazily created bucket per principal);
//   - services/gateway/errors.py: only the two decisions this owner makes —
//     conflict(code="IDEMPOTENCY_KEY_REUSED") and rate_limited(retry_after_sec)
//     with the contract envelope fields (status, code, retryable, Retry-After).
//
// The ASGI/HTTP middleware is deliberately NOT ported: GatewayMiddleware
// (service.py), the /api/v1 and legacy route bodies (v1.py, legacy.py), the
// FastAPI JSONResponse objects and the transport/upstream client stay Python.
// What is ported is the decision content those layers delegate to: which
// fingerprint, which replay-window outcome, and how many seconds until the
// bucket refills. Response shaping is returned as plain values (StatusCode,
// Content, Headers) instead of a JSONResponse.
//
// Every clock is injected as float64 seconds (time.time() for idempotency
// records, time.monotonic() for buckets), so the logic is deterministic; the
// Python owners read the clock at the same call sites. nil means "use the wall
// clock", which is the Python default (time.time / time.monotonic).
//
// Precision/normalization contract mirrored from CPython:
//   - fingerprint_payload serializes exactly like
//     json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",",":"), default=str):
//     keys sorted by code point (UTF-8 byte order), compact separators, raw
//     UTF-8, \u00xx only for control characters below 0x20 (with the \b \t \n
//     \f \r shortcuts), floats formatted like repr() (shortest round-trip, fixed
//     for -4 < decpt <= 16, otherwise scientific with a two-digit exponent),
//     NaN/Infinity/-Infinity emitted as Python's non-standard JSON literals.
//   - Rate limiter arithmetic is the same IEEE-754 operation order as Python
//     ((tokens + (now-last)*refill) capped by capacity, then
//     (1-tokens)/refill), so bit-identical floats are expected.
//
// Known divergences (documented, not silently "fixed"):
//   - method.upper() is Go strings.ToUpper: identical for ASCII HTTP verbs
//     (the whole contract); Python applies full Unicode uppercase (e.g. "ß"
//     -> "SS") which Go keeps as "ß", so a non-ASCII method can fingerprint
//     differently.
//   - Supported value types are nil/bool/string/ints/float64/[]any/
//     map[string]any plus PyObject (the default=str escape hatch). Python also
//     serializes tuples, dict keys other than str, and arbitrary ints; Go
//     reports an unsupported-type error instead (ints are limited to int64,
//     map keys are strings only — the JSON-object domain real payloads live in).
//   - Strings must be valid UTF-8; Python raises UnicodeEncodeError on a lone
//     surrogate, Go returns an error on invalid UTF-8 (no lone-surrogate
//     representation exists). Circular references error out where Python raises
//     ValueError; depth is bounded by the Go stack.
//   - Typed bodies: Python strips "request_id" only when body is a dict; Go
//     mirrors that, so a body that is a []any keeps any "request_id" field.
//   - RetryAfterHeader rejects NaN/±Inf and values beyond int64: Python
//     int(nan)/int(inf) raise ValueError/OverflowError (a 500 INTERNAL at the
//     gateway) and Python ints are unbounded.
//   - IdempotencyStore.TTLSec is an int like the Python constructor argument;
//     records store float64 created_at/expires_at.
package gatewaylogic

import (
	"fmt"
	"math"
	"strconv"
	"strings"
	"time"
)

// Contract codes owned by the gateway idempotency/rate-limit decisions
// (contracts/README.md error table).
const (
	CodeIdempotencyKeyReused = "IDEMPOTENCY_KEY_REUSED"
	CodeRateLimited          = "RATE_LIMITED"
)

// Error is the structured contract error (common.schema.json#/$defs/Error
// fields this owner fills), mirroring services/gateway/errors.py GatewayError.
type Error struct {
	StatusCode int
	Code       string
	Message    string
	Retryable  bool
	Details    map[string]any
	Headers    map[string]string
}

func (e *Error) Error() string { return e.Message }

// ConflictReused mirrors v1.py/legacy.py: a key presented with a different
// request fingerprint is a 409 IDEMPOTENCY_KEY_REUSED (not retryable).
func ConflictReused() *Error {
	return &Error{
		StatusCode: 409,
		Code:       CodeIdempotencyKeyReused,
		Message:    "Idempotency-Key reused with a different request",
	}
}

// RateLimited mirrors errors.py rate_limited: 429 RATE_LIMITED, retryable, with
// the contract Retry-After header derived from the limiter's seconds.
func RateLimited(retryAfterSec float64) (*Error, error) {
	header, err := RetryAfterHeader(retryAfterSec)
	if err != nil {
		return nil, err
	}
	return &Error{
		StatusCode: 429,
		Code:       CodeRateLimited,
		Message:    "request rate limited; retry with backoff",
		Retryable:  true,
		Headers:    map[string]string{"Retry-After": header},
	}, nil
}

// RetryAfterHeader mirrors errors.py rate_limited's
// str(max(1, int(retry_after_sec + 0.999))): int() truncates toward zero, then
// the floor is 1 second. NaN/±Inf raise in Python (ValueError/OverflowError);
// they are reported as an error here instead of being clamped silently.
func RetryAfterHeader(retryAfterSec float64) (string, error) {
	if math.IsNaN(retryAfterSec) || math.IsInf(retryAfterSec, 0) {
		return "", fmt.Errorf("invalid retry-after seconds: %v", retryAfterSec)
	}
	v := retryAfterSec + 0.999
	if v > math.MaxInt64 || v < math.MinInt64 {
		return "", fmt.Errorf("retry-after seconds out of int64 range: %v", retryAfterSec)
	}
	seconds := int64(math.Trunc(v))
	if seconds < 1 { // max(1, ...): Python's two-argument max keeps the first on ties
		seconds = 1
	}
	return strconv.FormatInt(seconds, 10), nil
}

// WallClock is the Python default clock analogue: time.time() as float seconds.
// It is only used when a nil clock is passed; tests inject a frozen clock.
func WallClock() float64 {
	return float64(time.Now().UnixNano()) / 1e9
}

// monotonicWallClock is the services/gateway/ratelimit.py default analogue:
// time.monotonic() as float seconds since an arbitrary origin.
func monotonicWallClock() float64 {
	return float64(time.Since(monotonicOrigin)) / float64(time.Second)
}

var monotonicOrigin = time.Now()

// pyMax mirrors Python's two-argument max(a, b): b when b > a, else a. Written
// this way (instead of math.Max) so NaN keeps the first argument like CPython,
// where math.Max would propagate NaN.
func pyMax(a, b float64) float64 {
	if b > a {
		return b
	}
	return a
}

// pyMin mirrors Python's two-argument min(a, b): b when b < a, else a.
func pyMin(a, b float64) float64 {
	if b < a {
		return b
	}
	return a
}

// upperMethod mirrors method.upper() for the ASCII HTTP-verb domain (see the
// package's divergence note for non-ASCII methods).
func upperMethod(method string) string { return strings.ToUpper(method) }
