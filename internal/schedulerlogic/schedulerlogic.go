// Package schedulerlogic is the Go port of the pure scheduling math in
// services/scheduler/models.py: _cron_fields/_parse_field (five-field cron
// parsing with ranges, lists, steps and the Sunday 7→0 normalization),
// _day_matches (the dom/dow OR-AND wildcard rule), next_cron_after (UTC-minute
// stepping converted to an explicit IANA zone), initial_next and due_plan
// (once/interval/cron scheduling, the 10000-occurrence missed-range cap),
// parse_time/timestamp/iso_time (explicit-timezone ISO helpers) and the pure
// half of ScheduleSpec.__post_init__ validation.
//
// Only the math is ported. SQLite occurrence persistence, the poller/worker
// loop, handler dispatch, outbox events and uuid generation stay with the
// caller; clocks are injected (now/after_ts/next_run_at float64 epoch seconds).
// Timezones use time.LoadLocation over the IANA database; the package embeds
// time/tzdata so zones resolve on Windows exactly like Python's zoneinfo falls
// back to the tzdata package there (verified against CPython 3.12.10 + tzdata).
//
// Structured errors mirror models.SchedulerError (Code + Message); router.py
// _http_error maps them to 404 (code ends NOT_FOUND) else 409, and bare
// ValueError to 422 INVALID_REQUEST — reproduced by RouterStatus. Cron parse
// failures are bare Python ValueErrors (not SchedulerError); their message text
// is mirrored exactly for the structured cron messages and the int() literal
// message, and documented where it differs.
//
// Known divergences (documented, not silently "fixed"):
//   - DST is mirrored, not fixed: next_cron_after steps UTC minutes and converts
//     to local, so a spring-forward gap time is naturally skipped and a
//     fall-back overlap hour can match TWO UTC minutes (the same local clock
//     time twice). This is the owner's documented behavior (scheduler README
//     §5.1) and is pinned, including America/New_York and Australia/Lord_Howe.
//     Absolute→local conversion is unambiguous in both runtimes, so Go matches
//     Python here; only local→absolute (not used) would need fold handling.
//   - tzdata version skew: Go embeds its own IANA snapshot; Python uses the
//     tzdata package. Stable rules (US since 2007, Lord Howe since 2008) agree;
//     a future rule change present in only one database could diverge.
//   - int() exotic forms: Python int() accepts Unicode decimal digits ('٥'→5,
//     '０１２'→12) and arbitrary-precision integers. The port covers ASCII digits
//     with optional sign, surrounding whitespace and single underscores between
//     digits (1_0→10), and SATURATES overflow to an out-of-range value so the
//     cron range check rejects it with the same "cron value outside" message.
//     Non-ASCII digits are rejected by Go (divergence); huge-int cron fields
//     still reject identically (pinned).
//   - ZoneInfo key validation: "" and "Local" are special-cased to match Python
//     (ZoneInfo("") raises a normalized-path ValueError; ZoneInfo("Local") is
//     unknown). Path-like keys ("../x", "/x") raise Python-specific ValueError
//     messages; Go's LoadLocation rejects them as invalid names, so ValidateSpec
//     reports "unknown IANA timezone" for those (divergence).
//   - str.split() vs strings.Fields: Python treats U+001C..U+001F as whitespace;
//     Go does not. Only affects cron expressions separated by those controls.
//   - parse_time/iso_time use the fromisoformat/fromtimestamp common subset (see
//     parseLayouts); exotic ISO forms (week/ordinal dates, lowercase 't') are not
//     mirrored, and the invalid-isoformat message uses the original value (Python
//     uses the Z-replaced value). Windows CPython fromtimestamp raises OSError
//     for epochs beyond ~year 3000 (and before ~1969-12-31); Go formats years
//     1..9999 fine — pinned as a divergence, not silently "fixed".
//   - Spec.IntervalSeconds is int64 with 0 standing in for Python None; the
//     payload/read_only/workspace_id/principal_id fields are repository binding
//     concerns, not scheduling math, and are omitted.
package schedulerlogic

import (
	"errors"
	"fmt"
	"math"
	"strconv"
	"strings"
	"time"
	_ "time/tzdata" // embed IANA database so zones resolve on Windows (like Python tzdata)
	"unicode"
)

// Error mirrors models.SchedulerError (code + message). router.py maps it to
// 404 when the code ends with NOT_FOUND, else 409.
type Error struct {
	Code    string
	Message string
}

func (e *Error) Error() string { return e.Message }

// HTTPStatus mirrors router._http_error's SchedulerError branch.
func (e *Error) HTTPStatus() int {
	if strings.HasSuffix(e.Code, "NOT_FOUND") {
		return 404
	}
	return 409
}

// RouterStatus mirrors router._http_error: SchedulerError → its HTTPStatus/code;
// a bare ValueError (any other error here) → 422 INVALID_REQUEST; nil → 200.
// Non-ValueError exceptions re-raise in Python (out of scope for the pure port).
func RouterStatus(err error) (int, string) {
	if err == nil {
		return 200, ""
	}
	var se *Error
	if errors.As(err, &se) {
		return se.HTTPStatus(), se.Code
	}
	return 422, "INVALID_REQUEST"
}

// CronFields holds the five parsed cron sets (minute, hour, day-of-month,
// month, day-of-week). Day-of-week is normalized to cron Sunday=0..6 (7→0).
type CronFields struct {
	Minute map[int]bool
	Hour   map[int]bool
	DOM    map[int]bool
	Month  map[int]bool
	DOW    map[int]bool
}

// SortedValues returns the ascending members of a cron set (for callers/tests
// comparing against Python's sorted(set)).
func SortedValues(m map[int]bool) []int {
	out := make([]int, 0, len(m))
	for v := range m {
		out = append(out, v)
	}
	for i := 1; i < len(out); i++ {
		for j := i; j > 0 && out[j] < out[j-1]; j-- {
			out[j], out[j-1] = out[j-1], out[j]
		}
	}
	return out
}

// ParseCronFields mirrors _cron_fields: split into exactly five whitespace-
// separated fields, parse each within its bounds, then normalize dow 7→0.
func ParseCronFields(expression string) (CronFields, error) {
	parts := strings.Fields(expression)
	if len(parts) != 5 {
		return CronFields{}, fmt.Errorf("cron requires five fields: minute hour day-of-month month day-of-week")
	}
	ranges := [5][2]int{{0, 59}, {0, 23}, {1, 31}, {1, 12}, {0, 7}}
	var fields [5]map[int]bool
	for i, part := range parts {
		f, err := parseField(part, ranges[i][0], ranges[i][1])
		if err != nil {
			return CronFields{}, err
		}
		fields[i] = f
	}
	if fields[4][7] {
		delete(fields[4], 7)
		fields[4][0] = true
	}
	return CronFields{Minute: fields[0], Hour: fields[1], DOM: fields[2], Month: fields[3], DOW: fields[4]}, nil
}

// parseField mirrors _parse_field: comma-separated items, each "*" / "a-b" /
// "n" with an optional "/step"; values are range-checked and expanded.
func parseField(value string, minimum, maximum int) (map[int]bool, error) {
	result := map[int]bool{}
	for _, item := range strings.Split(value, ",") {
		base, stepText, hasSep := strings.Cut(item, "/")
		step := 1
		if hasSep {
			s, err := pyInt(stepText)
			if err != nil {
				return nil, fmt.Errorf("invalid cron step: %s", item)
			}
			if s < 1 {
				return nil, fmt.Errorf("cron step must be positive")
			}
			step = s
		}
		var start, end int
		switch {
		case base == "*":
			start, end = minimum, maximum
		case strings.Contains(base, "-"):
			left, right, _ := strings.Cut(base, "-")
			l, err := pyInt(left)
			if err != nil {
				return nil, err
			}
			r, err := pyInt(right)
			if err != nil {
				return nil, err
			}
			start, end = l, r
		default:
			v, err := pyInt(base)
			if err != nil {
				return nil, err
			}
			start, end = v, v
		}
		if start < minimum || end > maximum || start > end {
			return nil, fmt.Errorf("cron value outside %d..%d: %s", minimum, maximum, item)
		}
		for v := start; v <= end; v += step {
			result[v] = true
		}
	}
	if len(result) == 0 {
		return nil, fmt.Errorf("empty cron field")
	}
	return result, nil
}

// pyInt mirrors Python int(str) for the ASCII subset: surrounding whitespace,
// optional sign, digits with single underscores between digits. Overflow
// saturates to an out-of-cron-range magnitude (Python parses arbitrary precision
// then the range check rejects; the observable cron error is identical).
// Non-ASCII Unicode digits are rejected (documented divergence).
func pyInt(s string) (int, error) {
	t := pythonStrip(s)
	invalid := func() (int, error) {
		return 0, fmt.Errorf("invalid literal for int() with base 10: %s", pyRepr(s))
	}
	if t == "" {
		return invalid()
	}
	neg := false
	if t[0] == '+' {
		t = t[1:]
	} else if t[0] == '-' {
		neg = true
		t = t[1:]
	}
	if t == "" {
		return invalid()
	}
	var val int64
	prevDigit := false
	for i := 0; i < len(t); i++ {
		c := t[i]
		if c == '_' {
			if !prevDigit || i+1 >= len(t) || !isASCIIDigit(t[i+1]) {
				return invalid()
			}
			prevDigit = false
			continue
		}
		if !isASCIIDigit(c) {
			return invalid()
		}
		prevDigit = true
		val = val*10 + int64(c-'0')
		if val > 1_000_000_000 {
			val = 1_000_000_001 // saturate: out of every cron field range
		}
	}
	if !prevDigit {
		return invalid()
	}
	if neg {
		val = -val
	}
	return int(val), nil
}

func isASCIIDigit(c byte) bool { return c >= '0' && c <= '9' }

// pythonStrip mirrors str.strip(): Unicode whitespace PLUS U+001C..U+001F
// (Python isspace includes the separator controls; unicode.IsSpace does not).
func pythonStrip(s string) string {
	return strings.TrimFunc(s, func(r rune) bool {
		return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f)
	})
}

// pyRepr mirrors CPython str repr for the int()-error message: single quotes
// unless the string contains ' and no " (then double quotes); common escapes.
func pyRepr(s string) string {
	quote := byte('\'')
	if strings.ContainsRune(s, '\'') && !strings.ContainsRune(s, '"') {
		quote = '"'
	}
	var b strings.Builder
	b.WriteByte(quote)
	for _, r := range s {
		switch {
		case r == rune(quote) || r == '\\':
			b.WriteByte('\\')
			b.WriteRune(r)
		case r == '\n':
			b.WriteString(`\n`)
		case r == '\r':
			b.WriteString(`\r`)
		case r == '\t':
			b.WriteString(`\t`)
		case r < 0x20 || r == 0x7f:
			fmt.Fprintf(&b, `\x%02x`, r)
		default:
			b.WriteRune(r)
		}
	}
	b.WriteByte(quote)
	return b.String()
}

// DayMatches mirrors _day_matches: when BOTH dom and dow are restricted the rule
// is OR (standard cron); when either is a full wildcard the rule is AND.
// cron Sunday=0; Python weekday() is Monday=0, converted via (weekday+1)%7.
func DayMatches(local time.Time, dom, dow map[int]bool) bool {
	domAll := setEqualsRange(dom, 1, 31)
	dowAll := setEqualsRange(dow, 0, 6)
	domMatch := dom[local.Day()]
	pyWeekday := (int(local.Weekday()) + 6) % 7 // Go Sunday=0 → Python Monday=0
	dowMatch := dow[(pyWeekday+1)%7]
	if !domAll && !dowAll {
		return domMatch || dowMatch
	}
	return domMatch && dowMatch
}

func setEqualsRange(m map[int]bool, lo, hi int) bool {
	if len(m) != hi-lo+1 {
		return false
	}
	for v := lo; v <= hi; v++ {
		if !m[v] {
			return false
		}
	}
	return true
}

// NextCronAfter mirrors next_cron_after(spec, after_ts): parse the cron, resolve
// the zone, then step UTC minutes strictly after after_ts until a local match.
func NextCronAfter(s Spec, afterTS float64) (float64, error) {
	fields, err := ParseCronFields(s.Cron)
	if err != nil {
		return 0, err
	}
	loc, err := LoadZone(s.TimezoneName)
	if err != nil {
		return 0, err
	}
	return nextCronAfterFields(fields, loc, afterTS)
}

// nextCronAfterFields is the pure stepping core (cron already parsed). candidate
// = (floor(after_ts/60)+1)*60; limit = candidate + 8*366*86400; a match returns
// the UTC epoch as a float. Exhaustion raises CRON_NO_OCCURRENCE.
func nextCronAfterFields(f CronFields, loc *time.Location, afterTS float64) (float64, error) {
	candidate := (int64(math.Floor(afterTS/60)) + 1) * 60
	limit := candidate + 8*366*86400
	for candidate <= limit {
		local := time.Unix(candidate, 0).In(loc)
		if f.Minute[local.Minute()] && f.Hour[local.Hour()] && f.Month[int(local.Month())] &&
			DayMatches(local, f.DOM, f.DOW) {
			return float64(candidate), nil
		}
		candidate += 60
	}
	return 0, &Error{Code: "CRON_NO_OCCURRENCE", Message: "cron has no occurrence in the next eight years"}
}

// Spec is the scheduling-relevant half of models.ScheduleSpec. IntervalSeconds
// uses 0 for Python None; OnceAt/Cron/StartAt use "" for None.
type Spec struct {
	Name            string
	Handler         string
	Kind            string // "once" | "interval" | "cron"
	TimezoneName    string
	OnceAt          string
	IntervalSeconds int64
	Cron            string
	StartAt         string
	TimeoutSeconds  float64
}

// LoadZone mirrors ZoneInfo(timezone_name) with the owner's error translation.
// "" and "Local" are special-cased to match Python (Go's LoadLocation otherwise
// accepts them); unknown names become "unknown IANA timezone: {name}".
func LoadZone(name string) (*time.Location, error) {
	if name == "" {
		return nil, fmt.Errorf("ZoneInfo keys must be normalized relative paths, got: %s", name)
	}
	if name == "Local" {
		return nil, fmt.Errorf("unknown IANA timezone: Local")
	}
	loc, err := time.LoadLocation(name)
	if err != nil {
		return nil, fmt.Errorf("unknown IANA timezone: %s", name)
	}
	return loc, nil
}

// ValidateSpec mirrors the pure checks of ScheduleSpec.__post_init__ in order.
// ZoneInfo key validation, cron parsing and once_at/start_at timestamp parsing
// propagate their own errors; the rest are the owner's ValueError messages.
func ValidateSpec(s Spec) error {
	if s.Name == "" || s.Handler == "" {
		return fmt.Errorf("name and handler are required")
	}
	if s.Kind != "once" && s.Kind != "interval" && s.Kind != "cron" {
		return fmt.Errorf("kind must be once, interval or cron")
	}
	if _, err := LoadZone(s.TimezoneName); err != nil {
		return err
	}
	if s.Kind == "once" && s.OnceAt == "" {
		return fmt.Errorf("once schedules require once_at")
	}
	if s.Kind == "interval" && s.IntervalSeconds < 1 {
		return fmt.Errorf("interval schedules require interval_seconds >= 1")
	}
	if s.Kind == "cron" {
		if s.Cron == "" {
			return fmt.Errorf("cron schedules require cron")
		}
		if _, err := ParseCronFields(s.Cron); err != nil {
			return err
		}
	}
	if s.OnceAt != "" {
		if _, err := Timestamp(s.OnceAt); err != nil {
			return err
		}
	}
	if s.StartAt != "" {
		if _, err := Timestamp(s.StartAt); err != nil {
			return err
		}
	}
	if s.TimeoutSeconds <= 0 {
		return fmt.Errorf("timeout_seconds must be positive")
	}
	return nil
}

// InitialNext mirrors initial_next(spec, now): once → timestamp(once_at);
// otherwise anchor = timestamp(start_at) if present else now; interval →
// anchor + (interval_seconds or 1); cron → next_cron_after(spec, anchor).
func InitialNext(s Spec, now float64) (float64, error) {
	if s.Kind == "once" {
		return Timestamp(s.OnceAt)
	}
	anchor := now
	if s.StartAt != "" {
		a, err := Timestamp(s.StartAt)
		if err != nil {
			return 0, err
		}
		anchor = a
	}
	if s.Kind == "interval" {
		interval := s.IntervalSeconds
		if interval == 0 {
			interval = 1 // Python `or 1`
		}
		return anchor + float64(interval), nil
	}
	return NextCronAfter(s, anchor)
}

// DuePlanResult mirrors due_plan's (count, latest, first_future) tuple. HasLatest
// is false when Python returns None for latest (nothing due yet).
type DuePlanResult struct {
	Count       int
	Latest      float64
	HasLatest   bool
	FirstFuture float64
}

// DuePlan mirrors due_plan(spec, next_run_at, now): nothing due when
// next_run_at > now; once → (1, next_run_at, +Inf); interval → floor-division
// count; cron → step occurrences while cursor <= now, raising
// MISSED_RANGE_TOO_LARGE once count exceeds 10000.
func DuePlan(s Spec, nextRunAt, now float64) (DuePlanResult, error) {
	if nextRunAt > now {
		return DuePlanResult{Count: 0, HasLatest: false, FirstFuture: nextRunAt}, nil
	}
	if s.Kind == "once" {
		return DuePlanResult{Count: 1, Latest: nextRunAt, HasLatest: true, FirstFuture: math.Inf(1)}, nil
	}
	if s.Kind == "interval" {
		interval := float64(s.IntervalSeconds)
		if s.IntervalSeconds == 0 {
			interval = 1
		}
		count := int(math.Floor((now-nextRunAt)/interval)) + 1
		latest := nextRunAt + float64(count-1)*interval
		future := nextRunAt + float64(count)*interval
		return DuePlanResult{Count: count, Latest: latest, HasLatest: true, FirstFuture: future}, nil
	}
	// cron: Python re-parses the cron each iteration; parsing once is equivalent.
	fields, err := ParseCronFields(s.Cron)
	if err != nil {
		return DuePlanResult{}, err
	}
	loc, err := LoadZone(s.TimezoneName)
	if err != nil {
		return DuePlanResult{}, err
	}
	count := 0
	var latest float64
	hasLatest := false
	cursor := nextRunAt
	for cursor <= now {
		count++
		latest = cursor
		hasLatest = true
		if count > 10_000 {
			return DuePlanResult{}, &Error{Code: "MISSED_RANGE_TOO_LARGE", Message: "move start_at forward before recovering this cron"}
		}
		nxt, err := nextCronAfterFields(fields, loc, cursor)
		if err != nil {
			return DuePlanResult{}, err
		}
		cursor = nxt
	}
	return DuePlanResult{Count: count, Latest: latest, HasLatest: hasLatest, FirstFuture: cursor}, nil
}

// parseLayouts covers the fromisoformat subset verified against CPython (aware
// forms). Naive forms are detected separately to raise the explicit-tz error.
var parseLayouts = []string{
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

var naiveLayouts = []string{
	"2006-01-02T15:04:05.999999",
	"2006-01-02T15:04:05",
	"2006-01-02T15:04",
	"2006-01-02",
	"20060102T150405.999999",
	"20060102T150405",
	"20060102",
}

// ParseTime mirrors parse_time: fromisoformat(value.replace("Z","+00:00")),
// require an explicit timezone (naive → ValueError "timestamps must include an
// explicit timezone"), normalize to UTC, truncate sub-µs fractions.
func ParseTime(value string) (time.Time, error) {
	s := strings.ReplaceAll(value, "Z", "+00:00")
	if len(s) >= 11 && s[4] == '-' && s[7] == '-' {
		s = s[:10] + "T" + s[11:]
	}
	if i := strings.IndexAny(s, ".,"); i >= 0 {
		j := i + 1
		for j < len(s) && s[j] >= '0' && s[j] <= '9' {
			j++
		}
		if j-(i+1) > 6 {
			s = s[:i+7] + s[j:]
		}
		if s[i] == ',' {
			s = s[:i] + "." + s[i+1:]
		}
	}
	for _, layout := range parseLayouts {
		if t, err := time.Parse(layout, s); err == nil {
			return t.UTC(), nil
		}
	}
	for _, layout := range naiveLayouts {
		if _, err := time.Parse(layout, s); err == nil {
			return time.Time{}, fmt.Errorf("timestamps must include an explicit timezone")
		}
	}
	return time.Time{}, fmt.Errorf("Invalid isoformat string: %s", pyRepr(value))
}

// epochSeconds mirrors aware datetime.timestamp(): integer µs / 1e6 as one float
// division (timedelta.total_seconds()).
func epochSeconds(t time.Time) float64 {
	us := t.Unix()*1_000_000 + int64(t.Nanosecond()/1000)
	return float64(us) / 1e6
}

// Timestamp mirrors timestamp(value) = parse_time(value).timestamp().
func Timestamp(value string) (float64, error) {
	t, err := ParseTime(value)
	if err != nil {
		return 0, err
	}
	return epochSeconds(t), nil
}

// ISOTime mirrors iso_time(value) = datetime.fromtimestamp(value, utc).isoformat()
// .replace("+00:00","Z"): round the epoch to µs (correctly rounded, ties-to-even),
// then format with microsecond precision, OMITTING the fraction when µs == 0
// (unlike runbudget's millisecond-truncating EpochToRFC3339).
func ISOTime(value float64) (string, error) {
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
	t := time.Unix(whole, rem*1000).UTC()
	out := t.Format("2006-01-02T15:04:05")
	if rem != 0 {
		out += fmt.Sprintf(".%06d", rem)
	}
	return out + "Z", nil
}
