// Package modelcatalog is the Go port of the pure model-catalog projection
// logic in the services/model owner (gateway.py + service.py), reusing
// internal/modelroute's ProviderConfig as the single source of truth for the
// frozen provider configuration struct.
//
// Mirrored Python behaviours (every pinned value comes from running the REAL
// owner through testdata/probe_modelcatalog.py; see modelcatalog_test.go):
//
//   - gateway.py ProviderConfig.public_dict(): provider_id / base_url / model /
//     reasoning_effort / has_key=bool(api_key); timeout_sec is intentionally not
//     exposed and the API key value NEVER appears (has_key only).
//   - service.py create_app's /api/v1/provider and /health/ready projections
//     (status "ok" iff the configured model string is truthy, i.e. non-empty —
//     " " is "ok").
//   - gateway.py ModelGateway.list_models(): the `base_url.rstrip('/')` +
//     "/models" URL, the Bearer header only when api_key is truthy, the
//     non-200 ModelGatewayError text/status_code/body (body truncated to 2000
//     CODE POINTS, Python str slicing), and the id filter
//     `[item["id"] for item in payload.get("data", []) if item.get("id")]`
//     including its quirks: truthiness filtering (id ""/0/false/null/[]/{} are
//     dropped, duplicates preserved, non-string ids such as 5 or {"k":1} pass
//     through unchanged), Mapping-only items and the uncaught Python exceptions
//     for malformed upstream payloads (AttributeError/TypeError).
//   - service.py /api/v1/models envelope: `{"data": [{"id": model} ...]}`.
//
// Additive extension (no Python counterpart — contracts/ADDITIVE-WAVE1.md §5
// adjudicates "契约赢", Wave 2 补齐): ModelCatalogEntry / CatalogEnvelope
// project the full catalog entry consumed by web/src/api/normalize.ts
// normalizeModelCatalog + web/src/api/types.ts ModelCatalogEntry
// (name, provider, display_name, context_window, max_output_tokens,
// reasoning_efforts, capabilities, available). Its shape is pinned from those
// TypeScript declarations, NOT from Python; unknown metadata is honestly empty
// (0/[]/true) exactly like the UI normalizer, never fabricated. The minimal
// `{"id": …}` shape stays the first-class envelope, so this projection is
// strictly additive over the current owner response.
//
// Known divergences (documented, not silently "fixed"):
//   - modelroute.ProviderConfig.ReasoningEffort "" mirrors BOTH Python None and
//     "" (the same convention as internal/modelroute), so ProviderPublic emits
//     JSON null for "". The empty-string public_dict value is unreachable
//     through the real construction path: provider_from_env() normalizes
//     `os.environ.get(...) or None`.
//   - provider_from_env() is env/IO and stays with the Python owner; pass the
//     ProviderConfig in. httpx transport, per-request clients and retry/failover
//     are likewise out of scope: the caller performs the HTTP GET and passes the
//     status text + decoded JSON payload to DiscoverModels.
//   - Decoded JSON numbers are float64 in Go; Python's response.json() yields
//     int for integral JSON numbers. Ids therefore keep the value (5 vs 5.0 is
//     unobservable once JSON-encoded) and the Python type NAME used in uncaught
//     exception text is recovered from the value (integral float64 → "int").
//   - AttributeError/TypeError texts for payloads that are not JSON-derived Go
//     types name the Go type instead of a Python one; JSON-derived inputs
//     (nil/bool/number/string/list/dict) are pinned exactly.
package modelcatalog

import (
	"fmt"
	"strings"
	"unicode/utf8"

	"atlas/internal/modelroute"
)

// maxErrorBody mirrors openai_stream.ModelGatewayError's `self.body = body[:2000]`
// (Python str slicing counts code points, not bytes).
const maxErrorBody = 2000

// DiscoveryError mirrors services/model/openai_stream.py ModelGatewayError as
// raised by list_models on a non-200 discovery response. It carries no contract
// error code: Python surfaces it as an uncaught runtime error on /api/v1/models.
type DiscoveryError struct {
	Message    string
	StatusCode int
	Body       string
}

func (e *DiscoveryError) Error() string { return e.Message }

// ModelsURL mirrors f"{config.base_url.rstrip('/')}/models".
func ModelsURL(config modelroute.ProviderConfig) string {
	return strings.TrimRight(config.BaseURL, "/") + "/models"
}

// ModelsHeaders mirrors list_models' header construction: the Bearer header
// only when api_key is truthy (non-empty); an empty map otherwise.
func ModelsHeaders(config modelroute.ProviderConfig) map[string]string {
	if config.APIKey == "" {
		return map[string]string{}
	}
	return map[string]string{"Authorization": "Bearer " + config.APIKey}
}

// ProviderPublic mirrors ProviderConfig.public_dict(): the API key VALUE never
// appears, only its presence (has_key). timeout_sec is not exposed.
// ReasoningEffort "" ≙ Python None (see package docs).
func ProviderPublic(config modelroute.ProviderConfig) map[string]any {
	var effort any
	if config.ReasoningEffort != "" {
		effort = config.ReasoningEffort
	}
	return map[string]any{
		"provider_id":      config.ProviderID,
		"base_url":         config.BaseURL,
		"model":            config.Model,
		"reasoning_effort": effort,
		"has_key":          config.APIKey != "",
	}
}

// ReadyStatus mirrors create_app's /health/ready:
// {"status": "ok" if config.model else "not_configured", "service": "model",
// "provider": config.public_dict()}. Any non-empty model string (including
// whitespace) is configured.
func ReadyStatus(config modelroute.ProviderConfig) map[string]any {
	status := "not_configured"
	if config.Model != "" {
		status = "ok"
	}
	return map[string]any{
		"status":   status,
		"service":  "model",
		"provider": ProviderPublic(config),
	}
}

// ModelIDs mirrors list_models' pure payload projection
// `[item["id"] for item in payload.get("data", []) if item.get("id")]`.
//
// payload is a decoded JSON value (nil/bool/float64/string/[]any/map[string]any).
// Python quirks reproduced: only Mapping items are accepted (a list/str/number
// item raises AttributeError), a non-Mapping payload raises AttributeError, and
// a present-but-non-iterable `data` raises TypeError; iterating a dict `data`
// walks its keys (so a non-empty dict raises on the first key, an empty one
// yields no ids) and iterating a string walks its characters. Malformed
// payloads are uncaught in Python (HTTP 500), so they are returned as plain Go
// errors carrying the exact Python exception text.
func ModelIDs(payload any) ([]any, error) {
	object, ok := payload.(map[string]any)
	if !ok {
		return nil, fmt.Errorf("AttributeError: '%s' object has no attribute 'get'", pyTypeName(payload))
	}
	ids := []any{}
	data, present := object["data"]
	if !present {
		return ids, nil
	}
	items, err := iterate(data)
	if err != nil {
		return nil, err
	}
	for _, item := range items {
		entry, ok := item.(map[string]any)
		if !ok {
			return nil, fmt.Errorf("AttributeError: '%s' object has no attribute 'get'", pyTypeName(item))
		}
		id, present := entry["id"]
		if !present {
			continue // item.get("id") → None → falsy
		}
		if pyTruthy(id) {
			ids = append(ids, id)
		}
	}
	return ids, nil
}

// DiscoverModels mirrors the full list_models decision: the non-200 failure
// (ModelGatewayError with truncated body) then the id projection. The caller
// performs the HTTP GET with ModelsURL/ModelsHeaders.
func DiscoverModels(status int, text string, payload any) ([]any, error) {
	if status != 200 {
		return nil, &DiscoveryError{
			Message:    fmt.Sprintf("Model discovery failed with HTTP %d", status),
			StatusCode: status,
			Body:       truncateRunes(text, maxErrorBody),
		}
	}
	return ModelIDs(payload)
}

// ModelsEnvelope mirrors create_app's /api/v1/models response body:
// {"data": [{"id": model} for model in await model_gateway.list_models(config)]}.
// Ids of any JSON type pass through unchanged (Python does not coerce them).
func ModelsEnvelope(ids []any) map[string]any {
	data := make([]any, 0, len(ids))
	for _, id := range ids {
		data = append(data, map[string]any{"id": id})
	}
	return map[string]any{"data": data}
}

// EntryMeta is the optional per-model capability/limit metadata merged into the
// additive catalog entry. There is no Python counterpart: the upstream OpenAI
// `/models` shape exposes ids only, so the caller supplies whatever a static
// registry or a richer upstream reveals. Absent values stay honestly empty.
type EntryMeta struct {
	DisplayName      string
	ContextWindow    int64
	MaxOutputTokens  int64
	ReasoningEfforts []string
	Capabilities     []string
	Available        *bool
}

// Reasoning-effort and capability vocabularies of the frozen UI contract
// (web/src/api/types.ts). Values outside these sets are filtered out exactly
// like normalizeModelCatalog's .filter() — never coerced or invented.
var (
	entryEfforts      = []string{"minimal", "low", "medium", "high"}
	entryCapabilities = []string{"text", "tools", "vision", "reasoning"}
)

// CatalogEntries is the ADDITIVE ModelCatalogEntry projection (Wave 2
// "contract wins"): for each discovered id it emits the minimal {"id": id}
// shape plus the contract entry fields. Non-string ids keep only the minimal
// {"id": id} shape (the UI normalizer needs a string name and drops them, so
// inventing a name would fabricate identity). provider falls back to "unknown"
// like the UI normalizer; display_name falls back to name; unknown
// capabilities/limits are 0/[]; available defaults to true.
func CatalogEntries(ids []any, providerID string, meta map[string]EntryMeta) []any {
	provider := providerID
	if provider == "" {
		provider = "unknown"
	}
	entries := make([]any, 0, len(ids))
	for _, id := range ids {
		name, ok := id.(string)
		if !ok {
			entries = append(entries, map[string]any{"id": id})
			continue
		}
		m := meta[name]
		displayName := m.DisplayName
		if displayName == "" {
			displayName = name
		}
		available := true
		if m.Available != nil {
			available = *m.Available
		}
		entries = append(entries, map[string]any{
			"id":                id,
			"name":              name,
			"provider":          provider,
			"display_name":      displayName,
			"context_window":    m.ContextWindow,
			"max_output_tokens": m.MaxOutputTokens,
			"reasoning_efforts": filterVocabulary(m.ReasoningEfforts, entryEfforts),
			"capabilities":      filterVocabulary(m.Capabilities, entryCapabilities),
			"available":         available,
		})
	}
	return entries
}

// CatalogEnvelope wraps the additive entries in the same {"data": [...]}
// envelope as ModelsEnvelope, so a catalog projection stays drop-in compatible.
func CatalogEnvelope(ids []any, providerID string, meta map[string]EntryMeta) map[string]any {
	return map[string]any{"data": CatalogEntries(ids, providerID, meta)}
}

// ---- helpers ----

// filterVocabulary keeps the values in `allowed` (input order preserved, no
// dedupe — normalizeModelCatalog's .filter() semantics). The result is a fresh,
// non-nil slice so it JSON-encodes as [] like the UI's empty array.
func filterVocabulary(values, allowed []string) []string {
	out := make([]string, 0, len(values))
	for _, v := range values {
		for _, a := range allowed {
			if v == a {
				out = append(out, v)
				break
			}
		}
	}
	return out
}

// iterate mirrors Python iteration over a decoded JSON value: arrays and (for
// dicts) their keys are iterable, strings iterate by code point, everything
// else raises TypeError with the Python type name.
func iterate(value any) ([]any, error) {
	switch x := value.(type) {
	case []any:
		return x, nil
	case map[string]any:
		keys := make([]any, 0, len(x))
		for k := range x {
			keys = append(keys, k)
		}
		return keys, nil
	case string:
		runes := []rune(x)
		chars := make([]any, 0, len(runes))
		for _, r := range runes {
			chars = append(chars, string(r))
		}
		return chars, nil
	default:
		return nil, fmt.Errorf("TypeError: '%s' object is not iterable", pyTypeName(value))
	}
}

// pyTruthy mirrors Python bool() for JSON-derived values (NaN is truthy; an
// empty dict/list is falsy).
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
	case []any:
		return len(x) > 0
	case map[string]any:
		return len(x) > 0
	default:
		return true
	}
}

// pyTypeName maps a JSON-derived Go value to the Python type name used in
// CPython exception text. Integral float64 values are reported as "int"
// because Python's json decoder produces int for integral JSON numbers.
func pyTypeName(v any) string {
	switch x := v.(type) {
	case nil:
		return "NoneType"
	case bool:
		return "bool"
	case string:
		return "str"
	case float64:
		if x == float64(int64(x)) {
			return "int"
		}
		return "float"
	case []any:
		return "list"
	case map[string]any:
		return "dict"
	default:
		return fmt.Sprintf("%T", v)
	}
}

// truncateRunes mirrors Python str slicing to max code points.
func truncateRunes(s string, max int) string {
	if utf8.RuneCountInString(s) <= max {
		return s
	}
	count := 0
	for i := range s {
		if count == max {
			return s[:i]
		}
		count++
	}
	return s
}
