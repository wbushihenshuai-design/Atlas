package browserprofile

import (
	"errors"
	"os"
	"path/filepath"
	"testing"
)

func TestDedicatedProfileDir(t *testing.T) {
	base := t.TempDir()
	p, err := DedicatedProfileDir(base, "sess1")
	if err != nil {
		t.Fatal(err)
	}
	if p != filepath.Join(base, "sess1") {
		t.Errorf("bad path %s", p)
	}
	if _, err := os.Stat(p); err != nil {
		t.Errorf("profile not created: %v", err)
	}
}

func TestInvalidSessionID(t *testing.T) {
	base := t.TempDir()
	for _, sid := range []string{"../evil", "a/b", ""} {
		if _, err := DedicatedProfileDir(base, sid); err == nil {
			t.Errorf("expected error for %q", sid)
		}
	}
}

func TestAssertNotPersonal(t *testing.T) {
	base := t.TempDir()
	personal := filepath.Join(base, "personal")
	if err := os.MkdirAll(personal, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := AssertNotPersonal(filepath.Join(personal, "Default"), []string{personal}); err == nil {
		t.Error("expected refusal of personal profile")
	}
	dedicated := filepath.Join(base, "app", "s1")
	if err := AssertNotPersonal(dedicated, []string{personal}); err != nil {
		t.Errorf("dedicated profile refused: %v", err)
	}
}

func TestLaunchArgsIsolatedEphemeral(t *testing.T) {
	args := LaunchArgs("/tmp/p", false)
	found := map[string]bool{}
	for _, a := range args {
		found[a] = true
	}
	if !found["--remote-debugging-port=0"] {
		t.Error("missing ephemeral debugging port")
	}
	if !found["--user-data-dir=/tmp/p"] {
		t.Error("missing dedicated user-data-dir")
	}
	if !found["--remote-debugging-address=127.0.0.1"] {
		t.Error("missing loopback debugging address")
	}
	for _, a := range args {
		if a != "--remote-debugging-port=0" && len(a) > 24 && a[:24] == "--remote-debugging-port=" {
			t.Errorf("fixed debugging port emitted: %s", a)
		}
	}
}

func TestReadDevToolsEndpoint(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "DevToolsActivePort"), []byte("9222\n/devtools/browser/abc\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	port, ws, err := ReadDevToolsEndpoint(dir)
	if err != nil || port != 9222 || ws != "/devtools/browser/abc" {
		t.Errorf("got %d %q %v", port, ws, err)
	}
}

func TestReadDevToolsMissingRetryable(t *testing.T) {
	dir := t.TempDir()
	_, _, err := ReadDevToolsEndpoint(dir)
	var be *Error
	if !errors.As(err, &be) || be.Code != "CDP_PORT_UNAVAILABLE" || !be.Retryable {
		t.Errorf("expected retryable CDP_PORT_UNAVAILABLE, got %v", err)
	}
}

func TestReadDevToolsInvalidPort(t *testing.T) {
	for _, content := range []string{"notaport\n", "99999\n", "0\n", ""} {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "DevToolsActivePort"), []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
		_, _, err := ReadDevToolsEndpoint(dir)
		var be *Error
		if !errors.As(err, &be) || be.Code != "CDP_PORT_UNAVAILABLE" {
			t.Errorf("expected CDP_PORT_UNAVAILABLE for %q, got %v", content, err)
		}
	}
}
