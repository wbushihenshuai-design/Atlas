package runclients

// ToolsClient decisions (services/run/clients.py ToolsClient): the tools
// registry projection, the tools:execute → 202 → poll escalation, the
// wait_call status/deadline gate, the best-effort cancel swallow and the
// approval passthrough. Nothing here performs I/O.

import (
	"errors"
	"time"

	"atlas/internal/runbudget"
)

// ToolsClient mirrors the pure configuration of clients.ToolsClient.
type ToolsClient struct {
	BaseURL string
}

// NewToolsClient mirrors BaseClient.__init__'s `base_url.rstrip("/")`.
func NewToolsClient(baseURL string) *ToolsClient {
	return &ToolsClient{BaseURL: NormalizeBaseURL(baseURL)}
}

// ListToolsURL mirrors `f"{self.base_url}/internal/v1/tools"`.
func (c *ToolsClient) ListToolsURL() string {
	return JoinURL(c.BaseURL, ToolsListPath)
}

// ExecuteURL mirrors `f"{self.base_url}/internal/v1/tools:execute"`.
func (c *ToolsClient) ExecuteURL() string {
	return JoinURL(c.BaseURL, ToolsExecutePath)
}

// ToolCallURL mirrors get_call / wait_call's
// `f"{self.base_url}/internal/v1/tool-calls/{call_id}"`.
func (c *ToolsClient) ToolCallURL(callID string) string {
	return JoinURL(c.BaseURL, ToolCallPath(callID))
}

// CancelURL mirrors `f"{self.base_url}/internal/v1/tool-calls/{call_id}/cancel"`.
func (c *ToolsClient) CancelURL(callID string) string {
	return JoinURL(c.BaseURL, ToolCallCancelPath(callID))
}

// ApprovalURL mirrors `f"{self.base_url}/api/v1/tool-approvals/{approval_id}"`.
func (c *ToolsClient) ApprovalURL(approvalID string) string {
	return JoinURL(c.BaseURL, ToolApprovalPath(approvalID))
}

// ListTools mirrors ToolsClient.list_tools' response projection:
// {"tools": [...]} → shallow copy, a bare list → shallow copy, anything else →
// 503 "tools registry returned an unexpected shape".
func (c *ToolsClient) ListTools(data any) ([]any, error) {
	if _, ok := asObject(data); ok {
		if list, ok := fieldList(data, "tools"); ok {
			return append([]any{}, list...), nil
		}
	}
	if list, ok := data.([]any); ok {
		return append([]any{}, list...), nil
	}
	return nil, UpstreamUnavailable("tools registry returned an unexpected shape")
}

// ExecuteProjection mirrors ToolsClient.execute's post-response decision:
//
//	status >= 400 → upstream_error(status, body or None)
//	non-JSON body → 503 "tools returned a non-JSON response"
//	status 202    → poll: call_id = result.get("call_id") or call["call_id"]
//	otherwise     → the decoded result
//
// The JSON body is decoded BEFORE the 202 branch, so a 202 without a JSON body
// is an error, not a poll. `call` is the request DTO (its call_id is the
// fallback when the owner did not report one).
func (c *ToolsClient) ExecuteProjection(view ResponseView, call any) (result any, pollCallID string, err error) {
	if view.StatusCode >= 400 {
		var body any
		if view.Decoded {
			body = view.Body
		}
		return nil, "", UpstreamError(view.StatusCode, body)
	}
	if !view.Decoded {
		return nil, "", UpstreamUnavailable("tools returned a non-JSON response")
	}
	result = view.Body
	if view.StatusCode != 202 {
		return result, "", nil
	}
	if _, ok := asObject(result); !ok {
		return nil, "", pythonAttributeError(result)
	}
	if reported, ok := field(result, "call_id"); ok && pyTruthy(reported) {
		return nil, pyStr(reported), nil
	}
	if _, ok := asObject(call); !ok {
		return nil, "", pythonSubscriptError(call)
	}
	fallback, ok := field(call, "call_id")
	if !ok {
		return nil, "", &PythonError{Kind: "KeyError", Message: "'call_id'"}
	}
	return nil, pyStr(fallback), nil
}

// WaitCallDone mirrors one wait_call status check: done unless the status is
// exactly "queued" or "running" (any other value, including a missing status,
// returns the result). A non-object result raises the owner's AttributeError.
func (c *ToolsClient) WaitCallDone(result any) (done bool, err error) {
	if _, ok := asObject(result); !ok {
		return false, pythonAttributeError(result)
	}
	status, _ := field(result, "status")
	if text, ok := status.(string); ok && (text == "queued" || text == "running") {
		return false, nil
	}
	return true, nil
}

// WaitCallDeadlineExceeded mirrors the run-side poll gate:
//
//	remaining = remaining_seconds(deadline_at)
//	if remaining is not None and remaining <= 0.1: raise upstream_timeout(...)
//
// The remaining-seconds MATH (including the 0.05 floor) is
// internal/runbudget.RemainingSeconds; the 0.1 gate and its 504 message are this
// owner's (clients.py), not runbudget's.
func (c *ToolsClient) WaitCallDeadlineExceeded(deadlineAt string, now time.Time) bool {
	remaining, ok := runbudget.RemainingSeconds(deadlineAt, now, runbudget.DefaultFloor)
	return ok && remaining <= 0.1
}

// ToolCallTimeout mirrors the 504 raised when the poll gate fires.
func ToolCallTimeout() *Error {
	return UpstreamTimeout("tool call did not finish before the deadline")
}

// SwallowCancelError mirrors cancel_call's `except (RunError, TransportFailure)`
// branch: cancellation is best-effort during teardown and returns nil, while
// anything else (a Python projection error) propagates.
func (c *ToolsClient) SwallowCancelError(err error) bool {
	var runError *Error
	if errors.As(err, &runError) {
		return true
	}
	return IsTransportFailure(err)
}
