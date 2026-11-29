package toolapproval

// Cross-language alignment: every value in pins_test.go is a Python-verified
// pin produced by executing the REAL services/tools approval code
// (ToolService._issue_approval / _check_approval / _action_hash / _fingerprint /
// _approval_projection / approve / deny / approval_status plus router._ERROR_STATUS)
// on CPython 3.12.10 (win32) from the repo root via
// internal/toolapproval/testdata/probe_toolapproval.py, with no source
// modification: only the clock (frozen, injected) and new_id (deterministic
// counter) are replaced in memory. The captured output lives in
// testdata/probe_toolapproval.out.jsonl (two consecutive runs are
// byte-identical); pins_test.go is regenerated from it by
// testdata/gen_test_pins.py.
//
// The Go side replays the same scenarios through Store with the same frozen
// clock and the same deterministic apr_ id counter, so approval ids, hashes,
// timestamps and projection shapes must match byte for byte. Nothing here
// re-validates ToolCall: that contract lives in internal/toolslogic.
//
// Representational notes (see the package doc for the full list):
//   - Python None is Go nil, so a pinned null in a projection/error is compared
//     against an untyped nil entry of the same map.
//   - The probe's forced, contract-violating refs (extra/missing keys, a
//     non-dict ref, a non-string approved_by, naive timestamps) are unreachable
//     through toolslogic.FromDict but reachable by building a Call literal — the
//     same bypass the probe uses (object.__setattr__). The one exception is the
//     non-dict ref: Call.ApprovalRef is typed map[string]any, so the empty
//     object FromDict produces for that input is replayed instead; both violate
//     the six-key set and pin the same APPROVAL_INVALID outcome.

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"reflect"
	"sync"
	"testing"
	"time"

	"atlas/internal/toolslogic"
)

// Probe fixtures (verbatim from probe_toolapproval.py).
const (
	probeWS       = "ws_019b0000-0000-7000-8000-000000000002"
	probeWS2      = "ws_019b0000-0000-7000-8000-0000000000ff"
	probeRun      = "run_019b0000-0000-7000-8000-000000000003"
	probeRun2     = "run_019b0000-0000-7000-8000-000000000004"
	probeUser     = "usr_019b0000-0000-7000-8000-000000000005"
	probeUser2    = "usr_019b0000-0000-7000-8000-000000000006"
	probeSvc      = "svc_019b0000-0000-7000-8000-000000000007"
	probeChn      = "chn_019b0000-0000-7000-8000-000000000008"
	probeCallID   = "call_019b0000-0000-7000-8000-000000000001"
	probeReqID    = "req_019b0000-0000-7000-8000-000000000001"
	probeDeadline = "2026-01-02T04:00:00Z"
	probeIdemKey  = "probe-idem-key-1"
	// probeNaiveTimestamp is a bare fromisoformat form without an offset: the
	// probe uses it to drive the fail-closed timestamp branch.
	probeNaiveTimestamp = "2026-01-02T03:04:05"
)

// probeTTL is approval_ttl_seconds in the probe (expires_at = frozen + 5min).
const probeTTL = int64(300)

var probeScopes = []any{"tools:execute", "artifacts:read", "artifacts:write"}

// probePrincipal mirrors the probe's user_principal(principal_id, kind).
func probePrincipal(principalID, kind string) map[string]any {
	return map[string]any{
		"principal_id": principalID, "kind": kind, "scopes": append([]any{}, probeScopes...),
	}
}

// probeCallSpec carries the make_call keyword overrides the probe uses.
type probeCallSpec struct {
	arguments   map[string]any
	approvalRef map[string]any
	principal   map[string]any
	tool        map[string]string
	workspaceID string
	runID       string
}

// defaultProbeArguments is make_call's default arguments object.
func defaultProbeArguments() map[string]any {
	return map[string]any{"path": "victim.txt", "if_match": "etag-1"}
}

// call mirrors probe_toolapproval.py make_call. A nil Arguments/Principal/Tool
// field means "probe default"; an explicitly empty map is kept as-is.
func (s probeCallSpec) call() toolslogic.Call {
	call := toolslogic.Call{
		CallID: probeCallID, RequestID: probeReqID,
		RunID: probeRun, WorkspaceID: probeWS,
		Principal:      probePrincipal(probeUser, "user"),
		Tool:           map[string]string{"name": "delete_path", "version": "1.0.0"},
		Arguments:      defaultProbeArguments(),
		IdempotencyKey: probeIdemKey, DeadlineAt: probeDeadline,
		TimeoutMs: 20000, Attempt: 1,
	}
	if s.arguments != nil {
		call.Arguments = s.arguments
	}
	if s.approvalRef != nil {
		call.ApprovalRef = s.approvalRef
	}
	if s.principal != nil {
		call.Principal = s.principal
	}
	if s.tool != nil {
		call.Tool = s.tool
	}
	if s.workspaceID != "" {
		call.WorkspaceID = s.workspaceID
	}
	if s.runID != "" {
		call.RunID = s.runID
	}
	return call
}

// probeClock is the injected clock plus the deterministic new_id the probe
// pins against: apr_00000000-0000-0000-0000-%012d, counter starting at 1 for
// every scenario (the probe's reset_ids()).
type probeClock struct {
	now    time.Time
	issued int
}

func probeTime(t *testing.T, iso string) time.Time {
	t.Helper()
	parsed, err := toolslogic.ParseRFC3339(iso)
	if err != nil {
		t.Fatalf("bad probe timestamp %q: %v", iso, err)
	}
	return parsed
}

func newProbeClock(t *testing.T, iso string) *probeClock {
	t.Helper()
	return &probeClock{now: probeTime(t, iso)}
}

func (c *probeClock) Now() time.Time { return c.now }

func (c *probeClock) SetNow(t *testing.T, iso string) {
	t.Helper()
	c.now = probeTime(t, iso)
}

func (c *probeClock) NewID(prefix string) string {
	c.issued++
	return fmt.Sprintf("%s_00000000-0000-0000-0000-%012d", prefix, c.issued)
}

// store mirrors the probe's service(): a fresh ToolService approval store with
// id counter reset and approval_policy unset.
func (c *probeClock) store(t *testing.T) *Store {
	t.Helper()
	store, err := NewStore(probeTTL, c.Now, c.NewID)
	if err != nil {
		t.Fatalf("NewStore(%d): %v", probeTTL, err)
	}
	return store
}

var (
	probeRegistryOnce sync.Once
	probeRegistry     *toolslogic.Registry
	probeRegistryErr  error
)

// probeSpec mirrors spec(name) = ToolRegistry().get(name, "1.0.0").
func probeSpec(t *testing.T, name string) toolslogic.Spec {
	t.Helper()
	probeRegistryOnce.Do(func() { probeRegistry, probeRegistryErr = toolslogic.NewRegistry(nil) })
	if probeRegistryErr != nil {
		t.Fatalf("tool registry: %v", probeRegistryErr)
	}
	spec, err := probeRegistry.Get(name, "1.0.0")
	if err != nil {
		t.Fatalf("spec(%q): %v", name, err)
	}
	return spec
}

// pinScope is the table of pins one test is responsible for. Its Cleanup fails
// the test if a declared pin is never compared (a silently dropped scenario) or
// if an undeclared pin is compared (a typo).
type pinScope struct {
	t    *testing.T
	want map[string]bool
	seen map[string]bool
}

func newPinScope(t *testing.T, names ...string) *pinScope {
	t.Helper()
	scope := &pinScope{t: t, want: make(map[string]bool, len(names)), seen: map[string]bool{}}
	for _, name := range names {
		scope.want[name] = true
	}
	t.Cleanup(func() {
		for name := range scope.want {
			if !scope.seen[name] {
				t.Errorf("pin %q declared but never checked", name)
			}
		}
		for name := range scope.seen {
			if !scope.want[name] {
				t.Errorf("pin %q checked but not declared", name)
			}
		}
	})
	return scope
}

// check compares one replayed output with its Python-verified pin.
func (s *pinScope) check(name string, got any) {
	s.t.Helper()
	s.seen[name] = true
	want, ok := approvalPins[name]
	if !ok {
		s.t.Fatalf("no Python-verified pin for %q", name)
	}
	if !reflect.DeepEqual(got, want) {
		s.t.Errorf("%s\n Go     = %#v\n Python = %#v", name, got, want)
	}
}

// pinOK mirrors call_error's success projection.
func pinOK(value any) map[string]any { return map[string]any{"ok": true, "value": value} }

// pinError mirrors the probe's err_dict: the ToolError fields plus the router
// status. LegacyText "" stands for Python None (see toolslogic.Error), and an
// empty Details map stands for ToolError's `details or {}`.
func pinError(e *toolslogic.Error) map[string]any {
	var details map[string]any
	if len(e.Details) > 0 {
		details = e.Details
	} else {
		details = map[string]any{}
	}
	var legacy any // Python None
	if e.LegacyText != "" {
		legacy = e.LegacyText
	}
	return map[string]any{
		"ok": false, "kind": "ToolError", "code": e.Code, "message": e.Message,
		"retryable": e.Retryable, "effect_outcome": e.EffectOutcome,
		"details": details, "status": int64(e.HTTPStatus()), "legacy_text": legacy,
	}
}

// pinResult mirrors the probe's result_dict for a CheckApproval outcome (nil
// means "proceed to execution").
func pinResult(call toolslogic.Call, outcome *Outcome) map[string]any {
	if outcome == nil {
		return map[string]any{"result": nil}
	}
	return map[string]any{"result": map[string]any{
		"status": outcome.Status, "text": outcome.Text,
		"error":  toolslogic.PublicError(call, outcome.Error),
		"effect": map[string]any{"outcome": outcome.EffectOutcome, "retry_safe": outcome.RetrySafe},
	}}
}

func mustIssue(t *testing.T, store *Store, call toolslogic.Call) map[string]any {
	t.Helper()
	projection, err := store.Issue(call)
	if err != nil {
		t.Fatalf("Issue: %v", err)
	}
	return projection
}

func mustApprove(t *testing.T, store *Store, approvalID, approvedBy string) map[string]any {
	t.Helper()
	ref, err := store.Approve(approvalID, approvedBy)
	if err != nil {
		t.Fatalf("Approve(%s, %s): %v", approvalID, approvedBy, err)
	}
	return ref
}

func mustDeny(t *testing.T, store *Store, approvalID string) map[string]any {
	t.Helper()
	result, err := store.Deny(approvalID)
	if err != nil {
		t.Fatalf("Deny(%s): %v", approvalID, err)
	}
	return result
}

func mustStatus(t *testing.T, store *Store, approvalID string) map[string]any {
	t.Helper()
	projection, err := store.Status(approvalID)
	if err != nil {
		t.Fatalf("Status(%s): %v", approvalID, err)
	}
	return projection
}

// mustCheck replays one _check_approval decision.
func mustCheck(t *testing.T, store *Store, call toolslogic.Call, spec toolslogic.Spec,
	policy func(toolslogic.Call, toolslogic.Spec) bool) map[string]any {
	t.Helper()
	outcome, err := store.CheckApproval(call, spec, policy)
	if err != nil {
		t.Fatalf("CheckApproval: %v", err)
	}
	return pinResult(call, outcome)
}

// approvalFlow mirrors the probe's approval_flow: issue + approve.
func approvalFlow(t *testing.T, store *Store, call toolslogic.Call, approvedBy string) map[string]any {
	t.Helper()
	pending := mustIssue(t, store, call)
	return mustApprove(t, store, pending["approval_id"].(string), approvedBy)
}

// approvalIDOf reads a projection/ref's approval_id.
func approvalIDOf(t *testing.T, value map[string]any) string {
	t.Helper()
	id, ok := value["approval_id"].(string)
	if !ok {
		t.Fatalf("approval_id missing or not a string: %#v", value)
	}
	return id
}

// ------------------------------------------------------------------ 1. hashes

func TestActionHashFingerprintPins(t *testing.T) {
	scope := newPinScope(t,
		"hash[basic]", "hash[nested]", "hash[unicode]", "hash[empty_args]",
		"hash[run_diff]", "hash[ws_diff]", "hash[tool_extra]", "hash[tool_version]",
		"hash[float_arg]", "hash[int_arg]",
	)
	cases := []struct {
		name string
		spec probeCallSpec
	}{
		{"hash[basic]", probeCallSpec{}},
		{"hash[nested]", probeCallSpec{arguments: map[string]any{
			"path": "a/b.txt", "if_match": "e",
			"meta": map[string]any{
				"n": int64(1), "f": 1.5, "flag": true, "none": nil,
				"list": []any{int64(1), "two", map[string]any{"z": int64(0)}},
			},
		}}},
		{"hash[unicode]", probeCallSpec{arguments: map[string]any{
			"path": "文档/目录.txt", "content": "行 1\n行 2", "emoji": "🚀",
		}}},
		{"hash[empty_args]", probeCallSpec{arguments: map[string]any{}}},
		{"hash[run_diff]", probeCallSpec{runID: probeRun2}},
		{"hash[ws_diff]", probeCallSpec{workspaceID: probeWS2}},
		{"hash[tool_extra]", probeCallSpec{
			tool: map[string]string{"name": "write_file", "version": "1.0.0", "extra": "x"},
		}},
		{"hash[tool_version]", probeCallSpec{
			tool: map[string]string{"name": "delete_path", "version": "1.0.1"},
		}},
		{"hash[float_arg]", probeCallSpec{arguments: map[string]any{"path": "p", "n": 3.0}}},
		{"hash[int_arg]", probeCallSpec{arguments: map[string]any{"path": "p", "n": int64(3)}}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			call := tc.spec.call()
			action, err := ActionHash(call)
			if err != nil {
				t.Fatalf("ActionHash: %v", err)
			}
			fingerprint, err := Fingerprint(call)
			if err != nil {
				t.Fatalf("Fingerprint: %v", err)
			}
			scope.check(tc.name, map[string]any{
				"action_sha256": action, "fingerprint": fingerprint,
			})
		})
	}
}

// TestActionHashCanonicalJSONIndependentHash re-derives the pinned digests from
// the literal canonical JSON that CPython's
// json.dumps(..., ensure_ascii=False, sort_keys=True, separators=(",", ":"))
// produces for the same fixtures, so a pin that merely round-tripped a wrong Go
// encoder cannot pass. 3.0 vs 3 are included because Python's float repr inside
// the hash is load-bearing ("3.0" vs "3").
func TestActionHashCanonicalJSONIndependentHash(t *testing.T) {
	canonical := map[string]string{
		"hash[basic]":      `{"arguments":{"if_match":"etag-1","path":"victim.txt"},"tool":{"name":"delete_path","version":"1.0.0"},"workspace_id":"ws_019b0000-0000-7000-8000-000000000002"}`,
		"hash[float_arg]":  `{"arguments":{"n":3.0,"path":"p"},"tool":{"name":"delete_path","version":"1.0.0"},"workspace_id":"ws_019b0000-0000-7000-8000-000000000002"}`,
		"hash[int_arg]":    `{"arguments":{"n":3,"path":"p"},"tool":{"name":"delete_path","version":"1.0.0"},"workspace_id":"ws_019b0000-0000-7000-8000-000000000002"}`,
		"hash[nested]":     `{"arguments":{"if_match":"e","meta":{"f":1.5,"flag":true,"list":[1,"two",{"z":0}],"n":1,"none":null},"path":"a/b.txt"},"tool":{"name":"delete_path","version":"1.0.0"},"workspace_id":"ws_019b0000-0000-7000-8000-000000000002"}`,
		"hash[unicode]":    `{"arguments":{"content":"行 1\n行 2","emoji":"🚀","path":"文档/目录.txt"},"tool":{"name":"delete_path","version":"1.0.0"},"workspace_id":"ws_019b0000-0000-7000-8000-000000000002"}`,
		"hash[empty_args]": `{"arguments":{},"tool":{"name":"delete_path","version":"1.0.0"},"workspace_id":"ws_019b0000-0000-7000-8000-000000000002"}`,
	}
	for name, text := range canonical {
		pin, ok := approvalPins[name].(map[string]any)
		if !ok {
			t.Fatalf("pin %q is not an object", name)
		}
		sum := sha256.Sum256([]byte(text))
		if got := hex.EncodeToString(sum[:]); got != pin["action_sha256"] {
			t.Errorf("%s: SHA-256 of the Python canonical JSON = %s; pinned %v", name, got, pin["action_sha256"])
		}
	}
}

// -------------------------------------------------------------- 2. issue/ttl

func TestIssueApprovalPins(t *testing.T) {
	scope := newPinScope(t,
		"issue[fresh]", "issue[reuse]", "issue[reuse_same_id]", "issue[expired_pending]",
		"issue[args_diff]", "issue[ws_diff]", "issue[approved_not_reused]",
		"issue[denied_not_reused]", "ttl_invalid",
	)
	clock := newProbeClock(t, probeFrozenNow)
	store := clock.store(t)
	call := probeCallSpec{}.call()

	first := mustIssue(t, store, call)
	scope.check("issue[fresh]", first)
	reuse := mustIssue(t, store, call)
	scope.check("issue[reuse]", reuse)
	scope.check("issue[reuse_same_id]", map[string]any{
		"same": first["approval_id"] == reuse["approval_id"],
	})

	// The pending record's expires_at is frozen + 300s; past it a fresh record
	// is issued instead of reused.
	clock.SetNow(t, probeExpiredNow)
	scope.check("issue[expired_pending]", mustIssue(t, store, call))
	clock.SetNow(t, probeFrozenNow)

	scope.check("issue[args_diff]", mustIssue(t, store,
		probeCallSpec{arguments: map[string]any{"path": "other.txt", "if_match": "etag-1"}}.call()))
	scope.check("issue[ws_diff]", mustIssue(t, store,
		probeCallSpec{workspaceID: probeWS2}.call()))

	// An approved record is no longer pending, so it is not reusable...
	approvedStore := newProbeClock(t, probeFrozenNow).store(t)
	pending := mustIssue(t, approvedStore, call)
	mustApprove(t, approvedStore, approvalIDOf(t, pending), probeUser)
	scope.check("issue[approved_not_reused]", mustIssue(t, approvedStore, call))

	// ...and neither is a denied one.
	deniedStore := newProbeClock(t, probeFrozenNow).store(t)
	deniedPending := mustIssue(t, deniedStore, call)
	mustDeny(t, deniedStore, approvalIDOf(t, deniedPending))
	scope.check("issue[denied_not_reused]", mustIssue(t, deniedStore, call))

	// approval_ttl_seconds < 1 raises the owner's bare ValueError, not a
	// ToolError (the probe pins kind "ValueError" and its message).
	if _, err := NewStore(0, nil, nil); err == nil {
		t.Fatalf("NewStore(0) accepted a non-positive TTL")
	} else {
		var toolErr *toolslogic.Error
		if errors.As(err, &toolErr) {
			t.Errorf("NewStore(0) returned a contract ToolError (%s); Python raises a bare ValueError", toolErr.Code)
		}
		scope.check("ttl_invalid", map[string]any{
			"ok": false, "kind": "ValueError", "err": err.Error(),
		})
	}
}

// ----------------------------------------------------------- 3. projections

func TestProjectionAndConsumePins(t *testing.T) {
	scope := newPinScope(t,
		"projection[pending]", "projection[approved]", "approve[ref]", "check[valid_consume]",
		"projection[consumed]", "deny[pending]", "projection[denied]",
		"deny[approved]", "projection[denied_after_approved]",
	)
	call := probeCallSpec{}.call()
	clock := newProbeClock(t, probeFrozenNow)
	store := clock.store(t)

	pending := mustIssue(t, store, call)
	approvalID := approvalIDOf(t, pending)
	scope.check("projection[pending]", mustStatus(t, store, approvalID))
	ref := mustApprove(t, store, approvalID, probeUser)
	scope.check("projection[approved]", mustStatus(t, store, approvalID))
	scope.check("approve[ref]", ref)

	// The valid ref consumes the record and lets execution proceed.
	consuming := probeCallSpec{approvalRef: ref}.call()
	scope.check("check[valid_consume]", mustCheck(t, store, consuming, probeSpec(t, "delete_path"), nil))
	scope.check("projection[consumed]", mustStatus(t, store, approvalID))

	// Denial from pending, and from approved-but-not-yet-consumed.
	deniedStore := newProbeClock(t, probeFrozenNow).store(t)
	deniedPending := approvalIDOf(t, mustIssue(t, deniedStore, call))
	scope.check("deny[pending]", mustDeny(t, deniedStore, deniedPending))
	scope.check("projection[denied]", mustStatus(t, deniedStore, deniedPending))

	deniedAfterApproveStore := newProbeClock(t, probeFrozenNow).store(t)
	deniedAfterApprove := approvalIDOf(t, mustIssue(t, deniedAfterApproveStore, call))
	mustApprove(t, deniedAfterApproveStore, deniedAfterApprove, probeUser)
	scope.check("deny[approved]", mustDeny(t, deniedAfterApproveStore, deniedAfterApprove))
	scope.check("projection[denied_after_approved]", mustStatus(t, deniedAfterApproveStore, deniedAfterApprove))
}

// --------------------------------------------------------- 4. check_approval

func TestCheckApprovalPins(t *testing.T) {
	scope := newPinScope(t,
		"check[not_required]", "check[policy_false_no_issue]", "check[pending]", "check[policy_true]",
		"ref[user]", "check[valid]", "check[reused]", "check[reused_record_status]",
		"check[changed_args]", "check[expired_ref]", "check[inverted_window]",
		"check[forged]", "check[extra_key]", "check[missing_key]", "check[non_dict_ref]",
		"check[nonstr_approver]", "check[svc_approver]", "check[unserializable_args]",
		"check[workspace_mismatch]", "check[hash_mismatch]", "check[record_binding_mismatch]",
		"check[record_workspace_mismatch]", "check[record_hash_mismatch]",
		"check[record_approver_mismatch]", "check[record_expiry_mismatch]",
		"check[service_self_redeem]", "check[service_other_user_redeem]",
		"check[denied_record]", "check[unparseable_time]", "check[unparseable_record_time]",
	)
	base := probeCallSpec{}.call()
	baseArgs := probeCallSpec{arguments: map[string]any{"path": "a.txt"}}.call()

	// Not gated: read_file is approval "never"; write_file is approval "policy"
	// with NO policy callback, so nothing is issued (the store stays empty).
	store := newProbeClock(t, probeFrozenNow).store(t)
	scope.check("check[not_required]",
		mustCheck(t, store, baseArgs, probeSpec(t, "read_file"), nil))
	scope.check("check[policy_false_no_issue]",
		mustCheck(t, store, base, probeSpec(t, "write_file"), nil))

	// Gated with no ref: a pending approval is issued (apr_...001).
	store = newProbeClock(t, probeFrozenNow).store(t)
	scope.check("check[pending]", mustCheck(t, store, base, probeSpec(t, "delete_path"), nil))

	// "policy" + a callback that returns true also gates and issues.
	store = newProbeClock(t, probeFrozenNow).store(t)
	scope.check("check[policy_true]", mustCheck(t, store, base, probeSpec(t, "write_file"),
		func(toolslogic.Call, toolslogic.Spec) bool { return true }))

	// A valid user approval consumes; the same ref is then rejected.
	store = newProbeClock(t, probeFrozenNow).store(t)
	ref := approvalFlow(t, store, base, probeUser)
	scope.check("ref[user]", ref)
	scope.check("check[valid]",
		mustCheck(t, store, probeCallSpec{approvalRef: ref}.call(), probeSpec(t, "delete_path"), nil))
	scope.check("check[reused]",
		mustCheck(t, store, probeCallSpec{approvalRef: ref}.call(), probeSpec(t, "delete_path"), nil))
	scope.check("check[reused_record_status]", map[string]any{
		"status": mustStatus(t, store, approvalIDOf(t, ref))["status"],
	})

	// The ref is bound to the exact action hash, so changed args are rejected.
	store = newProbeClock(t, probeFrozenNow).store(t)
	ref = approvalFlow(t, store, base, probeUser)
	changed := probeCallSpec{
		arguments:   map[string]any{"path": "other.txt", "if_match": "etag-1"},
		approvalRef: ref,
	}.call()
	scope.check("check[changed_args]", mustCheck(t, store, changed, probeSpec(t, "delete_path"), nil))

	// The ref also expires with the record it points at.
	clock := newProbeClock(t, probeFrozenNow)
	store = clock.store(t)
	ref = approvalFlow(t, store, base, probeUser)
	clock.SetNow(t, probeExpiredNow)
	scope.check("check[expired_ref]",
		mustCheck(t, store, probeCallSpec{approvalRef: ref}.call(), probeSpec(t, "delete_path"), nil))
	clock.SetNow(t, probeFrozenNow)

	// An inverted approved_at/expires_at window (only reachable by corrupting the
	// record) is rejected; the ref must mirror the corruption to reach the check.
	store = newProbeClock(t, probeFrozenNow).store(t)
	ref = approvalFlow(t, store, base, probeUser)
	corrupted := map[string]any{}
	for key, value := range ref {
		corrupted[key] = value
	}
	corrupted["approved_at"] = probeExpiredNow
	store.records[approvalIDOf(t, ref)].ApprovedAt = probeExpiredNow
	scope.check("check[inverted_window]", mustCheck(t, store,
		probeCallSpec{approvalRef: corrupted}.call(), probeSpec(t, "delete_path"), nil))

	// Forged ref for an approval id the store never issued.
	store = newProbeClock(t, probeFrozenNow).store(t)
	forgedAction, err := ActionHash(base)
	if err != nil {
		t.Fatalf("ActionHash: %v", err)
	}
	forged := map[string]any{
		"approval_id": "apr_00000000-0000-0000-0000-0000000000ff", "workspace_id": probeWS,
		"action_sha256": forgedAction, "approved_by": probeUser,
		"approved_at": probeFrozenNow, "expires_at": "2099-01-01T00:00:00Z",
	}
	scope.check("check[forged]",
		mustCheck(t, store, probeCallSpec{approvalRef: forged}.call(), probeSpec(t, "delete_path"), nil))

	// Contract-violating ref shapes, which only a Call literal can carry.
	extra := map[string]any{"extra": int64(1)}
	for key, value := range forged {
		extra[key] = value
	}
	scope.check("check[extra_key]",
		mustCheck(t, store, probeCallSpec{approvalRef: extra}.call(), probeSpec(t, "delete_path"), nil))
	missing := map[string]any{}
	for key, value := range forged {
		if key != "approved_at" {
			missing[key] = value
		}
	}
	scope.check("check[missing_key]",
		mustCheck(t, store, probeCallSpec{approvalRef: missing}.call(), probeSpec(t, "delete_path"), nil))
	// Python force-feeds the string "not-a-dict"; a typed ApprovalRef cannot hold
	// a non-object, so the empty object FromDict produces stands in — both fail
	// the six-key set.
	scope.check("check[non_dict_ref]",
		mustCheck(t, store, probeCallSpec{approvalRef: map[string]any{}}.call(), probeSpec(t, "delete_path"), nil))
	nonStr := map[string]any{"approved_by": int64(1)}
	for key, value := range forged {
		nonStr[key] = value
	}
	nonStr["approved_by"] = int64(1)
	scope.check("check[nonstr_approver]",
		mustCheck(t, store, probeCallSpec{approvalRef: nonStr}.call(), probeSpec(t, "delete_path"), nil))
	serviceApprover := map[string]any{"approved_by": probeSvc}
	for key, value := range forged {
		serviceApprover[key] = value
	}
	serviceApprover["approved_by"] = probeSvc
	scope.check("check[svc_approver]",
		mustCheck(t, store, probeCallSpec{approvalRef: serviceApprover}.call(), probeSpec(t, "delete_path"), nil))

	// A ref with the wrong key set never reaches the action hash, so arguments
	// that cannot be serialized still fail closed (pins the lazy hash ordering;
	// Go has no Python set, so an unsupported channel stands in for it and
	// ActionHash would report "unsupported JSON value type" if it were called).
	store = newProbeClock(t, probeFrozenNow).store(t)
	unserializable := probeCallSpec{
		arguments:   map[string]any{"path": "x", "weird": make(chan int)},
		approvalRef: extra,
	}.call()
	scope.check("check[unserializable_args]",
		mustCheck(t, store, unserializable, probeSpec(t, "delete_path"), nil))

	// Mismatches against a real approved record: workspace, action hash, and one
	// recorded field (approved_at).
	store = newProbeClock(t, probeFrozenNow).store(t)
	ref = approvalFlow(t, store, base, probeUser)
	badWorkspace := withField(ref, "workspace_id", probeWS2)
	scope.check("check[workspace_mismatch]",
		mustCheck(t, store, probeCallSpec{approvalRef: badWorkspace}.call(), probeSpec(t, "delete_path"), nil))
	badHash := withField(ref, "action_sha256", repeatHex64())
	scope.check("check[hash_mismatch]",
		mustCheck(t, store, probeCallSpec{approvalRef: badHash}.call(), probeSpec(t, "delete_path"), nil))
	badApprovedAt := withField(ref, "approved_at", probeExpiredNow)
	scope.check("check[record_binding_mismatch]",
		mustCheck(t, store, probeCallSpec{approvalRef: badApprovedAt}.call(), probeSpec(t, "delete_path"), nil))

	// Every stored-field equality is its own conjunct: corrupt exactly one field
	// (the ref stays untouched) and that comparison rejects the ref.
	bindingCases := []struct {
		name    string
		corrupt func(record *Record)
	}{
		{"check[record_workspace_mismatch]", func(r *Record) { r.WorkspaceID = probeWS2 }},
		{"check[record_hash_mismatch]", func(r *Record) { r.ActionSHA256 = repeatHex64() }},
		{"check[record_approver_mismatch]", func(r *Record) { r.ApprovedBy = probeUser2 }},
		{"check[record_expiry_mismatch]", func(r *Record) { r.ExpiresAt = "2026-01-02T03:10:00.000Z" }},
	}
	for _, tc := range bindingCases {
		store = newProbeClock(t, probeFrozenNow).store(t)
		ref = approvalFlow(t, store, base, probeUser)
		tc.corrupt(store.records[approvalIDOf(t, ref)])
		scope.check(tc.name, mustCheck(t, store,
			probeCallSpec{approvalRef: ref}.call(), probeSpec(t, "delete_path"), nil))
	}

	// A service principal may not redeem an approval it signed itself, but may
	// redeem a user's.
	servicePrincipal := probePrincipal(probeUser, "service")
	store = newProbeClock(t, probeFrozenNow).store(t)
	serviceRef := approvalFlow(t, store, probeCallSpec{principal: servicePrincipal}.call(), probeUser)
	scope.check("check[service_self_redeem]", mustCheck(t, store,
		probeCallSpec{principal: servicePrincipal, approvalRef: serviceRef}.call(),
		probeSpec(t, "delete_path"), nil))
	store = newProbeClock(t, probeFrozenNow).store(t)
	userRef := approvalFlow(t, store, base, probeUser2)
	scope.check("check[service_other_user_redeem]", mustCheck(t, store,
		probeCallSpec{principal: servicePrincipal, approvalRef: userRef}.call(),
		probeSpec(t, "delete_path"), nil))

	// A denied record rejects a ref that matches every recorded field (the
	// approver fields are still None).
	store = newProbeClock(t, probeFrozenNow).store(t)
	deniedPending := mustIssue(t, store, base)
	mustDeny(t, store, approvalIDOf(t, deniedPending))
	deniedRef := map[string]any{
		"approval_id": deniedPending["approval_id"], "workspace_id": deniedPending["workspace_id"],
		"action_sha256": deniedPending["action_sha256"], "approved_by": probeUser,
		"approved_at": probeFrozenNow, "expires_at": deniedPending["expires_at"],
	}
	scope.check("check[denied_record]",
		mustCheck(t, store, probeCallSpec{approvalRef: deniedRef}.call(), probeSpec(t, "delete_path"), nil))

	// A naive (offset-less) timestamp in the ref fails closed.
	store = newProbeClock(t, probeFrozenNow).store(t)
	unparseablePending := mustIssue(t, store, base)
	mustDeny(t, store, approvalIDOf(t, unparseablePending))
	unparseable := map[string]any{
		"approval_id": unparseablePending["approval_id"], "workspace_id": unparseablePending["workspace_id"],
		"action_sha256": unparseablePending["action_sha256"], "approved_by": probeUser,
		"approved_at": probeNaiveTimestamp, "expires_at": unparseablePending["expires_at"],
	}
	scope.check("check[unparseable_time]",
		mustCheck(t, store, probeCallSpec{approvalRef: unparseable}.call(), probeSpec(t, "delete_path"), nil))

	// ...and when the STORED approved_at is unparseable too, the ref matches the
	// record and only the timestamp parse rejects (the service's try/except path).
	store = newProbeClock(t, probeFrozenNow).store(t)
	ref = approvalFlow(t, store, base, probeUser)
	store.records[approvalIDOf(t, ref)].ApprovedAt = probeNaiveTimestamp
	corruptTime := withField(ref, "approved_at", probeNaiveTimestamp)
	scope.check("check[unparseable_record_time]",
		mustCheck(t, store, probeCallSpec{approvalRef: corruptTime}.call(), probeSpec(t, "delete_path"), nil))
}

// withField copies a ref and replaces one field.
func withField(ref map[string]any, key string, value any) map[string]any {
	out := make(map[string]any, len(ref))
	for name, item := range ref {
		out[name] = item
	}
	out[key] = value
	return out
}

// repeatHex64 mirrors the probe's "0" * 64 pinned hash mismatch.
func repeatHex64() string {
	out := make([]byte, 64)
	for i := range out {
		out[i] = '0'
	}
	return string(out)
}

// -------------------------------------------------- 5. approve/deny/status

func TestApproveDenyStatusPins(t *testing.T) {
	scope := newPinScope(t,
		"approve[unknown]", "approve[svc_approver]", "approve[chn_approver]", "approve[bad_approver]",
		"approve[not_pending_denied]", "approve[ok]", "approve[twice]", "approve[expired]",
		"approve[expired_bad_approver]",
		"deny[unknown]", "deny[twice]", "deny[after_consume]", "deny[after_approve]",
		"status[unknown]", "status[consumed]", "status[denied]",
	)
	base := probeCallSpec{}.call()
	unknownID := "apr_00000000-0000-0000-0000-0000000000ff"

	// approve() failure precedence: unknown id, then approver identity, then
	// record status. The same pending record is reused across those failures.
	clock := newProbeClock(t, probeFrozenNow)
	store := clock.store(t)
	pending := mustIssue(t, store, base)
	approvalID := approvalIDOf(t, pending)
	expectApprovalError(t, scope, "approve[unknown]", func() error {
		_, err := store.Approve(unknownID, probeUser)
		return err
	})
	expectApprovalError(t, scope, "approve[svc_approver]", func() error {
		_, err := store.Approve(approvalID, probeSvc)
		return err
	})
	expectApprovalError(t, scope, "approve[chn_approver]", func() error {
		_, err := store.Approve(approvalID, probeChn)
		return err
	})
	expectApprovalError(t, scope, "approve[bad_approver]", func() error {
		_, err := store.Approve(approvalID, "nope")
		return err
	})
	mustDeny(t, store, approvalID)
	expectApprovalError(t, scope, "approve[not_pending_denied]", func() error {
		_, err := store.Approve(approvalID, probeUser)
		return err
	})

	// Success, then a second approve of the now-approved record.
	store = newProbeClock(t, probeFrozenNow).store(t)
	approvalID = approvalIDOf(t, mustIssue(t, store, base))
	expectApprovalOK(t, scope, "approve[ok]", func() (any, error) { return store.Approve(approvalID, probeUser) })
	expectApprovalError(t, scope, "approve[twice]", func() error {
		_, err := store.Approve(approvalID, probeUser)
		return err
	})

	// A pending approval past its expiry cannot be approved.
	clock = newProbeClock(t, probeFrozenNow)
	store = clock.store(t)
	expiringID := approvalIDOf(t, mustIssue(t, store, base))
	clock.SetNow(t, probeExpiredNow)
	expectApprovalError(t, scope, "approve[expired]", func() error {
		_, err := store.Approve(expiringID, probeUser)
		return err
	})
	clock.SetNow(t, probeFrozenNow)

	// Precedence: the approver-identity guard runs BEFORE the expiry guard, so an
	// expired approval presented by a non-user reports the approver error.
	clock = newProbeClock(t, probeFrozenNow)
	store = clock.store(t)
	approvalID = approvalIDOf(t, mustIssue(t, store, base))
	clock.SetNow(t, probeExpiredNow)
	expectApprovalError(t, scope, "approve[expired_bad_approver]", func() error {
		_, err := store.Approve(approvalID, "nope")
		return err
	})
	clock.SetNow(t, probeFrozenNow)

	// deny() matrix: unknown, denied twice, and after consumption.
	store = newProbeClock(t, probeFrozenNow).store(t)
	expectApprovalError(t, scope, "deny[unknown]", func() error {
		_, err := store.Deny(unknownID)
		return err
	})
	approvalID = approvalIDOf(t, mustIssue(t, store, base))
	mustDeny(t, store, approvalID)
	expectApprovalError(t, scope, "deny[twice]", func() error {
		_, err := store.Deny(approvalID)
		return err
	})

	store = newProbeClock(t, probeFrozenNow).store(t)
	approvalID = approvalIDOf(t, mustIssue(t, store, base))
	ref := mustApprove(t, store, approvalID, probeUser)
	if _, err := store.CheckApproval(probeCallSpec{approvalRef: ref}.call(), probeSpec(t, "delete_path"), nil); err != nil {
		t.Fatalf("CheckApproval (consume): %v", err)
	}
	expectApprovalError(t, scope, "deny[after_consume]", func() error {
		_, err := store.Deny(approvalID)
		return err
	})
	expectApprovalError(t, scope, "status[unknown]", func() error {
		_, err := store.Status(unknownID)
		return err
	})
	expectApprovalOK(t, scope, "status[consumed]", func() (any, error) { return store.Status(approvalID) })

	// Denial is still possible while approved (not yet consumed).
	store = newProbeClock(t, probeFrozenNow).store(t)
	approvalID = approvalIDOf(t, mustIssue(t, store, base))
	mustApprove(t, store, approvalID, probeUser)
	expectApprovalOK(t, scope, "deny[after_approve]", func() (any, error) { return store.Deny(approvalID) })
	expectApprovalOK(t, scope, "status[denied]", func() (any, error) { return store.Status(approvalID) })
}

// expectApprovalError pins a call_error-style failure: the ToolError shape and
// the router status derived from it.
func expectApprovalError(t *testing.T, scope *pinScope, name string, fn func() error) {
	t.Helper()
	err := fn()
	if err == nil {
		t.Fatalf("%s: expected a ToolError, got nil", name)
	}
	var toolErr *toolslogic.Error
	if !errors.As(err, &toolErr) {
		t.Fatalf("%s: expected *toolslogic.Error, got %T: %v", name, err, err)
	}
	scope.check(name, pinError(toolErr))
}

// expectApprovalOK pins a call_error-style success: {"ok": true, "value": ...}.
func expectApprovalOK(t *testing.T, scope *pinScope, name string, fn func() (any, error)) {
	t.Helper()
	value, err := fn()
	if err != nil {
		t.Fatalf("%s: unexpected error: %v", name, err)
	}
	scope.check(name, pinOK(value))
}

// ------------------------------------------------------------ 6. router map

func TestRouterStatusPins(t *testing.T) {
	if len(approvalRouterStatus) == 0 {
		t.Fatal("approvalRouterStatus is empty")
	}
	for code, want := range approvalRouterStatus {
		err := &toolslogic.Error{Code: code}
		if got := err.HTTPStatus(); got != want {
			t.Errorf("HTTPStatus(%s) = %d; Python _ERROR_STATUS = %d", code, got, want)
		}
	}
	if _, ok := approvalRouterStatus["APPROVAL_REQUIRED"]; ok {
		t.Fatal("APPROVAL_REQUIRED is in _ERROR_STATUS; Python falls back to 500 for it")
	}
	if got := (&toolslogic.Error{Code: "APPROVAL_REQUIRED"}).HTTPStatus(); got != int(probeApprovalRequiredStatus) {
		t.Errorf("HTTPStatus(APPROVAL_REQUIRED) = %d; Python fallback = %d", got, probeApprovalRequiredStatus)
	}
}

// ---------------------------------------------------------- 7. toolslogic seam

// TestFromDictIntegration proves the two ports compose: a contract-shaped
// ToolCall decoded by toolslogic.FromDict (the entry point the HTTP layer uses)
// hashes and gates exactly like the probe's directly-constructed ToolCall. It
// intentionally does NOT re-test the contract validation itself.
func TestFromDictIntegration(t *testing.T) {
	value := map[string]any{
		"call_id": probeCallID, "request_id": probeReqID,
		"run_id": probeRun, "workspace_id": probeWS,
		"principal":       probePrincipal(probeUser, "user"),
		"tool":            map[string]any{"name": "delete_path", "version": "1.0.0"},
		"arguments":       defaultProbeArguments(),
		"idempotency_key": probeIdemKey, "deadline_at": probeDeadline,
		"timeout_ms": int64(20000), "attempt": int64(1), "approval_ref": nil,
	}
	call, err := toolslogic.FromDict(value)
	if err != nil {
		t.Fatalf("FromDict: %v", err)
	}
	action, err := ActionHash(call)
	if err != nil {
		t.Fatalf("ActionHash: %v", err)
	}
	hashPin, ok := approvalPins["hash[basic]"].(map[string]any)
	if !ok {
		t.Fatal(`pin "hash[basic]" is not an object`)
	}
	if action != hashPin["action_sha256"] {
		t.Errorf("FromDict call action_sha256 = %s; Python-verified %v", action, hashPin["action_sha256"])
	}
	fingerprint, err := Fingerprint(call)
	if err != nil {
		t.Fatalf("Fingerprint: %v", err)
	}
	if fingerprint != hashPin["fingerprint"] {
		t.Errorf("FromDict call fingerprint = %s; Python-verified %v", fingerprint, hashPin["fingerprint"])
	}
	clock := newProbeClock(t, probeFrozenNow)
	store := clock.store(t)
	outcome, err := store.CheckApproval(call, probeSpec(t, "delete_path"), nil)
	if err != nil {
		t.Fatalf("CheckApproval: %v", err)
	}
	if !reflect.DeepEqual(pinResult(call, outcome), approvalPins["check[pending]"]) {
		t.Errorf("FromDict gate = %#v; Python-verified %#v",
			pinResult(call, outcome), approvalPins["check[pending]"])
	}
}

// --------------------------------------------------------------- 8. defaults

// TestNewStoreDefaults covers the two nil-injection defaults (wall clock and
// crypto/rand apr_ ids) that the frozen probe intentionally replaces; the shape
// assertions mirror models.new_id's "{prefix}_{uuid4}" contract rather than a
// pinned value.
func TestNewStoreDefaults(t *testing.T) {
	store, err := NewStore(probeTTL, nil, nil)
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	projection, err := store.Issue(probeCallSpec{}.call())
	if err != nil {
		t.Fatalf("Issue: %v", err)
	}
	approvalID, _ := projection["approval_id"].(string)
	if len(approvalID) != len("apr_")+36 || approvalID[:4] != "apr_" {
		t.Errorf("default approval id = %q; want apr_<uuid4>", approvalID)
	}
	for _, key := range []string{"created_at", "expires_at"} {
		value, _ := projection[key].(string)
		if _, err := toolslogic.ParseRFC3339(value); err != nil {
			t.Errorf("%s = %q is not RFC 3339 UTC: %v", key, value, err)
		}
	}
	// The default clock must place expires_at ttl seconds after created_at.
	created := probeTimestamp(t, projection["created_at"].(string))
	expires := probeTimestamp(t, projection["expires_at"].(string))
	if delta := expires.Sub(created); delta != time.Duration(probeTTL)*time.Second {
		t.Errorf("expires_at - created_at = %s; want %ds", delta, probeTTL)
	}
}

// probeTimestamp parses a projection timestamp.
func probeTimestamp(t *testing.T, iso string) time.Time {
	t.Helper()
	parsed, err := toolslogic.ParseRFC3339(iso)
	if err != nil {
		t.Fatalf("bad timestamp %q: %v", iso, err)
	}
	return parsed
}
