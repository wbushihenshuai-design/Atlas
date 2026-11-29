package schedulerlogic

// Cross-language alignment: every "Python-verified" value below was produced by
// running the REAL services/scheduler/models.py functions on CPython 3.12.10
// (win32, zoneinfo backed by the tzdata package) from the repo root via
// internal/schedulerlogic/testdata/probe_schedulerlogic.py (output captured in
// probe_schedulerlogic.out.jsonl), with no source modification. The Go port
// embeds time/tzdata so the same IANA rules resolve on Windows.
//
// DST is mirrored, not fixed (scheduler README §5.1): spring-forward gap times
// are skipped; fall-back overlap hours match two UTC minutes. Both are pinned
// (America/New_York, Australia/Lord_Howe). Documented divergences (see package
// doc): Unicode-digit int() forms, path-like ZoneInfo keys, Windows fromtimestamp
// OSError beyond ~year 3000, and exotic ISO/whitespace forms.

import (
	"errors"
	"math"
	"reflect"
	"testing"
	"time"
)

func rangeSlice(lo, hi int) []int {
	out := make([]int, 0, hi-lo+1)
	for v := lo; v <= hi; v++ {
		out = append(out, v)
	}
	return out
}

var (
	fullMinute = rangeSlice(0, 59)
	fullHour   = rangeSlice(0, 23)
	fullDOM    = rangeSlice(1, 31)
	fullMonth  = rangeSlice(1, 12)
	fullDOW    = rangeSlice(0, 6)
)

func asSchedulerError(t *testing.T, err error) *Error {
	t.Helper()
	var se *Error
	if !errors.As(err, &se) {
		t.Fatalf("expected *schedulerlogic.Error, got %T: %v", err, err)
	}
	return se
}

func TestParseCronFieldsCrossLanguage(t *testing.T) {
	// Python-verified probe fields[*]: nil below means the full wildcard set.
	cases := []struct {
		expr                          string
		minute, hour, dom, month, dow []int
	}{
		{"* * * * *", nil, nil, nil, nil, nil},
		{"*/15 * * * *", []int{0, 15, 30, 45}, nil, nil, nil, nil},
		{"0 9-17 * * 1-5", []int{0}, rangeSlice(9, 17), nil, nil, rangeSlice(1, 5)},
		{"30 2 * * *", []int{30}, []int{2}, nil, nil, nil},
		{"0 0 1 1 *", []int{0}, []int{0}, []int{1}, []int{1}, nil},
		{"5,10,15 0 * * *", []int{5, 10, 15}, []int{0}, nil, nil, nil},
		{"0 0 29 2 *", []int{0}, []int{0}, []int{29}, []int{2}, nil},
		{"*/10 9-17/2 * * 0,6", []int{0, 10, 20, 30, 40, 50}, []int{9, 11, 13, 15, 17}, nil, nil, []int{0, 6}},
		{"0 0 * * 7", []int{0}, []int{0}, nil, nil, []int{0}},
		{"0 0 * * 0-7", []int{0}, []int{0}, nil, nil, nil},
		{"1-31/2 * * * *", []int{1, 3, 5, 7, 9, 11, 13, 15, 17, 19, 21, 23, 25, 27, 29, 31}, nil, nil, nil, nil},
		{"0 0 31 2 *", []int{0}, []int{0}, []int{31}, []int{2}, nil},
		{"  *   *  * * *  ", nil, nil, nil, nil, nil},
		{"0 12 * * 1-5", []int{0}, []int{12}, nil, nil, rangeSlice(1, 5)},
		{"59 23 31 12 *", []int{59}, []int{23}, []int{31}, []int{12}, nil},
		{"1-10/2 * * * *", []int{1, 3, 5, 7, 9}, nil, nil, nil, nil},
	}
	or := func(want, full []int) []int {
		if want == nil {
			return full
		}
		return want
	}
	for _, tc := range cases {
		f, err := ParseCronFields(tc.expr)
		if err != nil {
			t.Errorf("ParseCronFields(%q) err = %v; Python-verified ok", tc.expr, err)
			continue
		}
		checks := []struct {
			name string
			got  map[int]bool
			want []int
		}{
			{"minute", f.Minute, or(tc.minute, fullMinute)},
			{"hour", f.Hour, or(tc.hour, fullHour)},
			{"dom", f.DOM, or(tc.dom, fullDOM)},
			{"month", f.Month, or(tc.month, fullMonth)},
			{"dow", f.DOW, or(tc.dow, fullDOW)},
		}
		for _, c := range checks {
			if got := SortedValues(c.got); !reflect.DeepEqual(got, c.want) {
				t.Errorf("ParseCronFields(%q).%s = %v; Python-verified %v", tc.expr, c.name, got, c.want)
			}
		}
	}
}

func TestParseCronFieldsErrorsCrossLanguage(t *testing.T) {
	// Python-verified probe fields_err[*]: exact ValueError text.
	cases := []struct{ expr, want string }{
		{"* * * *", "cron requires five fields: minute hour day-of-month month day-of-week"},
		{"* * * * * *", "cron requires five fields: minute hour day-of-month month day-of-week"},
		{"", "cron requires five fields: minute hour day-of-month month day-of-week"},
		{"60 * * * *", "cron value outside 0..59: 60"},
		{"* 24 * * *", "cron value outside 0..23: 24"},
		{"* * 0 * *", "cron value outside 1..31: 0"},
		{"* * 32 * *", "cron value outside 1..31: 32"},
		{"* * * 0 *", "cron value outside 1..12: 0"},
		{"* * * 13 *", "cron value outside 1..12: 13"},
		{"* * * * 8", "cron value outside 0..7: 8"},
		{"*/0 * * * *", "cron step must be positive"},
		{"*/-1 * * * *", "cron step must be positive"},
		{"*/abc * * * *", "invalid cron step: */abc"},
		{"5/ * * * *", "invalid cron step: 5/"},
		{"5/2/3 * * * *", "invalid cron step: 5/2/3"},
		{"10-5 * * * *", "cron value outside 0..59: 10-5"},
		{"abc * * * *", "invalid literal for int() with base 10: 'abc'"},
		{"1.5 * * * *", "invalid literal for int() with base 10: '1.5'"},
		{"0x10 * * * *", "invalid literal for int() with base 10: '0x10'"},
		{"-5 * * * *", "invalid literal for int() with base 10: ''"},
		{"5- * * * *", "invalid literal for int() with base 10: ''"},
		{"1,,2 * * * *", "invalid literal for int() with base 10: ''"},
		{"* * * * 7-0", "cron value outside 0..7: 7-0"},
		{"5-10/0 * * * *", "cron step must be positive"},
		{"999999999999999999999999 * * * *", "cron value outside 0..59: 999999999999999999999999"},
		{"5-999999999999999999999999 * * * *", "cron value outside 0..59: 5-999999999999999999999999"},
	}
	for _, tc := range cases {
		_, err := ParseCronFields(tc.expr)
		if err == nil || err.Error() != tc.want {
			t.Errorf("ParseCronFields(%q) err = %v; Python-verified %q", tc.expr, err, tc.want)
		}
	}
}

func TestPyIntCrossLanguage(t *testing.T) {
	// Python-verified probe int[*] (ASCII subset the port mirrors).
	ok := []struct {
		in   string
		want int
	}{{"5", 5}, {" 5 ", 5}, {"+5", 5}, {"-5", -5}, {"1_0", 10}, {"1_0_0", 100}}
	for _, tc := range ok {
		got, err := pyInt(tc.in)
		if err != nil || got != tc.want {
			t.Errorf("pyInt(%q) = %d,%v; Python-verified %d", tc.in, got, err, tc.want)
		}
	}
	bad := []string{"5_", "_5", "1__0", "", "1.5", "0x10", "abc"}
	for _, in := range bad {
		if _, err := pyInt(in); err == nil {
			t.Errorf("pyInt(%q) should error like Python int()", in)
		}
	}
	// Documented divergence: Python int() accepts Unicode decimal digits; Go rejects.
	for _, in := range []string{"٥", "０１２"} {
		if _, err := pyInt(in); err == nil {
			t.Errorf("pyInt(%q) unexpectedly accepted; port documents Unicode-digit divergence", in)
		}
	}
}

func cronSpec(expr, tz string) Spec {
	return Spec{Name: "n", Handler: "h", Kind: "cron", TimezoneName: tz, Cron: expr, TimeoutSeconds: 30}
}

func TestNextCronAfterCrossLanguage(t *testing.T) {
	const base = 1767225600.0 // Python-verified base_epoch (2026-01-01T00:00:00Z)
	cases := []struct {
		expr, tz string
		after    float64
		want     float64
	}{
		{"0 0 * * *", "UTC", base, 1767312000.0},
		{"*/15 * * * *", "UTC", base, 1767226500.0},
		{"30 2 * * *", "UTC", base, 1767234600.0},
		{"0 9-17 * * 1-5", "UTC", base, 1767258000.0},
		{"0 0 1 1 *", "UTC", base, 1798761600.0},
		{"59 23 31 12 *", "UTC", base, 1798761540.0},
		{"0 0 * * *", "UTC", base + 0.5, 1767312000.0},
		{"0 0 * * *", "UTC", 1767225599.0, 1767225600.0},
		{"0 0 * * *", "UTC", -0.5, 0.0},
		{"* * * * *", "UTC", base, 1767225660.0},
		// dom/dow OR-AND semantics (2026-01-01 is Thursday, cron dow=4).
		{"0 0 * * 4", "UTC", base, 1767830400.0},
		{"0 0 1 * *", "UTC", base, 1769904000.0},
		{"0 0 1 * 4", "UTC", base, 1767830400.0},
		{"0 0 2 * 4", "UTC", base, 1767312000.0},
		{"0 0 * * 0", "UTC", base, 1767484800.0},
		{"0 0 13 * 5", "UTC", base, 1767312000.0},
		// explicit non-DST zones.
		{"30 2 * * *", "Asia/Kolkata", base, 1767301200.0},
		{"30 2 * * *", "Asia/Kathmandu", base, 1767300300.0},
		{"0 0 * * *", "Etc/GMT+5", base, 1767243600.0},
		// DST America/New_York: spring forward Mar 8 2026 (02:00→03:00).
		{"30 2 * * *", "America/New_York", 1772946000.0, 1773037800.0}, // 02:30 gap skipped → Mar 9
		{"0 3 * * *", "America/New_York", 1772946000.0, 1772953200.0},  // 03:00 exists right after jump
		// DST fall back Nov 1 2026 (02:00 EDT→01:00 EST): 01:30 occurs twice.
		{"30 1 * * *", "America/New_York", 1793505600.0, 1793511000.0}, // first 01:30 EDT
		{"30 1 * * *", "America/New_York", 1793511000.0, 1793514600.0}, // second 01:30 EST (+3600)
		// Australia/Lord_Howe 30-min DST shift (Oct 4 2026 02:00→02:30).
		{"15 2 * * *", "Australia/Lord_Howe", 1791032400.0, 1791126900.0},
	}
	for _, tc := range cases {
		got, err := NextCronAfter(cronSpec(tc.expr, tc.tz), tc.after)
		if err != nil || got != tc.want {
			t.Errorf("NextCronAfter(%q,%s,%v) = %v,%v; Python-verified %v", tc.expr, tc.tz, tc.after, got, err, tc.want)
		}
	}
	// CRON_NO_OCCURRENCE: Feb 30 never exists.
	_, err := NextCronAfter(cronSpec("0 0 30 2 *", "UTC"), base)
	se := asSchedulerError(t, err)
	if se.Code != "CRON_NO_OCCURRENCE" || se.Message != "cron has no occurrence in the next eight years" {
		t.Errorf("no-occurrence error = %+v; Python-verified CRON_NO_OCCURRENCE", se)
	}
}

func TestDSTFallBackDuePlanCrossLanguage(t *testing.T) {
	// Python-verified probe dst_fall_due_plan: the repeated 01:30 hour yields TWO
	// due occurrences (count=2), latest = second 01:30 EST, future = next day.
	sp := cronSpec("30 1 * * *", "America/New_York")
	got, err := DuePlan(sp, 1793511000.0, 1793514600.0+60)
	if err != nil {
		t.Fatalf("DuePlan DST: %v", err)
	}
	want := DuePlanResult{Count: 2, Latest: 1793514600.0, HasLatest: true, FirstFuture: 1793601000.0}
	if got != want {
		t.Errorf("DuePlan DST fall-back = %+v; Python-verified %+v", got, want)
	}
}

func TestInitialNextCrossLanguage(t *testing.T) {
	const base = 1767225600.0
	cases := []struct {
		name string
		spec Spec
		now  float64
		want float64
	}{
		{"once", Spec{Kind: "once", OnceAt: "2026-01-02T03:04:05Z"}, base, 1767323045.0},
		{"interval", Spec{Kind: "interval", IntervalSeconds: 3600}, base, 1767229200.0},
		{"interval_start", Spec{Kind: "interval", IntervalSeconds: 60, StartAt: "2026-01-01T00:00:00Z"}, base + 100, 1767225660.0},
		{"cron", cronSpec("0 0 * * *", "UTC"), base, 1767312000.0},
		{"cron_start", Spec{Kind: "cron", TimezoneName: "UTC", Cron: "0 0 * * *", StartAt: "2026-01-01T12:00:00Z"}, base, 1767312000.0},
	}
	for _, tc := range cases {
		got, err := InitialNext(tc.spec, tc.now)
		if err != nil || got != tc.want {
			t.Errorf("InitialNext(%s) = %v,%v; Python-verified %v", tc.name, got, err, tc.want)
		}
	}
}

func TestDuePlanCrossLanguage(t *testing.T) {
	const base = 1767225600.0
	once := Spec{Kind: "once", OnceAt: "2026-01-01T00:00:00Z"}
	// future: nothing due.
	got, err := DuePlan(once, base+100, base)
	if err != nil || got != (DuePlanResult{Count: 0, HasLatest: false, FirstFuture: base + 100}) {
		t.Errorf("DuePlan future = %+v,%v; Python-verified {0 false %v}", got, err, base+100)
	}
	// once due: (1, next, +Inf).
	got, err = DuePlan(once, base, base)
	if err != nil || got.Count != 1 || got.Latest != base || !got.HasLatest || !math.IsInf(got.FirstFuture, 1) {
		t.Errorf("DuePlan once = %+v,%v; Python-verified {1 base true +Inf}", got, err)
	}
	// interval: now = base+9000, interval 3600 → count 3.
	interval := Spec{Kind: "interval", IntervalSeconds: 3600}
	got, err = DuePlan(interval, base, 1767234600.0)
	if err != nil || got != (DuePlanResult{Count: 3, Latest: 1767232800.0, HasLatest: true, FirstFuture: 1767236400.0}) {
		t.Errorf("DuePlan interval = %+v,%v; Python-verified {3 1767232800 true 1767236400}", got, err)
	}
	// interval exactly at next: count 1.
	got, err = DuePlan(interval, base, base)
	if err != nil || got != (DuePlanResult{Count: 1, Latest: base, HasLatest: true, FirstFuture: 1767229200.0}) {
		t.Errorf("DuePlan interval exact = %+v,%v; Python-verified {1 base true 1767229200}", got, err)
	}
	// cron hourly over 5 hours → count 6.
	hourly := cronSpec("0 * * * *", "UTC")
	got, err = DuePlan(hourly, base, 1767243600.0)
	if err != nil || got != (DuePlanResult{Count: 6, Latest: 1767243600.0, HasLatest: true, FirstFuture: 1767247200.0}) {
		t.Errorf("DuePlan cron hourly = %+v,%v; Python-verified {6 1767243600 true 1767247200}", got, err)
	}
	// exactly 10000 due is allowed.
	minutely := cronSpec("* * * * *", "UTC")
	got, err = DuePlan(minutely, base, 1767825540.0)
	if err != nil || got != (DuePlanResult{Count: 10000, Latest: 1767825540.0, HasLatest: true, FirstFuture: 1767825600.0}) {
		t.Errorf("DuePlan 10000 = %+v,%v; Python-verified {10000 1767825540 true 1767825600}", got, err)
	}
	// >10000 due → MISSED_RANGE_TOO_LARGE.
	_, err = DuePlan(minutely, base, 1767825660.0)
	se := asSchedulerError(t, err)
	if se.Code != "MISSED_RANGE_TOO_LARGE" || se.Message != "move start_at forward before recovering this cron" {
		t.Errorf("DuePlan missed-range = %+v; Python-verified MISSED_RANGE_TOO_LARGE", se)
	}
}

func TestParseTimeCrossLanguage(t *testing.T) {
	// Python-verified probe parse_time[*]: timestamp() values.
	ok := []struct {
		in   string
		want float64
	}{
		{"2026-01-02T03:04:05Z", 1767323045.0},
		{"2026-01-02T03:04:05+00:00", 1767323045.0},
		{"2026-01-02T03:04:05.123456+00:00", 1767323045.123456},
		{"2026-01-02T03:04:05+08:00", 1767294245.0},
		{"2026-01-02T03:04:05.123456789Z", 1767323045.123456}, // sub-µs truncated
		{"2026-01-02 03:04:05+00:00", 1767323045.0},           // space separator
	}
	for _, tc := range ok {
		got, err := Timestamp(tc.in)
		if err != nil || got != tc.want {
			t.Errorf("Timestamp(%q) = %v,%v; Python-verified %v", tc.in, got, err, tc.want)
		}
	}
	// naive → explicit-timezone ValueError.
	for _, in := range []string{"2026-01-02T03:04:05", "2026-01-02"} {
		_, err := Timestamp(in)
		if err == nil || err.Error() != "timestamps must include an explicit timezone" {
			t.Errorf("Timestamp(%q) err = %v; Python-verified explicit-timezone ValueError", in, err)
		}
	}
	// invalid → Invalid isoformat string (message text mirrored for common forms).
	_, err := Timestamp("not-a-date")
	if err == nil || err.Error() != "Invalid isoformat string: 'not-a-date'" {
		t.Errorf("Timestamp(not-a-date) err = %v; Python-verified 'Invalid isoformat string: ...'", err)
	}
}

func TestISOTimeCrossLanguage(t *testing.T) {
	// Python-verified probe iso_time[*]: microsecond precision, fraction omitted
	// when µs==0 (NOT millisecond truncation).
	cases := []struct {
		in   float64
		want string
	}{
		{0.0, "1970-01-01T00:00:00Z"},
		{0.000001, "1970-01-01T00:00:00.000001Z"},
		{0.1234565, "1970-01-01T00:00:00.123456Z"},
		{0.123456, "1970-01-01T00:00:00.123456Z"},
		{1767225600.0, "2026-01-01T00:00:00Z"},
		{1767225600.123, "2026-01-01T00:00:00.123000Z"},
		{1767225600.999999, "2026-01-01T00:00:00.999999Z"},
		{1767323045.123, "2026-01-02T03:04:05.123000Z"},
		{-1.0, "1969-12-31T23:59:59Z"},
		{-0.000001, "1969-12-31T23:59:59.999999Z"},
	}
	for _, tc := range cases {
		got, err := ISOTime(tc.in)
		if err != nil || got != tc.want {
			t.Errorf("ISOTime(%v) = %q,%v; Python-verified %q", tc.in, got, err, tc.want)
		}
	}
	// Documented divergence: Windows CPython fromtimestamp raises OSError for
	// 253402300799 (year 9999); Go formats it. Pinned as divergence, not alignment.
	got, err := ISOTime(253402300799.0)
	if err != nil || got != "9999-12-31T23:59:59Z" {
		t.Errorf("ISOTime(year9999) = %q,%v; Go formats (Python OSError on Windows)", got, err)
	}
}

func TestValidateSpecCrossLanguage(t *testing.T) {
	// Python-verified probe spec_*: exact ValueError text (or raised=false).
	valid := Spec{Name: "n", Handler: "h", Kind: "interval", TimezoneName: "UTC", IntervalSeconds: 60, TimeoutSeconds: 30}
	bad := []struct {
		name   string
		mutate func(Spec) Spec
		want   string
	}{
		{"no_name", func(s Spec) Spec { s.Name = ""; return s }, "name and handler are required"},
		{"no_handler", func(s Spec) Spec { s.Handler = ""; return s }, "name and handler are required"},
		{"bad_kind", func(s Spec) Spec { s.Kind = "weekly"; return s }, "kind must be once, interval or cron"},
		{"bad_tz", func(s Spec) Spec { s.TimezoneName = "Mars/Olympus"; return s }, "unknown IANA timezone: Mars/Olympus"},
		{"empty_tz", func(s Spec) Spec { s.TimezoneName = ""; return s }, "ZoneInfo keys must be normalized relative paths, got: "},
		{"local_tz", func(s Spec) Spec { s.TimezoneName = "Local"; return s }, "unknown IANA timezone: Local"},
		{"once_missing", func(s Spec) Spec { s.Kind = "once"; s.IntervalSeconds = 0; return s }, "once schedules require once_at"},
		{"interval_zero", func(s Spec) Spec { s.IntervalSeconds = 0; return s }, "interval schedules require interval_seconds >= 1"},
		{"cron_missing", func(s Spec) Spec { s.Kind = "cron"; s.IntervalSeconds = 0; return s }, "cron schedules require cron"},
		{"cron_bad", func(s Spec) Spec { s.Kind = "cron"; s.Cron = "60 * * * *"; s.IntervalSeconds = 0; return s }, "cron value outside 0..59: 60"},
		{"timeout_zero", func(s Spec) Spec { s.TimeoutSeconds = 0; return s }, "timeout_seconds must be positive"},
		{"timeout_neg", func(s Spec) Spec { s.TimeoutSeconds = -1; return s }, "timeout_seconds must be positive"},
	}
	for _, tc := range bad {
		err := ValidateSpec(tc.mutate(valid))
		if err == nil || err.Error() != tc.want {
			t.Errorf("ValidateSpec(%s) err = %v; Python-verified %q", tc.name, err, tc.want)
		}
	}
	// once_at/start_at invalid → isoformat error (text mirrored for common form).
	err := ValidateSpec(Spec{Name: "n", Handler: "h", Kind: "once", TimezoneName: "UTC", OnceAt: "nope", TimeoutSeconds: 30})
	if err == nil || err.Error() != "Invalid isoformat string: 'nope'" {
		t.Errorf("ValidateSpec(once bad ts) err = %v; Python-verified isoformat ValueError", err)
	}
	// valid specs pass.
	good := []Spec{
		{Name: "n", Handler: "h", Kind: "cron", TimezoneName: "America/New_York", Cron: "*/5 * * * *", TimeoutSeconds: 30},
		{Name: "n", Handler: "h", Kind: "once", TimezoneName: "UTC", OnceAt: "2026-01-02T03:04:05Z", TimeoutSeconds: 30},
		valid,
		{Name: "n", Handler: "h", Kind: "interval", TimezoneName: "UTC", IntervalSeconds: 60, TimeoutSeconds: 0.5},
	}
	for i, s := range good {
		if err := ValidateSpec(s); err != nil {
			t.Errorf("ValidateSpec(good[%d]) err = %v; Python-verified ok", i, err)
		}
	}
}

func TestRouterStatusCrossLanguage(t *testing.T) {
	// router._http_error: SchedulerError → 404 (NOT_FOUND suffix) else 409;
	// bare ValueError → 422 INVALID_REQUEST.
	if s, c := RouterStatus(&Error{Code: "SCHEDULE_NOT_FOUND", Message: "x"}); s != 404 || c != "SCHEDULE_NOT_FOUND" {
		t.Errorf("RouterStatus(NOT_FOUND) = %d,%s; want 404", s, c)
	}
	if s, c := RouterStatus(&Error{Code: "CRON_NO_OCCURRENCE", Message: "x"}); s != 409 || c != "CRON_NO_OCCURRENCE" {
		t.Errorf("RouterStatus(CRON_NO_OCCURRENCE) = %d,%s; want 409", s, c)
	}
	if s, c := RouterStatus(errors.New("cron value outside 0..59: 60")); s != 422 || c != "INVALID_REQUEST" {
		t.Errorf("RouterStatus(ValueError) = %d,%s; want 422 INVALID_REQUEST", s, c)
	}
	if s, _ := RouterStatus(nil); s != 200 {
		t.Errorf("RouterStatus(nil) = %d; want 200", s)
	}
}

func TestDayMatchesSemantics(t *testing.T) {
	// Grounded in the Python-verified dow_dom cron pins: both-restricted → OR,
	// either-wildcard → AND. 2026-01-01 Thu, 01-02 Fri, 01-04 Sun, 01-08 Thu.
	domAll := map[int]bool{}
	for d := 1; d <= 31; d++ {
		domAll[d] = true
	}
	dowAll := map[int]bool{}
	for d := 0; d <= 6; d++ {
		dowAll[d] = true
	}
	utc := time.UTC
	thu := time.Date(2026, 1, 1, 0, 0, 0, 0, utc) // cron dow 4
	fri := time.Date(2026, 1, 2, 0, 0, 0, 0, utc) // cron dow 5
	sun := time.Date(2026, 1, 4, 0, 0, 0, 0, utc) // cron dow 0
	// dom={2}, dow={4}: both restricted → OR. Fri Jan 2 matches dom even though dow≠4.
	if !DayMatches(fri, map[int]bool{2: true}, map[int]bool{4: true}) {
		t.Errorf("DayMatches dom2/dow4 on Fri should OR-match (Python-verified 0 0 2 * 4 → Jan 2)")
	}
	// dom={1}, dow={4}: Thu Jan 1 matches dow; dom=1 also matches.
	if !DayMatches(thu, map[int]bool{1: true}, map[int]bool{4: true}) {
		t.Errorf("DayMatches dom1/dow4 on Thu Jan 1 should match")
	}
	// dom wildcard, dow={0}: AND → only Sunday.
	if DayMatches(fri, domAll, map[int]bool{0: true}) || !DayMatches(sun, domAll, map[int]bool{0: true}) {
		t.Errorf("DayMatches domAll/dow0 should AND-match only Sunday (Python-verified 0 0 * * 0 → Jan 4)")
	}
	// dow wildcard, dom={13}: AND → only the 13th.
	if DayMatches(fri, map[int]bool{13: true}, dowAll) {
		t.Errorf("DayMatches dom13/dowAll on Fri Jan 2 should not match")
	}
}
