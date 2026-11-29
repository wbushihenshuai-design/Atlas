package employeelogic

import (
	"fmt"
	"math"
	"regexp"
	"sort"
	"strings"
)

// Assignment is one DB column assignment produced by NormalizeCardPatch.
// Order mirrors the Python dict insertion order (avatar, parallel,
// commands_enabled, check_enabled), not the patch key order.
type Assignment struct {
	Column string
	Value  any
}

var mcpNameRE = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_-]*$`)

// NormalizeCardPatch mirrors cards.normalize_card_patch (spec §5.4 R4): validate a
// card-API patch and return the DB column assignments. Absent fields stay untouched.
// patch values are expected as native Go types / encoding/json decodings; integral
// float64 is accepted as an int (documented divergence for JSON "5.0").
func NormalizeCardPatch(kind string, patch map[string]any) ([]Assignment, error) {
	if !contains(Kinds, kind) {
		return nil, newError("VALIDATION_FAILED", fmt.Sprintf("kind must be one of %s", pythonTupleRepr(Kinds)))
	}
	var unknown []string
	for key := range patch {
		if !contains(CardFields, key) {
			unknown = append(unknown, key)
		}
	}
	if len(unknown) > 0 {
		sort.Strings(unknown)
		return nil, newError("VALIDATION_FAILED",
			fmt.Sprintf("card API only accepts %s; got %s", pythonTupleRepr(CardFields), pythonListRepr(unknown)))
	}
	var out []Assignment
	if v, ok := patch["avatar"]; ok {
		if v != nil {
			if _, isStr := v.(string); !isStr {
				return nil, newError("VALIDATION_FAILED", "avatar must be a string or null")
			}
		}
		out = append(out, Assignment{"avatar", v})
	}
	if v, ok := patch["parallel"]; ok {
		if v != nil {
			n, ok := asInt(v)
			if !ok || n < 1 || n > 10 {
				return nil, newError("VALIDATION_FAILED", "parallel must be an integer in 1..10 or null (default 5)")
			}
			v = n
		}
		out = append(out, Assignment{"parallel", v})
	}
	if v, ok := patch["commands"]; ok {
		b, isBool := v.(bool)
		if !isBool {
			return nil, newError("VALIDATION_FAILED", "commands must be a boolean")
		}
		if b && kind != "work" && kind != "review" {
			return nil, newError("CARD_FIELD_FORBIDDEN", "commands can only be enabled for work/review kind employees")
		}
		out = append(out, Assignment{"commands_enabled", boolInt(b)})
	}
	if v, ok := patch["check"]; ok {
		b, isBool := v.(bool)
		if !isBool {
			return nil, newError("VALIDATION_FAILED", "check must be a boolean")
		}
		if b && kind != "view" && kind != "work" {
			return nil, newError("CARD_FIELD_FORBIDDEN", "check can only be enabled for view/work kind employees")
		}
		out = append(out, Assignment{"check_enabled", boolInt(b)})
	}
	return out, nil
}

func boolInt(b bool) int64 {
	if b {
		return 1
	}
	return 0
}

// asInt mirrors isinstance(v, int) for JSON-decoded values: bool is NOT an int;
// integral float64 is accepted (Go cannot distinguish JSON "5" from "5.0").
func asInt(v any) (int64, bool) {
	switch x := v.(type) {
	case bool:
		return 0, false
	case int:
		return int64(x), true
	case int64:
		return x, true
	case float64:
		if math.Trunc(x) == x && !math.IsInf(x, 0) {
			return int64(x), true
		}
		return 0, false
	default:
		return 0, false
	}
}

// NormalizeMCPNames mirrors cards.normalize_mcp_names (spec §5.4 R25/B14): keep only
// well-formed names, dedupe preserving order, at most MaxMCP servers. Accepts nil,
// a string, or a slice; a non-iterable mirrors Python's TypeError.
func NormalizeMCPNames(names any) ([]string, error) {
	var items []any
	switch x := names.(type) {
	case nil:
		return []string{}, nil
	case string:
		items = []any{x}
	case []string:
		for _, s := range x {
			items = append(items, s)
		}
	case []any:
		items = x
	case int:
		return nil, fmt.Errorf("'int' object is not iterable")
	case int64:
		return nil, fmt.Errorf("'int' object is not iterable")
	case float64:
		return nil, fmt.Errorf("'float' object is not iterable")
	default:
		return nil, fmt.Errorf("object is not iterable")
	}
	var result []string
	for _, item := range items {
		s, isStr := item.(string)
		if !isStr {
			continue
		}
		cleaned := strings.TrimSpace(s)
		if cleaned != "" && mcpNameRE.MatchString(cleaned) && !contains(result, cleaned) {
			result = append(result, cleaned)
		}
	}
	if len(result) > MaxMCP {
		return nil, newError("VALIDATION_FAILED", fmt.Sprintf("at most %d MCP servers per employee", MaxMCP))
	}
	return strSlice(result), nil
}

// ValidateDispatchMCP mirrors cards.validate_dispatch_mcp (spec §5.4 B14): dispatch
// may only pick from the employee's allocated servers.
func ValidateDispatchMCP(cardMCP []string, requested any) ([]string, error) {
	wanted, err := NormalizeMCPNames(requested)
	if err != nil {
		return nil, err
	}
	allocated := map[string]bool{}
	for _, n := range cardMCP {
		allocated[n] = true
	}
	var outside []string
	for _, name := range wanted {
		if !allocated[name] {
			outside = append(outside, name)
		}
	}
	if len(outside) > 0 {
		return nil, newError("MCP_NOT_ALLOCATED",
			fmt.Sprintf("mcp servers not allocated to this employee: %s", pythonListRepr(outside)))
	}
	return wanted, nil
}

// CommandsPermissionError mirrors cards.commands_permission_error (verbatim).
func CommandsPermissionError() string {
	return "[错误] 这件活不能跑命令（只有员工卡上开了「能跑命令」、干活型或核对型的活才能跑）。要跑的写进交回结果，交给主管。"
}

// RequireCommandsPermission mirrors cards.require_commands_permission (spec §5.4 R18):
// only work/review kind with the card switch on may run commands; temporary roles never.
func RequireCommandsPermission(commandsEnabled bool, kind string, temporary bool) error {
	if temporary || !commandsEnabled || (kind != "work" && kind != "review") {
		return newError("COMMANDS_FORBIDDEN", CommandsPermissionError())
	}
	return nil
}

// MasterName mirrors cards.master_name (spec §5.4 R29): trimmed configured name,
// fallback 「用户」.
func MasterName(configured string) string {
	t := strings.TrimSpace(configured)
	if t != "" {
		return t
	}
	return "用户"
}

// EffectiveParallelDict mirrors cards.effective_parallel (None → default 5).
func EffectiveParallelDict(parallel *int64) int64 {
	if parallel == nil {
		return DefaultParallel
	}
	return *parallel
}
