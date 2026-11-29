// Package modelstream is the Go port of the model gateway's SSE framing and
// failover DECISION logic: services/model/openai_stream.py (SSEDecoder line
// parsing, OpenAIStreamParser frame→event normalization with reasoning/content
// channel separation and tool_call argument accumulation, the transport status
// and terminal-frame gates, and the per-event provider_id/model enrichment of
// gateway.stream_chat), services/model/gateway.py stream_with_failover (the
// retryable-status matrix, the "never fail over after content" rule and the
// provider_error/provider_failover event shapes) and services/model/service.py
// _event (the exact SSE bytes of the /api/v1/chat/stream endpoint).
//
// COMPLEMENTARY to internal/modelroute, which owns provider selection and
// payload construction — NOT duplicated here:
//   - EffectiveProvider (the per-request model/reasoning_effort override),
//     ParseStreamBody (messages/tools `or []`, float(temperature)) and the
//     reasoning_effort PAYLOAD rule (only when truthy) stay in modelroute;
//   - StreamChatPayload/StreamChatURL/StreamChatHeaders stay in modelroute.
//
// This package starts where modelroute stops: the request is already built and
// the provider is already chosen, so the remaining pure work is the SSE
// transport state machine and the failover decisions. reasoning_effort surfaces
// here only as the separate `reasoning_content` DELTA channel (one frame may
// carry role + reasoning + content + tool_calls; they are emitted in that
// order, and reasoning text never mixes into `delta`).
//
// I/O stays with the caller: httpx streaming/idle timeouts, aiter_lines
// splitting, the real HTTP POST, and the async generator plumbing are not
// ported. The caller supplies decoded SSE LINES (SSEDecoder mirrors exactly what
// aiter_lines delivers) and replays the returned events; ProviderConfig values
// come from internal/modelroute so there is a single frozen provider struct.
//
// Tool calls: arguments are accumulated per `index` with Python dict key
// semantics (1 and 1.0 and True are the same key; "2" is a distinct key; a
// non-integral float is its own key), `started` flips only once per buffer and
// only when an id or name is truthy, and every non-nil `arguments` value is
// appended as str(value) (so a JSON number/object argument becomes its Python
// text). final/validated tool calls sort by index (mixed str/int keys raise the
// CPython TypeError) and validate the accumulated arguments with json.loads
// (`""` falls back to "{}").
//
// Partial-batch contract: like Python's generator, FeedPayload/FeedLine return
// the events produced BEFORE an error together with that error; the caller must
// yield them in order and then propagate the error.
//
// Known divergences (documented, not silently "fixed"):
//   - CPython JSONDecodeError positions are character offsets; Go reports byte
//     offsets (identical for ASCII frames, which is what providers send).
//   - Lone-surrogate escapes are stored as WTF-8 and re-emitted as \uXXXX;
//     CPython keeps a str that cannot be UTF-8 encoded (see pyjson.go).
//   - Integers beyond int64 are *big.Int (exact, like Python); tool_call
//     indices that large are rejected instead of being used as dict keys.
//   - Python's dict key identity shortcut means two DIFFERENT NaN index values
//     never share a buffer; Go compares NaN != NaN too, so the same holds.
//   - `sorted(self.tools)` with more than two mutually incomparable keys reports
//     the first failing comparison of CPython's binary insertion sort; Go
//     mirrors insertion order but the exact TypeError operand naming for >2
//     mixed keys is not pinned (both raise).
//   - stream_with_failover's trailing `assert last_error is not None;
//     raise last_error` is unreachable in Python (every path returns or raises
//     inside the loop); Failover keeps LastError for observability only.
package modelstream

import (
	"fmt"
	"math/big"
	"strings"
	"unicode"
	"unicode/utf8"

	"atlas/internal/modelroute"
)

// Normalized gateway event types (the frozen provider event vocabulary).
const (
	EventRole          = "role"
	EventReasoning     = "reasoning"
	EventDelta         = "delta"
	EventToolCallStart = "tool_call_start"
	EventToolCallDelta = "tool_call_delta"
	EventFinish        = "finish"
	EventUsage         = "usage"
	EventProviderDone  = "provider_done"
	EventUpstreamClose = "upstream_closed"
	EventProviderError = "provider_error"
	EventProviderFail  = "provider_failover"
	EventError         = "error"
)

// maxErrorBody mirrors ModelGatewayError's `self.body = body[:2000]` (Python
// str slicing counts code points).
const maxErrorBody = 2000

// Error mirrors openai_stream.ModelGatewayError (a RuntimeError subclass with
// status_code: Optional[int] and a truncated body). It is NOT a structured
// contract error: the model gateway has no error codes; status codes are the
// upstream HTTP status or nil for transport/gate/syntax failures.
type Error struct {
	Message    string
	StatusCode *int
	Body       string
}

// Error returns str(exc), which the owner embeds in SSE and failover payloads.
func (e *Error) Error() string { return e.Message }

// NewError mirrors ModelGatewayError(message, status_code=..., body=...).
// The body is truncated to 2000 code points.
func NewError(message string, statusCode *int, body string) *Error {
	return &Error{Message: message, StatusCode: statusCode, Body: truncateRunes(body, maxErrorBody)}
}

// PythonError mirrors a BARE CPython exception raised by the owner (failed
// json.loads, a non-dict provider value, incomparable tool-call indices, ...).
// The owner lets these propagate: the endpoint does not catch them, so they
// surface as HTTP 500. Kind is the exception class, Message the str(exc) text.
type PythonError struct {
	Kind    string
	Message string
}

// Error renders "<Kind>: <Message>" for diagnostics.
func (e *PythonError) Error() string { return e.Kind + ": " + e.Message }

func attributeError(value any, attribute string) *PythonError {
	return &PythonError{Kind: "AttributeError",
		Message: fmt.Sprintf("'%s' object has no attribute '%s'", pyTypeName(value), attribute)}
}

func truncateRunes(text string, limit int) string {
	if utf8.RuneCountInString(text) <= limit {
		return text
	}
	count := 0
	for index := range text {
		if count == limit {
			return text[:index]
		}
		count++
	}
	return text
}

// pyTypeName mirrors type(value).__name__ for decoded JSON values.
func pyTypeName(value any) string {
	switch value.(type) {
	case nil:
		return "NoneType"
	case bool:
		return "bool"
	case int64, int, *big.Int:
		return "int"
	case float64:
		return "float"
	case string:
		return "str"
	case []any:
		return "list"
	case Obj:
		return "dict"
	}
	return fmt.Sprintf("%T", value)
}

// truthy mirrors Python bool() for decoded JSON values (NaN is truthy, -0.0 and
// empty containers are not).
func truthy(value any) bool {
	switch v := value.(type) {
	case nil:
		return false
	case bool:
		return v
	case string:
		return v != ""
	case int64:
		return v != 0
	case int:
		return v != 0
	case *big.Int:
		return v.Sign() != 0
	case float64:
		return v != 0
	case []any:
		return len(v) > 0
	case Obj:
		return len(v) > 0
	}
	return true
}

// pyStrip mirrors str.strip()/str.lstrip(): Unicode whitespace PLUS
// U+001C..U+001F (Python's str.isspace includes those separator controls).
func pyStrip(text string) string {
	return strings.TrimFunc(text, func(r rune) bool {
		return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f)
	})
}

func pyRStripCRLF(text string) string { return strings.TrimRight(text, "\r\n") }

// pyGet mirrors `value.get(key)` for decoded frames: a dict returns (value,
// present), anything else raises the CPython AttributeError.
func pyGet(value any, key string) (any, bool, error) {
	object, ok := value.(Obj)
	if !ok {
		return nil, false, attributeError(value, "get")
	}
	item, present := object.Get(key)
	return item, present, nil
}

// pyGetOrEmpty mirrors `value.get(key) or {}`.
func pyGetObjectOrEmpty(value any, key string) (Obj, error) {
	item, present, err := pyGet(value, key)
	if err != nil {
		return nil, err
	}
	if !present || !truthy(item) {
		return Obj{}, nil
	}
	object, ok := item.(Obj)
	if !ok {
		return nil, attributeError(item, "get")
	}
	return object, nil
}

// pyIterate mirrors `for item in value`: lists and strings (by code point) and
// dict keys are iterable; numbers are not.
func pyIterate(value any) ([]any, error) {
	switch v := value.(type) {
	case []any:
		return v, nil
	case string:
		out := make([]any, 0, utf8.RuneCountInString(v))
		for _, r := range v {
			out = append(out, string(r))
		}
		return out, nil
	case Obj:
		out := make([]any, 0, len(v))
		for _, field := range v {
			out = append(out, field.Key)
		}
		return out, nil
	case nil:
		return nil, nil
	}
	return nil, &PythonError{Kind: "TypeError",
		Message: fmt.Sprintf("'%s' object is not iterable", pyTypeName(value))}
}

// SSEDecoder mirrors openai_stream.SSEDecoder, fed one line at a time.
//
// feed(raw) strips trailing "\r"/"\n"; a blank line closes the pending `data:`
// parts into one payload joined with "\n" (and yields nothing when no data is
// pending); a line starting with ":" is a comment; a line starting with "data:"
// appends line[5:].lstrip(); every other SSE field (event:, id:, retry:) is
// ignored by this layer. A bare "data:" therefore contributes an EMPTY part,
// which still counts as a pending payload (pinned: it flushes as "").
type SSEDecoder struct {
	dataParts []string
}

// Feed consumes one SSE line and returns the payloads completed by it.
func (d *SSEDecoder) Feed(raw string) []string {
	line := pyRStripCRLF(raw)
	if line == "" {
		if len(d.dataParts) == 0 {
			return nil
		}
		payload := strings.Join(d.dataParts, "\n")
		d.dataParts = nil
		return []string{payload}
	}
	if strings.HasPrefix(line, ":") {
		return nil
	}
	if strings.HasPrefix(line, "data:") {
		d.dataParts = append(d.dataParts, pyStrip(line[5:]))
	}
	return nil
}

// Close flushes a pending payload that never saw a blank line.
func (d *SSEDecoder) Close() []string {
	if len(d.dataParts) == 0 {
		return nil
	}
	payload := strings.Join(d.dataParts, "\n")
	d.dataParts = nil
	return []string{payload}
}

// IterSSEData mirrors openai_stream.iter_sse_data: every logical `data:`
// payload of a complete line iterable, plus the trailing flush.
func IterSSEData(lines []string) []string {
	decoder := &SSEDecoder{}
	out := []string{}
	for _, line := range lines {
		out = append(out, decoder.Feed(line)...)
	}
	return append(out, decoder.Close()...)
}

// ToolCall is one aggregated call as as_tool_call() renders it: an ordered
// object {"id", "type", "function": {"name", "arguments"}}. Values are the raw
// provider JSON values (Python does not coerce them).
type ToolCall = Obj

type toolBuffer struct {
	index     any
	callID    any
	callType  any
	name      any
	arguments string
	started   bool
}

func newToolBuffer(index any) *toolBuffer {
	return &toolBuffer{index: index, callID: "", callType: "function", name: ""}
}

func (b *toolBuffer) asToolCall() ToolCall {
	return Obj{
		{Key: "id", Value: b.callID},
		{Key: "type", Value: b.callType},
		{Key: "function", Value: Obj{
			{Key: "name", Value: b.name},
			{Key: "arguments", Value: b.arguments},
		}},
	}
}

// Parser mirrors OpenAIStreamParser: incremental provider-frame→event
// normalization plus the tool-call / finish_reason / usage state.
type Parser struct {
	tools        []*toolBuffer
	FinishReason any
	Usage        any
}

// NewParser returns an empty parser (Python's field defaults).
func NewParser() *Parser { return &Parser{} }

func (p *Parser) lookupTool(index any) (*toolBuffer, error) {
	if isUnhashable(index) {
		return nil, &PythonError{Kind: "TypeError",
			Message: fmt.Sprintf("unhashable type: '%s'", pyTypeName(index))}
	}
	for _, buffer := range p.tools {
		if pyKeyEqual(buffer.index, index) {
			return buffer, nil
		}
	}
	buffer := newToolBuffer(index)
	p.tools = append(p.tools, buffer)
	return buffer, nil
}

func isUnhashable(value any) bool {
	switch value.(type) {
	case []any, Obj:
		return true
	}
	return false
}

// pyKeyEqual mirrors Python dict key equality across the decoded JSON types.
func pyKeyEqual(left, right any) bool {
	if leftNumber, ok := asNumber(left); ok {
		rightNumber, ok := asNumber(right)
		return ok && leftNumber.equal(rightNumber)
	}
	switch l := left.(type) {
	case nil:
		return right == nil
	case string:
		r, ok := right.(string)
		return ok && l == r
	}
	return false
}

// number is the numeric view shared by int/bool/float keys and values.
type number struct {
	isFloat bool
	float   float64
	integer *big.Int
}

func asNumber(value any) (number, bool) {
	switch v := value.(type) {
	case bool:
		if v {
			return number{integer: big.NewInt(1)}, true
		}
		return number{integer: big.NewInt(0)}, true
	case int64:
		return number{integer: big.NewInt(v)}, true
	case int:
		return number{integer: big.NewInt(int64(v))}, true
	case *big.Int:
		return number{integer: new(big.Int).Set(v)}, true
	case float64:
		return number{isFloat: true, float: v}, true
	}
	return number{}, false
}

func (n number) equal(other number) bool {
	if n.isFloat || other.isFloat {
		left, _ := n.asFloat()
		right, _ := other.asFloat()
		return left == right
	}
	return n.integer.Cmp(other.integer) == 0
}

func (n number) asFloat() (float64, bool) {
	if n.isFloat {
		return n.float, true
	}
	if n.integer == nil {
		return 0, false
	}
	value, _ := new(big.Float).SetInt(n.integer).Float64()
	return value, true
}

// less mirrors the `<` comparison Python uses while sorting keys.
func (n number) less(other number) bool {
	if n.isFloat || other.isFloat {
		left, _ := n.asFloat()
		right, _ := other.asFloat()
		return left < right
	}
	return n.integer.Cmp(other.integer) < 0
}

// pyLess compares two tool-call indices, raising the CPython TypeError for
// incomparable kinds (str vs int, None with anything, ...). CPython names the
// LEFT operand first, so `"s" < 0` reports "'str' and 'int'" (pinned).
func pyLess(left, right any) (bool, error) {
	if leftNumber, ok := asNumber(left); ok {
		if rightNumber, ok := asNumber(right); ok {
			return leftNumber.less(rightNumber), nil
		}
		return false, &PythonError{Kind: "TypeError", Message: fmt.Sprintf(
			"'<' not supported between instances of '%s' and '%s'",
			pyTypeName(left), pyTypeName(right))}
	}
	if leftText, ok := left.(string); ok {
		if rightText, ok := right.(string); ok {
			return leftText < rightText, nil
		}
	}
	return false, &PythonError{Kind: "TypeError", Message: fmt.Sprintf(
		"'<' not supported between instances of '%s' and '%s'",
		pyTypeName(left), pyTypeName(right))}
}

// FeedPayload mirrors OpenAIStreamParser.feed_payload: one `data:` payload in,
// the normalized events out. On an error the already-produced events are
// returned alongside it (Python's generator yielded them first).
func (p *Parser) FeedPayload(payload string) ([]Obj, error) {
	if payload == "[DONE]" {
		return []Obj{{{Key: "type", Value: EventProviderDone}}}, nil
	}
	decoded, err := DecodeJSON(payload)
	if err != nil {
		return nil, NewError("Invalid provider JSON frame: "+err.Error(), nil, "")
	}
	events := []Obj{}
	if errorValue, present, getErr := pyGet(decoded, "error"); getErr != nil {
		return nil, getErr
	} else if present && truthy(errorValue) {
		return nil, NewError(PyStr(errorValue), nil, "")
	}
	if usageValue, present, getErr := pyGet(decoded, "usage"); getErr != nil {
		return nil, getErr
	} else if present && usageValue != nil {
		p.Usage = usageValue
		events = append(events, Obj{{Key: "type", Value: EventUsage}, {Key: "usage", Value: usageValue}})
	}

	choicesValue, present, getErr := pyGet(decoded, "choices")
	if getErr != nil {
		return events, getErr
	}
	var choices []any
	if present && truthy(choicesValue) {
		switch v := choicesValue.(type) {
		case []any:
			choices = v
		case string:
			// `choices[0]` of a string is its first character, which has no .get.
			runes := []rune(v)
			if len(runes) > 0 {
				return events, attributeError(string(runes[0]), "get")
			}
		case Obj:
			return events, &PythonError{Kind: "KeyError", Message: "0"}
		default:
			return events, &PythonError{Kind: "TypeError",
				Message: fmt.Sprintf("'%s' object is not subscriptable", pyTypeName(v))}
		}
	}
	if len(choices) == 0 {
		// Some providers send usage-only frames with no choices.
		return events, nil
	}
	choice := choices[0]
	delta, err := pyGetObjectOrEmpty(choice, "delta")
	if err != nil {
		return events, err
	}

	// One frame may contain several facets; preserve all of them in this order.
	if role, present, err := pyGet(delta, "role"); err != nil {
		return events, err
	} else if present && truthy(role) {
		events = append(events, Obj{{Key: "type", Value: EventRole}, {Key: "role", Value: role}})
	}
	if reasoning, present, err := pyGet(delta, "reasoning_content"); err != nil {
		return events, err
	} else if present && truthy(reasoning) {
		events = append(events, Obj{{Key: "type", Value: EventReasoning}, {Key: "text", Value: reasoning}})
	}
	if content, present, err := pyGet(delta, "content"); err != nil {
		return events, err
	} else if present && truthy(content) {
		events = append(events, Obj{{Key: "type", Value: EventDelta}, {Key: "text", Value: content}})
	}

	toolCallsValue, present, err := pyGet(delta, "tool_calls")
	if err != nil {
		return events, err
	}
	if present && truthy(toolCallsValue) {
		items, iterateErr := pyIterate(toolCallsValue)
		if iterateErr != nil {
			return events, iterateErr
		}
		for _, item := range items {
			fields, isObject := item.(Obj)
			if !isObject {
				return events, attributeError(item, "get")
			}
			index := any(int64(0))
			if rawIndex, hasIndex := fields.Get("index"); hasIndex {
				index = rawIndex
			}
			buffer, lookupErr := p.lookupTool(index)
			if lookupErr != nil {
				return events, lookupErr
			}
			function, functionErr := pyGetObjectOrEmpty(item, "function")
			if functionErr != nil {
				return events, functionErr
			}
			if callID, hasID, err := pyGet(item, "id"); err != nil {
				return events, err
			} else if hasID && truthy(callID) {
				buffer.callID = callID
			}
			if callType, hasType, err := pyGet(item, "type"); err != nil {
				return events, err
			} else if hasType && truthy(callType) {
				buffer.callType = callType
			}
			if name, hasName, err := pyGet(function, "name"); err != nil {
				return events, err
			} else if hasName && truthy(name) {
				buffer.name = name
			}
			arguments, argumentsPresent, err := pyGet(function, "arguments")
			if err != nil {
				return events, err
			}
			hasArguments := argumentsPresent && arguments != nil
			if hasArguments {
				buffer.arguments += PyStr(arguments)
			}
			if !buffer.started && (truthy(buffer.callID) || truthy(buffer.name)) {
				buffer.started = true
				events = append(events, Obj{
					{Key: "type", Value: EventToolCallStart},
					{Key: "index", Value: index},
					{Key: "id", Value: buffer.callID},
					{Key: "name", Value: buffer.name},
				})
			}
			if hasArguments {
				events = append(events, Obj{
					{Key: "type", Value: EventToolCallDelta},
					{Key: "index", Value: index},
					{Key: "arguments", Value: PyStr(arguments)},
				})
			}
		}
	}

	if reason, present, err := pyGet(choice, "finish_reason"); err != nil {
		return events, err
	} else if present && truthy(reason) {
		p.FinishReason = reason
		events = append(events, Obj{{Key: "type", Value: EventFinish}, {Key: "reason", Value: reason}})
	}
	return events, nil
}

// FinalToolCalls mirrors OpenAIStreamParser.final_tool_calls: buffers sorted by
// index ascending (Python sorted(); mixing string and numeric indices raises the
// CPython TypeError).
func (p *Parser) FinalToolCalls() ([]ToolCall, error) {
	ordered := make([]*toolBuffer, len(p.tools))
	copy(ordered, p.tools)
	for i := 1; i < len(ordered); i++ {
		for j := i; j > 0; j-- {
			less, err := pyLess(ordered[j].index, ordered[j-1].index)
			if err != nil {
				return nil, err
			}
			if !less {
				break
			}
			ordered[j], ordered[j-1] = ordered[j-1], ordered[j]
		}
	}
	calls := make([]ToolCall, 0, len(ordered))
	for _, buffer := range ordered {
		calls = append(calls, buffer.asToolCall())
	}
	return calls, nil
}

// ValidatedToolCalls mirrors validated_tool_calls: every accumulated arguments
// payload must parse as JSON (an empty string falls back to "{}"), otherwise the
// CPython JSONDecodeError text is reported for the tool name (or "<unknown>").
func (p *Parser) ValidatedToolCalls() ([]ToolCall, error) {
	calls, err := p.FinalToolCalls()
	if err != nil {
		return nil, err
	}
	for _, call := range calls {
		functionValue, _ := call.Get("function")
		function, _ := functionValue.(Obj)
		argumentsValue, _ := function.Get("arguments")
		arguments, _ := argumentsValue.(string)
		nameValue, _ := function.Get("name")
		if !truthy(nameValue) {
			nameValue = "<unknown>"
		}
		payload := arguments
		if payload == "" {
			payload = "{}"
		}
		if _, decodeErr := DecodeJSON(payload); decodeErr != nil {
			return nil, NewError(fmt.Sprintf("Invalid JSON arguments for tool %s: %v",
				PyStr(nameValue), decodeErr), nil, "")
		}
	}
	return calls, nil
}

// RequestPayload mirrors `request_payload = dict(payload); request_payload["stream"] = True`:
// an existing "stream" key keeps its position, a new one is appended.
func RequestPayload(payload Obj) Obj { return payload.Set("stream", true) }

// HTTPStatusError mirrors the non-200 branch of stream_chat_completions; the
// body is the decoded response text (utf-8 with "replace") and is truncated to
// 2000 code points by NewError.
func HTTPStatusError(statusCode int, body string) *Error {
	return NewError(fmt.Sprintf("Model gateway returned HTTP %d", statusCode), &statusCode, body)
}

// TransportError mirrors the httpx.HTTPError branch (the exception text goes to
// both the message and the body).
func TransportError(detail string) *Error {
	return NewError("Model gateway transport error: "+detail, nil, detail)
}

// ChatStream mirrors the stream_chat_completions state machine for one
// provider response: SSE lines in, normalized events out, then the terminal
// gate and the closing upstream_closed event.
type ChatStream struct {
	Parser       *Parser
	Decoder      *SSEDecoder
	TerminalSeen bool
}

// NewChatStream returns the empty per-response state.
func NewChatStream() *ChatStream {
	return &ChatStream{Parser: NewParser(), Decoder: &SSEDecoder{}}
}

// FeedLine consumes one response line (as httpx aiter_lines delivers it) and
// returns every event completed by it.
func (c *ChatStream) FeedLine(line string) ([]Obj, error) {
	return c.feedPayloads(c.Decoder.Feed(line))
}

// Close flushes a payload left pending by the response end.
func (c *ChatStream) Close() ([]Obj, error) {
	return c.feedPayloads(c.Decoder.Close())
}

func (c *ChatStream) feedPayloads(payloads []string) ([]Obj, error) {
	events := []Obj{}
	for _, payload := range payloads {
		produced, err := c.Parser.FeedPayload(payload)
		events = append(events, produced...)
		for _, event := range produced {
			if kind, ok := event.Get("type"); ok && kind == EventProviderDone {
				c.TerminalSeen = true
			}
		}
		if err != nil {
			return events, err
		}
	}
	return events, nil
}

// Finish mirrors the gate after the response body ends: without a [DONE] frame
// and without a finish_reason the answer is treated as truncated; otherwise the
// upstream_closed event carries the recorded finish_reason (nil when only
// [DONE] arrived).
func (c *ChatStream) Finish() ([]Obj, error) {
	if !c.TerminalSeen && c.Parser.FinishReason == nil {
		return nil, NewError("Upstream closed before a terminal frame; the answer is truncated", nil, "")
	}
	return []Obj{{{Key: "type", Value: EventUpstreamClose}, {Key: "finish_reason", Value: c.Parser.FinishReason}}}, nil
}

// ConsumeLines is the whole stream_chat_completions decision sequence for a
// response body already split into lines: feed, flush, gate, close event.
// Transport errors stay with the caller.
func (c *ChatStream) ConsumeLines(lines []string) ([]Obj, error) {
	events := []Obj{}
	for _, line := range lines {
		produced, err := c.FeedLine(line)
		events = append(events, produced...)
		if err != nil {
			return events, err
		}
	}
	produced, err := c.Close()
	events = append(events, produced...)
	if err != nil {
		return events, err
	}
	closing, err := c.Finish()
	if err != nil {
		return events, err
	}
	return append(events, closing...), nil
}

// SSEFrame mirrors service._event: f"event: {kind}\ndata: {json.dumps(payload,
// ensure_ascii=False)}\n\n" (DEFAULT separators — one space after ',' and ':').
func SSEFrame(kind string, payload Obj) (string, error) {
	data, err := EncodeJSON(payload)
	if err != nil {
		return "", err
	}
	return "event: " + kind + "\ndata: " + data + "\n\n", nil
}

// EventFrame mirrors the endpoint's `_event(event["type"], event)`.
func EventFrame(event Obj) (string, error) {
	kind, _ := event.Get("type")
	text, ok := kind.(string)
	if !ok {
		return "", fmt.Errorf("modelstream: event has no string type")
	}
	return SSEFrame(text, event)
}

// ErrorFrame mirrors the endpoint's ModelGatewayError branch:
// _event("error", {"message", "status_code", "provider_id", "model"}) — note
// this payload has NO "type" key even though the SSE event name is "error".
func ErrorFrame(err *Error, providerID, model string) (string, error) {
	var status any
	if err != nil && err.StatusCode != nil {
		status = int64(*err.StatusCode)
	}
	message := ""
	if err != nil {
		message = err.Message
	}
	return SSEFrame(EventError, Obj{
		{Key: "message", Value: message},
		{Key: "status_code", Value: status},
		{Key: "provider_id", Value: providerID},
		{Key: "model", Value: model},
	})
}

// Enrich mirrors gateway.stream_chat's additive
// `yield {**event, "provider_id": ..., "model": ...}`: the two fields are
// appended AFTER the existing keys (and replace a colliding key in place, like
// dict unpacking).
func Enrich(event Obj, providerID, model string) Obj {
	return event.Set("provider_id", providerID).Set("model", model)
}

// retryableStatuses mirrors the failover set
// {408, 409, 425, 429, 500, 502, 503, 504}; a nil status (transport failure) is
// retryable too (see Retryable).
var retryableStatuses = map[int]bool{
	408: true, 409: true, 425: true, 429: true,
	500: true, 502: true, 503: true, 504: true,
}

// Retryable mirrors the failover retryability test:
// {408, 409, 425, 429, 500, 502, 503, 504} or a nil status.
func Retryable(statusCode *int) bool {
	if statusCode == nil {
		return true
	}
	return retryableStatuses[*statusCode]
}

// EmitsContent mirrors the "answer has started" test: delta, reasoning,
// tool_call_start and tool_call_delta count; role/usage/finish/provider_done do
// not.
func EmitsContent(eventType string) bool {
	switch eventType {
	case EventDelta, EventReasoning, EventToolCallStart, EventToolCallDelta:
		return true
	}
	return false
}

// Failover mirrors ModelGateway.stream_with_failover's pure decisions. The
// caller drives one candidate at a time: it forwards each streamed event to
// Observe, and on a ModelGatewayError calls Fail, which reports the
// provider_error event plus either the provider_failover event (continue with
// the next candidate) or the error to re-raise.
//
// A mid-answer provider switch is never performed silently: once any content
// event was observed (even if it arrived before the error), Fail refuses to
// fail over even for a retryable status.
type Failover struct {
	Candidates     []modelroute.ProviderConfig
	Index          int
	EmittedContent bool
	LastError      *Error
}

// NewFailover mirrors the candidates validation: an empty iterable raises
// ValueError("at least one provider config is required") before any event.
func NewFailover(candidates []modelroute.ProviderConfig) (*Failover, error) {
	if len(candidates) == 0 {
		return nil, &PythonError{Kind: "ValueError", Message: "at least one provider config is required"}
	}
	ordered := make([]modelroute.ProviderConfig, len(candidates))
	copy(ordered, candidates)
	return &Failover{Candidates: ordered}, nil
}

// Current returns the candidate being streamed.
func (f *Failover) Current() modelroute.ProviderConfig { return f.Candidates[f.Index] }

// Observe records whether the consumed events started the answer.
func (f *Failover) Observe(events []Obj) {
	for _, event := range events {
		kind, ok := event.Get("type")
		text, isText := kind.(string)
		if ok && isText && EmitsContent(text) {
			f.EmittedContent = true
		}
	}
}

// ProviderErrorEvent mirrors the provider_error payload (always emitted before
// the failover decision, with the exception's str() as the message).
func (f *Failover) ProviderErrorEvent(err *Error) Obj {
	current := f.Current()
	var status any
	if err != nil && err.StatusCode != nil {
		status = int64(*err.StatusCode)
	}
	message := ""
	if err != nil {
		message = err.Message
	}
	return Obj{
		{Key: "type", Value: EventProviderError},
		{Key: "provider_id", Value: current.ProviderID},
		{Key: "model", Value: current.Model},
		{Key: "status_code", Value: status},
		{Key: "message", Value: message},
	}
}

// Fail mirrors the except branch of stream_with_failover. It returns the
// provider_error event; when failing over it also returns the provider_failover
// event and advances Index, otherwise raise is the exception the caller must
// re-raise (the ORIGINAL ModelGatewayError, after the event was emitted).
func (f *Failover) Fail(err *Error) (providerError Obj, failover *Obj, raise error) {
	f.LastError = err
	providerError = f.ProviderErrorEvent(err)
	if f.EmittedContent || !Retryable(err.StatusCode) || f.Index == len(f.Candidates)-1 {
		return providerError, nil, err
	}
	from := f.Current().ProviderID
	to := f.Candidates[f.Index+1].ProviderID
	event := Obj{
		{Key: "type", Value: EventProviderFail},
		{Key: "from_provider_id", Value: from},
		{Key: "to_provider_id", Value: to},
	}
	f.Index++
	return providerError, &event, nil
}
