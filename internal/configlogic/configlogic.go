// Package configlogic is the Go port of the gateway configuration PURE logic in
// services/gateway/config.py:
//
//   - the frozen GatewayConfig dataclass (field order, defaults, scopes tuple,
//     DEFAULT_FEATURE_FLAGS order) and its __post_init__ validation rules;
//   - _parse_bool / _parse_int / _parse_float (CPython str()/strip()/lower()
//     semantics, the three exact ValueError texts and {value!r} reprs);
//   - GatewayConfig.from_env precedence (dataclass defaults < JSON config file
//     (ATLAS_GATEWAY_CONFIG) < ATLAS_GATEWAY_<FIELD> environment variables <
//     explicit overrides), the unknown-key rejection (sorted, deduped, both the
//     file/override key and the raw environment variable names), scopes
//     coercion (the str branch drops empty items, the list branch keeps them)
//     and feature_flags parsing (a JSON string is json.loads'd first; every
//     value must be a bool, so 1/1.0/null are rejected);
//   - token_configured / wecom_configured / upstreams() / public_dict()
//     projections, including the deliberate exclusions (the bearer token, the
//     skills/voice upstreams, ui_path) and sorted(self.upstreams()).
//
// Only pure logic is ported. Reading the JSON config file is injected as a
// ReadFileFunc (no real filesystem access in this package); the bearer token is
// never logged or projected. Process startup, os.environ and the FastAPI mount
// stay with the caller.
//
// Projections are returned as ordered Values (Python dict insertion order) so a
// caller can serialize public_dict() byte-compatibly; token/absolute host paths
// never appear.
//
// Known divergences (documented, not silently "fixed"):
//   - ui_path: Python defaults to <repo>/ui.html (an absolute host path computed
//     from __file__); Go has no repo-root discovery, so DefaultUIPath is the
//     repo-relative "ui.html" and deployments supply the real path through the
//     config file / overrides. public_dict excludes it either way.
//   - int/float string parsing accepts ASCII digits with PEP-515 underscores
//     between digits; CPython additionally accepts Unicode decimal digits and
//     arbitrarily large ints (Go is limited to int64).
//   - str.lower() is Go strings.ToLower (simple per-rune mapping): identical for
//     the ASCII flag vocabulary; CPython's full mapping (e.g. U+0130 -> "i̇")
//     differs for exotic input.
//   - a non-iterable scopes value raises CPython TypeError; Go returns an error
//     with its own text (the type name is not a frozen contract string).
//   - feature_flags accepts Values (ordered), Go maps (sorted, documented
//     fallback), map[string]bool and FeatureFlags in addition to the Python dict
//     domain; a JSON string is decoded exactly like json.loads.
//   - the ATLAS_GATEWAY_CONFIG unreadable message keeps the Python prefix but the
//     CPython OSError/JSONDecodeError text is platform- and version-specific.
package configlogic

import (
	"fmt"
	"sort"
	"strings"
)

// Frozen service identity and single-tenant defaults (services/gateway/config.py).
const (
	ServiceName    = "gateway"
	ServiceVersion = "0.1.0"
	SchemaVersion  = "1"

	DefaultWorkspaceID = "ws_019b0000-0000-7000-8000-000000000002"
	DefaultPrincipalID = "usr_019b0000-0000-7000-8000-000000000005"

	// DefaultUIPath is the repo-relative ui.html (see the package doc: Python
	// computes an absolute path from __file__).
	DefaultUIPath = "ui.html"

	// EnvPrefix prefixes every ATLAS_GATEWAY_<FIELD> environment override.
	EnvPrefix = "ATLAS_GATEWAY_"
	// EnvConfigPathKey points at the optional JSON config file.
	EnvConfigPathKey = "ATLAS_GATEWAY_CONFIG"
)

// Field is one key/value pair of an ordered projection (Python dict order).
type Field struct {
	Key   string
	Value any
}

// Values is an insertion-ordered key→value mapping (a Python dict). It carries
// the from_env precedence chain and the ordered projections.
type Values []Field

// Get returns the value stored under key.
func (v Values) Get(key string) (any, bool) {
	for _, field := range v {
		if field.Key == key {
			return field.Value, true
		}
	}
	return nil, false
}

// Set returns a copy with key set: an existing key keeps its position (Python
// dict update), a new key is appended.
func (v Values) Set(key string, value any) Values {
	out := make(Values, len(v), len(v)+1)
	copy(out, v)
	for i := range out {
		if out[i].Key == key {
			out[i].Value = value
			return out
		}
	}
	return append(out, Field{Key: key, Value: value})
}

// Keys lists the keys in order.
func (v Values) Keys() []string {
	out := make([]string, len(v))
	for i, field := range v {
		out[i] = field.Key
	}
	return out
}

// ValuesFromMap builds Values from a map with sorted keys (Go maps have no
// insertion order; Python callers keep dict order — use Values when it matters).
func ValuesFromMap(m map[string]any) Values {
	keys := make([]string, 0, len(m))
	for key := range m {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	out := make(Values, 0, len(m))
	for _, key := range keys {
		out = append(out, Field{Key: key, Value: m[key]})
	}
	return out
}

// FeatureFlags mirrors the frozen dict[str, bool] while preserving insertion
// order (public_dict copies it verbatim, so the order is part of the response).
type FeatureFlags struct {
	order  []string
	values map[string]bool
}

// NewFeatureFlags builds an ordered set from alternating name/value pairs.
func NewFeatureFlags(pairs ...any) FeatureFlags {
	if len(pairs)%2 != 0 {
		panic("NewFeatureFlags: odd number of arguments")
	}
	flags := FeatureFlags{values: map[string]bool{}}
	for i := 0; i < len(pairs); i += 2 {
		name := pairs[i].(string)
		flags.Set(name, pairs[i+1].(bool))
	}
	return flags
}

// Set adds or updates a flag; an existing flag keeps its position.
func (f *FeatureFlags) Set(name string, value bool) {
	if f.values == nil {
		f.values = map[string]bool{}
	}
	if _, ok := f.values[name]; !ok {
		f.order = append(f.order, name)
	}
	f.values[name] = value
}

// Get returns the flag value.
func (f FeatureFlags) Get(name string) (bool, bool) {
	value, ok := f.values[name]
	return value, ok
}

// Names lists the flag names in insertion order.
func (f FeatureFlags) Names() []string {
	out := make([]string, len(f.order))
	copy(out, f.order)
	return out
}

// Len returns the number of flags.
func (f FeatureFlags) Len() int { return len(f.order) }

// All returns the ordered name/value projection.
func (f FeatureFlags) All() Values {
	out := make(Values, 0, len(f.order))
	for _, name := range f.order {
		out = append(out, Field{Key: name, Value: f.values[name]})
	}
	return out
}

// Clone returns a deep copy.
func (f FeatureFlags) Clone() FeatureFlags {
	out := FeatureFlags{order: f.Names(), values: make(map[string]bool, len(f.values))}
	for name, value := range f.values {
		out.values[name] = value
	}
	return out
}

// Equal compares the value sets (Python dict equality ignores order).
func (f FeatureFlags) Equal(other FeatureFlags) bool {
	if len(f.values) != len(other.values) {
		return false
	}
	for name, value := range f.values {
		if other.values[name] != value {
			return false
		}
	}
	return true
}

// DefaultFeatureFlags returns DEFAULT_FEATURE_FLAGS in Python source order:
// reasoning.raw_internal, voice.realtime, desktop.control (all false; raw
// reasoning stays internal — open question #3).
func DefaultFeatureFlags() FeatureFlags {
	return NewFeatureFlags(
		"reasoning.raw_internal", false,
		"voice.realtime", false,
		"desktop.control", false,
	)
}

// DefaultScopes returns DEFAULT_SCOPES in order (reasoning:read is deliberately
// absent: raw reasoning stays internal).
func DefaultScopes() []string {
	return []string{
		"run:write", "run:read", "tools:execute", "memory:read", "memory:write",
		"artifacts:read", "artifacts:write", "approval:write",
	}
}

// Config mirrors the frozen GatewayConfig dataclass. Token is never part of any
// projection and must stay in the environment (credentials red line).
type Config struct {
	Token               string
	WorkspaceID         string
	PrincipalID         string
	Scopes              []string
	AllowLoopback       bool
	TrustProxyHeaders   bool
	LegacyURL           string
	RunURL              string
	ModelURL            string
	ToolsURL            string
	MemoryURL           string
	ArtifactsURL        string
	SkillsURL           string
	VoiceURL            string
	ModelCatalogPath    string
	UpstreamTimeoutMS   int64
	ReadyTimeoutMS      int64
	RateCapacity        float64
	RateRefillPerSec    float64
	IdempotencyTTLSec   int64
	ReplayWindowSeconds int64
	ReplayCapacity      int64
	LegacyToolsEnabled  bool
	LegacySessionsV1    bool
	WecomToken          string
	WecomEncodingAESKey string
	WecomCorpID         string
	UIPath              string
	FeatureFlags        FeatureFlags
}

// fieldNames is the GatewayConfig dataclass field order (env scan order).
var fieldNames = []string{
	"token", "workspace_id", "principal_id", "scopes", "allow_loopback",
	"trust_proxy_headers", "legacy_url", "run_url", "model_url", "tools_url",
	"memory_url", "artifacts_url", "skills_url", "voice_url", "model_catalog_path",
	"upstream_timeout_ms", "ready_timeout_ms", "rate_capacity", "rate_refill_per_sec",
	"idempotency_ttl_sec", "replay_window_seconds", "replay_capacity",
	"legacy_tools_enabled", "legacy_sessions_v1", "wecom_token",
	"wecom_encoding_aes_key", "wecom_corp_id", "ui_path", "feature_flags",
}

// DefaultConfig returns the frozen dataclass defaults.
func DefaultConfig() Config {
	return Config{
		Token:               "",
		WorkspaceID:         DefaultWorkspaceID,
		PrincipalID:         DefaultPrincipalID,
		Scopes:              DefaultScopes(),
		AllowLoopback:       true,
		TrustProxyHeaders:   false,
		LegacyURL:           "http://127.0.0.1:8100",
		RunURL:              "http://127.0.0.1:8102",
		ModelURL:            "http://127.0.0.1:8111",
		ToolsURL:            "http://127.0.0.1:8103",
		MemoryURL:           "http://127.0.0.1:8104",
		ArtifactsURL:        "http://127.0.0.1:8105",
		SkillsURL:           "",
		VoiceURL:            "",
		ModelCatalogPath:    "/internal/v1/models",
		UpstreamTimeoutMS:   30_000,
		ReadyTimeoutMS:      500,
		RateCapacity:        60.0,
		RateRefillPerSec:    30.0,
		IdempotencyTTLSec:   86_400,
		ReplayWindowSeconds: 3_600,
		ReplayCapacity:      10_000,
		LegacyToolsEnabled:  true,
		LegacySessionsV1:    false,
		WecomToken:          "",
		WecomEncodingAESKey: "",
		WecomCorpID:         "",
		UIPath:              DefaultUIPath,
		FeatureFlags:        DefaultFeatureFlags(),
	}
}

// Validate mirrors GatewayConfig.__post_init__ (first failing rule wins):
//
//	timeout values must be positive milliseconds
//	ready_timeout_ms must be <= 500 (contract: dependency checks <= 500ms)
//	rate_capacity must be >= 1 and rate_refill_per_sec > 0
//
// NaN comparisons are false in Go exactly like Python: NaN rate values pass both
// rate checks (pinned, not "fixed").
func Validate(config Config) error {
	if config.UpstreamTimeoutMS < 1 || config.ReadyTimeoutMS < 1 {
		return fmt.Errorf("timeout values must be positive milliseconds")
	}
	if config.ReadyTimeoutMS > 500 {
		return fmt.Errorf("ready_timeout_ms must be <= 500 (contract: dependency checks <= 500ms)")
	}
	if config.RateCapacity < 1 || config.RateRefillPerSec <= 0 {
		return fmt.Errorf("rate_capacity must be >= 1 and rate_refill_per_sec > 0")
	}
	return nil
}

// NewConfig validates and returns the config (the dataclass constructor analogue:
// Go cannot enforce validation at struct construction, so every entry point that
// builds a Config from untrusted input must call this).
func NewConfig(config Config) (Config, error) {
	if err := Validate(config); err != nil {
		return Config{}, err
	}
	return config, nil
}

// TokenConfigured mirrors bool(self.token).
func (c Config) TokenConfigured() bool { return c.Token != "" }

// WeComConfigured mirrors bool(token and key and corp_id): all three must be set
// before the webhook router is mounted.
func (c Config) WeComConfigured() bool {
	return c.WecomToken != "" && c.WecomEncodingAESKey != "" && c.WecomCorpID != ""
}

// Upstreams mirrors upstreams(): the configured (non-empty) upstream base URLs in
// Python dict order with trailing slashes stripped. skills_url/voice_url are
// deliberately absent (the frozen ready/status health contract keeps its exact
// upstream set).
func (c Config) Upstreams() Values {
	pairs := Values{
		{Key: "legacy", Value: c.LegacyURL},
		{Key: "run", Value: c.RunURL},
		{Key: "model", Value: c.ModelURL},
		{Key: "tools", Value: c.ToolsURL},
		{Key: "memory", Value: c.MemoryURL},
		{Key: "artifacts", Value: c.ArtifactsURL},
	}
	out := make(Values, 0, len(pairs))
	for _, field := range pairs {
		url, _ := field.Value.(string)
		if url == "" {
			continue
		}
		out = append(out, Field{Key: field.Key, Value: strings.TrimRight(url, "/")})
	}
	return out
}

// SortedUpstreamNames mirrors sorted(self.upstreams()).
func (c Config) SortedUpstreamNames() []string {
	names := make([]string, 0, 6)
	for _, field := range c.Upstreams() {
		names = append(names, field.Key)
	}
	sort.Strings(names)
	return names
}

// PublicDict mirrors public_dict(): the authenticated status projection in
// Python dict order. It never contains the token, SecretRef material or absolute
// host paths.
func (c Config) PublicDict() Values {
	return Values{
		{Key: "service", Value: ServiceName},
		{Key: "version", Value: ServiceVersion},
		{Key: "schema_version", Value: SchemaVersion},
		{Key: "workspace_id", Value: c.WorkspaceID},
		{Key: "allow_loopback", Value: c.AllowLoopback},
		{Key: "token_configured", Value: c.TokenConfigured()},
		{Key: "legacy_tools_enabled", Value: c.LegacyToolsEnabled},
		{Key: "rate_capacity", Value: c.RateCapacity},
		{Key: "rate_refill_per_sec", Value: c.RateRefillPerSec},
		{Key: "replay_window_seconds", Value: c.ReplayWindowSeconds},
		{Key: "replay_capacity", Value: c.ReplayCapacity},
		{Key: "feature_flags", Value: c.FeatureFlags.All()},
		{Key: "upstreams", Value: c.SortedUpstreamNames()},
	}
}

// FieldNames exposes the dataclass field order (env scan / override validation).
func FieldNames() []string {
	out := make([]string, len(fieldNames))
	copy(out, fieldNames)
	return out
}
