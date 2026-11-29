"""Bounded, workspace-scoped persistent terminals for the P10 IDE panel.

``services/tools/sandbox.py`` owns *one-shot* execution (``run_shell`` / ``run_python``) and
that contract is frozen; this module does not touch it. It adds the complementary long-lived
seam the workbench terminal pane needs:

* ``create_session(workspace_id, run_id, cwd=None, shell=None) -> session_id``
* ``write(session_id, data)`` -- feed stdin
* ``read(session_id, max_bytes, cursor=None)`` -- bounded output tail (snapshot) or the
  incremental chunk after ``cursor``, plus running/exited state and ``next_cursor``
* ``close(session_id)`` / ``list_sessions(workspace_id)``
* ``reap_idle()`` / ``shutdown()`` -- periodic and teardown helpers

Bounded
-------
At most ``max_sessions`` sessions are retained; a new session first evicts the oldest
(FIFO by creation order): its process is stopped and its id is forgotten. Each session
keeps only a tail ring of ``read_buffer_bytes``; older bytes are dropped and counted in
``dropped_bytes`` so a flooding process cannot exhaust memory. Every public call lazily
reaps sessions idle for ``idle_timeout_seconds`` (they become ``closed`` tombstones with
``close_reason="idle_timeout"`` so the tail can still be drained).

Injectable spawner
------------------
The manager never imports ``subprocess`` at session level unless it uses the default
:func:`subprocess_spawner`. A spawner is called as::

    spawner(*, argv, cwd, shell, on_output, on_exit) -> TerminalProcess

where ``TerminalProcess`` exposes ``write(bytes)``, ``poll() -> int | None`` and
``stop(*, timeout_seconds)``. Output is *pushed* by the spawner through ``on_output`` and
the exit code through ``on_exit``; ``stop()`` must not block waiting for those callbacks
(the manager calls it while holding its re-entrant lock). Tests inject a fake echo
process, so the suite never executes a real shell.

Errors (``services.tools.models.ToolError``)
--------------------------------------------
``SESSION_NOT_FOUND``
    Unknown id, or a session owned by another workspace. Both report an identical
    payload, so session existence in another workspace is not leaked.
``SESSION_CLOSED``
    Input to a session that has exited or was closed/reaped.
``VALIDATION_FAILED``
    Malformed workspace/run/session id, cwd, shell, input bytes, or bounds.
``SESSION_START_FAILED``
    The spawner could not start a process (fail closed, no half-registered session).

Security posture
----------------
This is the IDE convenience seam, *not* a stronger boundary than ``ProcessSandbox``:
it runs plain pipes (no PTY yet), so job control, full-screen TUI programs and line
editing are not equivalent to a real terminal. ``cwd`` is validated as an existing
directory and, when ``workspace_root`` is configured, must resolve inside that root
(symlinks resolved) and is projected as a workspace-relative path instead of a host
path. ``shell`` is constrained to a name allowlist taken from the host environment,
so it can never smuggle a command line. Running this seam inside bubblewrap (or behind
an approval gate) is deferred wiring, not a property of this module.
"""
from __future__ import annotations

import math
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Protocol, Sequence

from services.tools.models import ToolError, utc_now

CLOSE_CLIENT = "client"
CLOSE_IDLE = "idle_timeout"
CLOSE_EVICTION = "eviction"
CLOSE_SHUTDOWN = "shutdown"

STATE_RUNNING = "running"
STATE_EXITED = "exited"
STATE_CLOSED = "closed"

DEFAULT_ALLOWED_SHELLS = frozenset({
    "sh", "bash", "dash", "zsh", "ksh", "fish", "ash",
    "cmd", "cmd.exe", "pwsh", "pwsh.exe", "powershell", "powershell.exe",
})

# Mirrors services.tools.models._ID_PATTERNS; kept local so this module stays additive.
_WORKSPACE_ID_RE = re.compile(r"^ws_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_RUN_ID_RE = re.compile(r"^run_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_SHELL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._+-]{0,63}$")


class TerminalProcess(Protocol):
    """The minimal duplex handle a session needs from a spawned process."""

    def write(self, data: bytes) -> None: ...

    def poll(self) -> Optional[int]: ...

    def stop(self, *, timeout_seconds: float = 2.0) -> None: ...


class TerminalSpawner(Protocol):
    """Starts one process. ``cwd`` is already validated and resolved by the manager."""

    def __call__(self, *, argv: Sequence[str], cwd: str, shell: str,
                 on_output: Callable[[bytes], None],
                 on_exit: Callable[[Optional[int]], None]) -> TerminalProcess: ...


def default_shell() -> str:
    """Name of the host's default interactive interpreter (no host path is exposed)."""
    if os.name == "nt":
        return Path(os.environ.get("COMSPEC") or "cmd.exe").name
    for name in ("bash", "sh", "dash", "zsh"):
        if shutil.which(name):
            return name
    return "sh"


class _SubprocessTerminalProcess:
    """Default spawner handle: pipes + one daemon pump thread pushing output."""

    def __init__(self, process: "subprocess.Popen[bytes]",
                 on_output: Callable[[bytes], None],
                 on_exit: Callable[[Optional[int]], None]):
        self._process = process
        self._on_output = on_output
        self._on_exit = on_exit
        self._pump = threading.Thread(target=self._read_loop, name=f"terminal-pump-{process.pid}",
                                      daemon=True)
        self._pump.start()

    def _read_loop(self) -> None:
        stream = self._process.stdout
        try:
            while True:
                chunk = stream.read(4096) if stream is not None else b""
                if not chunk:
                    break
                self._on_output(chunk)
        except (OSError, ValueError):
            pass
        finally:
            code = self._reap()
            try:
                self._on_exit(code)
            except Exception:
                pass

    def _reap(self) -> Optional[int]:
        try:
            return self._process.wait(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            return self._process.poll()

    def write(self, data: bytes) -> None:
        stdin = self._process.stdin
        if stdin is None:
            raise OSError("terminal stdin is not available")
        stdin.write(data)
        stdin.flush()

    def poll(self) -> Optional[int]:
        return self._process.poll()

    def stop(self, *, timeout_seconds: float = 2.0) -> None:
        _stop_process_tree(self._process, timeout_seconds)
        for stream in (self._process.stdin, self._process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
        # Deliberately no join(): the pump thread may be blocked on the manager lock
        # held by the caller, and joining here would deadlock.


def _signal_group(pid: int, signum: int) -> None:
    try:
        os.killpg(os.getpgid(pid), signum)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _stop_process_tree(process: "subprocess.Popen[bytes]", timeout_seconds: float) -> None:
    """Terminate the session process and everything it spawned (bounded waits)."""
    if process.poll() is not None:
        return
    try:
        if os.name == "posix":
            _signal_group(process.pid, signal.SIGTERM)
        else:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=False, timeout=3)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        process.wait(timeout=timeout_seconds)
        return
    except (subprocess.TimeoutExpired, OSError):
        pass
    try:
        if os.name == "posix":
            _signal_group(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=timeout_seconds)
    except (subprocess.TimeoutExpired, OSError):
        pass


def subprocess_spawner(*, argv: Sequence[str], cwd: str, shell: str,
                       on_output: Callable[[bytes], None],
                       on_exit: Callable[[Optional[int]], None]) -> TerminalProcess:
    """Default spawner: the shell from ``argv[0]`` over pipes in its own process tree."""
    executable = shutil.which(argv[0]) or (argv[0] if os.path.isabs(argv[0]) else None)
    if executable is None:
        raise ToolError("VALIDATION_FAILED", "shell is not available on this host",
                        details={"shell": shell})
    kwargs: dict[str, object] = {
        "cwd": cwd, "stdin": subprocess.PIPE, "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT, "bufsize": 0, "shell": False,
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True
    else:
        kwargs["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP |
                                  getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        process = subprocess.Popen([executable, *argv[1:]], **kwargs)
    except (OSError, ValueError):
        raise ToolError("SESSION_START_FAILED",
                        "terminal process could not be started") from None
    return _SubprocessTerminalProcess(process, on_output, on_exit)


def _positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _positive_float(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return float(value)


def _validate_workspace_id(workspace_id: object) -> str:
    if not isinstance(workspace_id, str) or not _WORKSPACE_ID_RE.fullmatch(workspace_id):
        raise ToolError("VALIDATION_FAILED", "workspace_id is not a contract identifier")
    return workspace_id


def _validate_run_id(run_id: object) -> str:
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        raise ToolError("VALIDATION_FAILED", "run_id is not a contract identifier")
    return run_id


@dataclass
class _Session:
    session_id: str
    workspace_id: str
    run_id: str
    shell: str
    cwd: str                 # workspace-relative projection (never a bare host path)
    cwd_path: str            # resolved host path used to spawn the process
    argv: list[str]
    created_seq: int
    created_mono: float
    created_at: str
    last_activity_mono: float
    last_activity_at: str
    process: Optional[TerminalProcess] = None
    buffer: bytearray = field(default_factory=bytearray)
    total_bytes: int = 0
    dropped_bytes: int = 0
    state: str = STATE_RUNNING
    exit_code: Optional[int] = None
    close_reason: Optional[str] = None
    closed_at: Optional[str] = None


class TerminalSessionManager:
    """Owns the workbench's persistent terminal sessions; bounded and workspace-scoped."""

    def __init__(self, *, spawner: Optional[TerminalSpawner] = None,
                 max_sessions: int = 8, idle_timeout_seconds: float = 900.0,
                 read_buffer_bytes: int = 64 * 1024, max_read_bytes: int = 64 * 1024,
                 max_write_bytes: int = 64 * 1024, process_stop_timeout_seconds: float = 2.0,
                 allowed_shells: Optional[Sequence[str]] = None,
                 workspace_root: Optional[Callable[[str], object]] = None,
                 clock: Callable[[], float] = time.monotonic):
        self.spawner: TerminalSpawner = spawner or subprocess_spawner
        self.max_sessions = _positive_int(max_sessions, "max_sessions")
        self.idle_timeout_seconds = _positive_float(idle_timeout_seconds, "idle_timeout_seconds")
        self.read_buffer_bytes = _positive_int(read_buffer_bytes, "read_buffer_bytes")
        self.max_read_bytes = _positive_int(max_read_bytes, "max_read_bytes")
        self.max_write_bytes = _positive_int(max_write_bytes, "max_write_bytes")
        self.process_stop_timeout_seconds = _positive_float(process_stop_timeout_seconds,
                                                            "process_stop_timeout_seconds")
        shells = DEFAULT_ALLOWED_SHELLS if allowed_shells is None else allowed_shells
        if isinstance(shells, str) or not all(isinstance(name, str) and name for name in shells):
            raise ValueError("allowed_shells must be an iterable of shell names")
        self.allowed_shells = frozenset(name.lower() for name in shells)
        if workspace_root is not None and not callable(workspace_root):
            raise ValueError("workspace_root must be callable or None")
        if not callable(clock):
            raise ValueError("clock must be callable")
        self.workspace_root = workspace_root
        self._clock = clock
        self._lock = threading.RLock()
        self._sessions: dict[str, _Session] = {}
        self._sequence = 0

    @property
    def session_count(self) -> int:
        with self._lock:
            return len(self._sessions)

    # -- lifecycle ---------------------------------------------------------------

    def create_session(self, workspace_id: str, run_id: str, cwd: Optional[object] = None,
                       shell: Optional[str] = None) -> str:
        """Spawn one shell session rooted at ``cwd`` and return its opaque id."""
        with self._lock:
            now = self._clock()
            self._reap_idle_locked(now)
            workspace = _validate_workspace_id(workspace_id)
            run = _validate_run_id(run_id)
            root = self._workspace_root_for(workspace)
            cwd_path, cwd_display = self._validate_cwd(cwd, root)
            name = self._validate_shell(shell)
            while len(self._sessions) >= self.max_sessions:
                self._evict_locked()
            self._sequence += 1
            record = _Session(
                session_id=f"term_{uuid.uuid4()}", workspace_id=workspace, run_id=run,
                shell=name, cwd=cwd_display, cwd_path=str(cwd_path), argv=[name],
                created_seq=self._sequence, created_mono=now, created_at=utc_now(),
                last_activity_mono=now, last_activity_at=utc_now(),
            )
            try:
                process = self.spawner(
                    argv=list(record.argv), cwd=record.cwd_path, shell=name,
                    on_output=self._output_sink(record),
                    on_exit=self._exit_sink(record),
                )
            except ToolError:
                raise
            except Exception:
                raise ToolError("SESSION_START_FAILED",
                                "terminal process could not be started") from None
            record.process = process
            self._sessions[record.session_id] = record
            self._refresh(record)
            return record.session_id

    def write(self, session_id: str, data: "str | bytes | bytearray | memoryview",
              *, workspace_id: Optional[str] = None) -> dict[str, object]:
        """Send input to a running session. ``workspace_id`` enforces the caller scope."""
        payload = self._validate_data(data)
        with self._lock:
            now = self._clock()
            self._reap_idle_locked(now)
            record = self._require(session_id, workspace_id)
            self._refresh(record)
            if record.state != STATE_RUNNING or record.process is None:
                raise ToolError("SESSION_CLOSED", "terminal session is not running",
                                details={"session_id": record.session_id, "state": record.state})
            try:
                record.process.write(payload)
            except (BrokenPipeError, OSError, ValueError):
                self._refresh(record)
                if record.state == STATE_RUNNING:
                    record.state = STATE_EXITED
                raise ToolError("SESSION_CLOSED", "terminal session is not running",
                                details={"session_id": record.session_id,
                                         "state": record.state}) from None
            record.last_activity_mono = now
            record.last_activity_at = utc_now()
            self._refresh(record)
            return {"session_id": record.session_id, "state": record.state,
                    "bytes_written": len(payload)}

    def read(self, session_id: str, max_bytes: Optional[int] = None,
             *, cursor: Optional[int] = None,
             workspace_id: Optional[str] = None) -> dict[str, object]:
        """Read the session's output, either as a tail snapshot or as a cursor chunk.

        ``cursor`` None returns the bounded tail snapshot (re-readable, non-destructive).
        ``cursor=N`` returns at most ``max_bytes`` of output emitted after offset ``N``
        and reports ``next_cursor`` so the panel can append incrementally; bytes that
        already fell out of the tail ring are skipped (``truncated=True``).
        """
        limit = self._validate_max_bytes(max_bytes)
        position = self._validate_cursor(cursor)
        with self._lock:
            now = self._clock()
            self._reap_idle_locked(now)
            record = self._require(session_id, workspace_id)
            self._refresh(record)
            record.last_activity_mono = now
            record.last_activity_at = utc_now()
            return self._projection(record, limit, now, position)

    def close(self, session_id: str, *, workspace_id: Optional[str] = None) -> dict[str, object]:
        """Stop the session and keep its bounded tail readable. Idempotent."""
        with self._lock:
            now = self._clock()
            self._reap_idle_locked(now)
            record = self._require(session_id, workspace_id)
            self._refresh(record)
            self._close_locked(record, CLOSE_CLIENT)
            return self._summary(record, now)

    def list_sessions(self, workspace_id: str) -> list[dict[str, object]]:
        """Summaries for one workspace only, oldest first (closed tombstones included)."""
        with self._lock:
            workspace = _validate_workspace_id(workspace_id)
            now = self._clock()
            self._reap_idle_locked(now)
            records = sorted((record for record in self._sessions.values()
                              if record.workspace_id == workspace),
                             key=lambda record: record.created_seq)
            return [self._summary(record, now) for record in records]

    def reap_idle(self, *, now: Optional[float] = None) -> list[str]:
        """Close sessions idle past the timeout and return the reaped session ids."""
        with self._lock:
            moment = self._clock() if now is None else float(now)
            return [record.session_id for record in self._reap_idle_locked(moment)]

    def shutdown(self) -> list[str]:
        """Stop and forget every session (process teardown / test cleanup)."""
        with self._lock:
            for record in self._sessions.values():
                self._close_locked(record, CLOSE_SHUTDOWN)
            session_ids = list(self._sessions)
            self._sessions.clear()
            return session_ids

    # -- internals ---------------------------------------------------------------

    def _output_sink(self, record: _Session) -> Callable[[bytes], None]:
        def on_output(chunk: bytes) -> None:
            if not chunk:
                return
            with self._lock:
                record.buffer.extend(chunk)
                record.total_bytes += len(chunk)
                overflow = len(record.buffer) - self.read_buffer_bytes
                if overflow > 0:
                    del record.buffer[:overflow]
                    record.dropped_bytes += overflow
        return on_output

    def _exit_sink(self, record: _Session) -> Callable[[Optional[int]], None]:
        def on_exit(code: Optional[int]) -> None:
            with self._lock:
                if record.exit_code is None:
                    record.exit_code = code
                if record.state == STATE_RUNNING:
                    record.state = STATE_EXITED
        return on_exit

    def _refresh(self, record: _Session) -> None:
        """Fold a busy process's exit into the record (poll is authoritative)."""
        if record.state != STATE_RUNNING or record.process is None:
            return
        code = record.process.poll()
        if code is not None:
            if record.exit_code is None:
                record.exit_code = code
            record.state = STATE_EXITED

    def _require(self, session_id: object, workspace_id: Optional[str]) -> _Session:
        if not isinstance(session_id, str) or not session_id:
            raise ToolError("VALIDATION_FAILED", "session_id must be a non-empty string")
        if workspace_id is not None:
            _validate_workspace_id(workspace_id)
        record = self._sessions.get(session_id)
        # A foreign workspace and a never-existing id are indistinguishable on purpose.
        if record is None or (workspace_id is not None and record.workspace_id != workspace_id):
            raise ToolError("SESSION_NOT_FOUND", "terminal session does not exist",
                            details={"session_id": session_id})
        return record

    def _close_locked(self, record: _Session, reason: str) -> bool:
        if record.state == STATE_CLOSED:
            return False
        record.state = STATE_CLOSED
        record.close_reason = reason
        record.closed_at = utc_now()
        self._stop_locked(record)
        return True

    def _stop_locked(self, record: _Session) -> None:
        process = record.process
        if process is None:
            return
        try:
            process.stop(timeout_seconds=self.process_stop_timeout_seconds)
        except Exception:
            # The record is already terminal; a broken handle must not wedge the manager.
            pass

    def _reap_idle_locked(self, now: float) -> list[_Session]:
        reaped: list[_Session] = []
        for record in list(self._sessions.values()):
            if record.state == STATE_CLOSED:
                continue
            if now - record.last_activity_mono < self.idle_timeout_seconds:
                continue
            self._close_locked(record, CLOSE_IDLE)
            reaped.append(record)
        return reaped

    def _evict_locked(self) -> Optional[_Session]:
        if not self._sessions:
            return None
        victim = min(self._sessions.values(), key=lambda record: record.created_seq)
        self._close_locked(victim, CLOSE_EVICTION)
        self._sessions.pop(victim.session_id, None)
        return victim

    def _workspace_root_for(self, workspace_id: str) -> Optional[Path]:
        resolver = self.workspace_root
        if resolver is None:
            return None
        try:
            raw = resolver(workspace_id)
        except ToolError:
            raise
        except (OSError, ValueError):
            raise ToolError("VALIDATION_FAILED", "workspace root is unavailable") from None
        if raw is None or not isinstance(raw, (str, os.PathLike)):
            raise ToolError("VALIDATION_FAILED", "workspace root is unavailable")
        try:
            root = Path(raw).resolve()
        except (OSError, RuntimeError):
            raise ToolError("VALIDATION_FAILED", "workspace root is unavailable") from None
        if not root.is_dir():
            raise ToolError("VALIDATION_FAILED", "workspace root is unavailable")
        return root

    @staticmethod
    def _validate_cwd(cwd: object, root: Optional[Path]) -> tuple[Path, str]:
        given: Optional[str] = None
        if cwd is None:
            if root is None:
                raise ToolError("VALIDATION_FAILED",
                                "cwd is required when no workspace root is configured")
            candidate = root
        else:
            if isinstance(cwd, bytes) or not isinstance(cwd, (str, os.PathLike)):
                raise ToolError("VALIDATION_FAILED", "cwd must be a path string")
            given = os.fspath(cwd)
            if not given or "\x00" in given:
                raise ToolError("VALIDATION_FAILED", "cwd must be a non-empty path without NUL")
            candidate = Path(given)
            if not candidate.is_absolute():
                if root is None:
                    raise ToolError("VALIDATION_FAILED",
                                    "cwd must be absolute when no workspace root is configured")
                candidate = root / candidate
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            raise ToolError("VALIDATION_FAILED", "cwd could not be resolved") from None
        if not resolved.is_dir():
            raise ToolError("VALIDATION_FAILED", "cwd must be an existing directory")
        if root is not None and resolved != root and root not in resolved.parents:
            raise ToolError("VALIDATION_FAILED", "cwd is outside the workspace",
                            details={"cwd": given})
        if root is None:
            display = str(resolved)
        elif resolved == root:
            display = "."
        else:
            display = resolved.relative_to(root).as_posix()
        return resolved, display

    def _validate_shell(self, shell: object) -> str:
        if shell is None:
            name = default_shell()
        elif isinstance(shell, str):
            name = shell.strip()
        else:
            raise ToolError("VALIDATION_FAILED", "shell must be a plain interpreter name")
        if not name or "\x00" in name or not _SHELL_RE.fullmatch(name):
            raise ToolError("VALIDATION_FAILED", "shell must be a plain interpreter name")
        name = name.lower()  # the allowlist is canonical; also keeps argv resolution portable
        if name not in self.allowed_shells:
            raise ToolError("VALIDATION_FAILED", "shell is not allowed", details={"shell": name})
        return name

    def _validate_max_bytes(self, max_bytes: object) -> int:
        if max_bytes is None:
            return self.max_read_bytes
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int):
            raise ToolError("VALIDATION_FAILED", "max_bytes must be an integer")
        if max_bytes < 1 or max_bytes > self.max_read_bytes:
            raise ToolError("VALIDATION_FAILED", "max_bytes is out of bounds",
                            details={"max_read_bytes": self.max_read_bytes})
        return max_bytes

    def _validate_cursor(self, cursor: object) -> Optional[int]:
        if cursor is None:
            return None
        if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
            raise ToolError("VALIDATION_FAILED", "cursor must be a non-negative integer")
        return cursor

    def _validate_data(self, data: object) -> bytes:
        if isinstance(data, str):
            payload = data.encode("utf-8")
        elif isinstance(data, (bytes, bytearray, memoryview)):
            payload = bytes(data)
        else:
            raise ToolError("VALIDATION_FAILED", "terminal input must be text or bytes")
        if not payload:
            raise ToolError("VALIDATION_FAILED", "terminal input must be non-empty")
        if b"\x00" in payload:
            raise ToolError("VALIDATION_FAILED", "terminal input must not contain NUL")
        if len(payload) > self.max_write_bytes:
            raise ToolError("VALIDATION_FAILED", "terminal input exceeds the write limit",
                            details={"max_write_bytes": self.max_write_bytes})
        return payload

    def _summary(self, record: _Session, now: float) -> dict[str, object]:
        return {
            "session_id": record.session_id,
            "workspace_id": record.workspace_id,
            "run_id": record.run_id,
            "shell": record.shell,
            "cwd": record.cwd,
            "state": record.state,
            "exited": record.state != STATE_RUNNING,
            "close_reason": record.close_reason,
            "exit_code": record.exit_code,
            "buffered_bytes": len(record.buffer),
            "dropped_bytes": record.dropped_bytes,
            "created_at": record.created_at,
            "last_activity_at": record.last_activity_at,
            "idle_seconds": round(max(0.0, now - record.last_activity_mono), 3),
        }

    def _projection(self, record: _Session, limit: int, now: float,
                    cursor: Optional[int] = None) -> dict[str, object]:
        """Project a session; ``cursor`` None is a tail snapshot, else an incremental page."""
        buffer_start = record.total_bytes - len(record.buffer)
        if cursor is None:
            # Snapshot mode: at most ``limit`` bytes ending at the live end of the stream.
            start = len(record.buffer) - limit if limit > 0 else len(record.buffer)
            start = max(0, start)
            tail = bytes(record.buffer[start:])
            next_cursor = record.total_bytes
            truncated = bool(record.dropped_bytes or start > buffer_start)
        else:
            # Incremental mode: ``limit`` bytes starting at the caller's offset. A cursor
            # past the end (or below the retained window) degrades to the closest real byte.
            position = min(cursor, record.total_bytes)
            offset = max(0, position - buffer_start)
            tail = bytes(record.buffer[offset:offset + limit])
            next_cursor = buffer_start + offset + len(tail)
            truncated = bool(position < buffer_start or len(record.buffer) - offset > len(tail))
        projection = self._summary(record, now)
        projection["output"] = tail.decode("utf-8", errors="replace")
        projection["output_bytes"] = len(tail)
        projection["next_cursor"] = next_cursor
        projection["truncated"] = truncated
        return projection