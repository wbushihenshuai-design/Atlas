package runbudget

// Cross-language alignment: every "Python-verified" value below was produced
// by running the REAL Python owner functions on CPython 3.12.10 (windows) from
// the repo root, with no source modification. Wall clocks were frozen
// IN-MEMORY only (module attribute substitution inside the probe script):
//
//   - clients.datetime was replaced by a datetime subclass whose now() returns
//     2026-01-02T03:04:05.123Z (epoch 1767323045.123) for remaining_seconds /
//     effective_deadline / BaseClient._timeout probes.
//   - execution.time was replaced by SimpleNamespace(time=lambda: 1767323045.123)
//     for RunExecution.check_deadline and ToolsExecutor._tool_call_dto probes
//     (real RunExecution/ToolsExecutor/RequestContext instances).
//   - RunService._effective_deadline is a staticmethod: called directly.
//   - epoch_to_rfc3339 sweep: 40 values incl. µs rounding boundaries and
//     seeded random epochs (random.seed(42)); the Go table rows below are the
//     literal Python outputs.
//
// Known limits (see package doc): exotic ISO forms accepted by fromisoformat
// (week/ordinal dates, lowercase 't') are not mirrored; parse-error message
// text differs; Windows CPython fromtimestamp raises OSError for epochs before
// ~1969-12-31 while Go formats them; check_deadline's run_id binding is owner
// state applied by the caller (Python stash()).

import (
	"errors"
	"testing"
	"time"
)

// frozenNow is the probe clock: 2026-01-02T03:04:05.123Z.
var frozenNow = time.Date(2026, 1, 2, 3, 4, 5, 123_000_000, time.UTC)

const frozenTS = 1767323045.123 // Python-verified: frozen.timestamp()

func asError(t *testing.T, err error) *Error {
	t.Helper()
	var re *Error
	if !errors.As(err, &re) {
		t.Fatalf("expected *runbudget.Error, got %T: %v", err, err)
	}
	return re
}

func TestEpochToRFC3339CrossLanguage(t *testing.T) {
	// Python-verified: services.run.ids.epoch_to_rfc3339 outputs, generated as
	// Go literals by the probe (40-value sweep incl. rounding boundaries).
	cases := []struct {
		value float64
		want  string
	}{
		{0.0, "1970-01-01T00:00:00.000Z"},
		{-1e-06, "1969-12-31T23:59:59.999Z"},
		{1767225600.0, "2026-01-01T00:00:00.000Z"},
		{1767225600.123, "2026-01-01T00:00:00.123Z"},
		{1767225600.123456, "2026-01-01T00:00:00.123Z"},
		{1767225600.999999, "2026-01-01T00:00:00.999Z"},
		{1767225600.0005, "2026-01-01T00:00:00.000Z"},
		{1767225600.1234565, "2026-01-01T00:00:00.123Z"},
		{1767225600.1234574, "2026-01-01T00:00:00.123Z"},
		{1767225600.9999995, "2026-01-01T00:00:01.000Z"},
		{1767225600.0000005, "2026-01-01T00:00:00.000Z"},
		{1767225600.0000014, "2026-01-01T00:00:00.000Z"},
		{1767225600.0000024, "2026-01-01T00:00:00.000Z"},
		{5e-07, "1970-01-01T00:00:00.000Z"},
		{1.5e-06, "1970-01-01T00:00:00.000Z"},
		{2.5e-06, "1970-01-01T00:00:00.000Z"},
		{0.9999995, "1970-01-01T00:00:01.000Z"},
		{1.0000005, "1970-01-01T00:00:01.000Z"},
		{2.6784005, "1970-01-01T00:00:02.678Z"},
		{1767323045.123, "2026-01-02T03:04:05.123Z"},
		{4102444800.0, "2100-01-01T00:00:00.000Z"},
		{1e-07, "1970-01-01T00:00:00.000Z"},
		{-1e-07, "1970-01-01T00:00:00.000Z"},
		{2557707193.831535, "2051-01-19T02:13:13.831Z"},
		{100043020.89066775, "1973-03-03T21:43:40.890Z"},
		{1100117273.4764771, "2004-11-10T20:07:53.476Z"},
		{892842952.595291, "1998-04-17T19:55:52.595Z"},
		{2945884856.6560497, "2063-05-08T21:20:56.656Z"},
		{2706797949.691645, "2055-10-10T16:19:09.691Z"},
		{3568718270.8193817, "2083-02-01T14:37:50.819Z"},
		{347755330.5176646, "1981-01-07T22:42:10.517Z"},
		{1687687278.7410817, "2023-06-25T10:01:18.741Z"},
		{119188877.75228137, "1973-10-11T12:01:17.752Z"},
		{874551899.2144134, "1997-09-18T03:04:59.214Z"},
		{2021421152.4134495, "2034-01-21T01:52:32.413Z"},
		{106143878.7354545, "1973-05-13T12:24:38.735Z"},
		{795350602.746594, "1995-03-16T10:43:22.746Z"},
	}
	for _, tc := range cases {
		got, err := EpochToRFC3339(tc.value)
		if err != nil || got != tc.want {
			t.Errorf("EpochToRFC3339(%v) = %q, %v; Python-verified %q", tc.value, got, err, tc.want)
		}
	}
}

func TestEpochToRFC3339OutOfRange(t *testing.T) {
	// Python raises (ValueError/OverflowError/OSError) outside datetime range;
	// Go returns an error instead of formatting year >9999 / <1.
	for _, v := range []float64{1e18, -1e18} {
		if _, err := EpochToRFC3339(v); err == nil {
			t.Errorf("EpochToRFC3339(%v) should error like Python", v)
		}
	}
}

func TestParseRFC3339CrossLanguage(t *testing.T) {
	// Python-verified: parse_rfc3339(v).timestamp() values (CPython 3.12).
	cases := []struct {
		value string
		want  float64
	}{
		{"2026-01-02T03:04:05.123456789+00:00", 1767323045.123456}, // sub-µs truncated
		{"2026-01-02T03:04:05.1234567+00:00", 1767323045.123456},
		{"2026-01-02 03:04:05.123+00:00", 1767323045.123}, // space separator
		{"2026-01-02T03:04:05.123Z", 1767323045.123},
		{"2026-01-02T03:04:05+08:00", 1767294245.0}, // offset → UTC
		{"2026-01-02T03:04:05.123456+0000", 1767323045.123456},
		{"2026-01-02T03:04:05.1+00:00", 1767323045.1},
		{"2026-01-02T03:04:05.123456789012+00:00", 1767323045.123456},
		{"2026-01-02T03:04:05,123Z", 1767323045.123}, // comma decimal mark
		{"2026-01-02T03:04:05+08", 1767294245.0},     // ±HH offset
		{"20260102T030405Z", 1767323045.0},           // basic format
		{"2026-01-02T03:04:05.123456789012345Z", 1767323045.123456},
		{"2026-01-02T03:04:05Z", 1767323045.0},
		{"2026-01-02T03:04Z", 1767323040.0},         // omitted seconds → :00
		{"2026-01-02X03:04:05+00:00", 1767323045.0}, // any single-char separator
	}
	for _, tc := range cases {
		got, err := ParseRFC3339(tc.value)
		if err != nil {
			t.Errorf("ParseRFC3339(%q) error: %v", tc.value, err)
			continue
		}
		if ts := epochSeconds(got); ts != tc.want {
			t.Errorf("ParseRFC3339(%q).timestamp = %v; Python-verified %v", tc.value, ts, tc.want)
		}
		if got.Location() != time.UTC {
			t.Errorf("ParseRFC3339(%q) must normalize to UTC", tc.value)
		}
	}
	// Python-verified: these raise ValueError (naive / invalid).
	for _, bad := range []string{"2026-01-02T03:04:05", "2026-01-02", "not-a-date", ""} {
		if _, err := ParseRFC3339(bad); err == nil {
			t.Errorf("ParseRFC3339(%q) should fail like Python", bad)
		}
	}
}

func TestParseDeadlineAndIsRFC3339(t *testing.T) {
	// Python-verified: parse_deadline returns None for empty/invalid.
	if _, ok := ParseDeadline(""); ok {
		t.Error("ParseDeadline(\"\") must be not-ok (Python None)")
	}
	if _, ok := ParseDeadline("bogus"); ok {
		t.Error("ParseDeadline(\"bogus\") must be not-ok (Python None)")
	}
	if _, ok := ParseDeadline("2026-01-02T03:04:05.123Z"); !ok {
		t.Error("valid deadline must parse")
	}
	if !IsRFC3339("2026-01-02T03:04:05.123Z") {
		t.Error("IsRFC3339(valid) must be true")
	}
	for _, bad := range []string{"", "bogus", "2026-01-02T03:04:05"} {
		if IsRFC3339(bad) {
			t.Errorf("IsRFC3339(%q) must be false", bad)
		}
	}
}

func TestToRFC3339RoundTrip(t *testing.T) {
	// Python-verified format: isoformat(timespec="milliseconds") + "Z".
	parsed, err := ParseRFC3339("2026-01-02T03:04:05.123Z")
	if err != nil {
		t.Fatal(err)
	}
	got, err := ToRFC3339(parsed)
	if err != nil || got != "2026-01-02T03:04:05.123Z" {
		t.Fatalf("ToRFC3339 = %q, %v; want 2026-01-02T03:04:05.123Z", got, err)
	}
}

func TestEffectiveDeadlineCrossLanguage(t *testing.T) {
	// Python-verified: RunService._effective_deadline(spec, created_ts, caller=…)
	// with created_ts = 1767323045.123 (frozen probe clock).
	cases := []struct {
		name         string
		deadlineAt   string
		maxElapsedMs int64
		caller       string
		want         string
	}{
		{"created cap", "2026-01-02T04:00:00.000Z", 60000, "", "2026-01-02T03:05:05.123Z"},
		{"caller shrinks", "2026-01-02T04:00:00.000Z", 60000, "2026-01-02T03:04:35.123Z", "2026-01-02T03:04:35.123Z"},
		{"bad caller ignored", "2026-01-02T04:00:00.000Z", 60000, "bogus", "2026-01-02T03:05:05.123Z"},
		{"empty caller ignored", "2026-01-02T04:00:00.000Z", 60000, "", "2026-01-02T03:05:05.123Z"},
		{"budget deadline wins", "2026-01-02T03:04:20.000Z", 60000, "", "2026-01-02T03:04:20.000Z"},
		{"ms truncation", "2026-01-02T03:04:05.123456Z", 1, "", "2026-01-02T03:04:05.123Z"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, err := EffectiveDeadline(tc.deadlineAt, tc.maxElapsedMs, frozenTS, tc.caller)
			if err != nil || got != tc.want {
				t.Fatalf("EffectiveDeadline = %q, %v; Python-verified %q", got, err, tc.want)
			}
		})
	}
	// Malformed budget deadline propagates (Python ValueError, uncaught).
	if _, err := EffectiveDeadline("bogus", 60000, frozenTS, ""); err == nil {
		t.Fatal("malformed budget deadline must error")
	}
}

func TestClientEffectiveDeadlineCrossLanguage(t *testing.T) {
	// Python-verified: clients.effective_deadline(caller, timeout_ms) with
	// datetime.now frozen to 2026-01-02T03:04:05.123Z.
	cases := []struct {
		caller    string
		timeoutMs int64
		want      string
	}{
		{"2027-01-01T00:00:00.000Z", 30000, "2026-01-02T03:04:35.123Z"},
		{"2026-01-02T03:04:06.123Z", 30000, "2026-01-02T03:04:06.123Z"},
		{"bogus", 30000, "2026-01-02T03:04:35.123Z"},
		{"", 1500, "2026-01-02T03:04:06.623Z"},
		{"2026-01-02T11:04:05.200+08:00", 30000, "2026-01-02T03:04:05.200Z"},
	}
	for _, tc := range cases {
		got, err := ClientEffectiveDeadline(tc.caller, tc.timeoutMs, frozenTS)
		if err != nil || got != tc.want {
			t.Errorf("ClientEffectiveDeadline(%q, %d) = %q, %v; Python-verified %q",
				tc.caller, tc.timeoutMs, got, err, tc.want)
		}
	}
}

func TestRemainingSecondsCrossLanguage(t *testing.T) {
	// Python-verified: clients.remaining_seconds with frozen now.
	cases := []struct {
		deadline string
		floor    float64
		want     float64
		wantOK   bool
	}{
		{"2026-01-02T03:04:06.123Z", DefaultFloor, 1.0, true},
		{"2026-01-02T03:04:04.000Z", DefaultFloor, 0.05, true}, // past → floor
		{"2026-01-02T03:04:05.123Z", DefaultFloor, 0.05, true}, // exact → floor
		{"2026-01-02T03:04:05.124Z", DefaultFloor, 0.05, true}, // 0.001 < floor
		{"bogus", DefaultFloor, 0, false},
		{"", DefaultFloor, 0, false},
		{"2026-01-02T03:04:04.000Z", 2.5, 2.5, true}, // custom floor
	}
	for _, tc := range cases {
		got, ok := RemainingSeconds(tc.deadline, frozenNow, tc.floor)
		if ok != tc.wantOK || (ok && got != tc.want) {
			t.Errorf("RemainingSeconds(%q, floor=%v) = %v, %v; Python-verified %v, %v",
				tc.deadline, tc.floor, got, ok, tc.want, tc.wantOK)
		}
	}
}

func TestClientTimeoutCrossLanguage(t *testing.T) {
	// Python-verified: BaseClient(timeout_ms=30000)._timeout(deadline) with
	// frozen now; httpx read/write/pool all equal the total (probe output).
	cases := []struct {
		deadline    string
		wantTotal   float64
		wantConnect float64
	}{
		{"2026-01-02T03:04:06.123Z", 1.0, 1.0},
		{"2026-01-02T03:04:04.000Z", 0.05, 0.05},
		{"", 30.0, 5.0},
		{"bogus", 30.0, 5.0},
		{"2026-01-02T03:05:05.123Z", 30.0, 5.0},
	}
	for _, tc := range cases {
		total, connect := ClientTimeout(30000, tc.deadline, frozenNow)
		if total != tc.wantTotal || connect != tc.wantConnect {
			t.Errorf("ClientTimeout(%q) = %v/%v; Python-verified %v/%v",
				tc.deadline, total, connect, tc.wantTotal, tc.wantConnect)
		}
	}
}

func TestToolTimeoutMsCrossLanguage(t *testing.T) {
	// Python-verified: real ToolsExecutor._tool_call_dto(...)["timeout_ms"]
	// with config.upstream_timeout_ms=30000 and frozen now.
	cases := []struct {
		deadline string
		want     int64
	}{
		{"2026-01-02T03:04:06.123Z", 1000},
		{"2026-01-02T03:04:05.124Z", 50},
		{"2026-01-02T03:04:04.000Z", 50},
		{"2026-01-02T03:05:05.123Z", 30000},
		{"bogus", 1},
		{"2026-01-02T03:04:05.173Z", 50}, // exactly the 0.05 floor
	}
	for _, tc := range cases {
		if got := ToolTimeoutMs(tc.deadline, frozenNow, 30000); got != tc.want {
			t.Errorf("ToolTimeoutMs(%q) = %d; Python-verified %d", tc.deadline, got, tc.want)
		}
	}
}

func TestCheckDeadlineCrossLanguage(t *testing.T) {
	// Python-verified: real RunExecution.check_deadline with time.time frozen
	// to 1767323045.123. Exact-equality instant MUST fail (>= comparison).
	if err := CheckDeadline("2026-01-02T03:04:06.123Z", frozenTS); err != nil {
		t.Fatalf("future deadline must pass: %v", err)
	}
	for _, dl := range []string{"2026-01-02T03:04:05.123Z", "2026-01-02T03:04:05.122Z"} {
		err := CheckDeadline(dl, frozenTS)
		re := asError(t, err)
		if re.StatusCode != 422 || re.Code != "BUDGET_EXCEEDED" || re.Message != "run deadline exceeded" || re.Retryable {
			t.Fatalf("CheckDeadline(%q) = %+v; Python-verified 422 BUDGET_EXCEEDED 'run deadline exceeded'", dl, re)
		}
		if re.Details["deadline_at"] != dl {
			t.Fatalf("details.deadline_at = %v; want %s", re.Details["deadline_at"], dl)
		}
	}
}

func TestCheckChildDeadlineCrossLanguage(t *testing.T) {
	// Python-verified: parse_rfc3339(child) > parse_rfc3339(parent) outcomes
	// (service.py _create_run_inner comparison), µs boundary.
	parent := "2026-01-02T03:05:05.123Z"
	err := CheckChildDeadline("2026-01-02T03:05:05.124Z", parent)
	re := asError(t, err)
	if re.StatusCode != 422 || re.Code != "BUDGET_EXCEEDED" || re.Message != "child deadline exceeds the parent's remaining time" {
		t.Fatalf("child > parent = %+v; Python-verified 422 BUDGET_EXCEEDED", re)
	}
	for _, child := range []string{"2026-01-02T03:05:05.123Z", "2026-01-02T03:05:05.122Z"} {
		if err := CheckChildDeadline(child, parent); err != nil {
			t.Fatalf("child %s <= parent must pass: %v", child, err)
		}
	}
}

func TestCheckRecoverDeadline(t *testing.T) {
	// Comparison mirrors the Python-verified check_deadline >= semantics; the
	// error shape was verified via services.run.errors.conflict(...) probe:
	// 409 CONFLICT, retryable False, details reason/deadline_at.
	dl := "2026-01-02T03:04:05.123Z"
	if err := CheckRecoverDeadline(dl, frozenTS-0.001); err != nil {
		t.Fatalf("before deadline must pass: %v", err)
	}
	err := CheckRecoverDeadline(dl, frozenTS)
	re := asError(t, err)
	if re.StatusCode != 409 || re.Code != "CONFLICT" ||
		re.Message != "original deadline has passed; create a new RunSpec referencing this result" || re.Retryable {
		t.Fatalf("recover conflict = %+v; Python-verified 409 CONFLICT", re)
	}
	if re.Details["reason"] != "deadline_expired" || re.Details["deadline_at"] != dl {
		t.Fatalf("recover details = %v", re.Details)
	}
}
