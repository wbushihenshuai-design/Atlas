// Package desktop is the Go port of the desktop safety logic (P06):
// approval classification (services/desktop/action.py) and backend capability
// gating (services/desktop/capability.py). Pure policy logic, cross-language
// matchable. The canonical action hash stays with the owner during transition.
package desktop

import (
	"fmt"
	"strings"
)

// Error is a structured desktop error mirroring the Python DesktopError codes.
type Error struct {
	Code      string
	Message   string
	Retryable bool
}

func (e *Error) Error() string { return e.Message }

var readOnlyKinds = map[string]bool{"screenshot": true, "wait": true}
var alwaysIntents = map[string]bool{
	"submit": true, "send": true, "delete": true, "payment": true,
	"credential": true, "pay": true, "transfer": true,
}

func isTruthy(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case bool:
		return x
	case string:
		return x != ""
	case int:
		return x != 0
	case float64:
		return x != 0
	default:
		return true
	}
}

// ApprovalRequirement returns "never" | "policy" | "always" for a kind+arguments.
// Read-only needs no approval; side-effects need at least policy; submit/send/
// delete/payment/credential intent forces "always" (user personally approves).
func ApprovalRequirement(kind string, arguments map[string]any) string {
	if readOnlyKinds[kind] {
		return "never"
	}
	if intent, ok := arguments["intent"]; ok {
		if s, ok := intent.(string); ok && alwaysIntents[strings.ToLower(s)] {
			return "always"
		}
	}
	for key, value := range arguments {
		if alwaysIntents[strings.ToLower(key)] && isTruthy(value) {
			return "always"
		}
	}
	return "policy"
}

var defaultCapabilities = map[string]map[string]bool{
	"atspi_xtest": {
		"click": true, "double_click": true, "type": true, "key": true,
		"scroll": true, "screenshot": true, "launch": true, "wait": true, "enumerate": true,
	},
	"xdg_portal": {"screenshot": true, "click": true, "type": true, "key": true},
}

// AssertCapability gates an action by backend support; unsupported returns
// FEATURE_DISABLED (never a fake success). supported overrides the default probe.
func AssertCapability(backend, kind string, supported map[string]bool) error {
	caps := supported
	if caps == nil {
		caps = defaultCapabilities[backend]
	}
	if !caps[kind] {
		return &Error{Code: "FEATURE_DISABLED",
			Message: fmt.Sprintf("backend %s does not support action %s", backend, kind)}
	}
	return nil
}
