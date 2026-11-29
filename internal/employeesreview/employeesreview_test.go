package employeesreview

// Cross-language alignment: every pin asserted below is the output of the REAL
// Python owner (services/employees/review.py) captured by
// testdata/probe_employeesreview.py on CPython 3.12.10 (win32); two consecutive
// probe runs are byte-identical. testdata/gen_test_pins.py hardcodes the probe's
// JSON (json.dumps(out, ensure_ascii=False, sort_keys=True, separators=(",",":")))
// as pins_test.go, and the tests compare it with canon.CanonicalJSON of the Go
// projection. The same input tables are replayed here, so the column / verdict /
// mentions / truncate / CPython-primitive tables below must stay in sync with the
// probe; TestPinCoverage enforces that in both directions.

import (
	"sort"
	"strings"
	"testing"
	"unicode"

	"atlas/internal/canon"
)

func canonical(t *testing.T, v any) string {
	t.Helper()
	data, err := canon.CanonicalJSON(v)
	if err != nil {
		t.Fatalf("canonical json: %v", err)
	}
	return string(data)
}

func checkPin(t *testing.T, name string, got any) {
	t.Helper()
	want, ok := pins[name]
	if !ok {
		t.Fatalf("missing Python pin %q", name)
	}
	if have := canonical(t, got); have != want {
		t.Fatalf("pin %q mismatch:\n got %s\nwant %s", name, have, want)
	}
}

// ---------------------------------------------------------------------------------
// Fixtures: byte-identical to testdata/probe_employeesreview.py.
// ---------------------------------------------------------------------------------

const (
	specGood = "结论：过\n" +
		"发现：\n" +
		"    出处：src/a.py:10 结论：这里没问题\n" +
		"    小问题一处，不严重\n" +
		"做完没有：成\n" +
		"经验：无\n"

	specCritical = "结论：过\n发现：\n    [严重] src/a.py:10 空指针\n"

	specNoConclusion = "发现：\n    有个小问题\n做完没有：部分\n"

	specNoConclusionNoFindings = "核到哪：src/a.py\n"

	specPromptCopy = "结论：过/不过\n" +
		"发现：\n" +
		"    （位置/问题/证据/多严重）\n" +
		"做完没有：成/部分/没成\n"

	specLastWins = "结论：不过\n" +
		"发现：\n" +
		"    第一遍有问题\n" +
		"结论：过\n" +
		"发现：\n" +
		"    第二遍改好了\n" +
		"做完没有：没成\n" +
		"做完没有：成\n"

	allColumns = "结论：过\n" +
		"发现：\n" +
		"    出处：src/a.py:10 结论：这里没问题\n" +
		"    [严重] src/b.py:2 类型不对\n" +
		"    小问题一处\n" +
		"做完没有：部分\n" +
		"核到哪：src/a.py:1-40\n" +
		"没把握的地方：边界条件没跑\n" +
		"经验：\n" +
		"    先看引用处再改\n" +
		"要记进项目日志的：换了索引\n" +
		"    （旧数据要回填）\n"
)

type textCase struct{ name, text string }

var columnCases = []textCase{
	{"spec-good", specGood},
	{"spec-critical", specCritical},
	{"spec-no-conclusion", specNoConclusion},
	{"spec-no-conclusion-no-findings", specNoConclusionNoFindings},
	{"spec-prompt-copy", specPromptCopy},
	{"spec-last-wins", specLastWins},
	{"all-seven-columns", allColumns},
	{"empty", ""},
	{"whitespace-only", "   \n\t\n\u3000\n\u00a0\n"},
	{"header-no-content", "结论：\n发现：\n做完没有：\n核到哪：\n没把握的地方：\n经验：\n要记进项目日志的：\n"},
	{"inline-content", "结论：过\n核到哪：src/a.py:1-40 全部看过\n"},
	{"blank-lines-inside-column", "发现：\n    一\n\n    二\n"},
	{"unindented-text-ends-column", "发现：\n    一\n随便说说\n    二\n"},
	{"deeper-header-is-content", "结论：过\n    结论：不过\n"},
	{"same-indent-header-switches", "发现：\n    第一条\n结论：过\n"},
	{"one-space-indented-header-ignored", " 结论：过\n  发现：\n    内容\n"},
	{"tab-indented-header-ignored", "\t结论：过\n"},
	{"tab-content", "发现：\n\t第一条\n\t第二条\n"},
	{"tab-vs-two-spaces", "发现：\n  两个空格\n\t一个tab\n"},
	{"colon-variants", "结论: 过\n做完没有 :成\n经验  ：  无\n"},
	{"unicode-space-around-colon", "结论\u3000：\u3000过\n发现\u2003:\u2003\u3000一\n"},
	{"nbsp-leading-line", "\u00a0结论：过\n"},
	{"x1c-leading-line", "\x1c结论：过\n"},
	{"x0b-separates-lines", "结论：过\x0b发现：\n    问题\n"},
	{"x1f-is-not-a-line-boundary", "结论：过\x1f发现：\n"},
	{"not-a-header", "结论性：过\n结论为：过\nx结论：过\n结论 过\n"},
	{"duplicate-conclusion-last-empty", "结论：过\n结论：\n"},
	{"duplicate-findings-last-wins", "发现：\n    第一遍\n发现：\n    第二遍\n"},
	{"crlf", "结论：过\r\n发现：\r\n    问题一\r\n    [严重] 也在这里\r\n做完没有：部分\r\n"},
	{"ascii-conclusion", "结论：PASS\n做完没有：done\n"},
	{"conclusion-negative-bu-guo", "结论：不过\n发现：\n    问题\n做完没有：没成\n"},
	{"conclusion-negative-bu-tong-guo", "结论：不通过\n"},
	{"conclusion-negative-wei-tong-guo", "结论：未通过\n"},
	{"conclusion-negative-mei-tong-guo", "结论：没通过\n"},
	{"conclusion-negative-wei-guo-quirk", "结论：未过\n"},
	{"conclusion-positive-tong-guo", "结论：通过\n"},
	{"conclusion-positive-with-findings", "结论：过，有两处小问题\n发现：\n    小问题\n"},
	{"conclusion-unclear", "结论：再说\n"},
	{"conclusion-spaces-only", "结论：   \n"},
	{"conclusion-placeholder-with-real", "结论：过/不过 其实是过\n"},
	{"critical-fullwidth", "结论：过\n发现：\n    ［严重］全角也算\n"},
	{"critical-in-conclusion-only", "结论：[严重] 过\n发现：\n    小事\n"},
	{"critical-multiple-findings", "结论：不过\n发现：\n    一\n    [严重] 二\n"},
	{"critical-no-conclusion", "发现：\n    [严重] 空指针\n"},
	{"critical-marker-split-across-lines", "发现：\n    [严\n    重]\n"},
	{"completion-cheng", "做完没有：成\n"},
	{"completion-wan-cheng", "做完没有：完成\n"},
	{"completion-bu-fen", "做完没有：部分\n"},
	{"completion-bu-fen-wan-cheng", "做完没有：部分完成\n"},
	{"completion-mei-cheng", "做完没有：没成\n"},
	{"completion-mei-cheng-gong", "做完没有：没成功\n"},
	{"completion-zuo-wan-le", "做完没有：做完了\n"},
	{"completion-cha-bu-duo", "做完没有：差不多了\n"},
	{"completion-placeholder-with-real", "做完没有：成/部分/没成 实际部分\n"},
	{"completion-blank", "做完没有：\n"},
}

type mentionCase struct{ name, text, word string }

var mentionCases = []mentionCase{
	{"ascii-failure", "failure happened", "fail"},
	{"ascii-okapi", "okapi spotted", "ok"},
	{"ascii-ok-punct", "all ok.", "ok"},
	{"ascii-ok-fullwidth-bang", "OK！", "ok"},
	{"ascii-fail-colon", "fail: bad", "fail"},
	{"ascii-fail-plural", "fails", "fail"},
	{"ascii-fail-dot", "fail.", "fail"},
	{"ascii-fail-digit", "fail1", "fail"},
	{"ascii-fail-underscore", "fail_", "fail"},
	{"ascii-fail-bare", "fail", "fail"},
	{"ascii-cased", "FAIL!", "fail"},
	{"ascii-word-upper", "full", "FULL"},
	{"ascii-text-upper", "FULL", "full"},
	{"ascii-prefix-only", "ful", "full"},
	{"cjk-through", "测试通过了", "通过"},
	{"cjk-embedded", "x通过x", "通过"},
	{"cjk-case-irrelevant", "X通过", "通过"},
	{"cjk-mixed-with-ascii", "通过 fail 了", "fail"},
	{"empty-word", "anything", ""},
	{"empty-text", "", "ok"},
	{"both-empty", "", ""},
	{"re-i-long-s-guard", "fail\u017f", "fail"},
	{"re-i-kelvin-guard", "fail\u212a", "fail"},
	{"re-i-dotted-i-guard", "fail\u0130", "fail"},
	{"re-i-dotless-i-guard", "fail\u0131", "fail"},
	{"fold-s-matches-long-s", "\u017f", "s"},
	{"fold-i-matches-dotted-i", "\u0130", "i"},
	{"fold-k-matches-kelvin", "\u212a", "k"},
	{"no-multi-char-fold-sharp-s", "\u00df", "ss"},
	{"non-ascii-pattern-no-fold", "i", "\u0130"},
	{"dash-word", "a-b", "a-b"},
	{"dash-vs-underscore", "a_b", "a-b"},
	{"space-word", "a b", "a b"},
	{"double-space-word", "a  b", "a b"},
	{"dot-word", "a.b", "a.b"},
	{"dot-word-not-any", "axb", "a.b"},
	{"plus-word", "c++11", "c++"},
	{"paren-word", "(x)", "(x)"},
	{"pipe-word", "a|b", "a|b"},
	{"class-word", "[x]", "[x]"},
	{"backslash-then-letter", "a\\b", "\\"},
	{"backslash-then-space", "a\\ b", "\\"},
	{"dollar-then-space", "cost $ 5", "$"},
	{"newline-word", "a\nb", "a\nb"},
	{"digit-word", "v2.1", "v2"},
	{"emoji-neighbour", "fail\U0001f642", "fail"},
}

type truncateCase struct {
	name  string
	text  string
	limit *int // nil means "the owner default" (HANDBACK_LIMIT)
}

func intPtr(value int) *int { return &value }

var truncateCases = []truncateCase{
	{"short", "结论：过", nil},
	{"exact-limit", strings.Repeat("字", HandbackLimit), nil},
	{"over-limit", strings.Repeat("字", HandbackLimit+1), nil},
	{"way-over-limit", strings.Repeat("字", 9000), nil},
	{"ascii-over-limit", strings.Repeat("a", HandbackLimit+3), nil},
	{"astral-over-limit", strings.Repeat("\U0001f642", HandbackLimit+1), nil},
	{"marker-only-limit", "abcdefghijklmnopqrstuvwxyz", intPtr(16)},
	{"zero-limit", "abcdefghijklmnopqrstuvwxyz", intPtr(0)},
	{"small-limit", "abcdefghijklmnopqrstuvwxyz", intPtr(5)},
	{"negative-limit", "abcdefghijklmnopqrstuvwxyz", intPtr(-5)},
	{"large-limit", "abcdefghijklmnopqrstuvwxyz", intPtr(100)},
}

type indentCase struct{ name, line string }

var indentCases = []indentCase{
	{"none", "结论：过"},
	{"spaces", "    内容"},
	{"tab", "\t内容"},
	{"tab-then-space", "\t 内容"},
	{"space-then-tab", " \t内容"},
	{"mixed", "  \t\t 内容"},
	{"nbsp", "\u00a0 内容"},
	{"fullwidth-space", "\u3000内容"},
	{"empty", ""},
	{"only-spaces", "   "},
}

// splitlinesSampleTexts are the same fixtures as the probe's splitlines_samples,
// which the probe emits as code-point arrays (U+2028/U+2029/U+0085 would otherwise
// travel raw in UTF-8 and be re-escaped by Go's encoding/json).
var splitlinesSampleTexts = []string{
	"",
	"\n",
	"a\nb",
	"a\n",
	"a\r\nb",
	"a\rb",
	"a\x0bb\x0cc\x1cd\x1de\x1ef\u0085g\u2028h\u2029i",
	"a\x1fb",
	"a\U0001f642b",
}

var stripSamples = []string{
	"  结论：过  ",
	"\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f\u0085\u00a0\u1680\u2000\u202f\u205f\u3000x",
	"x\x1f\x1c\u3000\u00a0 ",
	"\u3000",
	"a b",
}

// ---------------------------------------------------------------------------------
// Pins
// ---------------------------------------------------------------------------------

func TestConstants(t *testing.T) {
	// Python-verified: the constants pin (COLUMNS order, both placeholders, the two
	// [严重] bracket forms, 4000/16 for R13).
	got := map[string]any{
		"COLUMNS":                Columns,
		"CONCLUSION_PLACEHOLDER": ConclusionPlaceholder,
		"COMPLETION_PLACEHOLDER": CompletionPlaceholder,
		"CRITICAL_MARKERS":       CriticalMarkers,
		"HANDBACK_LIMIT":         HandbackLimit,
		"HANDBACK_MARKER":        HandbackMarker,
		"HANDBACK_MARKER_LEN":    len([]rune(HandbackMarker)),
	}
	checkPin(t, "constants", got)
	// The marker must stay 16 code points: R13's slice offset (4000-16) depends on it.
	if got := len([]rune(HandbackMarker)); got != 16 {
		t.Fatalf("marker length must stay 16 code points, got %d", got)
	}
}

// TestProbeEnvironment pins the interpreter/platform the probe ran on, so the
// provenance of every other pin is checkable in-tree.
func TestProbeEnvironment(t *testing.T) {
	checkPin(t, "python", map[string]any{
		"version": "3.12.10", "platform": "win32", "os_name": "nt",
	})
}

// TestPyIsSpaceMatchesCPython pins the full 29-member CPython isspace set (which is
// also exactly what re's \s matches for a str operand).
func TestPyIsSpaceMatchesCPython(t *testing.T) {
	got := make([]any, 0, 32)
	for r := rune(0); r <= unicode.MaxRune; r++ {
		if pyIsSpace(r) {
			got = append(got, int(r))
		}
	}
	checkPin(t, "isspace-codepoints", got)
}

// TestPySplitLinesBoundariesMatchCPython pins every code point that str.splitlines()
// treats as a line boundary (U+001F is whitespace but not a boundary).
func TestPySplitLinesBoundariesMatchCPython(t *testing.T) {
	got := make([]any, 0, 16)
	for r := rune(0); r <= unicode.MaxRune; r++ {
		if len(pySplitLines("a"+string(r)+"b")) == 2 {
			got = append(got, int(r))
		}
	}
	checkPin(t, "splitlines-codepoints", got)
}

// TestPySplitLinesSamples pins the full split result for mixed/CRLF/trailing-boundary
// fixtures, with texts and parts as code-point arrays.
func TestPySplitLinesSamples(t *testing.T) {
	got := make([]any, 0, len(splitlinesSampleTexts))
	for _, text := range splitlinesSampleTexts {
		textPoints := make([]any, 0, len(text))
		for _, r := range text {
			textPoints = append(textPoints, int(r))
		}
		parts := pySplitLines(text)
		partPoints := make([]any, 0, len(parts))
		for _, part := range parts {
			points := make([]any, 0, len(part))
			for _, r := range part {
				points = append(points, int(r))
			}
			partPoints = append(partPoints, points)
		}
		got = append(got, []any{textPoints, partPoints})
	}
	checkPin(t, "splitlines-samples", got)
}

// TestPyStripSamples pins str.strip() over every whitespace family the owner may see.
func TestPyStripSamples(t *testing.T) {
	got := make([]any, 0, len(stripSamples))
	for _, text := range stripSamples {
		got = append(got, []any{text, pyStrip(text)})
	}
	checkPin(t, "strip-samples", got)
}

func TestIndent(t *testing.T) {
	// Python-verified: _indent counts spaces as 1 and tabs as 4 and stops on anything
	// else (so NBSP/U+3000 are NOT indentation).
	for _, tc := range indentCases {
		t.Run(tc.name, func(t *testing.T) {
			checkPin(t, "indent["+tc.name+"]", Indent(tc.line))
		})
	}
}

func TestReadColumns(t *testing.T) {
	// Python-verified: read_columns for every fixture.
	for _, tc := range columnCases {
		t.Run(tc.name, func(t *testing.T) {
			got := ReadColumns(tc.text)
			checkPin(t, "columns["+tc.name+"]", got)
		})
	}
}

func TestReviewColumns(t *testing.T) {
	// Python-verified: review_columns for every fixture.
	for _, tc := range columnCases {
		t.Run(tc.name, func(t *testing.T) {
			got := ReviewColumns(tc.text)
			checkPin(t, "review["+tc.name+"]", got.Projection())
		})
	}
}

func TestParseVerdict(t *testing.T) {
	// Python-verified: parse_verdict for every fixture.
	for _, tc := range columnCases {
		t.Run(tc.name, func(t *testing.T) {
			got := ParseVerdict(tc.text)
			checkPin(t, "verdict["+tc.name+"]", got.Projection())
		})
	}
}

func TestMentionsWord(t *testing.T) {
	// Python-verified: the 0x24df93dc word boundary, including the re.IGNORECASE
	// fold set {U+0130, U+0131, U+017F, U+212A} measured over the whole range.
	for _, tc := range mentionCases {
		t.Run(tc.name, func(t *testing.T) {
			checkPin(t, "mentions["+tc.name+"]", MentionsWord(tc.text, tc.word))
		})
	}
}

// truncateProjection mirrors the probe's pin shape: short results carry the text,
// long ones only the code-point length plus the 8-code-point head/tail.
func truncateProjection(result string) map[string]any {
	runes := []rune(result)
	if len(runes) <= 64 {
		return map[string]any{"len": len(runes), "text": result}
	}
	return map[string]any{
		"len":  len(runes),
		"head": string(runes[:8]),
		"tail": string(runes[len(runes)-8:]),
	}
}

func TestTruncateHandback(t *testing.T) {
	// Python-verified: R13 code-point slicing, including the negative-bound quirk for
	// limit < len(marker).
	for _, tc := range truncateCases {
		t.Run(tc.name, func(t *testing.T) {
			var result string
			if tc.limit == nil {
				result = TruncateHandback(tc.text)
			} else {
				result = TruncateHandbackTo(tc.text, *tc.limit)
			}
			checkPin(t, "truncate["+tc.name+"]", truncateProjection(result))
		})
	}
}

// ---------------------------------------------------------------------------------
// Contract tests (properties the pins imply, kept explicit for readers)
// ---------------------------------------------------------------------------------

// TestHandbackContract states R13 directly: a 9000-character handback comes back as
// exactly 4000 code points, 3984 kept characters plus the 16-code-point marker.
func TestHandbackContract(t *testing.T) {
	truncated := TruncateHandback(strings.Repeat("字", 9000))
	if got := len([]rune(truncated)); got != HandbackLimit {
		t.Fatalf("truncated length = %d, want %d", got, HandbackLimit)
	}
	if !strings.HasSuffix(truncated, HandbackMarker) {
		t.Fatalf("%q does not end with the marker", truncated)
	}
	kept := len([]rune(truncated)) - len([]rune(HandbackMarker))
	if got := string([]rune(truncated)[:kept]); got != strings.Repeat("字", 3984) {
		t.Fatalf("kept prefix mismatch: %d code points", len([]rune(got)))
	}
}

// TestVerdictInvariants checks the decision shape loop.py consumes: the reason is
// always one of the six owner strings, passing implies a written conclusion and no
// [严重], and a critical finding can never pass.
func TestVerdictInvariants(t *testing.T) {
	reasons := map[string]bool{
		reasonCritical:          true,
		reasonNoConclusion:      true,
		reasonNoConclusionFound: true,
		reasonNegative:          true,
		reasonPassed:            true,
		reasonUnclear:           true,
	}
	for _, tc := range columnCases {
		verdict := ParseVerdict(tc.text)
		if !reasons[verdict.Reason] {
			t.Fatalf("%s: unexpected reason %q", tc.name, verdict.Reason)
		}
		if verdict.Passed && (verdict.Conclusion == nil || verdict.Critical) {
			t.Fatalf("%s: passed without a written, non-critical conclusion", tc.name)
		}
		if verdict.Critical && verdict.Passed {
			t.Fatalf("%s: a [严重] finding must never pass", tc.name)
		}
		if verdict.Columns.Conclusion != verdict.Conclusion ||
			verdict.Columns.Completion != verdict.Completion ||
			len(verdict.Columns.Findings) != len(verdict.Findings) {
			t.Fatalf("%s: verdict projection diverges from its columns", tc.name)
		}
	}
}

// TestReadColumnsShape: only present columns appear, and every recognised header with
// no content maps to "" (Python's "".join([])), never to a missing key.
func TestReadColumnsShape(t *testing.T) {
	if got := ReadColumns(""); len(got) != 0 {
		t.Fatalf("empty reply must yield no columns, got %v", got)
	}
	columns := ReadColumns("结论：\n核到哪：x\n")
	if value, ok := columns["结论"]; !ok || value != "" {
		t.Fatalf(`header without content must be "", got %q (present=%v)`, value, ok)
	}
	if _, ok := columns["经验"]; ok {
		t.Fatalf("absent column must not appear in the map: %v", columns)
	}
}

// TestPinCoverage keeps the probe and the Go tables in sync: every pin must be
// exercised, and every table row must have a pin.
func TestPinCoverage(t *testing.T) {
	expected := map[string]bool{
		"python":                true,
		"constants":             true,
		"isspace-codepoints":    true,
		"splitlines-codepoints": true,
		"splitlines-samples":    true,
		"strip-samples":         true,
	}
	for _, tc := range indentCases {
		expected["indent["+tc.name+"]"] = true
	}
	for _, tc := range columnCases {
		expected["columns["+tc.name+"]"] = true
		expected["review["+tc.name+"]"] = true
		expected["verdict["+tc.name+"]"] = true
	}
	for _, tc := range mentionCases {
		expected["mentions["+tc.name+"]"] = true
	}
	for _, tc := range truncateCases {
		expected["truncate["+tc.name+"]"] = true
	}
	var notExercised, missingPin []string
	for name := range pins {
		if !expected[name] {
			notExercised = append(notExercised, name)
		}
	}
	for name := range expected {
		if _, ok := pins[name]; !ok {
			missingPin = append(missingPin, name)
		}
	}
	sort.Strings(notExercised)
	sort.Strings(missingPin)
	if len(notExercised) > 0 {
		t.Errorf("pins never exercised by the Go tables: %v", notExercised)
	}
	if len(missingPin) > 0 {
		t.Errorf("table rows without a Python pin: %v", missingPin)
	}
}
