package modelstream

// CPython-compatible JSON handling for provider data frames.
//
// services/model/openai_stream.py parses each SSE `data:` payload with
// json.loads (CPython's C scanner, strict=True, allow_nan default) and
// re-serializes gateway events with json.dumps(ensure_ascii=False) (DEFAULT
// separators, i.e. ", " and ": ") inside service._event. Both directions are
// observable in the frozen SSE bytes, so this file mirrors them:
//
//   - Decode mirrors json.loads acceptance AND its JSONDecodeError texts
//     ("Expecting value", "Expecting ',' delimiter", ..., each rendered as
//     "msg: line L column C (char P)"). NaN/Infinity/-Infinity literals are
//     accepted (CPython default), duplicate keys keep the FIRST position with
//     the LAST value (dict.update semantics), and integers beyond int64 stay
//     exact (*big.Int) because Python ints are arbitrary precision.
//   - Encode mirrors json.dumps(v, ensure_ascii=False) with default separators,
//     including repr(float) formatting and the non-standard NaN/Infinity
//     literals.
//   - PyStr/PyRepr mirror str()/repr() for the gateway error text
//     (`str(frame["error"])` and `f"{name}"`).
//
// Known divergences (documented, not silently "fixed"):
//   - SyntaxError positions are BYTE offsets; CPython reports CHARACTER
//     offsets, so a malformed frame containing non-ASCII before the offending
//     byte reports a different column (all pinned cases are ASCII).
//   - A lone surrogate escape (\ud800) is accepted like CPython but stored as
//     WTF-8 (Go strings cannot hold a surrogate); Encode/PyStr re-emit the
//     \uXXXX escape. CPython keeps the surrogate in the str, which cannot be
//     UTF-8 encoded at all.
//   - Invalid UTF-8 in a decoded string is an Encode error (CPython raises
//     UnicodeEncodeError); frames from HTTP are always valid UTF-8.

import (
	"errors"
	"fmt"
	"math"
	"math/big"
	"strconv"
	"strings"
	"unicode/utf8"
)

// Field is one key/value pair of an insertion-ordered JSON object.
type Field struct {
	Key   string
	Value any
}

// Obj is an insertion-ordered JSON object (a Python dict). Python dict key
// order is the construction order, and the gateway's SSE bytes depend on it.
//
// Supported Value types: nil, bool, string, int64, *big.Int, float64, Obj,
// []any.
type Obj []Field

// Get returns the value stored under key.
func (o Obj) Get(key string) (any, bool) {
	for _, field := range o {
		if field.Key == key {
			return field.Value, true
		}
	}
	return nil, false
}

// Set returns a copy of o with key set to value: an existing key keeps its
// position (Python dict update), a new key is appended.
func (o Obj) Set(key string, value any) Obj {
	out := make(Obj, len(o), len(o)+1)
	copy(out, o)
	for i := range out {
		if out[i].Key == key {
			out[i].Value = value
			return out
		}
	}
	return append(out, Field{Key: key, Value: value})
}

// Keys lists the keys in order.
func (o Obj) Keys() []string {
	out := make([]string, len(o))
	for i, field := range o {
		out[i] = field.Key
	}
	return out
}

// Clone returns a shallow copy.
func (o Obj) Clone() Obj {
	out := make(Obj, len(o))
	copy(out, o)
	return out
}

// SyntaxError mirrors json.JSONDecodeError: Message, Line, Column, Pos.
type SyntaxError struct {
	Message string
	Line    int
	Column  int
	Pos     int
}

// Error renders exactly like CPython's JSONDecodeError.__str__.
func (e *SyntaxError) Error() string {
	return fmt.Sprintf("%s: line %d column %d (char %d)", e.Message, e.Line, e.Column, e.Pos)
}

// DecodeJSON mirrors CPython json.loads(text) (C scanner, strict=True).
func DecodeJSON(text string) (any, error) {
	decoder := &jsonDecoder{text: text}
	pos := decoder.skipWhitespace(0)
	if pos >= len(text) {
		return nil, decoder.syntaxError("Expecting value", pos)
	}
	value, end, err := decoder.scanOnce(pos)
	if err != nil {
		return nil, err
	}
	end = decoder.skipWhitespace(end)
	if end != len(text) {
		return nil, decoder.syntaxError("Extra data", end)
	}
	return value, nil
}

type jsonDecoder struct{ text string }

func (d *jsonDecoder) syntaxError(message string, pos int) *SyntaxError {
	if pos > len(d.text) {
		pos = len(d.text)
	}
	line := 1
	lineStart := 0
	for i := 0; i < pos; i++ {
		if d.text[i] == '\n' {
			line++
			lineStart = i + 1
		}
	}
	return &SyntaxError{Message: message, Line: line, Column: pos - lineStart + 1, Pos: pos}
}

func (d *jsonDecoder) skipWhitespace(pos int) int {
	for pos < len(d.text) {
		switch d.text[pos] {
		case ' ', '\t', '\n', '\r':
			pos++
		default:
			return pos
		}
	}
	return pos
}

// scanOnce mirrors _json.scan_once: it decodes one value starting at pos and
// returns the value plus the index just past it.
func (d *jsonDecoder) scanOnce(pos int) (any, int, error) {
	if pos >= len(d.text) {
		return nil, 0, d.syntaxError("Expecting value", pos)
	}
	switch ch := d.text[pos]; {
	case ch == '"':
		value, end, err := d.scanString(pos)
		return value, end, err
	case ch == '{':
		return d.scanObject(pos)
	case ch == '[':
		return d.scanArray(pos)
	case ch == 'n' && strings.HasPrefix(d.text[pos:], "null"):
		return nil, pos + 4, nil
	case ch == 't' && strings.HasPrefix(d.text[pos:], "true"):
		return true, pos + 4, nil
	case ch == 'f' && strings.HasPrefix(d.text[pos:], "false"):
		return false, pos + 5, nil
	case ch == 'N' && strings.HasPrefix(d.text[pos:], "NaN"):
		return math.NaN(), pos + 3, nil
	case ch == 'I' && strings.HasPrefix(d.text[pos:], "Infinity"):
		return math.Inf(1), pos + 8, nil
	case ch == '-' && strings.HasPrefix(d.text[pos:], "-Infinity"):
		return math.Inf(-1), pos + 9, nil
	case ch == '-' || (ch >= '0' && ch <= '9'):
		return d.scanNumber(pos)
	}
	return nil, 0, d.syntaxError("Expecting value", pos)
}

func isDigit(c byte) bool { return c >= '0' && c <= '9' }

// scanNumber mirrors _json.match_number: '-'? ('0' | [1-9][0-9]*) ('.' [0-9]+)?
// ([eE] [+-]? [0-9]+)?. A malformed numeric prefix is not an error — the number
// simply ends there and the caller reports Extra data / a missing delimiter
// exactly like CPython ("1." → Extra data at '.').
func (d *jsonDecoder) scanNumber(start int) (any, int, error) {
	pos := start
	if pos < len(d.text) && d.text[pos] == '-' {
		pos++
	}
	if pos >= len(d.text) {
		return nil, 0, d.syntaxError("Expecting value", start)
	}
	if d.text[pos] == '0' {
		pos++
	} else if d.text[pos] >= '1' && d.text[pos] <= '9' {
		for pos < len(d.text) && isDigit(d.text[pos]) {
			pos++
		}
	} else {
		return nil, 0, d.syntaxError("Expecting value", start)
	}
	isFloat := false
	if pos < len(d.text) && d.text[pos] == '.' && pos+1 < len(d.text) && isDigit(d.text[pos+1]) {
		pos += 2
		for pos < len(d.text) && isDigit(d.text[pos]) {
			pos++
		}
		isFloat = true
	}
	if pos < len(d.text) && (d.text[pos] == 'e' || d.text[pos] == 'E') {
		exponent := pos + 1
		if exponent < len(d.text) && (d.text[exponent] == '+' || d.text[exponent] == '-') {
			exponent++
		}
		if exponent < len(d.text) && isDigit(d.text[exponent]) {
			pos = exponent
			for pos < len(d.text) && isDigit(d.text[pos]) {
				pos++
			}
			isFloat = true
		}
	}
	text := d.text[start:pos]
	if isFloat {
		value, err := strconv.ParseFloat(text, 64)
		if err != nil {
			// Range errors yield ±Inf / 0 exactly like float(); syntax cannot
			// occur because the grammar above is a strict subset.
			var numberError *strconv.NumError
			if errors.As(err, &numberError) && numberError.Err == strconv.ErrRange {
				return value, pos, nil
			}
			return nil, 0, d.syntaxError("Expecting value", start)
		}
		return value, pos, nil
	}
	if intValue, err := strconv.ParseInt(text, 10, 64); err == nil {
		return intValue, pos, nil
	}
	bigValue, ok := new(big.Int).SetString(text, 10)
	if !ok {
		return nil, 0, d.syntaxError("Expecting value", start)
	}
	return bigValue, pos, nil
}

// scanString mirrors _json.scanstring(str, strict=True): pos must point at the
// opening quote. Escape errors are reported at the backslash (Invalid \escape)
// or at the 'u' (Invalid \uXXXX escape), and an unterminated string is
// reported at the opening quote — the CPython positions are pinned.
func (d *jsonDecoder) scanString(start int) (string, int, error) {
	pos := start + 1
	var sb strings.Builder
	for {
		if pos >= len(d.text) {
			return "", 0, d.syntaxError("Unterminated string starting at", start)
		}
		ch := d.text[pos]
		switch {
		case ch == '"':
			return sb.String(), pos + 1, nil
		case ch == '\\':
			backslash := pos
			pos++
			if pos >= len(d.text) {
				return "", 0, d.syntaxError("Unterminated string starting at", start)
			}
			switch d.text[pos] {
			case '"':
				sb.WriteByte('"')
				pos++
			case '\\':
				sb.WriteByte('\\')
				pos++
			case '/':
				sb.WriteByte('/')
				pos++
			case 'b':
				sb.WriteByte('\b')
				pos++
			case 'f':
				sb.WriteByte('\f')
				pos++
			case 'n':
				sb.WriteByte('\n')
				pos++
			case 'r':
				sb.WriteByte('\r')
				pos++
			case 't':
				sb.WriteByte('\t')
				pos++
			case 'u':
				code, next, ok := d.scanHex4(pos + 1)
				if !ok {
					return "", 0, d.syntaxError(`Invalid \uXXXX escape`, backslash+1)
				}
				pos = next
				if code >= 0xD800 && code <= 0xDBFF {
					// A high surrogate combines with a following low one; a lone
					// surrogate stays as-is (CPython allows it).
					if low, lowEnd, ok := d.scanLowSurrogate(pos); ok {
						sb.WriteString(string(rune(0x10000 + (code-0xD800)<<10 + (low - 0xDC00))))
						pos = lowEnd
						continue
					}
					sb.WriteString(wtf8String(rune(code)))
					continue
				}
				if code >= 0xDC00 && code <= 0xDFFF {
					sb.WriteString(wtf8String(rune(code)))
					continue
				}
				sb.WriteString(string(rune(code)))
			default:
				return "", 0, d.syntaxError(`Invalid \escape`, backslash)
			}
		case ch < 0x20:
			return "", 0, d.syntaxError("Invalid control character at", pos)
		default:
			sb.WriteByte(ch)
			pos++
		}
	}
}

// scanHex4 reads exactly four hex digits at pos.
func (d *jsonDecoder) scanHex4(pos int) (int, int, bool) {
	if pos+4 > len(d.text) {
		return 0, 0, false
	}
	value := 0
	for i := 0; i < 4; i++ {
		digit, ok := hexValue(d.text[pos+i])
		if !ok {
			return 0, 0, false
		}
		value = value<<4 | digit
	}
	return value, pos + 4, true
}

// scanLowSurrogate reads a trailing "\uDC00..\uDFFF" escape at pos.
func (d *jsonDecoder) scanLowSurrogate(pos int) (int, int, bool) {
	if pos+2 > len(d.text) || d.text[pos] != '\\' || d.text[pos+1] != 'u' {
		return 0, 0, false
	}
	code, end, ok := d.scanHex4(pos + 2)
	if !ok || code < 0xDC00 || code > 0xDFFF {
		return 0, 0, false
	}
	return code, end, true
}

func hexValue(c byte) (int, bool) {
	switch {
	case c >= '0' && c <= '9':
		return int(c - '0'), true
	case c >= 'a' && c <= 'f':
		return int(c-'a') + 10, true
	case c >= 'A' && c <= 'F':
		return int(c-'A') + 10, true
	}
	return 0, false
}

// wtf8String encodes a surrogate code point as its 3-byte CESU-8/WTF-8 form so
// the code point survives round-tripping (Go has no surrogate runes).
func wtf8String(code rune) string {
	return string([]byte{byte(0xE0 | code>>12), byte(0x80 | (code>>6)&0x3F), byte(0x80 | code&0x3F)})
}

func (d *jsonDecoder) scanObject(start int) (any, int, error) {
	pos := d.skipWhitespace(start + 1)
	object := Obj{}
	if pos < len(d.text) && d.text[pos] == '}' {
		return object, pos + 1, nil
	}
	for {
		if pos >= len(d.text) || d.text[pos] != '"' {
			return nil, 0, d.syntaxError("Expecting property name enclosed in double quotes", pos)
		}
		key, end, err := d.scanString(pos)
		if err != nil {
			return nil, 0, err
		}
		pos = d.skipWhitespace(end)
		if pos >= len(d.text) || d.text[pos] != ':' {
			return nil, 0, d.syntaxError("Expecting ':' delimiter", pos)
		}
		pos = d.skipWhitespace(pos + 1)
		if pos >= len(d.text) {
			return nil, 0, d.syntaxError("Expecting value", pos)
		}
		value, end, err := d.scanOnce(pos)
		if err != nil {
			return nil, 0, err
		}
		pos = d.skipWhitespace(end)
		object = object.Set(key, value)
		if pos < len(d.text) && d.text[pos] == '}' {
			return object, pos + 1, nil
		}
		if pos >= len(d.text) || d.text[pos] != ',' {
			return nil, 0, d.syntaxError("Expecting ',' delimiter", pos)
		}
		pos = d.skipWhitespace(pos + 1)
	}
}

func (d *jsonDecoder) scanArray(start int) (any, int, error) {
	pos := d.skipWhitespace(start + 1)
	list := []any{}
	if pos < len(d.text) && d.text[pos] == ']' {
		return list, pos + 1, nil
	}
	for {
		if pos >= len(d.text) {
			return nil, 0, d.syntaxError("Expecting value", pos)
		}
		value, end, err := d.scanOnce(pos)
		if err != nil {
			return nil, 0, err
		}
		list = append(list, value)
		pos = d.skipWhitespace(end)
		if pos < len(d.text) && d.text[pos] == ']' {
			return list, pos + 1, nil
		}
		if pos >= len(d.text) || d.text[pos] != ',' {
			return nil, 0, d.syntaxError("Expecting ',' delimiter", pos)
		}
		pos = d.skipWhitespace(pos + 1)
	}
}

// EncodeJSON mirrors json.dumps(value, ensure_ascii=False) with CPython's
// DEFAULT separators (", " between items, ": " after keys).
func EncodeJSON(value any) (string, error) {
	var sb strings.Builder
	if err := appendJSONValue(&sb, value); err != nil {
		return "", err
	}
	return sb.String(), nil
}

func appendJSONValue(sb *strings.Builder, value any) error {
	switch v := value.(type) {
	case nil:
		sb.WriteString("null")
	case bool:
		if v {
			sb.WriteString("true")
		} else {
			sb.WriteString("false")
		}
	case string:
		return appendJSONString(sb, v)
	case int:
		sb.WriteString(strconv.FormatInt(int64(v), 10))
	case int64:
		sb.WriteString(strconv.FormatInt(v, 10))
	case uint64:
		sb.WriteString(strconv.FormatUint(v, 10))
	case *big.Int:
		sb.WriteString(v.String())
	case float64:
		sb.WriteString(pyJSONFloat(v))
	case float32:
		sb.WriteString(pyJSONFloat(float64(v)))
	case Obj:
		sb.WriteByte('{')
		for i, field := range v {
			if i > 0 {
				sb.WriteString(", ")
			}
			if err := appendJSONString(sb, field.Key); err != nil {
				return err
			}
			sb.WriteString(": ")
			if err := appendJSONValue(sb, field.Value); err != nil {
				return err
			}
		}
		sb.WriteByte('}')
	case []any:
		sb.WriteByte('[')
		for i, item := range v {
			if i > 0 {
				sb.WriteString(", ")
			}
			if err := appendJSONValue(sb, item); err != nil {
				return err
			}
		}
		sb.WriteByte(']')
	default:
		return fmt.Errorf("modelstream: unsupported JSON value type %T", value)
	}
	return nil
}

// appendJSONString mirrors CPython ensure_ascii=False string escaping: quote and
// backslash escaped, the short control escapes, \u00xx for other code points
// below 0x20, everything else verbatim (0x7f/U+2028/U+2029/non-ASCII stay raw).
// Surrogate code points stored as WTF-8 are re-emitted as \uXXXX (see package
// doc).
func appendJSONString(sb *strings.Builder, value string) error {
	sb.WriteByte('"')
	for i := 0; i < len(value); {
		r, size := utf8.DecodeRuneInString(value[i:])
		if r == utf8.RuneError && size == 1 {
			if code, ok := wtf8Surrogate(value[i:]); ok {
				fmt.Fprintf(sb, `\u%04x`, code)
				i += 3
				continue
			}
			return fmt.Errorf("modelstream: invalid UTF-8 string (CPython would raise UnicodeEncodeError): %q", value)
		}
		switch r {
		case '"':
			sb.WriteString(`\"`)
		case '\\':
			sb.WriteString(`\\`)
		case '\b':
			sb.WriteString(`\b`)
		case '\f':
			sb.WriteString(`\f`)
		case '\n':
			sb.WriteString(`\n`)
		case '\r':
			sb.WriteString(`\r`)
		case '\t':
			sb.WriteString(`\t`)
		default:
			if r < 0x20 {
				fmt.Fprintf(sb, `\u%04x`, r)
			} else {
				sb.WriteRune(r)
			}
		}
		i += size
	}
	sb.WriteByte('"')
	return nil
}

// wtf8Surrogate decodes a WTF-8 surrogate sequence at the head of s.
func wtf8Surrogate(s string) (rune, bool) {
	if len(s) < 3 {
		return 0, false
	}
	b0, b1, b2 := s[0], s[1], s[2]
	if b0&0xF0 != 0xE0 || b1&0xC0 != 0x80 || b2&0xC0 != 0x80 {
		return 0, false
	}
	code := rune(b0&0x0F)<<12 | rune(b1&0x3F)<<6 | rune(b2&0x3F)
	if code < 0xD800 || code > 0xDFFF {
		return 0, false
	}
	return code, true
}

// pyJSONFloat mirrors the JSON encoder: repr() for finite floats plus the
// non-standard NaN/Infinity/-Infinity literals (allow_nan=True).
func pyJSONFloat(v float64) string {
	switch {
	case math.IsNaN(v):
		return "NaN"
	case math.IsInf(v, 1):
		return "Infinity"
	case math.IsInf(v, -1):
		return "-Infinity"
	}
	return pyFloatRepr(v)
}

// pyFloatRepr mirrors CPython repr(float): shortest round-trip digits, fixed
// notation while -4 < decimal point <= 16, scientific notation otherwise,
// always with a decimal point or an exponent.
func pyFloatRepr(v float64) string {
	if v == 0 {
		if math.Signbit(v) {
			return "-0.0"
		}
		return "0.0"
	}
	sci := strconv.FormatFloat(v, 'e', -1, 64)
	mantissa, exponentText, ok := strings.Cut(sci, "e")
	if !ok {
		return sci
	}
	exponent, err := strconv.Atoi(exponentText)
	if err != nil {
		return sci
	}
	negative := strings.HasPrefix(mantissa, "-")
	if negative {
		mantissa = mantissa[1:]
	}
	digits := strings.Replace(mantissa, ".", "", 1)
	decimalPoint := exponent + 1
	var sb strings.Builder
	if negative {
		sb.WriteByte('-')
	}
	if decimalPoint > -4 && decimalPoint <= 16 {
		switch {
		case decimalPoint <= 0:
			sb.WriteString("0.")
			sb.WriteString(strings.Repeat("0", -decimalPoint))
			sb.WriteString(digits)
		case decimalPoint >= len(digits):
			sb.WriteString(digits)
			sb.WriteString(strings.Repeat("0", decimalPoint-len(digits)))
			sb.WriteString(".0")
		default:
			sb.WriteString(digits[:decimalPoint])
			sb.WriteByte('.')
			sb.WriteString(digits[decimalPoint:])
		}
		return sb.String()
	}
	sb.WriteString(digits[:1])
	if len(digits) > 1 {
		sb.WriteByte('.')
		sb.WriteString(digits[1:])
	}
	sb.WriteByte('e')
	exponentValue := decimalPoint - 1
	if exponentValue < 0 {
		sb.WriteByte('-')
		exponentValue = -exponentValue
	} else {
		sb.WriteByte('+')
	}
	exponentDigits := strconv.Itoa(exponentValue)
	if len(exponentDigits) < 2 {
		exponentDigits = "0" + exponentDigits
	}
	sb.WriteString(exponentDigits)
	return sb.String()
}

// PyStr mirrors Python str(value) for decoded JSON values.
func PyStr(value any) string {
	if text, ok := value.(string); ok {
		return text
	}
	return PyRepr(value)
}

// PyRepr mirrors Python repr(value) for decoded JSON values.
func PyRepr(value any) string {
	switch v := value.(type) {
	case nil:
		return "None"
	case bool:
		if v {
			return "True"
		}
		return "False"
	case string:
		return pyStrRepr(v)
	case int64:
		return strconv.FormatInt(v, 10)
	case int:
		return strconv.Itoa(v)
	case *big.Int:
		return v.String()
	case float64:
		switch {
		case math.IsNaN(v):
			return "nan"
		case math.IsInf(v, 1):
			return "inf"
		case math.IsInf(v, -1):
			return "-inf"
		}
		return pyFloatRepr(v)
	case Obj:
		var sb strings.Builder
		sb.WriteByte('{')
		for i, field := range v {
			if i > 0 {
				sb.WriteString(", ")
			}
			sb.WriteString(pyStrRepr(field.Key))
			sb.WriteString(": ")
			sb.WriteString(PyRepr(field.Value))
		}
		sb.WriteByte('}')
		return sb.String()
	case []any:
		var sb strings.Builder
		sb.WriteByte('[')
		for i, item := range v {
			if i > 0 {
				sb.WriteString(", ")
			}
			sb.WriteString(PyRepr(item))
		}
		sb.WriteByte(']')
		return sb.String()
	default:
		return fmt.Sprintf("%v", value)
	}
}

// pyStrRepr mirrors CPython unicode_repr: single quotes unless the string
// contains ' and no " (then double quotes); \n/\r/\t short escapes, \\ and the
// quote escaped, other non-printables as \xNN / \uNNNN / \UNNNNNNNN.
func pyStrRepr(s string) string {
	quote := byte('\'')
	if strings.ContainsRune(s, '\'') && !strings.ContainsRune(s, '"') {
		quote = '"'
	}
	var sb strings.Builder
	sb.WriteByte(quote)
	for i := 0; i < len(s); {
		r, size := utf8.DecodeRuneInString(s[i:])
		if r == utf8.RuneError && size == 1 {
			if code, ok := wtf8Surrogate(s[i:]); ok {
				fmt.Fprintf(&sb, `\u%04x`, code)
				i += 3
				continue
			}
			fmt.Fprintf(&sb, `\x%02x`, s[i])
			i++
			continue
		}
		switch {
		case r == rune(quote) || r == '\\':
			sb.WriteByte('\\')
			sb.WriteRune(r)
		case r == '\n':
			sb.WriteString(`\n`)
		case r == '\r':
			sb.WriteString(`\r`)
		case r == '\t':
			sb.WriteString(`\t`)
		case !isPyPrintable(r):
			if r < 0x100 {
				fmt.Fprintf(&sb, `\x%02x`, r)
			} else if r < 0x10000 {
				fmt.Fprintf(&sb, `\u%04x`, r)
			} else {
				fmt.Fprintf(&sb, `\U%08x`, r)
			}
		default:
			sb.WriteRune(r)
		}
		i += size
	}
	sb.WriteByte(quote)
	return sb.String()
}

// isPyPrintable mirrors str.isprintable: space is printable, everything in
// Unicode category C* (control/format/surrogate/private-use/unassigned) is not.
// The approximation covers C0/C1 controls, U+00AD, U+2028/U+2029, U+FEFF and
// the other format characters used in provider text; astral letters/digits are
// printable.
func isPyPrintable(r rune) bool {
	if r < 0x20 || (r >= 0x7f && r <= 0xa0) {
		return false
	}
	if r == 0xAD || r == 0xFEFF {
		return false
	}
	if r >= 0x2000 && r <= 0x200F {
		return false
	}
	if r >= 0x2028 && r <= 0x202F {
		return false
	}
	if r >= 0x2060 && r <= 0x206F {
		return false
	}
	if r >= 0xE000 && r <= 0xF8FF {
		return false
	}
	if r >= 0xD800 && r <= 0xDFFF {
		return false
	}
	return true
}
