package legacysessions

// Gateway legacy target pins. probe "sessions_url" comes from the REAL
// services.gateway.legacy._sessions_url (duck-typed state/request); probe
// "legacy_router_routes" / "run_router_sessions_routes" come from the REAL
// create_legacy_router and create_router route tables.

import (
	"reflect"
	"testing"

	"atlas/internal/gatewaylogic"
)

type urlPin struct {
	Raised     bool    `json:"raised"`
	Value      *string `json:"value"`
	Kind       string  `json:"kind"`
	StatusCode int     `json:"status_code"`
	Code       string  `json:"code"`
	Message    string  `json:"message"`
	Retryable  bool    `json:"retryable"`
}

type routePin struct {
	Path    string   `json:"path"`
	Methods []string `json:"methods"`
}

func TestSessionsURLCrossLanguage(t *testing.T) {
	var pin map[string]urlPin
	decodePin(t, "sessions_url", &pin)

	cases := []struct {
		name     string
		config   SessionsURLConfig
		internal string
		query    string
	}{
		{"disabled", SessionsURLConfig{RunURL: "http://127.0.0.1:8102"}, "/internal/v1/sessions", "limit=5"},
		{"no_query", SessionsURLConfig{RunURL: "http://127.0.0.1:8102", SessionsV1: true}, "/internal/v1/sessions", ""},
		{"with_query", SessionsURLConfig{RunURL: "http://127.0.0.1:8102", SessionsV1: true}, "/internal/v1/sessions", "a=1&b=2"},
		{"trailing_slash", SessionsURLConfig{RunURL: "http://127.0.0.1:8102/", SessionsV1: true}, "/internal/v1/sessions/", "x=1"},
		{"messages", SessionsURLConfig{RunURL: "http://run:8102", SessionsV1: true}, "/internal/v1/sessions/s_0123456789ab/messages", ""},
		{"missing_upstream", SessionsURLConfig{SessionsV1: true}, "/internal/v1/sessions", ""},
	}
	for _, testCase := range cases {
		testCase := testCase
		want, ok := pin[testCase.name]
		if !ok {
			t.Fatalf("missing probe pin %q", testCase.name)
		}
		t.Run(testCase.name, func(t *testing.T) {
			url, enabled, err := testCase.config.InternalURL(testCase.internal, testCase.query)
			if want.Raised {
				if !enabled {
					t.Errorf("enabled = %v; the opt-in flag was on", enabled)
				}
				gatewayErr, ok := err.(*gatewaylogic.Error)
				if !ok {
					t.Errorf("error is %T; Python raised GatewayError", err)
					return
				}
				if gatewayErr.StatusCode != want.StatusCode || gatewayErr.Code != want.Code ||
					gatewayErr.Message != want.Message || gatewayErr.Retryable != want.Retryable {
					t.Errorf("error = {%d %s %q retryable=%v}; Python = {%d %s %q retryable=%v}",
						gatewayErr.StatusCode, gatewayErr.Code, gatewayErr.Message,
						gatewayErr.Retryable, want.StatusCode, want.Code, want.Message, want.Retryable)
				}
				return
			}
			if err != nil {
				t.Errorf("unexpected error %v", err)
				return
			}
			if want.Value == nil {
				if enabled || url != "" {
					t.Errorf("Go returned (%q, enabled=%v); Python returned None (keep the M1 default)", url, enabled)
				}
				return
			}
			if !enabled || url != *want.Value {
				t.Errorf("Go = (%q, enabled=%v); Python = %q", url, enabled, *want.Value)
			}
		})
	}
	if RunUpstreamMessage != "run upstream is not configured" {
		t.Errorf("RunUpstreamMessage = %q; Python-verified %q", RunUpstreamMessage, "run upstream is not configured")
	}
}

func TestLegacyQuartetRouteTableCrossLanguage(t *testing.T) {
	expected := []LegacyRoute{
		{Name: "sessions", Method: "GET",
			LegacyPath: "/api/sessions", InternalPath: "/internal/v1/sessions", SessionsV1: true},
		{Name: "session_messages", Method: "GET",
			LegacyPath: "/api/sessions/{sid}/messages", InternalPath: "/internal/v1/sessions/{sid}/messages",
			SessionsV1: true},
		{Name: "compact", Method: "POST",
			LegacyPath: "/api/compact", InternalPath: "/internal/v1/sessions/{sid}/compact", SessionsV1: false},
		{Name: "stats", Method: "GET",
			LegacyPath: "/status", InternalPath: "/internal/v1/stats", SessionsV1: false},
	}
	if got := LegacyRoutes(); !reflect.DeepEqual(got, expected) {
		t.Errorf("LegacyRoutes() = %+v; want %+v", got, expected)
	}

	// The legacy surface half of the table must exist in the REAL gateway router.
	var legacyPins []routePin
	decodePin(t, "legacy_router_routes", &legacyPins)
	legacySet := map[string]bool{}
	for _, route := range legacyPins {
		for _, method := range route.Methods {
			legacySet[method+" "+route.Path] = true
		}
	}
	// The internal half must exist in the REAL run router.
	var runPins []routePin
	decodePin(t, "run_router_sessions_routes", &runPins)
	runSet := map[string]bool{}
	for _, route := range runPins {
		for _, method := range route.Methods {
			runSet[method+" "+route.Path] = true
		}
	}
	for _, route := range LegacyRoutes() {
		if !legacySet[route.Method+" "+route.LegacyPath] {
			t.Errorf("route %q legacy target %s %s is not in the pinned legacy router table (%v)",
				route.Name, route.Method, route.LegacyPath, legacySet)
		}
		if !runSet[route.Method+" "+route.InternalPath] {
			t.Errorf("route %q internal target %s %s is not in the pinned run router table (%v)",
				route.Name, route.Method, route.InternalPath, runSet)
		}
	}

	// Name lookup and path parameter rendering.
	messagesRoute, ok := LegacyRouteByName("session_messages")
	if !ok {
		t.Fatal("session_messages route missing")
	}
	if got := messagesRoute.LegacyTarget("s_0123456789ab", ""); got != "/api/sessions/s_0123456789ab/messages" {
		t.Errorf("LegacyTarget = %q", got)
	}
	if got := messagesRoute.LegacyTarget("s_0123456789ab", "a=1"); got != "/api/sessions/s_0123456789ab/messages?a=1" {
		t.Errorf("LegacyTarget with query = %q", got)
	}
	if got := messagesRoute.InternalTarget("s_0123456789ab"); got != "/internal/v1/sessions/s_0123456789ab/messages" {
		t.Errorf("InternalTarget = %q", got)
	}
	compactRoute, _ := LegacyRouteByName("compact")
	if got := compactRoute.InternalTarget("s_0123456789ab"); got != "/internal/v1/sessions/s_0123456789ab/compact" {
		t.Errorf("compact InternalTarget = %q", got)
	}
	statsRoute, _ := LegacyRouteByName("stats")
	if got := statsRoute.LegacyTarget("ignored", ""); got != "/status" {
		t.Errorf("stats LegacyTarget = %q (the legacy status surface ignores sid)", got)
	}
	if _, ok := LegacyRouteByName("memory_search"); ok {
		t.Errorf("memory_search is not part of the session quartet")
	}
}
