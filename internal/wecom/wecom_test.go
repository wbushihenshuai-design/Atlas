package wecom

import (
	"crypto/sha1"
	"encoding/hex"
	"errors"
	"sort"
	"strings"
	"testing"
)

const (
	token = "tok"
	ts    = "1000000"
	nonce = "nonce"
	enc   = "encrypted-body"
)

func TestComputeSignatureMatchesSortedSHA1(t *testing.T) {
	parts := []string{token, ts, nonce, enc}
	sort.Strings(parts)
	sum := sha1.Sum([]byte(strings.Join(parts, "")))
	expected := hex.EncodeToString(sum[:])
	got := ComputeSignature(token, ts, nonce, enc)
	if got != expected {
		t.Errorf("got %s want %s", got, expected)
	}
	// Cross-language alignment: identical to services/wecom/security.py for the
	// same inputs (Python compute_signature verified value).
	if got != "b33716bdbbee4a7f3116dd028d488c55befeba9e" {
		t.Errorf("cross-language signature mismatch: %s", got)
	}
}

func TestVerifyValid(t *testing.T) {
	sig := ComputeSignature(token, ts, nonce, enc)
	if err := VerifySignature(token, ts, nonce, enc, sig, 300, 1000000); err != nil {
		t.Errorf("expected valid, got %v", err)
	}
}

func TestVerifyTampered(t *testing.T) {
	err := VerifySignature(token, ts, nonce, enc, strings.Repeat("0", 40), 300, 1000000)
	var we *Error
	if !errors.As(err, &we) || we.Code != "SIGNATURE_INVALID" {
		t.Errorf("expected SIGNATURE_INVALID, got %v", err)
	}
}

func TestVerifyExpired(t *testing.T) {
	sig := ComputeSignature(token, ts, nonce, enc)
	err := VerifySignature(token, ts, nonce, enc, sig, 300, 1000000+400)
	var we *Error
	if !errors.As(err, &we) || we.Code != "TIMESTAMP_EXPIRED" {
		t.Errorf("expected TIMESTAMP_EXPIRED, got %v", err)
	}
}

func TestVerifyNonIntegerTimestamp(t *testing.T) {
	sig := ComputeSignature(token, "abc", nonce, enc)
	err := VerifySignature(token, "abc", nonce, enc, sig, 300, 1000000)
	var we *Error
	if !errors.As(err, &we) || we.Code != "TIMESTAMP_INVALID" {
		t.Errorf("expected TIMESTAMP_INVALID, got %v", err)
	}
}

func TestDedup(t *testing.T) {
	store := NewDedupStore(100)
	if !store.Claim("wecom", "msg1") {
		t.Error("first claim should be true")
	}
	if store.Claim("wecom", "msg1") {
		t.Error("duplicate claim should be false")
	}
	if !store.Claim("wecom", "msg2") {
		t.Error("distinct message should be true")
	}
	if !store.Claim("other", "msg1") {
		t.Error("distinct channel should be true")
	}
}

func TestDedupBounded(t *testing.T) {
	store := NewDedupStore(2)
	store.Claim("wecom", "a")
	store.Claim("wecom", "b")
	store.Claim("wecom", "c") // evicts a
	if len(store.seen) != 2 {
		t.Errorf("expected bounded size 2, got %d", len(store.seen))
	}
}

func TestMapPrincipal(t *testing.T) {
	p1 := MapPrincipal("wecom", "user1", "ws_x")
	pid, _ := p1["principal_id"].(string)
	if !strings.HasPrefix(pid, "chn_") {
		t.Errorf("expected chn_ prefix, got %s", pid)
	}
	if p1["kind"] != "channel" || p1["workspace_id"] != "ws_x" {
		t.Errorf("bad principal: %v", p1)
	}
	p2 := MapPrincipal("wecom", "user1", "ws_x")
	if p2["principal_id"] != p1["principal_id"] {
		t.Error("mapping must be deterministic")
	}
	p3 := MapPrincipal("wecom", "user2", "ws_x")
	if p3["principal_id"] == p1["principal_id"] {
		t.Error("different users must map to different principals")
	}
}
