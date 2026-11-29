// Package shellsandbox is the Go port of the shell sandbox POLICY logic in
// services/tools/sandbox.py — ProcessSandbox's pure decisions. It is
// COMPLEMENTARY to internal/toolslogic, which already owns the other half of the
// same Python module:
//
//	toolslogic.DangerousCommandReason  the dangerous-command denylist pipeline
//	                                   (NFKC + str.lower + shlex + compact/
//	                                   squashed regexes) and ShellGuard's
//	                                   DANGEROUS_COMMAND envelope
//	toolslogic.ValidatePythonCode      run_python's non-empty/NUL code guard
//
// Neither is re-implemented here (including run_shell's pre-execution denylist
// call, whose ordering stays with the composed caller HOST). This package owns
// the rest of ProcessSandbox:
//
//   - status() / _backend(): the backend matrix. BUBBLEWRAP iff the host is Linux
//     (sys.platform.startswith("linux") AND os.name == "posix") and a bwrap binary
//     was found; otherwise NOT_SANDBOXED on Windows when allow_windows_fallback is
//     on (with the owner's warning string); otherwise UNAVAILABLE plus the
//     SANDBOX_UNAVAILABLE ToolError ("bubblewrap is required for Linux process
//     execution; no host fallback was used"). Host is data (Linux/OSName/
//     BwrapPath/AllowWindowsFallback), so the branch is testable off-host.
//   - _bwrap_prefix(): the working-dir confinement rules. A fixed sandbox argv
//     (--unshare-all/--die-with-parent/--new-session/proc/dev/tmpfs/clearenv, the
//     PATH/LANG/PYTHONIOENCODING/BLAS-thread-pin environment), read-only binds of
//     /usr /bin /sbin /lib /lib64 and the interpreter paths (sys.executable
//     parent, base_prefix, prefix) with the owner's three skip rules — source
//     missing, source == workspace, source CONTAINS the workspace — plus dedupe by
//     normalized path, then the read-write `--bind workspace /workspace --chdir
//     /workspace --` tail.
//   - _limits(): the rlimit arithmetic (RLIMIT_CPU = max(1, ceil(timeout_ms/1000)
//   - 1), hard limit +1, RLIMIT_AS = memory_limit, RLIMIT_NOFILE = 128,
//     RLIMIT_FSIZE = max(1 MiB, max_output_bytes)).
//   - run_shell/run_python argv construction: the COMSPEC host-fallback vector
//     ([COMSPEC or "cmd.exe", /d, /s, /c, command]) vs the bubblewrap vector
//     (prefix + ["/bin/sh", "-c", command]) and the interpreter vector
//     ([sys.executable, -I, -X, utf8, -c, code]).
//   - the output cap accounting in the reader threads (per-chunk append of
//     `remaining = max(0, max_bytes - used)`, original byte counter, overflow flag
//     once original > max_bytes) and the SandboxResult envelope: utf-8
//     errors="replace" decoding, RETURNED byte count = retained raw bytes not
//     decoded runes, resource_limits "rlimit" iff the backend is BUBBLEWRAP else
//     "not_applied", sandboxed == BUBBLEWRAP, and the cancelled-before-start
//     envelope (exit_code None, resource_limits "not_started").
//   - the poll sleep `min(0.05, max(0.001, deadline - now))`.
//
// Mirrored Python behaviours (every pin in pins_test.go comes from running the
// REAL owner through testdata/probe_shellsandbox.py on CPython 3.12.10 win32; two
// consecutive runs byte-match, including the real local subprocess runs):
//   - the status/_backend matrix, with sys.platform/os.name/shutil.which emulated
//     per case so the Linux branch is exercised on win32;
//   - _bwrap_prefix over 9 layouts (pathlib.Path replaced by a PurePosixPath
//     subclass with an injected exists() set, so the Linux branch runs on win32;
//     the algorithm is the owner's own code and run_shell/run_python really is the
//     owner's, with _execute intercepted to capture argv);
//   - the SandboxResult envelope from real run_python executions (stdout, stderr +
//     exit code, both streams, non-ASCII stdout, timeout, exact-cap and
//     overflowing output, empty output) and the pre-set cancel_event envelope.
//
// Known divergences (documented, not silently "fixed"):
//   - Process execution, thread scheduling, kill-tree (/bin/killpg, taskkill),
//     rlimit application on Linux (needs the `resource` module), and
//     Path.resolve(strict=True) symlink resolution stay with the OS/host. The
//     ports of those steps are the pure decisions they contain; callers supply
//     already-resolved paths.
//   - _limits uses float division (math.ceil(timeout_ms / 1000)) while this port
//     uses exact integer ceil division; the two agree for every timeout the owner
//     can actually schedule (timeout_ms far below 2^53).
//   - The existence probe is an injected func (the owner calls Path.exists()).
//     Nil means "every candidate exists"; the owner never passes nil-equivalent.
//   - PurePosixPath lexical normalization is modelled for drive-less absolute
//     paths (collapse "//", drop ".", trim trailing "/"); the POSIX "//" root
//     special case is not modelled because no candidate can reach it.
//   - PollSleep mirrors min/max exactly except for NaN (max(0.001, nan) is 0.001
//     in CPython, NaN here); the deadline/now values are monotonic clock reads and
//     cannot be NaN in the owner.
//   - Python int is arbitrary precision; timeout/memory/max_output are int64 and
//     Limits keeps them signed so negative (already-invalid) values stay visible
//     instead of wrapping.
package shellsandbox

import (
	"strings"

	"atlas/internal/toolslogic"
)

// Error is internal/toolslogic's ToolError envelope (single source of truth: the
// sandbox raises services/tools/models.py ToolError). HTTPStatus() (503 for
// SANDBOX_UNAVAILABLE / SANDBOX_START_FAILED) comes with it.
type Error = toolslogic.Error

// Backend labels (sandbox.py constants).
const (
	Bubblewrap = "BUBBLEWRAP"
	// NotSandboxed is the Windows development fallback: NOT a security boundary.
	NotSandboxed = "NOT_SANDBOXED"
	// Unavailable is status()'s third backend label.
	Unavailable = "UNAVAILABLE"

	// ResourceLimitsRlimit / ResourceLimitsNotApplied / ResourceLimitsNotStarted
	// are SandboxResult.resource_limits values.
	ResourceLimitsRlimit     = "rlimit"
	ResourceLimitsNotApplied = "not_applied"
	ResourceLimitsNotStarted = "not_started"
)

// WindowsFallbackWarning is status()'s warning text on the NOT_SANDBOXED branch.
const WindowsFallbackWarning = "Windows host execution is a development fallback, not a security boundary"

// SandboxUnavailableMessage is the SANDBOX_UNAVAILABLE ToolError text.
const SandboxUnavailableMessage = "bubblewrap is required for Linux process execution; no host fallback was used"

// minOutputFileSize is the RLIMIT_FSIZE floor: max(1024 * 1024, max_output_bytes).
const minOutputFileSize = 1024 * 1024

// Host mirrors the constructor-time probe ProcessSandbox.__init__ performs:
// _linux = sys.platform.startswith("linux") and os.name == "posix"; _bwrap =
// (bwrap_path or shutil.which("bwrap")) when _linux else None.
type Host struct {
	// Linux is that _linux conjunction (Linux platform AND posix os.name).
	Linux bool
	// OSName is os.name: "posix" or "nt".
	OSName string
	// BwrapPath is the bwrap executable ("" = None/not found).
	BwrapPath string
	// AllowWindowsFallback is allow_windows_fallback.
	AllowWindowsFallback bool
}

func (h Host) hasBwrap() bool { return h.Linux && h.BwrapPath != "" }

// Status mirrors ProcessSandbox.status().
type Status struct {
	Backend        string
	Sandboxed      bool
	BwrapAvailable bool
	// Warning is present only on the Windows-fallback branch ("" = key absent).
	Warning string
}

// ToDict mirrors status()'s dict (keys: backend, sandboxed, bwrap_available and,
// on the fallback branch, warning).
func (s Status) ToDict() map[string]any {
	out := map[string]any{
		"backend": s.Backend, "sandboxed": s.Sandboxed, "bwrap_available": s.BwrapAvailable,
	}
	if s.Warning != "" {
		out["warning"] = s.Warning
	}
	return out
}

// ResolveBackend mirrors ProcessSandbox._backend(): BUBBLEWRAP, NOT_SANDBOXED or
// the SANDBOX_UNAVAILABLE ToolError.
func (h Host) ResolveBackend() (string, error) {
	if h.hasBwrap() {
		return Bubblewrap, nil
	}
	if h.OSName == "nt" && h.AllowWindowsFallback {
		return NotSandboxed, nil
	}
	return "", &Error{Code: "SANDBOX_UNAVAILABLE", Message: SandboxUnavailableMessage, EffectOutcome: "none"}
}

// Status mirrors ProcessSandbox.status().
func (h Host) Status() Status {
	if h.hasBwrap() {
		return Status{Backend: Bubblewrap, Sandboxed: true, BwrapAvailable: true}
	}
	if h.OSName == "nt" && h.AllowWindowsFallback {
		return Status{Backend: NotSandboxed, Warning: WindowsFallbackWarning}
	}
	return Status{Backend: Unavailable}
}

// Limits mirrors the rlimit tuple ProcessSandbox._limits applies.
type Limits struct {
	CPU          int64 // RLIMIT_CPU soft
	CPUMax       int64 // RLIMIT_CPU hard (soft+1)
	AddressSpace int64 // RLIMIT_AS soft==hard
	NoFile       int64 // RLIMIT_NOFILE soft==hard
	FileSize     int64 // RLIMIT_FSIZE soft==hard
}

// ResourceLimits mirrors _limits' arithmetic. Applying the rlimits needs the Linux
// `resource` module and stays with the OS.
func ResourceLimits(timeoutMS, memoryLimitBytes, maxOutputBytes int64) Limits {
	cpu := ceilDiv(timeoutMS, 1000) + 1
	if cpu < 1 {
		cpu = 1
	}
	fileSize := maxOutputBytes
	if fileSize < minOutputFileSize {
		fileSize = minOutputFileSize
	}
	return Limits{
		CPU: cpu, CPUMax: cpu + 1,
		AddressSpace: memoryLimitBytes, NoFile: 128, FileSize: fileSize,
	}
}

// ceilDiv mirrors math.ceil(a/b) for integers with floor-toward-negative-infinity
// division (Go's / truncates toward zero).
func ceilDiv(a, b int64) int64 {
	q := a / b
	if r := a % b; r != 0 && (r > 0) == (b > 0) {
		q++
	}
	return q
}

// DefaultBindSources are the five fixed read-only bind candidates.
var DefaultBindSources = []string{"/usr", "/bin", "/sbin", "/lib", "/lib64"}

// BindCandidates mirrors _bwrap_prefix's bindings list order:
// the five fixed sources then sys.executable's resolved parent, sys.base_prefix and
// sys.prefix. Symlink resolution (Path.resolve) is the host's job: pass the
// already-resolved paths.
func BindCandidates(executable, basePrefix, prefix string) []string {
	out := append([]string{}, DefaultBindSources...)
	return append(out, ParentOf(executable), basePrefix, prefix)
}

// BindLayout is the input of BwrapPrefix.
type BindLayout struct {
	// BwrapPath is self._bwrap ("" falls back to the literal "bwrap", like
	// `self._bwrap or "bwrap"`).
	BwrapPath string
	// Workspace is the confinement root (already resolved by the host).
	Workspace string
	// Candidates are the read-only bind sources (usually BindCandidates(...)).
	Candidates []string
	// Exists mirrors Path.exists(); nil means every candidate exists.
	Exists func(string) bool
}

// bwrapBaseArgv is the fixed prefix body (including the BLAS/OMP thread pins that
// keep RLIMIT_AS enforceable).
var bwrapBaseArgv = []string{
	"--unshare-all", "--die-with-parent", "--new-session",
	"--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--clearenv",
	"--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
	"--setenv", "LANG", "C.UTF-8", "--setenv", "PYTHONIOENCODING", "utf-8",
	"--setenv", "OPENBLAS_NUM_THREADS", "1",
	"--setenv", "OMP_NUM_THREADS", "1",
	"--setenv", "MKL_NUM_THREADS", "1",
	"--setenv", "NUMEXPR_NUM_THREADS", "1",
	"--setenv", "VECLIB_MAXIMUM_THREADS", "1",
}

// BwrapPrefix mirrors ProcessSandbox._bwrap_prefix.
func BwrapPrefix(l BindLayout) []string {
	bwrap := l.BwrapPath
	if bwrap == "" {
		bwrap = "bwrap"
	}
	prefix := append([]string{bwrap}, bwrapBaseArgv...)
	workspace := normalizePurePath(l.Workspace)
	seen := map[string]bool{}
	for _, candidate := range l.Candidates {
		source := normalizePurePath(candidate)
		if l.Exists != nil && !l.Exists(source) {
			continue
		}
		if source == workspace || isInsideOrEqual(source, workspace) {
			continue
		}
		if seen[source] {
			continue
		}
		seen[source] = true
		prefix = append(prefix, "--ro-bind", source, source)
	}
	return append(prefix, "--bind", workspace, "/workspace", "--chdir", "/workspace", "--")
}

// normalizePurePath mirrors str(PurePosixPath(p)) for drive-less paths: collapse
// "//", drop "." components, trim a trailing "/", keep ".." lexically. "" becomes
// "." (PurePath("")).
func normalizePurePath(p string) string {
	if p == "" {
		return "."
	}
	absolute := strings.HasPrefix(p, "/")
	parts := make([]string, 0, 8)
	for _, seg := range strings.Split(p, "/") {
		if seg == "" || seg == "." {
			continue
		}
		parts = append(parts, seg)
	}
	joined := strings.Join(parts, "/")
	if absolute {
		return "/" + joined
	}
	if joined == "" {
		return "."
	}
	return joined
}

// pathParts splits a normalized path into its lexical components (root excluded).
func pathParts(p string) []string {
	p = normalizePurePath(p)
	if p == "/" || p == "." {
		return nil
	}
	return strings.Split(strings.TrimPrefix(p, "/"), "/")
}

// isInsideOrEqual mirrors `workspace in source.parents`: the bind source sits
// inside (or equal to) the confinement root, so a read-only bind of it would
// re-expose part of the workspace that the read-write bind already covers.
func isInsideOrEqual(source, workspace string) bool {
	sp, wp := pathParts(source), pathParts(workspace)
	if len(wp) > len(sp) {
		return false
	}
	for i := range wp {
		if wp[i] != sp[i] {
			return false
		}
	}
	return true
}

// ParentOf mirrors Path(p).parent for a normalized POSIX path.
func ParentOf(p string) string {
	n := normalizePurePath(p)
	if n == "/" {
		return "/"
	}
	i := strings.LastIndexByte(n, '/')
	switch {
	case i < 0:
		return "."
	case i == 0:
		return "/"
	}
	return n[:i]
}

// ShellArgv mirrors run_shell's argv construction: the bubblewrap prefix plus
// ["/bin/sh", "-c", command], or the COMSPEC host fallback ("" = "cmd.exe") plus
// ["/d", "/s", "/c", command].
func ShellArgv(backend, command string, prefix []string, comspec string) []string {
	if backend == Bubblewrap {
		return append(append([]string{}, prefix...), "/bin/sh", "-c", command)
	}
	if comspec == "" {
		comspec = "cmd.exe"
	}
	return []string{comspec, "/d", "/s", "/c", command}
}

// PythonArgv mirrors run_python's argv construction: [sys.executable, "-I", "-X",
// "utf8", "-c", code], bubblewrap-prefixed when the backend is BUBBLEWRAP.
func PythonArgv(backend, executable, code string, prefix []string) []string {
	argv := []string{executable, "-I", "-X", "utf8", "-c", code}
	if backend == Bubblewrap {
		return append(append([]string{}, prefix...), argv...)
	}
	return argv
}

// OutputBudget mirrors the two reader threads' shared accounting in _execute.
type OutputBudget struct {
	Max      int64
	Stdout   []byte
	Stderr   []byte
	Original int64
	Overflow bool
}

// NewOutputBudget returns a budget for max_bytes.
func NewOutputBudget(maxBytes int64) *OutputBudget { return &OutputBudget{Max: maxBytes} }

// Add applies one chunk exactly like the owner's reader: count every byte, append
// only the remaining head-room of the cap, and raise Overflow when the ORIGINAL
// byte count exceeds the cap (not when the retained bytes reach it).
func (b *OutputBudget) Add(stream string, chunk []byte) {
	b.Original += int64(len(chunk))
	used := int64(len(b.Stdout)) + int64(len(b.Stderr))
	remaining := b.Max - used
	if remaining < 0 {
		remaining = 0
	}
	if remaining > int64(len(chunk)) {
		remaining = int64(len(chunk))
	}
	switch stream {
	case "stdout":
		b.Stdout = append(b.Stdout, chunk[:remaining]...)
	case "stderr":
		b.Stderr = append(b.Stderr, chunk[:remaining]...)
	default:
		panic("shellsandbox: OutputBudget.Add: unknown stream " + stream)
	}
	if b.Original > b.Max {
		b.Overflow = true
	}
}

// Result mirrors sandbox.SandboxResult. ExitCode nil stands for Python None (a
// cancelled-before-start run).
type Result struct {
	ExitCode            *int64
	Stdout              string
	Stderr              string
	TimedOut            bool
	Cancelled           bool
	OutputTruncated     bool
	OriginalOutputBytes int64
	ReturnedOutputBytes int64
	Sandbox             string
	ResourceLimits      string
	DurationMS          int64
}

// Sandboxed mirrors SandboxResult.sandboxed (only bubblewrap is a boundary).
func (r Result) Sandboxed() bool { return r.Sandbox == Bubblewrap }

// ToDict mirrors SandboxResult.to_dict (same keys/values; Go maps are unordered, so
// pins compare key sets and values independently).
func (r Result) ToDict() map[string]any {
	var exit any
	if r.ExitCode != nil {
		exit = *r.ExitCode
	}
	return map[string]any{
		"exit_code": exit, "stdout": r.Stdout, "stderr": r.Stderr,
		"timed_out": r.TimedOut, "cancelled": r.Cancelled,
		"output_truncated":      r.OutputTruncated,
		"original_output_bytes": r.OriginalOutputBytes,
		"returned_output_bytes": r.ReturnedOutputBytes,
		"sandbox":               r.Sandbox, "sandboxed": r.Sandboxed(),
		"resource_limits": r.ResourceLimits, "duration_ms": r.DurationMS,
	}
}

// ResourceLimitsLabel mirrors `"rlimit" if backend == BUBBLEWRAP else "not_applied"`.
func ResourceLimitsLabel(backend string) string {
	if backend == Bubblewrap {
		return ResourceLimitsRlimit
	}
	return ResourceLimitsNotApplied
}

// CancelledResult mirrors the early return in _execute when the cancel event is
// already set: SandboxResult(None, "", "", False, True, False, 0, 0, backend,
// "not_started", 0).
func CancelledResult(backend string) Result {
	return Result{Cancelled: true, Sandbox: backend, ResourceLimits: ResourceLimitsNotStarted}
}

// CompletedResult mirrors the final SandboxResult construction at the end of
// _execute: decode the retained bytes as utf-8 with errors="replace",
// returned_output_bytes counts RETAINED RAW BYTES (not decoded runes), and
// resource_limits follows the backend label.
func CompletedResult(backend string, exitCode int64, budget *OutputBudget, timedOut bool, durationMS int64) Result {
	stdout := DecodeUTF8Replace(budget.Stdout)
	stderr := DecodeUTF8Replace(budget.Stderr)
	code := exitCode
	return Result{
		ExitCode:            &code,
		Stdout:              stdout,
		Stderr:              stderr,
		TimedOut:            timedOut,
		OutputTruncated:     budget.Overflow,
		OriginalOutputBytes: budget.Original,
		ReturnedOutputBytes: int64(len(budget.Stdout) + len(budget.Stderr)),
		Sandbox:             backend,
		ResourceLimits:      ResourceLimitsLabel(backend),
		DurationMS:          durationMS,
	}
}

// PollSleep mirrors `time.sleep(min(0.05, max(0.001, deadline - time.monotonic())))`.
func PollSleep(deadline, now float64) float64 {
	d := deadline - now
	if d < 0.001 {
		return 0.001
	}
	if d > 0.05 {
		return 0.05
	}
	return d
}

// DecodeUTF8Replace mirrors bytes.decode("utf-8", errors="replace") for the
// SandboxResult stdout/stderr fields: one U+FFFD per ill-formed subsequence,
// consuming the maximal subpart. internal/webservices carries the same rule for
// its own owner; the two stay independent so neither owner depends on the other.
func DecodeUTF8Replace(b []byte) string {
	if len(b) == 0 {
		return ""
	}
	var sb strings.Builder
	sb.Grow(len(b))
	i := 0
	for i < len(b) {
		c := b[i]
		if c < 0x80 {
			sb.WriteByte(c)
			i++
			continue
		}
		need := 0
		lo, hi := byte(0x80), byte(0xbf)
		switch {
		case c >= 0xc2 && c <= 0xdf:
			need = 2
		case c == 0xe0:
			need, lo = 3, 0xa0
		case c >= 0xe1 && c <= 0xec:
			need = 3
		case c == 0xed:
			need, hi = 3, 0x9f
		case c >= 0xee && c <= 0xef:
			need = 3
		case c == 0xf0:
			need, lo = 4, 0x90
		case c >= 0xf1 && c <= 0xf3:
			need = 4
		case c == 0xf4:
			need, hi = 4, 0x8f
		default:
			sb.WriteRune(0xfffd)
			i++
			continue
		}
		j := i + 1
		ok := true
		for k := 1; k < need; k++ {
			if j >= len(b) {
				ok = false
				break
			}
			cb := b[j]
			if k == 1 {
				if cb < lo || cb > hi {
					ok = false
					break
				}
			} else if cb < 0x80 || cb > 0xbf {
				ok = false
				break
			}
			j++
		}
		if ok {
			sb.Write(b[i:j])
			i = j
			continue
		}
		sb.WriteRune(0xfffd)
		i = j
	}
	return sb.String()
}
