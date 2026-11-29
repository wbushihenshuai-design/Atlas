package toolslogic

// Cross-language alignment for models/service pure logic: pins produced by the
// REAL services/tools/models.py (parse_rfc3339, ToolCall validation, from_dict,
// public_error) and service.py (_check_scopes / _approval_required /
// _side_effecting) on CPython 3.12.10 win32 via testdata/probe_toolslogic.py.

import (
	"fmt"
	"reflect"
	"testing"
	"time"
)

// pyISO mirrors datetime.isoformat() for the UTC values ParseRFC3339 returns
// (fraction printed with 6 digits only when microseconds != 0).
func pyISO(t time.Time) string {
	u := t.UTC()
	out := u.Format("2006-01-02T15:04:05")
	if us := u.Nanosecond() / 1000; us != 0 {
		out += fmt.Sprintf(".%06d", us)
	}
	return out + "+00:00"
}

func TestParseRFC3339CrossLanguage(t *testing.T) {
	// Python-verified probe ts[*] / ts_nonstr[*].
	for _, tc := range tsPins {
		got, err := ParseRFC3339(tc.in)
		if tc.ok {
			if err != nil || pyISO(got) != tc.iso {
				t.Errorf("ParseRFC3339(%q) = %s,%v; Python-verified %s", tc.in, pyISO(got), err, tc.iso)
			}
			continue
		}
		checkError(t, "ParseRFC3339("+tc.in+")", err, tc.code, tc.message, false, "none", nil)
	}
	for _, tc := range tsNonstrPins {
		_, err := parseRFC3339Any(tc.in)
		checkError(t, "parseRFC3339Any", err, tc.code, tc.message, false, "none", nil)
	}
}

func TestToolCallCrossLanguage(t *testing.T) {
	// Python-verified probe call_* / fromdict_*: FromDict mirrors from_dict's
	// field-shape check plus the isinstance half of __post_init__, then the
	// full ValidateCall chain (identifiers, tool name/version, principal,
	// deadline, approval_ref, idempotency key, timeout/attempt).
	for _, tc := range callPins {
		_, err := FromDict(tc.input)
		if tc.ok {
			if err != nil {
				t.Errorf("%s err = %v; Python-verified ok", tc.name, err)
			}
			continue
		}
		checkError(t, tc.name, err, tc.code, tc.message, tc.retryable, tc.effectOutcome, tc.details)
	}
}

func TestPublicErrorCrossLanguage(t *testing.T) {
	// Python-verified probe public_error / public_error_nodetails.
	c := Call{RequestID: "req_00000000-0000-0000-0000-000000000001",
		RunID: "run_00000000-0000-0000-0000-000000000001"}
	e := &Error{Code: "FORBIDDEN", Message: "principal lacks a required tool scope",
		Details:       map[string]any{"required": []string{"artifacts:read", "tools:execute"}},
		EffectOutcome: "none"}
	if got := PublicError(c, e); !reflect.DeepEqual(got, publicErrorPin) {
		t.Errorf("PublicError = %v; Python-verified %v", got, publicErrorPin)
	}
	if got := PublicError(c, newError("NOT_FOUND", "tool is not registered: x")); !reflect.DeepEqual(got, publicErrorNoDetailsPin) {
		t.Errorf("PublicError(no details) = %v; Python-verified %v", got, publicErrorNoDetailsPin)
	}
}

func TestCheckScopesCrossLanguage(t *testing.T) {
	// Python-verified probe scopes_*: exact scope matching (no domain:*
	// expansion), UNAUTHENTICATED guards, FORBIDDEN sorted required details.
	reg, err := NewRegistry(nil)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	for _, tc := range scopesPins {
		spec, err := reg.Get(tc.tool, "1.0.0")
		if err != nil {
			t.Fatalf("%s: %v", tc.name, err)
		}
		err = CheckScopes(tc.principal, spec)
		if tc.ok {
			if err != nil {
				t.Errorf("%s err = %v; Python-verified ok", tc.name, err)
			}
			continue
		}
		checkError(t, tc.name, err, tc.code, tc.message, tc.retryable, tc.effectOutcome, tc.details)
	}
}

func TestApprovalRequiredCrossLanguage(t *testing.T) {
	// Python-verified probe approval_required[*]: always / never / policy with
	// a None, true, or false callback.
	reg, err := NewRegistry(nil)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	policies := map[string]func(Call, Spec) bool{
		"none":  nil,
		"true":  func(Call, Spec) bool { return true },
		"false": func(Call, Spec) bool { return false },
	}
	for _, tc := range approvalRequiredPins {
		spec, err := reg.Get(tc.tool, "1.0.0")
		if err != nil {
			t.Fatalf("approval_required[%s]: %v", tc.tool, err)
		}
		if got := ApprovalRequired(Call{}, spec, policies[tc.policy]); got != tc.want {
			t.Errorf("ApprovalRequired(%s,%s) = %v; Python-verified %v", tc.tool, tc.policy, got, tc.want)
		}
	}
}

func TestSideEffectingCrossLanguage(t *testing.T) {
	// Python-verified probe side_effecting[*].
	reg, err := NewRegistry(nil)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	for tool, want := range sideEffectingPins {
		spec, err := reg.Get(tool, "1.0.0")
		if err != nil {
			t.Fatalf("side_effecting[%s]: %v", tool, err)
		}
		if got := SideEffecting(spec); got != want {
			t.Errorf("SideEffecting(%s) = %v; Python-verified %v", tool, got, want)
		}
	}
}

func TestErrorHTTPStatusCrossLanguage(t *testing.T) {
	// Python-verified probe router_status: the full router._ERROR_STATUS map.
	for code, status := range routerStatusPin {
		if got := (&Error{Code: code}).HTTPStatus(); got != status {
			t.Errorf("HTTPStatus(%s) = %d; router-verified %d", code, got, status)
		}
	}
	if got := (&Error{Code: "UNKNOWN_CODE"}).HTTPStatus(); got != 500 {
		t.Errorf("HTTPStatus(unknown) = %d; router default 500", got)
	}
}
