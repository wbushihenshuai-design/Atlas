package gatewayhealth

// Cross-language alignment: every expected value in this file is a literal pin
// produced by running the REAL services/gateway/health.py on CPython 3.12.10
// (win32) + httpx 0.28.1 from the repo root via
// internal/gatewayhealth/testdata/probe_gatewayhealth.py (output captured in
// testdata/probe_gatewayhealth.out.jsonl; two consecutive runs byte-match). No
// owner source file is modified: the probe substitutes only the clock
// (time.monotonic scripted, utc_now_iso frozen) and drives real httpx over
// httpx.MockTransport, so no socket is opened.
//
// The pins in pins_test.go are the probe's `out` objects verbatim (sorted keys);
// helpers below decode the fields each test asserts. Order-sensitive payloads
// are pinned as compact JSON strings and compared against
// runevents.EncodeJSON of the Go projection, which is the byte-exact check.
//
// Mirrored quirks pinned here (documented in the package doc, not "fixed"):
// latency_ms is round((now-started)*1000, 2) over CPython's exact-double
// rounding; the legacy fallback is a strict `remaining > 0.01` on the float
// subtraction (so a 0.49s remaining fails while 0.489s passes); ready_payload
// DISCARDS the probed checks when config_error is truthy and treats the empty
// mapping as "ok"; ready_payload never reads its config argument; status_payload
// reports degraded for any non-ok check but still returns 200 when ready.

import (
	"encoding/json"
	"math"
	"reflect"
	"strconv"
	"testing"
	"time"

	"atlas/internal/configlogic"
	"atlas/internal/runevents"
)

const (
	// probeFrozenISO is the probe's frozen utc_now_iso() value.
	probeFrozenISO = "2026-01-02T03:04:05Z"
)

// probePins assembles the generated flat (case, out) list into a lookup map.
var probePins = func() map[string]string {
	pins := make(map[string]string, len(probePinList)/2)
	for index := 0; index+1 < len(probePinList); index += 2 {
		pins[probePinList[index]] = probePinList[index+1]
	}
	return pins
}()

func pinRaw(t *testing.T, name string) []byte {
	t.Helper()
	raw, ok := probePins[name]
	if !ok {
		t.Fatalf("no probe pin for case %q", name)
	}
	return []byte(raw)
}

func decodePin(t *testing.T, name string, target any) {
	t.Helper()
	if err := json.Unmarshal(pinRaw(t, name), target); err != nil {
		t.Fatalf("probe pin %q does not decode: %v", name, err)
	}
}

// --------------------------------------------------------------- latency pins

type latencyPins struct {
	Deltas    []float64 `json:"deltas"`
	Latencies []float64 `json:"latencies"`
}

func TestLatencyArithmeticCrossLanguage(t *testing.T) {
	for _, caseName := range []string{"latency_deltas", "latency_sweep"} {
		var pins latencyPins
		decodePin(t, caseName, &pins)
		if len(pins.Deltas) != len(pins.Latencies) {
			t.Fatalf("%s: %d deltas vs %d latencies", caseName, len(pins.Deltas), len(pins.Latencies))
		}
		started := 1000.0
		if caseName == "latency_sweep" {
			started = 17.25
		}
		for index, delta := range pins.Deltas {
			got := ProbeLatencyMS(started, started+delta)
			if got != pins.Latencies[index] {
				t.Errorf("%s[%d]: ProbeLatencyMS(%.17g) = %.17g, Python %.17g",
					caseName, index, delta, got, pins.Latencies[index])
			}
		}
	}
}

func TestRoundLatencySpecialValues(t *testing.T) {
	// Python round(nan, 2) is nan and round(inf, 2) is inf: the formatter's
	// special spellings round-trip through ParseFloat.
	if got := RoundLatencyMS(math.NaN()); !math.IsNaN(got) {
		t.Errorf("RoundLatencyMS(NaN) = %v", got)
	}
	if got := RoundLatencyMS(math.Inf(1)); !math.IsInf(got, 1) {
		t.Errorf("RoundLatencyMS(+Inf) = %v", got)
	}
	if got := RoundLatencyMS(math.Inf(-1)); !math.IsInf(got, -1) {
		t.Errorf("RoundLatencyMS(-Inf) = %v", got)
	}
	// -0.0 keeps its sign through the decimal round-trip, like CPython.
	if got := RoundLatencyMS(math.Copysign(0, -1)); got != 0 || !math.Signbit(got) {
		t.Errorf("RoundLatencyMS(-0.0) = %v (signbit %v)", got, math.Signbit(got))
	}
}

// ----------------------------------------------------------- probe -> check pins

type probeResultCase struct {
	Failure *struct {
		Raised  string `json:"raised"`
		Message string `json:"message"`
	} `json:"failure"`
	Check    *string  `json:"check"`
	Name     string   `json:"name"`
	Requests []string `json:"requests"`
	Calls    int      `json:"calls"`
}

func TestProbeStatusMappingCrossLanguage(t *testing.T) {
	var pins map[string]probeResultCase
	decodePin(t, "probe_results", &pins)

	// The Go mirror of PROBE_SCENARIOS: (name, status code, exception class name,
	// scripted now reading). started is 5.0 for every case in the probe.
	scenarios := map[string]struct {
		name      string
		status    int
		errorName string
		now       float64
	}{
		"ok_200":           {"run", 200, "", 5.012345},
		"created_201":      {"run", 201, "", 5.004},
		"no_content_204":   {"run", 204, "", 5.0},
		"not_found_v1":     {"run", 404, "", 5.25},
		"server_error_500": {"run", 500, "", 5.4999},
		"redirect_307":     {"model", 307, "", 5.0001},
		"connect_error":    {"run", 0, "ConnectError", 5.1},
		"read_timeout":     {"run", 0, "ReadTimeout", 5.3},
		"connect_timeout":  {"run", 0, "ConnectTimeout", 5.2},
		"asyncio_timeout":  {"run", 0, "TimeoutError", 5.4},
		"pool_timeout":     {"run", 0, "PoolTimeout", 5.05},
		"write_error":      {"run", 0, "WriteError", 5.0},
	}
	for label, scenario := range scenarios {
		pin, ok := pins[label]
		if !ok {
			t.Fatalf("probe pin for %q missing", label)
		}
		if pin.Failure != nil {
			t.Errorf("%s: Python probe raised %s", label, pin.Failure.Raised)
			continue
		}
		if pin.Name != scenario.name {
			t.Errorf("%s: pinned name %q, want %q", label, pin.Name, scenario.name)
		}
		if !reflect.DeepEqual(pin.Requests, []string{"/health/live"}) {
			t.Errorf("%s: pinned requests %v, want one /health/live", label, pin.Requests)
		}
		if pin.Calls != 2 {
			t.Errorf("%s: pinned monotonic calls %d, want 2 (started + latency)", label, pin.Calls)
		}
		check := ProbeObservation(5.0, scenario.now, scenario.status, scenario.errorName)
		encoded, err := runevents.EncodeJSON(check.Obj())
		if err != nil {
			t.Fatalf("%s: encode: %v", label, err)
		}
		if pin.Check == nil || encoded != *pin.Check {
			t.Errorf("%s: Go check %s, Python %v", label, encoded, pin.Check)
		}
	}
}

func TestProbeNonHTTPExceptionIsPythonOnly(t *testing.T) {
	// Python: a non-httpx exception escapes _probe (and gather/check_upstreams
	// raises). Go has no arbitrary-exception seam: UpstreamCheck only takes the
	// exception CLASS NAME the owner maps to an error check, so this pin records
	// the Python behaviour without a Go counterpart to assert (documented in the
	// package doc under "Known divergences").
	var pin struct {
		Raised   string   `json:"raised"`
		Message  string   `json:"message"`
		Requests []string `json:"requests"`
		Calls    int      `json:"calls"`
	}
	decodePin(t, "probe_non_http_exception", &pin)
	if pin.Raised != "RuntimeError" || pin.Message != "unexpected" {
		t.Errorf("pinned Python escape = %q/%q", pin.Raised, pin.Message)
	}
	if !reflect.DeepEqual(pin.Requests, []string{"/health/live"}) {
		t.Errorf("pinned requests = %v", pin.Requests)
	}
	if pin.Calls != 1 { // only `started` is read before the raise
		t.Errorf("pinned monotonic calls = %d, want 1", pin.Calls)
	}
}

func TestUpstreamCheckShapes(t *testing.T) {
	// Direct unit checks of the two dict shapes _probe returns (also covered by
	// the pins above): erroring checks append "error" LAST, ok checks do not.
	ok := UpstreamCheck(200, "", 12.5)
	encoded, err := runevents.EncodeJSON(ok.Obj())
	if err != nil {
		t.Fatalf("encode ok: %v", err)
	}
	if want := `{"status":"ok","latency_ms":12.5}`; encoded != want {
		t.Errorf("ok check = %s, want %s", encoded, want)
	}
	failed := UpstreamCheck(503, "", 0.25)
	encoded, err = runevents.EncodeJSON(failed.Obj())
	if err != nil {
		t.Fatalf("encode failed: %v", err)
	}
	if want := `{"status":"error","latency_ms":0.25,"error":"HTTP 503"}`; encoded != want {
		t.Errorf("error check = %s, want %s", encoded, want)
	}
}

// -------------------------------------------------------- legacy fallback pins

type fallbackRequest struct {
	URL     *string  `json:"url"`
	Path    string   `json:"path"`
	Connect *float64 `json:"connect"`
	Read    *float64 `json:"read"`
}

type fallbackCase struct {
	Check     *string           `json:"check"`
	Requests  []fallbackRequest `json:"requests"`
	Calls     int               `json:"calls"`
	Remaining *float64          `json:"remaining"`
}

func TestLegacyFallbackDecisionCrossLanguage(t *testing.T) {
	var pins map[string]fallbackCase
	decodePin(t, "legacy_fallback", &pins)
	if len(pins) == 0 {
		t.Fatal("no legacy_fallback pins")
	}
	for label, pin := range pins {
		if pin.Remaining == nil {
			t.Fatalf("%s: missing remaining pin", label)
		}
		// The probe's scenarios all request /health/live with the status named in
		// the label; the decision only depends on (name, status, remaining).
		name, status := scenarioNameStatus(t, label)
		fallback := LegacyFallbackDecision(name, status, *pin.Remaining)
		didFallback := len(pin.Requests) == 2
		if fallback != didFallback {
			t.Errorf("%s: LegacyFallbackDecision(%q, %d, %.17g) = %v, Python %v (remaining %s)",
				label, name, status, *pin.Remaining, fallback, didFallback, formatFloat(*pin.Remaining))
		}
		if didFallback {
			if pin.Requests[1].Path != "/status" {
				t.Errorf("%s: second request %q, want /status", label, pin.Requests[1].Path)
			}
			// The fallback shares the remaining budget: the second httpx timeout.
			if pin.Requests[1].Connect == nil || *pin.Requests[1].Connect != *pin.Remaining {
				t.Errorf("%s: fallback timeout %v, want remaining %.17g", label, pin.Requests[1].Connect, *pin.Remaining)
			}
		} else if len(pin.Requests) != 1 {
			t.Errorf("%s: pinned requests %v", label, pin.Requests)
		}
	}
	// Exact float boundary: 10.5-10.49 is BELOW 0.01 while 10.5-10.489 is above.
	if LegacyFallbackDecision("legacy", 404, 10.5-10.49) {
		t.Error("remaining 10.5-10.49 must NOT fall back (0.009999999999999787)")
	}
	if !LegacyFallbackDecision("legacy", 404, 10.5-10.489) {
		t.Error("remaining 10.5-10.489 must fall back (0.010999999999999232)")
	}
	if LegacyFallbackDecision("legacy", 404, LegacyFallbackMinRemainingSec) {
		t.Error("the gate is strict > 0.01, so exactly 0.01 must not fall back")
	}
	if LegacyFallbackDecision("legacy", 200, 0.4) || LegacyFallbackDecision("run", 404, 0.4) {
		t.Error("only a 404 on the legacy upstream falls back")
	}
}

// scenarioNameStatus maps a probe label to the (upstream name, /health/live
// status) the probe used.
func scenarioNameStatus(t *testing.T, label string) (string, int) {
	t.Helper()
	switch label {
	case "legacy_404_fallback_ok", "legacy_404_fallback_status_404",
		"legacy_404_fallback_status_500", "legacy_404_fallback_connect_error",
		"legacy_404_no_budget_exact_boundary", "legacy_404_no_budget_past_deadline",
		"legacy_404_zero_timeout":
		return "legacy", 404
	case "v1_404_no_fallback":
		return "run", 404
	case "case_sensitive_name":
		return "Legacy", 404
	case "legacy_200_no_fallback":
		return "legacy", 200
	case "legacy_non_404_no_fallback":
		return "legacy", 502
	default:
		t.Fatalf("unknown fallback scenario %q", label)
		return "", 0
	}
}

func TestLegacyFallbackBudgets(t *testing.T) {
	// started=10.0, timeout=0.5 -> deadline 10.5; remaining is a float subtraction.
	if got := ProbeDeadline(10.0, UpstreamTimeoutSeconds(500)); got != 10.5 {
		t.Errorf("ProbeDeadline(10, 0.5) = %v", got)
	}
	if got := UpstreamTimeoutSeconds(ReadyBudgetMaxMS); got != 0.5 {
		t.Errorf("UpstreamTimeoutSeconds(500) = %v", got)
	}
}

// ------------------------------------------------------------- ready payloads

type readyCase struct {
	Payload       string `json:"payload"`
	StatusCode    int    `json:"status_code"`
	ChecksIsInput bool   `json:"checks_is_input"`
}

func probeChecks() (okCheck, errorCheck, timeoutCheck Check) {
	// The real _probe outputs the probe fed to ready_payload/status_payload:
	// legacy 200 at 1.0 -> 1.012345 (12.345ms), run 500 at 2.0 -> 2.25 (250ms),
	// model ReadTimeout at 3.0 -> 3.5 (500ms).
	return Check{Status: StatusOK, LatencyMS: RoundLatencyMS(12.345)},
		Check{Status: StatusError, LatencyMS: 250, Error: "HTTP 500"},
		Check{Status: StatusError, LatencyMS: 500, Error: "ReadTimeout"}
}

func TestReadyPayloadCrossLanguage(t *testing.T) {
	var pins map[string]readyCase
	decodePin(t, "ready", &pins)
	okCheck, errorCheck, timeoutCheck := probeChecks()

	scenarios := map[string]struct {
		checks      Checks
		configError string
	}{
		"ok_all":                           {Checks{{"legacy", okCheck}, {"run", okCheck}}, ""},
		"ok_single":                        {Checks{{"run", okCheck}}, ""},
		"degraded_mixed":                   {Checks{{"legacy", okCheck}, {"run", okCheck}, {"model", errorCheck}}, ""},
		"not_ready_all":                    {Checks{{"legacy", errorCheck}, {"run", timeoutCheck}}, ""},
		"not_ready_single":                 {Checks{{"model", timeoutCheck}}, ""},
		"empty_checks":                     {nil, ""},
		"empty_checks_config_error":        {nil, "invalid gateway configuration"},
		"checks_discarded_on_config_error": {Checks{{"legacy", okCheck}}, "bad config: rate_capacity"},
		"status_order_preserved":           {Checks{{"model", okCheck}, {"legacy", okCheck}, {"run", errorCheck}}, ""},
	}
	for label, scenario := range scenarios {
		pin, ok := pins[label]
		if !ok {
			t.Fatalf("probe pin for %q missing", label)
		}
		encoded, err := EncodeReadyPayload(scenario.checks, scenario.configError, probeFrozenISO)
		if err != nil {
			t.Fatalf("%s: encode: %v", label, err)
		}
		if encoded != pin.Payload {
			t.Errorf("%s: Go %s\nPython %s", label, encoded, pin.Payload)
		}
		if got := ReadyHTTPStatus(ReadyStatus(scenario.checks, scenario.configError)); got != pin.StatusCode {
			t.Errorf("%s: status %d, Python %d", label, got, pin.StatusCode)
		}
		// config_error DISCARDS the input mapping (Python rebinds `checks`),
		// otherwise the very same mapping object is returned.
		replaced := ReadyChecks(scenario.checks, scenario.configError)
		sameObject := len(replaced) == len(scenario.checks) && sameChecks(replaced, scenario.checks)
		if sameObject != pin.ChecksIsInput {
			t.Errorf("%s: checks identity %v, Python %v", label, sameObject, pin.ChecksIsInput)
		}
	}
}

func TestReadyStatusBranches(t *testing.T) {
	ok := Check{Status: StatusOK}
	bad := Check{Status: StatusError, Error: "HTTP 500"}
	cases := []struct {
		name   string
		checks Checks
		config string
		want   string
	}{
		{"empty", nil, "", StatusOK},
		{"empty_with_error_field", Checks{}, "", StatusOK},
		{"one_ok", Checks{{"a", ok}}, "", StatusOK},
		{"one_bad", Checks{{"a", bad}}, "", StatusNotReady},
		{"mixed", Checks{{"a", ok}, {"b", bad}}, "", StatusDegraded},
		{"all_bad", Checks{{"a", bad}, {"b", bad}}, "", StatusNotReady},
		{"config_error", Checks{{"a", ok}}, "boom", StatusNotReady},
	}
	for _, testCase := range cases {
		if got := ReadyStatus(testCase.checks, testCase.config); got != testCase.want {
			t.Errorf("%s: ReadyStatus = %q, want %q", testCase.name, got, testCase.want)
		}
	}
}

// ---------------------------------------------------------------- status pins

func statusConfig() configlogic.Config {
	config := configlogic.DefaultConfig()
	config.LegacyURL = "http://legacy.local/"
	config.RunURL = "http://run.local"
	config.ModelURL = "http://model.local"
	config.ToolsURL = "http://tools.local"
	config.MemoryURL = "http://memory.local"
	config.ArtifactsURL = "http://artifacts.local"
	config.SkillsURL = "http://skills.local"
	config.VoiceURL = "http://voice.local"
	config.ReplayWindowSeconds = 3600
	config.ReplayCapacity = 10000
	return config
}

func TestStatusPayloadCrossLanguage(t *testing.T) {
	var pins map[string]readyCase
	decodePin(t, "status", &pins)
	okCheck, errorCheck, timeoutCheck := probeChecks()
	scenarios := map[string]Checks{
		"ok_all":         {{"legacy", okCheck}, {"run", okCheck}, {"model", okCheck}},
		"degraded_mixed": {{"legacy", okCheck}, {"run", errorCheck}},
		"degraded_all":   {{"legacy", timeoutCheck}, {"run", errorCheck}},
		"empty":          nil,
	}
	for label, checks := range scenarios {
		pin, ok := pins[label]
		if !ok {
			t.Fatalf("probe pin for %q missing", label)
		}
		encoded, err := EncodeStatusPayload(statusConfig(), checks, probeFrozenISO)
		if err != nil {
			t.Fatalf("%s: encode: %v", label, err)
		}
		if encoded != pin.Payload {
			t.Errorf("%s: Go %s\nPython %s", label, encoded, pin.Payload)
		}
	}
}

func TestStatusPayloadFeatureFlagOrder(t *testing.T) {
	// dict(config.feature_flags) keeps DEFAULT_FEATURE_FLAGS order; the values are
	// plain bools. The pinned payloads above already assert the byte order; this
	// guards accidentally sorting the mapping.
	config := statusConfig()
	payload := StatusPayload(config, nil, probeFrozenISO)
	value, ok := payload.Get("feature_flags")
	if !ok {
		t.Fatal("feature_flags missing")
	}
	flags, ok := value.(runevents.Obj)
	if !ok {
		t.Fatalf("feature_flags is %T", value)
	}
	want := []string{"reasoning.raw_internal", "voice.realtime", "desktop.control"}
	if got := flags.Keys(); !reflect.DeepEqual(got, want) {
		t.Errorf("feature flag order %v, want %v", got, want)
	}
}

// --------------------------------------------------------------- timestamp pins

func TestUTCTimestampCrossLanguage(t *testing.T) {
	var pins []struct {
		Spec string `json:"spec"`
		ISO  string `json:"iso"`
	}
	decodePin(t, "time", &pins)
	if len(pins) == 0 {
		t.Fatal("no time pins")
	}
	for _, pin := range pins {
		parsed, err := time.Parse("2006-01-02T15:04:05.999999Z07:00", pin.Spec)
		if err != nil {
			t.Fatalf("pin spec %q does not parse: %v", pin.Spec, err)
		}
		if got := UTCTimestamp(parsed); got != pin.ISO {
			t.Errorf("UTCTimestamp(%s) = %q, Python %q", pin.Spec, got, pin.ISO)
		}
	}
}

// ------------------------------------------------------------ plan/budget pins

type upstreamPlanPins struct {
	FullUpstreams       [][2]string `json:"full_upstreams"`
	FullPlan            [][2]string `json:"full_plan"`
	FullReadyTimeoutSec float64     `json:"full_ready_timeout_sec"`
	EmptyUpstreams      [][2]string `json:"empty_upstreams"`
	EmployeesExcluded   bool        `json:"employees_excluded"`
	SkillsVoiceExcluded bool        `json:"skills_voice_excluded"`
}

func TestUpstreamsPlanCrossLanguage(t *testing.T) {
	var pins upstreamPlanPins
	decodePin(t, "upstreams_plan", &pins)
	// The probe's FULL_CONFIG_KWARGS: loopback ports with a trailing slash on
	// legacy/artifacts (upstreams() rstrips it), and skills/voice/employees set
	// but deliberately excluded from upstreams().
	config := configlogic.DefaultConfig()
	config.LegacyURL = "http://127.0.0.1:8100/"
	config.RunURL = "http://127.0.0.1:8102"
	config.ModelURL = "http://127.0.0.1:8111"
	config.ToolsURL = "http://127.0.0.1:8103"
	config.MemoryURL = "http://127.0.0.1:8104"
	config.ArtifactsURL = "http://127.0.0.1:8105/"
	config.SkillsURL = "http://skills.local"
	config.VoiceURL = "http://voice.local"
	plan := Plan(config)
	names := make([][2]string, len(plan))
	for index, target := range plan {
		names[index] = [2]string{target.Name, target.URL}
	}
	if !reflect.DeepEqual(names, pins.FullPlan) {
		t.Errorf("Plan = %v, Python %v", names, pins.FullPlan)
	}
	// upstreams() rstrip("/") and the deliberate skills/voice exclusion.
	if !pins.EmployeesExcluded || !pins.SkillsVoiceExcluded {
		t.Errorf("pinned exclusions %v/%v", pins.EmployeesExcluded, pins.SkillsVoiceExcluded)
	}
	if got := UpstreamTimeoutSeconds(config.ReadyTimeoutMS); got != pins.FullReadyTimeoutSec {
		t.Errorf("UpstreamTimeoutSeconds = %v, Python %v", got, pins.FullReadyTimeoutSec)
	}
	empty := configlogic.DefaultConfig()
	empty.LegacyURL, empty.RunURL, empty.ModelURL = "", "", ""
	empty.ToolsURL, empty.MemoryURL, empty.ArtifactsURL = "", "", ""
	empty.SkillsURL, empty.VoiceURL = "http://skills.local", "http://voice.local"
	if plan := Plan(empty); len(plan) != 0 {
		t.Errorf("empty upstreams plan = %v, want none", plan)
	}
	encoded, err := EncodeChecks(nil)
	if err != nil {
		t.Fatalf("encode empty checks: %v", err)
	}
	if encoded != "{}" {
		t.Errorf("empty checks = %s, want {}", encoded)
	}
}

func TestBudgetArithmeticCrossLanguage(t *testing.T) {
	var pins map[string]float64
	decodePin(t, "budget_arithmetic", &pins)
	for milliseconds, want := range pins {
		value, err := strconv.ParseInt(milliseconds, 10, 64)
		if err != nil {
			t.Fatalf("pin key %q: %v", milliseconds, err)
		}
		if got := UpstreamTimeoutSeconds(value); got != want {
			t.Errorf("UpstreamTimeoutSeconds(%d) = %v, Python %v", value, got, want)
		}
	}
	// The contract rule: ready_timeout_ms <= 500 (configlogic.Validate owns the
	// enforcement; the owner's budget arithmetic assumes it).
	if ReadyBudgetMaxMS != 500 {
		t.Errorf("ReadyBudgetMaxMS = %d, Python 500", ReadyBudgetMaxMS)
	}
	if _, ok := pins["500"]; !ok {
		t.Error("pin set lost the 500ms boundary")
	}
}

// ---------------------------------------------------------- check_upstreams pins

type checkUpstreamsPins struct {
	Payload  string   `json:"payload"`
	Names    []string `json:"names"`
	Requests []struct {
		URL     string   `json:"url"`
		Path    string   `json:"path"`
		Connect *float64 `json:"connect"`
	} `json:"requests"`
	Calls int `json:"calls"`
}

func TestCheckUpstreamsAggregationCrossLanguage(t *testing.T) {
	var pins checkUpstreamsPins
	decodePin(t, "check_upstreams_live", &pins)

	// The probe's scripted monotonic sequence: legacy start/latency (after a 404
	// fallback that also reads the remaining budget), then run, then model.
	checks := Aggregate([]NamedCheck{
		{"legacy", ProbeObservation(0.0, 0.02, 200, "")},
		{"run", ProbeObservation(0.04, 0.1, 200, "")},
		{"model", ProbeObservation(0.11, 0.2, 503, "")},
	})
	encoded, err := EncodeChecks(checks)
	if err != nil {
		t.Fatalf("encode checks: %v", err)
	}
	if encoded != pins.Payload {
		t.Errorf("Go %s\nPython %s", encoded, pins.Payload)
	}
	names := make([]string, len(checks))
	for index, named := range checks {
		names[index] = named.Name
	}
	if !reflect.DeepEqual(names, pins.Names) {
		t.Errorf("check order %v, Python %v", names, pins.Names)
	}
	// upstreams() order is the probe order and the request order.
	wantRequests := []string{"/health/live", "/status", "/health/live", "/health/live"}
	gotRequests := make([]string, len(pins.Requests))
	for index, request := range pins.Requests {
		gotRequests[index] = request.Path
	}
	if !reflect.DeepEqual(gotRequests, wantRequests) {
		t.Errorf("pinned request paths %v, want %v", gotRequests, wantRequests)
	}
	if len(pins.Requests) > 1 {
		if pins.Requests[1].Connect == nil || *pins.Requests[1].Connect != 0.49 {
			t.Errorf("pinned fallback timeout %v, want 0.49 (deadline 0.5 - 0.01)", pins.Requests[1].Connect)
		}
	}
	if pins.Calls != 7 {
		t.Errorf("pinned monotonic calls %d, want 7", pins.Calls)
	}
}

func TestCheckUpstreamsEmptyCrossLanguage(t *testing.T) {
	var pins struct {
		Payload string `json:"payload"`
		Calls   int    `json:"calls"`
	}
	decodePin(t, "check_upstreams_empty", &pins)
	encoded, err := EncodeChecks(nil) // config.upstreams() == {} -> no probes
	if err != nil {
		t.Fatalf("encode: %v", err)
	}
	if encoded != pins.Payload {
		t.Errorf("empty checks = %s, Python %s", encoded, pins.Payload)
	}
	if pins.Calls != 0 {
		t.Errorf("pinned monotonic calls = %d, want 0 (returns before the timeout)", pins.Calls)
	}
}

func TestAggregateDuplicateSemantics(t *testing.T) {
	var pins struct {
		Input   [][2]any `json:"input"`
		Payload string   `json:"payload"`
	}
	decodePin(t, "aggregate_duplicates", &pins)
	// The pinned Python value is dict(pairs): first position, last value.
	var object map[string]int
	if err := json.Unmarshal([]byte(pins.Payload), &object); err != nil {
		t.Fatalf("pinned payload: %v", err)
	}
	if want := map[string]int{"a": 3, "b": 5, "c": 4}; !reflect.DeepEqual(object, want) {
		t.Errorf("pinned dict = %v, want %v", object, want)
	}
	// Same expression over NamedChecks: names keep first position, values are the
	// last assignment (mirrored by Aggregate).
	first := Check{Status: StatusOK, LatencyMS: 1}
	second := Check{Status: StatusError, LatencyMS: 2, Error: "HTTP 500"}
	aggregated := Aggregate([]NamedCheck{
		{"a", first}, {"b", first}, {"a", second}, {"c", first}, {"b", second},
	})
	if got := len(aggregated); got != 3 {
		t.Fatalf("aggregate length %d, want 3", got)
	}
	names := make([]string, len(aggregated))
	for index, named := range aggregated {
		names[index] = named.Name
	}
	if want := []string{"a", "b", "c"}; !reflect.DeepEqual(names, want) {
		t.Errorf("aggregate order %v, want %v (first position wins)", names, want)
	}
	if aggregated[0].Check.Status != StatusError || aggregated[1].Check.Status != StatusError {
		t.Error("aggregate must keep the LAST value for duplicate names")
	}
	if aggregated[0].Check.LatencyMS != 2 {
		t.Errorf("aggregate duplicate latency %v, want 2 (last value)", aggregated[0].Check.LatencyMS)
	}
}

func TestChecksStatusLookup(t *testing.T) {
	checks := Checks{{"legacy", Check{Status: StatusOK}}, {"run", Check{Status: StatusError, Error: "HTTP 500"}}}
	if status, ok := checks.Status("run"); !ok || status != StatusError {
		t.Errorf("Status(run) = %q/%v", status, ok)
	}
	if _, ok := checks.Status("model"); ok {
		t.Error("Status(model) must mirror the Python KeyError (ok=false)")
	}
	if got := checks.Statuses(); !reflect.DeepEqual(got, []string{"ok", "error"}) {
		t.Errorf("Statuses = %v", got)
	}
	// status_payload's upstream summary is name -> status only.
	encoded, err := runevents.EncodeJSON(checks.UpstreamStatuses())
	if err != nil {
		t.Fatalf("encode: %v", err)
	}
	if want := `{"legacy":"ok","run":"error"}`; encoded != want {
		t.Errorf("UpstreamStatuses = %s, want %s", encoded, want)
	}
}

func TestReadyHTTPStatus(t *testing.T) {
	for status, want := range map[string]int{StatusNotReady: 503, StatusOK: 200, StatusDegraded: 200} {
		if got := ReadyHTTPStatus(status); got != want {
			t.Errorf("ReadyHTTPStatus(%q) = %d, want %d", status, got, want)
		}
	}
}

func sameChecks(a, b Checks) bool {
	return reflect.DeepEqual(a, b)
}

// formatFloat renders a float like Python's repr for error messages.
func formatFloat(value float64) string {
	return strconv.FormatFloat(value, 'g', -1, 64)
}
