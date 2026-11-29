// Package runclients is the Go port of the pure HTTP-client DECISION logic in
// services/run/clients.py: request payload construction, context-header
// injection, response→DTO projection, upstream error mapping, and the
// retry/poll/failover decisions of the run owner's outbound clients
// (ModelClient / ToolsClient / MemoryClient).
//
// The actual httpx I/O is NOT ported. The caller performs the HTTP round-trip
// and hands the decoded outcome to this package:
//
//	headers := map[string]string{} // ... runclients.ContextHeaders(opts)
//	body, err := client.StreamPayload(runclients.StreamRequest{...})
//	// caller POSTs body to client.GenerateURL()
//	value, err := runclients.ProjectJSONResponse(runclients.ResponseView{...})
//	// caller feeds decoded SSE lines to client.NewStreamDecoder().FeedLine(line)
//
// COMPLEMENTARY packages (nothing is duplicated here):
//   - internal/runbudget owns every deadline/timeout COMPUTATION:
//     parse_deadline/effective_deadline/remaining_seconds/BaseClient._timeout
//     and the httpx.Timeout object. This package only delegates:
//     (*ModelClient).StreamDeadline → runbudget.ClientEffectiveDeadline and
//     (*ToolsClient).WaitCallDeadlineExceeded → runbudget.RemainingSeconds.
//   - internal/modelroute owns provider selection (EffectiveProvider), the
//     messages/tools `or []` extraction, float(temperature) and the
//     ModelGateway payload/url/header rules. NOTE: clients.py's M1 body is a
//     DIFFERENT payload (it normalizes messages/tools to the OpenAI shape and
//     adds model/reasoning_effort), so it is ported here; the frozen provider
//     struct is imported from modelroute rather than redefined.
//   - internal/modelstream owns the model gateway's own SSE framing
//     (openai_stream.SSEDecoder/OpenAIStreamParser) and
//     gateway.stream_with_failover. clients.py contains an INDEPENDENT, simpler
//     line decoder and failover loop on the run side (different error type,
//     different ValueError text, different `event:`/`data:` prefix handling);
//     both copies exist in Python, so both are ported in their own owner
//     package. They are pinned separately and must not be collapsed.
//   - services/run/errors.py is ported once as runstate.Error; this package
//     reuses it as `type Error = runstate.Error` (no sixth envelope struct) and
//     adds the client-side constructors clients.py needs: upstream_error,
//     upstream_unavailable/upstream_timeout, transport_failure_error.
//
// Mirrored Python behaviours (every pinned value comes from running the REAL
// owner through testdata/probe_runclients.py; see pins_test.go):
//
//   - build_transport: an injected transport wins; otherwise a default
//     transport with verify=shared SSL context, retries=2 (CONNECT-ESTABLISHMENT
//     ONLY — a sent side effect is never replayed) and trust_env=False.
//   - BaseClient base URL `rstrip("/")` plus verbatim path concatenation, and
//     the exact tool-call / cancel / approval / memories / embedding-profiles
//     paths (ids are interpolated unescaped, exactly like the f-strings).
//   - context_headers: the five always-present headers (X-Scopes joining
//     `sorted(scopes or [])` with ","), and X-Run-ID / X-Parent-Run-ID /
//     X-Deadline-At / Idempotency-Key only when truthy.
//   - json_request: status >= 400 → upstream_error; 204 or empty content →
//     None; a decode failure on a success response → 503
//     UPSTREAM_UNAVAILABLE "upstream returned a non-JSON response".
//   - upstream_error: a well-formed upstream {"error": {...}} keeps
//     code/retryable/details/run_id when the code is in KNOWN_CODES and matches
//     [A-Z][A-Z0-9_]+ (message str()ed, defaulted and capped at 1024 CODE
//     POINTS); anything else falls back to the status table, with status >= 500
//     collapsing to 503 UPSTREAM_UNAVAILABLE and unknown statuses becoming
//     INTERNAL at the original status.
//   - ModelClient.catalog: {"data": [...]} → [{"name": id}] for truthy ids of
//     object items, {"models": [...]} or a bare list → shallow copy, anything
//     else → 503 "model catalog returned an unexpected shape".
//   - ModelClient.stream_generate payload: contract mode emits the frozen
//     ModelGatewayGenerateRequest DTO (request_id, run_id, attempt, model
//     {provider,name,secret_ref}, messages, tools, stream, reasoning_content_policy,
//     deadline_at, then optional reasoning_effort / temperature / max_output_tokens);
//     M1 mode emits the OpenAI-shaped messages/tools, temperature, then optional
//     model / reasoning_effort. _openai_messages/_openai_tools are mirrored
//     including the `call_{index}` id fallback, arguments_json membership, the
//     falsy-content coercion and the `type == "function" and "function" in tool`
//     pass-through (the SAME object is appended, not a copy).
//   - stream_generate failure mapping: non-200 → ModelStreamError
//     "model service returned HTTP {n}" with that status; httpx timeout → 504
//     "model service stream timed out"; other httpx error → no status
//     "model service transport failure"; malformed JSON data → "model service
//     sent malformed SSE data".
//   - The clients.py SSE line loop: `rstrip("\r\n")`, `event:` → strip,
//     `data:` → lstrip, empty data line resets the pending kind, blank line
//     flushes `"\n".join(data)`, a NON-empty whitespace line does NOT flush, and
//     the final unterminated frame is silently dropped (the generator ends).
//   - The contract normalizer (_normalize_contract_event): model.output.delta
//     emits delta then reasoning; model.tool_call.delta uses int(index, default 0)
//     and emits a start only when name/id is not None, then a delta only for a
//     truthy arguments_delta; model.usage coerces a falsy usage to {};
//     model.completed coerces a falsy finish_reason to "stop"; model.failed
//     raises ModelStreamError with the nested error's message/status_code;
//     unknown additive types carry no content.
//   - stream_with_failover: fail over ONLY before any content event
//     (delta/reasoning/tool_call_start/tool_call_delta) and only for
//     {408,409,425,429,500,502,503,504} or a nil status; provider_error is
//     emitted before the decision, provider_failover only when continuing; the
//     default deadline is `deadline_at or effective_deadline(None, timeout_ms)`;
//     an empty candidate list raises ValueError
//     "at least one model provider config is required".
//   - ToolsClient.execute: 202 escalates to polling; the poll id is
//     result.get("call_id") or call["call_id"]; a non-JSON 202 is an error (not
//     a poll), because json() is decoded before the status branch.
//   - ToolsClient.wait_call: stop on any status other than queued/running, then
//     the run-side deadline gate remaining <= 0.1 (runbudget's RemainingSeconds
//     math with the 0.05 floor) → 504 UPSTREAM_TIMEOUT "tool call did not finish
//     before the deadline"; otherwise sleep and poll again.
//   - ToolsClient.cancel_call: best-effort, a RunError/TransportFailure is
//     swallowed to nil; approval_status/get_call/search are pure passthroughs.
//   - MemoryClient.count_memories: a configured stats path requires an int
//     `memories`; the default source is the first profile whose
//     migration.total is an int (0 when the list is empty); any other shape is
//     503 with the owner's exact message.
//
// Known divergences (documented, not silently "fixed"):
//   - JSON numbers: runevents.DecodeObj yields int64 for integral numbers (the
//     Python model); encoding/json yields float64, which changes str() text and
//     makes isinstance(x, int) false. Use the runevents decoder where those are
//     observable (the probe pins use the int model).
//   - `provider`/`principal_kind` keyword defaults: Go has none. NewModelClient
//     applies the "model-service" default; ContextHeaderOptions has no implicit
//     default, but NewContextHeaderOptions applies DefaultPrincipalKind ("user"),
//     matching every Python call site (which passes it explicitly).
//   - A bytes/bytearray body or a non-string scope (both accepted/broken by
//     Python duck typing) has no JSON analogue; ContextHeaders takes []string.
//   - AttributeError/TypeError texts name Go types for values that are not
//     JSON-derived (nil/bool/number/string/list/dict are pinned exactly).
//   - The httpx timeout object, SSL context construction, logging and the real
//     transport are I/O and stay with the caller.
//   - SSE frames using Python's non-standard NaN/Infinity literals are reported
//     as malformed in Go (encoding/json/runevents reject them); providers do
//     not emit such frames.
//   - Python's `event.get("type") == "error"` compares by equality; Go compares
//     the decoded value to the string "error", so a non-string type is "not
//     error" in both.
package runclients

import (
	"errors"
	"fmt"
	"strconv"

	"atlas/internal/runstate"
)

// Error is the run owner's contract error envelope (services/run/errors.py
// RunError). It is reused from internal/runstate instead of defining another
// copy: runstate is the owner package that already ported errors.py, and its
// Error carries the same status/code/message/retryable/details/run_id fields.
// The request_id of a response envelope is caller state (to_dict(request_id)),
// exactly as in the Python owner.
type Error = runstate.Error

// MaxErrorMessage mirrors RunError's `(message or "request failed")[:1024]`
// cap, counted in CODE POINTS (Python str slicing).
const MaxErrorMessage = 1024

// NewError mirrors RunError(status_code, code, message, retryable=...,
// details=..., run_id=...): an empty message becomes "request failed" and the
// message is capped at 1024 code points.
func NewError(statusCode int, code, message string, retryable bool,
	details map[string]any, runID string) *Error {
	if message == "" {
		message = "request failed"
	}
	return &Error{
		StatusCode: statusCode,
		Code:       code,
		Message:    truncateChars(message, MaxErrorMessage),
		Retryable:  retryable,
		Details:    details,
		RunID:      runID,
	}
}

// UpstreamUnavailable mirrors errors.upstream_unavailable:
// 503 UPSTREAM_UNAVAILABLE, retryable, default "upstream service unavailable".
func UpstreamUnavailable(message string) *Error {
	if message == "" {
		message = "upstream service unavailable"
	}
	return NewError(503, "UPSTREAM_UNAVAILABLE", message, true, nil, "")
}

// UpstreamTimeout mirrors errors.upstream_timeout:
// 504 UPSTREAM_TIMEOUT, retryable, default "upstream service timed out".
func UpstreamTimeout(message string) *Error {
	if message == "" {
		message = "upstream service timed out"
	}
	return NewError(504, "UPSTREAM_TIMEOUT", message, true, nil, "")
}

// knownCodes mirrors errors.KNOWN_CODES (the frozen contract vocabulary).
var knownCodes = map[string]bool{
	"VALIDATION_FAILED": true, "SCHEMA_VERSION_UNSUPPORTED": true,
	"UNAUTHENTICATED": true, "FORBIDDEN": true, "FEATURE_DISABLED": true,
	"NOT_FOUND": true, "CONFLICT": true, "REVISION_CONFLICT": true,
	"RUN_NOT_CANCELLABLE": true, "CANCELLED": true,
	"IDEMPOTENCY_KEY_REUSED": true, "REPLAY_EXPIRED": true,
	"BUDGET_EXCEEDED": true, "APPROVAL_INVALID": true,
	"TOOL_OUTCOME_UNKNOWN": true, "RATE_LIMITED": true,
	"BUDGET_RATE_LIMITED": true, "CLIENT_CLOSED": true, "INTERNAL": true,
	"UPSTREAM_UNAVAILABLE": true, "RESOURCE_EXHAUSTED": true,
	"DEADLINE_EXCEEDED": true, "UPSTREAM_TIMEOUT": true,
}

// statusCodeMap mirrors errors._STATUS_CODE_MAP: the fallback code/retryable
// for a failure that carries no well-formed upstream envelope.
var statusCodeMap = map[int]struct {
	code      string
	retryable bool
}{
	400: {"VALIDATION_FAILED", false},
	401: {"UNAUTHENTICATED", false},
	403: {"FORBIDDEN", false},
	404: {"NOT_FOUND", false},
	409: {"CONFLICT", false},
	410: {"REPLAY_EXPIRED", false},
	422: {"BUDGET_EXCEEDED", false},
	429: {"RATE_LIMITED", true},
	500: {"INTERNAL", false},
	503: {"UPSTREAM_UNAVAILABLE", true},
	504: {"UPSTREAM_TIMEOUT", true},
}

// upperCodePattern mirrors re.fullmatch(r"[A-Z][A-Z0-9_]+", code): an uppercase
// letter followed by at least one uppercase letter, digit or underscore.
func upperCodePattern(code string) bool {
	if len(code) < 2 || code[0] < 'A' || code[0] > 'Z' {
		return false
	}
	for i := 1; i < len(code); i++ {
		c := code[i]
		if (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_' {
			continue
		}
		return false
	}
	return true
}

// UpstreamError mirrors errors.upstream_error(status_code, body, request_id).
// A well-formed upstream {"error": {...}} keeps its code/retryable/details/
// run_id (message str()ed, defaulted and capped); anything else falls back to
// the status table so upstream body text never leaks into a contract message.
//
// request_id is deliberately not a parameter: the Python function takes it but
// never reads it (the envelope binds it in RunError.to_dict/response).
func UpstreamError(statusCode int, body any) *Error {
	if _, ok := asObject(body); ok {
		if rawError, ok := field(body, "error"); ok {
			if _, ok := asObject(rawError); ok {
				if code, ok := field(rawError, "code"); ok {
					codeText, isText := code.(string)
					if isText && knownCodes[codeText] && upperCodePattern(codeText) {
						message := "upstream request failed"
						if raw, ok := field(rawError, "message"); ok && pyTruthy(raw) {
							message = pyStr(raw)
						}
						retryable := false
						if raw, ok := field(rawError, "retryable"); ok {
							retryable = pyTruthy(raw)
						}
						var details map[string]any
						if raw, ok := field(rawError, "details"); ok {
							if object, ok := raw.(map[string]any); ok {
								details = object
							} else if ordered, ok := asOrderedObject(raw); ok {
								// ordered decode: converted, insertion order lost
								details = objToMap(ordered)
							}
						}
						runID := ""
						if raw, ok := field(rawError, "run_id"); ok {
							if text, ok := raw.(string); ok {
								runID = text
							}
						}
						return NewError(statusCode, codeText, message, retryable, details, runID)
					}
				}
			}
		}
	}
	if statusCode >= 500 {
		return NewError(503, "UPSTREAM_UNAVAILABLE",
			"upstream returned HTTP "+strconv.Itoa(statusCode), true, nil, "")
	}
	fallback, ok := statusCodeMap[statusCode]
	if !ok {
		fallback = struct {
			code      string
			retryable bool
		}{"INTERNAL", false}
	}
	return NewError(statusCode, fallback.code,
		"upstream returned HTTP "+strconv.Itoa(statusCode), fallback.retryable, nil, "")
}

// TransportFailure mirrors clients.TransportFailure: a connect/read failure
// before a structured response was received. Kind is "timeout" or
// "unavailable"; the message is the owner's diagnostic text for the log, never
// a contract message.
type TransportFailure struct {
	Kind    string
	Message string
}

func (e *TransportFailure) Error() string { return e.Message }

// TimeoutFailure mirrors the httpx.TimeoutException branch of
// BaseClient.request: `TransportFailure("timeout", f"{method} {path} timed out")`.
func TimeoutFailure(method, path string) *TransportFailure {
	return &TransportFailure{Kind: "timeout", Message: method + " " + path + " timed out"}
}

// UnavailableFailure mirrors the httpx.HTTPError branch of BaseClient.request:
// `TransportFailure("unavailable", f"{method} {path} transport failure")`.
// The Python owner also logs a warning with the exception class name; logging
// stays with the caller.
func UnavailableFailure(method, path string) *TransportFailure {
	return &TransportFailure{Kind: "unavailable", Message: method + " " + path + " transport failure"}
}

// TransportFailureError mirrors transport_failure_error: a timeout becomes 504
// UPSTREAM_TIMEOUT, every other kind 503 UPSTREAM_UNAVAILABLE.
func TransportFailureError(failure *TransportFailure) *Error {
	if failure != nil && failure.Kind == "timeout" {
		return UpstreamTimeout("")
	}
	return UpstreamUnavailable("")
}

// IsTransportFailure reports whether err is a *TransportFailure (the owner's
// `except (RunError, TransportFailure)` branch discriminator).
func IsTransportFailure(err error) bool {
	var failure *TransportFailure
	return errors.As(err, &failure)
}

// PythonError mirrors a bare CPython exception the owner lets escape
// (KeyError/TypeError/AttributeError/ValueError from duck-typed projections).
// The endpoint does not catch these, so they surface as HTTP 500; Kind is the
// exception class and Message the str(exc) text.
type PythonError struct {
	Kind    string
	Message string
}

func (e *PythonError) Error() string { return e.Kind + ": " + e.Message }

// pythonAttributeError mirrors `value.get(...)` on a non-mapping value.
func pythonAttributeError(value any) *PythonError {
	return &PythonError{
		Kind:    "AttributeError",
		Message: fmt.Sprintf("'%s' object has no attribute 'get'", pyTypeName(value)),
	}
}

// ResponseView is the decoded outcome of one BaseClient.request round-trip. The
// caller performs the HTTP call and reports: the status code, whether the body
// was non-empty, the decoded JSON value, and whether decoding succeeded.
// Decoded=false mirrors `response.json()` raising JSONDecodeError/ValueError.
type ResponseView struct {
	StatusCode int
	HasContent bool
	Body       any
	Decoded    bool
}

// ProjectJSONResponse mirrors BaseClient.json_request's post-response decision:
//
//	status >= 400            → upstream_error(status, body or None)
//	status == 204 || !content → None
//	decoded body             → value
//	decode failure           → 503 "upstream returned a non-JSON response"
//
// A 204 with content still returns None (the 204 test runs first).
func ProjectJSONResponse(view ResponseView) (any, error) {
	if view.StatusCode >= 400 {
		var body any
		if view.Decoded {
			body = view.Body
		}
		return nil, UpstreamError(view.StatusCode, body)
	}
	if view.StatusCode == 204 || !view.HasContent {
		return nil, nil
	}
	if !view.Decoded {
		return nil, UpstreamUnavailable("upstream returned a non-JSON response")
	}
	return view.Body, nil
}

// WorkspaceQuery mirrors the params dict `{"workspace_id": workspace_id}` that
// count_memories sends. httpx performs the percent-encoding; that is the
// caller's transport detail, not a decision of this owner.
func WorkspaceQuery(workspaceID string) map[string]string {
	return map[string]string{"workspace_id": workspaceID}
}
