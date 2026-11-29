// Package runbudget is the Go port of the pure deadline/budget logic in
// services/run/ids.py (parse_rfc3339/to_rfc3339/epoch_to_rfc3339/is_rfc3339),
// services/run/service.py (_effective_deadline, the child-deadline and recover
// deadline checks), services/run/clients.py (parse_deadline/effective_deadline/
// remaining_seconds/BaseClient._timeout) and services/run/execution.py
// (RunExecution.check_deadline, ToolsExecutor._tool_call_dto timeout_ms).
//
// Wall-clock reads are injected (nowTS float64 epoch seconds, or now time.Time
// at microsecond precision) so the computations stay pure and testable; the
// Python owners read time.time()/datetime.now(timezone.utc) at the call site.
//
// Precision contract mirrored from CPython: datetimes carry MICROSECOND
// precision (sub-µs fractions are truncated on parse), timestamp()/
// total_seconds() are integer-µs / 1e6 as one float division, and
// datetime.fromtimestamp rounds the epoch to µs half-to-even before
// isoformat(timespec="milliseconds") TRUNCATES µs to ms. EpochToRFC3339
// reproduces this with strconv.FormatFloat(v,'f',6,64) (correctly rounded,
// ties-to-even) — verified against CPython 3.12 on a 40-value sweep.
//
// Known divergences (documented, not silently "fixed"):
//   - Python fromisoformat also accepts exotic ISO 8601 forms (week dates,
//     ordinal dates, lowercase 't', basic format with space separator); this
//     port covers the verified common subset (see rfc3339Layouts).
//   - Parse failure message text differs (plain ValueError in Python, not a
//     structured contract code); ParseDeadline/IsRFC3339 only expose ok/not-ok.
//   - Windows CPython datetime.fromtimestamp raises OSError for epochs before
//     ~1969-12-31 (platform gmtime limit); Go formats them fine.
//   - check_deadline's stash()/run_id binding is owner state: CheckDeadline
//     returns the error and the caller binds RunID, mirroring stash().
package runbudget

import (
	"fmt"
	"math"
	"strconv"
	"strings"
	"time"
)

// DefaultFloor mirrors clients.py remaining_seconds(floor=0.05).
const DefaultFloor = 0.05

// Error mirrors services/run/errors.py RunError (contract Error envelope).
type Error struct {
	StatusCode int
	Code       string
	Message    string
	Retryable  bool
	Details    map[string]any
	RunID      string
}

func (e *Error) Error() string { return e.Message }

func newError(status int, code, message string, details map[string]any) *Error {
	if message == "" {
		message = "request failed"
	}
	if len(message) > 1024 { // contract messages here are ASCII: bytes == chars
		message = message[:1024]
	}
	return &Error{StatusCode: status, Code: code, Message: message, Details: details}
}

// rfc3339Layouts covers the fromisoformat subset verified against CPython:
// extended/basic date-time, optional fraction (pre-truncated to 6 digits),
// offsets ±HH:MM / ±HHMM / ±HH, and omitted seconds. Naive inputs match no
// layout and are rejected, like the Python tz-mandatory ValueError.
var rfc3339Layouts = []string{
	"2006-01-02T15:04:05.999999-07:00",
	"2006-01-02T15:04:05-07:00",
	"2006-01-02T15:04:05.999999-0700",
	"2006-01-02T15:04:05-0700",
	"2006-01-02T15:04:05.999999-07",
	"2006-01-02T15:04:05-07",
	"2006-01-02T15:04-07:00",
	"2006-01-02T15:04-0700",
	"2006-01-02T15:04-07",
	"20060102T150405.999999-07:00",
	"20060102T150405-07:00",
	"20060102T150405.999999-0700",
	"20060102T150405-0700",
	"20060102T150405.999999-07",
	"20060102T150405-07",
}

// ParseRFC3339 mirrors ids.py parse_rfc3339: replace every "Z" with "+00:00",
// require an explicit timezone, normalize to UTC, truncate sub-µs fractions.
// Like fromisoformat, any single character may separate date and time in the
// extended form, and ',' is accepted as the decimal mark.
func ParseRFC3339(value string) (time.Time, error) {
	s := strings.ReplaceAll(value, "Z", "+00:00")
	if len(s) >= 11 && s[4] == '-' && s[7] == '-' {
		s = s[:10] + "T" + s[11:]
	}
	if i := strings.IndexAny(s, ".,"); i >= 0 {
		j := i + 1
		for j < len(s) && s[j] >= '0' && s[j] <= '9' {
			j++
		}
		if j-(i+1) > 6 { // datetime keeps at most microseconds
			s = s[:i+7] + s[j:]
		}
		if s[i] == ',' {
			s = s[:i] + "." + s[i+1:]
		}
	}
	for _, layout := range rfc3339Layouts {
		if t, err := time.Parse(layout, s); err == nil {
			return t.UTC(), nil
		}
	}
	return time.Time{}, fmt.Errorf("invalid RFC 3339 date-time: %q", value)
}

// ParseDeadline mirrors clients.py parse_deadline: absent/empty/invalid → not ok.
func ParseDeadline(value string) (time.Time, bool) {
	if value == "" {
		return time.Time{}, false
	}
	t, err := ParseRFC3339(value)
	if err != nil {
		return time.Time{}, false
	}
	return t, true
}

// IsRFC3339 mirrors ids.py is_rfc3339.
func IsRFC3339(value string) bool {
	_, ok := ParseDeadline(value)
	return ok
}

// epochSeconds mirrors aware datetime.timestamp(): integer microseconds since
// the epoch divided by 1e6 as ONE float division (timedelta.total_seconds()).
func epochSeconds(t time.Time) float64 {
	us := t.Unix()*1_000_000 + int64(t.Nanosecond()/1000)
	return float64(us) / 1e6
}

func epochMicros(t time.Time) int64 {
	return t.Unix()*1_000_000 + int64(t.Nanosecond()/1000)
}

// ToRFC3339 mirrors ids.py to_rfc3339: UTC, millisecond precision (truncated),
// explicit "Z". Go time.Time always carries a location, so Python's
// naive-datetime ValueError has no analogue; out-of-range years error instead.
func ToRFC3339(t time.Time) (string, error) {
	u := t.UTC()
	if u.Year() < 1 || u.Year() > 9999 {
		return "", fmt.Errorf("datetime out of range: year %d", u.Year())
	}
	return u.Format("2006-01-02T15:04:05.000") + "Z", nil
}

// EpochToRFC3339 mirrors ids.py epoch_to_rfc3339: round the epoch float to
// microseconds (correctly rounded, ties-to-even — CPython fromtimestamp),
// then truncate to milliseconds for the wire format.
func EpochToRFC3339(value float64) (string, error) {
	if math.IsNaN(value) || math.IsInf(value, 0) {
		return "", fmt.Errorf("invalid epoch timestamp: %v", value)
	}
	s := strconv.FormatFloat(value, 'f', 6, 64)
	neg := strings.HasPrefix(s, "-")
	if neg {
		s = s[1:]
	}
	intPart, fracPart, ok := strings.Cut(s, ".")
	if !ok {
		return "", fmt.Errorf("invalid epoch timestamp: %v", value)
	}
	sec, err := strconv.ParseInt(intPart, 10, 64)
	if err != nil {
		return "", fmt.Errorf("epoch out of datetime range: %v", value)
	}
	us, err := strconv.ParseInt(fracPart, 10, 64)
	if err != nil {
		return "", fmt.Errorf("invalid epoch timestamp: %v", value)
	}
	if sec > 1_000_000_000_000 || sec < -1_000_000_000_000 {
		return "", fmt.Errorf("epoch out of datetime range: %v", value)
	}
	totalUS := sec*1_000_000 + us
	if neg {
		totalUS = -totalUS
	}
	whole := totalUS / 1_000_000
	rem := totalUS % 1_000_000
	if rem < 0 {
		whole--
		rem += 1_000_000
	}
	const minEpochSec = -62135596800 // 0001-01-01T00:00:00Z
	const maxEpochSec = 253402300799 // 9999-12-31T23:59:59Z
	if whole < minEpochSec || whole > maxEpochSec {
		return "", fmt.Errorf("epoch out of datetime range: %v", value)
	}
	t := time.Unix(whole, 0).UTC()
	return fmt.Sprintf("%s.%03dZ", t.Format("2006-01-02T15:04:05"), rem/1000), nil
}

// EffectiveDeadline mirrors service.py RunService._effective_deadline:
// min(budget deadline, created_ts + max_elapsed_ms/1000), further shrunk by a
// VALID caller deadline (invalid/empty caller is ignored). A malformed budget
// deadline propagates as an error, like the Python ValueError.
func EffectiveDeadline(deadlineAt string, maxElapsedMs int64, createdTS float64, caller string) (string, error) {
	t, err := ParseRFC3339(deadlineAt)
	if err != nil {
		return "", err
	}
	deadline := epochSeconds(t)
	deadline = math.Min(deadline, createdTS+float64(maxElapsedMs)/1000.0)
	if caller != "" {
		if ct, ok := ParseDeadline(caller); ok {
			deadline = math.Min(deadline, epochSeconds(ct))
		}
	}
	return EpochToRFC3339(deadline)
}

// ClientEffectiveDeadline mirrors clients.py effective_deadline:
// min(now + timeout_ms/1000, caller deadline when parseable). nowTS is the
// injected datetime.now(timezone.utc).timestamp().
func ClientEffectiveDeadline(callerDeadline string, timeoutMs int64, nowTS float64) (string, error) {
	configured := nowTS + float64(timeoutMs)/1000.0
	if caller, ok := ParseDeadline(callerDeadline); ok {
		configured = math.Min(configured, epochSeconds(caller))
	}
	return EpochToRFC3339(configured)
}

// RemainingSeconds mirrors clients.py remaining_seconds:
// max(floor, deadline - now) in seconds; absent/invalid deadline → not ok
// (Python None). now is truncated to microsecond precision like datetime.now.
func RemainingSeconds(deadlineAt string, now time.Time, floor float64) (float64, bool) {
	d, ok := ParseDeadline(deadlineAt)
	if !ok {
		return 0, false
	}
	seconds := float64(epochMicros(d)-epochMicros(now)) / 1e6
	return math.Max(floor, seconds), true
}

// ClientTimeout mirrors clients.py BaseClient._timeout:
// total = min(timeout_ms/1000, remaining_seconds(deadline)) and
// connect = min(5.0, total); httpx read/write/pool all equal total.
func ClientTimeout(timeoutMs int64, deadlineAt string, now time.Time) (total, connect float64) {
	base := float64(timeoutMs) / 1000.0
	if remaining, ok := RemainingSeconds(deadlineAt, now, DefaultFloor); ok {
		base = math.Min(base, remaining)
	}
	return base, math.Min(5.0, base)
}

// ToolTimeoutMs mirrors execution.py ToolsExecutor._tool_call_dto:
// max(1, min(int(remaining_seconds(deadline) or 0.0 * 1000), upstream_timeout_ms)).
// int() truncates toward zero; remaining is always >= DefaultFloor > 0 when ok.
func ToolTimeoutMs(deadlineAt string, now time.Time, upstreamTimeoutMs int64) int64 {
	remaining, ok := RemainingSeconds(deadlineAt, now, DefaultFloor)
	if !ok {
		remaining = 0.0
	}
	ms := int64(remaining * 1000)
	if ms > upstreamTimeoutMs {
		ms = upstreamTimeoutMs
	}
	if ms < 1 {
		ms = 1
	}
	return ms
}

// CheckDeadline mirrors execution.py RunExecution.check_deadline:
// time.time() >= deadline → 422 BUDGET_EXCEEDED "run deadline exceeded" with
// details.deadline_at. The caller binds RunID (Python stash() does).
// A malformed deadline string errors like the uncaught Python ValueError.
func CheckDeadline(deadlineAt string, nowTS float64) error {
	t, err := ParseRFC3339(deadlineAt)
	if err != nil {
		return err
	}
	if nowTS >= epochSeconds(t) {
		return newError(422, "BUDGET_EXCEEDED", "run deadline exceeded",
			map[string]any{"deadline_at": deadlineAt})
	}
	return nil
}

// CheckChildDeadline mirrors service.py _create_run_inner: a child deadline
// strictly after the parent's effective deadline → 422 BUDGET_EXCEEDED.
// Comparison uses exact integer microseconds (Python compares datetimes).
func CheckChildDeadline(childDeadlineAt, parentEffectiveDeadline string) error {
	child, err := ParseRFC3339(childDeadlineAt)
	if err != nil {
		return err
	}
	parent, err := ParseRFC3339(parentEffectiveDeadline)
	if err != nil {
		return err
	}
	if epochMicros(child) > epochMicros(parent) {
		return newError(422, "BUDGET_EXCEEDED", "child deadline exceeds the parent's remaining time", nil)
	}
	return nil
}

// CheckRecoverDeadline mirrors service.py recover: now >= effective deadline →
// 409 CONFLICT with details.reason "deadline_expired".
func CheckRecoverDeadline(effectiveDeadline string, nowTS float64) error {
	t, err := ParseRFC3339(effectiveDeadline)
	if err != nil {
		return err
	}
	if nowTS >= epochSeconds(t) {
		return newError(409, "CONFLICT",
			"original deadline has passed; create a new RunSpec referencing this result",
			map[string]any{"reason": "deadline_expired", "deadline_at": effectiveDeadline})
	}
	return nil
}
