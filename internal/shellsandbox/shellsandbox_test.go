package shellsandbox

// Cross-language alignment tests for the shell-sandbox policy port. Every pin
// struct is filled by pins_test.go, which testdata/gen_test_pins.py generates from
// testdata/probe_shellsandbox.out.jsonl — the captured output of the REAL
// services/tools/sandbox.py ProcessSandbox on CPython 3.12.10 win32 (Linux
// branches exercised by emulating sys.platform/os.name and pathlib.Path; the
// result envelopes come from real local run_python executions).
//
// The probe's `env` case is not pinned (interpreter/platform banner).

import (
	"encoding/hex"
	"errors"
	"reflect"
	"testing"
)

type hostPin struct {
	name   string
	host   Host
	status Status
	ok     bool
	// backend on success, otherwise the SANDBOX_UNAVAILABLE envelope.
	backend       string
	code          string
	message       string
	retryable     bool
	effectOutcome string
}

type prefixPin struct {
	name       string
	workspace  string
	executable string
	basePrefix string
	prefix     string
	existing   []string
	want       []string
}

type limitsPin struct {
	timeoutMS   int64
	memoryLimit int64
	maxOutput   int64
	want        Limits
}

type argvCase struct {
	method     string
	command    string
	code       string
	workspace  string
	timeoutMS  int64
	linux      bool
	osName     string
	bwrap      string
	comspec    string
	executable string
	basePrefix string
	prefix     string
	existing   []string
}

type argvPin struct {
	name         string
	cfg          argvCase
	ok           bool
	argv         []string
	backend      string
	stdinIsNone  bool
	cancelIsNone bool
	workspace    string
	timeoutMS    int64
	code         string
	message      string
}

type decodePin struct{ name, hex, want string }

type sleepPin struct{ delta, want float64 }

type chunkSpec struct{ stream, hex string }

type expectedResult struct {
	stdout              string
	stderr              string
	timedOut            bool
	cancelled           bool
	outputTruncated     bool
	originalOutputBytes int64
	returnedOutputBytes int64
	sandbox             string
	sandboxed           bool
	resourceLimits      string
	exitCode            *int64
}

type resultPin struct {
	name           string
	maxOutputBytes int64
	cancel         bool
	chunks         []chunkSpec
	want           expectedResult
}

func int64Ptr(v int64) *int64 { return &v }

func members(xs []string) map[string]bool {
	m := map[string]bool{}
	for _, x := range xs {
		m[x] = true
	}
	return m
}

func checkToolError(t *testing.T, name string, err error, code, message string, retryable bool, effectOutcome string) {
	t.Helper()
	var te *Error
	if !errors.As(err, &te) {
		t.Fatalf("%s: expected *toolslogic.Error, got %T: %v", name, err, err)
	}
	if te.Code != code || te.Message != message || te.Retryable != retryable || te.EffectOutcome != effectOutcome {
		t.Errorf("%s error = {code:%s message:%q retryable:%v outcome:%s}; "+
			"Python-verified {code:%s message:%q retryable:%v outcome:%s}",
			name, te.Code, te.Message, te.Retryable, te.EffectOutcome,
			code, message, retryable, effectOutcome)
	}
	if len(te.Details) != 0 {
		t.Errorf("%s details = %v; Python-verified {}", name, te.Details)
	}
}

func TestHostCrossLanguage(t *testing.T) {
	for _, pin := range hostPins {
		if got := pin.host.Status(); got != pin.status {
			t.Errorf("%s Status() = %+v; Python-verified %+v", pin.name, got, pin.status)
		}
		wantDict := map[string]any{
			"backend": pin.status.Backend, "sandboxed": pin.status.Sandboxed,
			"bwrap_available": pin.status.BwrapAvailable,
		}
		if pin.status.Warning != "" {
			wantDict["warning"] = pin.status.Warning
		}
		if got := pin.host.Status().ToDict(); !reflect.DeepEqual(got, wantDict) {
			t.Errorf("%s Status().ToDict() = %v; Python-verified %v", pin.name, got, wantDict)
		}

		backend, err := pin.host.ResolveBackend()
		if !pin.ok {
			checkToolError(t, pin.name, err, pin.code, pin.message, pin.retryable, pin.effectOutcome)
			if te, ok := err.(*Error); ok && te.HTTPStatus() != 503 {
				t.Errorf("%s HTTPStatus() = %d; router-verified 503", pin.name, te.HTTPStatus())
			}
			continue
		}
		if err != nil || backend != pin.backend {
			t.Errorf("%s ResolveBackend() = %q,%v; Python-verified %q", pin.name, backend, err, pin.backend)
		}
	}
}

func TestPrefixCrossLanguage(t *testing.T) {
	for _, pin := range prefixPins {
		existing := members(pin.existing)
		layout := BindLayout{
			BwrapPath:  "/usr/bin/bwrap",
			Workspace:  pin.workspace,
			Candidates: BindCandidates(pin.executable, pin.basePrefix, pin.prefix),
			Exists:     func(p string) bool { return existing[p] },
		}
		if got := BwrapPrefix(layout); !reflect.DeepEqual(got, pin.want) {
			t.Errorf("%s BwrapPrefix() = %v; Python-verified %v", pin.name, got, pin.want)
		}
	}
}

func TestLimitsCrossLanguage(t *testing.T) {
	for _, pin := range limitsPins {
		if got := ResourceLimits(pin.timeoutMS, pin.memoryLimit, pin.maxOutput); got != pin.want {
			t.Errorf("ResourceLimits(%d, %d, %d) = %+v; Python-verified %+v",
				pin.timeoutMS, pin.memoryLimit, pin.maxOutput, got, pin.want)
		}
	}
}

func TestArgvCrossLanguage(t *testing.T) {
	for _, pin := range argvPins {
		cfg := pin.cfg
		host := Host{Linux: cfg.linux, OSName: cfg.osName, BwrapPath: cfg.bwrap,
			AllowWindowsFallback: true}
		backend, err := host.ResolveBackend()
		if err != nil {
			t.Fatalf("%s: ResolveBackend() err = %v", pin.name, err)
		}
		var prefix []string
		if backend == Bubblewrap {
			existing := members(cfg.existing)
			prefix = BwrapPrefix(BindLayout{
				BwrapPath:  cfg.bwrap,
				Workspace:  cfg.workspace,
				Candidates: BindCandidates(cfg.executable, cfg.basePrefix, cfg.prefix),
				Exists:     func(p string) bool { return existing[p] },
			})
		}
		var argv []string
		if cfg.method == "shell" {
			argv = ShellArgv(backend, cfg.command, prefix, cfg.comspec)
		} else {
			argv = PythonArgv(backend, cfg.executable, cfg.code, prefix)
		}
		if !pin.ok {
			t.Fatalf("%s: unexpected error case", pin.name)
		}
		if !reflect.DeepEqual(argv, pin.argv) {
			t.Errorf("%s argv = %v; Python-verified %v", pin.name, argv, pin.argv)
		}
		if backend != pin.backend {
			t.Errorf("%s backend = %q; Python-verified %q", pin.name, backend, pin.backend)
		}
		if got := normalizePurePath(cfg.workspace); got != pin.workspace {
			t.Errorf("%s workspace = %q; Python-verified %q", pin.name, got, pin.workspace)
		}
		if pin.timeoutMS != cfg.timeoutMS {
			t.Errorf("%s timeout_ms = %d; Python-verified %d", pin.name, pin.timeoutMS, cfg.timeoutMS)
		}
		// run_shell passes no stdin and no cancel event; run_python's stdin is nil
		// too when stdin_data is omitted (both owner call sites in the probe).
		if !pin.stdinIsNone || !pin.cancelIsNone {
			t.Errorf("%s stdin/cancel flags = %v/%v; Python-verified none/none",
				pin.name, pin.stdinIsNone, pin.cancelIsNone)
		}
	}
}

func TestDecodeCrossLanguage(t *testing.T) {
	for _, pin := range decodePins {
		raw, err := hex.DecodeString(pin.hex)
		if err != nil {
			t.Fatalf("bad hex %q: %v", pin.hex, err)
		}
		if got := DecodeUTF8Replace(raw); got != pin.want {
			t.Errorf("DecodeUTF8Replace(%s) = %q; Python-verified %q", pin.name, got, pin.want)
		}
	}
}

func TestSleepCrossLanguage(t *testing.T) {
	for _, pin := range sleepPins {
		if got := PollSleep(pin.delta, 0); got != pin.want {
			t.Errorf("PollSleep(delta=%v) = %v; Python-verified %v", pin.delta, got, pin.want)
		}
	}
}

func resultView(r Result) expectedResult {
	return expectedResult{
		stdout:              r.Stdout,
		stderr:              r.Stderr,
		timedOut:            r.TimedOut,
		cancelled:           r.Cancelled,
		outputTruncated:     r.OutputTruncated,
		originalOutputBytes: r.OriginalOutputBytes,
		returnedOutputBytes: r.ReturnedOutputBytes,
		sandbox:             r.Sandbox,
		sandboxed:           r.Sandboxed(),
		resourceLimits:      r.ResourceLimits,
		exitCode:            r.ExitCode,
	}
}

func TestResultCrossLanguage(t *testing.T) {
	for _, pin := range resultPins {
		var got Result
		if pin.cancel {
			got = CancelledResult(pin.want.sandbox)
		} else {
			budget := NewOutputBudget(pin.maxOutputBytes)
			for _, chunk := range pin.chunks {
				raw, err := hex.DecodeString(chunk.hex)
				if err != nil {
					t.Fatalf("%s: bad chunk hex %q: %v", pin.name, chunk.hex, err)
				}
				budget.Add(chunk.stream, raw)
			}
			exitCode := int64(0)
			if pin.want.exitCode != nil {
				exitCode = *pin.want.exitCode
			}
			got = CompletedResult(pin.want.sandbox, exitCode, budget, pin.want.timedOut, 0)
			if pin.want.exitCode == nil {
				// The probe excluded the killed child's timing-dependent status.
				got.ExitCode = nil
			}
		}
		if view := resultView(got); !reflect.DeepEqual(view, pin.want) {
			t.Errorf("%s result = %+v; Python-verified %+v", pin.name, view, pin.want)
		}
		dict := got.ToDict()
		dict["duration_ms"] = int64(0)
		if view := viewFromDict(t, dict); !reflect.DeepEqual(view, pin.want) {
			t.Errorf("%s ToDict() = %+v; Python-verified %+v", pin.name, view, pin.want)
		}
	}
}

// viewFromDict projects SandboxResult.to_dict back onto expectedResult so the
// pinned dict values (not just the struct fields) are checked.
func viewFromDict(t *testing.T, d map[string]any) expectedResult {
	t.Helper()
	var view expectedResult
	str := func(key string) string {
		s, ok := d[key].(string)
		if !ok {
			t.Fatalf("%s is %T, want string", key, d[key])
		}
		return s
	}
	num := func(key string) int64 {
		n, ok := d[key].(int64)
		if !ok {
			t.Fatalf("%s is %T, want int64", key, d[key])
		}
		return n
	}
	boolean := func(key string) bool {
		b, ok := d[key].(bool)
		if !ok {
			t.Fatalf("%s is %T, want bool", key, d[key])
		}
		return b
	}
	view.stdout = str("stdout")
	view.stderr = str("stderr")
	view.timedOut = boolean("timed_out")
	view.cancelled = boolean("cancelled")
	view.outputTruncated = boolean("output_truncated")
	view.originalOutputBytes = num("original_output_bytes")
	view.returnedOutputBytes = num("returned_output_bytes")
	view.sandbox = str("sandbox")
	view.sandboxed = boolean("sandboxed")
	view.resourceLimits = str("resource_limits")
	switch code := d["exit_code"].(type) {
	case nil:
	case int64:
		view.exitCode = &code
	default:
		t.Fatalf("exit_code is %T, want nil or int64", d["exit_code"])
	}
	return view
}

func TestShapeCrossLanguage(t *testing.T) {
	got := CancelledResult(NotSandboxed)
	wantKeys := append([]string{}, shapeKeys...)
	for i := 1; i < len(wantKeys); i++ {
		for j := i; j > 0 && wantKeys[j] < wantKeys[j-1]; j-- {
			wantKeys[j], wantKeys[j-1] = wantKeys[j-1], wantKeys[j]
		}
	}
	if keys := dictKeys(got.ToDict()); !reflect.DeepEqual(keys, wantKeys) {
		t.Errorf("ToDict() keys = %v; Python-verified %v", keys, shapeKeys)
	}
	if got.Sandboxed() != shapeSandboxed {
		t.Errorf("CancelledResult(NOT_SANDBOXED).Sandboxed() = %v; Python-verified %v",
			got.Sandboxed(), shapeSandboxed)
	}
	if bubble := CancelledResult(Bubblewrap); !bubble.Sandboxed() {
		t.Error("CancelledResult(BUBBLEWRAP).Sandboxed() = false; owner: only bubblewrap is")
	}
	if label := ResourceLimitsLabel(Bubblewrap); label != ResourceLimitsRlimit {
		t.Errorf("ResourceLimitsLabel(BUBBLEWRAP) = %q; owner-verified %q", label, ResourceLimitsRlimit)
	}
	if label := ResourceLimitsLabel(NotSandboxed); label != ResourceLimitsNotApplied {
		t.Errorf("ResourceLimitsLabel(NOT_SANDBOXED) = %q; owner-verified %q", label, ResourceLimitsNotApplied)
	}
}

func dictKeys(m map[string]any) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	for i := 1; i < len(keys); i++ {
		for j := i; j > 0 && keys[j] < keys[j-1]; j-- {
			keys[j], keys[j-1] = keys[j-1], keys[j]
		}
	}
	return keys
}

// TestOutputBudgetAccounting pins the reader-thread cap arithmetic directly: the
// retained prefix is max(0, max-used) bytes per chunk and Overflow fires on the
// ORIGINAL byte count (exactly max_bytes is not an overflow).
func TestOutputBudgetAccounting(t *testing.T) {
	budget := NewOutputBudget(4)
	budget.Add("stdout", []byte("0123"))
	if string(budget.Stdout) != "0123" || budget.Overflow {
		t.Errorf("exact cap: stdout=%q overflow=%v; owner: no overflow", budget.Stdout, budget.Overflow)
	}
	budget.Add("stderr", []byte("456"))
	if string(budget.Stdout) != "0123" || len(budget.Stderr) != 0 || !budget.Overflow {
		t.Errorf("over cap: stdout=%q stderr=%q overflow=%v; owner: no room, overflow",
			budget.Stdout, budget.Stderr, budget.Overflow)
	}
	if budget.Original != 7 {
		t.Errorf("Original = %d; owner counts every byte (7)", budget.Original)
	}
	if got := budget.Max; got != 4 {
		t.Errorf("Max = %d", got)
	}
	if r := CompletedResult(NotSandboxed, 0, budget, false, 0); r.ReturnedOutputBytes != 4 {
		t.Errorf("ReturnedOutputBytes = %d; owner counts retained raw bytes (4)", r.ReturnedOutputBytes)
	}
}
