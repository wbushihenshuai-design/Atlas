package legacysessions

// Legacy session-id pins. probe "ensure_session" comes from the REAL
// store.ensure_session (uuid4 patched to a fixed hex), "session_id_re" from the
// REAL services.run.ids.SESSION_ID_RE, and "run_router_sid_guard" from the REAL
// router endpoint functions (400 VALIDATION_FAILED envelope).

import (
	"reflect"
	"testing"
)

type guardPin struct {
	Raised     bool    `json:"raised"`
	Seen       [][]any `json:"seen"`
	Kind       string  `json:"kind"`
	StatusCode int     `json:"status_code"`
	Code       string  `json:"code"`
	Message    string  `json:"message"`
	Retryable  bool    `json:"retryable"`
	Value      any     `json:"value"`
}

func TestSessionIDPatternCrossLanguage(t *testing.T) {
	var pin []struct {
		SID   string `json:"sid"`
		Valid bool   `json:"valid"`
	}
	decodePin(t, "session_id_re", &pin)
	if len(pin) == 0 {
		t.Fatal("empty pin")
	}
	for _, testCase := range pin {
		testCase := testCase
		t.Run(testCase.SID, func(t *testing.T) {
			if got := ValidSessionID(testCase.SID); got != testCase.Valid {
				t.Errorf("ValidSessionID(%q) = %v; Python-verified %v", testCase.SID, got, testCase.Valid)
			}
			err := ValidateSessionID(testCase.SID)
			if testCase.Valid {
				if err != nil {
					t.Errorf("ValidateSessionID(%q) = %v; Python-verified valid", testCase.SID, err)
				}
				return
			}
			runErr := mustRunError(t, err)
			if runErr.StatusCode != 400 || runErr.Code != "VALIDATION_FAILED" ||
				runErr.Message != SessionIDMessage || runErr.Retryable {
				t.Errorf("%q: error = {%d %s %q retryable=%v}; Python-verified {400 VALIDATION_FAILED %q false}",
					testCase.SID, runErr.StatusCode, runErr.Code, runErr.Message, runErr.Retryable, SessionIDMessage)
			}
		})
	}
}

func TestRunRouterSessionGuardCrossLanguage(t *testing.T) {
	var pin map[string]guardPin
	decodePin(t, "run_router_sid_guard", &pin)
	if len(pin) == 0 {
		t.Fatal("empty pin")
	}
	for sid, want := range pin {
		sid, want := sid, want
		t.Run(sid, func(t *testing.T) {
			err := ValidateSessionID(sid)
			if want.Raised {
				runErr := mustRunError(t, err)
				if runErr.StatusCode != want.StatusCode || runErr.Code != want.Code ||
					runErr.Message != want.Message || runErr.Retryable != want.Retryable {
					t.Errorf("%q: Go guard = {%d %s %q retryable=%v}; Python router = {%d %s %q retryable=%v}",
						sid, runErr.StatusCode, runErr.Code, runErr.Message, runErr.Retryable,
						want.StatusCode, want.Code, want.Message, want.Retryable)
				}
				return
			}
			if err != nil {
				t.Errorf("%q: Go guard rejected a sid the Python router accepted (%v)", sid, err)
			}
			// The Python router reached service.messages(sid, ctx) for valid sids.
			if len(want.Seen) != 1 || want.Seen[0][0] != "messages" || want.Seen[0][1] != sid {
				t.Errorf("%q: pin sanity: seen = %v", sid, want.Seen)
			}
		})
	}
}

func TestRunRouterCompactGuardCrossLanguage(t *testing.T) {
	var pin struct {
		Invalid guardPin `json:"invalid"`
		Valid   guardPin `json:"valid"`
	}
	decodePin(t, "run_router_sid_guard_compact", &pin)

	runErr := mustRunError(t, ValidateSessionID("s_0123456789AB"))
	if runErr.StatusCode != pin.Invalid.StatusCode || runErr.Code != pin.Invalid.Code ||
		runErr.Message != pin.Invalid.Message {
		t.Errorf("compact invalid guard = {%d %s %q}; Python router = {%d %s %q}",
			runErr.StatusCode, runErr.Code, runErr.Message,
			pin.Invalid.StatusCode, pin.Invalid.Code, pin.Invalid.Message)
	}
	if err := ValidateSessionID("s_0123456789ab"); err != nil {
		t.Errorf("compact valid sid rejected: %v", err)
	}
	if len(pin.Valid.Seen) != 1 || pin.Valid.Seen[0][0] != "compact" || pin.Valid.Seen[0][1] != "s_0123456789ab" {
		t.Errorf("pin sanity: valid seen = %v", pin.Valid.Seen)
	}
}

func TestEnsureSessionIDCrossLanguage(t *testing.T) {
	var pin struct {
		Generated      string   `json:"generated"`
		GeneratedEmpty string   `json:"generated_empty"`
		Explicit       string   `json:"explicit"`
		ExplicitAgain  string   `json:"explicit_again"`
		Rows           []string `json:"rows"`
	}
	decodePin(t, "ensure_session", &pin)

	// uuid.uuid4().hex[:12] == "0123456789ab" in the probe (patched uuid4).
	const hex12 = "0123456789ab"
	if got := NewLegacySID(hex12); got != pin.Generated {
		t.Errorf("NewLegacySID = %q; Python-verified %q", got, pin.Generated)
	}
	generate := func() string { return NewLegacySID(hex12) }
	if got := EnsureSessionID(nil, generate); got != pin.Generated {
		t.Errorf("EnsureSessionID(nil) = %q; Python-verified %q", got, pin.Generated)
	}
	empty := ""
	if got := EnsureSessionID(&empty, generate); got != pin.GeneratedEmpty {
		t.Errorf("EnsureSessionID(\"\") = %q; Python-verified %q", got, pin.GeneratedEmpty)
	}
	called := false
	explicit := "s_0123456789ab"
	if got := EnsureSessionID(&explicit, func() string { called = true; return "s_should_not_matter" }); got != pin.Explicit {
		t.Errorf("EnsureSessionID(explicit) = %q; Python-verified %q", got, pin.Explicit)
	}
	if called {
		t.Errorf("EnsureSessionID generated a new id although a sid was supplied")
	}
	if !reflect.DeepEqual(pin.Rows, []string{"s_0123456789ab"}) {
		t.Errorf("pin sanity: the same sid must resolve to one row, got %v", pin.Rows)
	}
	if !ValidSessionID(NewLegacySID(hex12)) {
		t.Errorf("generated legacy sid does not match SESSION_ID_RE")
	}
}
