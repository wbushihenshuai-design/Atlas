// Package modelroute is the Go port of the pure model-selection logic in
// services/model/service.py (the /api/v1/chat/stream endpoint's per-request
// model/reasoning_effort override of the configured provider, messages/tools
// `or []` extraction and float(temperature) coercion) and
// services/model/gateway.py (ModelGateway.stream_chat payload construction:
// model/messages/tools/temperature plus reasoning_effort only when truthy,
// the rstrip('/') endpoint URL and the Bearer Authorization header).
//
// I/O stays with the caller: HTTP streaming, SSE framing, provider discovery
// and failover are not ported. The override decision (EffectiveProvider) and
// input extraction (ParseStreamBody) compose exactly like the endpoint:
//
//	effective := EffectiveProvider(config, body)
//	req, err  := ParseStreamBody(body)
//	payload   := StreamChatPayload(effective, req.Messages, req.Tools, req.Temperature)
//	url       := StreamChatURL(effective.BaseURL)
//	headers   := StreamChatHeaders(effective.APIKey)
//
// ProviderConfig.ReasoningEffort "" mirrors BOTH Python None and "" (both are
// falsy, so stream_chat omits the key); the override only ever installs
// non-empty stripped strings, so the distinction is unobservable.
//
// No structured contract error codes arise here: Python's float() failures are
// bare ValueError/TypeError (uncaught → HTTP 500), mirrored as plain Go errors
// with the verified Python message text (ValueError:/TypeError: prefixes).
//
// Known divergences (documented, not silently "fixed"):
//   - Payload key order: Go maps are unordered; Python dicts keep insertion
//     order (model, messages, tools, temperature, [reasoning_effort]).
//     Equivalence is semantic (JSON objects), pinned by value.
//   - messages/tools are NOT type-checked (Python `or []` only tests
//     truthiness): a truthy non-list body value flows into the payload
//     unchanged (pinned). Go keeps them as `any` for the same reason.
//   - float() on bytes (Python accepts b"1.5") has no JSON analogue.
//   - float("-nan") yields NaN; the sign bit of NaN is platform-dependent in
//     Python and not observable through ==; Go returns a positive NaN.
//   - provider_from_env, list_models, stream_with_failover and the additive
//     per-event provider_id/model enrichment are I/O-adjacent and out of scope.
//   - float() of non-JSON Go types errors with the Go type name in the
//     TypeError text (Python would name its own type); JSON-derived inputs
//     (nil/bool/number/string/list/dict) are pinned exactly.
package modelroute

import (
	"fmt"
	"math"
	"strconv"
	"strings"
	"unicode"
)

// DefaultTemperature mirrors the endpoint/gateway default temperature=0.3.
const DefaultTemperature = 0.3

// ProviderConfig mirrors gateway.py ProviderConfig (frozen dataclass).
// ReasoningEffort "" ≙ Python None or "" (both falsy → payload key omitted).
type ProviderConfig struct {
	ProviderID      string
	BaseURL         string
	Model           string
	APIKey          string
	ReasoningEffort string
	TimeoutSec      float64
}

// EffectiveProvider mirrors the stream endpoint's per-run override (additive,
// P02): a requested model/reasoning_effort overrides the configured provider
// ONLY when it is a string with non-whitespace content; the installed value is
// str.strip()ed. Non-string, absent, empty or whitespace-only requests keep
// the configured value. Like dataclasses.replace, other fields are untouched
// and the input config is not mutated (Go value copy).
func EffectiveProvider(config ProviderConfig, body map[string]any) ProviderConfig {
	if s, ok := body["model"].(string); ok {
		if t := pythonStrip(s); t != "" {
			config.Model = t
		}
	}
	if s, ok := body["reasoning_effort"].(string); ok {
		if t := pythonStrip(s); t != "" {
			config.ReasoningEffort = t
		}
	}
	return config
}

// StreamRequest is the endpoint's extracted model input. Messages/Tools stay
// `any` because Python does not type-check them (`or []` truthiness only).
type StreamRequest struct {
	Messages    any
	Tools       any
	Temperature float64
}

// ParseStreamBody mirrors the endpoint's input extraction:
// messages = body.get("messages") or [], tools = body.get("tools") or [],
// temperature = float(body.get("temperature", 0.3)). A falsy messages/tools
// value (None, "", 0, false, [], {}) becomes a fresh empty list; a truthy
// value passes through unchanged. float() failures return the Python
// ValueError/TypeError text.
func ParseStreamBody(body map[string]any) (StreamRequest, error) {
	req := StreamRequest{
		Messages:    orEmptyList(body["messages"]),
		Tools:       orEmptyList(body["tools"]),
		Temperature: DefaultTemperature,
	}
	raw, ok := body["temperature"]
	if !ok {
		raw = DefaultTemperature
	}
	t, err := pythonFloat(raw)
	if err != nil {
		return StreamRequest{}, err
	}
	req.Temperature = t
	return req, nil
}

// StreamChatPayload mirrors ModelGateway.stream_chat's payload dict:
// model/messages/tools/temperature always; reasoning_effort only when truthy.
// messages/tools are stored by reference (Python stores the same objects).
func StreamChatPayload(config ProviderConfig, messages, tools any, temperature float64) map[string]any {
	payload := map[string]any{
		"model":       config.Model,
		"messages":    messages,
		"tools":       tools,
		"temperature": temperature,
	}
	if config.ReasoningEffort != "" {
		payload["reasoning_effort"] = config.ReasoningEffort
	}
	return payload
}

// StreamChatURL mirrors f"{config.base_url.rstrip('/')}/chat/completions".
func StreamChatURL(baseURL string) string {
	return strings.TrimRight(baseURL, "/") + "/chat/completions"
}

// StreamChatHeaders mirrors the Bearer header construction: present only when
// api_key is truthy (non-empty); otherwise an empty header map.
func StreamChatHeaders(apiKey string) map[string]string {
	if apiKey == "" {
		return map[string]string{}
	}
	return map[string]string{"Authorization": "Bearer " + apiKey}
}

// ---- helpers ----

func orEmptyList(v any) any {
	if pyTruthy(v) {
		return v
	}
	return []any{}
}

// pyTruthy mirrors Python bool() for JSON-derived values (NaN is truthy).
func pyTruthy(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case bool:
		return x
	case string:
		return x != ""
	case float64:
		return x != 0
	case int:
		return x != 0
	case int64:
		return x != 0
	case []any:
		return len(x) > 0
	case map[string]any:
		return len(x) > 0
	default:
		return true
	}
}

// pythonStrip mirrors str.strip(): Unicode whitespace PLUS U+001C..U+001F
// (Python isspace includes the separator controls; unicode.IsSpace does not).
func pythonStrip(s string) string {
	return strings.TrimFunc(s, func(r rune) bool {
		return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f)
	})
}

// pythonFloat mirrors float() for JSON-derived values: numbers pass through,
// bool → 1/0, strings parse with the CPython grammar (whitespace strip,
// Unicode decimal digits, underscores between digits, inf/infinity/nan,
// overflow → ±Inf, underflow → 0); None/list/dict raise TypeError.
func pythonFloat(v any) (float64, error) {
	switch x := v.(type) {
	case float64:
		return x, nil
	case int:
		return float64(x), nil
	case int64:
		return float64(x), nil
	case bool:
		if x {
			return 1, nil
		}
		return 0, nil
	case string:
		return parsePythonFloatString(x)
	case nil:
		return 0, floatTypeError("NoneType")
	case []any:
		return 0, floatTypeError("list")
	case map[string]any:
		return 0, floatTypeError("dict")
	default:
		return 0, fmt.Errorf("TypeError: float() argument must be a string or a real number, not '%T'", v)
	}
}

func floatTypeError(name string) error {
	return fmt.Errorf("TypeError: float() argument must be a string or a real number, not '%s'", name)
}

func floatValueError(original string) error {
	return fmt.Errorf("ValueError: could not convert string to float: %s", pyStrRepr(original))
}

// parsePythonFloatString mirrors CPython float(str): strip Unicode whitespace,
// transform Unicode decimal digits (Nd) to ASCII, then accept the float
// grammar with underscores strictly between digits. Hex floats are rejected
// (Python float("0x10") raises). Overflow yields ±Inf and underflow 0 without
// error, exactly like Python.
func parsePythonFloatString(s string) (float64, error) {
	t := strings.Map(asciiDecimalDigit, pythonStrip(s))
	if t == "" {
		return 0, floatValueError(s)
	}
	switch strings.ToLower(t) {
	case "inf", "+inf", "infinity", "+infinity":
		return math.Inf(1), nil
	case "-inf", "-infinity":
		return math.Inf(-1), nil
	case "nan", "+nan", "-nan":
		return math.NaN(), nil
	}
	if !validFloatGrammar(t) {
		return 0, floatValueError(s)
	}
	v, err := strconv.ParseFloat(strings.ReplaceAll(t, "_", ""), 64)
	if err != nil {
		if ne, ok := err.(*strconv.NumError); ok && ne.Err == strconv.ErrRange {
			return v, nil // Python: 1e999 → inf, 1e-999 → 0.0 (no exception)
		}
		return 0, floatValueError(s)
	}
	return v, nil
}

// asciiDecimalDigit converts Unicode Nd runes to their ASCII digit (CPython
// _PyUnicode_TransformDecimalAndSpaceToASCII). Nd blocks are contiguous runs
// of exactly ten runes, so the block zero is found by scanning back.
func asciiDecimalDigit(r rune) rune {
	if r < 0x80 || !unicode.IsDigit(r) {
		return r
	}
	zero := r
	for i := 0; i < 9; i++ {
		if !unicode.IsDigit(zero - 1) {
			break
		}
		zero--
	}
	return '0' + (r - zero)
}

// validFloatGrammar checks sign? (digits ('.' digits?)? | '.' digits) exponent?
// where digits allows '_' only between two digits, and exponent is
// [eE] sign? digits (at least one).
func validFloatGrammar(s string) bool {
	i, n := 0, len(s)
	if i < n && (s[i] == '+' || s[i] == '-') {
		i++
	}
	digits := func() int {
		count := 0
		if i >= n || s[i] < '0' || s[i] > '9' {
			return 0
		}
		for i < n {
			c := s[i]
			if c >= '0' && c <= '9' {
				count++
				i++
				continue
			}
			if c == '_' && i+1 < n && s[i+1] >= '0' && s[i+1] <= '9' {
				i++
				continue
			}
			break
		}
		return count
	}
	intCount := digits()
	fracCount := 0
	if i < n && s[i] == '.' {
		i++
		fracCount = digits()
	}
	if intCount+fracCount == 0 {
		return false
	}
	if i < n && (s[i] == 'e' || s[i] == 'E') {
		i++
		if i < n && (s[i] == '+' || s[i] == '-') {
			i++
		}
		if digits() == 0 {
			return false
		}
	}
	return i == n
}

// pyStrRepr mirrors CPython unicode_repr (used for ValueError message text):
// single quotes unless the string contains ' and no " (then double quotes);
// \n/\r/\t short escapes, other non-printables as \xNN / \uNNNN / \UNNNNNNNN.
func pyStrRepr(s string) string {
	quote := byte('\'')
	if strings.ContainsRune(s, '\'') && !strings.ContainsRune(s, '"') {
		quote = '"'
	}
	var b strings.Builder
	b.WriteByte(quote)
	for _, r := range s {
		switch {
		case r == rune(quote) || r == '\\':
			b.WriteByte('\\')
			b.WriteRune(r)
		case r == '\n':
			b.WriteString(`\n`)
		case r == '\r':
			b.WriteString(`\r`)
		case r == '\t':
			b.WriteString(`\t`)
		case !unicode.IsPrint(r):
			// CPython escapes every non-printable below 0x100 as \xNN
			// (includes 0x7f..0x9f and U+00AD), then \uNNNN / \UNNNNNNNN.
			if r < 0x100 {
				fmt.Fprintf(&b, `\x%02x`, r)
			} else if r < 0x10000 {
				fmt.Fprintf(&b, `\u%04x`, r)
			} else {
				fmt.Fprintf(&b, `\U%08x`, r)
			}
		default:
			b.WriteRune(r)
		}
	}
	b.WriteByte(quote)
	return b.String()
}
