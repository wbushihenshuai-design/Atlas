package gatewaylogic

// Cross-language alignment: every "Python-verified" value below was produced by
// running the REAL Python owner code on CPython 3.12.10 (win32) from the repo
// root, with no source modification and no network:
//
//	python internal/gatewaylogic/testdata/probe_gatewaylogic.py
//
// (committed literal output: probe_gatewaylogic.out.jsonl; two consecutive runs
// are byte-identical). The probe calls services.gateway.idempotency.
// fingerprint_payload (real json.dumps + hashlib), IdempotencyStore with its
// own injected clock, replay_response / in_flight_response (real JSONResponse
// objects), services.gateway.ratelimit TokenBucket/RateLimiter with an injected
// clock (for RateLimiter the module attribute ratelimit.TokenBucket is replaced
// IN-MEMORY by a subclass that only forwards the frozen clock) and
// services.gateway.errors rate_limited / conflict.
//
// Case names below match the probe's "case" fields. Response pins compare the
// decision content (status, decoded JSON body, the explicit contract headers);
// Starlette's automatic content-length/content-type headers and HTTP header
// case-folding are transport concerns, not part of this owner's decision.
//
// Known limits (see package doc): method.upper() only matches CPython for ASCII
// methods; Python ints beyond int64 / lone surrogates are rejected here on
// purpose (pinned below as fp_big_int_2p70 / fp_lone_surrogate); dict keys are
// strings only.

import (
	"math"
	"strings"
	"testing"
)

const (
	probeRun  = "run_019b0000-0000-7000-8000-00000000000a"
	probeReq  = "req_019b0000-0000-7000-8000-000000000002"
	probeReq2 = "req_ffffffff-ffff-4fff-8fff-ffffffffffff"
)

// probeRunBody is the probe's BODY_RUN (request_id is transport metadata).
func probeRunBody(requestID string) map[string]any {
	return map[string]any{
		"run_id":          probeRun,
		"workspace_id":    "ws_019b0000-0000-7000-8000-000000000001",
		"messages":        []any{map[string]any{"role": "user", "content": "你好"}},
		"budget":          map[string]any{"max_tokens": 4096, "max_elapsed_ms": 60000},
		"idempotency_key": "test-run-key-0001",
		"request_id":      requestID,
	}
}

func TestFingerprintPayloadCrossLanguage(t *testing.T) {
	cases := []struct {
		name   string // probe case name
		method string
		route  string
		query  map[string]any
		body   any
		want   string
	}{
		{"fp_run_body", "POST", "/api/v1/runs", nil, probeRunBody(probeReq),
			"b75556967f4b129c08f353edffe0a66a9ee89616c00197b4aaabf7e98d192670"},
		{"fp_run_body_fresh_request_id", "POST", "/api/v1/runs", nil, probeRunBody(probeReq2),
			"b75556967f4b129c08f353edffe0a66a9ee89616c00197b4aaabf7e98d192670"},
		{"fp_run_body_dict_order", "POST", "/api/v1/runs", nil, map[string]any{
			"budget":          map[string]any{"max_elapsed_ms": 60000, "max_tokens": 4096},
			"messages":        []any{map[string]any{"role": "user", "content": "你好"}},
			"idempotency_key": "test-run-key-0001",
			"run_id":          probeRun,
			"workspace_id":    "ws_019b0000-0000-7000-8000-000000000001",
		}, "b75556967f4b129c08f353edffe0a66a9ee89616c00197b4aaabf7e98d192670"},
		{"fp_nested_body_order", "POST", "/api/v1/runs", nil, map[string]any{
			"a": map[string]any{"x": 1, "y": []any{map[string]any{"p": 1, "q": 2}}},
			"b": []any{map[string]any{"z": true}, map[string]any{"w": nil}},
		}, "deddd36338a4ec11781b1bd8e383cc3a9cdb9c33d46de357d41e42079bd95f14"},
		{"fp_nested_body_order_reordered", "POST", "/api/v1/runs", nil, map[string]any{
			"b": []any{map[string]any{"z": true}, map[string]any{"w": nil}},
			"a": map[string]any{"y": []any{map[string]any{"p": 1, "q": 2}}, "x": 1},
		}, "deddd36338a4ec11781b1bd8e383cc3a9cdb9c33d46de357d41e42079bd95f14"},
		{"fp_query_none", "POST", "/api/v1/runs", nil, map[string]any{"a": 1},
			"5008601db4642c43eec6f51113f0e613dcd98a9794116dbfcadb4952324ca31e"},
		{"fp_query_empty", "POST", "/api/v1/runs", map[string]any{}, map[string]any{"a": 1},
			"5008601db4642c43eec6f51113f0e613dcd98a9794116dbfcadb4952324ca31e"},
		{"fp_query_values", "GET", "/api/v1/artifacts/{artifact_id}",
			map[string]any{"preview": "true", "cursor": nil, "limit": "10"}, nil,
			"825e43b7eb070a406ea3a1942e19ea58df6bc02f29263b6ca5174cebfa465edc"},
		{"fp_list_body", "POST", "/api/v1/tools:execute", nil,
			[]any{map[string]any{"a": 1}, map[string]any{"request_id": probeReq}},
			"cdfa3f172dfb2f86077612650a9f95cf88dfa8250934936c4359572eb9dbbbb5"},
		{"fp_list_body_no_request_id", "POST", "/api/v1/tools:execute", nil,
			[]any{map[string]any{"a": 1}, map[string]any{}},
			"90383dce77716ba828f8e5d58e30712e432a5b64ef063c4172fe8c44f8db40d6"},
		{"fp_body_none", "DELETE", "/api/v1/runs/{run_id}/cancel", nil, nil,
			"61bcac0170de91ac5b7f38abd549a622c8efa3496ee542af6f55b00c9ee25275"},
		{"fp_body_string", "POST", "/webhook/wecom", nil, "raw",
			"a3be8f4477367144a515130f3ac5526e32ffbf123df77c98ba236deaa86a852a"},
		{"fp_body_int", "POST", "/webhook/wecom", nil, 42,
			"fabb0b5dad44b9d6af80d283e5911c49dadb3a7f073d54e0fc4e4aed512cb46e"},
		{"fp_body_float", "POST", "/webhook/wecom", nil, 42.0,
			"4083d27fb273f6d0f6595d6650517dd04881202cfb94df9f440def2d66b410e4"},
		{"fp_body_bool", "POST", "/webhook/wecom", nil, false,
			"a1ae1c5a6f736fb7e11f096f82eb284a7cf8132f712de99c54ceaa9d66e9a8b2"},
		{"fp_body_empty_dict", "POST", "/api/v1/runs", nil, map[string]any{},
			"fe55882587060f3b7a690ea6d5ad2041f04cd5ec95dc45189798b2422b825ee8"},
		{"fp_body_only_request_id", "POST", "/api/v1/runs", nil,
			map[string]any{"request_id": probeReq},
			"fe55882587060f3b7a690ea6d5ad2041f04cd5ec95dc45189798b2422b825ee8"},
		{"fp_method_lowercase", "post", "/api/v1/runs", nil, map[string]any{"a": 1},
			"5008601db4642c43eec6f51113f0e613dcd98a9794116dbfcadb4952324ca31e"},
		{"fp_method_mixedcase", "PoSt", "/api/v1/runs", nil, map[string]any{"a": 1},
			"5008601db4642c43eec6f51113f0e613dcd98a9794116dbfcadb4952324ca31e"},
		{"fp_parent_run_route", "POST", "/api/v1/runs/{parent_run_id}/children",
			map[string]any{"note": "子 run"},
			map[string]any{"parent_run_id": probeRun, "child": 1},
			"985d5b0d36dd9f1f189ac5fd5f8fef7d5a8073cd9b1ba1ea5aa32e009c09d4f5"},
		{"fp_unicode_raw", "POST", "/api/v1/memories", nil, map[string]any{
			"正文": "中文 🎉", "Z": "uppercase", "é": "accent",
		}, "47523fab2a96610d4649459ac7cb4a15cbcb4800207769e36c73b7c90e2720f7"},
		{"fp_key_codepoint_sort", "POST", "/api/v1/memories", nil, map[string]any{
			"a": 1, "é": 2, "Z": 3, "中": 4, "\x7f": 5, "A": 6,
		}, "0e653b823350435be37b3a7ccea718fcfc7a95a29c5ba52f0ed264b1ac8aba42"},
		{"fp_control_chars", "POST", "/api/v1/memories", nil,
			map[string]any{"s": "\x00\x01\b\f\n\r\t\x1a\x1f\x7f"},
			"5f8b8cb00f6893376bd1e3059c9b0462a76fe4e963e85e85d0383461fc4c5884"},
		{"fp_quote_backslash", "POST", "/api/v1/memories", nil,
			map[string]any{"s": "he said \"hi\" \\ end /"},
			"55ed6192e645dc32280883331ea43f298d5fef765f1e38300bda928fb6725a35"},
		{"fp_line_separators", "POST", "/api/v1/memories", nil,
			map[string]any{"s": "a\u2028b\u2029c"},
			"1dafdddc3f573ec215cee9f5afd5fa6ddc6b4826cb45f73cf35d73df042216f2"},
		{"fp_numbers", "POST", "/api/v1/runs", nil, map[string]any{
			"i": 1, "f": 1.0, "zero": 0.0, "neg_zero": math.Copysign(0, -1),
			"small": 0.1, "big": 1e16, "boundary15": 1e15,
			"tiny": 1e-5, "t4": 1e-4, "third": 1.0 / 3,
			"pi": 3.141592653589793, "neg": -123.456,
			"max": 1.7976931348623157e308,
		}, "fe2a07a3d2472ea8de37873faaddcfecf9cdf292412b1b75b7134bd5c79464e9"},
		{"fp_special_floats", "POST", "/api/v1/runs", nil, map[string]any{
			"nan": math.NaN(), "inf": math.Inf(1), "ninf": math.Inf(-1),
		}, "cfcc98d81442e54f262fcc307ffe06e9ff170b5f2c437a63368072bdd53fb308"},
		{"fp_deep_nesting", "POST", "/api/v1/runs", nil, map[string]any{
			"l1": map[string]any{"l2": map[string]any{"l3": map[string]any{
				"l4": map[string]any{"l5": []any{map[string]any{"l6": "end"}}},
			}}},
		}, "7e3d5e5561e1963caac1e347409ef1d34ebdaec233243cc305d1f655f611c6ba"},
		{"fp_default_str_datetime", "PUT", "/api/v1/documents/{document_id}:generate", nil,
			map[string]any{"when": PyObject{Str: "2026-01-02 03:04:05.123000+00:00"}, "n": 1},
			"9488a0529c51cdea6fe334415984a448e28982a0ddbe08870214fd3e08f771f5"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, err := FingerprintPayload(tc.method, tc.route, tc.query, tc.body)
			if err != nil {
				t.Fatalf("FingerprintPayload: %v", err)
			}
			if got != tc.want {
				t.Errorf("fingerprint = %s, want %s", got, tc.want)
			}
		})
	}
}

func TestFingerprintIntVsFloatCrossLanguage(t *testing.T) {
	// Python-verified: {"a": 1} and {"a": 1.0} fingerprint differently because
	// int and float repr differ in Python (and in the Go encoder).
	intFingerprint, err := FingerprintPayload("POST", "/api/v1/runs", nil, map[string]any{"a": 1})
	if err != nil {
		t.Fatalf("int fingerprint: %v", err)
	}
	floatFingerprint, err := FingerprintPayload("POST", "/api/v1/runs", nil, map[string]any{"a": 1.0})
	if err != nil {
		t.Fatalf("float fingerprint: %v", err)
	}
	if intFingerprint != "5008601db4642c43eec6f51113f0e613dcd98a9794116dbfcadb4952324ca31e" {
		t.Errorf("int fingerprint = %s", intFingerprint)
	}
	if floatFingerprint != "09abf68dd9e4a43667ed8712fc3acf0f0c3c5ad7d343be8afbad7ffff88bb7d5" {
		t.Errorf("float fingerprint = %s", floatFingerprint)
	}
	if intFingerprint == floatFingerprint {
		t.Error("int 1 and float 1.0 must not share a fingerprint")
	}
}

func TestFloatReprCrossLanguage(t *testing.T) {
	// Python-verified: repr(v) sweep from CPython 3.12.10 (probe fp_float_sweep).
	cases := []struct {
		value float64
		want  string
	}{
		{0.0, "0.0"},
		{math.Copysign(0, -1), "-0.0"},
		{1.0, "1.0"},
		{-1.0, "-1.0"},
		{0.1, "0.1"},
		{1.0 / 3, "0.3333333333333333"},
		{2.0 / 3, "0.6666666666666666"},
		{1e-5, "1e-05"},
		{1e-4, "0.0001"},
		{1e-7, "1e-07"},
		{1.2e-8, "1.2e-08"},
		{1e6, "1000000.0"},
		{1e15, "1000000000000000.0"},
		{1e16, "1e+16"},
		{1e17, "1e+17"},
		{1e21, "1e+21"},
		{1e22, "1e+22"},
		{1e-320, "1e-320"},
		{5e-324, "5e-324"},
		{1.7976931348623157e308, "1.7976931348623157e+308"},
		{-1.7976931348623157e308, "-1.7976931348623157e+308"},
		{123.456, "123.456"},
		{-123.456, "-123.456"},
		{1.5e16, "1.5e+16"},
		{9999999999999998.0, "9999999999999998.0"},
		{1234567890123456.0, "1234567890123456.0"},
		{0.0001234, "0.0001234"},
		{2.5, "2.5"},
		{-2.5, "-2.5"},
		{3.141592653589793, "3.141592653589793"},
		{2.718281828459045, "2.718281828459045"},
		{9.999999999999999e22, "1e+23"},
	}
	for _, tc := range cases {
		if got := pyFloatRepr(tc.value); got != tc.want {
			t.Errorf("pyFloatRepr(%v) = %q, want %q", tc.value, got, tc.want)
		}
	}

	// The last 18 sweep rows are random.Random(20260102).uniform draws whose
	// pins are the Python repr strings; repr round-trips, so parsing yields the
	// exact double CPython formatted.
	randomPins := []string{
		"703076.4779827399", "646045.0309167516", "-775249.5758326106",
		"872297.9388003622", "564420.2614312558", "899148.8414967861",
		"100037.13928651996", "-614858.4041785747", "-693208.661094697",
		"225193.93100190628", "237757.31988149486", "1163.2805643586908",
		"5.387548268674193e-10", "-8.441448990741517e-10", "7.805788413025392e-10",
		"-6.295796030200671e-10", "4.292110977923653e-11", "-8.353043279705213e-10",
	}
	for _, pin := range randomPins {
		value := mustFloat(t, pin)
		if got := pyFloatRepr(value); got != pin {
			t.Errorf("pyFloatRepr(%s) = %q, want the Python pin", pin, got)
		}
	}
}

func TestPyFloatLiteralSpecialValues(t *testing.T) {
	// Python-verified: json.dumps emits allow_nan literals for non-finite floats
	// (probe fp_special_floats exercises the whole fingerprint).
	special := []struct {
		value float64
		want  string
	}{
		{math.NaN(), "NaN"},
		{math.Inf(1), "Infinity"},
		{math.Inf(-1), "-Infinity"},
	}
	for _, tc := range special {
		if got := pyFloatLiteral(tc.value); got != tc.want {
			t.Errorf("pyFloatLiteral(%v) = %q, want %q", tc.value, got, tc.want)
		}
	}
}

func TestCanonicalJSONDocumentedLimits(t *testing.T) {
	// Python-verified divergences, pinned on purpose (probe cases named):
	//   fp_big_int_2p70: Python fingerprints {"n": 2**70} = 1effd18fcb426cc4...
	//     (canonical token 1180591620717411303424). Go's widest value-model int
	//     is int64, so that payload is not expressible; the float64 fallback is a
	//     different token (below).
	//   fp_lone_surrogate: Python raises UnicodeEncodeError on a lone surrogate;
	//     Go has no lone surrogate in valid UTF-8, so invalid UTF-8 is an error.
	//   fp_non_ascii_method_python: "ß".upper() == "SS" in Python while
	//     strings.ToUpper keeps "ß", so a non-ASCII method fingerprints
	//     differently (ASCII HTTP verbs are unaffected).
	canonical, err := CanonicalJSON(map[string]any{
		"method": upperMethod("ß"), "route": "/api/v1/runs", "query": map[string]any{},
		"body": map[string]any{"a": 1},
	})
	if err != nil {
		t.Fatalf("CanonicalJSON: %v", err)
	}
	if want := `{"body":{"a":1},"method":"ß","query":{},"route":"/api/v1/runs"}`; canonical != want {
		t.Errorf("canonical = %s, want %s", canonical, want)
	}
	if got := upperMethod("ß"); got != "ß" {
		t.Errorf(`upperMethod("ß") = %q, want "ß" (Python: "SS")`, got)
	}

	if _, err := FingerprintPayload("POST", "/api/v1/runs", nil, map[string]any{"s": "\xff"}); err == nil {
		t.Error("invalid UTF-8 must be rejected (Python raises UnicodeEncodeError)")
	}
	if _, err := CanonicalJSON(map[string]any{"x": struct{ A int }{1}}); err == nil {
		t.Error("unsupported Go type must be rejected instead of silently approximated")
	}

	// The 2**70 payload: float64 fallback prints a scientific float, never the
	// Python integer token, so Go cannot reproduce the Python fingerprint.
	fallback, err := CanonicalJSON(map[string]any{"n": math.Pow(2, 70)})
	if err != nil {
		t.Fatalf("CanonicalJSON: %v", err)
	}
	if want := `{"n":1.1805916207174113e+21}`; fallback != want {
		t.Errorf("float fallback canonical = %s, want %s", fallback, want)
	}
	if strings.Contains(fallback, "1180591620717411303424") {
		t.Error("float fallback must not pretend to be the Python int token")
	}
	// int64 is the widest integer the value model carries; it matches Python.
	if got, err := CanonicalJSON(map[string]any{"n": int64(math.MaxInt64)}); err != nil || got != `{"n":9223372036854775807}` {
		t.Errorf("int64 canonical = %s, %v", got, err)
	}
}

func TestCanonicalJSONShape(t *testing.T) {
	// Sorted keys, compact separators, raw UTF-8, \u00xx only for controls.
	cases := []struct {
		name  string
		value any
		want  string
	}{
		{"sorted", map[string]any{"b": 1, "a": 2}, `{"a":2,"b":1}`},
		{"nested", map[string]any{"z": []any{1, true, nil}}, `{"z":[1,true,null]}`},
		{"unicode", map[string]any{"k": "中文🎉"}, `{"k":"中文🎉"}`},
		{"controls", map[string]any{"k": "\x00\t\n\u007f"}, `{"k":"\u0000\t\n` + "\u007f" + `"}`},
		{"escapes", map[string]any{"k": "\"\\/"}, `{"k":"\"\\/"}`},
		{"floats", map[string]any{"a": 1.0, "b": 1e16}, `{"a":1.0,"b":1e+16}`},
		{"empty", map[string]any{}, `{}`},
		{"list", []any{}, `[]`},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, err := CanonicalJSON(tc.value)
			if err != nil {
				t.Fatalf("CanonicalJSON: %v", err)
			}
			if got != tc.want {
				t.Errorf("canonical = %q, want %q", got, tc.want)
			}
		})
	}
}

func TestFingerprintRequestIDExclusion(t *testing.T) {
	// Python-verified: request_id is transport metadata, so a retry with a fresh
	// X-Request-ID still replays (probe fp_run_body / fp_run_body_fresh_request_id);
	// for a non-dict body the field is NOT stripped (probe fp_list_body pair).
	first, err := FingerprintPayload("POST", "/api/v1/runs", nil, probeRunBody(probeReq))
	if err != nil {
		t.Fatalf("fingerprint: %v", err)
	}
	second, err := FingerprintPayload("POST", "/api/v1/runs", nil, probeRunBody(probeReq2))
	if err != nil {
		t.Fatalf("fingerprint: %v", err)
	}
	if first != second {
		t.Errorf("fresh request_id changed the fingerprint: %s != %s", first, second)
	}
	listWithID, err := FingerprintPayload("POST", "/api/v1/tools:execute", nil,
		[]any{map[string]any{"a": 1}, map[string]any{"request_id": probeReq}})
	if err != nil {
		t.Fatalf("fingerprint: %v", err)
	}
	listWithoutID, err := FingerprintPayload("POST", "/api/v1/tools:execute", nil,
		[]any{map[string]any{"a": 1}, map[string]any{}})
	if err != nil {
		t.Fatalf("fingerprint: %v", err)
	}
	if listWithID == listWithoutID {
		t.Error("a list body keeps request_id, so the two fingerprints must differ")
	}
	changed, err := FingerprintPayload("POST", "/api/v1/runs", nil, map[string]any{"a": 2})
	if err != nil {
		t.Fatalf("fingerprint: %v", err)
	}
	if changed == first {
		t.Error("a different body must change the fingerprint")
	}
}

func TestFingerprintDigestShape(t *testing.T) {
	fingerprint, err := FingerprintPayload("POST", "/api/v1/runs", nil, nil)
	if err != nil {
		t.Fatalf("fingerprint: %v", err)
	}
	if len(fingerprint) != 64 || strings.ToLower(fingerprint) != fingerprint {
		t.Errorf("want 64 lowercase hex chars (sha256 hexdigest), got %q", fingerprint)
	}
}
