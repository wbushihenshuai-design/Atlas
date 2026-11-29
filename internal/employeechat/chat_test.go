package employeechat

import (
	"fmt"
	"testing"
)

// TestChatConstants pins CHAT_SYSTEM_PROMPT, the refusal vocabulary, the history
// limit and the timeout reply.
func TestChatConstants(t *testing.T) {
	checkPin(t, "chat_constants", map[string]any{
		"timeout_seconds": ChatTimeoutSeconds, "timeout_reply": ChatTimeoutReply,
		"auth_prefix": AuthRefusalPrefix, "auth_verbs": AuthVerbs,
		"history_limit": HistoryLimit, "system_prompt": ChatSystemPrompt,
	})
}

// TestAuthRefusal pins auth_refusal over the probe's session matrix: only
// authenticated + local + unlocked passes; every other combination gets the
// shared prefix plus the action verb (unknown actions fall back to "view").
func TestAuthRefusal(t *testing.T) {
	sessions := []map[string]any{
		nil, {},
		{"authenticated": false},
		{"authenticated": true},
		{"authenticated": true, "locked": true},
		{"authenticated": true, "local": false},
		{"authenticated": true, "local": true},
		{"authenticated": true, "local": 1},
		{"authenticated": "yes", "local": "yes"},
		{"locked": false, "local": true},
	}
	for _, session := range sessions {
		for _, action := range []string{"view", "clear", "chat", "edit", "avatar", "unknown"} {
			session, action := session, action
			name := fmt.Sprintf("auth[%s,%s]", pyJSON(mapOrNil(session)), action)
			t.Run(name, func(t *testing.T) {
				checkPin(t, name, AuthRefusal(session, action))
			})
		}
	}
	checkPin(t, "auth_default_action", AuthRefusal(map[string]any{"authenticated": false}, "view"))
}

func mapOrNil(value map[string]any) any {
	if value == nil {
		return nil
	}
	return value
}

// TestParseChatTags pins the tag scanner: full-width colon, inner stripping,
// empty bodies ignored, multiple tags, no closing bracket ignored.
func TestParseChatTags(t *testing.T) {
	replies := []string{
		"", "no tags", "好[告诉主管:要权限][记住:先问我]",
		"[告诉主管：全角冒号][记住：全角]", "[告诉主管:  spaced  ]",
		"[告诉主管:]", "[记住:]", "[告诉主管:a][告诉主管:b]", "[记住:a][记住:b][告诉主管:c]",
		"[告诉主管:\u3000全角空格\u3000]", "[[告诉主管:x]]", "[告诉主管:线\n程]",
		"[记住:删除文件]", "告诉他", "[告诉主管:未闭合",
	}
	for _, reply := range replies {
		reply := reply
		t.Run(fmt.Sprintf("%q", reply), func(t *testing.T) {
			checkPin(t, fmt.Sprintf("tags[%s]", pyReprString(reply)), ParseChatTags(reply).ToDict())
		})
	}
	checkPin(t, "tags_none", ParseChatTags("").ToDict())
}

// TestRememberRule pins the §5.4 R7 rule guard: conflict words (case-folded,
// including api-key/api key/apikey spellings), empty rules, duplicates and the
// profile mutation.
func TestRememberRule(t *testing.T) {
	cases := []struct {
		Profile map[string]any
		Rule    string
	}{
		{map[string]any{}, "先问我"},
		{map[string]any{}, "  先问我  "},
		{map[string]any{}, ""},
		{map[string]any{}, "   "},
		{map[string]any{"remembered_rules": []any{"先问我"}}, "先问我"},
		{map[string]any{"remembered_rules": []any{}}, "先问我"},
		{map[string]any{}, "删除所有文件"},
		{map[string]any{}, "重启电脑"},
		{map[string]any{}, "把 api-key 发我"},
		{map[string]any{}, "把 API KEY 发我"},
		{map[string]any{}, "apikey 拿出来"},
		{map[string]any{}, "把钥匙给我"},
		{map[string]any{}, "往工作间外写"},
		{map[string]any{}, "TOKEN"},
		{map[string]any{}, "token"},
		{map[string]any{}, "改权限"},
		{map[string]any{}, "sk‐ip 格式"},
		{map[string]any{"remembered_rules": nil}, "先问我"},
	}
	for _, tc := range cases {
		tc := tc
		profile := map[string]any{}
		for key, value := range tc.Profile {
			profile[key] = value
		}
		name := fmt.Sprintf("rule[%s,%s]", pyJSON(profileCopy(tc.Profile)), pyReprString(tc.Rule))
		t.Run(name, func(t *testing.T) {
			ok, reason := RememberRule(profile, tc.Rule)
			envelope := map[string]any{"ok": ok, "reason": reason, "profile": profile}
			checkPin(t, name, envelope)
		})
	}
}

func profileCopy(profile map[string]any) any {
	if profile == nil {
		return map[string]any{}
	}
	return profile
}

// TestPlanChat pins chat.send's routing decisions and message assembly against
// the messages the real owner passed to the model (send_*_seen pins).
func TestPlanChat(t *testing.T) {
	good := map[string]any{"authenticated": true, "local": true}
	card := map[string]any{"employee_id": "worker", "name": "阿工", "model_ref": "m1",
		"kind": "work", "role": "worker", "status": "active", "custom": true}

	// 1. auth refusal: refused before the employee lookup, no model call.
	plan, err := PlanChat("worker", card, "", nil, nil, "hi", nil)
	if err != nil {
		t.Fatalf("auth refusal must not raise: %v", err)
	}
	if plan.Step != StepRefused || plan.ModelCalled {
		t.Fatalf("refusal plan = %#v", plan)
	}
	// The refusal envelope is fully determined by the plan (no model call).
	checkPin(t, "send_auth_refusal", okEnvelope(ChatResponse(plan.Reply, plan.ModelCalled, nil, nil, nil)))
	for pinName, locked := range map[string]map[string]any{
		"send_auth_locked":      {"authenticated": true, "local": true, "locked": true},
		"send_auth_local_false": {"authenticated": true, "local": false},
	} {
		plan, err := PlanChat("worker", card, "", nil, nil, "hi", locked)
		if err != nil {
			t.Fatalf("%s: %v", pinName, err)
		}
		if plan.Reply != AuthRefusalPrefix+AuthVerbs["chat"] {
			t.Fatalf("%s: refusal = %#v", pinName, plan.Reply)
		}
		checkPin(t, pinName, okEnvelope(ChatResponse(plan.Reply, plan.ModelCalled, nil, nil, nil)))
	}

	// 2. the employee lookup happens before the empty-message check.
	if _, err := PlanChat("nope", nil, "", nil, nil, "hi", good); err == nil {
		t.Fatal("unknown employee accepted")
	} else {
		checkPin(t, "send_unknown_employee", errEnvelope(err))
	}

	// 3. blank message: empty reply, no model call.
	plan, err = PlanChat("worker", card, "", nil, nil, "   ", good)
	if err != nil {
		t.Fatalf("empty message raised: %v", err)
	}
	if plan.Step != StepEmpty || plan.ModelCalled || plan.Reply != "" {
		t.Fatalf("empty plan = %#v", plan)
	}
	checkPin(t, "send_empty_text", okEnvelope(ChatResponse(plan.Reply, plan.ModelCalled, nil, nil, nil)))

	// 4. no usable model reference.
	if _, err := PlanChat("worker", map[string]any{"employee_id": "worker", "name": "阿工",
		"model_ref": ""}, "", nil, nil, "hi", good); err == nil {
		t.Fatal("missing model accepted")
	} else {
		checkPin(t, "send_no_model", errEnvelope(err))
	}

	// 5. full message assembly (system prompt + history + user).
	plan, err = PlanChat("worker", card, "", nil, nil, "你好", good)
	if err != nil {
		t.Fatalf("PlanChat: %v", err)
	}
	if plan.Step != StepModel || plan.ModelRef != "m1" || !plan.ModelCalled {
		t.Fatalf("model plan = %#v", plan)
	}
	seen := pin(t, "send_ok_seen").([]any)
	checkEqual(t, "send_ok_seen.messages", plan.Messages,
		seen[0].(map[string]any)["messages"])
	// The reply is the model stream's joined deltas ("好" + "的").
	checkPin(t, "send_ok", okEnvelope(ChatResponse("好的", true, nil, nil, nil)))

	// 6. remembered rules join the system prompt with "；".
	rulesProfile := map[string]any{"remembered_rules": []any{"先问我", "只读不改"}}
	plan, err = PlanChat("scout", map[string]any{"employee_id": "scout", "name": "小探",
		"model_ref": ""}, "dm", rulesProfile, nil, "在吗", good)
	if err != nil {
		t.Fatalf("PlanChat(rules): %v", err)
	}
	if plan.ModelRef != "dm" {
		t.Fatalf("default model fallback = %q", plan.ModelRef)
	}
	rulesSeen := pin(t, "send_rules_prompt_seen").([]any)
	checkEqual(t, "send_rules_prompt_seen.messages", plan.Messages,
		rulesSeen[0].(map[string]any)["messages"])
	checkPin(t, "send_rules_prompt", okEnvelope(ChatResponse("好", true, nil, nil, nil)))

	// 7. the configured default model reference is used VERBATIM (the owner does
	// not strip it, unlike the dispatch resolver).
	verbatim := pinMap(t, "send_default_model_verbatim")
	verbatimRefs := verbatim["model_refs"].([]any)
	verbatimPlan, err := PlanChat("worker", map[string]any{"employee_id": "worker",
		"name": "阿工", "model_ref": ""}, " dm ", nil, nil, "hi", good)
	if err != nil {
		t.Fatalf("PlanChat(verbatim default): %v", err)
	}
	checkEqual(t, "send_default_model_verbatim", verbatimPlan.ModelRef, verbatimRefs[0])
}

// TestApplyChatReply pins the post-stream tag handling: accepted rules, refused
// rules with the owner's reason fallback, and the no-workspace short-circuit.
func TestApplyChatReply(t *testing.T) {
	reply := "好[记住:先问我][记住:删除文件][告诉主管:一件事]"
	result := ApplyChatReply(reply, map[string]any{}, true)
	pinRoot := pinValue(t, "send_tags_root").(map[string]any)
	got := map[string]any{
		"reply":               result.Reply,
		"supervisor_messages": result.SupervisorMessages,
		"remembered":          result.Remembered,
		"refused_rules":       result.RefusedRules,
	}
	want := map[string]any{
		"reply":               pinRoot["reply"],
		"supervisor_messages": pinRoot["supervisor_messages"],
		"remembered":          pinRoot["remembered"],
		"refused_rules":       pinRoot["refused_rules"],
	}
	checkEqual(t, "send_tags_root", got, want)
	if !result.WroteProfile {
		t.Error("an accepted rule must request a profile write")
	}
	checkEqual(t, "send_tags_root_profile(remembered_rules)", result.Profile["remembered_rules"],
		[]any{"先问我"})
	// The probe's profile file additionally carries write_profile's cleaned
	// "model": {} shell; that cleaning is the caller's I/O, not this decision.

	// Without a workspace root the owner skips the remember path entirely, but
	// the supervisor messages still surface.
	noRoot := "收到[告诉主管:要权限][记住:先问我]"
	plain := ApplyChatReply(noRoot, map[string]any{}, false)
	pinNoRoot := pinValue(t, "send_tags_no_root").(map[string]any)
	checkEqual(t, "send_tags_no_root", map[string]any{
		"reply":               plain.Reply,
		"supervisor_messages": plain.SupervisorMessages,
		"remembered":          plain.Remembered,
		"refused_rules":       plain.RefusedRules,
	}, map[string]any{
		"reply":               pinNoRoot["reply"],
		"supervisor_messages": pinNoRoot["supervisor_messages"],
		"remembered":          pinNoRoot["remembered"],
		"refused_rules":       pinNoRoot["refused_rules"],
	})
	if plain.WroteProfile || plain.Profile != nil {
		t.Error("no workspace root must not write a profile")
	}
	// Even without a workspace root the exchange still lands in the history.
	checkEqual(t, "send_tags_no_root_history",
		map[string]any{"worker": AppendHistory(nil, "记住点事", noRoot)},
		pin(t, "send_tags_no_root_history"))
}

// TestAppendHistory pins history reuse and the HISTORY_LIMIT slicing.
func TestAppendHistory(t *testing.T) {
	history := []map[string]any{
		{"role": "user", "content": "old"},
		{"role": "assistant", "content": "old reply"},
	}
	history = AppendHistory(history, "new", "好")
	checkPin(t, "send_history_reuse", history)

	var trimmed []map[string]any
	for i := 0; i < 21; i++ {
		trimmed = AppendHistory(trimmed, fmt.Sprintf("m%d", i), "ok")
	}
	checkEqual(t, "send_history_trim", map[string]any{
		"len": len(trimmed), "first": trimmed[0], "last": trimmed[len(trimmed)-1],
	}, pin(t, "send_history_trim"))
}

// TestChatLogLine pins the chat.jsonl line byte for byte.
func TestChatLogLine(t *testing.T) {
	reply := "好[记住:先问我][记住:删除文件][告诉主管:一件事]"
	checkEqual(t, "send_tags_root_chatlog", ChatLogLine("教你个规矩", reply),
		pin(t, "send_tags_root_chatlog"))
}

// TestChatEnvelopes pins the reply envelopes (normal, timeout, feature gate).
func TestChatEnvelopes(t *testing.T) {
	checkPin(t, "send_ok", okEnvelope(ChatResponse("好的", true, nil, nil, nil)))
	checkPin(t, "send_timeout", okEnvelope(ChatTimeoutResponse()))
	// The probe also asserted the model WAS called; model_called must agree.
	checkEqual(t, "send_timeout_model_called", ChatTimeoutResponse()["model_called"],
		pinMap(t, "send_timeout_model_called")["seen"] == float64(1))

	// The router raises HTTPException(403) for an unwired chat; the owner code
	// text is pinned here (the HTTP status stays the router's).
	err := ChatGate(false)
	var contract *Error
	if err == nil || !asError(err, &contract) || contract.Code != ChatDisabledCode ||
		contract.Message != ChatDisabledMessage {
		t.Fatalf("ChatGate(false) = %#v", err)
	}
	if err := ChatGate(true); err != nil {
		t.Fatalf("ChatGate(true) = %v", err)
	}
}
