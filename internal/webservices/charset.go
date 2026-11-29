package webservices

// Charset decisions and decoding for the owner's
// `raw.decode(charset, errors="replace")` path.
//
// The pure decisions mirrored here:
//   - `charset=([\w-]+)` extraction (case-insensitive; see matchFoldAt).
//   - CPython codec-name normalization (encodings.normalize_encoding: one "_" per
//     punctuation run, "." kept, then a case-insensitive alias lookup) over the
//     single-byte/UTF-8 codecs this port implements. testdata/gen_tables.py
//     generates charsetAliases from CPython itself and only keeps names that
//     CPython resolves to one of those canonical codecs (so a name Python rejects
//     is rejected here too: LookupError → utf-8 fallback, exactly like the
//     owner's except clause).
//   - The codecs themselves: utf-8 (CPython's maximal-subpart replacement rule,
//     NOT Go's per-run strings.ToValidUTF8), ascii, iso-8859-1/latin-1, cp1252 and
//     iso-8859-15 (the latter two generated from CPython's own decoders).
//
// Divergence: a charset CPython knows but this port does not implement (gbk,
// shift_jis, utf-16, …) takes the utf-8 fallback here. That is a declared
// coverage limitation, not a silent approximation; the probe keeps one such case
// out of the pinned set (see htmlToTextUnsupported in pins_test.go).

import (
	"strings"
	"unicode"
	"unicode/utf8"
)

// charsetOf mirrors re.search(r"charset=([\w-]+)", contentType, re.I).
func charsetOf(contentType string) string {
	for i := 0; i < len(contentType); {
		if contentType[i] == 'c' || contentType[i] == 'C' || contentType[i] >= 0x80 {
			if n, ok := matchFoldAt(contentType[i:], "charset="); ok {
				start := i + n
				j := start
				for j < len(contentType) {
					r, size := utf8.DecodeRuneInString(contentType[j:])
					if !isPyWordRune(r) && r != '-' {
						break
					}
					j += size
				}
				if j > start {
					return contentType[start:j]
				}
			}
		}
		_, size := utf8.DecodeRuneInString(contentType[i:])
		if size == 0 {
			break
		}
		i += size
	}
	return ""
}

// isPyWordRune mirrors Python's \w for str: Py_UNICODE_ISALNUM (categories L*, N*)
// plus "_".
func isPyWordRune(r rune) bool {
	return unicode.IsLetter(r) || unicode.IsNumber(r) || r == '_'
}

// isPyAlnum mirrors str.isalnum() (used by normalize_encoding).
func isPyAlnum(r rune) bool { return unicode.IsLetter(r) || unicode.IsNumber(r) }

// normalizeEncoding mirrors encodings.normalize_encoding.
func normalizeEncoding(name string) string {
	var out []rune
	punct := false
	for _, r := range name {
		if isPyAlnum(r) || r == '.' {
			if punct && len(out) > 0 {
				out = append(out, '_')
			}
			out = append(out, r)
			punct = false
			continue
		}
		punct = true
	}
	return string(out)
}

// Codec ids used by lookupCharset.
const (
	codecUTF8      = "utf-8"
	codecASCII     = "ascii"
	codecLatin1    = "latin-1"
	codecCP1252    = "cp1252"
	codecISO885915 = "iso8859-15"
)

// lookupCharset resolves a content-type charset name to one of the implemented
// codecs, or "" when CPython would raise LookupError for it (the owner then falls
// back to utf-8).
func lookupCharset(charset string) string {
	key := strings.ToLower(normalizeEncoding(charset))
	return charsetAliases[key]
}

// decodeCharset mirrors raw.decode(charset, errors="replace") + the owner's
// LookupError fallback. resolved reports whether the charset was recognised; an
// unresolved charset decodes as utf-8, exactly like the owner's except branch.
func decodeCharset(raw []byte, charset string) (text string, resolved bool) {
	switch lookupCharset(charset) {
	case codecUTF8:
		return DecodeUTF8Replace(raw), true
	case codecASCII:
		var sb strings.Builder
		sb.Grow(len(raw))
		for _, b := range raw {
			if b < 0x80 {
				sb.WriteByte(b)
			} else {
				sb.WriteRune(0xfffd)
			}
		}
		return sb.String(), true
	case codecLatin1:
		var sb strings.Builder
		sb.Grow(len(raw))
		for _, b := range raw {
			sb.WriteRune(rune(b))
		}
		return sb.String(), true
	case codecCP1252:
		return decodeSingleByte(raw, &cp1252Table), true
	case codecISO885915:
		return decodeSingleByte(raw, &iso885915Table), true
	}
	return DecodeUTF8Replace(raw), false
}

func decodeSingleByte(raw []byte, table *[256]rune) string {
	var sb strings.Builder
	sb.Grow(len(raw))
	for _, b := range raw {
		sb.WriteRune(table[b])
	}
	return sb.String()
}

// DecodeUTF8Replace mirrors bytes.decode("utf-8", errors="replace"): one U+FFFD
// per ill-formed subsequence, consuming the maximal subpart (Unicode 3.9 / CPython
// behaviour). Go's strings.ToValidUTF8 collapses a whole invalid RUN into a single
// replacement, so it cannot be used here (pinned by the "fffe" case: two U+FFFD).
func DecodeUTF8Replace(b []byte) string {
	if len(b) == 0 {
		return ""
	}
	var sb strings.Builder
	sb.Grow(len(b))
	i := 0
	for i < len(b) {
		c := b[i]
		if c < 0x80 {
			sb.WriteByte(c)
			i++
			continue
		}
		need := 0
		lo, hi := byte(0x80), byte(0xbf)
		switch {
		case c >= 0xc2 && c <= 0xdf:
			need = 2
		case c == 0xe0:
			need, lo = 3, 0xa0
		case c >= 0xe1 && c <= 0xec:
			need = 3
		case c == 0xed:
			need, hi = 3, 0x9f
		case c >= 0xee && c <= 0xef:
			need = 3
		case c == 0xf0:
			need, lo = 4, 0x90
		case c >= 0xf1 && c <= 0xf3:
			need = 4
		case c == 0xf4:
			need, hi = 4, 0x8f
		default:
			// 0x80..0xC1 and 0xF5..0xFF can never start a sequence.
			sb.WriteRune(0xfffd)
			i++
			continue
		}
		j := i + 1
		ok := true
		for k := 1; k < need; k++ {
			if j >= len(b) {
				ok = false
				break
			}
			cb := b[j]
			if k == 1 {
				if cb < lo || cb > hi {
					ok = false
					break
				}
			} else if cb < 0x80 || cb > 0xbf {
				ok = false
				break
			}
			j++
		}
		if ok {
			sb.Write(b[i:j])
			i = j
			continue
		}
		sb.WriteRune(0xfffd)
		i = j
	}
	return sb.String()
}
