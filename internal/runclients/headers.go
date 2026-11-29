package runclients

// Context header injection (services/run/clients.py context_headers).

import (
	"sort"
	"strings"
)

// DefaultPrincipalKind mirrors the Python keyword default principal_kind="user".
// Go has no default arguments, so callers that omit the kind use
// NewContextHeaderOptions; a zero-value ContextHeaderOptions sends "" verbatim,
// exactly like passing principal_kind="" explicitly in Python.
const DefaultPrincipalKind = "user"

// ContextHeaderOptions is the keyword-argument set of context_headers.
// Empty optional fields are omitted (Python `if run_id:` truthiness).
type ContextHeaderOptions struct {
	RequestID      string
	WorkspaceID    string
	PrincipalID    string
	PrincipalKind  string
	Scopes         []string
	RunID          string
	ParentRunID    string
	DeadlineAt     string
	IdempotencyKey string
}

// NewContextHeaderOptions applies the Python defaults (principal_kind="user")
// for the three required positional arguments.
func NewContextHeaderOptions(requestID, workspaceID, principalID string) ContextHeaderOptions {
	return ContextHeaderOptions{
		RequestID:     requestID,
		WorkspaceID:   workspaceID,
		PrincipalID:   principalID,
		PrincipalKind: DefaultPrincipalKind,
	}
}

// ContextHeaders mirrors context_headers: five always-present headers plus the
// optional Run/ParentRun/Deadline/Idempotency keys only when truthy.
//
// X-Scopes is `",".join(sorted(scopes or []))`: nil and empty scopes both yield
// "", duplicates are preserved, and the sort is Python's code-point order
// (UTF-8 byte order, so sort.Strings is equivalent).
//
// Go maps are unordered; the Python dict's insertion order is not observable in
// HTTP headers, so this returns a map (pins compare it canonically).
func ContextHeaders(opts ContextHeaderOptions) map[string]string {
	scopes := append([]string(nil), opts.Scopes...)
	sort.Strings(scopes)
	headers := map[string]string{
		"X-Request-ID":     opts.RequestID,
		"X-Workspace-ID":   opts.WorkspaceID,
		"X-Principal-ID":   opts.PrincipalID,
		"X-Principal-Kind": opts.PrincipalKind,
		"X-Scopes":         strings.Join(scopes, ","),
	}
	if opts.RunID != "" {
		headers["X-Run-ID"] = opts.RunID
	}
	if opts.ParentRunID != "" {
		headers["X-Parent-Run-ID"] = opts.ParentRunID
	}
	if opts.DeadlineAt != "" {
		headers["X-Deadline-At"] = opts.DeadlineAt
	}
	if opts.IdempotencyKey != "" {
		headers["Idempotency-Key"] = opts.IdempotencyKey
	}
	return headers
}
