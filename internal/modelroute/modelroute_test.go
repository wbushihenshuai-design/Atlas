package modelroute

// Cross-language alignment: every "Python-verified" value below was produced
// by running the REAL Python owner code on CPython 3.12.10 (win32) from the
// repo root, with no source modification and no network:
//
//   python internal/modelroute/testdata/probe_modelroute.py
//
//   - Override/extraction pins (e*): services.model.service.create_app(gateway=
//     RecordingGateway(), provider=BASE); the /api/v1/chat/stream route's
//     endpoint coroutine is awaited directly and its StreamingResponse drained
//     in-process; the recording gateway captures the effective ProviderConfig,
//     messages, tools and temperature actually passed to stream_chat.
//   - Payload pins (p*): real ModelGateway.stream_chat with an injected client
//     and services.model.gateway.stream_chat_completions replaced IN-MEMORY by
//     a capturing async generator (module attribute substitution in the probe
//     only), recording url/payload/headers and object identity.
//   - strip_sweep: str.strip() outputs.
//
// The literal outputs (probe_modelroute.out.jsonl) are hardcoded below; case
// names match the probe's "case" fields. Infinity/NaN pins map to math.Inf/
// math.NaN; -0.0 is compared by sign bit (Go == cannot distinguish it).
//
// Known limits (see package doc): payload key order is semantic (Go maps are
// unordered); messages/tools are not type-checked (truthy non-list values pass
// through, pinned e36/e38); float(bytes) has no JSON analogue; NaN sign is
// unobservable; provider_from_env/list_models/failover/SSE are out of scope.

import (
	"math"
	"reflect"
	"testing"
)

// baseConfig is the probe's BASE ProviderConfig (Python-verified fields).
func baseConfig() ProviderConfig {
	return ProviderConfig{
		ProviderID:      "prov_base",
		BaseURL:         "http://127.0.0.1:9/v1",
		Model:           "base-model",
		APIKey:          "sk-base",
		ReasoningEffort: "medium",
		TimeoutSec:      123.0,
	}
}

// sameFloat compares like the Python pins: NaN==NaN, and ±0.0 by sign bit.
func sameFloat(a, b float64) bool {
	if math.IsNaN(a) || math.IsNaN(b) {
		return math.IsNaN(a) && math.IsNaN(b)
	}
	if a == 0 && b == 0 {
		return math.Signbit(a) == math.Signbit(b)
	}
	return a == b
}

func TestEffectiveProviderCrossLanguage(t *testing.T) {
	cases := []struct {
		name          string
		body          map[string]any
		baseReasoning string // "" ≙ Python None
		wantModel     string
		wantReasoning string
	}{
		{"e1_empty_body", map[string]any{}, "medium", "base-model", "medium"},
		{"e2_model_strip", map[string]any{"model": "  other-model  "}, "medium", "other-model", "medium"},
		{"e3_model_blank", map[string]any{"model": "   "}, "medium", "base-model", "medium"},
		{"e4_model_empty", map[string]any{"model": ""}, "medium", "base-model", "medium"},
		{"e5_model_none", map[string]any{"model": nil}, "medium", "base-model", "medium"},
		{"e6_model_int", map[string]any{"model": float64(123)}, "medium", "base-model", "medium"},
		{"e7_model_list", map[string]any{"model": []any{"x"}}, "medium", "base-model", "medium"},
		{"e8_reasoning_strip", map[string]any{"reasoning_effort": " high "}, "medium", "base-model", "high"},
		{"e9_reasoning_blank", map[string]any{"reasoning_effort": "\t\n"}, "medium", "base-model", "medium"},
		{"e10_reasoning_none", map[string]any{"reasoning_effort": nil}, "medium", "base-model", "medium"},
		{"e11_reasoning_int", map[string]any{"reasoning_effort": float64(5)}, "medium", "base-model", "medium"},
		{"e12_both", map[string]any{"model": "m2", "reasoning_effort": "low"}, "medium", "m2", "low"},
		{"e13_base_reasoning_none", map[string]any{}, "", "base-model", ""},
		{"e14_none_to_high", map[string]any{"reasoning_effort": "high"}, "", "base-model", "high"},
		{"e40_model_sep_strip", map[string]any{"model": "\x1cm\x1f"}, "medium", "m", "medium"},
	}
	for _, tc := range cases {
		base := baseConfig()
		base.ReasoningEffort = tc.baseReasoning
		got := EffectiveProvider(base, tc.body)
		if got.Model != tc.wantModel || got.ReasoningEffort != tc.wantReasoning {
			t.Errorf("%s: model/reasoning = (%q, %q); Python-verified (%q, %q)",
				tc.name, got.Model, got.ReasoningEffort, tc.wantModel, tc.wantReasoning)
		}
		// dataclasses.replace leaves every other field untouched.
		if got.ProviderID != base.ProviderID || got.BaseURL != base.BaseURL ||
			got.APIKey != base.APIKey || got.TimeoutSec != base.TimeoutSec {
			t.Errorf("%s: override must not touch other fields: %#v", tc.name, got)
		}
		// The input config must not be mutated (frozen dataclass semantics).
		if base.Model != "base-model" || base.ReasoningEffort != tc.baseReasoning {
			t.Errorf("%s: input config mutated: %#v", tc.name, base)
		}
	}
}

func TestParseStreamBodyCrossLanguage(t *testing.T) {
	hiMsg := []any{map[string]any{"role": "user", "content": "hi"}}
	fnTool := []any{map[string]any{"type": "function"}}
	cases := []struct {
		name         string
		body         map[string]any
		wantMessages any
		wantTools    any
		wantTemp     float64
		wantErr      string // exact Python exception text; "" = no error
	}{
		{"e1_empty_body", map[string]any{}, []any{}, []any{}, 0.3, ""},
		{"e15_temp_float", map[string]any{"temperature": 0.9}, []any{}, []any{}, 0.9, ""},
		{"e16_temp_str", map[string]any{"temperature": "0.75"}, []any{}, []any{}, 0.75, ""},
		{"e17_temp_zero", map[string]any{"temperature": float64(0)}, []any{}, []any{}, 0.0, ""},
		{"e18_temp_false", map[string]any{"temperature": false}, []any{}, []any{}, 0.0, ""},
		{"e19_temp_true", map[string]any{"temperature": true}, []any{}, []any{}, 1.0, ""},
		{"e20_temp_none", map[string]any{"temperature": nil}, nil, nil, 0,
			"TypeError: float() argument must be a string or a real number, not 'NoneType'"},
		{"e21_temp_bad_str", map[string]any{"temperature": "abc"}, nil, nil, 0,
			"ValueError: could not convert string to float: 'abc'"},
		{"e22_temp_list", map[string]any{"temperature": []any{}}, nil, nil, 0,
			"TypeError: float() argument must be a string or a real number, not 'list'"},
		{"e23_temp_whitespace", map[string]any{"temperature": " 0.5 "}, []any{}, []any{}, 0.5, ""},
		{"e24_temp_underscore", map[string]any{"temperature": "1_0.5"}, []any{}, []any{}, 10.5, ""},
		{"e25_temp_overflow", map[string]any{"temperature": "1e999"}, []any{}, []any{}, math.Inf(1), ""},
		{"e26_temp_underflow", map[string]any{"temperature": "1e-999"}, []any{}, []any{}, 0.0, ""},
		{"e27_temp_hex", map[string]any{"temperature": "0x10"}, nil, nil, 0,
			"ValueError: could not convert string to float: '0x10'"},
		{"e28_temp_double_underscore", map[string]any{"temperature": "1__0"}, nil, nil, 0,
			"ValueError: could not convert string to float: '1__0'"},
		{"e29_temp_leading_underscore", map[string]any{"temperature": "_1"}, nil, nil, 0,
			"ValueError: could not convert string to float: '_1'"},
		{"e30_temp_trailing_underscore", map[string]any{"temperature": "1_"}, nil, nil, 0,
			"ValueError: could not convert string to float: '1_'"},
		{"e31_temp_infinity", map[string]any{"temperature": "infinity"}, []any{}, []any{}, math.Inf(1), ""},
		{"e32_temp_neg_inf", map[string]any{"temperature": "-INF"}, []any{}, []any{}, math.Inf(-1), ""},
		{"e33_temp_nan", map[string]any{"temperature": "nan"}, []any{}, []any{}, math.NaN(), ""},
		{"e34_none_messages_tools", map[string]any{"messages": nil, "tools": nil}, []any{}, []any{}, 0.3, ""},
		{"e35_messages_tools_passthrough", map[string]any{"messages": hiMsg, "tools": fnTool}, hiMsg, fnTool, 0.3, ""},
		{"e36_messages_truthy_str", map[string]any{"messages": "abc"}, "abc", []any{}, 0.3, ""},
		{"e37_empty_dict_falsy", map[string]any{"messages": map[string]any{}, "tools": map[string]any{}}, []any{}, []any{}, 0.3, ""},
		{"e38_messages_truthy_dict", map[string]any{"messages": map[string]any{"a": float64(1)}}, map[string]any{"a": float64(1)}, []any{}, 0.3, ""},
		{"e39_temp_fullwidth", map[string]any{"temperature": "１.５"}, []any{}, []any{}, 1.5, ""},
		{"e41_temp_dict", map[string]any{"temperature": map[string]any{}}, nil, nil, 0,
			"TypeError: float() argument must be a string or a real number, not 'dict'"},
		{"e42_temp_empty_str", map[string]any{"temperature": ""}, nil, nil, 0,
			"ValueError: could not convert string to float: ''"},
		{"e43_temp_dot_five", map[string]any{"temperature": ".5"}, []any{}, []any{}, 0.5, ""},
		{"e44_temp_five_dot", map[string]any{"temperature": "5."}, []any{}, []any{}, 5.0, ""},
		{"e45_temp_exp_underscore", map[string]any{"temperature": "1e1_0"}, []any{}, []any{}, 10000000000.0, ""},
		{"e46_temp_underscore_before_dot", map[string]any{"temperature": "1_.5"}, nil, nil, 0,
			"ValueError: could not convert string to float: '1_.5'"},
		{"e47_temp_underscore_after_dot", map[string]any{"temperature": "1._5"}, nil, nil, 0,
			"ValueError: could not convert string to float: '1._5'"},
		{"e48_temp_inner_space", map[string]any{"temperature": "1 2"}, nil, nil, 0,
			"ValueError: could not convert string to float: '1 2'"},
		{"e49_temp_nel_strip", map[string]any{"temperature": "\u00850.5\u00a0"}, []any{}, []any{}, 0.5, ""},
		{"e50_temp_plus", map[string]any{"temperature": "+0.25"}, []any{}, []any{}, 0.25, ""},
		{"e51_temp_quote_repr", map[string]any{"temperature": "ab'c"}, nil, nil, 0,
			"ValueError: could not convert string to float: \"ab'c\""},
		{"e52_temp_dquote_repr", map[string]any{"temperature": "say \"hi\""}, nil, nil, 0,
			"ValueError: could not convert string to float: 'say \"hi\"'"},
		{"e53_temp_blank_str", map[string]any{"temperature": "  "}, nil, nil, 0,
			"ValueError: could not convert string to float: '  '"},
		{"e54_temp_fullwidth_underscore", map[string]any{"temperature": "１_０"}, []any{}, []any{}, 10.0, ""},
		{"e55_temp_superscript", map[string]any{"temperature": "²"}, nil, nil, 0,
			"ValueError: could not convert string to float: '²'"},
		{"e56_temp_neg_zero", map[string]any{"temperature": "-0.0"}, []any{}, []any{}, math.Copysign(0, -1), ""},
		{"e57_temp_nan_sign", map[string]any{"temperature": "-nan"}, []any{}, []any{}, math.NaN(), ""},
		{"e58_temp_dot_only", map[string]any{"temperature": "."}, nil, nil, 0,
			"ValueError: could not convert string to float: '.'"},
		{"e59_temp_exp_no_digits", map[string]any{"temperature": "1e"}, nil, nil, 0,
			"ValueError: could not convert string to float: '1e'"},
		{"e60_temp_unicode_space", map[string]any{"temperature": "\u20030.5\u3000"}, []any{}, []any{}, 0.5, ""},
	}
	for _, tc := range cases {
		got, err := ParseStreamBody(tc.body)
		if tc.wantErr != "" {
			if err == nil || err.Error() != tc.wantErr {
				t.Errorf("%s: error = %v; Python-verified %q", tc.name, err, tc.wantErr)
			}
			continue
		}
		if err != nil {
			t.Errorf("%s: unexpected error %v", tc.name, err)
			continue
		}
		if !reflect.DeepEqual(got.Messages, tc.wantMessages) {
			t.Errorf("%s: messages = %#v; Python-verified %#v", tc.name, got.Messages, tc.wantMessages)
		}
		if !reflect.DeepEqual(got.Tools, tc.wantTools) {
			t.Errorf("%s: tools = %#v; Python-verified %#v", tc.name, got.Tools, tc.wantTools)
		}
		if !sameFloat(got.Temperature, tc.wantTemp) {
			t.Errorf("%s: temperature = %v; Python-verified %v", tc.name, got.Temperature, tc.wantTemp)
		}
	}
}

func TestStreamChatPayloadCrossLanguage(t *testing.T) {
	hiMsg := []any{map[string]any{"role": "user", "content": "hi"}}
	echoTool := []any{map[string]any{"type": "function", "function": map[string]any{"name": "echo"}}}
	withReasoning := func(effort string) ProviderConfig {
		c := baseConfig()
		c.ReasoningEffort = effort
		return c
	}
	withBaseURL := func(url string) ProviderConfig {
		c := baseConfig()
		c.BaseURL = url
		return c
	}
	withKey := func(key string) ProviderConfig {
		c := baseConfig()
		c.APIKey = key
		return c
	}
	cases := []struct {
		name        string
		config      ProviderConfig
		messages    any
		tools       any
		temperature float64
		wantPayload map[string]any
		wantURL     string
		wantHeaders map[string]string
	}{
		{ // p1_default (stream_chat temperature default 0.3)
			name: "p1_default", config: baseConfig(), messages: hiMsg, tools: echoTool,
			temperature: DefaultTemperature,
			wantPayload: map[string]any{"model": "base-model", "messages": hiMsg, "tools": echoTool,
				"temperature": 0.3, "reasoning_effort": "medium"},
			wantURL: "http://127.0.0.1:9/v1/chat/completions", wantHeaders: map[string]string{"Authorization": "Bearer sk-base"},
		},
		{ // p2_reasoning_none: key omitted
			name: "p2_reasoning_none", config: withReasoning(""), messages: hiMsg, tools: echoTool,
			temperature: DefaultTemperature,
			wantPayload: map[string]any{"model": "base-model", "messages": hiMsg, "tools": echoTool, "temperature": 0.3},
			wantURL:     "http://127.0.0.1:9/v1/chat/completions", wantHeaders: map[string]string{"Authorization": "Bearer sk-base"},
		},
		{ // p3_reasoning_empty: "" is falsy → key omitted
			name: "p3_reasoning_empty", config: withReasoning(""), messages: hiMsg, tools: echoTool,
			temperature: DefaultTemperature,
			wantPayload: map[string]any{"model": "base-model", "messages": hiMsg, "tools": echoTool, "temperature": 0.3},
			wantURL:     "http://127.0.0.1:9/v1/chat/completions", wantHeaders: map[string]string{"Authorization": "Bearer sk-base"},
		},
		{ // p4_url_rstrip: ALL trailing slashes stripped
			name: "p4_url_rstrip", config: withBaseURL("http://x/v1///"), messages: hiMsg, tools: echoTool,
			temperature: DefaultTemperature,
			wantPayload: map[string]any{"model": "base-model", "messages": hiMsg, "tools": echoTool,
				"temperature": 0.3, "reasoning_effort": "medium"},
			wantURL: "http://x/v1/chat/completions", wantHeaders: map[string]string{"Authorization": "Bearer sk-base"},
		},
		{ // p5_no_api_key: empty header map
			name: "p5_no_api_key", config: withKey(""), messages: hiMsg, tools: echoTool,
			temperature: DefaultTemperature,
			wantPayload: map[string]any{"model": "base-model", "messages": hiMsg, "tools": echoTool,
				"temperature": 0.3, "reasoning_effort": "medium"},
			wantURL: "http://127.0.0.1:9/v1/chat/completions", wantHeaders: map[string]string{},
		},
		{ // p6_temp_zero: explicit 0.0 kept (not defaulted)
			name: "p6_temp_zero", config: baseConfig(), messages: hiMsg, tools: echoTool, temperature: 0.0,
			wantPayload: map[string]any{"model": "base-model", "messages": hiMsg, "tools": echoTool,
				"temperature": 0.0, "reasoning_effort": "medium"},
			wantURL: "http://127.0.0.1:9/v1/chat/completions", wantHeaders: map[string]string{"Authorization": "Bearer sk-base"},
		},
		{ // p7_empty_base_url
			name: "p7_empty_base_url", config: withBaseURL(""), messages: hiMsg, tools: echoTool,
			temperature: DefaultTemperature,
			wantPayload: map[string]any{"model": "base-model", "messages": hiMsg, "tools": echoTool,
				"temperature": 0.3, "reasoning_effort": "medium"},
			wantURL: "/chat/completions", wantHeaders: map[string]string{"Authorization": "Bearer sk-base"},
		},
		{ // p8_temp_1_5_low
			name: "p8_temp_1_5_low", config: withReasoning("low"), messages: hiMsg, tools: echoTool, temperature: 1.5,
			wantPayload: map[string]any{"model": "base-model", "messages": hiMsg, "tools": echoTool,
				"temperature": 1.5, "reasoning_effort": "low"},
			wantURL: "http://127.0.0.1:9/v1/chat/completions", wantHeaders: map[string]string{"Authorization": "Bearer sk-base"},
		},
		{ // p9_empty_messages_tools
			name: "p9_empty_messages_tools", config: baseConfig(), messages: []any{}, tools: []any{},
			temperature: DefaultTemperature,
			wantPayload: map[string]any{"model": "base-model", "messages": []any{}, "tools": []any{},
				"temperature": 0.3, "reasoning_effort": "medium"},
			wantURL: "http://127.0.0.1:9/v1/chat/completions", wantHeaders: map[string]string{"Authorization": "Bearer sk-base"},
		},
	}
	for _, tc := range cases {
		got := StreamChatPayload(tc.config, tc.messages, tc.tools, tc.temperature)
		if !reflect.DeepEqual(got, tc.wantPayload) {
			t.Errorf("%s payload:\n Go  = %#v\n Python-verified = %#v", tc.name, got, tc.wantPayload)
		}
		if url := StreamChatURL(tc.config.BaseURL); url != tc.wantURL {
			t.Errorf("%s url = %q; Python-verified %q", tc.name, url, tc.wantURL)
		}
		if headers := StreamChatHeaders(tc.config.APIKey); !reflect.DeepEqual(headers, tc.wantHeaders) {
			t.Errorf("%s headers = %#v; Python-verified %#v", tc.name, headers, tc.wantHeaders)
		}
	}

	// p1 messages_is_same / tools_is_same (Python-verified true): the payload
	// stores the SAME objects — in Go, the same slice backing arrays.
	payload := StreamChatPayload(baseConfig(), hiMsg, echoTool, DefaultTemperature)
	gotMsgs := payload["messages"].([]any)
	gotTools := payload["tools"].([]any)
	if &gotMsgs[0] != &hiMsg[0] || &gotTools[0] != &echoTool[0] {
		t.Error("payload must reference the input messages/tools (Python identity pins)")
	}
}

// TestStreamEndpointPipeline composes the ported pieces exactly like the
// Python endpoint + gateway: override → extraction → payload/url/headers.
// Expected values are Python-verified pins: e1/e61 endpoint recordings
// (e61_full_pipeline is this exact composed body) and p1/p9 payload shapes;
// the payload assembly from the recorded inputs is the pinned p1 rule.
func TestStreamEndpointPipeline(t *testing.T) {
	cases := []struct {
		name        string
		body        map[string]any
		wantPayload map[string]any
	}{
		{ // e1 + p9: empty body → configured provider, empty lists, 0.3
			name: "e1_p9_empty_body",
			body: map[string]any{},
			wantPayload: map[string]any{"model": "base-model", "messages": []any{}, "tools": []any{},
				"temperature": 0.3, "reasoning_effort": "medium"},
		},
		{ // e61_full_pipeline: override + extraction recorded by the real endpoint
			name: "e61_full_pipeline",
			body: map[string]any{
				"model":            "  other-model  ",
				"reasoning_effort": " low ",
				"messages":         []any{map[string]any{"role": "user", "content": "hi"}},
				"tools":            []any{map[string]any{"type": "function", "function": map[string]any{"name": "echo"}}},
				"temperature":      "0.75",
			},
			wantPayload: map[string]any{
				"model":            "other-model",
				"messages":         []any{map[string]any{"role": "user", "content": "hi"}},
				"tools":            []any{map[string]any{"type": "function", "function": map[string]any{"name": "echo"}}},
				"temperature":      0.75,
				"reasoning_effort": "low",
			},
		},
	}
	for _, tc := range cases {
		effective := EffectiveProvider(baseConfig(), tc.body)
		req, err := ParseStreamBody(tc.body)
		if err != nil {
			t.Errorf("%s: unexpected error %v", tc.name, err)
			continue
		}
		got := StreamChatPayload(effective, req.Messages, req.Tools, req.Temperature)
		if !reflect.DeepEqual(got, tc.wantPayload) {
			t.Errorf("%s payload:\n Go  = %#v\n Python-verified = %#v", tc.name, got, tc.wantPayload)
		}
		if url := StreamChatURL(effective.BaseURL); url != "http://127.0.0.1:9/v1/chat/completions" {
			t.Errorf("%s url = %q", tc.name, url)
		}
	}
}

func TestPythonStripCrossLanguage(t *testing.T) {
	// Python-verified strip_sweep: str.strip() on CPython 3.12.10. Note
	// U+001C/U+001F ARE stripped (Python isspace) while U+001B and U+200B are
	// NOT — unicode.IsSpace alone would get the separators wrong.
	cases := []struct{ value, want string }{
		{"  m  ", "m"},
		{"\t\nm\r\v\f", "m"},
		{"\x1cm\x1f", "m"},
		{"\u0085m\u00a0", "m"},
		{"\u2003m\u3000", "m"},
		{"\u2028m\u2029", "m"},
		{"\x1bm\x1b", "\x1bm\x1b"},
		{"m", "m"},
		{"", ""},
		{"   ", ""},
		{"\u00a0", ""},
		{"m n", "m n"},
		{"\u1680m\u202f", "m"},
		{"\u200bm", "\u200bm"},
		{"ｍ", "ｍ"},
	}
	for _, tc := range cases {
		if got := pythonStrip(tc.value); got != tc.want {
			t.Errorf("pythonStrip(%q) = %q; Python-verified str.strip() = %q", tc.value, got, tc.want)
		}
	}
}
