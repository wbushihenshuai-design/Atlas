package configlogic

import (
	"errors"
	"fmt"
	"sort"
	"strconv"
	"strings"
)

// ReadFileFunc reads the JSON config file (injected: this package does no real
// I/O, exactly like the id/clock injection in internal/runevents).
type ReadFileFunc func(path string) ([]byte, error)

var trueValues = map[string]bool{"1": true, "true": true, "yes": true, "on": true}
var falseValues = map[string]bool{"0": true, "false": true, "no": true, "off": true}

// ParseBool mirrors _parse_bool: a native bool passes through; anything else is
// str(value).strip().lower() against the 1/0/true/false/yes/no/on/off vocabulary.
// The error text is the Python one, including the {value!r} repr.
func ParseBool(value any, name string) (bool, error) {
	if native, ok := value.(bool); ok {
		return native, nil
	}
	text := pyLower(strings.TrimSpace(pyStr(value)))
	if trueValues[text] {
		return true, nil
	}
	if falseValues[text] {
		return false, nil
	}
	return false, fmt.Errorf("%s must be a boolean (1/0/true/false), got %s", name, pyRepr(value))
}

// ParseInt mirrors _parse_int: int(str(value).strip()). CPython additionally
// accepts Unicode decimal digits and unbounded integers (documented divergence);
// PEP-515 underscores between digits and a leading sign are supported.
func ParseInt(value any, name string) (int64, error) {
	text := strings.TrimSpace(pyStr(value))
	parsed, ok := pyInt(text)
	if !ok {
		return 0, fmt.Errorf("%s must be an integer, got %s", name, pyRepr(value))
	}
	return parsed, nil
}

// ParseFloat mirrors _parse_float: float(str(value).strip()). Accepts inf /
// infinity / nan (case-insensitive), PEP-515 underscores between digits and
// overflow/underflow (CPython returns ±inf / 0.0 instead of raising).
func ParseFloat(value any, name string) (float64, error) {
	text := strings.TrimSpace(pyStr(value))
	parsed, ok := pyFloat(text)
	if !ok {
		return 0, fmt.Errorf("%s must be a number, got %s", name, pyRepr(value))
	}
	return parsed, nil
}

// pyInt mirrors CPython int(str) for the configured-value domain.
func pyInt(text string) (int64, bool) {
	if text == "" {
		return 0, false
	}
	index := 0
	negative := false
	if text[0] == '+' || text[0] == '-' {
		negative = text[0] == '-'
		index = 1
	}
	if index == len(text) {
		return 0, false
	}
	digits := make([]byte, 0, len(text))
	previousUnderscore := false
	for ; index < len(text); index++ {
		char := text[index]
		if char == '_' {
			if len(digits) == 0 || previousUnderscore {
				return 0, false
			}
			previousUnderscore = true
			continue
		}
		if char < '0' || char > '9' {
			return 0, false
		}
		digits = append(digits, char)
		previousUnderscore = false
	}
	if len(digits) == 0 || previousUnderscore {
		return 0, false
	}
	value, err := strconv.ParseInt(string(digits), 10, 64)
	if err != nil {
		return 0, false
	}
	if negative {
		value = -value
	}
	return value, true
}

// pyFloat mirrors CPython float(str): underscores only between digits, and the
// ±Inf / NaN spellings; a range error keeps the saturated value like CPython.
func pyFloat(text string) (float64, bool) {
	if text == "" {
		return 0, false
	}
	cleaned := make([]byte, 0, len(text))
	for i := 0; i < len(text); i++ {
		char := text[i]
		if char != '_' {
			cleaned = append(cleaned, char)
			continue
		}
		if i == 0 || i == len(text)-1 {
			return 0, false
		}
		before, after := text[i-1], text[i+1]
		if before < '0' || before > '9' || after < '0' || after > '9' {
			return 0, false
		}
	}
	value, err := strconv.ParseFloat(string(cleaned), 64)
	if err != nil {
		var numberError *strconv.NumError
		if errors.As(err, &numberError) && errors.Is(numberError.Err, strconv.ErrRange) {
			return value, true // CPython: float("1e400") == inf, float("1e-400") == 0.0
		}
		return 0, false
	}
	return value, true
}

// LoadFromEnv mirrors GatewayConfig.from_env:
//
//	dataclass defaults < JSON config file (ATLAS_GATEWAY_CONFIG) <
//	ATLAS_GATEWAY_<FIELD> environment variables < explicit overrides
//
// then rejects unknown keys (sorted, deduped: file/override keys as written, env
// variables by their raw name), parses every field with the Python rules in the
// dict's insertion order (so the first parse failure matches Python) and finally
// runs __post_init__ validation.
//
// env is the process environment mapping (os.environ); a nil map is empty.
// readFile is only called when ATLAS_GATEWAY_CONFIG is non-empty.
func LoadFromEnv(env map[string]string, overrides Values, readFile ReadFileFunc) (Config, error) {
	if env == nil {
		env = map[string]string{}
	}
	values := Values{}

	if path := env[EnvConfigPathKey]; path != "" {
		if readFile == nil {
			return Config{}, fmt.Errorf("ATLAS_GATEWAY_CONFIG file is unreadable: no file reader configured")
		}
		data, err := readFile(path)
		if err != nil {
			return Config{}, fmt.Errorf("ATLAS_GATEWAY_CONFIG file is unreadable: %v", err)
		}
		decoded, err := DecodeJSON(data)
		if err != nil {
			return Config{}, fmt.Errorf("ATLAS_GATEWAY_CONFIG file is unreadable: %v", err)
		}
		object, ok := decoded.(Values)
		if !ok {
			return Config{}, fmt.Errorf("ATLAS_GATEWAY_CONFIG file must contain a JSON object")
		}
		for _, field := range object {
			values = values.Set(field.Key, field.Value)
		}
	}

	known := make(map[string]bool, len(fieldNames))
	for _, name := range fieldNames {
		known[name] = true
	}
	for _, name := range fieldNames {
		if value, ok := env[EnvPrefix+strings.ToUpper(name)]; ok {
			values = values.Set(name, value)
		}
	}
	for _, field := range overrides {
		values = values.Set(field.Key, field.Value)
	}

	unknown := make(map[string]bool)
	for _, field := range values {
		if !known[field.Key] {
			unknown[field.Key] = true
		}
	}
	for key := range env {
		if !strings.HasPrefix(key, EnvPrefix) || key == EnvConfigPathKey {
			continue
		}
		if !known[pyLower(key[len(EnvPrefix):])] {
			unknown[key] = true
		}
	}
	if len(unknown) > 0 {
		names := make([]string, 0, len(unknown))
		for name := range unknown {
			names = append(names, name)
		}
		sort.Strings(names)
		return Config{}, fmt.Errorf("unknown gateway config keys: %s", strings.Join(names, ", "))
	}

	config := DefaultConfig()
	for _, field := range values {
		if err := assign(&config, field.Key, field.Value); err != nil {
			return Config{}, err
		}
	}
	if err := Validate(config); err != nil {
		return Config{}, err
	}
	return config, nil
}

// assign applies one parsed value to the matching Config field.
func assign(config *Config, name string, raw any) error {
	switch name {
	case "allow_loopback", "trust_proxy_headers", "legacy_tools_enabled", "legacy_sessions_v1":
		value, err := ParseBool(raw, name)
		if err != nil {
			return err
		}
		switch name {
		case "allow_loopback":
			config.AllowLoopback = value
		case "trust_proxy_headers":
			config.TrustProxyHeaders = value
		case "legacy_tools_enabled":
			config.LegacyToolsEnabled = value
		case "legacy_sessions_v1":
			config.LegacySessionsV1 = value
		}
	case "upstream_timeout_ms", "ready_timeout_ms", "idempotency_ttl_sec",
		"replay_window_seconds", "replay_capacity":
		value, err := ParseInt(raw, name)
		if err != nil {
			return err
		}
		switch name {
		case "upstream_timeout_ms":
			config.UpstreamTimeoutMS = value
		case "ready_timeout_ms":
			config.ReadyTimeoutMS = value
		case "idempotency_ttl_sec":
			config.IdempotencyTTLSec = value
		case "replay_window_seconds":
			config.ReplayWindowSeconds = value
		case "replay_capacity":
			config.ReplayCapacity = value
		}
	case "rate_capacity", "rate_refill_per_sec":
		value, err := ParseFloat(raw, name)
		if err != nil {
			return err
		}
		if name == "rate_capacity" {
			config.RateCapacity = value
		} else {
			config.RateRefillPerSec = value
		}
	case "scopes":
		scopes, err := parseScopes(raw)
		if err != nil {
			return err
		}
		config.Scopes = scopes
	case "feature_flags":
		flags, err := parseFeatureFlags(raw)
		if err != nil {
			return err
		}
		config.FeatureFlags = flags
	default:
		text := pyStr(raw)
		switch name {
		case "token":
			config.Token = text
		case "workspace_id":
			config.WorkspaceID = text
		case "principal_id":
			config.PrincipalID = text
		case "legacy_url":
			config.LegacyURL = text
		case "run_url":
			config.RunURL = text
		case "model_url":
			config.ModelURL = text
		case "tools_url":
			config.ToolsURL = text
		case "memory_url":
			config.MemoryURL = text
		case "artifacts_url":
			config.ArtifactsURL = text
		case "skills_url":
			config.SkillsURL = text
		case "voice_url":
			config.VoiceURL = text
		case "model_catalog_path":
			config.ModelCatalogPath = text
		case "wecom_token":
			config.WecomToken = text
		case "wecom_encoding_aes_key":
			config.WecomEncodingAESKey = text
		case "wecom_corp_id":
			config.WecomCorpID = text
		case "ui_path":
			config.UIPath = text
		}
	}
	return nil
}

// parseScopes mirrors from_env's scopes branch: a string is split on "," with
// empty items dropped; any other iterable is coerced per element with str(s) and
// KEEPS empty items (the asymmetry is pinned, not "fixed").
func parseScopes(raw any) ([]string, error) {
	if text, ok := raw.(string); ok {
		out := []string{}
		for _, part := range strings.Split(text, ",") {
			if trimmed := strings.TrimSpace(part); trimmed != "" {
				out = append(out, trimmed)
			}
		}
		return out, nil
	}
	var items []any
	switch typed := raw.(type) {
	case []any:
		items = typed
	case []string:
		out := make([]string, len(typed))
		copy(out, typed)
		return out, nil
	case Values:
		// Python iterates a dict's keys.
		out := make([]string, 0, len(typed))
		for _, field := range typed {
			out = append(out, field.Key)
		}
		return out, nil
	default:
		return nil, fmt.Errorf("scopes must be a string or a list, got %s", pyRepr(raw))
	}
	out := make([]string, 0, len(items))
	for _, item := range items {
		out = append(out, pyStr(item))
	}
	return out, nil
}

// parseFeatureFlags mirrors from_env's feature_flags branch: a JSON string is
// json.loads'd first; the result must be an object whose values are ALL native
// booleans (json ints/floats/nulls are rejected; bool is a distinct JSON/Go type
// here, unlike Python's int subclass relation).
func parseFeatureFlags(raw any) (FeatureFlags, error) {
	const message = "feature_flags must be a JSON object of booleans"
	if text, ok := raw.(string); ok {
		decoded, err := DecodeJSON([]byte(text))
		if err != nil {
			return FeatureFlags{}, fmt.Errorf("%s", message)
		}
		raw = decoded
	}
	switch typed := raw.(type) {
	case FeatureFlags:
		return typed.Clone(), nil
	case Values:
		flags := FeatureFlags{values: map[string]bool{}}
		for _, field := range typed {
			value, ok := field.Value.(bool)
			if !ok {
				return FeatureFlags{}, fmt.Errorf("%s", message)
			}
			flags.Set(field.Key, value)
		}
		return flags, nil
	case map[string]bool:
		names := make([]string, 0, len(typed))
		for name := range typed {
			names = append(names, name)
		}
		sort.Strings(names)
		flags := FeatureFlags{values: map[string]bool{}}
		for _, name := range names {
			flags.Set(name, typed[name])
		}
		return flags, nil
	case map[string]any:
		names := make([]string, 0, len(typed))
		for name := range typed {
			names = append(names, name)
		}
		sort.Strings(names)
		flags := FeatureFlags{values: map[string]bool{}}
		for _, name := range names {
			value, ok := typed[name].(bool)
			if !ok {
				return FeatureFlags{}, fmt.Errorf("%s", message)
			}
			flags.Set(name, value)
		}
		return flags, nil
	default:
		return FeatureFlags{}, fmt.Errorf("%s", message)
	}
}
