package gatewaylogic

// Supplementary wide-coverage alignment check (the primary contract is the
// hardcoded Python-verified pins in fingerprint_test.go / idempotency_test.go /
// ratelimit_test.go). Reads the captured output of
// testdata/probe_gatewaylogic_sweep.py: 500 seeded-random nested payloads whose
// SHA-256 comes from the REAL services.gateway.idempotency.fingerprint_payload.
// Regenerate with:
//
//	python internal/gatewaylogic/testdata/probe_gatewaylogic_sweep.py > internal/gatewaylogic/testdata/probe_gatewaylogic_sweep.out.jsonl
//
// Skipped when the capture is absent so the core suite has no data dependency.

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"
	"testing"
)

func TestSweepCrossLanguage(t *testing.T) {
	file, err := os.Open("testdata/probe_gatewaylogic_sweep.out.jsonl")
	if err != nil {
		t.Skip("sweep capture absent; run testdata/probe_gatewaylogic_sweep.py")
	}
	defer file.Close()

	scanner := bufio.NewScanner(file)
	scanner.Buffer(make([]byte, 1024*1024), 8*1024*1024)
	checked := 0
	for scanner.Scan() {
		var row struct {
			Method string          `json:"method"`
			Route  string          `json:"route"`
			Query  json.RawMessage `json:"query"`
			Body   json.RawMessage `json:"body"`
			FP     string          `json:"fp"`
		}
		if err := json.Unmarshal(scanner.Bytes(), &row); err != nil {
			t.Fatal(err)
		}
		var query map[string]any
		if len(row.Query) > 0 && string(row.Query) != "null" {
			decoded, err := decodeNode(row.Query)
			if err != nil {
				t.Fatalf("decode query: %v", err)
			}
			var ok bool
			if query, ok = decoded.(map[string]any); !ok {
				t.Fatalf("query decoded as %T, want object", decoded)
			}
		}
		body, err := decodeNode(row.Body)
		if err != nil {
			t.Fatalf("decode body: %v", err)
		}
		got, err := FingerprintPayload(row.Method, row.Route, query, body)
		if err != nil {
			t.Fatalf("fingerprint: %v", err)
		}
		if got != row.FP {
			t.Errorf("fingerprint mismatch for %s %s: Go=%s Py=%s",
				row.Method, row.Route, got, row.FP)
			if checked > 15 {
				t.Fatal("too many divergences")
			}
		}
		checked++
	}
	if err := scanner.Err(); err != nil {
		t.Fatal(err)
	}
	if checked == 0 {
		t.Fatal("sweep capture is empty")
	}
	t.Logf("sweep: %d payloads, 0 divergences", checked)
}

// decodeNode rebuilds the Python value from the probe's tagged tree.
func decodeNode(raw json.RawMessage) (any, error) {
	var node struct {
		Type  string          `json:"t"`
		Value json.RawMessage `json:"v"`
	}
	if err := json.Unmarshal(raw, &node); err != nil {
		return nil, err
	}
	switch node.Type {
	case "none":
		return nil, nil
	case "bool":
		var value bool
		return value, json.Unmarshal(node.Value, &value)
	case "int":
		var value int64
		return value, json.Unmarshal(node.Value, &value)
	case "float":
		var value float64
		return value, json.Unmarshal(node.Value, &value)
	case "str":
		var value string
		return value, json.Unmarshal(node.Value, &value)
	case "obj":
		var value string
		return PyObject{Str: value}, json.Unmarshal(node.Value, &value)
	case "list":
		var items []json.RawMessage
		if err := json.Unmarshal(node.Value, &items); err != nil {
			return nil, err
		}
		out := make([]any, 0, len(items))
		for _, item := range items {
			decoded, err := decodeNode(item)
			if err != nil {
				return nil, err
			}
			out = append(out, decoded)
		}
		return out, nil
	case "dict":
		var pairs [][2]json.RawMessage
		if err := json.Unmarshal(node.Value, &pairs); err != nil {
			return nil, err
		}
		out := make(map[string]any, len(pairs))
		for _, pair := range pairs {
			var key string
			if err := json.Unmarshal(pair[0], &key); err != nil {
				return nil, err
			}
			decoded, err := decodeNode(pair[1])
			if err != nil {
				return nil, err
			}
			out[key] = decoded
		}
		return out, nil
	default:
		return nil, fmt.Errorf("unknown sweep node type %q", node.Type)
	}
}
