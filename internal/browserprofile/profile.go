// Package browserprofile is the Go port of services/browser/profile.py (P05).
//
// Dedicated-profile isolation + launch policy: automation must use an
// application-owned non-default user-data-dir (Chrome 136+ ignores debugging
// flags against the default profile); never use a personal profile; the
// debugging port is ephemeral and read from DevToolsActivePort (no fixed
// fallback). Strangler-migration piece behind the same browser contract.
package browserprofile

import (
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
)

// Error is a structured browser error mirroring the Python BrowserError codes.
type Error struct {
	Code      string
	Message   string
	Retryable bool
}

func (e *Error) Error() string { return e.Message }

var sessionRe = regexp.MustCompile(`^[A-Za-z0-9._-]{1,128}$`)

// DedicatedProfileDir creates and returns an application-owned profile dir.
func DedicatedProfileDir(base, sessionID string) (string, error) {
	if !sessionRe.MatchString(sessionID) {
		return "", &Error{Code: "VALIDATION_FAILED", Message: "invalid browser session id"}
	}
	root, err := filepath.Abs(base)
	if err != nil {
		return "", &Error{Code: "VALIDATION_FAILED", Message: "invalid base directory"}
	}
	profile := filepath.Join(root, sessionID)
	rel, err := filepath.Rel(root, profile)
	if err != nil || rel == "." || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
		return "", &Error{Code: "FORBIDDEN", Message: "browser profile must live under the application-owned base"}
	}
	if err := os.MkdirAll(profile, 0o700); err != nil {
		return "", &Error{Code: "INTERNAL", Message: "cannot create profile directory"}
	}
	return profile, nil
}

// AssertNotPersonal refuses a profile that is, or sits inside, a personal root.
func AssertNotPersonal(profileDir string, personalRoots []string) error {
	target, _ := filepath.Abs(profileDir)
	for _, root := range personalRoots {
		personal, _ := filepath.Abs(root)
		if target == personal || strings.HasPrefix(target, personal+string(filepath.Separator)) {
			return &Error{Code: "FORBIDDEN", Message: "refusing to use a personal browser profile"}
		}
	}
	return nil
}

// LaunchArgs returns Chromium flags for an isolated, visible-by-default session.
func LaunchArgs(profileDir string, headless bool) []string {
	args := []string{
		"--user-data-dir=" + profileDir,
		"--remote-debugging-port=0",
		"--remote-debugging-address=127.0.0.1",
		"--no-first-run",
		"--no-default-browser-check",
		"--disable-background-networking",
		"--disable-component-update",
		"--disable-sync",
		"--metrics-recording-only",
	}
	if headless {
		args = append(args, "--headless=new")
	}
	return args
}

// ReadDevToolsEndpoint reads (port, browser_ws_path) from DevToolsActivePort.
func ReadDevToolsEndpoint(profileDir string) (int, string, error) {
	data, err := os.ReadFile(filepath.Join(profileDir, "DevToolsActivePort"))
	if err != nil {
		return 0, "", &Error{Code: "CDP_PORT_UNAVAILABLE", Message: "DevToolsActivePort not present yet", Retryable: true}
	}
	lines := strings.Split(strings.TrimSpace(string(data)), "\n")
	if len(lines) == 0 || strings.TrimSpace(lines[0]) == "" {
		return 0, "", &Error{Code: "CDP_PORT_UNAVAILABLE", Message: "DevToolsActivePort is empty", Retryable: true}
	}
	port, err := strconv.Atoi(strings.TrimSpace(lines[0]))
	if err != nil || port < 1 || port > 65535 {
		return 0, "", &Error{Code: "CDP_PORT_UNAVAILABLE", Message: "DevToolsActivePort has no valid port"}
	}
	wsPath := ""
	if len(lines) > 1 {
		wsPath = strings.TrimSpace(lines[1])
	}
	return port, wsPath, nil
}
