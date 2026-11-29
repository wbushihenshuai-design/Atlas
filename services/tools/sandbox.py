"""Bubblewrap-first process execution with explicit, insecure Windows fallback.

The command denylist is only a UX/defence-in-depth check. It is not a security
boundary; only the bubblewrap backend is marked sandboxed.
"""
from __future__ import annotations

import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from services.tools.models import ToolError

NOT_SANDBOXED = "NOT_SANDBOXED"
BUBBLEWRAP = "BUBBLEWRAP"


def dangerous_command_reason(command: str) -> Optional[str]:
    if not isinstance(command, str) or not command.strip() or "\x00" in command:
        return "invalid command"
    normalized = unicodedata.normalize("NFKC", command).lower().replace("\\\n", " ")
    normalized = re.sub(r"\$\{?ifs\}?", " ", normalized)
    normalized = re.sub(r"\$'([^']*)'", r"\1", normalized)
    try:
        lexer = shlex.shlex(normalized, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        tokens = normalized.split()
    compact = re.sub(r"[\s\"'`\\]", "", normalized)
    if ":(){" in compact and ":|:&" in compact:
        return "fork bomb"
    names = [token.rsplit("/", 1)[-1] for token in tokens]
    if any(name.startswith("mkfs") for name in names):
        return "filesystem formatting"
    if any(name in ("shutdown", "reboot", "poweroff", "halt") for name in names):
        return "host power state"
    if any(name == "sudo" and "su" in names[index + 1:index + 4] for index, name in enumerate(names)):
        return "privilege elevation"
    for index, name in enumerate(names):
        args = tokens[index + 1:]
        if name == "dd" and any(arg.startswith("if=") for arg in args):
            return "raw device copy"
        if name == "rm":
            recursive = any(arg in ("-r", "--recursive") or
                            (arg.startswith("-") and not arg.startswith("--") and "r" in arg[1:]) for arg in args)
            force = any(arg in ("-f", "--force") or
                        (arg.startswith("-") and not arg.startswith("--") and "f" in arg[1:]) for arg in args)
            absolute = any(not arg.startswith("-") and (arg.startswith("/") or arg.startswith("~")) for arg in args)
            if recursive and force and absolute:
                return "recursive forced deletion from an absolute path"
        if name == "chmod":
            recursive = any(arg == "-R" or arg == "--recursive" or
                            (arg.startswith("-") and "r" in arg[1:]) for arg in args)
            absolute = any(not arg.startswith("-") and arg.startswith("/") for arg in args)
            if recursive and absolute and any(arg in ("777", "a+rwx", "ugo+rwx") for arg in args):
                return "recursive world-writable permissions"
    # Last-resort recognition for quote concatenation that shlex did not fold.
    squashed = re.sub(r"[^a-z0-9_./=+-]", "", compact)
    if re.search(r"(?:^|[;&|])(?:sudo)?rm(?:-[a-z]*r[a-z]*f|-[a-z]*f[a-z]*r)[a-z]*/", squashed):
        return "obfuscated recursive forced deletion"
    return None


@dataclass
class SandboxResult:
    exit_code: Optional[int]
    stdout: str
    stderr: str
    timed_out: bool
    cancelled: bool
    output_truncated: bool
    original_output_bytes: int
    returned_output_bytes: int
    sandbox: str
    resource_limits: str
    duration_ms: int

    @property
    def sandboxed(self) -> bool:
        return self.sandbox == BUBBLEWRAP

    def to_dict(self) -> dict[str, object]:
        return {
            "exit_code": self.exit_code, "stdout": self.stdout, "stderr": self.stderr,
            "timed_out": self.timed_out, "cancelled": self.cancelled,
            "output_truncated": self.output_truncated,
            "original_output_bytes": self.original_output_bytes,
            "returned_output_bytes": self.returned_output_bytes,
            "sandbox": self.sandbox, "sandboxed": self.sandboxed,
            "resource_limits": self.resource_limits, "duration_ms": self.duration_ms,
        }


class ProcessSandbox:
    def __init__(self, *, bwrap_path: Optional[str] = None, allow_windows_fallback: bool = True,
                 max_output_bytes: int = 16 * 1024, memory_limit_bytes: int = 256 * 1024 * 1024):
        self._linux = sys.platform.startswith("linux") and os.name == "posix"
        self._bwrap = (bwrap_path or shutil.which("bwrap")) if self._linux else None
        self._allow_windows_fallback = allow_windows_fallback
        self.max_output_bytes = max_output_bytes
        self.memory_limit_bytes = memory_limit_bytes

    def status(self) -> dict[str, object]:
        if self._linux and self._bwrap:
            return {"backend": BUBBLEWRAP, "sandboxed": True, "bwrap_available": True}
        if os.name == "nt" and self._allow_windows_fallback:
            return {"backend": NOT_SANDBOXED, "sandboxed": False, "bwrap_available": False,
                    "warning": "Windows host execution is a development fallback, not a security boundary"}
        return {"backend": "UNAVAILABLE", "sandboxed": False, "bwrap_available": False}

    def _backend(self) -> str:
        if self._linux and self._bwrap:
            return BUBBLEWRAP
        if os.name == "nt" and self._allow_windows_fallback:
            return NOT_SANDBOXED
        raise ToolError("SANDBOX_UNAVAILABLE", "bubblewrap is required for Linux process execution; no host fallback was used")

    def _bwrap_prefix(self, workspace: Path) -> list[str]:
        prefix = [self._bwrap or "bwrap", "--unshare-all", "--die-with-parent", "--new-session",
                  "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--clearenv",
                  "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
                  "--setenv", "LANG", "C.UTF-8", "--setenv", "PYTHONIOENCODING", "utf-8",
                  # BLAS runtimes reserve per-thread arenas sized by host CPU count at
                  # import time; under RLIMIT_AS that mmap fails and aborts the whole
                  # interpreter (OpenBLAS "Memory allocation still failed"). Pin every
                  # thread pool to 1 so the memory limit stays enforceable.
                  "--setenv", "OPENBLAS_NUM_THREADS", "1",
                  "--setenv", "OMP_NUM_THREADS", "1",
                  "--setenv", "MKL_NUM_THREADS", "1",
                  "--setenv", "NUMEXPR_NUM_THREADS", "1",
                  "--setenv", "VECLIB_MAXIMUM_THREADS", "1"]
        bindings = [Path(value) for value in ("/usr", "/bin", "/sbin", "/lib", "/lib64")]
        bindings.extend([Path(sys.executable).resolve().parent, Path(sys.base_prefix).resolve(),
                         Path(sys.prefix).resolve()])
        seen = set()
        for source in bindings:
            try:
                if not source.exists() or source == workspace or workspace in source.parents:
                    continue
                key = str(source)
                if key in seen:
                    continue
                seen.add(key)
                prefix.extend(["--ro-bind", key, key])
            except OSError:
                continue
        prefix.extend(["--bind", str(workspace), "/workspace", "--chdir", "/workspace", "--"])
        return prefix

    def _limits(self, timeout_ms: int):
        def apply() -> None:
            import resource
            cpu = max(1, math.ceil(timeout_ms / 1000) + 1)
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
            resource.setrlimit(resource.RLIMIT_AS, (self.memory_limit_bytes, self.memory_limit_bytes))
            resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
            resource.setrlimit(resource.RLIMIT_FSIZE, (max(1024 * 1024, self.max_output_bytes),) * 2)
        return apply

    @staticmethod
    def _kill_tree(process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGTERM)
            else:
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=3)
        except (ProcessLookupError, PermissionError, OSError, subprocess.SubprocessError):
            pass
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            try:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except (ProcessLookupError, PermissionError, OSError):
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                # Uninterruptible (D-state) child: SIGKILL is already pending; do not
                # block the executor thread forever. The reader threads are daemons.
                pass

    def _execute(self, argv: list[str], *, workspace: Path, timeout_ms: int,
                 cancel_event: Optional[threading.Event], stdin_data: Optional[bytes],
                 backend: str) -> SandboxResult:
        started = time.monotonic()
        cancel_event = cancel_event or threading.Event()
        if cancel_event.is_set():
            return SandboxResult(None, "", "", False, True, False, 0, 0, backend,
                                 "not_started", 0)
        kwargs: dict[str, object] = {
            "cwd": str(workspace), "stdin": subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "shell": False,
        }
        if os.name == "posix":
            kwargs.update(start_new_session=True, preexec_fn=self._limits(timeout_ms))
        else:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            process = subprocess.Popen(argv, **kwargs)
        except (OSError, ValueError):
            raise ToolError("SANDBOX_START_FAILED", "process execution could not be started") from None

        lock = threading.Lock()
        overflow = threading.Event()
        buffers = {"stdout": bytearray(), "stderr": bytearray()}
        original = [0]

        def reader(name: str) -> None:
            stream = getattr(process, name)
            try:
                while True:
                    chunk = stream.read1(8192)
                    if not chunk:
                        return
                    with lock:
                        original[0] += len(chunk)
                        used = len(buffers["stdout"]) + len(buffers["stderr"])
                        remaining = max(0, self.max_output_bytes - used)
                        buffers[name].extend(chunk[:remaining])
                        if original[0] > self.max_output_bytes:
                            overflow.set()
            except (OSError, ValueError):
                return

        threads = [threading.Thread(target=reader, args=(name,), daemon=True) for name in ("stdout", "stderr")]
        for thread in threads:
            thread.start()
        if stdin_data is not None:
            def writer() -> None:
                try:
                    process.stdin.write(stdin_data)
                    process.stdin.close()
                except (BrokenPipeError, OSError, ValueError):
                    pass
            threading.Thread(target=writer, daemon=True).start()

        timed_out = False
        cancelled = False
        deadline = started + timeout_ms / 1000
        while process.poll() is None:
            if cancel_event.is_set():
                cancelled = True
                self._kill_tree(process)
                break
            if overflow.is_set():
                self._kill_tree(process)
                break
            if time.monotonic() >= deadline:
                timed_out = True
                self._kill_tree(process)
                break
            time.sleep(min(0.05, max(0.001, deadline - time.monotonic())))
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self._kill_tree(process)
        for thread in threads:
            thread.join(timeout=1)
        for name in ("stdout", "stderr", "stdin"):
            stream = getattr(process, name)
            if stream:
                try:
                    stream.close()
                except OSError:
                    pass
        with lock:
            stdout = bytes(buffers["stdout"])
            stderr = bytes(buffers["stderr"])
            original_bytes = original[0]
        return SandboxResult(
            exit_code=process.returncode, stdout=stdout.decode("utf-8", errors="replace"),
            stderr=stderr.decode("utf-8", errors="replace"), timed_out=timed_out, cancelled=cancelled,
            output_truncated=overflow.is_set(), original_output_bytes=original_bytes,
            returned_output_bytes=len(stdout) + len(stderr), sandbox=backend,
            resource_limits="rlimit" if backend == BUBBLEWRAP else "not_applied",
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    def run_shell(self, command: str, *, workspace: os.PathLike[str] | str, timeout_ms: int = 20000,
                  cancel_event: Optional[threading.Event] = None) -> SandboxResult:
        reason = dangerous_command_reason(command)
        if reason:
            raise ToolError("DANGEROUS_COMMAND", "command matched the supplemental dangerous-command denylist",
                            details={"reason": reason, "blacklist_is_security_boundary": False})
        backend = self._backend()
        root = Path(workspace).resolve(strict=True)
        if backend == BUBBLEWRAP:
            argv = self._bwrap_prefix(root) + ["/bin/sh", "-c", command]
        else:
            argv = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command]
        return self._execute(argv, workspace=root, timeout_ms=timeout_ms,
                             cancel_event=cancel_event, stdin_data=None, backend=backend)

    def run_python(self, code: str, *, workspace: os.PathLike[str] | str, timeout_ms: int = 20000,
                   cancel_event: Optional[threading.Event] = None,
                   stdin_data: Optional[bytes] = None) -> SandboxResult:
        if not isinstance(code, str) or not code or "\x00" in code:
            raise ToolError("VALIDATION_FAILED", "Python code must be non-empty text without NUL")
        backend = self._backend()
        root = Path(workspace).resolve(strict=True)
        # -X utf8 forces UTF-8 stdout/stderr even under -I (which ignores env) and
        # on Windows hosts whose locale code page would otherwise mangle CJK output.
        argv = [sys.executable, "-I", "-X", "utf8", "-c", code]
        if backend == BUBBLEWRAP:
            argv = self._bwrap_prefix(root) + argv
        return self._execute(argv, workspace=root, timeout_ms=timeout_ms,
                             cancel_event=cancel_event, stdin_data=stdin_data, backend=backend)
