// Package wecom is the Go port of services/wecom (P16 inbound security core).
//
// Signature = SHA1(sort(token,timestamp,nonce,encrypt)) — deterministic and
// cross-language matchable with the Python owner. Constant-time comparison +
// timestamp freshness before reading the body; dedup by (channel,
// external_message_id); external users map to a server-bound chn_ principal.
package wecom

import (
	"crypto/sha1"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"sort"
	"strconv"
	"strings"
	"time"
)

// Error is a structured WeCom error mirroring the Python WecomError codes.
type Error struct {
	Code      string
	Message   string
	Retryable bool
}

func (e *Error) Error() string { return e.Message }

// ComputeSignature returns SHA1 of the sorted concatenation of the four parts.
func ComputeSignature(token, timestamp, nonce, encrypt string) string {
	parts := []string{token, timestamp, nonce, encrypt}
	sort.Strings(parts)
	sum := sha1.Sum([]byte(strings.Join(parts, "")))
	return hex.EncodeToString(sum[:])
}

// VerifySignature checks the signature (constant-time) and timestamp freshness.
// now is injectable for tests; 0 means time.Now().
func VerifySignature(token, timestamp, nonce, encrypt, msgSignature string, maxAgeSeconds, now float64) error {
	expected := ComputeSignature(token, timestamp, nonce, encrypt)
	if subtle.ConstantTimeCompare([]byte(expected), []byte(msgSignature)) != 1 {
		return &Error{Code: "SIGNATURE_INVALID", Message: "wecom signature mismatch"}
	}
	ts, err := strconv.ParseInt(timestamp, 10, 64)
	if err != nil {
		return &Error{Code: "TIMESTAMP_INVALID", Message: "wecom timestamp is not an integer"}
	}
	if now == 0 {
		now = float64(time.Now().Unix())
	}
	diff := now - float64(ts)
	if diff < 0 {
		diff = -diff
	}
	if diff > maxAgeSeconds {
		return &Error{Code: "TIMESTAMP_EXPIRED", Message: "wecom timestamp outside the freshness window"}
	}
	return nil
}

// MapPrincipal maps an external user to a deterministic channel principal with
// server-bound workspace and minimal scope (never the callback's self-report).
func MapPrincipal(channel, externalUserID, workspaceID string) map[string]any {
	sum := sha256.Sum256([]byte(channel + ":" + externalUserID))
	digest := hex.EncodeToString(sum[:])[:32]
	return map[string]any{
		"principal_id": "chn_" + digest,
		"kind":         "channel",
		"scopes":       []string{"run:write"},
		"workspace_id": workspaceID,
	}
}

// DedupStore is a bounded FIFO dedup of (channel, external_message_id).
// Production must persist uniquely across restarts; this models claim semantics.
type DedupStore struct {
	seen  map[[2]string]bool
	order [][2]string
	max   int
}

func NewDedupStore(maxEntries int) *DedupStore {
	if maxEntries < 1 {
		maxEntries = 1
	}
	return &DedupStore{seen: map[[2]string]bool{}, max: maxEntries}
}

// Claim returns true the first time a message is seen, false for a duplicate.
func (d *DedupStore) Claim(channel, externalMessageID string) bool {
	key := [2]string{channel, externalMessageID}
	if d.seen[key] {
		return false
	}
	d.seen[key] = true
	d.order = append(d.order, key)
	if len(d.order) > d.max {
		oldest := d.order[0]
		d.order = d.order[1:]
		delete(d.seen, oldest)
	}
	return true
}
