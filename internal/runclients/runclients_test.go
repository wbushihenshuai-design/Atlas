package runclients

// Cross-language alignment: every pin asserted below was produced by running
// the REAL Python owner (services/run/clients.py + services/run/errors.py) on
// CPython 3.12.10 win32 with httpx 0.28.1, captured by
// testdata/probe_runclients.py; two consecutive probe runs are byte-identical.
// testdata/gen_test_pins.py hardcodes the captured JSON as pins_test.go.
//
// The probe substitutes the httpx I/O seams IN MEMORY only (a recording fake
// AsyncClient/transport and a frozen clock), so the pins are the owner's own
// url/header/body/projection/error-mapping decisions. Here the same decisions
// are driven through this package's API; request records are rebuilt with the
// caller-side values the probe recorded (method, url, headers, decoded body,
// params, trust_env=false).
//
// Canonicalization: pins use json.dumps(..., sort_keys=True,
// separators=(",",":")) and the Go side uses runevents.EncodeJSON after
// converting ordered objects to maps. EncodeJSON is required instead of
// canon.CanonicalJSON because it reproduces CPython's json.dumps float repr
// (0.0 stays "0.0"); encoding/json would render 0.

import (
	"errors"
	"sort"
	"strconv"
	"strings"
	"testing"
	"time"

	"atlas/internal/modelroute"
	"atlas/internal/runevents"
)

const (
	probeBase     = "http://run-upstream:9/v1"
	probeDeadline = "2026-01-02T03:05:05.123Z"
	// frozenTS is the probe clock 2026-01-02T03:04:05.123Z.
	frozenTS = 1767323045.123
)

var frozenNow = time.Date(2026, 1, 2, 3, 4, 5, 123_000_000, time.UTC)

// pyValue converts the ordered object model to plain maps recursively so the
// canonical encoder sorts keys exactly like json.dumps(sort_keys=True).
func pyValue(value any) any {
	switch typed := value.(type) {
	case runevents.Obj:
		out := make(map[string]any, len(typed))
		for _, entry := range typed {
			out[entry.Key] = pyValue(entry.Value)
		}
		return out
	case map[string]any:
		out := make(map[string]any, len(typed))
		for key, item := range typed {
			out[key] = pyValue(item)
		}
		return out
	case map[string]string:
		out := make(map[string]any, len(typed))
		for key, item := range typed {
			out[key] = item
		}
		return out
	case []any:
		out := make([]any, 0, len(typed))
		for _, item := range typed {
			out = append(out, pyValue(item))
		}
		return out
	case []runevents.Obj:
		out := make([]any, 0, len(typed))
		for _, item := range typed {
			out = append(out, pyValue(item))
		}
		return out
	case []string:
		out := make([]any, 0, len(typed))
		for _, item := range typed {
			out = append(out, item)
		}
		return out
	default:
		return value
	}
}

func canonical(t *testing.T, value any) string {
	t.Helper()
	text, err := runevents.EncodeJSON(pyValue(value))
	if err != nil {
		t.Fatalf("canonical json: %v", err)
	}
	return text
}

func checkPin(t *testing.T, name string, got any) {
	t.Helper()
	want, ok := pins[name]
	if !ok {
		t.Fatalf("missing Python pin %q", name)
	}
	if have := canonical(t, got); have != want {
		t.Fatalf("pin %q mismatch:\n got %s\nwant %s", name, have, want)
	}
}

func checkOrderPin(t *testing.T, name string, got any) {
	t.Helper()
	want, ok := orderedPins[name]
	if !ok {
		t.Fatalf("missing Python ordered pin %q", name)
	}
	text, err := runevents.EncodeJSON(got)
	if err != nil {
		t.Fatalf("ordered json: %v", err)
	}
	if text != want {
		t.Fatalf("ordered pin %q mismatch:\n got %s\nwant %s", name, text, want)
	}
}

// entry builds an ordered-object field.
func entry(key string, value any) runevents.Field {
	return runevents.Field{Key: key, Value: value}
}

func obj(fields ...runevents.Field) runevents.Obj { return runevents.Obj(fields) }

func floatPtr(value float64) *float64 { return &value }
func intPtr(value int64) *int64       { return &value }

// runErrorProjection mirrors RunError.to_dict("req_probe").
func runErrorProjection(err error) map[string]any {
	var runError *Error
	if !errors.As(err, &runError) {
		return nil
	}
	out := map[string]any{
		"code":       runError.Code,
		"message":    runError.Message,
		"retryable":  runError.Retryable,
		"request_id": "req_probe",
	}
	if runError.RunID != "" {
		out["run_id"] = runError.RunID
	}
	if runError.Details != nil {
		out["details"] = runError.Details
	}
	return out
}

// streamErrorProjection mirrors exception_out's ModelStreamError branch.
func streamErrorProjection(err error) map[string]any {
	var streamErr *StreamError
	if !errors.As(err, &streamErr) {
		return nil
	}
	return map[string]any{"message": streamErr.Message, "status_code": streamErr.StatusCode}
}

// errorOut mirrors the probe's exception_out for one error.
func errorOut(err error) map[string]any {
	if err == nil {
		return nil
	}
	var streamErr *StreamError
	if errors.As(err, &streamErr) {
		return map[string]any{"model_stream_error": streamErrorProjection(err)}
	}
	var pythonErr *PythonError
	if errors.As(err, &pythonErr) {
		return map[string]any{"raised": pythonErr.Error()}
	}
	if projection := runErrorProjection(err); projection != nil {
		return map[string]any{"run_error": projection}
	}
	return map[string]any{"raised": err.Error()}
}

// requestRecord mirrors the probe's FakeAsyncClient.calls entry.
func requestRecord(method, url string, headers, body, params any) map[string]any {
	return map[string]any{
		"method":    method,
		"url":       url,
		"headers":   headers,
		"json":      body,
		"params":    params,
		"trust_env": false,
	}
}

func eventsAny(events []runevents.Obj) []any {
	out := make([]any, 0, len(events))
	for _, event := range events {
		out = append(out, event)
	}
	return out
}

func providerConfig() modelroute.ProviderConfig {
	return modelroute.ProviderConfig{
		ProviderID:      "prov_base",
		BaseURL:         "http://model:8111",
		Model:           "base-model",
		APIKey:          "sk-base",
		ReasoningEffort: "medium",
		TimeoutSec:      300.0,
	}
}

// ---------------------------------------------------------------------------
// constants / urls / transport policy
// ---------------------------------------------------------------------------

func TestPathsAndContractMode(t *testing.T) {
	model := NewModelClient(probeBase)
	tools := NewToolsClient(probeBase)
	memory := NewMemoryClient(probeBase)
	checkPin(t, "paths", map[string]any{
		"model_catalog":      model.CatalogPath,
		"model_generate":     model.GeneratePath,
		"model_provider":     model.Provider,
		"model_catalog_url":  model.CatalogURL(),
		"model_generate_url": model.GenerateURL(),
		"tools_list":         tools.ListToolsURL(),
		"tools_execute":      tools.ExecuteURL(),
		"tool_call":          tools.ToolCallURL("call_probe"),
		"tool_cancel":        tools.CancelURL("call_probe"),
		"approval":           tools.ApprovalURL("ap_probe"),
		"memory_search":      memory.SearchURL(),
		"memory_profiles":    memory.CountMemoriesURL(""),
	})
	checkPin(t, "base_url_rstrip", map[string]any{
		"many":         NormalizeBaseURL("http://h/v1////"),
		"none":         NormalizeBaseURL("http://h/v1"),
		"empty":        NormalizeBaseURL(""),
		"only_slashes": NormalizeBaseURL("////"),
	})
	contract := NewModelClient(probeBase)
	contract.GeneratePath = ModelContractGeneratePath
	substring := NewModelClient(probeBase)
	substring.GeneratePath = "/x/model:generate/y"
	colonOnly := NewModelClient(probeBase)
	colonOnly.GeneratePath = "/model:generate"
	similar := NewModelClient(probeBase)
	similar.GeneratePath = "/model/generate"
	checkPin(t, "contract_mode", map[string]any{
		"m1":                 model.ContractMode(),
		"contract":           contract.ContractMode(),
		"substring_anywhere": substring.ContractMode(),
		"model_colon_only":   colonOnly.ContractMode(),
		"similar":            similar.ContractMode(),
	})
}

func TestTransportPolicy(t *testing.T) {
	policy := ChooseTransport(false)
	checkPin(t, "transport_default", map[string]any{
		"kwargs_recorded":      !policy.Injected,
		"retries":              policy.ConnectRetries,
		"trust_env":            policy.TrustEnv,
		"verify_is_shared_ssl": policy.VerifySharedSSL,
	})
	injected := ChooseTransport(true)
	defaulted := ChooseTransport(false)
	checkPin(t, "transport_factory", map[string]any{
		"injected_sentinel": injected.Injected,
		"injected_url":      "http://h/v1/x",
		"none_is_default":   !defaulted.Injected,
		"none_url":          "http://h/v1/y",
	})
}

// ---------------------------------------------------------------------------
// context_headers
// ---------------------------------------------------------------------------

func TestContextHeaders(t *testing.T) {
	full := NewContextHeaderOptions("req_probe", "ws_probe", "usr_probe")
	full.Scopes = []string{"run:write", "memory:read"}
	full.RunID = "run_probe"
	full.ParentRunID = "run_parent"
	full.DeadlineAt = probeDeadline
	full.IdempotencyKey = "run_probe:call_probe"
	checkPin(t, "h1_full", ContextHeaders(full))

	minimal := NewContextHeaderOptions("req_probe", "ws_probe", "usr_probe")
	checkPin(t, "h2_minimal", ContextHeaders(minimal))

	defaultKind := NewContextHeaderOptions("req_probe", "ws_probe", "usr_probe")
	defaultKind.Scopes = []string{}
	checkPin(t, "h3_default_kind", ContextHeaders(defaultKind))

	unsorted := NewContextHeaderOptions("req_probe", "ws_probe", "usr_probe")
	unsorted.Scopes = []string{"b", "a", "A", "b", "run:write"}
	checkPin(t, "h4_scopes_unsorted", ContextHeaders(unsorted))

	unicode := NewContextHeaderOptions("req_probe", "ws_probe", "usr_probe")
	unicode.Scopes = []string{"é", "z", "Z", "a:b"}
	checkPin(t, "h5_scopes_unicode", ContextHeaders(unicode))

	explicitEmpty := ContextHeaderOptions{
		RequestID: "req_probe", WorkspaceID: "ws_probe",
		PrincipalID: "usr_probe", PrincipalKind: "",
	}
	checkPin(t, "h6_optional_empty", ContextHeaders(explicitEmpty))

	service := NewContextHeaderOptions("req_probe", "ws_probe", "svc_probe")
	service.PrincipalKind = "service"
	service.Scopes = []string{"run:write"}
	service.RunID = "run_probe"
	checkPin(t, "h7_service_principal", ContextHeaders(service))

	none := NewContextHeaderOptions("req_probe", "ws_probe", "usr_probe")
	none.Scopes = nil
	checkPin(t, "h8_none_scopes", ContextHeaders(none))
}

// ---------------------------------------------------------------------------
// upstream error mapping (services/run/errors.upstream_error)
// ---------------------------------------------------------------------------

func TestUpstreamErrorMapping(t *testing.T) {
	errorEntry := func(fields ...runevents.Field) runevents.Obj {
		return obj(entry("error", obj(fields...)))
	}
	cases := []struct {
		name   string
		status int
		body   any
	}{
		{"u1_structured_known", 409, errorEntry(
			entry("code", "CONFLICT"), entry("message", "snapshot is stale"),
			entry("retryable", true), entry("details", obj(entry("expected", int64(3)))),
			entry("run_id", "run_upstream"))},
		{"u2_structured_retryable_false", 503, errorEntry(
			entry("code", "UPSTREAM_UNAVAILABLE"), entry("message", "down"),
			entry("retryable", false))},
		{"u3_structured_no_message", 400, errorEntry(entry("code", "VALIDATION_FAILED"))},
		{"u4_structured_empty_message", 400, errorEntry(
			entry("code", "VALIDATION_FAILED"), entry("message", ""))},
		{"u5_structured_number_message", 422, errorEntry(
			entry("code", "BUDGET_EXCEEDED"), entry("message", 12.5))},
		{"u6_structured_dict_message", 422, errorEntry(
			entry("code", "BUDGET_EXCEEDED"),
			entry("message", obj(entry("a", int64(1)), entry("b", []any{true, nil}))))},
		{"u7_unknown_code", 409, errorEntry(
			entry("code", "EMPLOYEE_BUSY"), entry("message", "busy"),
			entry("retryable", true))},
		{"u8_lowercase_code", 409, errorEntry(
			entry("code", "conflict"), entry("message", "lower"),
			entry("retryable", true))},
		{"u9_code_not_str", 409, errorEntry(entry("code", int64(7)), entry("message", "x"))},
		{"u10_details_not_dict", 409, errorEntry(
			entry("code", "CONFLICT"), entry("message", "m"),
			entry("details", []any{int64(1), int64(2)}))},
		{"u11_run_id_not_str", 409, errorEntry(
			entry("code", "CONFLICT"), entry("message", "m"), entry("run_id", int64(5)))},
		{"u12_retryable_int", 429, errorEntry(
			entry("code", "RATE_LIMITED"), entry("message", "slow down"),
			entry("retryable", int64(1)))},
		{"u13_error_not_dict", 400, obj(entry("error", "plain"))},
		{"u14_body_list", 400, []any{obj(entry("error", obj(entry("code", "CONFLICT"))))}},
		{"u15_body_none", 400, nil},
		{"u16_status_418", 418, nil},
		{"u17_status_499", 499, nil},
		{"u18_status_500_plain", 500, "upstream exploded"},
		{"u19_status_503_plain", 503, nil},
		{"u20_status_599", 599, nil},
		{"u21_long_message", 500, errorEntry(
			entry("code", "INTERNAL"), entry("message", strings.Repeat("x", 2000)))},
		{"u22_unicode_message", 500, errorEntry(
			entry("code", "INTERNAL"), entry("message", strings.Repeat("é", 2000)))},
		{"u23_bool_message", 400, errorEntry(
			entry("code", "VALIDATION_FAILED"), entry("message", true))},
		{"u24_nested_error_body", 410, errorEntry(
			entry("code", "REPLAY_EXPIRED"), entry("message", "gone"),
			entry("details", obj(entry("run_id", "r"),
				entry("oldest_available_seq", int64(5)), entry("latest_seq", int64(9)))),
			entry("run_id", "r"))},
	}
	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			checkPin(t, testCase.name, runErrorProjection(UpstreamError(testCase.status, testCase.body)))
		})
	}

	checkPin(t, "x1_timeout_failure", runErrorProjection(TransportFailureError(
		&TransportFailure{Kind: "timeout", Message: "GET /x timed out"})))
	checkPin(t, "x2_unavailable_failure", runErrorProjection(TransportFailureError(
		&TransportFailure{Kind: "unavailable", Message: "GET /x transport failure"})))
	checkPin(t, "x3_unknown_kind", runErrorProjection(TransportFailureError(
		&TransportFailure{Kind: "weird", Message: "GET /x"})))

	// The transport failure constructors carry the owner's log text.
	if got := TimeoutFailure("GET", "/x"); got.Kind != "timeout" || got.Message != "GET /x timed out" {
		t.Fatalf("TimeoutFailure = %+v", got)
	}
	if got := UnavailableFailure("POST", "/y"); got.Kind != "unavailable" ||
		got.Message != "POST /y transport failure" {
		t.Fatalf("UnavailableFailure = %+v", got)
	}
}

// ---------------------------------------------------------------------------
// frozen error vocabulary
// ---------------------------------------------------------------------------

func TestErrorVocabulary(t *testing.T) {
	// Python-verified: sorted(errors.KNOWN_CODES); upstream_error accepts a
	// well-formed upstream code only when it is in this set.
	keys := make([]string, 0, len(knownCodes))
	for code := range knownCodes {
		keys = append(keys, code)
	}
	sort.Strings(keys)
	codes := make([]any, 0, len(keys))
	for _, code := range keys {
		codes = append(codes, code)
	}
	checkPin(t, "known_codes", codes)

	// Python-verified: errors._STATUS_CODE_MAP (status → [code, retryable]).
	table := map[string]any{}
	for status, fallback := range statusCodeMap {
		table[strconv.Itoa(status)] = []any{fallback.code, fallback.retryable}
	}
	checkPin(t, "status_code_map", table)
}

// ---------------------------------------------------------------------------
// json_request projection
// ---------------------------------------------------------------------------

func TestJSONRequestProjection(t *testing.T) {
	thingsURL := JoinURL(probeBase, "/internal/v1/things")
	getRequest := requestRecord("GET", thingsURL, nil, nil, nil)
	cases := []struct {
		name string
		view ResponseView
	}{
		{"r1_204", ResponseView{StatusCode: 204}},
		{"r2_empty_content", ResponseView{StatusCode: 200}},
		{"r3_payload", ResponseView{StatusCode: 200, HasContent: true, Decoded: true,
			Body: obj(entry("b", int64(1)))}},
		{"r4_non_json", ResponseView{StatusCode: 200, HasContent: true}},
		{"r5_400_structured", ResponseView{StatusCode: 400, HasContent: true, Decoded: true,
			Body: obj(entry("error", obj(entry("code", "VALIDATION_FAILED"),
				entry("message", "bad"))))}},
		{"r6_400_non_json", ResponseView{StatusCode: 400, HasContent: true}},
		{"r7_500_non_json", ResponseView{StatusCode: 500, HasContent: true}},
		{"r8_404_structured_details", ResponseView{StatusCode: 404, HasContent: true, Decoded: true,
			Body: obj(entry("error", obj(entry("code", "NOT_FOUND"),
				entry("message", "no such thing"),
				entry("details", obj(entry("id", "x"))))))}},
		{"r10_503_structured", ResponseView{StatusCode: 503, HasContent: true, Decoded: true,
			Body: obj(entry("error", obj(entry("code", "UPSTREAM_UNAVAILABLE"),
				entry("message", "down"), entry("retryable", true))))}},
	}
	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			value, err := ProjectJSONResponse(testCase.view)
			var got map[string]any
			if err != nil {
				got = errorOut(err)
			} else {
				got = map[string]any{"ok": value}
			}
			got["request"] = getRequest
			checkPin(t, testCase.name, got)
		})
	}

	// r9 pins the caller's request construction (the "ok" half is the fake
	// response the probe returned; url/headers/body/params are the decision).
	postRequest := requestRecord("POST", thingsURL, map[string]string{"X-A": "1"},
		map[string]any{"k": int64(1)}, map[string]string{"p": "2"})
	checkPin(t, "r9_request_view", map[string]any{
		"ok":      map[string]any{"status_code": int64(200), "content": "{}"},
		"request": postRequest,
	})
}

// ---------------------------------------------------------------------------
// catalog / tools registry projections
// ---------------------------------------------------------------------------

func TestCatalogProjection(t *testing.T) {
	model := NewModelClient(probeBase)
	catalogURL := model.CatalogURL()
	cases := []struct {
		name string
		view ResponseView
	}{
		{"c1_data_list", ResponseView{StatusCode: 200, HasContent: true, Decoded: true,
			Body: obj(entry("data", []any{
				obj(entry("id", "a")), obj(entry("id", "b"))}))}},
		{"c2_data_truthy_filter", ResponseView{StatusCode: 200, HasContent: true, Decoded: true,
			Body: obj(entry("data", []any{
				obj(entry("id", "")), obj(entry("id", int64(0))),
				obj(entry("id", int64(5))), obj(entry("id", "x")),
				obj(entry("no_id", true)), "str", nil}))}},
		{"c3_models_list", ResponseView{StatusCode: 200, HasContent: true, Decoded: true,
			Body: obj(entry("models", []any{obj(entry("name", "m"), entry("x", int64(1)))}))}},
		{"c4_plain_list", ResponseView{StatusCode: 200, HasContent: true, Decoded: true,
			Body: []any{obj(entry("name", "m"))}}},
		{"c5_unexpected", ResponseView{StatusCode: 200, HasContent: true, Decoded: true,
			Body: obj(entry("object", "list"))}},
		{"c6_null", ResponseView{StatusCode: 204}},
	}
	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			value, err := ProjectJSONResponse(testCase.view)
			var got map[string]any
			if err == nil {
				var ids []any
				ids, err = model.Catalog(value)
				if err == nil {
					got = map[string]any{"ok": ids}
				}
			}
			if err != nil {
				got = errorOut(err)
			}
			got["request"] = requestRecord("GET", catalogURL,
				map[string]string{"X-Request-ID": "req_probe"}, nil, nil)
			checkPin(t, testCase.name, got)
		})
	}

	custom := NewModelClient("http://model:8111///")
	custom.CatalogPath = "/custom/models/"
	value, err := ProjectJSONResponse(ResponseView{StatusCode: 200, HasContent: true,
		Decoded: true, Body: obj(entry("data", []any{obj(entry("id", "a"))}))})
	if err != nil {
		t.Fatal(err)
	}
	ids, err := custom.Catalog(value)
	if err != nil {
		t.Fatal(err)
	}
	checkPin(t, "c7_custom_catalog_path", map[string]any{
		"ok": ids,
		"request": requestRecord("GET", custom.CatalogURL(),
			map[string]string{"X-Request-ID": "req_probe"}, nil, nil),
	})
}

func TestToolsRegistryProjection(t *testing.T) {
	tools := NewToolsClient(probeBase)
	listURL := tools.ListToolsURL()
	headers := map[string]string{"X-Request-ID": "req_probe"}
	cases := []struct {
		name   string
		status int
		body   any
	}{
		{"t1_list_tools", 200, obj(entry("tools", []any{
			obj(entry("name", "echo")), obj(entry("name", "run"))}))},
		{"t2_list_plain", 200, []any{obj(entry("name", "echo"))}},
		{"t3_list_unexpected", 200, obj(entry("object", "list"))},
	}
	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			value, err := ProjectJSONResponse(ResponseView{StatusCode: testCase.status,
				HasContent: true, Decoded: true, Body: testCase.body})
			var got map[string]any
			if err == nil {
				var listed []any
				listed, err = tools.ListTools(value)
				if err == nil {
					got = map[string]any{"ok": listed}
				}
			}
			if err != nil {
				got = errorOut(err)
			}
			got["request"] = requestRecord("GET", listURL, headers, nil, nil)
			checkPin(t, testCase.name, got)
		})
	}

	// t16: get_call is a pure json_request passthrough.
	value, err := ProjectJSONResponse(ResponseView{StatusCode: 200, HasContent: true,
		Decoded: true, Body: obj(entry("call_id", "call_probe"), entry("status", "succeeded"))})
	if err != nil {
		t.Fatal(err)
	}
	checkPin(t, "t16_get_call", map[string]any{
		"ok":      value,
		"request": requestRecord("GET", tools.ToolCallURL("call_probe"), nil, nil, nil),
	})
}

// ---------------------------------------------------------------------------
// tools execute / wait_call / cancel / approval
// ---------------------------------------------------------------------------

func TestToolsExecuteAndWait(t *testing.T) {
	tools := NewToolsClient(probeBase)
	call := obj(entry("call_id", "call_probe"), entry("tool", obj(entry("name", "echo"))))
	executeHeaders := map[string]string{"X-Run-ID": "run_probe"}
	executeRecord := requestRecord("POST", tools.ExecuteURL(), executeHeaders, call, nil)

	t.Run("t4_execute_200", func(t *testing.T) {
		body := obj(entry("call_id", "call_probe"), entry("status", "succeeded"),
			entry("result", obj(entry("echo", "hi"))))
		result, pollID, err := tools.ExecuteProjection(ResponseView{
			StatusCode: 200, HasContent: true, Decoded: true, Body: body}, call)
		if err != nil || pollID != "" {
			t.Fatalf("ExecuteProjection = %v, %q, %v", result, pollID, err)
		}
		checkPin(t, "t4_execute_200", map[string]any{
			"ok": result, "requests": []any{executeRecord},
		})
	})

	t.Run("t5_execute_202_poll", func(t *testing.T) {
		_, pollID, err := tools.ExecuteProjection(ResponseView{
			StatusCode: 202, HasContent: true, Decoded: true,
			Body: obj(entry("call_id", "call_srv"))}, call)
		if err != nil || pollID != "call_srv" {
			t.Fatalf("poll id = %q, %v", pollID, err)
		}
		polls := []any{
			obj(entry("status", "running")),
			obj(entry("status", "succeeded"), entry("result", obj(entry("n", int64(1))))),
		}
		requests := []any{executeRecord}
		var final any
		for _, candidate := range polls {
			requests = append(requests, requestRecord("GET", tools.ToolCallURL(pollID), executeHeaders, nil, nil))
			done, waitErr := tools.WaitCallDone(candidate)
			if waitErr != nil {
				t.Fatal(waitErr)
			}
			if done {
				final = candidate
				break
			}
		}
		checkPin(t, "t5_execute_202_poll", map[string]any{"ok": final, "requests": requests})
	})

	t.Run("t6_execute_202_fallback_id", func(t *testing.T) {
		_, pollID, err := tools.ExecuteProjection(ResponseView{
			StatusCode: 202, HasContent: true, Decoded: true, Body: obj()}, call)
		if err != nil || pollID != "call_probe" {
			t.Fatalf("fallback poll id = %q, %v", pollID, err)
		}
		polls := []any{
			obj(entry("status", "queued")),
			obj(entry("status", "cancelled")),
		}
		requests := []any{executeRecord}
		var final any
		for _, candidate := range polls {
			requests = append(requests, requestRecord("GET", tools.ToolCallURL(pollID), executeHeaders, nil, nil))
			done, waitErr := tools.WaitCallDone(candidate)
			if waitErr != nil {
				t.Fatal(waitErr)
			}
			if done {
				final = candidate
				break
			}
		}
		checkPin(t, "t6_execute_202_fallback_id", map[string]any{"ok": final, "requests": requests})
	})

	t.Run("t7_execute_400", func(t *testing.T) {
		_, _, err := tools.ExecuteProjection(ResponseView{StatusCode: 400, HasContent: true,
			Decoded: true, Body: obj(entry("error", obj(entry("code", "VALIDATION_FAILED"),
				entry("message", "bad args"))))}, call)
		got := errorOut(err)
		got["requests"] = []any{executeRecord}
		checkPin(t, "t7_execute_400", got)
	})

	t.Run("t8_execute_non_json", func(t *testing.T) {
		_, _, err := tools.ExecuteProjection(ResponseView{StatusCode: 200,
			HasContent: true, Decoded: false}, call)
		got := errorOut(err)
		got["requests"] = []any{executeRecord}
		checkPin(t, "t8_execute_non_json", got)
	})

	t.Run("t9_wait_done_immediately", func(t *testing.T) {
		result := obj(entry("status", "failed"), entry("error", obj(entry("code", "INTERNAL"))))
		done, err := tools.WaitCallDone(result)
		if err != nil || !done {
			t.Fatalf("WaitCallDone = %v, %v", done, err)
		}
		checkPin(t, "t9_wait_done_immediately", map[string]any{
			"ok": result,
			"requests": []any{requestRecord("GET", tools.ToolCallURL("call_probe"),
				executeHeaders, nil, nil)},
		})
	})

	t.Run("t10_wait_deadline", func(t *testing.T) {
		done, err := tools.WaitCallDone(obj(entry("status", "running")))
		if err != nil || done {
			t.Fatalf("running must keep waiting: %v, %v", done, err)
		}
		if !tools.WaitCallDeadlineExceeded("2026-01-02T03:04:04.000Z", frozenNow) {
			t.Fatal("past deadline must fire the poll gate")
		}
		got := errorOut(ToolCallTimeout())
		got["requests"] = []any{requestRecord("GET", tools.ToolCallURL("call_probe"),
			executeHeaders, nil, nil)}
		checkPin(t, "t10_wait_deadline", got)
		// A healthy deadline keeps polling (Python-verified via the sweep below).
		if tools.WaitCallDeadlineExceeded(probeDeadline, frozenNow) {
			t.Fatal("future deadline must not fire the poll gate")
		}
	})

	t.Run("t11_wait_unknown_status", func(t *testing.T) {
		result := obj(entry("no_status", int64(1)))
		done, err := tools.WaitCallDone(result)
		if err != nil || !done {
			t.Fatalf("missing status must be done: %v, %v", done, err)
		}
		checkPin(t, "t11_wait_unknown_status", map[string]any{
			"ok": result,
			"requests": []any{requestRecord("GET", tools.ToolCallURL("call_probe"),
				executeHeaders, nil, nil)},
		})
	})

	cancelRecord := requestRecord("POST", tools.CancelURL("call_probe"),
		executeHeaders, map[string]any{}, nil)
	t.Run("t12_cancel_ok", func(t *testing.T) {
		value, err := ProjectJSONResponse(ResponseView{StatusCode: 200, HasContent: true,
			Decoded: true, Body: obj(entry("cancelled", true))})
		if err != nil {
			t.Fatal(err)
		}
		checkPin(t, "t12_cancel_ok", map[string]any{
			"ok": value, "requests": []any{cancelRecord},
		})
	})
	t.Run("t13_cancel_swallow_run_error", func(t *testing.T) {
		_, err := ProjectJSONResponse(ResponseView{StatusCode: 404, HasContent: true,
			Decoded: true, Body: obj(entry("error", obj(entry("code", "NOT_FOUND"),
				entry("message", "no such call"))))})
		if err == nil || !tools.SwallowCancelError(err) {
			t.Fatalf("RunError must be swallowed: %v", err)
		}
		checkPin(t, "t13_cancel_swallow_run_error", map[string]any{
			"ok": nil, "requests": []any{cancelRecord},
		})
	})
	t.Run("t14_cancel_swallow_transport", func(t *testing.T) {
		failure := &TransportFailure{Kind: "unavailable", Message: "POST /x transport failure"}
		if !tools.SwallowCancelError(failure) {
			t.Fatal("TransportFailure must be swallowed")
		}
		checkPin(t, "t14_cancel_swallow_transport", map[string]any{
			"ok": nil, "requests": []any{cancelRecord},
		})
	})

	t.Run("t15_approval", func(t *testing.T) {
		body := obj(entry("approval_id", "ap_probe"), entry("status", "approved"),
			entry("approved_by", "usr_boss"),
			entry("approved_at", "2026-01-02T03:04:00.000Z"),
			entry("expires_at", "2026-01-02T04:00:00.000Z"))
		value, err := ProjectJSONResponse(ResponseView{StatusCode: 200, HasContent: true,
			Decoded: true, Body: body})
		if err != nil {
			t.Fatal(err)
		}
		checkPin(t, "t15_approval", map[string]any{
			"ok": value,
			"requests": []any{requestRecord("GET", tools.ApprovalURL("ap_probe"),
				executeHeaders, nil, nil)},
		})
	})
}

// ---------------------------------------------------------------------------
// memory count / search
// ---------------------------------------------------------------------------

func TestMemoryCountProjection(t *testing.T) {
	memory := NewMemoryClient(probeBase)
	headers := map[string]string{"X-Run-ID": "run_probe"}
	query := WorkspaceQuery("ws_probe")
	statsPath := "/internal/v1/memory-stats"
	statsRecord := requestRecord("GET", memory.CountMemoriesURL(statsPath), headers, nil, query)
	profilesRecord := requestRecord("GET", memory.CountMemoriesURL(""), headers, nil, query)

	cases := []struct {
		name          string
		body          any
		fromStatsPath bool
	}{
		{"m1_stats_path", obj(entry("memories", int64(42))), true},
		{"m2_stats_float", obj(entry("memories", 42.0)), true},
		{"m3_stats_shape", obj(entry("count", int64(42))), true},
		{"m4_profiles_first_total", obj(entry("profiles", []any{
			obj(entry("profile_id", "p1"), entry("migration", obj(entry("total", int64(7))))),
			obj(entry("profile_id", "p2"), entry("migration", obj(entry("total", int64(9))))),
		})), false},
		{"m5_profiles_skip_non_int", obj(entry("profiles", []any{
			obj(entry("migration", obj(entry("total", 7.5)))),
			obj(entry("migration", obj(entry("total", int64(3))))),
			"str",
			obj(entry("migration", "no")),
		})), false},
		{"m6_profiles_empty", obj(entry("profiles", []any{})), false},
		{"m7_profiles_shape", obj(entry("profiles", obj())), false},
		{"m8_profiles_not_dict", []any{int64(1)}, false},
	}
	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			count, err := memory.CountMemories(testCase.body, testCase.fromStatsPath)
			var got map[string]any
			if err != nil {
				got = errorOut(err)
			} else {
				got = map[string]any{"ok": count}
			}
			record := profilesRecord
			if testCase.fromStatsPath {
				record = statsRecord
			}
			got["requests"] = []any{record}
			checkPin(t, testCase.name, got)
		})
	}

	t.Run("m9_search_passthrough", func(t *testing.T) {
		body := obj(entry("query", "hello"), entry("limit", int64(5)))
		value, err := ProjectJSONResponse(ResponseView{StatusCode: 200, HasContent: true,
			Decoded: true, Body: obj(entry("memories", []any{obj(entry("id", "mem_1"))}))})
		if err != nil {
			t.Fatal(err)
		}
		checkPin(t, "m9_search_passthrough", map[string]any{
			"ok": value,
			"request": requestRecord("POST", memory.SearchURL(),
				map[string]string{"X-Request-ID": "req_probe"}, body, nil),
		})
	})
}

// ---------------------------------------------------------------------------
// model payloads
// ---------------------------------------------------------------------------

func probeMessages() []any {
	return []any{
		obj(entry("role", "system"), entry("content", "sys")),
		obj(entry("role", "user"), entry("content", "hi")),
		obj(entry("role", "assistant"), entry("content", nil),
			entry("reasoning_content", "internal only"),
			entry("tool_calls", []any{
				obj(entry("id", "c1"), entry("name", "echo"),
					entry("arguments_json", `{"a": 1}`)),
				obj(entry("function", obj(entry("name", "run"),
					entry("arguments", `{"b": 2}`)))),
				obj(entry("id", ""), entry("name", ""), entry("arguments_json", nil)),
			})),
		obj(entry("role", "tool"), entry("tool_call_id", "c1"), entry("name", "echo"),
			entry("content", "done")),
	}
}

func probeTools() []any {
	return []any{
		obj(entry("type", "function"), entry("function", obj(
			entry("name", "echo"), entry("description", "d"),
			entry("parameters", obj(entry("type", "object")))))),
		obj(entry("name", "run"), entry("description", "r"),
			entry("input_schema", obj(entry("type", "object"),
				entry("properties", obj())))),
		obj(entry("name", "bare")),
	}
}

func TestModelPayloadConstruction(t *testing.T) {
	model := NewModelClient(probeBase)
	messages := probeMessages()
	tools := probeTools()
	runHeaders := map[string]string{"X-Run-ID": "run_probe"}

	payload := func(t *testing.T, contract bool, req StreamRequest) runevents.Obj {
		t.Helper()
		if contract {
			model.GeneratePath = ModelContractGeneratePath
		} else {
			model.GeneratePath = ModelGeneratePath
		}
		body, err := model.StreamPayload(req)
		if err != nil {
			t.Fatal(err)
		}
		return body
	}

	t.Run("b1_contract_body", func(t *testing.T) {
		body := payload(t, true, StreamRequest{
			Config: providerConfig(), RequestID: "req_probe", RunID: "run_probe",
			Attempt: 1, Messages: messages, Tools: tools,
			DeadlineAt: probeDeadline, Temperature: floatPtr(0.3),
			MaxOutputTokens: intPtr(512),
		})
		checkPin(t, "b1_contract_body", requestRecord("POST", model.GenerateURL(), runHeaders, body, nil))
		checkOrderPin(t, "o1_contract_body", body)
	})

	t.Run("b2_contract_body_minimal", func(t *testing.T) {
		config := providerConfig()
		config.ReasoningEffort = ""
		body := payload(t, true, StreamRequest{
			Config: config, RequestID: "req_probe", RunID: "run_probe", Attempt: 1,
			Messages: []any{obj(entry("role", "user"))}, Tools: []any{},
			DeadlineAt: probeDeadline, Temperature: floatPtr(0.0),
		})
		checkPin(t, "b2_contract_body_minimal", requestRecord("POST", model.GenerateURL(), runHeaders, body, nil))
		checkOrderPin(t, "o2_contract_body_minimal", body)
	})

	t.Run("b3_contract_body_no_temperature", func(t *testing.T) {
		body := payload(t, true, StreamRequest{
			Config: providerConfig(), RequestID: "req_probe", RunID: "run_probe",
			Attempt: 1, Messages: []any{}, Tools: []any{},
			DeadlineAt: probeDeadline, Temperature: nil,
		})
		checkPin(t, "b3_contract_body_no_temperature", requestRecord("POST", model.GenerateURL(), runHeaders, body, nil))
		checkOrderPin(t, "o3_contract_body_no_temperature", body)
	})

	t.Run("b4_m1_body", func(t *testing.T) {
		body := payload(t, false, StreamRequest{
			Config: providerConfig(), RequestID: "req_probe", RunID: "run_probe",
			Attempt: 1, Messages: messages, Tools: tools,
			DeadlineAt: probeDeadline, Temperature: floatPtr(0.7),
		})
		checkPin(t, "b4_m1_body", requestRecord("POST", model.GenerateURL(), runHeaders, body, nil))
		checkOrderPin(t, "o4_m1_body", body)
	})

	t.Run("b5_m1_body_no_model", func(t *testing.T) {
		config := providerConfig()
		config.Model = ""
		config.ReasoningEffort = ""
		body := payload(t, false, StreamRequest{
			Config: config, RequestID: "req_probe", RunID: "run_probe", Attempt: 1,
			Messages: []any{obj(entry("role", "user"), entry("content", "hi"))},
			Tools:    []any{}, DeadlineAt: probeDeadline, Temperature: floatPtr(0.3),
		})
		checkPin(t, "b5_m1_body_no_model", requestRecord("POST", model.GenerateURL(), runHeaders, body, nil))
		checkOrderPin(t, "o5_m1_body_no_model", body)
	})

	t.Run("b6_m1_body_null_temperature", func(t *testing.T) {
		body := payload(t, false, StreamRequest{
			Config: providerConfig(), RequestID: "req_probe", RunID: "run_probe",
			Attempt: 1, Messages: []any{}, Tools: []any{},
			DeadlineAt: probeDeadline, Temperature: nil,
		})
		checkPin(t, "b6_m1_body_null_temperature", requestRecord("POST", model.GenerateURL(), runHeaders, body, nil))
		checkOrderPin(t, "o6_m1_body_null_temperature", body)
	})

	t.Run("b7_default_deadline", func(t *testing.T) {
		contract := NewModelClient(probeBase)
		contract.GeneratePath = ModelContractGeneratePath
		deadline, err := contract.StreamDeadline("", frozenTS)
		if err != nil {
			t.Fatal(err)
		}
		body, err := contract.StreamPayload(StreamRequest{
			Config: providerConfig(), RequestID: "req_probe", RunID: "run_probe",
			Attempt: 1, Messages: []any{obj(entry("role", "user"), entry("content", "hi"))},
			Tools: []any{}, DeadlineAt: deadline, Temperature: floatPtr(0.3),
		})
		if err != nil {
			t.Fatal(err)
		}
		events, err := NormalizeContractEvent(obj(entry("type", "model.completed")))
		if err != nil {
			t.Fatal(err)
		}
		checkPin(t, "b7_default_deadline", map[string]any{
			"events": eventsAny(events),
			"requests": []any{requestRecord("POST", contract.GenerateURL(),
				map[string]string{}, body, nil)},
		})
		checkOrderPin(t, "o7_default_deadline_body", body)
		if deadline != "2026-01-02T03:04:35.123Z" {
			t.Fatalf("default deadline = %q", deadline)
		}
	})

	t.Run("b8_openai_messages", func(t *testing.T) {
		converted, err := OpenAIMessages(messages)
		if err != nil {
			t.Fatal(err)
		}
		checkPin(t, "b8_openai_messages", map[string]any{"ok": converted})
	})
	t.Run("b9_openai_messages_missing_role", func(t *testing.T) {
		_, err := OpenAIMessages([]any{obj(entry("content", "x"))})
		checkPin(t, "b9_openai_messages_missing_role", errorOut(err))
	})
	t.Run("b10_openai_messages_not_dict", func(t *testing.T) {
		_, err := OpenAIMessages([]any{"x"})
		checkPin(t, "b10_openai_messages_not_dict", errorOut(err))
	})
	t.Run("b11_openai_tools", func(t *testing.T) {
		converted, err := OpenAITools(tools)
		if err != nil {
			t.Fatal(err)
		}
		checkPin(t, "b11_openai_tools", map[string]any{"ok": converted})
	})
	t.Run("b12_openai_tools_missing_name", func(t *testing.T) {
		_, err := OpenAITools([]any{obj(entry("type", "function"))})
		checkPin(t, "b12_openai_tools_missing_name", errorOut(err))
	})
	t.Run("b13_openai_messages_falsy_content", func(t *testing.T) {
		converted, err := OpenAIMessages([]any{
			obj(entry("role", "user"), entry("content", int64(0))),
			obj(entry("role", "user"), entry("content", []any{})),
			obj(entry("role", "user"), entry("content", obj(entry("a", int64(1))))),
		})
		if err != nil {
			t.Fatal(err)
		}
		checkPin(t, "b13_openai_messages_falsy_content", map[string]any{"ok": converted})
	})
}

// ---------------------------------------------------------------------------
// SSE decoding and the contract normalizer
// ---------------------------------------------------------------------------

func decodeLines(t *testing.T, decoder *StreamDecoder, lines []string) []runevents.Obj {
	t.Helper()
	events := []runevents.Obj{}
	for _, line := range lines {
		produced, err := decoder.FeedLine(line)
		if err != nil {
			t.Fatalf("FeedLine(%q): %v", line, err)
		}
		events = append(events, produced...)
	}
	return events
}

func TestStreamDecoding(t *testing.T) {
	model := NewModelClient(probeBase)
	runHeaders := map[string]string{"X-Run-ID": "run_probe"}
	m1Config := providerConfig()
	contract := NewModelClient(probeBase)
	contract.GeneratePath = ModelContractGeneratePath

	contractLines := []string{
		"event: model.output.delta",
		`data: {"type": "model.output.delta", "content_delta": "Hel", "reasoning_content_delta": "think"}`,
		"",
		"event: model.started",
		`data: {"type": "model.started"}`,
		"",
		"event: model.tool_call.delta",
		`data: {"type": "model.tool_call.delta", "index": 0, "id": "c1", "name": "echo", "arguments_delta": "{\"a\":"}`,
		"",
		`data: {"type": "model.tool_call.delta", "index": 0, "arguments_delta": "1}"}`,
		"",
		`data: {"type": "model.usage", "usage": {"prompt_tokens": 3, "completion_tokens": 2}}`,
		"",
		`data: {"type": "model.completed", "finish_reason": "stop"}`,
		"",
		`data: {"type": "model.completed"}`,
		"",
		`data: {"type": "model.unknown.additive", "x": 1}`,
		"",
	}
	contractBody := func(t *testing.T) runevents.Obj {
		t.Helper()
		body, err := contract.StreamPayload(StreamRequest{
			Config: m1Config, RequestID: "req_probe", RunID: "run_probe", Attempt: 1,
			Messages: []any{obj(entry("role", "user"), entry("content", "hi"))},
			Tools:    []any{}, DeadlineAt: probeDeadline, Temperature: floatPtr(0.3),
		})
		if err != nil {
			t.Fatal(err)
		}
		return body
	}
	m1BodyWith := func(t *testing.T, messages []any) runevents.Obj {
		t.Helper()
		body, err := model.StreamPayload(StreamRequest{
			Config: m1Config, RequestID: "req_probe", RunID: "run_probe", Attempt: 1,
			Messages: messages, Tools: []any{},
			DeadlineAt: probeDeadline, Temperature: floatPtr(0.3),
		})
		if err != nil {
			t.Fatal(err)
		}
		return body
	}
	m1Body := func(t *testing.T) runevents.Obj {
		return m1BodyWith(t, []any{obj(entry("role", "user"), entry("content", "hi"))})
	}

	t.Run("s1_contract_stream", func(t *testing.T) {
		events := decodeLines(t, contract.NewStreamDecoder(), contractLines)
		checkPin(t, "s1_contract_stream", map[string]any{
			"events": eventsAny(events),
			"request": requestRecord("POST", contract.GenerateURL(), runHeaders,
				contractBody(t), nil),
		})
		checkOrderPin(t, "o_s1_contract_events", eventsAny(events))
	})

	t.Run("s2_m1_stream", func(t *testing.T) {
		events := decodeLines(t, model.NewStreamDecoder(), []string{
			`data: {"type": "role", "role": "assistant"}`, "",
			"event: message",
			`data: {"type": "delta", "text": "Hel"}`, "",
			`data: {"type": "delta", "text": "lo"}`, "",
			"event: message",
			`data: {"type": "finish", "reason": "stop"}`, "",
		})
		checkPin(t, "s2_m1_stream", map[string]any{
			"events": eventsAny(events),
			"request": requestRecord("POST", model.GenerateURL(), runHeaders,
				m1Body(t), nil),
		})
	})

	streamCase := func(name string, lines []string) {
		t.Helper()
		events := []runevents.Obj{}
		decoder := model.NewStreamDecoder()
		var err error
		for _, line := range lines {
			var produced []runevents.Obj
			produced, err = decoder.FeedLine(line)
			events = append(events, produced...)
			if err != nil {
				break
			}
		}
		got := errorOut(err)
		if got == nil {
			got = map[string]any{}
		}
		got["events"] = eventsAny(events)
		// s3..s9/s14 stream with an EMPTY message list in the probe.
		got["request"] = requestRecord("POST", model.GenerateURL(), runHeaders,
			m1BodyWith(t, []any{}), nil)
		checkPin(t, name, got)
	}

	streamCase("s3_m1_error_event", []string{
		"event: error",
		`data: {"message": "upstream blew up", "status_code": 503}`, ""})
	streamCase("s4_m1_error_type", []string{
		`data: {"type": "error", "message": "", "status_code": "500"}`, ""})
	streamCase("s5_m1_malformed", []string{
		`data: {"type":`, "data: 1", ""})
	streamCase("s6_m1_non_object_frame", []string{`data: [1, 2]`, ""})
	streamCase("s7_m1_trailing_frame_dropped", []string{
		`data: {"type": "delta", "text": "x"}`})
	streamCase("s8_m1_empty_data_resets_kind", []string{
		"event: error", "", `data: {"type": "delta", "text": "ok"}`, ""})
	streamCase("s9_m1_prefixed_lines", []string{
		"  data: ignored", "event:deltas",
		`data:   {"type": "delta", "text": "sp"}`, "  "})

	// s14: the transport raises mid-stream. The event flux before the failure is
	// preserved and the failure maps to the 504 branch; translating the httpx
	// exception itself is the caller's I/O seam.
	midEvents := decodeLines(t, model.NewStreamDecoder(), []string{
		`data: {"type": "delta", "text": "par"}`, ""})
	midFailure := errorOut(StreamTimedOut())
	midFailure["events"] = eventsAny(midEvents)
	midFailure["request"] = requestRecord("POST", model.GenerateURL(), runHeaders,
		m1BodyWith(t, []any{}), nil)
	checkPin(t, "s14_mid_stream_timeout", midFailure)

	// s10/s11/s15: the non-200 gate carries that status verbatim, and reads
	// (then discards) the body, so even a 204 is an error.
	for name, statusCode := range map[string]int{
		"s10_status_error": 500, "s11_status_error_404": 404, "s15_status_204_empty": 204,
	} {
		err := StreamStatusError(statusCode)
		checkPin(t, name, map[string]any{"model_stream_error": streamErrorProjection(err), "events": []any{}})
	}
	checkPin(t, "s12_transport_timeout", map[string]any{
		"model_stream_error": streamErrorProjection(StreamTimedOut()), "events": []any{}})
	checkPin(t, "s13_transport_connect", map[string]any{
		"model_stream_error": streamErrorProjection(StreamTransportFailure()), "events": []any{}})

	// The decoder drops an unterminated frame at end of stream (Close is a
	// no-op, mirroring the Python generator ending).
	trailing := model.NewStreamDecoder()
	if produced, _ := trailing.FeedLine(`data: {"type": "delta", "text": "x"}`); len(produced) != 0 {
		t.Fatal("a data line must not emit without a terminating blank line")
	}
	if produced := trailing.Close(); len(produced) != 0 {
		t.Fatal("Close must not flush the pending frame")
	}
}

func TestContractNormalizer(t *testing.T) {
	cases := []struct {
		name  string
		event runevents.Obj
	}{
		{"n1_output_delta_both", obj(entry("type", "model.output.delta"),
			entry("content_delta", "a"), entry("reasoning_content_delta", "r"))},
		{"n2_output_delta_content_only", obj(entry("type", "model.output.delta"),
			entry("content_delta", "a"))},
		{"n3_output_delta_empty", obj(entry("type", "model.output.delta"),
			entry("content_delta", ""), entry("reasoning_content_delta", ""))},
		{"n4_tool_call_both", obj(entry("type", "model.tool_call.delta"),
			entry("index", int64(2)), entry("id", "c2"), entry("name", "echo"),
			entry("arguments_delta", "{"))},
		{"n5_tool_call_id_only", obj(entry("type", "model.tool_call.delta"),
			entry("id", "c3"))},
		{"n6_tool_call_name_none", obj(entry("type", "model.tool_call.delta"),
			entry("name", nil), entry("index", int64(0)))},
		{"n7_tool_call_string_index", obj(entry("type", "model.tool_call.delta"),
			entry("index", "3"), entry("name", "n"))},
		{"n8_tool_call_float_index", obj(entry("type", "model.tool_call.delta"),
			entry("index", 3.9), entry("name", "n"))},
		{"n9_tool_call_bad_index", obj(entry("type", "model.tool_call.delta"),
			entry("index", nil), entry("name", "n"))},
		{"n10_usage_missing", obj(entry("type", "model.usage"))},
		{"n11_usage_null", obj(entry("type", "model.usage"), entry("usage", nil))},
		{"n12_completed_default", obj(entry("type", "model.completed"))},
		{"n13_completed_empty_reason", obj(entry("type", "model.completed"),
			entry("finish_reason", ""))},
		{"n14_failed", obj(entry("type", "model.failed"), entry("error", obj(
			entry("message", "provider exploded"), entry("status_code", int64(503)))))},
		{"n15_failed_no_error", obj(entry("type", "model.failed"))},
		{"n16_unknown", obj(entry("type", "model.started"))},
		{"n17_no_type", obj(entry("content_delta", "x"))},
	}
	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			events, err := NormalizeContractEvent(testCase.event)
			var got map[string]any
			if err != nil {
				got = errorOut(err)
				checkPin(t, testCase.name, got)
				return
			}
			got = map[string]any{"events": eventsAny(events)}
			checkPin(t, testCase.name, got)
			if _, ok := orderedPins["o_"+testCase.name]; ok {
				checkOrderPin(t, "o_"+testCase.name, eventsAny(events))
			}
		})
	}
}

// ---------------------------------------------------------------------------
// failover
// ---------------------------------------------------------------------------

func failoverProviders() []modelroute.ProviderConfig {
	first := providerConfig()
	first.ProviderID = "prov_a"
	first.Model = "model-a"
	second := providerConfig()
	second.ProviderID = "prov_b"
	second.Model = "model-b"
	return []modelroute.ProviderConfig{first, second}
}

func failoverRequest(config modelroute.ProviderConfig) StreamRequest {
	return StreamRequest{
		Config: config, RequestID: "req_probe", RunID: "run_probe", Attempt: 1,
		Messages: []any{obj(entry("role", "user"), entry("content", "hi"))},
		Tools:    []any{}, DeadlineAt: probeDeadline, Temperature: floatPtr(0.3),
	}
}

// TestStreamFailoverSweep pins the retryable-status matrix from the probe.
// The expected failover decision is hardcoded (Python-verified), not read back
// from RetryableStream, so the pin also cross-checks the predicate.
func TestStreamFailoverSweep(t *testing.T) {
	retryable := map[int64]bool{
		408: true, 409: true, 425: true, 429: true, 500: true, 502: true,
		503: true, 504: true, 400: false, 401: false, 404: false, 422: false,
		501: false, 505: false,
	}
	model := NewModelClient(probeBase)
	candidates := failoverProviders()
	for _, statusCode := range []int64{408, 409, 425, 429, 500, 502, 503, 504,
		400, 401, 404, 422, 501, 505} {
		statusCode := statusCode
		name := "f" + strconv.FormatInt(statusCode, 10) + "_failover_sweep"
		t.Run(name, func(t *testing.T) {
			failover, err := NewStreamFailover(candidates)
			if err != nil {
				t.Fatal(err)
			}
			firstBody, err := model.StreamPayload(failoverRequest(candidates[0]))
			if err != nil {
				t.Fatal(err)
			}
			requests := []any{requestRecord("POST", model.GenerateURL(),
				map[string]string{}, firstBody, nil)}
			events := []any{}
			failure := StreamStatusError(int(statusCode))
			providerError, failoverEvent, raise := failover.Fail(failure)
			events = append(events, providerError)
			if retryable[statusCode] {
				if failoverEvent == nil {
					t.Fatalf("status %d must fail over before content", statusCode)
				}
				events = append(events, *failoverEvent)
				secondBody, encodeErr := model.StreamPayload(failoverRequest(candidates[1]))
				if encodeErr != nil {
					t.Fatal(encodeErr)
				}
				requests = append(requests, requestRecord("POST", model.GenerateURL(),
					map[string]string{}, secondBody, nil))
				decoder := model.NewStreamDecoder()
				produced, feedErr := decoder.FeedLine(`data: {"type": "delta", "text": "ok"}`)
				if feedErr != nil {
					t.Fatal(feedErr)
				}
				events = append(events, eventsAny(produced)...)
				more, feedErr := decoder.FeedLine("")
				if feedErr != nil {
					t.Fatal(feedErr)
				}
				events = append(events, eventsAny(more)...)
			} else {
				if failoverEvent != nil || raise == nil {
					t.Fatalf("status %d must not fail over (raise=%v)", statusCode, raise)
				}
				got := errorOut(raise)
				got["events"] = events
				got["requests"] = requests
				checkPin(t, name, got)
				if _, ok := orderedPins["o_"+name]; ok {
					checkOrderPin(t, "o_"+name, events)
				}
				return
			}
			got := map[string]any{"events": events, "requests": requests}
			checkPin(t, name, got)
			if _, ok := orderedPins["o_"+name]; ok {
				checkOrderPin(t, "o_"+name, events)
			}
		})
	}
}

func TestStreamFailoverCases(t *testing.T) {
	model := NewModelClient(probeBase)
	candidates := failoverProviders()

	t.Run("f_content_then_error", func(t *testing.T) {
		failover, err := NewStreamFailover(candidates)
		if err != nil {
			t.Fatal(err)
		}
		firstBody, err := model.StreamPayload(failoverRequest(candidates[0]))
		if err != nil {
			t.Fatal(err)
		}
		decoder := model.NewStreamDecoder()
		produced, err := decoder.FeedLine(`data: {"type": "delta", "text": "partial"}`)
		if err != nil {
			t.Fatal(err)
		}
		flushed, err := decoder.FeedLine("")
		if err != nil {
			t.Fatal(err)
		}
		events := append(eventsAny(produced), eventsAny(flushed)...)
		failover.Observe(flushed)
		providerError, failoverEvent, raise := failover.Fail(StreamTimedOut())
		if failoverEvent != nil || raise == nil {
			t.Fatalf("content already emitted: no failover allowed (raise=%v)", raise)
		}
		events = append(events, providerError)
		got := errorOut(raise)
		got["events"] = events
		got["requests"] = []any{requestRecord("POST", model.GenerateURL(),
			map[string]string{}, firstBody, nil)}
		checkPin(t, "f_content_then_error", got)
		checkOrderPin(t, "o_f_content_then_error", events)
	})

	t.Run("f_last_candidate", func(t *testing.T) {
		last := providerConfig()
		last.ProviderID = "prov_only"
		last.Model = "model-only"
		failover, err := NewStreamFailover([]modelroute.ProviderConfig{last})
		if err != nil {
			t.Fatal(err)
		}
		body, err := model.StreamPayload(failoverRequest(last))
		if err != nil {
			t.Fatal(err)
		}
		providerError, failoverEvent, raise := failover.Fail(StreamStatusError(503))
		if failoverEvent != nil || raise == nil {
			t.Fatalf("last candidate must raise (raise=%v)", raise)
		}
		events := []any{providerError}
		got := errorOut(raise)
		got["events"] = events
		got["requests"] = []any{requestRecord("POST", model.GenerateURL(),
			map[string]string{}, body, nil)}
		checkPin(t, "f_last_candidate", got)
		checkOrderPin(t, "o_f_last_candidate", events)
	})

	t.Run("f_empty_candidates", func(t *testing.T) {
		_, err := NewStreamFailover(nil)
		got := errorOut(err)
		got["events"] = []any{}
		got["requests"] = []any{}
		checkPin(t, "f_empty_candidates", got)
	})

	t.Run("f_three_candidates", func(t *testing.T) {
		third := providerConfig()
		third.ProviderID = "prov_c"
		third.Model = "model-c"
		three := []modelroute.ProviderConfig{candidates[0], candidates[1], third}
		failover, err := NewStreamFailover(three)
		if err != nil {
			t.Fatal(err)
		}
		events := []any{}
		requests := []any{}
		for index, statusCode := range []int{500, 503} {
			body, err := model.StreamPayload(failoverRequest(three[index]))
			if err != nil {
				t.Fatal(err)
			}
			requests = append(requests, requestRecord("POST", model.GenerateURL(),
				map[string]string{}, body, nil))
			providerError, failoverEvent, raise := failover.Fail(StreamStatusError(statusCode))
			if failoverEvent == nil || raise != nil {
				t.Fatalf("candidate %d must fail over (raise=%v)", index, raise)
			}
			events = append(events, providerError, *failoverEvent)
		}
		lastBody, err := model.StreamPayload(failoverRequest(third))
		if err != nil {
			t.Fatal(err)
		}
		requests = append(requests, requestRecord("POST", model.GenerateURL(),
			map[string]string{}, lastBody, nil))
		decoder := model.NewStreamDecoder()
		produced, err := decoder.FeedLine(`data: {"type": "delta", "text": "c"}`)
		if err != nil {
			t.Fatal(err)
		}
		flushed, err := decoder.FeedLine("")
		if err != nil {
			t.Fatal(err)
		}
		events = append(events, eventsAny(produced)...)
		events = append(events, eventsAny(flushed)...)
		checkPin(t, "f_three_candidates", map[string]any{"events": events, "requests": requests})
		checkOrderPin(t, "o_f_three_candidates", events)
	})

	t.Run("f_contract_success", func(t *testing.T) {
		contract := NewModelClient(probeBase)
		contract.GeneratePath = ModelContractGeneratePath
		failover, err := NewStreamFailover([]modelroute.ProviderConfig{providerConfig()})
		if err != nil {
			t.Fatal(err)
		}
		body, err := contract.StreamPayload(StreamRequest{
			Config: providerConfig(), RequestID: "req_probe", RunID: "run_probe",
			Attempt: 1, Messages: []any{}, Tools: []any{},
			DeadlineAt: probeDeadline, Temperature: floatPtr(0.3),
		})
		if err != nil {
			t.Fatal(err)
		}
		events := decodeLines(t, contract.NewStreamDecoder(), []string{
			`data: {"type": "model.completed"}`, "",
		})
		if failover.EmittedContent {
			t.Fatal("a finish event does not start the answer")
		}
		checkPin(t, "f_contract_success", map[string]any{
			"events": eventsAny(events),
			"request": requestRecord("POST", contract.GenerateURL(),
				map[string]string{"X-Run-ID": "run_probe"}, body, nil),
		})
		checkOrderPin(t, "o_f_contract_success_events", eventsAny(events))
	})
}

func TestWaitCallDeadlineGate(t *testing.T) {
	// Python-verified gate sweep (clients.remaining_seconds + the `<= 0.1`
	// expression of wait_call, with the probe clock frozen): the 0.05 floor
	// keeps every past/equal deadline at 0.05, so the gate fires up to exactly
	// 0.1 remaining and not at 0.101.
	tools := NewToolsClient(probeBase)
	deadlines := []string{
		"2026-01-02T03:04:04.000Z", "2026-01-02T03:04:05.073Z",
		"2026-01-02T03:04:05.123Z", "2026-01-02T03:04:05.223Z",
		"2026-01-02T03:04:05.224Z", "bogus", "",
	}
	got := make([]any, 0, len(deadlines))
	for _, deadline := range deadlines {
		got = append(got, map[string]any{
			"deadline": deadline,
			"fires":    tools.WaitCallDeadlineExceeded(deadline, frozenNow),
		})
	}
	checkPin(t, "gate_sweep", got)
}
