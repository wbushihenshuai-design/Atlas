package runclients

// CPython value semantics needed by the owner's pure decisions: truthiness,
// str()/repr(), int(), and the decoded-JSON object model. services/run/clients.py
// is duck-typed Python over response.json() values, so every projection below
// has to reproduce Python's own coercions (a falsy message falls back to a
// default, a non-string message is str()ed, int() truncates and rejects None)
// rather than Go's zero values.
//
// Two decoders are accepted for JSON objects: map[string]any (encoding/json)
// and runevents.Obj (the ordered decoder). Numbers follow the decoder:
// runevents.DecodeObj yields int64 for integral JSON numbers (matching Python
// json.loads, where 12 stays an int), encoding/json yields float64 for all
// numbers (so str() text and isinstance(x, int) checks can differ). The pins in
// pins_test.go use the runevents model where an integral/int distinction is
// observable.

import (
	"encoding/json"
	"fmt"
	"math"
	"sort"
	"strconv"
	"strings"
	"unicode"

	"atlas/internal/runevents"
)

// asOrderedObject reports whether value is the ordered decoder's JSON object.
func asOrderedObject(value any) (runevents.Obj, bool) {
	object, ok := value.(runevents.Obj)
	return object, ok
}

// objToMap converts an ordered object to a plain map (insertion order lost;
// used only where the Python owner treats the value as a dict).
func objToMap(object runevents.Obj) map[string]any {
	out := make(map[string]any, len(object))
	for _, entry := range object {
		out[entry.Key] = entry.Value
	}
	return out
}

// asObject reports whether value is a decoded JSON object (dict in Python).
func asObject(value any) (any, bool) {
	switch value.(type) {
	case map[string]any, runevents.Obj:
		return value, true
	default:
		return nil, false
	}
}

// field mirrors dict.get(key): the value and whether the KEY exists.
func field(value any, key string) (any, bool) {
	switch object := value.(type) {
	case map[string]any:
		item, ok := object[key]
		return item, ok
	case runevents.Obj:
		for _, entry := range object {
			if entry.Key == key {
				return entry.Value, true
			}
		}
		return nil, false
	default:
		return nil, false
	}
}

// fieldList mirrors `isinstance(value.get(key), list)`: the decoded list when
// the key exists and holds a JSON array.
func fieldList(value any, key string) ([]any, bool) {
	item, ok := field(value, key)
	if !ok {
		return nil, false
	}
	list, ok := item.([]any)
	return list, ok
}

// objectKeys returns the dict's keys in Python insertion order when the
// decoder preserves it (Obj); Go maps lose it, so keys are sorted there.
func objectKeys(value any) []string {
	switch object := value.(type) {
	case runevents.Obj:
		keys := make([]string, 0, len(object))
		for _, entry := range object {
			keys = append(keys, entry.Key)
		}
		return keys
	case map[string]any:
		keys := make([]string, 0, len(object))
		for key := range object {
			keys = append(keys, key)
		}
		sort.Strings(keys)
		return keys
	default:
		return nil
	}
}

// pyTruthy mirrors Python bool() for JSON-derived values. NaN is truthy; a
// negative zero is falsy; empty string/list/dict/object are falsy.
func pyTruthy(value any) bool {
	switch v := value.(type) {
	case nil:
		return false
	case bool:
		return v
	case string:
		return v != ""
	case int:
		return v != 0
	case int64:
		return v != 0
	case float64:
		return v != 0 // NaN != 0, so NaN is truthy like Python
	case json.Number:
		if i, err := v.Int64(); err == nil {
			return i != 0
		}
		if f, err := v.Float64(); err == nil {
			return f != 0
		}
		return false
	case []any:
		return len(v) > 0
	case map[string]any:
		return len(v) > 0
	case runevents.Obj:
		return len(v) > 0
	default:
		return true
	}
}

// pyTypeName mirrors type(value).__name__ for JSON-derived values; it appears
// in the owner's uncaught TypeError/AttributeError texts.
func pyTypeName(value any) string {
	switch value.(type) {
	case nil:
		return "NoneType"
	case bool:
		return "bool"
	case int, int64:
		return "int"
	case float64, json.Number:
		return "float"
	case string:
		return "str"
	case []any:
		return "list"
	case map[string]any, runevents.Obj:
		return "dict"
	default:
		return fmt.Sprintf("%T", value)
	}
}

// pyStr mirrors str(value) for JSON-derived values: strings pass through,
// numbers use CPython repr (str(float) IS repr(float) since 3.x), containers
// render their repr.
func pyStr(value any) string {
	switch v := value.(type) {
	case string:
		return v
	case []any, map[string]any, runevents.Obj:
		return pyRepr(value)
	default:
		return pyScalarStr(value)
	}
}

func pyScalarStr(value any) string {
	switch v := value.(type) {
	case nil:
		return "None"
	case bool:
		if v {
			return "True"
		}
		return "False"
	case int:
		return strconv.Itoa(v)
	case int64:
		return strconv.FormatInt(v, 10)
	case float64:
		return pyFloatText(v)
	case json.Number:
		return v.String()
	case string:
		return v
	default:
		return fmt.Sprintf("%v", v)
	}
}

// pyRepr mirrors repr(value) for JSON-derived values.
func pyRepr(value any) string {
	switch v := value.(type) {
	case string:
		return pyStrRepr(v)
	case []any:
		parts := make([]string, 0, len(v))
		for _, item := range v {
			parts = append(parts, pyRepr(item))
		}
		return "[" + strings.Join(parts, ", ") + "]"
	case map[string]any, runevents.Obj:
		parts := make([]string, 0, len(objectKeys(v)))
		for _, key := range objectKeys(v) {
			item, _ := field(v, key)
			parts = append(parts, pyStrRepr(key)+": "+pyRepr(item))
		}
		return "{" + strings.Join(parts, ", ") + "}"
	default:
		return pyScalarStr(value)
	}
}

// pyFloatText mirrors str(float) == repr(float), except for the non-finite
// values where Python prints nan/inf/-inf but json.dumps prints the JSON
// literals NaN/Infinity/-Infinity.
func pyFloatText(value float64) string {
	switch {
	case math.IsNaN(value):
		return "nan"
	case math.IsInf(value, 1):
		return "inf"
	case math.IsInf(value, -1):
		return "-inf"
	}
	text, err := runevents.EncodeJSON(value) // CPython repr, shortest round-trip
	if err != nil {
		return strconv.FormatFloat(value, 'g', -1, 64)
	}
	return text
}

// pyStrRepr mirrors CPython unicode_repr: single quotes unless the string
// contains ' and no " (then double quotes); \n/\r/\t short escapes, other
// non-printables as \xNN / \uNNNN / \UNNNNNNNN.
func pyStrRepr(value string) string {
	quote := byte('\'')
	if strings.ContainsRune(value, '\'') && !strings.ContainsRune(value, '"') {
		quote = '"'
	}
	var sb strings.Builder
	sb.WriteByte(quote)
	for _, r := range value {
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
		case !unicode.IsPrint(r):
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
	}
	sb.WriteByte(quote)
	return sb.String()
}

// pyInt mirrors int(value) for JSON-derived values: bool→0/1, numbers truncate
// toward zero, strings parse a base-10 integer literal (whitespace stripped),
// None/list/dict raise TypeError. NaN/Infinity raise like CPython.
func pyInt(value any) (int64, error) {
	switch v := value.(type) {
	case bool:
		if v {
			return 1, nil
		}
		return 0, nil
	case int:
		return int64(v), nil
	case int64:
		return v, nil
	case float64:
		switch {
		case math.IsNaN(v):
			return 0, &PythonError{Kind: "ValueError", Message: "cannot convert float NaN to integer"}
		case math.IsInf(v, 0):
			return 0, &PythonError{Kind: "OverflowError", Message: "cannot convert float infinity to integer"}
		}
		return int64(math.Trunc(v)), nil
	case json.Number:
		if i, err := v.Int64(); err == nil {
			return i, nil
		}
		f, err := v.Float64()
		if err != nil {
			return 0, pyIntError(value)
		}
		return pyInt(f)
	case string:
		text := pyStrip(v)
		if text == "" {
			return 0, pyIntValueError(v)
		}
		parsed, err := strconv.ParseInt(strings.ReplaceAll(text, "_", ""), 10, 64)
		if err != nil {
			return 0, pyIntValueError(v)
		}
		return parsed, nil
	default:
		return 0, pyIntError(value)
	}
}

func pyIntError(value any) error {
	return &PythonError{Kind: "TypeError", Message: fmt.Sprintf(
		"int() argument must be a string, a bytes-like object or a real number, not '%s'",
		pyTypeName(value))}
}

func pyIntValueError(value string) error {
	return &PythonError{Kind: "ValueError", Message: fmt.Sprintf(
		"invalid literal for int() with base 10: %s", pyStrRepr(value))}
}

// isIntLike mirrors isinstance(value, int): a JSON boolean satisfies it (bool
// is an int subclass in Python) and yields the arithmetic value 1/0; integral
// int64 does; float64 never does (isinstance(12.0, int) is False).
func isIntLike(value any) (int64, bool) {
	switch v := value.(type) {
	case bool:
		if v {
			return 1, true
		}
		return 0, true
	case int:
		return int64(v), true
	case int64:
		return v, true
	case json.Number:
		if i, err := v.Int64(); err == nil {
			return i, true
		}
		return 0, false
	default:
		return 0, false
	}
}

// pyStrip mirrors str.strip(): Unicode whitespace PLUS U+001C..U+001F (Python
// isspace includes the separator controls; unicode.IsSpace does not).
func pyStrip(text string) string {
	return strings.TrimFunc(text, pyIsSpace)
}

// pyLStrip mirrors str.lstrip().
func pyLStrip(text string) string {
	return strings.TrimLeftFunc(text, pyIsSpace)
}

func pyIsSpace(r rune) bool {
	return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f)
}

// truncateChars mirrors Python str[:limit] (code points, not bytes).
func truncateChars(text string, limit int) string {
	if limit <= 0 {
		return ""
	}
	count := 0
	for index := range text {
		if count == limit {
			return text[:index]
		}
		count++
	}
	return text
}
