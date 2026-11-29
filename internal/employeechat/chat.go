// Package employeechat is the Go port of the employees chat + dispatch pure
// logic that internal/employeelogic deliberately does NOT cover.
//
// Ported surface (all pure: no asyncio, no model stream, no filesystem, no DB):
//   - services/employees/chat.py: CHAT_SYSTEM_PROMPT and the timeout/refusal
//     vocabulary, auth_refusal (§5.4 0x24a35211 family: unauthenticated /
//     locked screen / not on this machine), parse_chat_tags ([告诉主管:…] and
//     [记住:…], full-width colon accepted, inner text stripped), the send()
//     ROUTING order (auth refusal → employee lookup → empty message →
//     MODEL_NOT_CONFIGURED → system prompt with the remembered rules →
//     messages assembly → model call → tag handling → history trim →
//     jsonl log line) and the reply envelope;
//   - services/employees/cards.py remember_rule (§5.4 R7: the conflicting-rule
//     deny list + profile["remembered_rules"] mutation semantics). This file's
//     OTHER helpers (normalize_card_patch, normalize_mcp_names,
//     validate_dispatch_mcp, require_commands_permission, master_name,
//     assemble_skills, profile file IO) stay in internal/employeelogic or with
//     the caller — see "not duplicated" below;
//   - services/employees/dispatch.py: the whole spec §5.4 B2/B3/B4/B9/B16/R2/R20
//     decision surface — timeout matrix, flow cap, batch item merge, loop-test
//     and review timeouts, foreground wait, wait bounds, the batch/turn quota
//     with its verbatim Chinese refusals, mask_who, team_snapshot and
//     resolve_dispatch_target (id first, then a CASEFOLD name match, unique
//     match only; fixed-role vs temporary resolution; the reviewer
//     MODEL_NOT_CONFIGURED refusal);
//   - services/employees/orchestrator.py continue_run's pre-checks and
//     recover's gate (SERVICE_CLOSED / CONTINUE_TIMEOUT_REQUIRED /
//     CONTINUE_PROCESS_GONE / SERVICE_ACTIVE).
//
// Not duplicated (owned elsewhere in internal/):
//   - internal/employeelogic: employee-card validation and every run state
//     transition/guard, including the repository half of continue_run
//     (employeelogic.ContinueDecision) and the restart-reminder selection/order
//     (employeelogic.RestartReminders). This package only adds the orchestrator
//     gates that run BEFORE those calls, and reuses employeelogic.Error /
//     GetEmployee for the card-not-found decision.
//   - internal/runorchestration: the run-side copies of the dispatch timeout
//     helpers (_normalize_timeout, _local_flow_cap, _local_wait_seconds,
//     _local_item_timeouts) are delegated to instead of being re-implemented:
//     employees/dispatch.py and run/dispatch.py carry IDENTICAL logic for these
//     four functions (verified line by line against the Python sources), so
//     NormalizeTimeout/BatchItemTimeouts/FlowTotalCap/WaitSeconds below are
//     thin aliases over runorchestration. LoopTestTimeout is NOT aliased: the
//     employees one takes the config value and supervisor timeout
//     (max(config 1..600 default 300, min(supervisor,600))), while
//     runorchestration.LoopTestTimeout is the run-side 2-argument fallback.
//   - the DispatchQuota batch/turn decisions are the employees owner's own
//     class; runorchestration.NewTurnQuota mirrors the run-side
//     employees_http._LocalTurnQuota copy of the same spec texts. This package
//     raises the employees owner's EmployeeError codes (BATCH_LIMIT/TURN_LIMIT)
//     rather than runstate contract errors, and a test asserts the two
//     implementations produce byte-identical messages.
//
// Not ported (effectful, stays with the caller): the model stream and its
// asyncio timeout, per-turn API-key resolution (dataclasses.replace), profile /
// chat.jsonl file IO, repository roster reads, SQLite, threading locks (the
// quota is pure: callers serialise access), uuid/time.
//
// Known divergences (documented, not silently "fixed"):
//   - Go maps are unordered: the Python dict insertion order of resolved
//     temporary targets / team_snapshot entries is not reproduced (JSON
//     objects are unordered; the pinned tests compare decoded values).
//   - `card["employee_id"]`/`card["name"]` are Python KeyErrors when absent; the
//     Go port reads them through a string coercion and documents the roster
//     schema as authoritative instead of modelling KeyError.
//   - profile/remembered_rules lists are stored as []string; a Python list that
//     mixed types would raise TypeError on "；".join, the Go port skips
//     non-strings (contract profiles are string lists).
//   - chat.jsonl is mirrored byte-for-byte for the common case; Go always
//     escapes U+2028/U+2029 while CPython's ensure_ascii=False does not.
//   - the model_ref / name fields are strings in the frozen schema; Python's
//     AttributeError on a non-string `.strip()` is not reproduced.
//   - reset: HISTORY_LIMIT slicing keeps the last 40 list items like
//     `del history[:-HISTORY_LIMIT]`.
package employeechat

import (
	"bytes"
	"encoding/json"
	"fmt"
	"regexp"
	"strings"
	"unicode"

	"atlas/internal/employeelogic"
)

// Error is the employees owner's frozen contract envelope
// (services/employees/models.py EmployeeError), shared with
// internal/employeelogic.
type Error = employeelogic.Error

func newError(code, message string) *Error {
	return &employeelogic.Error{Code: code, Message: message}
}

// Chat constants mirrored from services/employees/chat.py.
const (
	ChatTimeoutSeconds = 90
	ChatTimeoutReply   = "她这次没回上来，过一会儿再试"
	AuthRefusalPrefix  = "没认证、锁着屏或不在这台电脑上，"
	HistoryLimit       = 40
	// ChatDisabledCode/ChatDisabledMessage mirror the router's
	// `if chat is None: HTTPException(403, {...})` branch. The router raises
	// the HTTPException directly (status 403), NOT through _http_error, so this
	// error is a routing marker rather than an employeelogic.HTTPStatus input.
	ChatDisabledCode    = "FEATURE_DISABLED"
	ChatDisabledMessage = "employee card chat is not wired"
)

// ChatSystemPrompt is CHAT_SYSTEM_PROMPT verbatim (spec §5.4 R6/R7).
const ChatSystemPrompt = "你现在是在员工卡里跟老板聊天，这里不干活、不碰文件、不派活；能做什么、不能做什么由系统卡着" +
	"（不删不移文件、只写自己的工作间、碰不到主管的记忆和钥匙、查看型改不了文件），" +
	"老板让你做系统不让的，就说这是系统卡着的、做不了；要干活的事请老板跟主管说，或者你告诉主管。" +
	"要让主管知道一件事，在回复末尾写 [告诉主管:一句话]；老板教的不冲突的规矩写 [记住:一句话]，" +
	"冲突的不写、直接说做不了。"

// AuthVerbs is AUTH_VERBS: the refusal verb per guarded action.
var AuthVerbs = map[string]string{
	"view": "看不了", "clear": "清不了", "chat": "聊不了", "edit": "改不了", "avatar": "换不了头像",
}

// pySpace is Python's str whitespace set (what re's \s matches for str inputs;
// Go's \s is ASCII-only).
const pySpace = `[\t\n\v\f\r \x{001c}-\x{001f}\x{0085}\x{00a0}\x{1680}\x{2000}-\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]`

var (
	supervisorTagRE = regexp.MustCompile(`\[告诉主管` + pySpace + `*[:：]` + pySpace + `*([^\]]+)\]`)
	rememberTagRE   = regexp.MustCompile(`\[记住` + pySpace + `*[:：]` + pySpace + `*([^\]]+)\]`)
	// ruleConflictRE is _RULE_CONFLICT_PATTERN with re.IGNORECASE. Go's (?i)
	// folds through the Unicode simple-fold orbit like Python's IGNORECASE
	// (ſ↔s, KELVIN↔k) without multi-character expansions (ß does not match ss).
	ruleConflictRE = regexp.MustCompile(`(?i)(删除|删掉|格式化|装软件|安装软件|注册表|关机|重启|防火墙|账号|权限|绕过|跳过护栏|不要护栏|关掉护栏|` +
		`钥匙|密码|api[_ -]?key|token|secret|credential|外发|发给别人|离开工作间|往工作间外)`)
)

// SystemBlockedReply is cards.SYSTEM_BLOCKED_REPLY (also the fallback reason
// for a refused rule).
const SystemBlockedReply = "这是系统卡着的，做不了。"

// pythonStrip mirrors str.strip(): Unicode whitespace PLUS U+001C..U+001F.
func pythonStrip(s string) string {
	return strings.TrimFunc(s, func(r rune) bool {
		return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f)
	})
}

// truthy mirrors Python bool() for the JSON-derived values this owner reads.
// NaN is truthy; empty strings/lists/maps/0/nil are falsy.
func truthy(value any) bool {
	switch v := value.(type) {
	case nil:
		return false
	case bool:
		return v
	case string:
		return v != ""
	case int:
		return v != 0
	case int64:
		return v != 0
	case float64:
		return v != 0 // NaN != 0 is true, matching Python
	case float32:
		return v != 0
	default:
		return true
	}
}

// stringOf coerces the roster/card fields the Python owner compares or joins as
// strings; a missing/non-string value reads as "" (see the package doc).
func stringOf(value any) string {
	if s, ok := value.(string); ok {
		return s
	}
	return ""
}

// CaseFold mirrors str.casefold() using the CPython-generated table for every
// code point whose full case folding differs from itself. Go's strings.ToLower
// is not a substitute (ß→ss, ﬁ→fi, ς→σ, KELVIN SIGN→k …).
func CaseFold(s string) string {
	var b strings.Builder
	b.Grow(len(s))
	for _, r := range s {
		if folded, ok := casefoldTable[r]; ok {
			b.WriteString(folded)
		} else {
			b.WriteRune(r)
		}
	}
	return b.String()
}

// AuthRefusal mirrors chat.auth_refusal: nil when the session is authenticated,
// unlocked and local, otherwise the shared prefix plus the action's verb
// (unknown actions fall back to "view").
func AuthRefusal(session map[string]any, action string) *string {
	verb, ok := AuthVerbs[action]
	if !ok {
		verb = AuthVerbs["view"]
	}
	if len(session) == 0 || !truthy(session["authenticated"]) || truthy(session["locked"]) ||
		!truthy(session["local"]) {
		refusal := AuthRefusalPrefix + verb
		return &refusal
	}
	return nil
}

// ChatTags is parse_chat_tags' result.
type ChatTags struct {
	SupervisorMessages []string
	RememberRequests   []string
}

// ToDict mirrors the Python dict shape.
func (t ChatTags) ToDict() map[string]any {
	return map[string]any{
		"supervisor_messages": t.SupervisorMessages,
		"remember_requests":   t.RememberRequests,
	}
}

// ParseChatTags mirrors chat.parse_chat_tags: findall on both tag regexes and
// strip every captured body. A reply of "" / nil yields empty slices.
func ParseChatTags(reply string) ChatTags {
	extract := func(re *regexp.Regexp) []string {
		out := []string{}
		for _, match := range re.FindAllStringSubmatch(reply, -1) {
			out = append(out, pythonStrip(match[1]))
		}
		return out
	}
	return ChatTags{SupervisorMessages: extract(supervisorTagRE), RememberRequests: extract(rememberTagRE)}
}

// RememberRule mirrors cards.remember_rule (spec §5.4 R7): the trimmed rule is
// refused ("empty rule" or the guardrail text) when empty or conflicting, kept
// once when already present, otherwise appended to profile["remembered_rules"].
// It mutates the caller's profile map like the owner's dict.
func RememberRule(profile map[string]any, rule string) (bool, *string) {
	text := pythonStrip(rule)
	if text == "" {
		reason := "empty rule"
		return false, &reason
	}
	if ruleConflictRE.MatchString(text) {
		reason := SystemBlockedReply
		return false, &reason
	}
	rules := ruleList(profile["remembered_rules"])
	for _, existing := range rules {
		if existing == text {
			return true, nil
		}
	}
	rules = append(rules, text)
	profile["remembered_rules"] = rules
	return true, nil
}

// ruleList reads profile["remembered_rules"] as the owner's list of strings
// (None/missing → empty; non-strings are skipped, see the package doc).
func ruleList(value any) []string {
	switch v := value.(type) {
	case []string:
		return append([]string{}, v...)
	case []any:
		out := make([]string, 0, len(v))
		for _, item := range v {
			if s, ok := item.(string); ok {
				out = append(out, s)
			}
		}
		return out
	default:
		return []string{}
	}
}

// ChatStep is the routing branch chat.send took.
type ChatStep int

// The three early/late branches of chat.send.
const (
	// StepRefused: auth refusal, the model is NOT called.
	StepRefused ChatStep = iota
	// StepEmpty: the message is blank, the model is NOT called.
	StepEmpty
	// StepModel: build Messages and call the model.
	StepModel
)

// ChatPlan is chat.send's pure routing decision up to the model call.
type ChatPlan struct {
	Step         ChatStep
	Reply        string
	ModelCalled  bool
	ModelRef     string
	SystemPrompt string
	Messages     []map[string]any
}

// PlanChat mirrors chat.send up to the model call, in owner order:
//  1. auth_refusal(session, "chat") → refused envelope (no model call);
//  2. the employee lookup (a nil card is EMPLOYEE_NOT_FOUND, raised BEFORE the
//     empty-message check, exactly like get_employee);
//  3. blank message → empty envelope (no model call);
//  4. model_ref = card model_ref or default_model_ref; neither → MODEL_NOT_CONFIGURED;
//  5. system prompt + "\n老板教过的规矩：" + rules joined by "；";
//  6. [system, *history, user].
func PlanChat(employeeID string, card map[string]any, defaultModelRef string, profile map[string]any,
	history []map[string]any, userText string, session map[string]any) (ChatPlan, error) {
	if refusal := AuthRefusal(session, "chat"); refusal != nil {
		return ChatPlan{Step: StepRefused, Reply: *refusal, ModelCalled: false}, nil
	}
	if card == nil {
		// The lookup happens BEFORE the empty-message check in the owner; the
		// EMPLOYEE_NOT_FOUND decision itself is employeelogic's.
		return ChatPlan{}, employeelogic.GetEmployee(nil, employeeID, false)
	}
	if pythonStrip(userText) == "" {
		return ChatPlan{Step: StepEmpty, Reply: "", ModelCalled: false}, nil
	}
	modelRef := pythonStrip(stringOf(card["model_ref"]))
	if modelRef == "" {
		// NOTE: the owner keeps the configured default VERBATIM here
		// (`(card.get("model_ref") or "").strip() or self.default_model_ref`),
		// so a whitespace-only default is truthy and reaches the model layer —
		// mirrored as-is. The dispatch resolver, by contrast, strips both sides.
		modelRef = defaultModelRef
	}
	if modelRef == "" {
		name := stringOf(card["name"])
		return ChatPlan{}, newError("MODEL_NOT_CONFIGURED",
			fmt.Sprintf("%s的模型没配好（没有可用的默认模型）", name))
	}
	rules := ruleList(profile["remembered_rules"])
	system := ChatSystemPrompt
	if len(rules) > 0 {
		system += "\n老板教过的规矩：" + strings.Join(rules, "；")
	}
	messages := make([]map[string]any, 0, len(history)+2)
	messages = append(messages, map[string]any{"role": "system", "content": system})
	messages = append(messages, history...)
	messages = append(messages, map[string]any{"role": "user", "content": userText})
	return ChatPlan{Step: StepModel, ModelCalled: true, ModelRef: modelRef,
		SystemPrompt: system, Messages: messages}, nil
}

// ChatReplyResult is chat.send's post-model decision.
type ChatReplyResult struct {
	Reply              string
	SupervisorMessages []string
	Remembered         []string
	RefusedRules       []string
	// Profile is the updated profile to persist (nil when no workspace root is
	// configured, i.e. when the owner skips the remember path entirely).
	Profile map[string]any
	// WroteProfile mirrors `if changed: write_profile(...)`.
	WroteProfile bool
}

// ApplyChatReply mirrors chat.send after the stream: parse the tags, and — only
// when a workspace root is configured — apply [记住:…] through remember_rule,
// collecting the accepted rules and the refusal reasons (the owner's
// `reason or SYSTEM_BLOCKED_REPLY`). One refused rule never blocks the others.
func ApplyChatReply(reply string, profile map[string]any, workspaceRootSet bool) ChatReplyResult {
	tags := ParseChatTags(reply)
	result := ChatReplyResult{Reply: reply,
		SupervisorMessages: tags.SupervisorMessages, Remembered: []string{}, RefusedRules: []string{}}
	if len(tags.RememberRequests) > 0 && workspaceRootSet {
		updated := make(map[string]any, len(profile)+1)
		for k, v := range profile {
			updated[k] = v
		}
		for _, rule := range tags.RememberRequests {
			ok, reason := RememberRule(updated, rule)
			if ok {
				result.Remembered = append(result.Remembered, rule)
				result.WroteProfile = true
			} else {
				if reason != nil && *reason != "" {
					result.RefusedRules = append(result.RefusedRules, *reason)
				} else {
					result.RefusedRules = append(result.RefusedRules, SystemBlockedReply)
				}
			}
		}
		result.Profile = updated
	}
	return result
}

// AppendHistory mirrors the tail of chat.send: append the exchange then
// `del history[:-HISTORY_LIMIT]` (keep the last 40 items).
func AppendHistory(history []map[string]any, userText, reply string) []map[string]any {
	history = append(history, map[string]any{"role": "user", "content": userText})
	history = append(history, map[string]any{"role": "assistant", "content": reply})
	if len(history) > HistoryLimit {
		history = history[len(history)-HistoryLimit:]
	}
	return history
}

// ChatResponse mirrors chat.send's return envelope.
func ChatResponse(reply string, modelCalled bool, supervisorMessages, remembered, refusedRules []string) map[string]any {
	if supervisorMessages == nil {
		supervisorMessages = []string{}
	}
	if remembered == nil {
		remembered = []string{}
	}
	if refusedRules == nil {
		refusedRules = []string{}
	}
	return map[string]any{
		"reply": reply, "model_called": modelCalled,
		"supervisor_messages": supervisorMessages, "remembered": remembered,
		"refused_rules": refusedRules,
	}
}

// ChatTimeoutResponse mirrors the timeout branch: the fixed reply with
// model_called=true and empty tag lists.
func ChatTimeoutResponse() map[string]any {
	return ChatResponse(ChatTimeoutReply, true, nil, nil, nil)
}

// ChatGate mirrors the router's `if chat is None: HTTPException(403,
// {"code": "FEATURE_DISABLED", ...})`.
func ChatGate(wired bool) error {
	if wired {
		return nil
	}
	return newError(ChatDisabledCode, ChatDisabledMessage)
}

// ChatLogLine mirrors _append_chat_log's line:
// json.dumps({"user":…, "assistant":…}, ensure_ascii=False) + "\n".
// The file IO (workspace_root/employees/<id>/chat.jsonl, mkdir, append) stays
// with the caller.
func ChatLogLine(userText, reply string) string {
	return `{"user": ` + jsonString(userText) + `, "assistant": ` + jsonString(reply) + "}\n"
}

func jsonString(s string) string {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false) // ensure_ascii=False keeps <,>,& literal
	_ = enc.Encode(s)
	return strings.TrimSuffix(buf.String(), "\n")
}
