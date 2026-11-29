package modelstream

// Cross-language alignment: every value compared below is produced by the REAL
// services/model owner on CPython 3.12.10 (win32, httpx 0.28.1) from the repo
// root via internal/modelstream/testdata/probe_modelstream.py (output captured
// in probe_modelstream.out.jsonl; two consecutive runs byte-match) and stored in
// pins_test.go by testdata/gen_test_pins.py. No owner source file is modified:
// the probe replaces httpx transport with MockTransport and ModelGateway's
// stream_chat with a scripted async generator IN-MEMORY.
//
// Mirrored quirks pinned here (documented in the package doc, not "fixed"):
// SSE `data:` values are lstrip()ed, a bare "data:" flushes as ""; provider
// frames accept NaN/Infinity and report CPython's exact JSONDecodeError text;
// tool_call arguments accumulate as str(value) per `index` with Python dict key
// equality (1 == 1.0 == True); `started` fires only with a truthy id/name;
// final/validated tool calls sort by index and raise the CPython TypeError on
// mixed str/int keys; the failover matrix is {408,409,425,429,500,502,503,504}
// plus a nil status, and content already emitted blocks failover; the endpoint's
// SSE bytes use json.dumps default separators and a type-less error payload.

import (
	"errors"
	"math/big"
	"reflect"
	"sort"
	"strings"
	"testing"
	"unicode/utf8"

	"atlas/internal/modelroute"
)

const probeBaseURL = "http://127.0.0.1:9/v1"

var probeBase = modelroute.ProviderConfig{
	ProviderID: "prov_base", BaseURL: probeBaseURL, Model: "base-model",
	APIKey: "sk-base", ReasoningEffort: "medium", TimeoutSec: 123,
}

// checkedPins records the pins a test actually compared (see
// TestCrossLanguagePins' coverage guard).
var checkedPins = map[string]bool{}

func o(pairs ...any) Obj {
	out := Obj{}
	for i := 0; i+1 < len(pairs); i += 2 {
		out = append(out, Field{Key: pairs[i].(string), Value: pairs[i+1]})
	}
	return out
}

func toAny(values []Obj) []any {
	out := make([]any, 0, len(values))
	for _, value := range values {
		out = append(out, value)
	}
	return out
}

func stringsToAny(values []string) []any {
	out := make([]any, 0, len(values))
	for _, value := range values {
		out = append(out, value)
	}
	return out
}

func encode(t *testing.T, value any) string {
	t.Helper()
	text, err := EncodeJSON(value)
	if err != nil {
		t.Fatalf("EncodeJSON(%T): %v", value, err)
	}
	return text
}

func checkPin(t *testing.T, name string, value any) {
	t.Helper()
	want, present := orderedPins[name]
	if !present {
		t.Fatalf("no such pin: %s", name)
	}
	checkedPins[name] = true
	if got := encode(t, value); got != want {
		t.Errorf("%s:\n got %q\nwant %q (Python-verified)", name, got, want)
	}
}

func checkSortedPin(t *testing.T, name string, value Obj) {
	t.Helper()
	want, present := sortedPins[name]
	if !present {
		t.Fatalf("no such pin: %s", name)
	}
	checkedPins[name] = true
	if got := encode(t, sortKeysRecursively(value)); got != want {
		t.Errorf("%s:\n got %q\nwant %q (Python-verified, sorted keys)", name, got, want)
	}
}

// sortKeysRecursively applies json.dumps(sort_keys=True) ordering to an Obj
// tree: every object sorts its keys (code-point order == Go byte order for
// UTF-8), arrays keep their order.
func sortKeysRecursively(value any) any {
	switch typed := value.(type) {
	case Obj:
		out := make(Obj, len(typed))
		for index, field := range typed {
			out[index] = Field{Key: field.Key, Value: sortKeysRecursively(field.Value)}
		}
		sort.Slice(out, func(i, j int) bool { return out[i].Key < out[j].Key })
		return out
	case []any:
		out := make([]any, len(typed))
		for index, item := range typed {
			out[index] = sortKeysRecursively(item)
		}
		return out
	}
	return value
}

func statusValue(status *int) any {
	if status == nil {
		return nil
	}
	return int64(*status)
}

func intPtr(value int) *int { return &value }

// ---- probe harnesses -------------------------------------------------------

func raisedOf(err error) Obj {
	var gateway *Error
	if errors.As(err, &gateway) {
		return o("kind", "ModelGatewayError", "message", gateway.Message,
			"status_code", statusValue(gateway.StatusCode), "body", gateway.Body)
	}
	var python *PythonError
	if errors.As(err, &python) {
		return o("kind", python.Kind, "message", python.Message)
	}
	return o("kind", "error", "message", err.Error())
}

func validatedRaisedOf(err error) Obj {
	var gateway *Error
	if errors.As(err, &gateway) {
		return o("kind", "ModelGatewayError", "message", gateway.Message,
			"status_code", statusValue(gateway.StatusCode))
	}
	var python *PythonError
	if errors.As(err, &python) {
		return o("kind", python.Kind, "message", python.Message)
	}
	return o("kind", "error", "message", err.Error())
}

// failoverRaisedOf mirrors the probe's generic except branch of
// failover_case (no body field).
func failoverRaisedOf(err error) Obj {
	var gateway *Error
	if errors.As(err, &gateway) {
		return o("kind", "ModelGatewayError", "message", gateway.Message,
			"status_code", statusValue(gateway.StatusCode))
	}
	var python *PythonError
	if errors.As(err, &python) {
		return o("kind", python.Kind, "message", python.Message)
	}
	return o("kind", "error", "message", err.Error())
}

func stateOf(parser *Parser) Obj {
	out := o("finish_reason", parser.FinishReason, "usage", parser.Usage)
	calls, err := parser.FinalToolCalls()
	if err != nil {
		return append(out, Field{Key: "final", Value: nil}, Field{Key: "final_error", Value: err.Error()})
	}
	return append(out, Field{Key: "final", Value: toAny(calls)})
}

func feedOut(payloads []string, validate bool) Obj {
	parser := NewParser()
	events := []any{}
	for _, payload := range payloads {
		produced, err := parser.FeedPayload(payload)
		for _, event := range produced {
			events = append(events, event)
		}
		if err != nil {
			return o("raised", raisedOf(err), "events", events, "state", stateOf(parser))
		}
	}
	out := o("events", events, "state", stateOf(parser))
	if !validate {
		return out
	}
	calls, err := parser.ValidatedToolCalls()
	if err != nil {
		return append(out, Field{Key: "validated", Value: o("raised", raisedOf(err))})
	}
	return append(out, Field{Key: "validated", Value: o("calls", toAny(calls))})
}

func frameOf(delta Obj, finish ...any) string {
	choice := o("delta", delta)
	if len(finish) > 0 {
		choice = append(choice, Field{Key: "finish_reason", Value: finish[0]})
	}
	text, err := EncodeJSON(o("choices", []any{choice}))
	if err != nil {
		panic(err)
	}
	return text
}

func mustEncode(value any) string {
	text, err := EncodeJSON(value)
	if err != nil {
		panic(err)
	}
	return text
}

func sseText(payloads ...string) string {
	lines := make([]string, len(payloads))
	for i, payload := range payloads {
		lines[i] = "data: " + payload
	}
	return strings.Join(lines, "\n\n") + "\n\n"
}

// splitResponseLines mirrors httpx aiter_lines for the probe bodies: split on
// "\n" and drop the "\r" of CRLF pairs.
func splitResponseLines(body string) []string {
	if body == "" {
		return nil
	}
	raw := strings.Split(body, "\n")
	lines := make([]string, 0, len(raw))
	for _, line := range raw {
		lines = append(lines, strings.TrimSuffix(line, "\r"))
	}
	return lines
}

type streamScript struct {
	status  int
	text    string
	payload Obj
}

func streamOut(script streamScript) Obj {
	payload := script.payload
	if payload == nil {
		payload = Obj{}
	}
	keys := []any{}
	for _, key := range RequestPayload(payload).Keys() {
		keys = append(keys, key)
	}
	events := []any{}
	fail := func(err *Error) Obj {
		return o("raised", o("message", err.Message,
			"status_code", statusValue(err.StatusCode),
			"body_len", int64(utf8.RuneCountInString(err.Body)),
			"body", err.Body), "events", events, "payload_keys", keys)
	}
	if script.status != 0 && script.status != 200 {
		return fail(HTTPStatusError(script.status, script.text))
	}
	stream := NewChatStream()
	produced, err := stream.ConsumeLines(splitResponseLines(script.text))
	for _, event := range produced {
		events = append(events, event)
	}
	if err != nil {
		var gateway *Error
		if errors.As(err, &gateway) {
			return fail(gateway)
		}
		return o("raised", raisedOf(err), "events", events, "payload_keys", keys)
	}
	return o("events", events, "payload_keys", keys)
}

type failoverScript struct {
	configs []modelroute.ProviderConfig
	events  []Obj
	failure *Error
	failed  bool
}

func config(providerID, model string) modelroute.ProviderConfig {
	return modelroute.ProviderConfig{ProviderID: providerID, BaseURL: "http://model/v1",
		Model: model, APIKey: "k"}
}

func failoverOut(scripts []failoverScript) Obj {
	events := []any{}
	calls := []any{}
	failover, err := NewFailover(scripts[0].configs)
	if err != nil {
		return o("raised", raisedOf(err), "events", events, "calls", calls)
	}
	for {
		current := failover.Current()
		calls = append(calls, o("provider_id", current.ProviderID, "model", current.Model))
		script := scripts[failover.Index]
		failover.Observe(script.events)
		for _, event := range script.events {
			events = append(events, event)
		}
		if !script.failed {
			return o("events", events, "calls", calls)
		}
		providerError, failoverEvent, raise := failover.Fail(script.failure)
		events = append(events, providerError)
		if raise != nil {
			return o("raised", failoverRaisedOf(raise), "events", events, "calls", calls)
		}
		events = append(events, *failoverEvent)
	}
}

func bigInt70() *big.Int {
	return new(big.Int).Exp(big.NewInt(2), big.NewInt(70), nil)
}

// ---- tests -----------------------------------------------------------------

func TestSSECrossLanguage(t *testing.T) {
	feed := func(lines []string) []any {
		decoder := &SSEDecoder{}
		out := []any{}
		for _, line := range lines {
			out = append(out, stringsToAny(decoder.Feed(line))...)
		}
		return append(out, stringsToAny(decoder.Close())...)
	}
	cases := map[string][]string{
		"multiline":                 {": heartbeat", "", `data: {"a":`, "data: 1}", "", "data: [DONE]", ""},
		"comment_only":              {": ping"},
		"ignored_fields":            {"event: delta", "id: 7", "retry: 10"},
		"blank_no_parts":            {"", ""},
		"empty_data_field":          {"data:", ""},
		"data_lstrip":               {"data:    x", ""},
		"data_lstrip_unicode":       {"data: \u00a0\u3000x", ""},
		"data_no_space":             {"data:x", ""},
		"data_upper_prefix_ignored": {"Data: x", ""},
		"crlf_endings":              {"data: a\r", "\r", "data: b\r\n", "\r\n"},
		"trailing_newlines":         {"data: a\n\n", ""},
		"runs_of_cr":                {"data: a\r\r\n", ""},
		"close_pending":             {"data: a", "data: b"},
		"data_empty_parts":          {"data: ", "data: ", ""},
		"nested_newline_payload":    {`data: {"s": "a`, `data: b"}`, ""},
	}
	for name, lines := range cases {
		t.Run(name, func(t *testing.T) { checkPin(t, "sse/"+name, feed(lines)) })
	}
	iter := IterSSEData([]string{": c", "", "data: a", "data: b", "", "data: [DONE]", ""})
	checkPin(t, "sse/iter_sse_data", stringsToAny(iter))
}

func TestParserCrossLanguage(t *testing.T) {
	cases := []struct {
		name     string
		payloads []string
		validate bool
	}{
		{"reasoning_and_content", []string{
			frameOf(o("role", "assistant", "reasoning_content", "think-1")),
			frameOf(o("reasoning_content", "think-2")),
			frameOf(o("content", "answer")),
			frameOf(o("content", "more", "reasoning_content", "think-3")),
			frameOf(o(), "stop"),
		}, false},
		{"empty_strings_are_skipped", []string{
			frameOf(o("role", "", "reasoning_content", "", "content", "")),
			frameOf(o("content", "x"), ""),
		}, false},
		{"non_string_text", []string{
			frameOf(o("content", int64(5))),
			frameOf(o("content", []any{"a"})),
		}, false},
		{"tool_calls_aggregate", []string{
			frameOf(o("tool_calls", []any{o("index", int64(0), "id", "call_a", "type", "function",
				"function", o("name", "list_dir", "arguments", ""))})),
			frameOf(o("tool_calls", []any{o("index", int64(0),
				"function", o("arguments", `{"path":`))})),
			frameOf(o("tool_calls", []any{o("index", int64(1), "id", "call_b", "type", "function",
				"function", o("name", "read_file", "arguments", `{"path":"a.md"}`))})),
			frameOf(o("tool_calls", []any{o("index", int64(0),
				"function", o("arguments", ` "."}`))})),
			frameOf(o(), "tool_calls"),
		}, true},
		{"tool_call_index_default", []string{
			frameOf(o("tool_calls", []any{o("id", "call_c",
				"function", o("name", "n", "arguments", "{}"))})),
		}, false},
		{"tool_call_index_float", []string{
			frameOf(o("tool_calls", []any{o("index", int64(1), "id", "call_d",
				"function", o("name", "a", "arguments", "{}"))})),
			frameOf(o("tool_calls", []any{o("index", 1.0,
				"function", o("arguments", `{"x":1}`))})),
		}, false},
		{"tool_call_index_string", []string{
			frameOf(o("tool_calls", []any{o("index", int64(2), "id", "call_e",
				"function", o("name", "a", "arguments", "{}"))})),
			frameOf(o("tool_calls", []any{o("index", "2", "id", "call_f",
				"function", o("name", "b", "arguments", "{}"))})),
		}, false},
		{"tool_call_index_bool", []string{
			frameOf(o("tool_calls", []any{o("index", true, "id", "call_g",
				"function", o("name", "a", "arguments", "{}"))})),
			frameOf(o("tool_calls", []any{o("index", int64(1),
				"function", o("arguments", `{"y":2}`))})),
		}, false},
		{"tool_call_index_null", []string{
			frameOf(o("tool_calls", []any{o("index", nil, "id", "call_h",
				"function", o("name", "a", "arguments", "{}"))})),
		}, false},
		{"tool_call_unhashable", []string{
			frameOf(o("tool_calls", []any{o("index", []any{int64(0)},
				"function", o("name", "a"))})),
		}, false},
		{"tool_call_non_object_item", []string{
			frameOf(o("tool_calls", []any{"x"})),
		}, false},
		{"tool_call_arguments_non_string", []string{
			frameOf(o("tool_calls", []any{o("index", int64(0), "id", "c",
				"function", o("name", "n", "arguments", int64(5)))})),
			frameOf(o("tool_calls", []any{o("index", int64(0),
				"function", o("arguments", o("a", int64(1))))})),
		}, false},
		{"tool_call_arguments_null", []string{
			frameOf(o("tool_calls", []any{o("index", int64(0), "id", "c",
				"function", o("name", "n", "arguments", nil))})),
		}, false},
		{"tool_call_started_requires_id_or_name", []string{
			frameOf(o("tool_calls", []any{o("index", int64(0), "function", o("arguments", "{}"))})),
			frameOf(o("tool_calls", []any{o("index", int64(0), "function", o("arguments", " "))})),
			frameOf(o("tool_calls", []any{o("index", int64(0), "type", "code")})),
			frameOf(o("tool_calls", []any{o("index", int64(0), "id", "call_i")})),
			frameOf(o("tool_calls", []any{o("index", int64(0), "function", o("name", "n"))})),
		}, false},
		{"tool_calls_empty_list", []string{frameOf(o("tool_calls", []any{}))}, false},
		{"tool_calls_null", []string{frameOf(o("tool_calls", nil))}, false},
		{"finish_reason_truthy_only", []string{
			frameOf(o(), ""), frameOf(o(), int64(0)), frameOf(o(), "length"),
		}, false},
		{"usage_only_frame", []string{
			mustEncode(o("usage", o("total_tokens", int64(42), "prompt_tokens", int64(7)),
				"choices", []any{})),
		}, false},
		{"usage_absent_and_null", []string{
			mustEncode(o("choices", []any{})),
			mustEncode(o("usage", nil, "choices", []any{})),
			mustEncode(o("usage", o("a", int64(1)), "choices", []any{})),
			mustEncode(o("choices", []any{})),
		}, false},
		{"usage_float_and_nested", []string{
			mustEncode(o("usage", o("ratio", 1.5, "big", 1e16,
				"nested", o("b", int64(2), "a", []any{int64(1), true, nil})), "choices", []any{})),
		}, false},
		{"usage_on_content_frame", []string{
			mustEncode(o("usage", o("n", int64(1)), "choices", []any{o("delta", o("content", "x"))})),
		}, false},
		{"choices_absent", []string{mustEncode(o("id", "r1"))}, false},
		{"choices_null", []string{mustEncode(o("choices", nil))}, false},
		{"choices_empty", []string{mustEncode(o("choices", []any{}))}, false},
		{"choices_first_only", []string{
			mustEncode(o("choices", []any{o("delta", o("content", "first")),
				o("delta", o("content", "second"))})),
		}, false},
		{"delta_null", []string{mustEncode(o("choices", []any{o("delta", nil, "finish_reason", "stop")}))}, false},
		{"delta_missing", []string{mustEncode(o("choices", []any{o("finish_reason", "stop")}))}, false},
		{"choices_not_array_string", []string{mustEncode(o("choices", "ab"))}, false},
		{"choices_not_array_object", []string{mustEncode(o("choices", o("0", o())))}, false},
		{"delta_not_object", []string{mustEncode(o("choices", []any{o("delta", "x")}))}, false},
		{"frame_not_object", []string{mustEncode([]any{int64(1), int64(2)})}, false},
		{"done_frame", []string{"[DONE]"}, false},
		{"done_then_more", []string{"[DONE]", frameOf(o("content", "late"))}, false},
		{"error_string", []string{mustEncode(o("error", "upstream exploded"))}, false},
		{"error_object", []string{
			mustEncode(o("error", o("message", "bad key", "code", int64(7)), "choices", []any{})),
		}, false},
		{"error_list", []string{mustEncode(o("error", []any{int64(1), "x"}))}, false},
		{"error_falsy", []string{
			mustEncode(o("error", "", "choices", []any{o("delta", o("content", "ok"))})),
			mustEncode(o("error", int64(0), "choices", []any{})),
			mustEncode(o("error", nil, "choices", []any{})),
		}, false},
		{"big_int_and_float", []string{
			mustEncode(o("usage", o("n", bigInt70()), "choices", []any{})),
		}, false},
		{"final_tool_calls_mixed_keys", []string{
			frameOf(o("tool_calls", []any{o("index", int64(0), "id", "c",
				"function", o("name", "n", "arguments", "{}"))})),
			frameOf(o("tool_calls", []any{o("index", "s", "id", "d",
				"function", o("name", "m", "arguments", "{}"))})),
		}, false},
	}
	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			checkPin(t, "parser/"+testCase.name, feedOut(testCase.payloads, testCase.validate))
		})
	}

	t.Run("validated_tool_calls", func(t *testing.T) {
		bad := NewParser()
		_, err := bad.FeedPayload(frameOf(o("tool_calls", []any{o("index", int64(0), "id", "call_x",
			"function", o("name", "run_shell", "arguments", `{"command":`))})))
		if err != nil {
			t.Fatalf("FeedPayload: %v", err)
		}
		_, badErr := bad.ValidatedToolCalls()
		out := o("bad", validatedRaisedOf(badErr))
		out = append(out, Field{Key: "unknown_name", Value: feedOut([]string{
			frameOf(o("tool_calls", []any{o("index", int64(0), "id", "c",
				"function", o("arguments", "{"))})),
		}, true).mustGetField("validated")})
		out = append(out, Field{Key: "blank_args_ok", Value: feedOut([]string{
			frameOf(o("tool_calls", []any{o("index", int64(0), "id", "c",
				"function", o("name", "n", "arguments", ""))})),
		}, true).mustGetField("validated")})
		out = append(out, Field{Key: "spaces_args_bad", Value: feedOut([]string{
			frameOf(o("tool_calls", []any{o("index", int64(0), "id", "c",
				"function", o("name", "n", "arguments", "  "))})),
		}, true).mustGetField("validated")})
		checkPin(t, "parser/validated_tool_calls", out)
	})

	t.Run("invalid_json", func(t *testing.T) {
		payloads := []string{
			"not-json", "", "{", "[]{}", `{"a": 1,}`, `{'a': 1}`, `{"a": }`, `{"a" 1}`,
			`{"a": 1 "b": 2}`, "tru", "True", "NaN", "Infinity", `{"a": 1e}`,
			`"unterminated`, `{"a": "\x"}`, "{\"a\": \"\x01\"}", `{"a": 01}`, "-",
			"-.", "1.", "1e", "1e+", ".5", "+1", "00", "-01", `{"a": -}`, "[1,]",
			"[,1]", "[1 2]", `{"a"}`, "[", "nul", "nulll", "-Infinity", "+Infinity",
			"infinity", "1e999", `"a`, `["a" "b"]`, "{} {}", "  1  ", "1 2",
			`{"a": "\u12"}`, `{"a": "\ud83d\ude00"}`, "1", `"str"`, "[]",
			`{"a": "\u0000"}`, `{"a": "\\"}`, `{"a": "\u12zz"}`, `{"a": "\u1"}`,
			`{"a": "\uzzzz"}`, `{"a": "\ud800"}`, `{"a": "\ud800\udc00"}`,
		}
		// Sort with the package's own JSON ordering rules: CPython sort_keys sorts
		// by code point, which Go's byte-wise sort matches for UTF-8.
		sorted := make([]string, len(payloads))
		copy(sorted, payloads)
		for i := 1; i < len(sorted); i++ {
			for j := i; j > 0 && sorted[j] < sorted[j-1]; j-- {
				sorted[j], sorted[j-1] = sorted[j-1], sorted[j]
			}
		}
		out := Obj{}
		for _, payload := range sorted {
			out = append(out, Field{Key: payload, Value: feedOut([]string{payload}, false)})
		}
		checkSortedPin(t, "parser/invalid_json", out)
	})
}

// mustGetField returns the field a harness object holds under key.
func (object Obj) mustGetField(key string) any {
	value, present := object.Get(key)
	if !present {
		panic("missing field " + key)
	}
	return value
}

func TestStreamCrossLanguage(t *testing.T) {
	cases := []struct {
		name   string
		script streamScript
	}{
		{"normal", streamScript{text: sseText(
			frameOf(o("role", "assistant", "reasoning_content", "t")),
			frameOf(o("content", "hello")),
			frameOf(o(), "stop"), "[DONE]")}},
		{"no_done_but_finish", streamScript{text: sseText(frameOf(o("content", "x"), "stop"))}},
		{"truncated", streamScript{text: sseText(frameOf(o("content", "x")))}},
		{"done_only", streamScript{text: sseText("[DONE]")}},
		{"empty_body", streamScript{text: ""}},
		{"http_error", streamScript{status: 401, text: `{"error": "bad key"}`}},
		{"http_error_body_truncation", streamScript{status: 502, text: strings.Repeat("é", 1500)}},
		{"http_error_body_2000_ascii", streamScript{status: 503, text: strings.Repeat("x", 2001)}},
		{"payload_stream_true", streamScript{
			text:    sseText("[DONE]"),
			payload: o("model", "m", "messages", []any{}, "temperature", 0.3)}},
		{"payload_stream_replaced", streamScript{
			text:    sseText("[DONE]"),
			payload: o("stream", false, "model", "m")}},
		{"payload_keys_keep_order", streamScript{
			text:    sseText("[DONE]"),
			payload: o("temperature", 0.3, "stream", "x", "model", "m")}},
		{"invalid_frame_midstream", streamScript{text: sseText(frameOf(o("content", "a")), "oops")}},
		{"error_frame_midstream", streamScript{text: sseText(
			frameOf(o("content", "a")), mustEncode(o("error", "boom")))}},
		{"comment_and_blank_lines", streamScript{text: ": keepalive\n\ndata: [DONE]\n\n"}},
	}
	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			checkPin(t, "stream/"+testCase.name, streamOut(testCase.script))
		})
	}
}

func TestFailoverCrossLanguage(t *testing.T) {
	two := []modelroute.ProviderConfig{config("primary", "primary-model"), config("backup", "backup-model")}
	three := []modelroute.ProviderConfig{config("primary", "primary-model"),
		config("secondary", "secondary-model"), config("backup", "backup-model")}
	gatewayError := func(message string, status *int) *Error {
		return NewError(message, status, "")
	}

	cases := []struct {
		name    string
		scripts []failoverScript
	}{
		{"no_candidates", []failoverScript{{}}},
		{"retryable_429_then_ok", []failoverScript{
			{configs: two, failure: gatewayError("rate limited", intPtr(429)), failed: true},
			{configs: two, events: []Obj{o("type", EventDelta, "text", "ok"),
				o("type", EventFinish, "reason", "stop")}},
		}},
		{"non_retryable_401", []failoverScript{
			{configs: two, failure: gatewayError("bad key", intPtr(401)), failed: true},
		}},
		{"status_none_retryable", []failoverScript{
			{configs: two, failure: gatewayError("transport broke", nil), failed: true},
			{configs: two, events: []Obj{o("type", EventProviderDone)}},
		}},
		{"content_then_failure", []failoverScript{
			{configs: two, events: []Obj{o("type", EventDelta, "text", "partial")},
				failure: gatewayError("connection lost", intPtr(503)), failed: true},
		}},
		{"reasoning_counts_as_content", []failoverScript{
			{configs: two, events: []Obj{o("type", EventReasoning, "text", "think")},
				failure: gatewayError("lost", intPtr(500)), failed: true},
		}},
		{"tool_call_start_counts_as_content", []failoverScript{
			{configs: two, events: []Obj{o("type", EventToolCallStart, "index", int64(0),
				"id", "c", "name", "n")},
				failure: gatewayError("lost", intPtr(500)), failed: true},
		}},
		{"tool_call_delta_counts_as_content", []failoverScript{
			{configs: two, events: []Obj{o("type", EventToolCallDelta, "index", int64(0),
				"arguments", "{")},
				failure: gatewayError("lost", intPtr(500)), failed: true},
		}},
		{"usage_and_finish_do_not_count", []failoverScript{
			{configs: two, events: []Obj{o("type", EventRole, "role", "assistant"),
				o("type", EventUsage, "usage", o("n", int64(1))),
				o("type", EventFinish, "reason", "stop")},
				failure: gatewayError("lost", intPtr(503)), failed: true},
			{configs: two, events: []Obj{o("type", EventDelta, "text", "ok")}},
		}},
		{"three_providers_two_failures", []failoverScript{
			{configs: three, failure: gatewayError("busy", intPtr(503)), failed: true},
			{configs: three, failure: gatewayError("busy again", intPtr(502)), failed: true},
			{configs: three, events: []Obj{o("type", EventDelta, "text", "ok")}},
		}},
		{"last_candidate_fails", []failoverScript{
			{configs: two, failure: gatewayError("busy", intPtr(503)), failed: true},
			{configs: two, failure: gatewayError("still busy", intPtr(500)), failed: true},
		}},
		{"provider_error_shape", []failoverScript{
			{configs: []modelroute.ProviderConfig{config("primary", "m1"), config("backup", "backup-model")},
				failure: gatewayError("boom", intPtr(500)), failed: true},
			{configs: []modelroute.ProviderConfig{config("primary", "m1"), config("backup", "backup-model")}},
		}},
	}
	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			checkPin(t, "failover/"+testCase.name, failoverOut(testCase.scripts))
		})
	}

	t.Run("status_retry_matrix", func(t *testing.T) {
		matrix := Obj{}
		for _, status := range []int{408, 409, 425, 429, 500, 502, 503, 504, 400, 418, 501, 505} {
			statusCode := status
			// Python indexes the scripts below by CALL count; the harness keeps
			// that contract by advancing failover.Index.
			out := failoverOut([]failoverScript{
				{configs: two, failure: gatewayError("x", &statusCode), failed: true},
				{configs: two, events: []Obj{o("type", EventDelta, "text", "second")}},
			})
			calls := []any{}
			if value, present := out.Get("calls"); present {
				for _, call := range value.([]any) {
					calls = append(calls, call.(Obj).mustGetField("provider_id"))
				}
			}
			eventTypes := []any{}
			if value, present := out.Get("events"); present {
				for _, event := range value.([]any) {
					eventTypes = append(eventTypes, event.(Obj).mustGetField("type"))
				}
			}
			var raised any
			if value, present := out.Get("raised"); present {
				raised = value.(Obj).mustGetField("kind")
			}
			matrix = append(matrix, Field{Key: itoa(status),
				Value: o("raised", raised, "calls", calls, "event_types", eventTypes)})
		}
		checkPin(t, "failover/status_retry_matrix", matrix)
	})

	t.Run("status_none_retry_matrix", func(t *testing.T) {
		out := failoverOut([]failoverScript{
			{configs: two, failure: gatewayError("x", nil), failed: true},
			{configs: two, events: []Obj{o("type", EventDelta, "text", "second")}},
		})
		checkPin(t, "failover/status_none_retry_matrix", out.mustGetField("events"))
	})
}

// itoa avoids importing strconv in the matrix key construction.
func itoa(value int) string {
	if value == 0 {
		return "0"
	}
	digits := []byte{}
	for value > 0 {
		digits = append([]byte{byte('0' + value%10)}, digits...)
		value /= 10
	}
	return string(digits)
}

func TestEnrichmentCrossLanguage(t *testing.T) {
	usage, err := DecodeJSON(`{"b": 2, "a": 1}`)
	if err != nil {
		t.Fatalf("DecodeJSON: %v", err)
	}
	events := []any{
		Enrich(o("type", EventDelta, "text", "x"), probeBase.ProviderID, probeBase.Model),
		Enrich(o("type", EventUsage, "usage", usage), probeBase.ProviderID, probeBase.Model),
	}
	out := o("events", events, "url", modelroute.StreamChatURL(probeBase.BaseURL))
	checkPin(t, "enrichment/events", out.mustGetField("events"))
	checkPin(t, "enrichment/url", out.mustGetField("url"))
}

func TestFramingCrossLanguage(t *testing.T) {
	frame := func(event Obj) string {
		text, err := EventFrame(event)
		if err != nil {
			t.Fatalf("EventFrame: %v", err)
		}
		return text
	}
	checkPin(t, "framing/delta", frame(o("type", EventDelta, "text", "hello")))
	checkPin(t, "framing/reasoning", frame(o("type", EventReasoning, "text", "think")))
	checkPin(t, "framing/finish", frame(o("type", EventFinish, "reason", "stop")))
	checkPin(t, "framing/usage_nested_order", frame(o("type", EventUsage, "usage",
		o("prompt_tokens", int64(7), "completion_tokens", int64(3), "total_tokens", int64(10)))))
	checkPin(t, "framing/tool_call_start", frame(o("type", EventToolCallStart, "index", int64(0),
		"id", "call_a", "name", "list_dir")))
	checkPin(t, "framing/multibyte", frame(o("type", EventDelta, "text", "中文 café")))
	checkPin(t, "framing/escapes", frame(o("type", EventDelta, "text", "a\nb\tc\"d\\e")))
	checkPin(t, "framing/control_and_separators", frame(o("type", EventDelta,
		"text", "a\u0001b\u2028c\u2029d")))
	checkPin(t, "framing/multiple_events", frame(o("type", EventRole, "role", "assistant"))+
		frame(o("type", EventDelta, "text", "a"))+
		frame(o("type", EventFinish, "reason", "stop"))+
		frame(o("type", EventUpstreamClose, "finish_reason", "stop")))

	errorFrame := func(err *Error) string {
		text, frameErr := ErrorFrame(err, probeBase.ProviderID, probeBase.Model)
		if frameErr != nil {
			t.Fatalf("ErrorFrame: %v", frameErr)
		}
		return text
	}
	checkPin(t, "framing/error_status", errorFrame(NewError("bad key", intPtr(401), "")))
	checkPin(t, "framing/error_status_none", errorFrame(NewError("transport broke", nil, "")))
	checkPin(t, "framing/error_long_body", errorFrame(NewError(strings.Repeat("x", 2100),
		intPtr(500), strings.Repeat("y", 3000))))
}

func TestCrossLanguagePinsCoverage(t *testing.T) {
	if len(checkedPins) == 0 {
		t.Skip("depends on the cross-language tests; run the whole package")
	}
	unchecked := []string{}
	for name := range orderedPins {
		if !checkedPins[name] {
			unchecked = append(unchecked, name)
		}
	}
	for name := range sortedPins {
		if !checkedPins[name] {
			unchecked = append(unchecked, name)
		}
	}
	if len(unchecked) > 0 {
		t.Errorf("%d Python-verified pins were never compared: %v", len(unchecked), unchecked)
	}
}

// ---- documented edge cases beyond the probe pins ---------------------------

func TestRequestPayloadDoesNotMutate(t *testing.T) {
	original := o("model", "m")
	copied := RequestPayload(original)
	if _, present := original.Get("stream"); present {
		t.Error("RequestPayload mutated the caller's payload; Python copies with dict(payload)")
	}
	if value, present := copied.Get("stream"); !present || value != true {
		t.Errorf("stream = %v,%v; Python-verified true", value, present)
	}
	replaced := RequestPayload(o("stream", false, "model", "m"))
	if keys := replaced.Keys(); !reflect.DeepEqual(keys, []string{"stream", "model"}) {
		t.Errorf("keys = %v; Python keeps the existing stream position", keys)
	}
}

func TestEnrichReplacesInPlace(t *testing.T) {
	enriched := Enrich(o("type", EventDelta, "provider_id", "old"), "p", "m")
	want := []string{"type", "provider_id", "model"}
	if keys := enriched.Keys(); !reflect.DeepEqual(keys, want) {
		t.Errorf("keys = %v; Python dict unpacking keeps the replaced key position", keys)
	}
}

func TestRetryableMatrixExhaustive(t *testing.T) {
	retryable := []int{408, 409, 425, 429, 500, 502, 503, 504}
	for status := 100; status < 600; status++ {
		expected := false
		for _, candidate := range retryable {
			if status == candidate {
				expected = true
			}
		}
		statusCode := status
		if got := Retryable(&statusCode); got != expected {
			t.Errorf("Retryable(%d) = %v; Python-verified %v", status, got, expected)
		}
	}
	if !Retryable(nil) {
		t.Error("Retryable(nil) = false; Python treats a missing status as retryable")
	}
	for _, eventType := range []string{EventRole, EventUsage, EventFinish, EventProviderDone,
		EventUpstreamClose, EventProviderError, EventProviderFail, EventError} {
		if EmitsContent(eventType) {
			t.Errorf("EmitsContent(%q) = true; Python-verified false", eventType)
		}
	}
	for _, eventType := range []string{EventDelta, EventReasoning, EventToolCallStart, EventToolCallDelta} {
		if !EmitsContent(eventType) {
			t.Errorf("EmitsContent(%q) = false; Python-verified true", eventType)
		}
	}
}

func TestFailoverLastErrorAndTerminalGate(t *testing.T) {
	failover, err := NewFailover([]modelroute.ProviderConfig{config("only", "m")})
	if err != nil {
		t.Fatalf("NewFailover: %v", err)
	}
	timeout := NewError("boom", intPtr(503), "")
	providerError, failoverEvent, raise := failover.Fail(timeout)
	if failoverEvent != nil || raise == nil {
		t.Errorf("last candidate Fail = %v,%v; Python raises without a failover event", failoverEvent, raise)
	}
	if value, _ := providerError.Get("status_code"); value != int64(503) {
		t.Errorf("provider_error status_code = %v; Python-verified 503", value)
	}
	if failover.LastError != timeout {
		t.Error("LastError not retained (the trailing `raise last_error` is unreachable, kept for observability)")
	}

	stream := NewChatStream()
	events, err := stream.Finish()
	if err == nil || events != nil {
		t.Errorf("Finish without terminal frame = %v,%v; Python raises the truncation error", events, err)
	}
	if _, err := stream.FeedLine(""); err != nil {
		t.Fatalf("FeedLine: %v", err)
	}
	if _, err := stream.ConsumeLines(nil); err == nil {
		t.Error("ConsumeLines(empty) = nil error; Python-verified truncation error")
	}
}

func TestJSONDecoderRoundTrip(t *testing.T) {
	decoded, err := DecodeJSON(`{"NaN": NaN, "inf": Infinity, "neg": -Infinity,
		"big": 1180591620717411303424, "f": 1.5, "e": 1e16, "negzero": -0.0}`)
	if err != nil {
		t.Fatalf("DecodeJSON: %v", err)
	}
	text := encode(t, decoded)
	want := `{"NaN": NaN, "inf": Infinity, "neg": -Infinity, ` +
		`"big": 1180591620717411303424, "f": 1.5, "e": 1e+16, "negzero": -0.0}`
	if text != want {
		t.Errorf("round trip = %q; Python-verified %q", text, want)
	}
	// A lone surrogate escape is accepted (CPython allows it) and re-emitted
	// escaped (documented WTF-8 divergence).
	decoded, err = DecodeJSON(`"\ud800"`)
	if err != nil {
		t.Fatalf("DecodeJSON(lone surrogate): %v", err)
	}
	if text := encode(t, decoded); text != `"\ud800"` {
		t.Errorf("lone surrogate = %q; want escaped \\ud800", text)
	}
}

func TestDecodeJSONByteOffsets(t *testing.T) {
	// Documented divergence: Go reports BYTE offsets, CPython CHARACTER offsets.
	// ASCII frames are identical, which is what the pins cover.
	_, err := DecodeJSON("caf\u00e9 {\"a\": }")
	var syntax *SyntaxError
	if !errors.As(err, &syntax) {
		t.Fatalf("expected *SyntaxError, got %T: %v", err, err)
	}
	if !strings.Contains(err.Error(), "Expecting value") {
		t.Errorf("message = %q; want an Expecting value diagnostic", err.Error())
	}
}
