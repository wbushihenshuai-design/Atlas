package runclients

// Base URLs, owner paths and the transport policy decision
// (services/run/clients.py base_url/path f-strings and build_transport).

import "strings"

// Owner paths, verbatim from clients.py and the run config defaults.
const (
	// ModelCatalogPath mirrors ModelClient(catalog_path="/api/v1/models").
	ModelCatalogPath = "/api/v1/models"
	// ModelGeneratePath mirrors ModelClient(generate_path="/api/v1/chat/stream"):
	// the M1 surface of the running model service.
	ModelGeneratePath = "/api/v1/chat/stream"
	// ModelContractGeneratePath is the frozen contract surface; contract mode is
	// selected purely by the "model:generate" substring (see ContractMode).
	ModelContractGeneratePath = "/internal/v1/model:generate"
	// DefaultModelProvider mirrors ModelClient(provider="model-service").
	DefaultModelProvider = "model-service"
	// DefaultTimeoutMs mirrors BaseClient(timeout_ms=30_000); the timeout MATH is
	// owned by internal/runbudget and only consumed through StreamDeadline.
	DefaultTimeoutMs = 30_000

	ToolsListPath         = "/internal/v1/tools"
	ToolsExecutePath      = "/internal/v1/tools:execute"
	ToolCallsPath         = "/internal/v1/tool-calls/"
	ToolCancelSuffix      = "/cancel"
	ToolApprovalsPath     = "/api/v1/tool-approvals/"
	MemoriesSearchPath    = "/internal/v1/memories:search"
	EmbeddingProfilesPath = "/internal/v1/embedding-profiles"
)

// NormalizeBaseURL mirrors `self.base_url = base_url.rstrip("/")`: ALL trailing
// slashes are removed (Python rstrip is a character-set strip, not a suffix
// strip), so "http://h/v1////" becomes "http://h/v1" and "////" becomes "".
func NormalizeBaseURL(baseURL string) string {
	return strings.TrimRight(baseURL, "/")
}

// JoinURL mirrors `f"{self.base_url}{path}"` with the base already normalized:
// the path is concatenated VERBATIM (no slash insertion, no escaping), so a
// trailing slash in the path survives and an empty path yields the base URL.
func JoinURL(baseURL, path string) string {
	return NormalizeBaseURL(baseURL) + path
}

// ToolCallPath mirrors `f"/internal/v1/tool-calls/{call_id}"`.
func ToolCallPath(callID string) string {
	return ToolCallsPath + callID
}

// ToolCallCancelPath mirrors `f"/internal/v1/tool-calls/{call_id}/cancel"`.
func ToolCallCancelPath(callID string) string {
	return ToolCallsPath + callID + ToolCancelSuffix
}

// ToolApprovalPath mirrors `f"/api/v1/tool-approvals/{approval_id}"`.
func ToolApprovalPath(approvalID string) string {
	return ToolApprovalsPath + approvalID
}

// TransportPolicy is the pure decision of build_transport.
type TransportPolicy struct {
	// Injected: the factory returned a transport, which is used UNCHANGED; the
	// remaining fields describe only the default transport.
	Injected bool
	// ConnectRetries mirrors retries=2: CONNECT-ESTABLISHMENT retries only, so a
	// sent side effect is never replayed by the transport layer.
	ConnectRetries int
	// VerifySharedSSL mirrors verify=SSL_CONTEXT (one module-level context; a
	// per-client TLS init costs ~1.1s on Windows).
	VerifySharedSSL bool
	// TrustEnv mirrors trust_env=False: system/Clash proxies must never reroute
	// loopback service calls.
	TrustEnv bool
}

// ChooseTransport mirrors build_transport(transport_factory, url): the injected
// transport wins when the factory returns non-nil; otherwise the default
// transport is used with the shared SSL context, 2 connect retries and
// trust_env disabled.
func ChooseTransport(injected bool) TransportPolicy {
	if injected {
		return TransportPolicy{Injected: true}
	}
	return TransportPolicy{
		ConnectRetries:  2,
		VerifySharedSSL: true,
		TrustEnv:        false,
	}
}
