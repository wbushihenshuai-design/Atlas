package legacysessions

// Shared helpers for the cross-language tests: every pin comes from
// testdata/probe_legacysessions.out.jsonl (generated into pins_test.go), whose
// values were produced by the REAL Python owners — see the probe docstring.

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
	"testing"

	"atlas/internal/runstate"
)

// probePins assembles the generated flat (case, out) list into a lookup map.
var probePins = func() map[string]string {
	pins := make(map[string]string, len(probePinList)/2)
	for index := 0; index+1 < len(probePinList); index += 2 {
		pins[probePinList[index]] = probePinList[index+1]
	}
	return pins
}()

// decodePin decodes probe case `name` into target.
func decodePin(t *testing.T, name string, target any) {
	t.Helper()
	raw, ok := probePins[name]
	if !ok {
		t.Fatalf("no probe pin for case %q", name)
	}
	if err := json.Unmarshal([]byte(raw), target); err != nil {
		t.Fatalf("probe pin %q does not decode: %v", name, err)
	}
}

// pinString handles probe fields that are either a JSON string (non-digest
// mode) or null.
func pinString(t *testing.T, raw json.RawMessage) (string, bool) {
	t.Helper()
	if len(raw) == 0 || string(raw) == "null" {
		return "", false
	}
	var value string
	if err := json.Unmarshal(raw, &value); err != nil {
		t.Fatalf("pin field is not a string: %s (%v)", raw, err)
	}
	return value, true
}

// pinMessageArray decodes a probe message-list field. Non-digest cases store the
// array as a JSON string (the probe's dump), digest cases store an object.
// ok=false means "digest object, not a plain list".
func pinMessageArray(t *testing.T, raw json.RawMessage) ([]any, bool) {
	t.Helper()
	if len(raw) == 0 || string(raw) == "null" {
		return nil, true
	}
	var text string
	switch raw[0] {
	case '"':
		if err := json.Unmarshal(raw, &text); err != nil {
			t.Fatalf("pinned message list is not a string: %s (%v)", raw, err)
		}
	case '{':
		return nil, false
	default:
		text = string(raw)
	}
	var value []any
	if err := json.Unmarshal([]byte(text), &value); err != nil {
		t.Fatalf("pinned message list does not decode: %s (%v)", raw, err)
	}
	return value, true
}

// emptyToNil normalises an empty slice to nil so `null` and `[]` pins compare
// equal (Python's [] and the port's nil are the same empty list).
func emptyToNil(value []any) []any {
	if len(value) == 0 {
		return nil
	}
	return value
}

// asChatList converts []ChatMessage into []any for DeepEqual against pins.
func asChatList(messages []ChatMessage) []any {
	out := make([]any, len(messages))
	for i, message := range messages {
		out[i] = message
	}
	return out
}

func strPtr(value string) *string { return &value }

func i64Ptr(value int64) *int64 { return &value }

// convoDigest mirrors the probe's digest mode:
// sha256 over "\n".join(f"{role}: {content}").
func convoDigest(messages []ChatMessage) string {
	lines := make([]string, len(messages))
	for i, message := range messages {
		lines[i] = pyFmt(message["role"]) + ": " + pyFmt(message["content"])
	}
	sum := sha256.Sum256([]byte(strings.Join(lines, "\n")))
	return hex.EncodeToString(sum[:])
}

func idsDigest(ids []int64) string {
	parts := make([]string, len(ids))
	for i, id := range ids {
		parts[i] = strconv.FormatInt(id, 10)
	}
	sum := sha256.Sum256([]byte(strings.Join(parts, ",")))
	return hex.EncodeToString(sum[:])
}

// pyFmt mirrors f"{value}" for JSON-derived values (str for strings, "None" for
// null); probe fixtures only carry strings.
func pyFmt(value any) string {
	switch typed := value.(type) {
	case nil:
		return "None"
	case string:
		return typed
	default:
		return fmt.Sprint(typed)
	}
}

func mustRunError(t *testing.T, err error) *runstate.Error {
	t.Helper()
	runErr, ok := err.(*runstate.Error)
	if !ok {
		t.Fatalf("error is %T, want *runstate.Error", err)
	}
	return runErr
}
