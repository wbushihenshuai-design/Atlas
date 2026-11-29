package gatewaylogic

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"math"
	"sort"
	"strconv"
	"strings"
	"unicode/utf8"
)

// PyObject models a non-JSON Python object that json.dumps renders through
// default=str: Str is the already-rendered str(obj)/repr text and is inserted
// as a JSON string. (Go has no universal str(); the caller supplies the value.)
type PyObject struct {
	Str string
}

// CanonicalJSON reproduces
// json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",",":"), default=str)
// for the supported value types (see the package doc). It is stricter than
// encoding/json: floats use Python repr formatting, raw UTF-8 is preserved
// without HTML escaping, and unsupported Go types are an error rather than a
// silent approximation.
func CanonicalJSON(value any) (string, error) {
	var sb strings.Builder
	if err := appendValue(&sb, value); err != nil {
		return "", err
	}
	return sb.String(), nil
}

// FingerprintPayload mirrors idempotency.py fingerprint_payload: the canonical
// SHA-256 hex digest of {"method", "route", "query", "body"}, with the top-level
// "request_id" of a dict body dropped so a retry carrying a fresh X-Request-ID
// still replays. query nil/empty both encode as {}; body is passed through
// untouched when it is not a dict (including any "request_id" it may hold).
func FingerprintPayload(method, canonicalRoute string, query map[string]any, body any) (string, error) {
	payloadBody := body
	if dict, ok := body.(map[string]any); ok {
		stripped := make(map[string]any, len(dict))
		for key, value := range dict {
			if key != "request_id" {
				stripped[key] = value
			}
		}
		payloadBody = stripped
	}
	payloadQuery := query
	if payloadQuery == nil {
		payloadQuery = map[string]any{}
	}
	canonical, err := CanonicalJSON(map[string]any{
		"method": upperMethod(method),
		"route":  canonicalRoute,
		"query":  payloadQuery,
		"body":   payloadBody,
	})
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256([]byte(canonical))
	return hex.EncodeToString(sum[:]), nil
}

func appendValue(sb *strings.Builder, value any) error {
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
	case PyObject:
		return appendJSONString(sb, v.Str)
	case int:
		sb.WriteString(strconv.FormatInt(int64(v), 10))
	case int8:
		sb.WriteString(strconv.FormatInt(int64(v), 10))
	case int16:
		sb.WriteString(strconv.FormatInt(int64(v), 10))
	case int32:
		sb.WriteString(strconv.FormatInt(int64(v), 10))
	case int64:
		sb.WriteString(strconv.FormatInt(v, 10))
	case uint:
		sb.WriteString(strconv.FormatUint(uint64(v), 10))
	case uint8:
		sb.WriteString(strconv.FormatUint(uint64(v), 10))
	case uint16:
		sb.WriteString(strconv.FormatUint(uint64(v), 10))
	case uint32:
		sb.WriteString(strconv.FormatUint(uint64(v), 10))
	case uint64:
		sb.WriteString(strconv.FormatUint(v, 10))
	case float64:
		sb.WriteString(pyFloatLiteral(v))
	case float32:
		// Go has no float32 in Python; the value is serialized widened so the
		// shortest round-trip repr of the float64 value is emitted.
		sb.WriteString(pyFloatLiteral(float64(v)))
	case []any:
		sb.WriteByte('[')
		for i, item := range v {
			if i > 0 {
				sb.WriteByte(',')
			}
			if err := appendValue(sb, item); err != nil {
				return err
			}
		}
		sb.WriteByte(']')
	case map[string]any:
		return appendJSONObject(sb, v)
	default:
		return fmt.Errorf("gatewaylogic: unsupported JSON value type %T (Python json.dumps would use default=str; pass a PyObject)", value)
	}
	return nil
}

func appendJSONObject(sb *strings.Builder, dict map[string]any) error {
	keys := make([]string, 0, len(dict))
	for key := range dict {
		keys = append(keys, key)
	}
	// Python sort_keys compares str by code point; UTF-8 byte order is the same
	// order for valid UTF-8, which appendJSONString enforces for the values.
	sort.Strings(keys)
	sb.WriteByte('{')
	for i, key := range keys {
		if i > 0 {
			sb.WriteByte(',')
		}
		if err := appendJSONString(sb, key); err != nil {
			return err
		}
		sb.WriteByte(':')
		if err := appendValue(sb, dict[key]); err != nil {
			return err
		}
	}
	sb.WriteByte('}')
	return nil
}

// appendJSONString applies CPython's ensure_ascii=False escaping: quote and
// backslash escaped, the \b \f \n \r \t shortcuts, \u00xx (lowercase hex) for
// other code points below 0x20, everything else verbatim (0x7f, U+2028/U+2029
// and non-ASCII stay raw).
func appendJSONString(sb *strings.Builder, value string) error {
	if !utf8.ValidString(value) {
		return fmt.Errorf("gatewaylogic: invalid UTF-8 string (CPython would raise UnicodeEncodeError on lone surrogates): %q", value)
	}
	sb.WriteByte('"')
	for _, r := range value {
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
				sb.WriteString(`\u00`)
				const hexDigits = "0123456789abcdef"
				sb.WriteByte(hexDigits[(r>>4)&0xF])
				sb.WriteByte(hexDigits[r&0xF])
			} else {
				sb.WriteRune(r)
			}
		}
	}
	sb.WriteByte('"')
	return nil
}

// pyFloatLiteral mirrors the JSON encoder: repr() for finite floats and the
// non-standard NaN/Infinity/-Infinity literals (json.dumps allow_nan=True).
func pyFloatLiteral(v float64) string {
	switch {
	case math.IsNaN(v):
		return "NaN"
	case math.IsInf(v, 1):
		return "Infinity"
	case math.IsInf(v, -1):
		return "-Infinity"
	default:
		return pyFloatRepr(v)
	}
}

// pyFloatRepr mirrors CPython repr(float) / json float encoding: shortest
// round-trip digits (dtoa mode 0), fixed notation for -4 < decpt <= 16 and
// scientific notation otherwise, always with a decimal point or an exponent.
func pyFloatRepr(v float64) string {
	if v == 0 {
		if math.Signbit(v) {
			return "-0.0"
		}
		return "0.0"
	}
	// Shortest scientific form, e.g. "-1.2345e+07"; its exponent is the position
	// of the leading digit relative to the decimal point.
	sci := strconv.FormatFloat(v, 'e', -1, 64)
	mantissa, exponentText, ok := strings.Cut(sci, "e")
	if !ok {
		return sci // unreachable for finite non-zero values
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
	decimalPoint := exponent + 1 // number = 0.digits * 10**decimalPoint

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
	sciExponent := decimalPoint - 1
	if sciExponent < 0 {
		sb.WriteByte('-')
		sciExponent = -sciExponent
	} else {
		sb.WriteByte('+')
	}
	exponentDigits := strconv.Itoa(sciExponent)
	if len(exponentDigits) < 2 {
		exponentDigits = "0" + exponentDigits
	}
	sb.WriteString(exponentDigits)
	return sb.String()
}
