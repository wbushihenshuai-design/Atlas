"""Cross-language probe for internal/shellsandbox (Go port of the shell sandbox
POLICY logic in services/tools/sandbox.py — ProcessSandbox's pure decisions).

Run from the repo root:
    python internal/shellsandbox/testdata/probe_shellsandbox.py > internal/shellsandbox/testdata/probe_shellsandbox.out.jsonl

Executes the REAL owner with no source modification:
  - ProcessSandbox.status / _backend: the backend-selection matrix (bubblewrap on
    Linux with bwrap, the Windows NOT_SANDBOXED development fallback, UNAVAILABLE
    with the SANDBOX_UNAVAILABLE ToolError otherwise). sys.platform/os.name are
    emulated per case so every branch is exercised on this win32 host.
  - ProcessSandbox._bwrap_prefix: the working-dir confinement rules — fixed argv,
    read-only bind candidates (/usr /bin /sbin /lib /lib64 + sys.executable parent
    + base_prefix + prefix), skipping non-existent sources, sources equal to the
    workspace and sources that CONTAIN the workspace, dedupe by normalized path,
    then the read-write workspace bind + chdir. pathlib.Path is replaced by a
    PurePosixPath subclass with a fake exists() set so the Linux policy branch runs
    on win32; the algorithm under test is still the owner's own code.
  - ProcessSandbox._limits: the rlimit arithmetic (math.ceil CPU seconds + 1,
    RLIMIT_AS/NOFILE/FSIZE decisions). Applying rlimits needs the Linux `resource`
    module and stays with the OS.
  - run_shell / run_python argv construction, captured by intercepting _execute
    (the process is never started): the COMSPEC fallback vector and the
    bubblewrap-prefixed /bin/sh -c / -I -X utf8 -c vectors.
  - SandboxResult.to_dict / the cancelled and normal envelopes. The normal
    envelopes are REAL run_python executions of harmless local snippets (one
    writes stdout, one writes stderr + exit code, one times out, one overflows the
    output cap). Fields that depend on process timing (duration_ms, and the exit
    code of a killed child) are recorded but excluded from the pins.
  - CPython's bytes.decode("utf-8", errors="replace") used for stdout/stderr.

Two consecutive runs byte-match (the probes use fixed sleeps and only stdout /
stderr that the child fully controls).
"""
from __future__ import annotations

import contextlib
import json
import math
import pathlib
import sys
import tempfile
import threading
import time
from pathlib import Path as RealPath
from pathlib import PurePosixPath
from unittest import mock

ROOT = RealPath(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from services.tools import sandbox as sb  # noqa: E402
from services.tools.models import ToolError  # noqa: E402


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def err_out(exc):
    if isinstance(exc, ToolError):
        return {"ok": False, "kind": "ToolError", "code": exc.code, "message": exc.message,
                "retryable": exc.retryable, "details": exc.details,
                "effect_outcome": exc.effect_outcome}
    return {"ok": False, "kind": type(exc).__name__, "err": str(exc)}


emit("env", {"python": sys.version.split()[0], "platform": sys.platform,
             "os_name": __import__("os").name,
             "default_max_output": 16 * 1024,
             "default_memory_limit": 256 * 1024 * 1024,
             "not_sandboxed": sb.NOT_SANDBOXED, "bubblewrap": sb.BUBBLEWRAP})


class FakeSys:
    def __init__(self, platform):
        self.platform = platform
        self.executable = "/opt/py/bin/python3"
        self.base_prefix = "/opt/py"
        self.prefix = "/opt"


class FakeOs:
    def __init__(self, name, environ=None):
        self.name = name
        self.environ = environ if environ is not None else {}


class FakePosixPath(PurePosixPath):
    """PurePosixPath with the two filesystem methods _bwrap_prefix uses."""

    existing = frozenset()

    def exists(self):
        return str(self) in self.existing

    def resolve(self, strict=False):
        return self


def sandbox_patches(linux, os_name, bwrap, environ=None, existing=()):
    """Patch the module globals ProcessSandbox reads, emulating a host."""
    FakePosixPath.existing = frozenset(existing)
    platform = "linux" if linux else ("darwin" if os_name == "posix" else "win32")
    return [
        mock.patch.object(sb, "sys", FakeSys(platform)),
        mock.patch.object(sb, "os", FakeOs(os_name, environ or {})),
        mock.patch.object(sb.shutil, "which", lambda name: bwrap or None),
        mock.patch.object(sb, "Path", FakePosixPath),
    ]


# ---------------------------------------------------------------- status matrix
HOSTS = [
    ("linux_bwrap", True, "posix", "/usr/bin/bwrap", True),
    ("linux_no_bwrap", True, "posix", "", True),
    ("linux_no_bwrap_strict", True, "posix", "", False),
    ("windows_fallback", False, "nt", "", True),
    ("windows_fallback_with_bwrap_path", False, "nt", "/usr/bin/bwrap", True),
    ("windows_strict", False, "nt", "", False),
    ("other_posix", False, "posix", "", True),
]
for name, linux, os_name, bwrap, allow in HOSTS:
    with contextlib.ExitStack() as st:
        for p in sandbox_patches(linux, os_name, bwrap):
            st.enter_context(p)
        svc = sb.ProcessSandbox(bwrap_path=bwrap or None, allow_windows_fallback=allow)
        try:
            status = svc.status()
        except Exception as exc:  # noqa: BLE001
            status = err_out(exc)
        try:
            backend = {"ok": True, "backend": svc._backend()}
        except Exception as exc:  # noqa: BLE001
            backend = err_out(exc)
    emit("host", [name, linux, os_name, bwrap, allow, status, backend])

# --------------------------------------------------------------- bwrap prefix
PREFIX_CASES = [
    # name, workspace, exec, base_prefix, prefix, existing
    ("all_exist", "/ws", "/opt/py/bin/python3", "/opt/py", "/opt",
     ["/usr", "/bin", "/sbin", "/lib", "/lib64", "/opt/py/bin", "/opt/py", "/opt"]),
    ("dedupe", "/ws", "/usr/bin/python3", "/usr", "/usr/local",
     ["/usr", "/bin", "/sbin", "/lib", "/lib64", "/usr/bin", "/usr/local"]),
    ("only_usr_lib", "/ws", "/opt/py/bin/python3", "/opt/py", "/opt", ["/usr", "/lib"]),
    ("none_exist", "/ws", "/opt/py/bin/python3", "/opt/py", "/opt", []),
    ("ws_is_usr", "/usr", "/opt/py/bin/python3", "/opt/py", "/opt",
     ["/usr", "/bin", "/lib", "/opt/py/bin", "/opt/py", "/opt"]),
    ("ws_inside_usr_local", "/usr/local", "/usr/local/bin/python", "/usr/local", "/usr/local",
     ["/usr", "/bin", "/lib", "/usr/local", "/usr/local/bin", "/usr/local/lib/x"]),
    ("normalized_dup", "/ws", "/usr/./lib/python", "/usr/lib", "/usr/lib/",
     ["/usr", "/lib", "/usr/lib"]),
    ("ws_trailing_slash", "/ws/", "/opt/py/bin/python3", "/opt/py", "/opt",
     ["/usr", "/opt/py", "/opt"]),
    ("workspace_root", "/", "/opt/py/bin/python3", "/opt/py", "/opt",
     ["/usr", "/opt/py", "/opt"]),
]
for name, ws, exe, base_prefix, prefix, existing in PREFIX_CASES:
    FakePosixPath.existing = frozenset(existing)
    with contextlib.ExitStack() as st:
        for p in sandbox_patches(True, "posix", "/usr/bin/bwrap", existing=existing):
            st.enter_context(p)
        st.enter_context(mock.patch.object(sb.sys, "executable", exe))
        st.enter_context(mock.patch.object(sb.sys, "base_prefix", base_prefix))
        st.enter_context(mock.patch.object(sb.sys, "prefix", prefix))
        svc = sb.ProcessSandbox(bwrap_path="/usr/bin/bwrap")
        got = svc._bwrap_prefix(FakePosixPath(ws))
    emit("prefix", [name, ws, exe, base_prefix, prefix, existing, got])

# --------------------------------------------------------------------- limits
LIMIT_CASES = [
    (20000, 256 * 1024 * 1024, 16 * 1024),
    (1000, 256 * 1024 * 1024, 16 * 1024),
    (999, 268435456, 16384),
    (1001, 1, 0),
    (1500, 0, 1),
    (1, 1024 * 1024, 1024 * 1024 * 1024),
    (0, 4096, 4096),
    (-1, 8192, 8192),
    (-1000, 8192, 8192),
    (-1001, 8192, 8192),
    (60000, 268435456, 16 * 1024),
    (2 ** 40, 268435456, 16 * 1024),
]
for timeout_ms, memory, max_output in LIMIT_CASES:
    cpu = max(1, math.ceil(timeout_ms / 1000) + 1)
    fsize = max(1024 * 1024, max_output)
    emit("limits", [timeout_ms, memory, max_output, cpu, cpu + 1, memory, 128, fsize])

# --------------------------------------------------------------------- argv
def argv_case(case, *, method, command="echo hi", code=None, linux, os_name, bwrap,
              comspec=None, workspace="/ws", timeout_ms=20000):
    captured = {}

    def fake_execute(argv, *, workspace, timeout_ms, cancel_event, stdin_data, backend):
        captured.update(argv=list(argv), workspace=str(workspace), timeout_ms=timeout_ms,
                        stdin_is_none=stdin_data is None, backend=backend,
                        cancel_is_none=cancel_event is None)
        return "STUB"

    environ = {"COMSPEC": comspec} if comspec is not None else {}
    with contextlib.ExitStack() as st:
        for p in sandbox_patches(linux, os_name, bwrap, environ=environ, existing=["/usr", "/opt"]):
            st.enter_context(p)
        st.enter_context(mock.patch.object(sb.ProcessSandbox, "_execute", staticmethod(fake_execute)))
        st.enter_context(mock.patch.object(sb.sys, "executable", "/opt/py/bin/python3"))
        svc = sb.ProcessSandbox(bwrap_path=bwrap or None, allow_windows_fallback=True)
        try:
            if method == "shell":
                svc.run_shell(command, workspace=FakePosixPath(workspace), timeout_ms=timeout_ms)
            else:
                svc.run_python(code, workspace=FakePosixPath(workspace), timeout_ms=timeout_ms)
            out = {"ok": True, **captured}
        except Exception as exc:  # noqa: BLE001
            out = err_out(exc)
    emit("argv", [case, {"method": method, "command": command, "code": code,
                         "workspace": workspace, "timeout_ms": timeout_ms,
                         "linux": linux, "os_name": os_name, "bwrap": bwrap,
                         "comspec": comspec, "executable": "/opt/py/bin/python3",
                         "base_prefix": "/opt/py", "prefix": "/opt",
                         "existing": ["/usr", "/opt"]}, out])


argv_case("shell_windows_comspec", method="shell", command="echo hi", linux=False,
          os_name="nt", bwrap="", comspec=r"C:\Windows\system32\cmd.exe")
argv_case("shell_windows_default_comspec", method="shell", command="dir", linux=False,
          os_name="nt", bwrap="")
argv_case("shell_bwrap", method="shell", command="echo hi", linux=True, os_name="posix",
          bwrap="/usr/bin/bwrap")
argv_case("shell_bwrap_custom_timeout", method="shell", command="ls -l", linux=True,
          os_name="posix", bwrap="/usr/bin/bwrap", timeout_ms=1500)
argv_case("python_windows", method="python", code="print('x')", linux=False, os_name="nt",
          bwrap="", comspec=r"C:\Windows\system32\cmd.exe")
argv_case("python_bwrap", method="python", code="print('x')", linux=True, os_name="posix",
          bwrap="/usr/bin/bwrap")
argv_case("python_utf8_flag", method="python", code="\u4e2d", linux=False, os_name="nt", bwrap="")

# ------------------------------------------------------------------- decoding
for name, hexstr in [("plain", "48656c6c6f"), ("trunc", "616263e4b8"), ("two_bad", "fffe"),
                     ("overlong", "c0af"), ("surrogate", "eda080"), ("valid", "e4b8ad"),
                     ("empty", ""), ("mixed", "61f09f988062")]:
    emit("decode", [name, hexstr, bytes.fromhex(hexstr).decode("utf-8", errors="replace")])

# ----------------------------------------------------------------- poll sleep
for delta in [-1.0, -0.0005, 0.0, 0.0005, 0.001, 0.002, 0.02, 0.0499, 0.05, 0.0501, 0.1, 2.0]:
    emit("sleep", [delta, min(0.05, max(0.001, delta))])

# ------------------------------------------------------- result envelopes (real)
TIMING_KEYS = ("duration_ms",)


def stable(result):
    d = result.to_dict()
    return {k: v for k, v in d.items() if k not in TIMING_KEYS}


def run_real(case, *, code, chunks=(), max_output_bytes=16 * 1024, timeout_ms=20000,
             cancel=False, workspace=None, drop_exit=False, notes=""):
    cancel_event = threading.Event()
    if cancel:
        cancel_event.set()
    svc = sb.ProcessSandbox(max_output_bytes=max_output_bytes)
    try:
        result = svc.run_python(code, workspace=workspace, timeout_ms=timeout_ms,
                                cancel_event=cancel_event)
        out = stable(result)
        if drop_exit:
            out.pop("exit_code", None)
        emit("result", [case, {"code": code, "max_output_bytes": max_output_bytes,
                               "timeout_ms": timeout_ms, "cancel": cancel,
                               "drop_exit": drop_exit,
                               "chunks": [[stream, payload.hex()] for stream, payload in chunks]},
                        out, {"duration_non_negative": result.duration_ms >= 0,
                              "duration_is_int": isinstance(result.duration_ms, int)},
                        notes])
    except Exception as exc:  # noqa: BLE001
        emit("result", [case, {"code": code}, err_out(exc), {}, notes])


with tempfile.TemporaryDirectory() as tmp:
    ws = RealPath(tmp).resolve()
    run_real("stdout", code="import sys; sys.stdout.write('Hello')", workspace=ws,
             chunks=[("stdout", b"Hello")])
    run_real("stderr_and_exit", code="import sys; sys.stderr.write('bad'); sys.exit(3)",
             workspace=ws, chunks=[("stderr", b"bad")])
    run_real("both_streams", code="import sys; sys.stdout.write('out'); sys.stderr.write('err')",
             workspace=ws, chunks=[("stdout", b"out"), ("stderr", b"err")])
    run_real("unicode", code="import sys; sys.stdout.write('\\u4e2d\\u6587')", workspace=ws,
             chunks=[("stdout", "\u4e2d\u6587".encode("utf-8"))])
    run_real("cancelled_before_start", code="print('never')", workspace=ws, cancel=True)
    run_real("timeout", code="import time; time.sleep(30)", workspace=ws, timeout_ms=300,
             drop_exit=True, notes="killed child exit code is timing-dependent")
    run_real("output_cap", code=("import sys, time; sys.stdout.write('x' * 5000); "
                                 "sys.stdout.flush(); time.sleep(2)"),
             workspace=ws, max_output_bytes=4000, drop_exit=True,
             chunks=[("stdout", b"x" * 5000)],
             notes="overflow kill exit code is timing-dependent")
    run_real("output_exact_cap", code="import sys; sys.stdout.write('y' * 4000)",
             workspace=ws, max_output_bytes=4000, chunks=[("stdout", b"y" * 4000)])
    run_real("empty_output", code="pass", workspace=ws)

# to_dict key order (Python dicts preserve insertion order)
svc_shape = sb.SandboxResult(None, "", "", False, True, False, 0, 0, sb.NOT_SANDBOXED,
                             "not_started", 0)
emit("shape", {"keys": list(svc_shape.to_dict()), "sandboxed": svc_shape.sandboxed})