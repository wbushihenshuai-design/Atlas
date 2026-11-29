// CPython string primitives that services/employees/review.py depends on.
//
// review.py is small but leans on four pieces of CPython string semantics that
// Go's stdlib does not match exactly; each one is mirrored here and pinned
// against the REAL CPython 3.12.10 behaviour by testdata/probe_employeesreview.py
// (see the isspace/splitlines/strip pins and the mentions_word folding pins).
//
//  1. str.isspace() — and, for a str operand, exactly the same set as re's `\s`.
//     The set has 29 members and includes U+001C..U+001F, U+0085, U+00A0 and the
//     U+2000..U+200A block. Go's unicode.IsSpace / strings.TrimSpace differ:
//     they omit U+001C..U+001F (and so would silently keep those separators).
//  2. str.strip() — strips every leading/trailing isspace code point.
//  3. str.splitlines() — splits on \n, \r, \r\n, \v, \f, U+001C..U+001E, U+0085,
//     U+2028 and U+2029 only. Notably U+001F is NOT a line boundary (it is
//     whitespace though), and a trailing line break adds no empty final line.
//  4. re.IGNORECASE for a str pattern: CPython folds with the Unicode *simple*
//     lowercase mapping, so a pattern character also matches the four code
//     points whose simple lowercase lands on 'i'/'s'/'k' (U+0130, U+0131, U+017F,
//     U+212A). Full-range scan in the probe confirms those are the only extras.
//     Because only the ASCII-word branch of mentions_word uses this, the
//     restricted fold table below is complete for the owner's behaviour.

package employeesreview

import (
	"strings"
	"unicode/utf8"
)

// pyIsSpace mirrors CPython's str.isspace() (== re's `\s` for str operands).
func pyIsSpace(r rune) bool {
	switch r {
	case '\t', '\n', '\v', '\f', '\r', ' ', 0x85, 0xA0, 0x1680,
		0x2028, 0x2029, 0x202F, 0x205F, 0x3000:
		return true
	}
	return (r >= 0x1C && r <= 0x1F) || (r >= 0x2000 && r <= 0x200A)
}

// pyStrip mirrors str.strip().
func pyStrip(s string) string { return strings.TrimFunc(s, pyIsSpace) }

// pySplitLines mirrors str.splitlines(). It returns nil for the empty string
// (Python's "".splitlines() == []).
func pySplitLines(s string) []string {
	if s == "" {
		return nil
	}
	var out []string
	start := 0
	for i := 0; i < len(s); {
		c := s[i]
		if c < utf8.RuneSelf {
			switch c {
			case '\r':
				out = append(out, s[start:i])
				if i+1 < len(s) && s[i+1] == '\n' {
					i++
				}
				i++
				start = i
			case '\n', '\v', '\f', 0x1C, 0x1D, 0x1E:
				out = append(out, s[start:i])
				i++
				start = i
			default:
				i++
			}
			continue
		}
		r, size := utf8.DecodeRuneInString(s[i:])
		if r == 0x85 || r == 0x2028 || r == 0x2029 {
			out = append(out, s[start:i])
			i += size
			start = i
			continue
		}
		i += size
	}
	if start < len(s) {
		out = append(out, s[start:])
	}
	return out
}

// pySimpleLower mirrors the Unicode *simple* lowercase mapping restricted to the
// code points that can matter for an ASCII pattern under re.IGNORECASE: the ASCII
// range plus the four code points whose simple lowercase is an ASCII letter.
func pySimpleLower(c rune) rune {
	switch c {
	case 0x130, 0x131: // LATIN CAPITAL/SMALL LETTER I WITH DOT ABOVE / DOTLESS I
		return 'i'
	case 0x17F: // LATIN SMALL LETTER LONG S
		return 's'
	case 0x212A: // KELVIN SIGN
		return 'k'
	}
	if c >= 'A' && c <= 'Z' {
		return c + 32
	}
	return c
}

// reILiteralMatch reports whether text rune c matches ASCII pattern rune p under
// re.IGNORECASE (CPython simple-case folding).
func reILiteralMatch(c, p rune) bool { return pySimpleLower(c) == pySimpleLower(p) }

// reIASCIILetter reports whether c is matched by the class [A-Za-z] under
// re.IGNORECASE -- i.e. whether it blocks the owner's (?![A-Za-z]) boundary.
func reIASCIILetter(c rune) bool {
	l := pySimpleLower(c)
	return l >= 'a' && l <= 'z'
}
