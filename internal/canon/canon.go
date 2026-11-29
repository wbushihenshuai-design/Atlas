// Package canon is the Go canonical-JSON hashing for action approval binding
// (Go port of services/desktop/action.py canonical_action_sha256).
//
// Matches Python json.dumps(sort_keys=True, separators=(",",":"),
// ensure_ascii=False) for strings/ints/bools/nested maps: sorted keys, compact,
// raw UTF-8, no HTML escaping. Float formatting and U+2028/U+2029 are known
// cross-language edge cases (action arguments are typically strings/ints/bools);
// the cross-language test pins the verified baseline.
package canon

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
)

// CanonicalJSON marshals v with sorted keys, compact separators, raw UTF-8 and
// no HTML escaping (the trailing encoder newline is trimmed).
func CanonicalJSON(v any) ([]byte, error) {
	var buf bytes.Buffer
	encoder := json.NewEncoder(&buf)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(v); err != nil {
		return nil, err
	}
	return bytes.TrimRight(buf.Bytes(), "\n"), nil
}

// ActionSHA256 binds an approval to the canonical desktop action fields.
func ActionSHA256(desktopSessionID string, target map[string]any, kind string,
	arguments map[string]any, workspaceID string) (string, error) {
	payload := map[string]any{
		"desktop_session_id": desktopSessionID,
		"target":             target,
		"kind":               kind,
		"arguments":          arguments,
		"workspace_id":       workspaceID,
	}
	data, err := CanonicalJSON(payload)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:]), nil
}
