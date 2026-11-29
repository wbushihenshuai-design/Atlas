// Package employeesreview is the Go port of the employees **reviewer handback**
// pure logic in services/employees/review.py (spec §5.4 R12/R13, addresses
// 0x24df9800 / 0x24df9d78 / 0x24df9f17 / 0x24df93dc):
//
//   - ReadColumns (read_columns): split a reviewer reply into the seven fixed
//     columns recognised at the base indent. A column's content must be indented
//     deeper than its header line; a header that is itself indented deeper is
//     CONTENT (that is how a quoted 「出处：」/「结论：」 inside 发现 stays inside
//     发现); blank lines never close a column, unindented non-header text does;
//     the last written occurrence of a column wins.
//   - ReviewColumns (review_columns): interpret the columns. The prompt
//     placeholders 「过/不过」/「成/部分/没成」 count as «not written»; 做完没有
//     maps to done / partial / not_done, anything else is nil.
//   - ParseVerdict (parse_verdict): the pass/fail decision. [严重]/［严重］ in a
//     finding never passes; no written conclusion never passes; 「不过/不通过/
//     未通过/没通过」 fails; a conclusion containing 过/通过 passes; anything else
//     is treated as no conclusion. The Chinese reason string is byte-identical.
//   - MentionsWord (mentions_word): 0x24df93dc word boundary — an ASCII word must
//     not be immediately followed by a letter (so 「failure」 is not 「fail」,
//     「okapi」 is not 「ok」), matched case-insensitively; non-ASCII (Chinese) words
//     are plain, case-sensitive substrings.
//   - TruncateHandback (truncate_handback): R13 — the handback itself is at most
//     4000 characters, sliced by code point and closed with
//     「…（交回超4000字，后面省略）」.
//   - Indent (_indent): leading spaces count 1, tabs count 4, anything else ends
//     the indent.
//
// The owner's vocabulary is exactly this: a boolean `passed` plus a Chinese
// `reason`, and the `completion` enum done/partial/not_done (nil = not written).
// review.py has **no** approve/reject/needs_changes enum and **no** numeric
// score/confidence field; nothing of that shape is invented here.
//
// Only pure decisions are ported. review.py raises nothing (it has no
// EmployeeError and no error codes), so this package has no error envelope
// either — every function is total and side-effect free. The caller-side joints
// stay where they are: loop.py's take() awaits the reviewer and coerces a
// non-str reply with str(reply); the model stream, timing and the flow gates are
// owned by internal/employeeloop / employeechat, and workspace.py's
// review_payload file IO is untouched.
//
// Complementary to the sibling owners, not duplicating them:
//   - internal/employeeloop owns plan_loop/PendingReports/classify_stop_reason
//     and deliberately left review.parse_verdict outside ("take 的裁决解析属
//     review.py"); this package is that missing piece.
//   - internal/employeelogic owns the employee card, run state machine and the
//     Error envelope; internal/employeechat owns chat routing/dispatch. None of
//     their logic is repeated here.
//
// Cross-language alignment: every value in pins_test.go was produced by running
// the REAL owner (testdata/probe_employeesreview.py on CPython 3.12.10 win32;
// two consecutive runs are byte-identical). The probe also pins the CPython
// string primitives this owner relies on (str.isspace, str.splitlines,
// str.strip, and re.IGNORECASE folding for an ASCII pattern), so pystr.go is
// verified against the interpreter rather than against assumptions.
//
// Known divergences (documented, not silently "fixed"):
//   - ReadColumns returns a Go map, so the Python dict's insertion order is gone
//     (the pinned projection is canonical sorted-key JSON; the column SET is
//     identical, and every consumer looks columns up by name).
//   - A Go string cannot hold a lone surrogate; invalid UTF-8 input decodes to
//     U+FFFD per bad byte, whereas a Python str can carry lone surrogates. The
//     owner only ever sees decoded model text, so this is out of contract.
//   - text is a Go string: Python's duck typing (any object with splitlines/len)
//     and loop.py's `reply if isinstance(reply, str) else str(reply)` coercion
//     stay with the caller.
//   - TruncateHandbackTo mirrors Python's text[:limit-len(marker)] slicing for
//     limit < len(marker): the negative bound clamps through len(text)+bound, and
//     that quirk is pinned rather than defended against.
//   - mentions_word's ASCII branch is a hand-rolled scan (no regexp engine), so it
//     has exactly the owner's semantics: literal match of escaped characters,
//     simple-case folding, and the (?![A-Za-z]) guard. Multi-character folds do
//     not exist in CPython's re either (「ß」 is not 「ss」), which is pinned.
package employeesreview

import (
	"strings"
	"unicode/utf8"
)

// Columns is review.py COLUMNS: the column names recognised at the base indent.
// 「出处」 is deliberately absent — it is quoted inside 发现 and never a column.
var Columns = []string{"结论", "发现", "做完没有", "核到哪", "没把握的地方", "经验", "要记进项目日志的"}

// CriticalMarkers is review.py _CRITICAL_MARKERS: either bracket form fails.
var CriticalMarkers = []string{"[严重]", "［严重］"}

// Constants mirror review.py.
const (
	// HandbackLimit is spec §5.4 R13: handback at most 4000 characters.
	HandbackLimit = 4000
	// HandbackMarker closes a truncated handback (16 code points).
	HandbackMarker = "…（交回超4000字，后面省略）"

	// ConclusionPlaceholder and CompletionPlaceholder are prompt copies that count
	// as «not written».
	ConclusionPlaceholder = "过/不过"
	CompletionPlaceholder = "成/部分/没成"

	// Completion values produced by _clean_completion (nil when not written).
	CompletionDone    = "done"
	CompletionPartial = "partial"
	CompletionNotDone = "not_done"
)

// Verdict reason strings, byte-identical to review.py parse_verdict.
const (
	reasonCritical          = "发现里有[严重]，算不过。"
	reasonNoConclusion      = "没写结论永远不算过。"
	reasonNoConclusionFound = "没写结论但有发现，也算不过。"
	reasonNegative          = "结论写了不过。"
	reasonPassed            = "结论写了过，且没有[严重]。"
	reasonUnclear           = "结论看不出过/不过，按没写结论处理，不算过。"
)

// Review is the review_columns() projection.
//
// Nil pointers mirror Python's None: *string for the columns whose empty value
// collapses to None, and Findings always non-nil (Python's empty list).
type Review struct {
	Conclusion  *string  // 结论 after placeholder/blank cleaning
	Findings    []string // 发现, one stripped entry per non-empty content line
	Completion  *string  // done | partial | not_done
	CheckedUpTo *string  // 核到哪
	Uncertain   *string  // 没把握的地方
	Experience  *string  // 经验
	ProjectLog  *string  // 要记进项目日志的
}

// Projection mirrors review_columns' dict. Python's key order is conclusion,
// findings, completion, checked_up_to, uncertain, experience, project_log; a Go
// map loses that order, which the canonical-JSON pins do not depend on.
func (r Review) Projection() map[string]any {
	findings := r.Findings
	if findings == nil {
		findings = []string{}
	}
	out := map[string]any{
		"conclusion":    nil,
		"findings":      findings,
		"completion":    nil,
		"checked_up_to": nil,
		"uncertain":     nil,
		"experience":    nil,
		"project_log":   nil,
	}
	if r.Conclusion != nil {
		out["conclusion"] = *r.Conclusion
	}
	if r.Completion != nil {
		out["completion"] = *r.Completion
	}
	if r.CheckedUpTo != nil {
		out["checked_up_to"] = *r.CheckedUpTo
	}
	if r.Uncertain != nil {
		out["uncertain"] = *r.Uncertain
	}
	if r.Experience != nil {
		out["experience"] = *r.Experience
	}
	if r.ProjectLog != nil {
		out["project_log"] = *r.ProjectLog
	}
	return out
}

// Verdict is the parse_verdict() projection.
type Verdict struct {
	Passed     bool     // R12: written 过/通过 conclusion and no [严重]
	Conclusion *string  // nil = not written (or a copied prompt placeholder)
	Critical   bool     // [严重]/［严重］ found in a finding line
	Findings   []string // 发现 lines
	Completion *string  // done | partial | not_done
	Reason     string   // the owner's Chinese reason text, byte-identical
	Columns    Review   // the full review_columns projection
}

// Projection mirrors parse_verdict' dict (passed, conclusion, critical,
// findings, completion, reason, columns).
func (v Verdict) Projection() map[string]any {
	findings := v.Findings
	if findings == nil {
		findings = []string{}
	}
	out := map[string]any{
		"passed":     v.Passed,
		"conclusion": nil,
		"critical":   v.Critical,
		"findings":   findings,
		"completion": nil,
		"reason":     v.Reason,
		"columns":    v.Columns.Projection(),
	}
	if v.Conclusion != nil {
		out["conclusion"] = *v.Conclusion
	}
	if v.Completion != nil {
		out["completion"] = *v.Completion
	}
	return out
}

// Indent mirrors review.py _indent: leading spaces count 1 each, tabs count 4
// each, and the first other character ends the measurement.
func Indent(line string) int {
	count := 0
	for _, char := range line {
		switch char {
		case ' ':
			count++
		case '\t':
			count += 4
		default:
			return count
		}
	}
	return count
}

// matchHeader mirrors _HEADER_PATTERN (`^(name)\s*[：:]\s*(.*)$`) applied to an
// already-stripped line. Names are tried in COLUMNS order, exactly like the
// alternation, and the inline remainder is stripped like group(2).strip().
func matchHeader(stripped string) (name, inline string, ok bool) {
	for _, candidate := range Columns {
		if !strings.HasPrefix(stripped, candidate) {
			continue
		}
		rest := strings.TrimLeftFunc(stripped[len(candidate):], pyIsSpace)
		if rest == "" {
			continue
		}
		r, size := utf8.DecodeRuneInString(rest)
		if r != ':' && r != '：' {
			continue
		}
		return candidate, pyStrip(rest[size:]), true
	}
	return "", "", false
}

// ReadColumns mirrors read_columns: split a reviewer reply into columns.
//
// A column's content is indented deeper than its header line; quoted
// 「出处：」/「结论：」 lines inside 发现 stay content and never open a new column.
// Blank lines are skipped entirely (they do not close the open column), an
// unindented non-header line closes it, and the last written occurrence of a
// column wins.
//
// The returned map only contains columns that actually appeared; a header with
// no content maps to "" (Python's "".join([]) ).
func ReadColumns(text string) map[string]string {
	occurrences := make(map[string]string, len(Columns))
	current := ""
	currentIndent := 0
	open := false
	for _, raw := range pySplitLines(text) {
		stripped := pyStrip(raw)
		if stripped == "" {
			continue
		}
		indent := Indent(raw)
		if name, inline, ok := matchHeader(stripped); ok && indent <= currentIndent {
			current, currentIndent, open = name, indent, true
			occurrences[name] = inline
			continue
		}
		if open && indent > currentIndent {
			if occurrences[current] == "" {
				occurrences[current] = stripped
			} else {
				occurrences[current] += "\n" + stripped
			}
			continue
		}
		// Unindented non-header text ends the current column.
		current = ""
		currentIndent = 0
		open = false
	}
	return occurrences
}

// cleanConclusion mirrors _clean_conclusion.
func cleanConclusion(value string) *string {
	cleaned := pyStrip(value)
	if cleaned == "" || strings.Contains(cleaned, ConclusionPlaceholder) {
		return nil
	}
	return &cleaned
}

// cleanCompletion mirrors _clean_completion: the ordering matters (「没成」 is
// checked before 「成」, 「部分」 before 「成」).
func cleanCompletion(value string) *string {
	cleaned := pyStrip(value)
	if cleaned == "" || strings.Contains(cleaned, CompletionPlaceholder) {
		return nil
	}
	result := ""
	switch {
	case strings.Contains(cleaned, "没成"):
		result = CompletionNotDone
	case strings.Contains(cleaned, "部分"):
		result = CompletionPartial
	case strings.Contains(cleaned, "成"):
		result = CompletionDone
	default:
		return nil
	}
	return &result
}

func valueOrNil(value string) *string {
	if value == "" {
		return nil
	}
	return &value
}

// ReviewColumns mirrors review_columns: interpret the recognised columns.
func ReviewColumns(text string) Review {
	columns := ReadColumns(text)
	findings := make([]string, 0)
	for _, line := range pySplitLines(columns["发现"]) {
		line = pyStrip(line)
		if line != "" {
			findings = append(findings, line)
		}
	}
	return Review{
		Conclusion:  cleanConclusion(columns["结论"]),
		Findings:    findings,
		Completion:  cleanCompletion(columns["做完没有"]),
		CheckedUpTo: valueOrNil(columns["核到哪"]),
		Uncertain:   valueOrNil(columns["没把握的地方"]),
		Experience:  valueOrNil(columns["经验"]),
		ProjectLog:  valueOrNil(columns["要记进项目日志的"]),
	}
}

// MentionsWord mirrors mentions_word: spec §5.4 0x24df93dc.
//
// An English word must not be immediately followed by a letter (「failure」 does
// not count as 「fail」, 「okapi」 does not count as 「ok」); Chinese words match as
// plain substrings. Matching is case-insensitive for ASCII words.
func MentionsWord(text, word string) bool {
	if word == "" {
		return false
	}
	if !isASCII(word) {
		return strings.Contains(text, word)
	}
	haystack := []rune(text)
	needle := []rune(word)
	for start := 0; start+len(needle) <= len(haystack); start++ {
		matched := true
		for offset, want := range needle {
			if !reILiteralMatch(haystack[start+offset], want) {
				matched = false
				break
			}
		}
		if !matched {
			continue
		}
		if end := start + len(needle); end < len(haystack) && reIASCIILetter(haystack[end]) {
			continue
		}
		return true
	}
	return false
}

func isASCII(s string) bool {
	for _, r := range s {
		if r > utf8.RuneSelf-1 {
			return false
		}
	}
	return true
}

// ParseVerdict mirrors parse_verdict: spec §5.4 R12 — [严重] fails; a reply with
// no written conclusion never passes; findings without a conclusion fail.
func ParseVerdict(text string) Verdict {
	columns := ReviewColumns(text)
	critical := false
	for _, line := range columns.Findings {
		for _, marker := range CriticalMarkers {
			if strings.Contains(line, marker) {
				critical = true
			}
		}
	}
	passed := false
	reason := ""
	switch {
	case critical:
		reason = reasonCritical
	case columns.Conclusion == nil:
		if len(columns.Findings) == 0 {
			reason = reasonNoConclusion
		} else {
			reason = reasonNoConclusionFound
		}
	default:
		conclusion := *columns.Conclusion
		negative := false
		for _, marker := range []string{"不过", "不通过", "未通过", "没通过"} {
			if strings.Contains(conclusion, marker) {
				negative = true
				break
			}
		}
		switch {
		case negative:
			reason = reasonNegative
		case strings.Contains(conclusion, "过") || strings.Contains(conclusion, "通过"):
			passed = true
			reason = reasonPassed
		default:
			reason = reasonUnclear
		}
	}
	return Verdict{
		Passed:     passed,
		Conclusion: columns.Conclusion,
		Critical:   critical,
		Findings:   columns.Findings,
		Completion: columns.Completion,
		Reason:     reason,
		Columns:    columns,
	}
}

// TruncateHandback mirrors truncate_handback(text) with the owner's default
// limit (HANDBACK_LIMIT).
func TruncateHandback(text string) string { return TruncateHandbackTo(text, HandbackLimit) }

// TruncateHandbackTo mirrors truncate_handback(text, limit): spec §5.4 R13.
//
// len and slicing are by code point, like Python. For limit < len(marker) the
// Python expression text[: limit - len(marker)] has a negative bound; it is
// mirrored rather than clamped (pinned in truncate[marker-only-limit] and
// truncate[negative-limit]).
func TruncateHandbackTo(text string, limit int) string {
	runes := []rune(text)
	if len(runes) <= limit {
		return text
	}
	bound := limit - utf8.RuneCountInString(HandbackMarker)
	end := bound
	if bound < 0 {
		end = len(runes) + bound
	}
	if end < 0 {
		end = 0
	}
	if end > len(runes) {
		end = len(runes)
	}
	return string(runes[:end]) + HandbackMarker
}
