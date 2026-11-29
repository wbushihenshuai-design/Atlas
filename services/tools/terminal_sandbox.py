"""Sandboxed terminal spawner plus an approval gate for the IDE workbench seam.

Purely additive: ``services.tools.terminal`` (session lifecycle, bounds, workspace
isolation) and ``services.tools.sandbox`` (bubblewrap invocation, rlimits, denylist) are
imported as-is and are **not modified**. This module supplies the two pieces the
terminal manager's docstring explicitly leaves as "deferred wiring":

* :class:`SandboxedTerminalSpawner` -- a ``TerminalSpawner`` that can only ever start the
  shell *inside* the ``ProcessSandbox`` bubblewrap prefix, with the sandbox's rlimits
  applied. Isolation is decided by the sandbox's own ``status()``: anything other than
  ``BUBBLEWRAP`` with ``sandboxed is True`` raises ``NOT_SANDBOXED`` and no process is
  started at all. A Windows host (where ``ProcessSandbox`` reports its development
  fallback as ``NOT_SANDBOXED``), a macOS host or a Linux host without bwrap therefore
  **fails closed** -- the unsandboxed path is never taken and a fallback is never
  relabelled as safe.
* :data:`ApprovalGate` -- a callable seam consulted once per session creation, *after*
  the isolation check, so a gate is only ever asked to approve a command line that is
  genuinely sandboxed. There is no permissive default: a spawner built without a gate
  denies every request (fail closed), and only a literal ``True`` approves.

Errors raised (``services.tools.models.ToolError``)
---------------------------------------------------
``NOT_SANDBOXED``
    Isolation is unavailable or cannot be proven. ``details`` report the *actual*
    backend the sandbox returned (``"NOT_SANDBOXED"`` for the Windows development
    fallback, ``"UNAVAILABLE"`` when no backend exists), the platform, ``sandboxed``
    (always ``False`` here) and a ``reason``.
``APPROVAL_DENIED``
    No gate is wired, the gate raised, the gate returned anything but ``True``, or it
    denied. ``details`` carry the exact request (final argv, shell, bind path) and a
    ``reason``.
``SESSION_START_FAILED``
    The process could not be started; the manager registers no session (fail closed).
``VALIDATION_FAILED``
    Malformed argv, cwd/bind path, or a bind path that is not an existing directory.

Sandbox seam (why a private method is used)
-------------------------------------------
``ProcessSandbox`` owns the prefix and the rlimit callable as ``_bwrap_prefix(workspace)``
and ``_limits(timeout_ms)``. This module reads those two seams with ``getattr`` and
refuses to spawn when either is absent -- it never invents a prefix of its own and never
substitutes an unsandboxed command line, so a future rename fails closed instead of
silently degrading. It also refuses a prefix that does not look like bubblewrap
(``bwrap*`` argv[0], ``--unshare-all`` present, terminated by ``--``), because appending
a shell to a non-isolating or option-less prefix would be worse than refusing. As a last
line of defence the default exec seam itself refuses to start on a non-POSIX host, so no
policy or wiring mistake upstream can become an unsandboxed process on Windows/macOS.

Limitations (documented, not hidden)
------------------------------------
* The in-box view is exactly ``ProcessSandbox._bwrap_prefix``: ``--unshare-all`` means
  **no network** inside the terminal, the bound workspace is the only persistent writable
  location (besides the ``/tmp`` tmpfs and ``/dev``), and ``/etc`` is not bound. The shell
  starts in ``/workspace``; a session ``cwd`` nested inside a larger workspace is only
  reachable through the ``bind_root`` mapping (the bound directory always becomes
  ``/workspace``).
* The dangerous-command denylist does **not** apply here: an interactive session has no
  command line to inspect, only bytes typed at a prompt. The bubblewrap boundary, not
  the denylist, is the security property.
* ``preexec_fn`` rlimits are the repo's existing ``ProcessSandbox`` pattern; CPython
  documents ``preexec_fn`` as thread-unsafe, and ``RLIMIT_FSIZE`` inherits the sandbox's
  ``max(1 MiB, max_output_bytes)`` floor, so a terminal cannot write files larger than
  that inside the box unless the sandbox is constructed with a larger output cap.
  ``RLIMIT_CPU`` is sized by ``cpu_seconds`` (a runaway-spin backstop, not a wall-clock
  limit), because a persistent session legitimately lives far longer than a one-shot run.
* Sessions are plain pipes (no PTY), exactly as in ``terminal.py``: job control and
  full-screen TUI programs are not equivalent to a real terminal.
* Kill semantics are inherited from the manager: the bwrap process is its own session
  leader (``start_new_session`` + ``--new-session`` + ``--die-with-parent``), so stopping
  the session reclaims the box.
"""
from __future__ import annotations

import math
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Protocol, Sequence

from services.tools.models import ToolError
from services.tools.sandbox import BUBBLEWRAP, NOT_SANDBOXED
from services.tools.terminal import TerminalProcess, TerminalSessionManager

__all__ = [
    "BACKEND_UNAVAILABLE", "DEFAULT_CPU_SECONDS", "ERROR_APPROVAL_DENIED",
    "ERROR_NOT_SANDBOXED", "IN_SANDBOX_WORKDIR", "ApprovalGate", "ProcessFactory",
    "SandboxedTerminalSpawner", "TerminalApprovalRequest", "build_sandboxed_manager",
    "sandboxed_spawner",
]

# The backend label ProcessSandbox.status() uses when it has no backend at all.
BACKEND_UNAVAILABLE = "UNAVAILABLE"
#: Error code used to fail closed; intentionally identical to the sandbox's "not sandboxed"
#: backend label, because that is exactly the condition being reported.
ERROR_NOT_SANDBOXED = NOT_SANDBOXED
ERROR_APPROVAL_DENIED = "APPROVAL_DENIED"
#: Directory the bound workspace appears at inside the box (set by ``_bwrap_prefix``).
IN_SANDBOX_WORKDIR = "/workspace"
#: RLIMIT_CPU backstop for a long-lived session; sized, not a wall-clock timeout.
DEFAULT_CPU_SECONDS = 3600.0


class ProcessFactory(Protocol):
    """Starts the already-prefixed command; the only injectable execution seam."""

    def __call__(self, *, argv: Sequence[str], cwd: str,
                 limits: Optional[Callable[[], None]],
                 on_output: Callable[[bytes], None],
                 on_exit: Callable[[Optional[int]], None]) -> TerminalProcess: ...


class ApprovalGate(Protocol):
    """Decides whether one sandboxed terminal session may be created.

    Only a literal ``True`` return approves; ``False``, any other value, ``None`` or an
    exception denies (fail closed).
    """

    def __call__(self, request: "TerminalApprovalRequest") -> object: ...


@dataclass(frozen=True)
class TerminalApprovalRequest:
    """Exactly what a gate is asked to approve: the *final*, prefixed command line."""

    backend: str
    platform: str
    shell: str
    argv: tuple[str, ...]
    bind_path: str
    sandboxed: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "backend": self.backend, "platform": self.platform, "shell": self.shell,
            "argv": list(self.argv), "bind_path": self.bind_path,
            "sandboxed": self.sandboxed, "in_sandbox_cwd": IN_SANDBOX_WORKDIR,
        }


@dataclass(frozen=True)
class _Isolation:
    """The proven sandbox identity of one spawn attempt."""

    backend: str
    prefix: tuple[str, ...]
    limits: Optional[Callable[[], None]]


def _sandbox_status(sandbox: object) -> dict[str, Any]:
    """Read ``sandbox.status()`` defensively; anything unusable degrades to UNAVAILABLE."""
    status_fn = getattr(sandbox, "status", None)
    if not callable(status_fn):
        return {"backend": BACKEND_UNAVAILABLE, "sandboxed": False,
                "reason": "sandbox_status_missing"}
    try:
        status = status_fn()
    except Exception:
        return {"backend": BACKEND_UNAVAILABLE, "sandboxed": False,
                "reason": "sandbox_status_failed"}
    if not isinstance(status, dict):
        return {"backend": BACKEND_UNAVAILABLE, "sandboxed": False,
                "reason": "sandbox_status_invalid"}
    return dict(status)


def _not_sandboxed(reason: str, backend: str,
                   extra: Optional[dict[str, Any]] = None) -> ToolError:
    details: dict[str, Any] = {
        "reason": reason, "backend": backend, "platform": sys.platform,
        "sandboxed": False, "unsandboxed_execution_refused": True,
    }
    for key, value in (extra or {}).items():
        if key not in details and isinstance(value, (str, bool, int)):
            details[key] = value
    return ToolError(
        ERROR_NOT_SANDBOXED,
        "terminal isolation is unavailable; refusing to start an unsandboxed shell",
        details=details,
    )


def _isolation(sandbox: object, bind_root: Path, *, apply_rlimits: bool,
               cpu_seconds: float) -> _Isolation:
    """Prove isolation before anything can be started; raise NOT_SANDBOXED otherwise."""
    status = _sandbox_status(sandbox)
    backend = str(status.get("backend") or BACKEND_UNAVAILABLE)
    if backend != BUBBLEWRAP or status.get("sandboxed") is not True:
        reason = str(status.get("reason") or "isolation_unavailable")
        if backend == NOT_SANDBOXED:
            reason = "unsandboxed_host_backend"
        raise _not_sandboxed(reason, backend, extra=status)
    prefix_fn = getattr(sandbox, "_bwrap_prefix", None)
    if not callable(prefix_fn):
        raise _not_sandboxed("sandbox_prefix_seam_missing", backend)
    try:
        prefix = tuple(str(part) for part in prefix_fn(bind_root))
    except Exception:
        raise _not_sandboxed("sandbox_prefix_failed", backend) from None
    if not prefix or prefix[-1] != "--":
        raise _not_sandboxed("sandbox_prefix_incomplete", backend)
    if not Path(prefix[0]).name.lower().startswith("bwrap"):
        raise _not_sandboxed("sandbox_prefix_not_bubblewrap", backend)
    if "--unshare-all" not in prefix:
        raise _not_sandboxed("sandbox_prefix_not_isolating", backend)
    limits: Optional[Callable[[], None]] = None
    if apply_rlimits:
        limits_fn = getattr(sandbox, "_limits", None)
        if not callable(limits_fn):
            raise _not_sandboxed("sandbox_rlimit_seam_missing", backend)
        try:
            limits = limits_fn(int(cpu_seconds * 1000))
        except Exception:
            raise _not_sandboxed("sandbox_rlimit_seam_failed", backend) from None
        if not callable(limits):
            raise _not_sandboxed("sandbox_rlimit_seam_invalid", backend)
    return _Isolation(backend=backend, prefix=prefix, limits=limits)


def _validate_command(argv: object) -> list[str]:
    if isinstance(argv, (str, bytes, bytearray, dict, set, frozenset)):
        raise ToolError("VALIDATION_FAILED", "argv must be a sequence of strings")
    try:
        command = list(argv)  # type: ignore[arg-type]
    except TypeError:
        raise ToolError("VALIDATION_FAILED", "argv must be a sequence of strings") from None
    if not command:
        raise ToolError("VALIDATION_FAILED", "argv must be a non-empty sequence")
    if not all(isinstance(part, str) and part and "\x00" not in part for part in command):
        raise ToolError("VALIDATION_FAILED",
                        "argv must contain only non-empty strings without NUL")
    if command[0].startswith("-"):
        raise ToolError("VALIDATION_FAILED", "argv[0] must be a program, not an option")
    return command


def _bind_path_for(cwd: object, bind_root: Optional[Callable[[str], object]]) -> Path:
    if isinstance(cwd, bytes) or not isinstance(cwd, (str, os.PathLike)):
        raise ToolError("VALIDATION_FAILED", "cwd must be a path string")
    raw = os.fspath(cwd)
    if not raw or "\x00" in raw:
        raise ToolError("VALIDATION_FAILED", "cwd must be a non-empty path without NUL")
    try:
        if bind_root is None:
            resolved = Path(raw).resolve()
        else:
            mapped = bind_root(raw)
            resolved = (Path(raw) if mapped is None else Path(os.fspath(mapped))).resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        raise ToolError("VALIDATION_FAILED", "cwd could not be resolved") from None
    if not resolved.is_dir():
        raise ToolError("VALIDATION_FAILED", "cwd must be an existing directory")
    return resolved


def _pipe_process(process: "subprocess.Popen[bytes]",
                  on_output: Callable[[bytes], None],
                  on_exit: Callable[[Optional[int]], None]) -> TerminalProcess:
    """Reuse the terminal module's pipe-pump handle so manager close/stop semantics match.

    That handle is host plumbing rather than policy, and it is imported lazily so a
    rename there surfaces as a start failure instead of a module import failure.
    """
    from services.tools.terminal import _SubprocessTerminalProcess

    return _SubprocessTerminalProcess(process, on_output, on_exit)


def _default_process_factory(*, argv: Sequence[str], cwd: str,
                             limits: Optional[Callable[[], None]],
                             on_output: Callable[[bytes], None],
                             on_exit: Callable[[Optional[int]], None]) -> TerminalProcess:
    """The only place this module execs anything: bubblewrap on POSIX, never a bare shell."""
    # Defence in depth at the exec seam itself: bubblewrap is Linux-only, so a non-POSIX
    # host can never produce a genuinely sandboxed terminal. Refusing here means no policy
    # or wiring mistake upstream can turn into an unsandboxed process on Windows/macOS.
    if os.name != "posix":
        raise _not_sandboxed("sandbox_requires_posix", BACKEND_UNAVAILABLE)
    kwargs: dict[str, object] = {
        "cwd": cwd, "stdin": subprocess.PIPE, "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT, "bufsize": 0, "shell": False,
        "start_new_session": True,
    }
    if limits is not None:
        kwargs["preexec_fn"] = limits
    try:
        process = subprocess.Popen(list(argv), **kwargs)
    except (OSError, ValueError):
        raise ToolError("SESSION_START_FAILED",
                        "sandboxed terminal process could not be started") from None
    return _pipe_process(process, on_output, on_exit)


class SandboxedTerminalSpawner:
    """``TerminalSpawner`` that refuses to run anything outside the bubblewrap box."""

    def __init__(self, sandbox: object, approval_gate: Optional[ApprovalGate] = None, *,
                 process_factory: Optional[ProcessFactory] = None,
                 apply_rlimits: bool = True, cpu_seconds: float = DEFAULT_CPU_SECONDS,
                 bind_root: Optional[Callable[[str], object]] = None):
        if sandbox is None or not callable(getattr(sandbox, "status", None)):
            raise ValueError("sandbox must expose a callable status()")
        if approval_gate is not None and not callable(approval_gate):
            raise ValueError("approval_gate must be callable or None")
        if process_factory is not None and not callable(process_factory):
            raise ValueError("process_factory must be callable or None")
        if not isinstance(apply_rlimits, bool):
            raise ValueError("apply_rlimits must be a boolean")
        if isinstance(cpu_seconds, bool) or not isinstance(cpu_seconds, (int, float)) \
                or not math.isfinite(cpu_seconds) or cpu_seconds <= 0:
            raise ValueError("cpu_seconds must be a positive finite number")
        if bind_root is not None and not callable(bind_root):
            raise ValueError("bind_root must be callable or None")
        self._sandbox = sandbox
        self._approval_gate = approval_gate
        self._process_factory = process_factory
        self.apply_rlimits = apply_rlimits
        self.cpu_seconds = float(cpu_seconds)
        self.bind_root = bind_root

    # -- introspection ------------------------------------------------------------

    @property
    def backend(self) -> str:
        """The sandbox's reported backend right now (never a hard-coded claim)."""
        return str(_sandbox_status(self._sandbox).get("backend") or BACKEND_UNAVAILABLE)

    def describe(self) -> dict[str, object]:
        """Report the actual backend, approval mode and rlimit policy (UI/audit surface)."""
        status = _sandbox_status(self._sandbox)
        backend = str(status.get("backend") or BACKEND_UNAVAILABLE)
        return {
            "backend": backend,
            "sandboxed": backend == BUBBLEWRAP and status.get("sandboxed") is True,
            "platform": sys.platform,
            "bwrap_available": bool(status.get("bwrap_available", False)),
            "warning": status.get("warning"),
            "approval_gate": "wired" if self._approval_gate is not None else "deny_by_default",
            "apply_rlimits": self.apply_rlimits,
            "cpu_seconds": self.cpu_seconds,
            "in_sandbox_cwd": IN_SANDBOX_WORKDIR,
        }

    # -- the spawner contract ------------------------------------------------------

    def __call__(self, *, argv: Sequence[str], cwd: str, shell: str,
                 on_output: Callable[[bytes], None],
                 on_exit: Callable[[Optional[int]], None]) -> TerminalProcess:
        """Spawn the shell inside the sandbox, or raise without starting anything."""
        command = _validate_command(argv)
        bind_path = _bind_path_for(cwd, self.bind_root)
        isolation = _isolation(self._sandbox, bind_path, apply_rlimits=self.apply_rlimits,
                               cpu_seconds=self.cpu_seconds)
        final_argv = [*isolation.prefix, *command]
        request = TerminalApprovalRequest(
            backend=isolation.backend, platform=sys.platform,
            shell=shell if isinstance(shell, str) else "",
            argv=tuple(final_argv), bind_path=str(bind_path), sandboxed=True,
        )
        self._require_approval(request)
        factory = self._process_factory or _default_process_factory
        try:
            return factory(argv=final_argv, cwd=str(bind_path), limits=isolation.limits,
                           on_output=on_output, on_exit=on_exit)
        except ToolError:
            raise
        except (OSError, ValueError):
            raise ToolError("SESSION_START_FAILED",
                            "sandboxed terminal process could not be started") from None

    def _require_approval(self, request: TerminalApprovalRequest) -> None:
        gate = self._approval_gate
        if gate is None:
            raise ToolError(ERROR_APPROVAL_DENIED,
                            "terminal approval gate is not wired; session denied",
                            details={**request.to_dict(), "reason": "no_approval_gate"})
        try:
            decision = gate(request)
        except Exception as exc:
            # A gate that cannot decide must never be read as consent.
            raise ToolError(ERROR_APPROVAL_DENIED,
                            "terminal approval gate failed; session denied",
                            details={**request.to_dict(), "reason": "approval_gate_error",
                                     "error": type(exc).__name__}) from None
        if decision is True:
            return
        reason = "approval_denied" if decision is False else "invalid_approval_decision"
        raise ToolError(ERROR_APPROVAL_DENIED, "terminal session creation was not approved",
                        details={**request.to_dict(), "reason": reason,
                                 "decision_type": type(decision).__name__})


def sandboxed_spawner(sandbox: object, approval_gate: Optional[ApprovalGate] = None, *,
                      process_factory: Optional[ProcessFactory] = None,
                      apply_rlimits: bool = True, cpu_seconds: float = DEFAULT_CPU_SECONDS,
                      bind_root: Optional[Callable[[str], object]] = None,
                      ) -> SandboxedTerminalSpawner:
    """Build the sandboxed ``TerminalSpawner`` seam (deny-by-default approval)."""
    return SandboxedTerminalSpawner(
        sandbox, approval_gate, process_factory=process_factory,
        apply_rlimits=apply_rlimits, cpu_seconds=cpu_seconds, bind_root=bind_root,
    )


def build_sandboxed_manager(sandbox: object, approval_gate: Optional[ApprovalGate] = None, *,
                            process_factory: Optional[ProcessFactory] = None,
                            apply_rlimits: bool = True,
                            cpu_seconds: float = DEFAULT_CPU_SECONDS,
                            bind_root: Optional[Callable[[str], object]] = None,
                            **manager_options: object) -> TerminalSessionManager:
    """Wire the sandboxed spawner into a ``TerminalSessionManager``.

    ``manager_options`` are forwarded verbatim to ``TerminalSessionManager`` (bounds,
    clock, ``workspace_root``, ...). Omitting ``approval_gate`` keeps the manager
    deny-by-default: it will refuse every ``create_session`` instead of running an
    unapproved shell.
    """
    spawner = sandboxed_spawner(
        sandbox, approval_gate, process_factory=process_factory,
        apply_rlimits=apply_rlimits, cpu_seconds=cpu_seconds, bind_root=bind_root,
    )
    return TerminalSessionManager(spawner=spawner, **manager_options)  # type: ignore[arg-type]