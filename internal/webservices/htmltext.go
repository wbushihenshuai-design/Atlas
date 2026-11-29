package webservices

// HTML → text extraction: a step-by-step port of service.py _html_to_text plus a
// faithful port of CPython html.unescape (the owner calls it on both the title
// and the body).
//
// Residual notes:
//   - Python's re \s (Unicode) is mirrored by pySpaceRE/isPySpace: unicode.IsSpace
//     PLUS U+001C..U+001F, which Python counts as whitespace and Go does not.
//     shlex/shlex-free here; internal/toolslogic documents the same set.
//   - `<script|style|noscript ...>.*?</name>` backreferences are unsupported by
//     RE2, so stripScriptStyle reproduces the (?is) engine's decisions directly:
//     the tag name must follow "<" immediately (a name PREFIX matches, e.g.
//     "<scriptx>" opens the region), the open tag ends at the first ">", and the
//     region ends at the first "</name>" with the same case-insensitive name
//     (unterminated regions are left for the tag stripper, like the regex engine
//     failing to match at that position).
//   - Python re.I folds U+017F (LATIN SMALL LETTER LONG S) onto "s" for the ASCII
//     pattern letters we care about; matchFoldAt mirrors that single simple-fold
//     exception (verified against CPython: "charſet=utf8" matches the pattern).

import (
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"
)

var (
	// (?is)<title[^>]*>(.*?)</title>
	titleRE = regexp.MustCompile(`(?is)<title[^>]*>(.*?)</title>`)
	// (?s)<[^>]+>
	tagRE = regexp.MustCompile(`<[^>]+>`)
	// Python re \s+ over str: isspace() characters.
	pySpaceRE = regexp.MustCompile("[" + pySpaceClass + "]+")
)

// pySpaceClass is the bracketed character-class body for Python's \s (Go's regexp
// syntax spells the astral-capable escapes \x{...}).
const pySpaceClass = `\x09-\x0d\x1c-\x1f\x20\x85\xa0\x{1680}\x{2000}-\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}`

// isPySpace mirrors Python str.isspace().
func isPySpace(r rune) bool {
	return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f)
}

// pyStrip mirrors str.strip() with no arguments.
func pyStrip(s string) string { return strings.TrimFunc(s, isPySpace) }

// collapseSpace mirrors _WS.sub(" ", s).
func collapseSpace(s string) string { return pySpaceRE.ReplaceAllString(s, " ") }

// HTMLToText mirrors _html_to_text: it returns (title, body, truncated) where the
// body is truncated to maxChars CODE POINTS. maxChars < 0 mirrors Python's
// negative slice (drop from the end).
func HTMLToText(raw []byte, contentType string, maxChars int) (title, content string, truncated bool) {
	charset := charsetOf(contentType)
	if charset == "" {
		charset = "utf-8"
	}
	text, _ := decodeCharset(raw, charset)
	if m := titleRE.FindStringSubmatch(text); m != nil {
		title = pyStrip(collapseSpace(Unescape(m[1])))
	}
	body := stripScriptStyle(text)
	body = tagRE.ReplaceAllString(body, " ")
	body = Unescape(body)
	body = pyStrip(collapseSpace(body))
	total := utf8.RuneCountInString(body)
	if maxChars < 0 {
		keep := total + maxChars
		if keep < 0 {
			keep = 0
		}
		return title, string([]rune(body)[:keep]), total > 0
	}
	if total > maxChars {
		return title, string([]rune(body)[:maxChars]), true
	}
	return title, body, false
}

// stripScriptStyle mirrors _SCRIPT_STYLE.sub(" ", text) for
// (?is)<(script|style|noscript)[^>]*>.*?</\1>.
func stripScriptStyle(text string) string {
	var sb strings.Builder
	i := 0
	for i < len(text) {
		if text[i] != '<' {
			sb.WriteByte(text[i])
			i++
			continue
		}
		if _, openEnd, ok := matchOpenTag(text, i); ok {
			if closeEnd, found := findClosingTag(text, openEnd); found {
				sb.WriteByte(' ')
				i = closeEnd
				continue
			}
		}
		sb.WriteByte(text[i])
		i++
	}
	return sb.String()
}

var tagNames = []string{"script", "style", "noscript"}

// matchOpenTag matches `<name[^>]*>` at text[i] (text[i] == '<'), returning the
// name and the offset just past the '>'.
func matchOpenTag(text string, i int) (name string, end int, ok bool) {
	rest := text[i+1:]
	for _, candidate := range tagNames {
		if n, ok := matchFoldAt(rest, candidate); ok {
			gt := strings.IndexByte(rest[n:], '>')
			if gt < 0 {
				return "", 0, false
			}
			return candidate, i + 1 + n + gt + 1, true
		}
	}
	return "", 0, false
}

// findClosingTag finds the first `</name>` (case-insensitive, any of tagNames)
// after from, returning the offset just past the '>'.
func findClosingTag(text string, from int) (int, bool) {
	for j := from; j < len(text); j++ {
		if text[j] != '<' || j+1 >= len(text) || text[j+1] != '/' {
			continue
		}
		rest := text[j+2:]
		for _, candidate := range tagNames {
			if n, ok := matchFoldAt(rest, candidate); ok {
				if j+2+n < len(text) && text[j+2+n] == '>' {
					return j + 2 + n + 1, true
				}
			}
		}
	}
	return 0, false
}

// matchFoldAt reports whether s starts with pattern under Python re.I folding,
// returning the number of BYTES consumed in s (which may differ from len(pattern)
// when the match uses a multi-byte simple-fold equivalent such as U+017F).
func matchFoldAt(s, pattern string) (int, bool) {
	offset := 0
	for _, want := range pattern {
		if offset >= len(s) {
			return 0, false
		}
		got, size := utf8.DecodeRuneInString(s[offset:])
		if foldLower(got) != foldLower(want) {
			return 0, false
		}
		offset += size
	}
	return offset, true
}

// foldLower mirrors the simple case fold CPython's re.IGNORECASE applies to str
// literals for the ASCII pattern letters used here: unicode.ToLower plus the
// LONG S simple fold (U+017F → "s").
func foldLower(r rune) rune {
	if r == 0x17f {
		return 's'
	}
	return unicode.ToLower(r)
}

// charrefPattern matches CPython's
// r"&(#[0-9]+;?|#[xX][0-9a-fA-F]+;?|[^\t\n\f <&#;]{1,32};?)".
type charref struct {
	end   int    // offset just past the matched reference text (after "&")
	group string // group(1)
	ok    bool
}

func matchCharref(s string, amp int) charref {
	rest := s[amp+1:]
	if len(rest) >= 2 && rest[0] == '#' && rest[1] >= '0' && rest[1] <= '9' {
		j := 1
		for j < len(rest) && rest[j] >= '0' && rest[j] <= '9' {
			j++
		}
		if j < len(rest) && rest[j] == ';' {
			j++
		}
		return charref{end: amp + 1 + j, group: rest[:j], ok: true}
	}
	if len(rest) >= 3 && rest[0] == '#' && (rest[1] == 'x' || rest[1] == 'X') && isHex(rest[2]) {
		j := 2
		for j < len(rest) && isHex(rest[j]) {
			j++
		}
		if j < len(rest) && rest[j] == ';' {
			j++
		}
		return charref{end: amp + 1 + j, group: rest[:j], ok: true}
	}
	j := 0
	chars := 0
	for j < len(rest) && chars < 32 {
		c := rest[j]
		if c == '\t' || c == '\n' || c == '\f' || c == ' ' || c == '<' || c == '&' || c == '#' || c == ';' {
			break
		}
		_, size := utf8.DecodeRuneInString(rest[j:])
		j += size
		chars++
	}
	if chars == 0 {
		return charref{}
	}
	if j < len(rest) && rest[j] == ';' {
		j++
	}
	return charref{end: amp + 1 + j, group: rest[:j], ok: true}
}

func isHex(c byte) bool {
	return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F')
}

// Unescape mirrors CPython html.unescape (see the module comment).
func Unescape(s string) string {
	if !strings.Contains(s, "&") {
		return s
	}
	var sb strings.Builder
	sb.Grow(len(s))
	for i := 0; i < len(s); i++ {
		if s[i] != '&' {
			sb.WriteByte(s[i])
			continue
		}
		m := matchCharref(s, i)
		if !m.ok {
			sb.WriteByte('&')
			continue
		}
		sb.WriteString(replaceCharref(m.group))
		i = m.end - 1
	}
	return sb.String()
}

// replaceCharref mirrors html._replace_charref.
func replaceCharref(ref string) string {
	if ref[0] == '#' {
		digits := ref[1:]
		base := 10
		if len(ref) > 1 && (ref[1] == 'x' || ref[1] == 'X') {
			digits = ref[2:]
			base = 16
		}
		digits = strings.TrimRight(digits, ";")
		num, fits := parseHugeInt(digits, base)
		if fits {
			if v, ok := invalidCharrefs[uint32(num)]; ok {
				return v
			}
		}
		if !fits || num > 0x10ffff || (num >= 0xd800 && num <= 0xdfff) {
			return "\ufffd"
		}
		if invalidCodepoints[uint32(num)] {
			return ""
		}
		return string(rune(num))
	}
	if v, ok := html5Entities[ref]; ok {
		return v
	}
	for x := len(ref) - 1; x > 1; x-- {
		if v, ok := html5Entities[ref[:x]]; ok {
			return v + ref[x:]
		}
	}
	return "&" + ref
}

// parseHugeInt mirrors int(digits[, base]) for the reference grammar: digits is a
// non-empty run of decimal or hex digits. fits reports whether the value is
// representable in uint64 (values beyond that are > U+10FFFF anyway).
func parseHugeInt(digits string, base int) (uint64, bool) {
	trimmed := strings.TrimLeft(digits, "0")
	if trimmed == "" {
		return 0, true
	}
	var value uint64
	for i := 0; i < len(trimmed); i++ {
		d, ok := digitValue(trimmed[i], base)
		if !ok { // unreachable for the grammar; treat like an overflow
			return 0, false
		}
		if value > (1<<64-1-uint64(d))/uint64(base) {
			return 0, false
		}
		value = value*uint64(base) + uint64(d)
	}
	return value, true
}

func digitValue(c byte, base int) (int, bool) {
	switch {
	case c >= '0' && c <= '9':
		return int(c - '0'), true
	case base == 16 && c >= 'a' && c <= 'f':
		return int(c-'a') + 10, true
	case base == 16 && c >= 'A' && c <= 'F':
		return int(c-'A') + 10, true
	}
	return 0, false
}
