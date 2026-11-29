package runclients

// ModelClient decisions (services/run/clients.py ModelClient): the two request
// surfaces (M1 /api/v1/chat/stream and the frozen contract model:generate), the
// OpenAI-shape message/tool normalization, the SSE line decoder, the contract
// event normalizer and the failover loop. Nothing here performs I/O.

import (
	"encoding/json"
	"fmt"
	"math"
	"strconv"
	"strings"

	"atlas/internal/modelroute"
	"atlas/internal/runbudget"
	"atlas/internal/runevents"
)

// ModelClient mirrors the pure configuration of clients.ModelClient.
// TimeoutMs is only consumed by StreamDeadline (the timeout math itself is
// internal/runbudget's).
type ModelClient struct {
	BaseURL      string
	CatalogPath  string
	GeneratePath string
	Provider     string
	TimeoutMs    int64
}

// NewModelClient applies the Python defaults: base_url.rstrip("/"),
// catalog_path "/api/v1/models", generate_path "/api/v1/chat/stream",
// provider "model-service", timeout_ms 30000.
func NewModelClient(baseURL string) *ModelClient {
	return &ModelClient{
		BaseURL:      NormalizeBaseURL(baseURL),
		CatalogPath:  ModelCatalogPath,
		GeneratePath: ModelGeneratePath,
		Provider:     DefaultModelProvider,
		TimeoutMs:    DefaultTimeoutMs,
	}
}

// ContractMode mirrors `"model:generate" in self.generate_path` (a plain
// substring test, so any path containing model:generate selects the contract
// surface).
func (c *ModelClient) ContractMode() bool {
	return strings.Contains(c.GeneratePath, "model:generate")
}

// CatalogURL mirrors `f"{self.base_url}{self.catalog_path}"`.
func (c *ModelClient) CatalogURL() string {
	return JoinURL(c.BaseURL, c.CatalogPath)
}

// GenerateURL mirrors `f"{self.base_url}{self.generate_path}"`.
func (c *ModelClient) GenerateURL() string {
	return JoinURL(c.BaseURL, c.GeneratePath)
}

// StreamDeadline mirrors stream_with_failover's
// `deadline_at or effective_deadline(None, self.timeout_ms)`: a truthy caller
// deadline passes through UNVALIDATED; otherwise runbudget computes
// now + timeout_ms. nowTS is the injected wall clock.
func (c *ModelClient) StreamDeadline(deadlineAt string, nowTS float64) (string, error) {
	if deadlineAt != "" {
		return deadlineAt, nil
	}
	return runbudget.ClientEffectiveDeadline("", c.TimeoutMs, nowTS)
}

// Catalog mirrors ModelClient.catalog's response projection:
//
//	{"data": [...]}   → [{"name": item["id"]} for truthy ids of dict items]
//	{"models": [...]} → shallow copy
//	[...]             → shallow copy
//	anything else     → 503 "model catalog returned an unexpected shape"
func (c *ModelClient) Catalog(data any) ([]any, error) {
	if _, ok := asObject(data); ok {
		if list, ok := fieldList(data, "data"); ok {
			out := make([]any, 0, len(list))
			for _, item := range list {
				if _, ok := asObject(item); !ok {
					continue
				}
				id, present := field(item, "id")
				if !present || !pyTruthy(id) {
					continue
				}
				out = append(out, runevents.Obj{{Key: "name", Value: id}})
			}
			return out, nil
		}
		if list, ok := fieldList(data, "models"); ok {
			return append([]any{}, list...), nil
		}
	}
	if list, ok := data.([]any); ok {
		return append([]any{}, list...), nil
	}
	return nil, UpstreamUnavailable("model catalog returned an unexpected shape")
}

// StreamRequest is the input of one stream_generate call. Temperature and
// MaxOutputTokens are pointers because `None` is observable in the body
// (temperature is always present in M1 mode, even as null).
type StreamRequest struct {
	Config          modelroute.ProviderConfig
	RequestID       string
	RunID           string
	Attempt         int64
	Messages        []any
	Tools           []any
	DeadlineAt      string
	Temperature     *float64
	MaxOutputTokens *int64
}

// StreamPayload mirrors ModelClient.stream_generate's body construction.
//
// Contract mode keeps the frozen ModelGatewayGenerateRequest DTO order:
// request_id, run_id, attempt, model{provider,name,secret_ref}, messages, tools,
// stream, reasoning_content_policy, deadline_at, then reasoning_effort /
// temperature / max_output_tokens only when present-and-truthy (the two
// optional numeric fields use `is not None`, so 0 is emitted).
//
// M1 mode normalizes messages/tools to the OpenAI shape and emits
// messages, tools, temperature, then model / reasoning_effort only when truthy.
func (c *ModelClient) StreamPayload(req StreamRequest) (runevents.Obj, error) {
	if c.ContractMode() {
		body := runevents.Obj{
			{Key: "request_id", Value: req.RequestID},
			{Key: "run_id", Value: req.RunID},
			{Key: "attempt", Value: req.Attempt},
			{Key: "model", Value: runevents.Obj{
				{Key: "provider", Value: c.Provider},
				{Key: "name", Value: req.Config.Model},
				{Key: "secret_ref", Value: nil},
			}},
			{Key: "messages", Value: req.Messages},
			{Key: "tools", Value: req.Tools},
			{Key: "stream", Value: true},
			{Key: "reasoning_content_policy", Value: "preserve_internal"},
			{Key: "deadline_at", Value: req.DeadlineAt},
		}
		if req.Config.ReasoningEffort != "" {
			body = append(body, runevents.Field{Key: "reasoning_effort", Value: req.Config.ReasoningEffort})
		}
		if req.Temperature != nil {
			body = append(body, runevents.Field{Key: "temperature", Value: *req.Temperature})
		}
		if req.MaxOutputTokens != nil {
			body = append(body, runevents.Field{Key: "max_output_tokens", Value: *req.MaxOutputTokens})
		}
		return body, nil
	}
	messages, err := OpenAIMessages(req.Messages)
	if err != nil {
		return nil, err
	}
	tools, err := OpenAITools(req.Tools)
	if err != nil {
		return nil, err
	}
	var temperature any
	if req.Temperature != nil {
		temperature = *req.Temperature
	}
	body := runevents.Obj{
		{Key: "messages", Value: messages},
		{Key: "tools", Value: tools},
		{Key: "temperature", Value: temperature},
	}
	if req.Config.Model != "" {
		body = append(body, runevents.Field{Key: "model", Value: req.Config.Model})
	}
	if req.Config.ReasoningEffort != "" {
		body = append(body, runevents.Field{Key: "reasoning_effort", Value: req.Config.ReasoningEffort})
	}
	return body, nil
}

// OpenAIMessages mirrors _openai_messages: contract ModelMessage → the
// OpenAI-compatible shape of the M1 surface. reasoning_content is internal-only
// and never sent (the M1 store does the same); content is coerced to "" when
// falsy; tool_calls get the `call_{index}` id fallback, the arguments_json
// membership precedence and the nested function name/arguments fallbacks.
func OpenAIMessages(messages []any) ([]any, error) {
	out := make([]any, 0, len(messages))
	for _, message := range messages {
		if _, ok := asObject(message); !ok {
			return nil, pythonSubscriptError(message)
		}
		role, present := field(message, "role")
		if !present {
			return nil, &PythonError{Kind: "KeyError", Message: "'role'"}
		}
		content, _ := field(message, "content")
		if !pyTruthy(content) {
			content = ""
		}
		item := runevents.Obj{
			{Key: "role", Value: role},
			{Key: "content", Value: content},
		}
		calls, _ := field(message, "tool_calls")
		if pyTruthy(calls) {
			list, ok := calls.([]any)
			if !ok {
				return nil, pythonAttributeError(calls)
			}
			converted := make([]any, 0, len(list))
			for index, call := range list {
				if _, ok := asObject(call); !ok {
					return nil, pythonAttributeError(call)
				}
				id, _ := field(call, "id")
				if !pyTruthy(id) {
					id = "call_" + strconv.Itoa(index)
				}
				function, hasFunction := field(call, "function")
				if !hasFunction {
					function = runevents.Obj{}
				}
				if _, ok := asObject(function); !ok {
					return nil, pythonAttributeError(function)
				}
				nameOut := any("")
				if callName, _ := field(call, "name"); pyTruthy(callName) {
					nameOut = callName
				} else if functionName, ok := field(function, "name"); ok {
					nameOut = functionName
				}
				var arguments any = "{}"
				if value, present := field(call, "arguments_json"); present {
					arguments = value
				} else if value, ok := field(function, "arguments"); ok {
					arguments = value
				}
				converted = append(converted, runevents.Obj{
					{Key: "id", Value: id},
					{Key: "type", Value: "function"},
					{Key: "function", Value: runevents.Obj{
						{Key: "name", Value: nameOut},
						{Key: "arguments", Value: arguments},
					}},
				})
			}
			item = append(item, runevents.Field{Key: "tool_calls", Value: converted})
		}
		if value, ok := field(message, "tool_call_id"); ok && pyTruthy(value) {
			item = append(item, runevents.Field{Key: "tool_call_id", Value: value})
		}
		if value, ok := field(message, "name"); ok && pyTruthy(value) {
			item = append(item, runevents.Field{Key: "name", Value: value})
		}
		out = append(out, item)
	}
	return out, nil
}

// OpenAITools mirrors _openai_tools: a tool already shaped as
// {"type": "function", "function": ...} is appended AS-IS (the same object, no
// copy); everything else is rebuilt from name/description/input_schema with the
// Python defaults (absent description → "", absent input_schema → {"type":"object"}).
func OpenAITools(tools []any) ([]any, error) {
	out := make([]any, 0, len(tools))
	for _, tool := range tools {
		if _, ok := asObject(tool); !ok {
			return nil, pythonAttributeError(tool)
		}
		typeValue, _ := field(tool, "type")
		_, hasFunction := field(tool, "function")
		if typeValue == "function" && hasFunction {
			out = append(out, tool)
			continue
		}
		name, present := field(tool, "name")
		if !present {
			return nil, &PythonError{Kind: "KeyError", Message: "'name'"}
		}
		var description any = ""
		if value, ok := field(tool, "description"); ok {
			description = value
		}
		var parameters any = runevents.Obj{{Key: "type", Value: "object"}}
		if value, ok := field(tool, "input_schema"); ok {
			parameters = value
		}
		out = append(out, runevents.Obj{
			{Key: "type", Value: "function"},
			{Key: "function", Value: runevents.Obj{
				{Key: "name", Value: name},
				{Key: "description", Value: description},
				{Key: "parameters", Value: parameters},
			}},
		})
	}
	return out, nil
}

// pythonSubscriptError mirrors message["role"] on a non-mapping value.
func pythonSubscriptError(value any) *PythonError {
	switch value.(type) {
	case string:
		return &PythonError{Kind: "TypeError", Message: "string indices must be integers, not 'str'"}
	case []any:
		return &PythonError{Kind: "TypeError", Message: "list indices must be integers or slices, not str"}
	default:
		return &PythonError{
			Kind:    "TypeError",
			Message: fmt.Sprintf("'%s' object is not subscriptable", pyTypeName(value)),
		}
	}
}

// StreamError mirrors clients.ModelStreamError: the run client's stream
// failure. StatusCode is `any` because Python stores whatever the SSE error
// event carried (an int, a string, or None) and the failover test compares it
// against the retryable set.
type StreamError struct {
	Message    string
	StatusCode any
}

func (e *StreamError) Error() string { return e.Message }

// StreamStatusError mirrors the non-200 branch:
// `ModelStreamError(f"model service returned HTTP {status}", status_code=status)`.
// The body is read and discarded, so it never influences the message.
func StreamStatusError(statusCode int) *StreamError {
	return &StreamError{
		Message:    "model service returned HTTP " + strconv.Itoa(statusCode),
		StatusCode: int64(statusCode),
	}
}

// StreamTimedOut mirrors the httpx.TimeoutException branch: 504.
func StreamTimedOut() *StreamError {
	return &StreamError{Message: "model service stream timed out", StatusCode: int64(504)}
}

// StreamTransportFailure mirrors the httpx.HTTPError branch: no status.
func StreamTransportFailure() *StreamError {
	return &StreamError{Message: "model service transport failure"}
}

// StreamMalformedSSE mirrors the json.JSONDecodeError branch.
func StreamMalformedSSE() *StreamError {
	return &StreamError{Message: "model service sent malformed SSE data"}
}

// StreamEventError mirrors the M1 `type == "error"` branch:
// `str(event.get("message") or "model service error")` with the raw status_code.
func StreamEventError(message, statusCode any, hasStatus bool) *StreamError {
	text := "model service error"
	if pyTruthy(message) {
		text = pyStr(message)
	}
	failure := &StreamError{Message: text}
	if hasStatus {
		failure.StatusCode = statusCode
	}
	return failure
}

// RetryableStream mirrors the failover retryability test:
// `status_code in {408,409,425,429,500,502,503,504} or status_code is None`.
func RetryableStream(statusCode any) bool {
	if statusCode == nil {
		return true
	}
	number, ok := numericStatus(statusCode)
	if !ok {
		return false
	}
	switch number {
	case 408, 409, 425, 429, 500, 502, 503, 504:
		return true
	}
	return false
}

// numericStatus mirrors Python set membership for an int-valued status; a
// float with an integral value matches too (500.0 == 500), a fractional one or
// a non-number never does.
func numericStatus(statusCode any) (int64, bool) {
	switch value := statusCode.(type) {
	case int:
		return int64(value), true
	case int64:
		return value, true
	case float64:
		if math.IsNaN(value) || math.IsInf(value, 0) || value != math.Trunc(value) {
			return 0, false
		}
		return int64(value), true
	case json.Number:
		number, err := value.Int64()
		if err != nil {
			return 0, false
		}
		return number, true
	default:
		return 0, false
	}
}

// emitsContent mirrors the "answer has started" test: delta, reasoning,
// tool_call_start and tool_call_delta count; role/usage/finish/provider_done do
// not.
func emitsContent(eventType string) bool {
	switch eventType {
	case "delta", "reasoning", "tool_call_start", "tool_call_delta":
		return true
	}
	return false
}

// StreamFailover mirrors clients.ModelClient.stream_with_failover's pure
// decisions. The caller drives one candidate at a time: forward each produced
// event to Observe, and on a *StreamError call Fail, which reports the
// provider_error event plus either the provider_failover event (continue with
// the next candidate) or the error to re-raise.
//
// A mid-answer switch is never performed silently: once any content event was
// observed, Fail refuses to fail over even for a retryable status.
type StreamFailover struct {
	Candidates     []modelroute.ProviderConfig
	Index          int
	EmittedContent bool
	LastError      *StreamError
}

// NewStreamFailover mirrors the candidates validation:
// ValueError("at least one model provider config is required") before any event.
func NewStreamFailover(candidates []modelroute.ProviderConfig) (*StreamFailover, error) {
	if len(candidates) == 0 {
		return nil, &PythonError{
			Kind:    "ValueError",
			Message: "at least one model provider config is required",
		}
	}
	ordered := make([]modelroute.ProviderConfig, len(candidates))
	copy(ordered, candidates)
	return &StreamFailover{Candidates: ordered}, nil
}

// Current returns the candidate being streamed.
func (f *StreamFailover) Current() modelroute.ProviderConfig { return f.Candidates[f.Index] }

// Observe records whether the consumed events started the answer.
func (f *StreamFailover) Observe(events []runevents.Obj) {
	for _, event := range events {
		typeValue, ok := field(event, "type")
		if !ok {
			continue
		}
		if text, ok := typeValue.(string); ok && emitsContent(text) {
			f.EmittedContent = true
		}
	}
}

// ProviderErrorEvent mirrors the provider_error payload, always emitted before
// the failover decision, with the exception's str() as the message.
func (f *StreamFailover) ProviderErrorEvent(failure *StreamError) runevents.Obj {
	current := f.Current()
	var statusCode any
	message := ""
	if failure != nil {
		statusCode = failure.StatusCode
		message = failure.Message
	}
	return runevents.Obj{
		{Key: "type", Value: "provider_error"},
		{Key: "provider_id", Value: current.ProviderID},
		{Key: "model", Value: current.Model},
		{Key: "status_code", Value: statusCode},
		{Key: "message", Value: message},
	}
}

// Fail mirrors the except branch: it returns the provider_error event; when
// failing over it also advances Index and returns the provider_failover event,
// otherwise raise is the ORIGINAL error the caller must propagate after
// emitting provider_error.
func (f *StreamFailover) Fail(failure *StreamError) (providerError runevents.Obj, failover *runevents.Obj, raise error) {
	f.LastError = failure
	providerError = f.ProviderErrorEvent(failure)
	var statusCode any
	if failure != nil {
		statusCode = failure.StatusCode
	}
	if f.EmittedContent || !RetryableStream(statusCode) || f.Index == len(f.Candidates)-1 {
		return providerError, nil, failure
	}
	event := runevents.Obj{
		{Key: "type", Value: "provider_failover"},
		{Key: "from_provider_id", Value: f.Current().ProviderID},
		{Key: "to_provider_id", Value: f.Candidates[f.Index+1].ProviderID},
	}
	f.Index++
	return providerError, &event, nil
}

// StreamDecoder mirrors the inline SSE loop of ModelClient.stream_generate. The
// caller feeds it the lines aiter_lines delivers (line terminators optional;
// they are rstripped like the owner) and re-plays the returned events in order.
//
// The state machine is the owner's, including its quirks: only an EMPTY line
// flushes; a whitespace-only line ("  ") does not; an empty data line resets
// the pending `event:` kind; the final unterminated frame is dropped.
type StreamDecoder struct {
	contractMode bool
	kind         string
	hasKind      bool
	data         []string
}

// NewStreamDecoder mirrors `self.contract_mode` selecting the normalizer.
func (c *ModelClient) NewStreamDecoder() *StreamDecoder {
	return &StreamDecoder{contractMode: c.ContractMode()}
}

// FeedLine consumes one SSE line and returns the events it produced, in order.
// On an error the events produced so far are returned with it; the caller must
// yield them and then propagate the error (Python generator semantics).
func (d *StreamDecoder) FeedLine(line string) ([]runevents.Obj, error) {
	line = strings.TrimRight(line, "\r\n")
	if line != "" {
		if strings.HasPrefix(line, "event:") {
			d.kind = pyStrip(line[len("event:"):])
			d.hasKind = true
		} else if strings.HasPrefix(line, "data:") {
			d.data = append(d.data, pyLStrip(line[len("data:"):]))
		}
		return nil, nil
	}
	if len(d.data) == 0 {
		d.kind = ""
		d.hasKind = false
		return nil, nil
	}
	payload := strings.Join(d.data, "\n")
	eventKind, hasKind := d.kind, d.hasKind
	d.kind = ""
	d.hasKind = false
	d.data = nil
	event, err := decodeEventObject(payload)
	if err != nil {
		return nil, err
	}
	if d.contractMode {
		return NormalizeContractEvent(event)
	}
	typeValue, hasType := field(event, "type")
	if (hasKind && eventKind == "error") || (hasType && typeValue == "error") {
		// `str(event.get("message") or "model service error")`: absent and None
		// both fall back, so the key's presence is not observable.
		message, _ := field(event, "message")
		statusCode, hasStatus := field(event, "status_code")
		return nil, StreamEventError(message, statusCode, hasStatus)
	}
	return []runevents.Obj{event}, nil
}

// Close mirrors the end of the Python loop: pending data that was never
// terminated by a blank line is DROPPED (the generator simply ends). It exists
// so callers do not invent a flush the owner does not perform.
func (d *StreamDecoder) Close() []runevents.Obj { return nil }

// decodeEventObject mirrors json.loads on the joined data lines. A payload that
// is valid JSON but not an object raises the owner's AttributeError (the caller
// does not catch it); an invalid payload raises the malformed-SSE error.
func decodeEventObject(payload string) (runevents.Obj, error) {
	object, err := runevents.DecodeObj([]byte(payload))
	if err == nil {
		return object, nil
	}
	var value any
	if json.Unmarshal([]byte(payload), &value) == nil {
		return nil, &PythonError{
			Kind:    "AttributeError",
			Message: fmt.Sprintf("'%s' object has no attribute 'get'", jsonValueTypeName(payload, value)),
		}
	}
	return nil, StreamMalformedSSE()
}

// jsonValueTypeName recovers the Python type name of a JSON value that decoded
// but is not an object (integral numbers stay int, like json.loads).
func jsonValueTypeName(payload string, value any) string {
	switch value.(type) {
	case nil:
		return "NoneType"
	case bool:
		return "bool"
	case string:
		return "str"
	case []any:
		return "list"
	case map[string]any:
		return "dict"
	case float64:
		if strings.ContainsAny(strings.TrimSpace(payload), ".eE") {
			return "float"
		}
		return "int"
	default:
		return "object"
	}
}

// NormalizeContractEvent mirrors ModelClient._normalize_contract_event:
// model.* normalized deltas → the internal orchestrator event dicts. A
// model.failed frame raises *StreamError; model.started and unknown additive
// types carry no orchestrator content.
func NormalizeContractEvent(event runevents.Obj) ([]runevents.Obj, error) {
	typeValue, _ := field(event, "type")
	kind, _ := typeValue.(string)
	switch kind {
	case "model.output.delta":
		out := []runevents.Obj{}
		if value, ok := field(event, "content_delta"); ok && pyTruthy(value) {
			out = append(out, runevents.Obj{{Key: "type", Value: "delta"}, {Key: "text", Value: value}})
		}
		if value, ok := field(event, "reasoning_content_delta"); ok && pyTruthy(value) {
			out = append(out, runevents.Obj{{Key: "type", Value: "reasoning"}, {Key: "text", Value: value}})
		}
		return out, nil
	case "model.tool_call.delta":
		indexValue, present := field(event, "index")
		if !present {
			indexValue = int64(0)
		}
		index, err := pyInt(indexValue)
		if err != nil {
			return nil, err
		}
		out := []runevents.Obj{}
		id, hasID := field(event, "id")
		name, hasName := field(event, "name")
		if (hasID && id != nil) || (hasName && name != nil) {
			nameOut := any("")
			if hasName {
				nameOut = name
			}
			var idOut any
			if hasID {
				idOut = id
			}
			out = append(out, runevents.Obj{
				{Key: "type", Value: "tool_call_start"},
				{Key: "index", Value: index},
				{Key: "id", Value: idOut},
				{Key: "name", Value: nameOut},
			})
		}
		if value, ok := field(event, "arguments_delta"); ok && pyTruthy(value) {
			out = append(out, runevents.Obj{
				{Key: "type", Value: "tool_call_delta"},
				{Key: "index", Value: index},
				{Key: "arguments", Value: value},
			})
		}
		return out, nil
	case "model.usage":
		usage := any(runevents.Obj{})
		if value, ok := field(event, "usage"); ok && pyTruthy(value) {
			usage = value
		}
		return []runevents.Obj{{{Key: "type", Value: "usage"}, {Key: "usage", Value: usage}}}, nil
	case "model.completed":
		reason := any("stop")
		if value, ok := field(event, "finish_reason"); ok && pyTruthy(value) {
			reason = value
		}
		return []runevents.Obj{{{Key: "type", Value: "finish"}, {Key: "reason", Value: reason}}}, nil
	case "model.failed":
		raw, ok := field(event, "error")
		errorValue := any(runevents.Obj{})
		if ok && pyTruthy(raw) {
			errorValue = raw
		}
		if _, isObject := asObject(errorValue); !isObject {
			return nil, pythonAttributeError(errorValue)
		}
		message := "model failed"
		if value, ok := field(errorValue, "message"); ok && pyTruthy(value) {
			message = pyStr(value)
		}
		statusCode, hasStatus := field(errorValue, "status_code")
		failure := &StreamError{Message: message}
		if hasStatus {
			failure.StatusCode = statusCode
		}
		return nil, failure
	}
	return []runevents.Obj{}, nil
}
