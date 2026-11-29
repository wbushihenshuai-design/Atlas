package runevents

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"math"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

// Field is one key/value pair of an insertion-ordered JSON object.
type Field struct {
	Key   string
	Value any
}

// Obj is an insertion-ordered JSON object. It exists because the SSE wire
// contract is order-sensitive: serialize_sse emits
// json.dumps(envelope, ensure_ascii=False, separators=(",",":")) over the
// Python dict, whose key order is the construction order.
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

// ObjFromMap builds an Obj from a map with sorted keys. Python callers that
// pass a dict keep its insertion order; a Go map has none, so the sorted form
// is the documented fallback (use Obj literals for order-sensitive payloads).
func ObjFromMap(m map[string]any) Obj {
	keys := make([]string, 0, len(m))
	for key := range m {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	out := make(Obj, 0, len(m))
	for _, key := range keys {
		out = append(out, Field{Key: key, Value: m[key]})
	}
	return out
}

// EncodeJSON reproduces json.dumps(v, ensure_ascii=False, separators=(",",":"))
// for the supported value types: nil, bool, string, all Go integer types,
// float32/float64, Obj, []any, []string and map[string]any (sorted keys).
// Unsupported types are an error rather than a silent approximation.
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
		sb.WriteString(pyFloatLiteral(float64(v)))
	case Obj:
		sb.WriteByte('{')
		for i, field := range v {
			if i > 0 {
				sb.WriteByte(',')
			}
			if err := appendJSONString(sb, field.Key); err != nil {
				return err
			}
			sb.WriteByte(':')
			if err := appendJSONValue(sb, field.Value); err != nil {
				return err
			}
		}
		sb.WriteByte('}')
	case []any:
		sb.WriteByte('[')
		for i, item := range v {
			if i > 0 {
				sb.WriteByte(',')
			}
			if err := appendJSONValue(sb, item); err != nil {
				return err
			}
		}
		sb.WriteByte(']')
	case []string:
		sb.WriteByte('[')
		for i, item := range v {
			if i > 0 {
				sb.WriteByte(',')
			}
			if err := appendJSONString(sb, item); err != nil {
				return err
			}
		}
		sb.WriteByte(']')
	case map[string]any:
		return appendJSONMap(sb, v)
	default:
		return fmt.Errorf("runevents: unsupported JSON value type %T (pass Obj/[]any/map[string]any)", value)
	}
	return nil
}

func appendJSONMap(sb *strings.Builder, dict map[string]any) error {
	keys := make([]string, 0, len(dict))
	for key := range dict {
		keys = append(keys, key)
	}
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
		if err := appendJSONValue(sb, dict[key]); err != nil {
			return err
		}
	}
	sb.WriteByte('}')
	return nil
}

// appendJSONString applies CPython's ensure_ascii=False escaping: quote and
// backslash escaped, the \b \f \n \r \t shortcuts, \u00xx (lowercase hex) for
// other code points below 0x20, everything else verbatim (0x7f, U+2028/U+2029
// and non-ASCII stay raw, unlike Go's encoding/json).
func appendJSONString(sb *strings.Builder, value string) error {
	if !utf8.ValidString(value) {
		return fmt.Errorf("runevents: invalid UTF-8 string (CPython would raise UnicodeEncodeError): %q", value)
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
				const hexDigits = "0123456789abcdef"
				sb.WriteString(`\u00`)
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

// pyFloatRepr mirrors CPython repr(float) / JSON float encoding: shortest
// round-trip digits, fixed notation for -4 < decpt <= 16 and scientific
// notation otherwise, always with a decimal point or an exponent.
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

// FormatRFC3339Millis mirrors services/run/ids.to_rfc3339(datetime):
// UTC, millisecond truncation, explicit "Z".
func FormatRFC3339Millis(epochSeconds float64) string {
	// datetime.fromtimestamp rounds the fraction to the nearest microsecond
	// (banker's rounding); isoformat(timespec="milliseconds") then truncates.
	micros := int64(math.RoundToEven(epochSeconds * 1e6))
	millis := micros / 1000
	if micros%1000 != 0 && micros < 0 {
		millis--
	}
	seconds := millis / 1000
	ms := millis % 1000
	if ms < 0 {
		seconds--
		ms += 1000
	}
	return time.Unix(seconds, ms*int64(time.Millisecond)).UTC().Format("2006-01-02T15:04:05.000Z")
}

// ParseRFC3339Seconds mirrors ids.parse_rfc3339(value).timestamp(): an explicit
// timezone is mandatory (naive values raise in Python), the result is UTC epoch
// seconds computed as (seconds*1e6 + micros)/1e6 like datetime.total_seconds.
func ParseRFC3339Seconds(value string) (float64, error) {
	// CPython's fromisoformat also accepts the space-separated form; mirror it
	// (other fromisoformat-only forms — basic format, week dates — are rejected).
	if separator := strings.IndexByte(value, ' '); separator > 0 {
		value = value[:separator] + "T" + value[separator+1:]
	}
	parsed, err := time.Parse(time.RFC3339Nano, value)
	if err != nil {
		return 0, fmt.Errorf("runevents: %q is not an RFC 3339 date-time: %v", value, err)
	}
	micros := parsed.Unix()*1_000_000 + int64(parsed.Nanosecond()/1000)
	return float64(micros) / 1e6, nil
}

// NewUUID returns a lowercase UUIDv4 string (uuid.uuid4()).
func NewUUID() string {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		panic(fmt.Sprintf("runevents: crypto/rand failed: %v", err))
	}
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	var sb strings.Builder
	sb.WriteString(hex.EncodeToString(b[0:4]))
	sb.WriteByte('-')
	sb.WriteString(hex.EncodeToString(b[4:6]))
	sb.WriteByte('-')
	sb.WriteString(hex.EncodeToString(b[6:8]))
	sb.WriteByte('-')
	sb.WriteString(hex.EncodeToString(b[8:10]))
	sb.WriteByte('-')
	sb.WriteString(hex.EncodeToString(b[10:16]))
	return sb.String()
}

// NewID mirrors services/run/ids.new_id: "<prefix>_<lowercase uuid4>".
func NewID(prefix string) string { return prefix + "_" + NewUUID() }

// NewEventLogID mirrors events.py's f"ev_{uuid.uuid4().hex}" (no dashes), which
// is deliberately different from the durable outbox's "evt_<uuid>".
func NewEventLogID() string {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		panic(fmt.Sprintf("runevents: crypto/rand failed: %v", err))
	}
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	return "ev_" + hex.EncodeToString(b[:])
}

// WallClock mirrors time.time() in epoch seconds.
func WallClock() float64 {
	return float64(time.Now().UnixNano()) / 1e9
}

// DecodeObj mirrors json.loads for a JSON object, preserving key order.
// Integers decode to int64, floats to float64 (the CPython int/float split).
func DecodeObj(data []byte) (Obj, error) {
	decoder := json.NewDecoder(strings.NewReader(string(data)))
	decoder.UseNumber()
	value, err := decodeJSONValue(decoder)
	if err != nil {
		return nil, err
	}
	object, ok := value.(Obj)
	if !ok {
		return nil, fmt.Errorf("runevents: expected a JSON object, got %T", value)
	}
	return object, nil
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
			object := Obj{}
			for decoder.More() {
				keyToken, err := decoder.Token()
				if err != nil {
					return nil, err
				}
				key, ok := keyToken.(string)
				if !ok {
					return nil, fmt.Errorf("runevents: JSON object key is not a string: %T", keyToken)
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
		return nil, fmt.Errorf("runevents: unexpected JSON delimiter %v", v)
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
			return nil, fmt.Errorf("runevents: integer %s does not fit int64: %w", text, err)
		}
		return parsed, nil
	default:
		return token, nil // nil, bool, string
	}
}
