// Pin plumbing shared by the employeechat tests.
//
// Every expected value comes from testdata/probe_employeechat.out.jsonl (the
// captured output of the REAL services/employees owner: chat.py, cards.py,
// dispatch.py and orchestrator.py run on CPython 3.12.10 win32), hardcoded into
// pins_test.go by testdata/gen_test_pins.py. The tests rebuild the same inputs
// (the probe source documents the order) and deep-compare decoded JSON trees.
package employeechat

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"reflect"
	"sort"
	"strconv"
	"strings"
	"testing"
	"unicode"
)

// pinUsage records which Python pins the tests actually consume, so
// TestEveryPinIsUsed can prove the capture is fully covered.
var pinUsage = map[string]bool{}

func pin(t *testing.T, name string) any {
	t.Helper()
	pinUsage[name] = true
	raw, ok := pythonPins[name]
	if !ok {
		t.Fatalf("missing Python pin %q (regenerate with testdata/gen_test_pins.py)", name)
	}
	var out any
	if err := json.Unmarshal([]byte(raw), &out); err != nil {
		t.Fatalf("pin %q is not valid JSON: %v", name, err)
	}
	return out
}

func pinMap(t *testing.T, name string) map[string]any {
	t.Helper()
	value, ok := pin(t, name).(map[string]any)
	if !ok {
		t.Fatalf("pin %q is not an object", name)
	}
	return value
}

// pinValue pulls the "value" out of a cap() envelope pin.
func pinValue(t *testing.T, name string) any {
	t.Helper()
	return pinMap(t, name)["value"]
}

func normalize(t *testing.T, value any) any {
	t.Helper()
	raw, err := json.Marshal(value)
	if err != nil {
		t.Fatalf("cannot marshal Go result: %v", err)
	}
	var out any
	if err := json.Unmarshal(raw, &out); err != nil {
		t.Fatalf("cannot decode Go result: %v", err)
	}
	return out
}

func checkPin(t *testing.T, name string, got any) {
	t.Helper()
	if want := pin(t, name); !reflect.DeepEqual(normalize(t, got), want) {
		t.Errorf("%s:\n  go = %#v\n  py = %#v", name, normalize(t, got), want)
	}
}

func checkEqual(t *testing.T, name string, got, want any) {
	t.Helper()
	if !reflect.DeepEqual(normalize(t, got), want) {
		t.Errorf("%s:\n  go = %#v\n  py = %#v", name, normalize(t, got), want)
	}
}

func okEnvelope(value any) map[string]any {
	return map[string]any{"ok": true, "value": value}
}

// errEnvelope mirrors the probe's cap(): an EmployeeError carries code+message,
// a bare ValueError/TypeError carries its class name and text.
func errEnvelope(err error) map[string]any {
	var contract *Error
	if errors.As(err, &contract) {
		return map[string]any{"ok": false, "kind": "EmployeeError", "code": contract.Code,
			"message": contract.Message}
	}
	return map[string]any{"ok": false, "kind": "ValueError", "err": err.Error()}
}

func asError(err error, target **Error) bool { return errors.As(err, target) }

func capValue(fn func() (any, error)) map[string]any {
	value, err := fn()
	if err != nil {
		return errEnvelope(err)
	}
	return okEnvelope(value)
}

// ---- Python literal helpers (probe case names embed repr()/json.dumps()) ----

func pyFloatRepr(v float64) string {
	switch {
	case math.IsNaN(v):
		return "nan"
	case math.IsInf(v, 1):
		return "inf"
	case math.IsInf(v, -1):
		return "-inf"
	}
	out := strconv.FormatFloat(v, 'g', -1, 64)
	if !strings.ContainsAny(out, ".eE") {
		out += ".0"
	}
	return out
}

// pyReprString mirrors repr(str) (the same helper the package uses in its error
// messages; kept separate so a regression in one cannot mask the other).
func pyReprString(s string) string {
	quote := byte('\'')
	if strings.ContainsRune(s, '\'') && !strings.ContainsRune(s, '"') {
		quote = '"'
	}
	var b strings.Builder
	b.WriteByte(quote)
	for _, r := range s {
		switch {
		case r == rune(quote) || r == '\\':
			b.WriteByte('\\')
			b.WriteRune(r)
		case r == '\n':
			b.WriteString("\\n")
		case r == '\r':
			b.WriteString("\\r")
		case r == '\t':
			b.WriteString("\\t")
		case unicode.IsPrint(r):
			// str.isprintable(): letters/marks/numbers/punctuation/symbols and
			// the ASCII space stay literal (U+3000, Cf, Cc are escaped).
			b.WriteRune(r)
		case r < 0x100:
			fmt.Fprintf(&b, "\\x%02x", r)
		case r < 0x10000:
			fmt.Fprintf(&b, "\\u%04x", r)
		default:
			fmt.Fprintf(&b, "\\U%08x", r)
		}
	}
	b.WriteByte(quote)
	return b.String()
}

// pyReprAny mirrors repr() for the scalar shapes the probes' case names embed.
func pyReprAny(value any) string {
	switch v := value.(type) {
	case nil:
		return "None"
	case bool:
		if v {
			return "True"
		}
		return "False"
	case string:
		return pyReprString(v)
	case float64:
		return pyFloatRepr(v)
	case int:
		return strconv.Itoa(v)
	case []any:
		parts := make([]string, len(v))
		for i, item := range v {
			parts[i] = pyReprAny(item)
		}
		return "[" + strings.Join(parts, ", ") + "]"
	case map[string]any:
		keys := make([]string, 0, len(v))
		for key := range v {
			keys = append(keys, key)
		}
		sort.Strings(keys)
		parts := make([]string, len(keys))
		for i, key := range keys {
			parts[i] = pyReprString(key) + ": " + pyReprAny(v[key])
		}
		return "{" + strings.Join(parts, ", ") + "}"
	default:
		return fmt.Sprintf("%v", value)
	}
}

// pyJSON mirrors json.dumps(value, sort_keys=True) with Python's default
// separators (", ", ": ") — the shape the probes' case names embed for dicts.
// pyJSONString mirrors json.dumps(s) with the default ensure_ascii=True.
func pyJSONString(s string) string {
	var b strings.Builder
	b.WriteByte('"')
	for _, r := range s {
		switch r {
		case '"':
			b.WriteString(`\"`)
		case '\\':
			b.WriteString(`\\`)
		case '\n':
			b.WriteString(`\n`)
		case '\r':
			b.WriteString(`\r`)
		case '\t':
			b.WriteString(`\t`)
		case '\b':
			b.WriteString(`\b`)
		case '\f':
			b.WriteString(`\f`)
		default:
			switch {
			case r < 0x20 || r > 0x7e:
				if r > 0xffff {
					hi, lo := 0xd800+((r-0x10000)>>10), 0xdc00+((r-0x10000)&0x3ff)
					fmt.Fprintf(&b, `\u%04x\u%04x`, hi, lo)
				} else {
					fmt.Fprintf(&b, `\u%04x`, r)
				}
			default:
				b.WriteRune(r)
			}
		}
	}
	b.WriteByte('"')
	return b.String()
}

func pyJSON(value any) string {
	switch v := value.(type) {
	case nil:
		return "null"
	case bool:
		if v {
			return "true"
		}
		return "false"
	case string:
		return pyJSONString(v)
	case float64:
		if !math.IsInf(v, 0) && !math.IsNaN(v) && v == math.Trunc(v) && math.Abs(v) < 1e16 {
			return strconv.FormatFloat(v, 'f', 1, 64)
		}
		return pyFloatRepr(v)
	case int:
		return strconv.Itoa(v)
	case []any:
		parts := make([]string, len(v))
		for i, item := range v {
			parts[i] = pyJSON(item)
		}
		return "[" + strings.Join(parts, ", ") + "]"
	case map[string]any:
		keys := make([]string, 0, len(v))
		for key := range v {
			keys = append(keys, key)
		}
		sort.Strings(keys)
		parts := make([]string, len(keys))
		for i, key := range keys {
			parts[i] = pyJSONString(key) + ": " + pyJSON(v[key])
		}
		return "{" + strings.Join(parts, ", ") + "}"
	default:
		return fmt.Sprintf("%v", value)
	}
}

// noGoCounterpartPins are probe cases whose decision needs a seam this package
// deliberately does NOT port:
//   - recover_idle: repository.recover's interrupted-run sweep (employeelogic);
//   - send_key_resolver_fresh: dataclasses.replace of the per-turn API key
//     (the caller's key_resolver + model config objects);
//   - send_empty_model_calls: a probe-side assertion that no model call
//     happened, covered structurally by PlanChat's Step.
var noGoCounterpartPins = []string{
	"recover_idle", "send_key_resolver_fresh", "send_empty_model_calls",
	// write_profile adds its cleaned `"model": {}` shell; the file shape is the
	// caller's I/O (ApplyChatReply pins the remembered_rules list).
	"send_tags_root_profile",
	// Python returns a 300-digit int for 1e300; Go saturates at MaxInt (the
	// documented divergence shared with runorchestration).
	"norm_timeout[1e+300]",
}

// TestEveryPinIsUsed fails when a captured Python pin is never asserted, so a
// stale capture cannot rot silently.
func TestEveryPinIsUsed(t *testing.T) {
	allowed := map[string]bool{}
	for _, name := range noGoCounterpartPins {
		allowed[name] = true
	}
	for name := range pythonPins {
		if !pinUsage[name] && !allowed[name] {
			t.Errorf("Python pin %q is never asserted by a Go test", name)
		}
	}
}
