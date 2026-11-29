package configlogic

import (
	"encoding/json"
	"fmt"
	"math"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"
)

// This file mirrors the CPython value semantics the gateway config parser relies
// on: str()/repr() for the {value!r} error texts, repr(float) for number
// formatting, and json.loads with the int/float split and dict insertion order.

// DecodeJSON mirrors json.loads for the value domain the config file lives in:
// objects become ordered Values (Python dict order), arrays become []any, JSON
// integers become int64 and JSON floats become float64 (the CPython split).
func DecodeJSON(data []byte) (any, error) {
	decoder := json.NewDecoder(strings.NewReader(string(data)))
	decoder.UseNumber()
	value, err := decodeJSONValue(decoder)
	if err != nil {
		return nil, err
	}
	// A trailing token (e.g. "{} {}") is invalid JSON in both languages.
	if _, err := decoder.Token(); err == nil {
		return nil, fmt.Errorf("configlogic: trailing data after the JSON value")
	}
	return value, nil
}

func decodeJSONValue(decoder *json.Decoder) (any, error) {
	token, err := decoder.Token()
	if err != nil {
		return nil, err
	}
	switch v := token.(type) {
	case json.Delim:
		switch v {
		case '{':
			object := Values{}
			for decoder.More() {
				keyToken, err := decoder.Token()
				if err != nil {
					return nil, err
				}
				key, ok := keyToken.(string)
				if !ok {
					return nil, fmt.Errorf("configlogic: JSON object key is not a string: %T", keyToken)
				}
				item, err := decodeJSONValue(decoder)
				if err != nil {
					return nil, err
				}
				object = append(object, Field{Key: key, Value: item})
			}
			if _, err := decoder.Token(); err != nil { // closing '}'
				return nil, err
			}
			return object, nil
		case '[':
			list := []any{}
			for decoder.More() {
				item, err := decodeJSONValue(decoder)
				if err != nil {
					return nil, err
				}
				list = append(list, item)
			}
			if _, err := decoder.Token(); err != nil { // closing ']'
				return nil, err
			}
			return list, nil
		}
		return nil, fmt.Errorf("configlogic: unexpected JSON delimiter %v", v)
	case json.Number:
		text := v.String()
		if strings.ContainsAny(text, ".eE") {
			parsed, err := strconv.ParseFloat(text, 64)
			if err != nil {
				return nil, err
			}
			return parsed, nil
		}
		parsed, err := strconv.ParseInt(text, 10, 64)
		if err != nil {
			return nil, fmt.Errorf("configlogic: integer %s does not fit int64: %w", text, err)
		}
		return parsed, nil
	default:
		return token, nil // nil, bool, string
	}
}

// pyStr mirrors CPython str(value) for the JSON-derived domain (str(None) is
// "None", str(True) is "True", str(dict) == repr(dict)).
func pyStr(value any) string {
	switch v := value.(type) {
	case nil:
		return "None"
	case string:
		return v
	case bool:
		if v {
			return "True"
		}
		return "False"
	case int:
		return strconv.FormatInt(int64(v), 10)
	case int64:
		return strconv.FormatInt(v, 10)
	case float64:
		return pyFloatRepr(v)
	case Values, []any, []string:
		return pyRepr(v)
	default:
		return fmt.Sprintf("%v", value)
	}
}

// pyRepr mirrors CPython repr(value) for the {value!r} texts of the three
// validation messages.
func pyRepr(value any) string {
	switch v := value.(type) {
	case nil:
		return "None"
	case bool:
		if v {
			return "True"
		}
		return "False"
	case int:
		return strconv.FormatInt(int64(v), 10)
	case int64:
		return strconv.FormatInt(v, 10)
	case float64:
		return pyFloatRepr(v)
	case string:
		return pyReprString(v)
	case []string:
		parts := make([]string, len(v))
		for i, item := range v {
			parts[i] = pyReprString(item)
		}
		return "[" + strings.Join(parts, ", ") + "]"
	case []any:
		parts := make([]string, len(v))
		for i, item := range v {
			parts[i] = pyRepr(item)
		}
		return "[" + strings.Join(parts, ", ") + "]"
	case Values:
		parts := make([]string, len(v))
		for i, field := range v {
			parts[i] = pyReprString(field.Key) + ": " + pyRepr(field.Value)
		}
		return "{" + strings.Join(parts, ", ") + "}"
	case map[string]any:
		return pyRepr(ValuesFromMap(v))
	default:
		return fmt.Sprintf("%v", value)
	}
}

// pyReprString mirrors repr(str): single quotes by default, double quotes when
// the value contains ' and no ", with the standard short escapes. Printable
// non-ASCII stays raw; other runes use \uXXXX/\UXXXXXXXX (approximation of
// str.isprintable for the config-value domain).
func pyReprString(value string) string {
	quote := byte('\'')
	if strings.ContainsRune(value, '\'') && !strings.ContainsRune(value, '"') {
		quote = '"'
	}
	var sb strings.Builder
	sb.WriteByte(quote)
	for _, r := range value {
		switch r {
		case '\\':
			sb.WriteString(`\\`)
		case rune(quote):
			sb.WriteByte('\\')
			sb.WriteRune(r)
		case '\t':
			sb.WriteString(`\t`)
		case '\n':
			sb.WriteString(`\n`)
		case '\r':
			sb.WriteString(`\r`)
		default:
			switch {
			case r < 0x20 || r == 0x7f:
				sb.WriteString(fmt.Sprintf(`\x%02x`, r))
			case r < 0x7f:
				sb.WriteRune(r)
			case unicode.IsPrint(r):
				sb.WriteRune(r)
			case r <= 0xFFFF:
				sb.WriteString(fmt.Sprintf(`\u%04x`, r))
			default:
				sb.WriteString(fmt.Sprintf(`\U%08x`, r))
			}
		}
	}
	sb.WriteByte(quote)
	return sb.String()
}

// pyFloatRepr mirrors CPython repr(float) / json float encoding: shortest
// round-trip digits, fixed notation for -4 < decpt <= 16 and scientific
// notation otherwise, always with a decimal point or an exponent. (The same rule
// internal/runevents' SSE encoder uses; it is duplicated here so configlogic
// stays free of a run-owner dependency.)
func pyFloatRepr(v float64) string {
	if math.IsNaN(v) {
		return "nan"
	}
	if math.IsInf(v, 1) {
		return "inf"
	}
	if math.IsInf(v, -1) {
		return "-inf"
	}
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

// pyLower mirrors str.lower() for the ASCII flag vocabulary (documented
// divergence for exotic Unicode full-mapping characters).
func pyLower(value string) string { return strings.ToLower(value) }

// validUTF8 reports whether value is valid UTF-8 (Go has no lone surrogates;
// CPython strings can hold them, but a config value arrives as decoded UTF-8).
func validUTF8(value string) bool { return utf8.ValidString(value) }
