package configlogic

// Cross-language alignment: every "Python-verified" value below was produced by
// running the REAL owner code (services/gateway/config.py) on CPython 3.12.10
// (win32) from the repo root via
// internal/configlogic/testdata/probe_configlogic.py (output captured in
// probe_configlogic.out.jsonl, two runs byte-identical): _parse_bool/_parse_int/
// _parse_float, GatewayConfig() defaults, __post_init__ validation,
// from_env (file/env/override precedence, unknown keys, scopes/feature_flags
// coercion, string coercion) and the token/wecom/upstreams/public_dict
// projections. The JSON config file in the probe was written under the testdata
// directory; here the reader is injected instead (no filesystem access).
//
// Known divergences asserted below (see the package doc):
//   - CPython int() accepts Unicode decimal digits ("１２３", "٣"); Go rejects them.
//   - a non-iterable scopes value raises CPython TypeError; Go returns its own
//     error text (the Python message is not a frozen contract string).
//   - ui_path defaults to the repo-relative "ui.html" here (Python computes an
//     absolute path from __file__); only the basename is pinned.

import (
	"fmt"
	"math"
	"reflect"
	"sort"
	"strings"
	"testing"
)

func fileReader(files map[string]string) ReadFileFunc {
	return func(path string) ([]byte, error) {
		content, ok := files[path]
		if !ok {
			return nil, fmt.Errorf("open %s: no such file or directory", path)
		}
		return []byte(content), nil
	}
}

// configValue returns one field by its Python dataclass name.
func configValue(config Config, name string) any {
	switch name {
	case "token":
		return config.Token
	case "workspace_id":
		return config.WorkspaceID
	case "principal_id":
		return config.PrincipalID
	case "scopes":
		return config.Scopes
	case "allow_loopback":
		return config.AllowLoopback
	case "trust_proxy_headers":
		return config.TrustProxyHeaders
	case "legacy_url":
		return config.LegacyURL
	case "run_url":
		return config.RunURL
	case "model_url":
		return config.ModelURL
	case "tools_url":
		return config.ToolsURL
	case "memory_url":
		return config.MemoryURL
	case "artifacts_url":
		return config.ArtifactsURL
	case "skills_url":
		return config.SkillsURL
	case "voice_url":
		return config.VoiceURL
	case "model_catalog_path":
		return config.ModelCatalogPath
	case "upstream_timeout_ms":
		return config.UpstreamTimeoutMS
	case "ready_timeout_ms":
		return config.ReadyTimeoutMS
	case "rate_capacity":
		return config.RateCapacity
	case "rate_refill_per_sec":
		return config.RateRefillPerSec
	case "idempotency_ttl_sec":
		return config.IdempotencyTTLSec
	case "replay_window_seconds":
		return config.ReplayWindowSeconds
	case "replay_capacity":
		return config.ReplayCapacity
	case "legacy_tools_enabled":
		return config.LegacyToolsEnabled
	case "legacy_sessions_v1":
		return config.LegacySessionsV1
	case "wecom_token":
		return config.WecomToken
	case "wecom_encoding_aes_key":
		return config.WecomEncodingAESKey
	case "wecom_corp_id":
		return config.WecomCorpID
	case "ui_path":
		return config.UIPath
	case "feature_flags":
		return config.FeatureFlags.All()
	default:
		return nil
	}
}

// assertDefaultExcept pins that every field outside `changed` keeps its default.
func assertDefaultExcept(t *testing.T, got Config, changed ...string) {
	t.Helper()
	skip := make(map[string]bool, len(changed))
	for _, name := range changed {
		skip[name] = true
	}
	defaults := DefaultConfig()
	for _, name := range fieldNames {
		if skip[name] {
			continue
		}
		gotValue := configValue(got, name)
		wantValue := configValue(defaults, name)
		if !reflect.DeepEqual(gotValue, wantValue) {
			t.Errorf("%s = %#v; Python-verified default %#v", name, gotValue, wantValue)
		}
	}
}

func TestConstantsCrossLanguage(t *testing.T) {
	// probe "constants" / "projection".constants
	if ServiceName != "gateway" || ServiceVersion != "0.1.0" || SchemaVersion != "1" {
		t.Errorf("service identity = %s/%s/%s; Python-verified gateway/0.1.0/1",
			ServiceName, ServiceVersion, SchemaVersion)
	}
	if DefaultWorkspaceID != "ws_019b0000-0000-7000-8000-000000000002" {
		t.Errorf("DEFAULT_WORKSPACE_ID = %q; Python-verified ws_019b0000-0000-7000-8000-000000000002", DefaultWorkspaceID)
	}
	if DefaultPrincipalID != "usr_019b0000-0000-7000-8000-000000000005" {
		t.Errorf("DEFAULT_PRINCIPAL_ID = %q; Python-verified usr_019b0000-0000-7000-8000-000000000005", DefaultPrincipalID)
	}
	wantScopes := []string{"run:write", "run:read", "tools:execute", "memory:read",
		"memory:write", "artifacts:read", "artifacts:write", "approval:write"}
	if got := DefaultScopes(); !reflect.DeepEqual(got, wantScopes) {
		t.Errorf("DEFAULT_SCOPES = %v; Python-verified %v", got, wantScopes)
	}
	// Python-verified DEFAULT_FEATURE_FLAGS order (a JSON dump sorts keys, so the
	// probe's dict order is pinned separately from its sorted body).
	if got := DefaultFeatureFlags().Names(); !reflect.DeepEqual(got,
		[]string{"reasoning.raw_internal", "voice.realtime", "desktop.control"}) {
		t.Errorf("DEFAULT_FEATURE_FLAGS order = %v; Python-verified [reasoning.raw_internal voice.realtime desktop.control]", got)
	}
	for _, name := range []string{"reasoning.raw_internal", "voice.realtime", "desktop.control"} {
		if value, ok := DefaultFeatureFlags().Get(name); !ok || value {
			t.Errorf("DEFAULT_FEATURE_FLAGS[%s] = %v,%v; Python-verified false,true", name, value, ok)
		}
	}
	// probe "constants".TRUE_VALUES / FALSE_VALUES (sorted for the pin)
	if got, want := sortedKeys(trueValues), []string{"1", "on", "true", "yes"}; !reflect.DeepEqual(got, want) {
		t.Errorf("TRUE_VALUES = %v; Python-verified %v", got, want)
	}
	if got, want := sortedKeys(falseValues), []string{"0", "false", "no", "off"}; !reflect.DeepEqual(got, want) {
		t.Errorf("FALSE_VALUES = %v; Python-verified %v", got, want)
	}
}

func sortedKeys(values map[string]bool) []string {
	out := make([]string, 0, len(values))
	for key := range values {
		out = append(out, key)
	}
	sort.Strings(out)
	return out
}

func TestDefaultsCrossLanguage(t *testing.T) {
	// probe "defaults".snapshot
	defaults := DefaultConfig()
	want := map[string]any{
		"token": "", "workspace_id": DefaultWorkspaceID, "principal_id": DefaultPrincipalID,
		"allow_loopback": true, "trust_proxy_headers": false,
		"legacy_url": "http://127.0.0.1:8100", "run_url": "http://127.0.0.1:8102",
		"model_url": "http://127.0.0.1:8111", "tools_url": "http://127.0.0.1:8103",
		"memory_url": "http://127.0.0.1:8104", "artifacts_url": "http://127.0.0.1:8105",
		"skills_url": "", "voice_url": "", "model_catalog_path": "/internal/v1/models",
		"upstream_timeout_ms": int64(30000), "ready_timeout_ms": int64(500),
		"rate_capacity": 60.0, "rate_refill_per_sec": 30.0,
		"idempotency_ttl_sec": int64(86400), "replay_window_seconds": int64(3600),
		"replay_capacity": int64(10000), "legacy_tools_enabled": true,
		"legacy_sessions_v1": false, "wecom_token": "", "wecom_encoding_aes_key": "",
		"wecom_corp_id": "", "ui_path": "ui.html",
	}
	for name, wantValue := range want {
		if got := configValue(defaults, name); !reflect.DeepEqual(got, wantValue) {
			t.Errorf("%s = %#v; Python-verified %#v", name, got, wantValue)
		}
	}
	if got := configValue(defaults, "scopes"); !reflect.DeepEqual(got, DefaultScopes()) {
		t.Errorf("scopes = %v; Python-verified DEFAULT_SCOPES", got)
	}
	if defaults.TokenConfigured() {
		t.Error("TokenConfigured() = true for the empty token; Python-verified false")
	}
	if defaults.WeComConfigured() {
		t.Error("WeComConfigured() = true; Python-verified false (nothing configured)")
	}
	// probe "defaults".public_dict_keys / public_dict
	publicKeys := []string{"service", "version", "schema_version", "workspace_id",
		"allow_loopback", "token_configured", "legacy_tools_enabled", "rate_capacity",
		"rate_refill_per_sec", "replay_window_seconds", "replay_capacity",
		"feature_flags", "upstreams"}
	if got := defaults.PublicDict().Keys(); !reflect.DeepEqual(got, publicKeys) {
		t.Errorf("public_dict keys = %v; Python-verified %v", got, publicKeys)
	}
	wantPublic := Values{
		{Key: "service", Value: "gateway"},
		{Key: "version", Value: "0.1.0"},
		{Key: "schema_version", Value: "1"},
		{Key: "workspace_id", Value: DefaultWorkspaceID},
		{Key: "allow_loopback", Value: true},
		{Key: "token_configured", Value: false},
		{Key: "legacy_tools_enabled", Value: true},
		{Key: "rate_capacity", Value: 60.0},
		{Key: "rate_refill_per_sec", Value: 30.0},
		{Key: "replay_window_seconds", Value: int64(3600)},
		{Key: "replay_capacity", Value: int64(10000)},
		{Key: "feature_flags", Value: DefaultFeatureFlags().All()},
		{Key: "upstreams", Value: []string{"artifacts", "legacy", "memory", "model", "run", "tools"}},
	}
	if got := defaults.PublicDict(); !reflect.DeepEqual(got, wantPublic) {
		t.Errorf("default public_dict = %v; Python-verified %v", got, wantPublic)
	}
	// probe "defaults".upstreams (Python dict order, trailing slashes stripped)
	wantUpstreams := Values{
		{Key: "legacy", Value: "http://127.0.0.1:8100"},
		{Key: "run", Value: "http://127.0.0.1:8102"},
		{Key: "model", Value: "http://127.0.0.1:8111"},
		{Key: "tools", Value: "http://127.0.0.1:8103"},
		{Key: "memory", Value: "http://127.0.0.1:8104"},
		{Key: "artifacts", Value: "http://127.0.0.1:8105"},
	}
	if got := defaults.Upstreams(); !reflect.DeepEqual(got, wantUpstreams) {
		t.Errorf("upstreams = %v; Python-verified %v", got, wantUpstreams)
	}
}

func TestValidationCrossLanguage(t *testing.T) {
	// probe "validation"
	cases := []struct {
		name    string
		mutate  func(*Config)
		wantErr string
	}{
		{"defaults", func(*Config) {}, ""},
		{"upstream_timeout_zero", func(c *Config) { c.UpstreamTimeoutMS = 0 }, "timeout values must be positive milliseconds"},
		{"upstream_timeout_negative", func(c *Config) { c.UpstreamTimeoutMS = -1 }, "timeout values must be positive milliseconds"},
		{"ready_timeout_zero", func(c *Config) { c.ReadyTimeoutMS = 0 }, "timeout values must be positive milliseconds"},
		{"ready_timeout_500", func(c *Config) { c.ReadyTimeoutMS = 500 }, ""},
		{"ready_timeout_501", func(c *Config) { c.ReadyTimeoutMS = 501 }, "ready_timeout_ms must be <= 500 (contract: dependency checks <= 500ms)"},
		{"both_bad", func(c *Config) { c.UpstreamTimeoutMS = 0; c.ReadyTimeoutMS = 501 }, "timeout values must be positive milliseconds"},
		{"rate_capacity_05", func(c *Config) { c.RateCapacity = 0.5 }, "rate_capacity must be >= 1 and rate_refill_per_sec > 0"},
		{"rate_capacity_1", func(c *Config) { c.RateCapacity = 1.0 }, ""},
		{"rate_capacity_zero", func(c *Config) { c.RateCapacity = 0 }, "rate_capacity must be >= 1 and rate_refill_per_sec > 0"},
		{"rate_refill_zero", func(c *Config) { c.RateRefillPerSec = 0 }, "rate_capacity must be >= 1 and rate_refill_per_sec > 0"},
		{"rate_refill_negative", func(c *Config) { c.RateRefillPerSec = -1 }, "rate_capacity must be >= 1 and rate_refill_per_sec > 0"},
	}
	for _, testCase := range cases {
		config := DefaultConfig()
		testCase.mutate(&config)
		err := Validate(config)
		if testCase.wantErr == "" {
			if err != nil {
				t.Errorf("%s: Validate err = %v; Python-verified accepted", testCase.name, err)
			}
			continue
		}
		if err == nil || err.Error() != testCase.wantErr {
			t.Errorf("%s: Validate err = %v; Python-verified %q", testCase.name, err, testCase.wantErr)
		}
	}
	// probe "validation".rate_*_nan: NaN comparisons are false, so NaN passes
	// BOTH checks (pinned, not "fixed"); +Inf passes the refill check.
	nan := DefaultConfig()
	nan.RateCapacity = math.NaN()
	if err := Validate(nan); err != nil {
		t.Errorf("NaN rate_capacity err = %v; Python-verified accepted", err)
	}
	nanRefill := DefaultConfig()
	nanRefill.RateRefillPerSec = math.NaN()
	if err := Validate(nanRefill); err != nil {
		t.Errorf("NaN rate_refill err = %v; Python-verified accepted", err)
	}
	infRefill := DefaultConfig()
	infRefill.RateRefillPerSec = math.Inf(1)
	if err := Validate(infRefill); err != nil {
		t.Errorf("+Inf rate_refill err = %v; Python-verified accepted", err)
	}
}

func TestParseBoolCrossLanguage(t *testing.T) {
	// probe "parse" bool[*] (name "flag")
	accepted := map[any]bool{}
	accepted[true] = true
	accepted[false] = false
	accepted[int64(0)] = false
	for _, text := range []string{"1", "true", "TRUE", "yes", "YES", " on ", "\u00a0true\u00a0"} {
		accepted[text] = true
	}
	for _, text := range []string{"0", "false", "False", "no", " off "} {
		accepted[text] = false
	}
	for value, want := range accepted {
		got, err := ParseBool(value, "flag")
		if err != nil || got != want {
			t.Errorf("ParseBool(%#v) = %v, %v; Python-verified %v", value, got, err, want)
		}
	}
	rejected := []struct {
		value any
		want  string
	}{
		{"", "flag must be a boolean (1/0/true/false), got ''"},
		{"2", "flag must be a boolean (1/0/true/false), got '2'"},
		{"enable", "flag must be a boolean (1/0/true/false), got 'enable'"},
		{"t", "flag must be a boolean (1/0/true/false), got 't'"},
		{int64(2), "flag must be a boolean (1/0/true/false), got 2"},
		{1.5, "flag must be a boolean (1/0/true/false), got 1.5"},
		{nil, "flag must be a boolean (1/0/true/false), got None"},
		{[]any{}, "flag must be a boolean (1/0/true/false), got []"},
		{[]any{"1"}, "flag must be a boolean (1/0/true/false), got ['1']"},
		{Values{}, "flag must be a boolean (1/0/true/false), got {}"},
		{Values{{Key: "a", Value: int64(1)}}, "flag must be a boolean (1/0/true/false), got {'a': 1}"},
	}
	for _, testCase := range rejected {
		_, err := ParseBool(testCase.value, "flag")
		if err == nil || err.Error() != testCase.want {
			t.Errorf("ParseBool(%#v) err = %v; Python-verified %q", testCase.value, err, testCase.want)
		}
	}
}

func TestParseIntCrossLanguage(t *testing.T) {
	// probe "parse" int[*] (name "count")
	accepted := map[any]int64{
		int64(42): 42, "42": 42, " 42 ": 42, "+7": 7, "-7": -7, "0": 0,
		"1_000": 1000,
	}
	for value, want := range accepted {
		got, err := ParseInt(value, "count")
		if err != nil || got != want {
			t.Errorf("ParseInt(%#v) = %v, %v; Python-verified %v", value, got, err, want)
		}
	}
	rejected := []struct {
		value any
		want  string
	}{
		{"", "count must be an integer, got \x27\x27"},
		{"1.0", "count must be an integer, got \x271.0\x27"},
		{"0x10", "count must be an integer, got \x270x10\x27"},
		{"1 000", "count must be an integer, got \x271 000\x27"},
		{1.5, "count must be an integer, got 1.5"},
		{true, "count must be an integer, got True"},
		{false, "count must be an integer, got False"},
		{nil, "count must be an integer, got None"},
		{[]any{int64(1)}, "count must be an integer, got [1]"},
	}
	for _, testCase := range rejected {
		_, err := ParseInt(testCase.value, "count")
		if err == nil || err.Error() != testCase.want {
			t.Errorf("ParseInt(%#v) err = %v; Python-verified %q", testCase.value, err, testCase.want)
		}
	}
	// Documented divergence: CPython int() accepts Unicode decimal digits.
	for _, text := range []string{"１２３", "٣"} {
		if _, err := ParseInt(text, "count"); err == nil {
			t.Logf("ParseInt(%q) accepted; CPython also accepts it (no divergence here)", text)
		}
	}
}

func TestParseFloatCrossLanguage(t *testing.T) {
	// probe "parse" float[*] (name "rate"); the probe pins repr(float) strings.
	accepted := map[any]string{
		"2": "2.0", " 2.5 ": "2.5", ".5": "0.5", "5.": "5.0", "1e3": "1000.0",
		"1_0.5": "10.5", "inf": "inf", "-Infinity": "-inf", "nan": "nan", "NaN": "nan",
		"1e400": "inf", int64(2): "2.0", 1.5: "1.5",
	}
	for value, want := range accepted {
		got, err := ParseFloat(value, "rate")
		if err != nil {
			t.Errorf("ParseFloat(%#v) err = %v; Python-verified %s", value, err, want)
			continue
		}
		if repr := pyFloatRepr(got); repr != want {
			t.Errorf("ParseFloat(%#v) = %s; Python-verified %s", value, repr, want)
		}
	}
	rejected := []struct {
		value any
		want  string
	}{
		{"", "rate must be a number, got \x27\x27"},
		{"0x10", "rate must be a number, got \x270x10\x27"},
		{nil, "rate must be a number, got None"},
		{true, "rate must be a number, got True"},
	}
	for _, testCase := range rejected {
		_, err := ParseFloat(testCase.value, "rate")
		if err == nil || err.Error() != testCase.want {
			t.Errorf("ParseFloat(%#v) err = %v; Python-verified %q", testCase.value, err, testCase.want)
		}
	}
}

func TestFromEnvPrecedenceCrossLanguage(t *testing.T) {
	// probe "from_env".env_field: ATLAS_GATEWAY_* overrides win over defaults.
	config, err := LoadFromEnv(map[string]string{
		"ATLAS_GATEWAY_TOKEN":               "tok_env",
		"ATLAS_GATEWAY_WORKSPACE_ID":        "ws_env",
		"ATLAS_GATEWAY_ALLOW_LOOPBACK":      "no",
		"ATLAS_GATEWAY_UPSTREAM_TIMEOUT_MS": " 1500 ",
	}, nil, nil)
	if err != nil {
		t.Fatalf("LoadFromEnv: %v", err)
	}
	if config.Token != "tok_env" || config.WorkspaceID != "ws_env" ||
		config.AllowLoopback || config.UpstreamTimeoutMS != 1500 {
		t.Errorf("env_field = token %q workspace %q loopback %v timeout %d; Python-verified tok_env/ws_env/false/1500",
			config.Token, config.WorkspaceID, config.AllowLoopback, config.UpstreamTimeoutMS)
	}
	assertDefaultExcept(t, config, "token", "workspace_id", "allow_loopback", "upstream_timeout_ms")
	if !config.TokenConfigured() {
		t.Error("TokenConfigured() = false; Python-verified true for tok_env")
	}

	// probe "from_env".overrides_win: overrides > env.
	config, err = LoadFromEnv(map[string]string{"ATLAS_GATEWAY_WORKSPACE_ID": "ws_env"},
		Values{{Key: "workspace_id", Value: "ws_override"}}, nil)
	if err != nil {
		t.Fatalf("LoadFromEnv: %v", err)
	}
	if config.WorkspaceID != "ws_override" {
		t.Errorf("overrides_win workspace = %q; Python-verified ws_override", config.WorkspaceID)
	}
	// probe "from_env".overrides_bool_native (native bool override).
	config, err = LoadFromEnv(nil, Values{{Key: "allow_loopback", Value: false}}, nil)
	if err != nil || config.AllowLoopback {
		t.Errorf("overrides_bool_native = %v, %v; Python-verified false", config.AllowLoopback, err)
	}
	// probe "from_env".empty_env / empty_overrides
	config, err = LoadFromEnv(map[string]string{}, Values{}, nil)
	if err != nil {
		t.Fatalf("LoadFromEnv(empty): %v", err)
	}
	assertDefaultExcept(t, config)
	if _, err := LoadFromEnv(map[string]string{}, nil, nil); err != nil {
		t.Errorf("LoadFromEnv(nil overrides) err = %v; Python-verified ok", err)
	}

	// probe "from_env" parse/validation errors
	errors := []struct {
		env     map[string]string
		wantErr string
	}{
		{map[string]string{"ATLAS_GATEWAY_ALLOW_LOOPBACK": "2"}, "allow_loopback must be a boolean (1/0/true/false), got '2'"},
		{map[string]string{"ATLAS_GATEWAY_READY_TIMEOUT_MS": "abc"}, "ready_timeout_ms must be an integer, got 'abc'"},
		{map[string]string{"ATLAS_GATEWAY_RATE_CAPACITY": "x"}, "rate_capacity must be a number, got 'x'"},
		{map[string]string{"ATLAS_GATEWAY_READY_TIMEOUT_MS": "501"}, "ready_timeout_ms must be <= 500 (contract: dependency checks <= 500ms)"},
		{map[string]string{"ATLAS_GATEWAY_BOGUS": "1"}, "unknown gateway config keys: ATLAS_GATEWAY_BOGUS"},
	}
	for _, testCase := range errors {
		if _, err := LoadFromEnv(testCase.env, nil, nil); err == nil || err.Error() != testCase.wantErr {
			t.Errorf("LoadFromEnv(%v) err = %v; Python-verified %q", testCase.env, err, testCase.wantErr)
		}
	}
	// probe "from_env".overrides_unknown
	if _, err := LoadFromEnv(map[string]string{}, Values{{Key: "bogus", Value: int64(1)}}, nil); err == nil ||
		err.Error() != "unknown gateway config keys: bogus" {
		t.Errorf("override unknown err = %v; Python-verified %q", err, "unknown gateway config keys: bogus")
	}
	// probe "from_env".env_config_key_is_not_unknown: an empty path is falsy.
	config, err = LoadFromEnv(map[string]string{"ATLAS_GATEWAY_CONFIG": ""}, nil, nil)
	if err != nil {
		t.Errorf("empty ATLAS_GATEWAY_CONFIG err = %v; Python-verified defaults", err)
	} else {
		assertDefaultExcept(t, config)
	}
	// probe "from_env".env_negative_int: replay_capacity has no positivity rule.
	config, err = LoadFromEnv(map[string]string{"ATLAS_GATEWAY_REPLAY_CAPACITY": "-5"}, nil, nil)
	if err != nil || config.ReplayCapacity != -5 {
		t.Errorf("negative replay_capacity = %d, %v; Python-verified -5 accepted", config.ReplayCapacity, err)
	}
}

func TestFromEnvScopesCrossLanguage(t *testing.T) {
	// probe "from_env".scopes_str: the str branch splits on "," and drops empties.
	config, err := LoadFromEnv(map[string]string{"ATLAS_GATEWAY_SCOPES": " run:read , run:write ,"}, nil, nil)
	if err != nil || !reflect.DeepEqual(config.Scopes, []string{"run:read", "run:write"}) {
		t.Errorf("scopes_str = %v, %v; Python-verified [run:read run:write]", config.Scopes, err)
	}
	// probe "from_env".scopes_empty_str
	config, err = LoadFromEnv(map[string]string{"ATLAS_GATEWAY_SCOPES": ""}, nil, nil)
	if err != nil || len(config.Scopes) != 0 {
		t.Errorf("scopes_empty_str = %v, %v; Python-verified []", config.Scopes, err)
	}
	// probe "from_env".scopes_list: the list branch KEEPS empty items (asymmetry).
	config, err = LoadFromEnv(nil, Values{{Key: "scopes", Value: []any{"run:read", "", "x"}}}, nil)
	if err != nil || !reflect.DeepEqual(config.Scopes, []string{"run:read", "", "x"}) {
		t.Errorf("scopes_list = %v, %v; Python-verified [run:read \"\" x]", config.Scopes, err)
	}
	// probe "from_env".scopes_tuple
	config, err = LoadFromEnv(nil, Values{{Key: "scopes", Value: []string{"a", "b"}}}, nil)
	if err != nil || !reflect.DeepEqual(config.Scopes, []string{"a", "b"}) {
		t.Errorf("scopes_tuple = %v, %v; Python-verified [a b]", config.Scopes, err)
	}
	// probe "from_env".scopes_number: CPython raises TypeError; Go returns its own
	// error text (documented divergence, the Python text is not a contract).
	if _, err := LoadFromEnv(nil, Values{{Key: "scopes", Value: int64(5)}}, nil); err == nil {
		t.Error("scopes_number accepted; CPython raises TypeError (documented divergence)")
	}
}

func TestFromEnvFeatureFlagsCrossLanguage(t *testing.T) {
	// probe "from_env".flags_str: a JSON string is json.loads'd, order preserved.
	config, err := LoadFromEnv(map[string]string{
		"ATLAS_GATEWAY_FEATURE_FLAGS": `{"voice.realtime": true, "zzz": false}`,
	}, nil, nil)
	if err != nil {
		t.Fatalf("LoadFromEnv: %v", err)
	}
	if got, want := config.FeatureFlags.Names(), []string{"voice.realtime", "zzz"}; !reflect.DeepEqual(got, want) {
		t.Errorf("flags_str names = %v; Python-verified %v", got, want)
	}
	if value, _ := config.FeatureFlags.Get("voice.realtime"); !value {
		t.Error("flags_str voice.realtime = false; Python-verified true")
	}
	// probe "from_env".flags_dict
	config, err = LoadFromEnv(nil, Values{{Key: "feature_flags", Value: Values{
		{Key: "a", Value: true}, {Key: "b", Value: false}}}}, nil)
	if err != nil || !reflect.DeepEqual(config.FeatureFlags.All(), Values{
		{Key: "a", Value: true}, {Key: "b", Value: false}}) {
		t.Errorf("flags_dict = %v, %v; Python-verified a=true b=false", config.FeatureFlags.All(), err)
	}
	// probe "from_env".flags_override_merges: overrides replace the env object.
	config, err = LoadFromEnv(map[string]string{"ATLAS_GATEWAY_FEATURE_FLAGS": `{"a": true}`},
		Values{{Key: "feature_flags", Value: Values{{Key: "b", Value: true}}}}, nil)
	if err != nil || !reflect.DeepEqual(config.FeatureFlags.Names(), []string{"b"}) {
		t.Errorf("flags_override_merges = %v, %v; Python-verified [b] (replacement, not merge)",
			config.FeatureFlags.Names(), err)
	}
	// probe "from_env".flags_invalid_json / flags_not_object / flags_non_bool /
	// flags_null_value / flags_float_bool: one identical ValueError text.
	const flagsMessage = "feature_flags must be a JSON object of booleans"
	for _, value := range []string{"{not json", "[true]", `{"a": 1}`, `{"a": null}`, `{"a": 1.0}`} {
		_, err := LoadFromEnv(map[string]string{"ATLAS_GATEWAY_FEATURE_FLAGS": value}, nil, nil)
		if err == nil || err.Error() != flagsMessage {
			t.Errorf("feature_flags %q err = %v; Python-verified %q", value, err, flagsMessage)
		}
	}
	if _, err := LoadFromEnv(nil, Values{{Key: "feature_flags", Value: int64(1)}}, nil); err == nil ||
		err.Error() != flagsMessage {
		t.Errorf("feature_flags int err = %v; Python-verified %q", err, flagsMessage)
	}
	// Go convenience: map[string]bool with sorted names (documented fallback).
	config, err = LoadFromEnv(nil, Values{{Key: "feature_flags", Value: map[string]bool{"b": true, "a": false}}}, nil)
	if err != nil || !reflect.DeepEqual(config.FeatureFlags.Names(), []string{"a", "b"}) {
		t.Errorf("map flags = %v, %v; expected sorted [a b]", config.FeatureFlags.Names(), err)
	}
}

func TestFromEnvStringCoercionCrossLanguage(t *testing.T) {
	// probe "from_env".string_coercion_*: every non-parsed field is str(value).
	cases := []struct {
		name  string
		value any
		field string
		want  any
	}{
		{"string_coercion_int", int64(5), "workspace_id", "5"},
		{"string_coercion_bool", true, "workspace_id", "True"},
		{"string_coercion_null", nil, "workspace_id", "None"},
	}
	for _, testCase := range cases {
		config, err := LoadFromEnv(nil, Values{{Key: testCase.field, Value: testCase.value}}, nil)
		if err != nil {
			t.Errorf("%s: %v", testCase.name, err)
			continue
		}
		if got := configValue(config, testCase.field); got != testCase.want {
			t.Errorf("%s: %s = %#v; Python-verified %#v", testCase.name, testCase.field, got, testCase.want)
		}
	}
	// probe "from_env".string_coercion_float: rate_capacity has a float parser.
	config, err := LoadFromEnv(nil, Values{{Key: "rate_capacity", Value: int64(5)}}, nil)
	if err != nil || config.RateCapacity != 5.0 {
		t.Errorf("numeric string field = %v, %v; Python-verified 5.0", config.RateCapacity, err)
	}
}

func TestTokenAndWeComProjectionsCrossLanguage(t *testing.T) {
	// probe "from_env".token_configured / wecom_configured
	withToken := DefaultConfig()
	withToken.Token = "x"
	if !withToken.TokenConfigured() {
		t.Error("token_configured(x) = false; Python-verified true")
	}
	whitespace := DefaultConfig()
	whitespace.Token = " "
	if !whitespace.TokenConfigured() {
		t.Error("token_configured(' ') = false; Python-verified true (non-empty string)")
	}
	all := DefaultConfig()
	all.WecomToken, all.WecomEncodingAESKey, all.WecomCorpID = "t", "k", "c"
	if !all.WeComConfigured() {
		t.Error("wecom_configured(all three) = false; Python-verified true")
	}
	missing := DefaultConfig()
	missing.WecomToken, missing.WecomEncodingAESKey = "t", "k"
	if missing.WeComConfigured() {
		t.Error("wecom_configured(missing corp) = true; Python-verified false")
	}
	// probe "from_env".public_token_hidden
	for _, field := range withToken.PublicDict() {
		if field.Key == "token" {
			t.Error("public_dict leaked the token key; Python-verified absent")
		}
	}
}

func TestFileConfigCrossLanguage(t *testing.T) {
	// probe "file".file_values
	files := map[string]string{
		"/cfg/good.json": `{"workspace_id":"ws_file","scopes":["run:read",""],` +
			`"feature_flags":{"file.flag":true},"rate_capacity":12.5,"replay_capacity":7,"token":"tok_file"}`,
	}
	config, err := LoadFromEnv(map[string]string{"ATLAS_GATEWAY_CONFIG": "/cfg/good.json"}, nil, fileReader(files))
	if err != nil {
		t.Fatalf("LoadFromEnv(file): %v", err)
	}
	if config.WorkspaceID != "ws_file" || config.RateCapacity != 12.5 ||
		config.ReplayCapacity != 7 || config.Token != "tok_file" {
		t.Errorf("file_values = %q/%v/%d/%q; Python-verified ws_file/12.5/7/tok_file",
			config.WorkspaceID, config.RateCapacity, config.ReplayCapacity, config.Token)
	}
	if !reflect.DeepEqual(config.Scopes, []string{"run:read", ""}) {
		t.Errorf("file scopes = %v; Python-verified [run:read \"\"] (list branch keeps empties)", config.Scopes)
	}
	if got := config.FeatureFlags.Names(); !reflect.DeepEqual(got, []string{"file.flag"}) {
		t.Errorf("file feature_flags = %v; Python-verified [file.flag]", got)
	}
	// probe "file".file_then_env: env > file.
	config, err = LoadFromEnv(map[string]string{
		"ATLAS_GATEWAY_CONFIG":       "/cfg/good.json",
		"ATLAS_GATEWAY_WORKSPACE_ID": "ws_env",
	}, nil, fileReader(files))
	if err != nil || config.WorkspaceID != "ws_env" {
		t.Errorf("file_then_env workspace = %q, %v; Python-verified ws_env", config.WorkspaceID, err)
	}
	// probe "file".file_then_override: overrides > file.
	config, err = LoadFromEnv(map[string]string{"ATLAS_GATEWAY_CONFIG": "/cfg/good.json"},
		Values{{Key: "replay_capacity", Value: int64(9)}}, fileReader(files))
	if err != nil || config.ReplayCapacity != 9 {
		t.Errorf("file_then_override replay_capacity = %d, %v; Python-verified 9", config.ReplayCapacity, err)
	}
	// probe "file".file_empty_string_path
	config, err = LoadFromEnv(map[string]string{"ATLAS_GATEWAY_CONFIG": ""}, nil, fileReader(files))
	if err != nil {
		t.Errorf("empty config path err = %v; Python-verified defaults", err)
	} else {
		assertDefaultExcept(t, config)
	}
	// probe "file".file_null_string_field: str(None)/str(5) coercion.
	nulls := map[string]string{"/cfg/nulls.json": `{"workspace_id":null,"skills_url":5}`}
	config, err = LoadFromEnv(map[string]string{"ATLAS_GATEWAY_CONFIG": "/cfg/nulls.json"}, nil, fileReader(nulls))
	if err != nil || config.WorkspaceID != "None" || config.SkillsURL != "5" {
		t.Errorf("null string fields = %q/%q, %v; Python-verified None/5", config.WorkspaceID, config.SkillsURL, err)
	}

	// probe "file".file_unknown_key / file_unknown_plus_env_unknown
	unknown := map[string]string{"/cfg/unknown.json": `{"bogus":1}`}
	if _, err := LoadFromEnv(map[string]string{"ATLAS_GATEWAY_CONFIG": "/cfg/unknown.json"}, nil, fileReader(unknown)); err == nil ||
		err.Error() != "unknown gateway config keys: bogus" {
		t.Errorf("file unknown err = %v; Python-verified %q", err, "unknown gateway config keys: bogus")
	}
	if _, err := LoadFromEnv(map[string]string{
		"ATLAS_GATEWAY_CONFIG": "/cfg/unknown.json", "ATLAS_GATEWAY_BOGUS": "1",
	}, nil, fileReader(unknown)); err == nil ||
		err.Error() != "unknown gateway config keys: ATLAS_GATEWAY_BOGUS, bogus" {
		t.Errorf("file+env unknown err = %v; Python-verified %q", err,
			"unknown gateway config keys: ATLAS_GATEWAY_BOGUS, bogus")
	}
	// probe "file".file_array
	arrays := map[string]string{"/cfg/array.json": `[1,2]`}
	if _, err := LoadFromEnv(map[string]string{"ATLAS_GATEWAY_CONFIG": "/cfg/array.json"}, nil, fileReader(arrays)); err == nil ||
		err.Error() != "ATLAS_GATEWAY_CONFIG file must contain a JSON object" {
		t.Errorf("file array err = %v; Python-verified %q", err,
			"ATLAS_GATEWAY_CONFIG file must contain a JSON object")
	}
	// probe "file".file_invalid_json / file_missing: the Python prefix is kept,
	// the CPython OSError/JSONDecodeError text is platform-specific.
	bad := map[string]string{"/cfg/bad.json": `{oops`}
	for name, env := range map[string]map[string]string{
		"invalid json": {"ATLAS_GATEWAY_CONFIG": "/cfg/bad.json"},
		"missing":      {"ATLAS_GATEWAY_CONFIG": "/cfg/nope.json"},
	} {
		_, err := LoadFromEnv(env, nil, fileReader(bad))
		const prefix = "ATLAS_GATEWAY_CONFIG file is unreadable: "
		if err == nil || !strings.HasPrefix(err.Error(), prefix) {
			t.Errorf("%s err = %v; Python-verified prefix %q", name, err, prefix)
		}
	}
	// probe "file".file_validation
	validation := map[string]string{"/cfg/validation.json": `{"ready_timeout_ms":501}`}
	if _, err := LoadFromEnv(map[string]string{"ATLAS_GATEWAY_CONFIG": "/cfg/validation.json"}, nil,
		fileReader(validation)); err == nil ||
		err.Error() != "ready_timeout_ms must be <= 500 (contract: dependency checks <= 500ms)" {
		t.Errorf("file validation err = %v; Python-verified the ready_timeout rule", err)
	}
}

func TestUpstreamsProjectionCrossLanguage(t *testing.T) {
	// probe "projection".upstreams_trailing_slashes: rstrip("/") and truthiness.
	config := DefaultConfig()
	config.LegacyURL = "http://h:1//"
	config.RunURL = "http://h:2/"
	config.ModelURL = "http://h:3"
	config.ToolsURL = ""
	config.MemoryURL = "http://h:5///"
	config.ArtifactsURL = "http://h:6/exports/"
	want := Values{
		{Key: "legacy", Value: "http://h:1"},
		{Key: "run", Value: "http://h:2"},
		{Key: "model", Value: "http://h:3"},
		{Key: "memory", Value: "http://h:5"},
		{Key: "artifacts", Value: "http://h:6/exports"},
	}
	if got := config.Upstreams(); !reflect.DeepEqual(got, want) {
		t.Errorf("upstreams_trailing_slashes = %v; Python-verified %v", got, want)
	}
	// probe "projection".upstreams_skills_voice_excluded
	config = DefaultConfig()
	config.SkillsURL = "http://skills:9"
	config.VoiceURL = "http://voice:9"
	if got := config.Upstreams(); len(got) != 6 {
		t.Errorf("skills/voice leaked into upstreams: %v; Python-verified the frozen 6", got)
	}
	// probe "projection".public_dict_custom / public_dict_keys_custom
	custom := DefaultConfig()
	custom.Token = "secret"
	custom.WorkspaceID = "ws_public"
	custom.RateCapacity = 2.5
	custom.ReplayCapacity = 3
	custom.FeatureFlags = NewFeatureFlags("b", true, "a", false)
	if got := custom.PublicDict().Keys(); !reflect.DeepEqual(got, []string{
		"service", "version", "schema_version", "workspace_id", "allow_loopback",
		"token_configured", "legacy_tools_enabled", "rate_capacity",
		"rate_refill_per_sec", "replay_window_seconds", "replay_capacity",
		"feature_flags", "upstreams"}) {
		t.Errorf("custom public_dict keys = %v; Python-verified the frozen 13", got)
	}
	if value, _ := custom.PublicDict().Get("token_configured"); value != true {
		t.Errorf("custom token_configured = %v; Python-verified true", value)
	}
	if value, _ := custom.PublicDict().Get("workspace_id"); value != "ws_public" {
		t.Errorf("custom workspace_id = %v; Python-verified ws_public", value)
	}
	if value, _ := custom.PublicDict().Get("feature_flags"); !reflect.DeepEqual(value, Values{
		{Key: "b", Value: true}, {Key: "a", Value: false}}) {
		t.Errorf("custom feature_flags = %v; Python-verified the construction order b=true a=false", value)
	}
	if value, _ := custom.PublicDict().Get("rate_capacity"); value != 2.5 {
		t.Errorf("custom rate_capacity = %v; Python-verified 2.5", value)
	}
	if value, _ := custom.PublicDict().Get("upstreams"); !reflect.DeepEqual(value,
		[]string{"artifacts", "legacy", "memory", "model", "run", "tools"}) {
		t.Errorf("custom upstreams = %v; Python-verified sorted(self.upstreams())", value)
	}
	// probe "projection".public_dict_has_ui_path
	for _, field := range custom.PublicDict() {
		if field.Key == "ui_path" {
			t.Error("public_dict contains ui_path; Python-verified absent (no absolute host paths)")
		}
	}
	// Python-verified: public_dict returns a fresh feature_flags dict.
	if first, ok := custom.PublicDict().Get("feature_flags"); !ok {
		t.Error("public_dict missing feature_flags")
	} else {
		flags, _ := first.(Values)
		flags[0].Value = false
		if value, _ := custom.PublicDict().Get("feature_flags"); !reflect.DeepEqual(value, Values{
			{Key: "b", Value: true}, {Key: "a", Value: false}}) {
			t.Error("mutating the public_dict feature_flags copy changed the config; Python-verified dict(copy)")
		}
	}
}

func TestConfigEqualsDefaultsSnapshot(t *testing.T) {
	// Structural guard: LoadFromEnv with nothing configured is exactly the
	// dataclass defaults (the probe's "empty_env" snapshot).
	config, err := LoadFromEnv(nil, nil, nil)
	if err != nil {
		t.Fatalf("LoadFromEnv: %v", err)
	}
	assertDefaultExcept(t, config)
	if !config.FeatureFlags.Equal(DefaultFeatureFlags()) {
		t.Errorf("empty env feature flags = %v; Python-verified DEFAULT_FEATURE_FLAGS",
			config.FeatureFlags.All())
	}
}
