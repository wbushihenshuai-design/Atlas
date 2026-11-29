package toolslogic

import (
	"sort"
	"unicode/utf8"
)

// ArgPair is one insertion-ordered argument entry.
type ArgPair struct {
	Name  string
	Value any
}

// Args is an insertion-ordered argument map mirroring Python dict semantics:
// validate_arguments reports the FIRST failing argument in insertion order, so
// a plain Go map (randomized iteration) would not match multi-error precedence.
// Re-setting an existing key keeps its original position and replaces the value
// (Python dict assignment). Values use the JSON-decoded Go shapes: string,
// int64 (Python int), float64 (Python float), bool, nil, map[string]any, []any.
type Args struct {
	keys []string
	m    map[string]any
}

// NewArgs builds Args from ordered pairs.
func NewArgs(pairs ...ArgPair) *Args {
	a := &Args{m: map[string]any{}}
	for _, p := range pairs {
		if _, exists := a.m[p.Name]; !exists {
			a.keys = append(a.keys, p.Name)
		}
		a.m[p.Name] = p.Value
	}
	return a
}

// Keys returns the insertion-ordered argument names.
func (a *Args) Keys() []string {
	if a == nil {
		return nil
	}
	return append([]string{}, a.keys...)
}

// Get returns the value and presence of an argument.
func (a *Args) Get(name string) (any, bool) {
	if a == nil {
		return nil, false
	}
	v, ok := a.m[name]
	return v, ok
}

// Has reports whether an argument is present.
func (a *Args) Has(name string) bool {
	_, ok := a.Get(name)
	return ok
}

// Len returns the argument count (nil Args is empty).
func (a *Args) Len() int {
	if a == nil {
		return 0
	}
	return len(a.keys)
}

// ValidateArguments mirrors legacy.validate_arguments: unknown/missing keys
// (sorted details), then per-argument type/range/minLength/enum checks in
// INSERTION order, then the edit_file alias-pair rule. Schema numbers are
// int64/float64; comparisons widen int64 to float64 (Python compares exactly;
// divergence only beyond 2^53, documented in the package doc).
func ValidateArguments(spec Spec, args *Args) error {
	properties, _ := spec.InputSchema["properties"].(map[string]any)
	required, _ := spec.InputSchema["required"].([]string)
	unknown, missing := []string{}, []string{}
	for _, name := range args.Keys() {
		if _, ok := properties[name]; !ok {
			unknown = append(unknown, name)
		}
	}
	for _, name := range required {
		if !args.Has(name) {
			missing = append(missing, name)
		}
	}
	if len(unknown) > 0 || len(missing) > 0 {
		sort.Strings(unknown)
		sort.Strings(missing)
		return &Error{
			Code: "VALIDATION_FAILED", Message: "tool arguments do not match the input schema",
			Details:       map[string]any{"unknown": unknown, "missing": missing},
			EffectOutcome: "none",
		}
	}
	for _, name := range args.Keys() {
		value, _ := args.Get(name)
		rules, _ := properties[name].(map[string]any)
		if err := checkArgType(name, value, rules); err != nil {
			return err
		}
		if err := checkArgRange(name, value, rules); err != nil {
			return err
		}
		if err := checkArgMinLength(name, value, rules); err != nil {
			return err
		}
		if err := checkArgEnum(name, value, rules); err != nil {
			return err
		}
	}
	return validateAliasPairs(properties, args)
}

// checkArgType mirrors the isinstance elif-chain. "integer" excludes bool
// (Python isinstance(True, int) is True but the owner re-checks) and float64
// (JSON 5.0 is a Python float, NOT an int — rejected for integer fields).
// A missing/unknown type declaration accepts any value.
func checkArgType(name string, value any, rules map[string]any) error {
	expected := rules["type"]
	types, isList := expected.([]any)
	if !isList {
		types = []any{expected}
	}
	set := map[string]bool{}
	for _, t := range types {
		if s, ok := t.(string); ok {
			set[s] = true
		}
	}
	valid := false
	switch {
	case set["string"] && isPyString(value):
		valid = true
	case set["integer"] && isPyInt(value):
		valid = true
	case set["boolean"] && isPyBool(value):
		valid = true
	case set["null"] && value == nil:
		valid = true
	case !set["string"] && !set["integer"] && !set["boolean"] && !set["null"]:
		valid = true
	}
	if !valid {
		return newError("VALIDATION_FAILED", "argument has the wrong type: "+name)
	}
	return nil
}

func isPyString(v any) bool { _, ok := v.(string); return ok }
func isPyInt(v any) bool    { _, ok := v.(int64); return ok }
func isPyBool(v any) bool   { _, ok := v.(bool); return ok }

// numeric mirrors isinstance(value, (int, float)) and not isinstance(value, bool).
func numeric(v any) (float64, bool) {
	switch t := v.(type) {
	case int64:
		return float64(t), true
	case float64:
		return t, true
	}
	return 0, false
}

// checkArgRange mirrors `("minimum" in rules and value < min) or ("maximum" in
// rules and value > max)` for non-bool int/float values.
func checkArgRange(name string, value any, rules map[string]any) error {
	v, ok := numeric(value)
	if !ok {
		return nil
	}
	if min, has := rules["minimum"]; has {
		if m, ok := numeric(min); ok && v < m {
			return newError("VALIDATION_FAILED", "argument is outside its allowed range: "+name)
		}
	}
	if max, has := rules["maximum"]; has {
		if m, ok := numeric(max); ok && v > m {
			return newError("VALIDATION_FAILED", "argument is outside its allowed range: "+name)
		}
	}
	return nil
}

// checkArgMinLength mirrors len(value) < minLength for strings (code points).
func checkArgMinLength(name string, value any, rules map[string]any) error {
	s, ok := value.(string)
	if !ok {
		return nil
	}
	ml, has := rules["minLength"]
	if !has {
		return nil
	}
	var limit float64
	switch t := ml.(type) {
	case int64:
		limit = float64(t)
	case float64:
		limit = t
	default:
		return nil
	}
	if float64(utf8.RuneCountInString(s)) < limit {
		return newError("VALIDATION_FAILED", "argument is too short: "+name)
	}
	return nil
}

// checkArgEnum mirrors `value not in rules["enum"]` with Python == semantics
// (True == 1, 1 == 1.0, deep dict/list equality, NaN never equal).
func checkArgEnum(name string, value any, rules map[string]any) error {
	enum, has := rules["enum"]
	if !has {
		return nil
	}
	list, ok := enum.([]any)
	if !ok {
		return nil
	}
	for _, e := range list {
		if pyEqual(value, e) {
			return nil
		}
	}
	return newError("VALIDATION_FAILED", "argument is not an allowed value: "+name)
}

func b2i(b bool) int64 {
	if b {
		return 1
	}
	return 0
}

// pyEqual mirrors Python == for the JSON value shapes (cross-numeric equality
// included; int64→float64 widening diverges from Python's exact comparison
// only beyond 2^53).
func pyEqual(a, b any) bool {
	if a == nil || b == nil {
		return a == nil && b == nil
	}
	switch av := a.(type) {
	case string:
		bv, ok := b.(string)
		return ok && av == bv
	case bool:
		switch bv := b.(type) {
		case bool:
			return av == bv
		case int64:
			return b2i(av) == bv
		case float64:
			return float64(b2i(av)) == bv
		}
		return false
	case int64:
		switch bv := b.(type) {
		case int64:
			return av == bv
		case float64:
			return float64(av) == bv
		case bool:
			return av == b2i(bv)
		}
		return false
	case float64:
		switch bv := b.(type) {
		case float64:
			return av == bv
		case int64:
			return av == float64(bv)
		case bool:
			return av == float64(b2i(bv))
		}
		return false
	case map[string]any:
		bv, ok := b.(map[string]any)
		if !ok || len(av) != len(bv) {
			return false
		}
		for k, v := range av {
			w, ok := bv[k]
			if !ok || !pyEqual(v, w) {
				return false
			}
		}
		return true
	case []any:
		bv, ok := b.([]any)
		if !ok || len(av) != len(bv) {
			return false
		}
		for i := range av {
			if !pyEqual(av[i], bv[i]) {
				return false
			}
		}
		return true
	}
	return false
}

// validateAliasPairs mirrors legacy._validate_alias_pairs: edit_file accepts
// v1 old_string/new_string and legacy old/new, never a mix; one complete pair
// is required. Only applies when the schema declares both spellings.
func validateAliasPairs(properties map[string]any, args *Args) error {
	if _, ok := properties["old_string"]; !ok {
		return nil
	}
	if _, ok := properties["old"]; !ok {
		return nil
	}
	var v1, legacy []string
	for _, n := range []string{"old_string", "new_string"} {
		if args.Has(n) {
			v1 = append(v1, n)
		}
	}
	for _, n := range []string{"old", "new"} {
		if args.Has(n) {
			legacy = append(legacy, n)
		}
	}
	switch {
	case len(v1) > 0 && len(legacy) > 0:
		return newError("VALIDATION_FAILED", "use either old_string/new_string or legacy old/new, not both")
	case len(v1) > 0 && len(v1) != 2:
		return newError("VALIDATION_FAILED", "old_string and new_string must be provided together")
	case len(legacy) > 0 && len(legacy) != 2:
		return newError("VALIDATION_FAILED", "legacy old and new must be provided together")
	case len(v1) == 0 && len(legacy) == 0:
		return newError("VALIDATION_FAILED", "edit requires old_string/new_string (or legacy old/new)")
	}
	return nil
}
