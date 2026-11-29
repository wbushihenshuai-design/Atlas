"""Sandboxed terminal spawner + approval gate (additive layer) contract regressions.

Every case injects a *fake* sandbox and a *fake* process factory: no test in this module
starts a real shell, a real bubblewrap process or touches the host process table. An
autouse tripwire replaces the module's default process factory, so any code path that
tried to reach the real exec seam would fail loudly instead of spawning.

The fake sandbox mirrors the real ``ProcessSandbox`` seam the spawner consumes
(``status()``, ``_bwrap_prefix(workspace)``, ``_limits(timeout_ms)``), which is what makes
"the bwrap prefix is applied" and "an unusable seam fails closed" observable without
bubblewrap. One case additionally exercises the *real* ``ProcessSandbox`` on whatever host
runs the suite and asserts the spawner fails closed there unless genuine isolation exists.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Callable, Optional, Sequence

import pytest

from services.tools import terminal_sandbox
from services.tools.models import ToolError
from services.tools.sandbox import BUBBLEWRAP, NOT_SANDBOXED, ProcessSandbox
from services.tools.terminal import STATE_CLOSED, STATE_RUNNING, TerminalSessionManager
from services.tools.terminal_sandbox import (BACKEND_UNAVAILABLE, DEFAULT_CPU_SECONDS,
                                             ERROR_APPROVAL_DENIED, ERROR_NOT_SANDBOXED,
                                             IN_SANDBOX_WORKDIR, SandboxedTerminalSpawner,
                                             build_sandboxed_manager, sandboxed_spawner)
from tests.modules.tools_service.conftest import RUN_ID, WORKSPACE_ID

IS_POSIX = os.name == "posix"
#: The pristine exec seam, captured before the autouse tripwire replaces it.
REAL_DEFAULT_FACTORY = terminal_sandbox._default_process_factory

DEFAULT_PREFIX = (
    "/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session",
    "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--clearenv",
    "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
    "--bind", "{workspace}", IN_SANDBOX_WORKDIR,
    "--chdir", IN_SANDBOX_WORKDIR, "--",
)


class FakeClock:
    """Deterministic clock so no case needs to sleep."""

    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeProcess:
    """Synthetic duplex handle: records stdin and echoes through the manager's sink."""

    def __init__(self, *, on_output: Callable[[bytes], None],
                 on_exit: Callable[[Optional[int]], None]):
        self._on_output = on_output
        self._on_exit = on_exit
        self._running = True
        self._exit_code: Optional[int] = None
        self.received = bytearray()
        self.stops = 0

    def write(self, data: bytes) -> None:
        if not self._running:
            raise BrokenPipeError("synthetic process is gone")
        self.received.extend(data)
        self._on_output(b"box:" + data)

    def poll(self) -> Optional[int]:
        return None if self._running else self._exit_code

    def stop(self, *, timeout_seconds: float = 2.0) -> None:
        del timeout_seconds
        self.stops += 1
        if self._running:
            self._running = False
            self._exit_code = -15
            self._on_exit(self._exit_code)


class RecordingFactory:
    """Fake process factory: records the exact argv/limits it was handed, spawns nothing."""

    def __init__(self, *, raises: Optional[BaseException] = None):
        self.calls: list[dict[str, object]] = []
        self.processes: list[FakeProcess] = []
        self.raises = raises

    def __call__(self, *, argv: Sequence[str], cwd: str,
                 limits: Optional[Callable[[], None]],
                 on_output: Callable[[bytes], None],
                 on_exit: Callable[[Optional[int]], None]) -> FakeProcess:
        self.calls.append({"argv": list(argv), "cwd": cwd, "limits": limits})
        if self.raises is not None:
            raise self.raises
        process = FakeProcess(on_output=on_output, on_exit=on_exit)
        self.processes.append(process)
        return process


class FakeSandbox:
    """Stands in for ``ProcessSandbox`` with the same three-member seam."""

    def __init__(self, *, backend: str = BUBBLEWRAP, sandboxed: bool = True,
                 prefix: Optional[Sequence[str]] = None, warning: Optional[str] = None):
        self._backend = backend
        self._sandboxed = sandboxed
        self._prefix = None if prefix is None else list(prefix)
        self._warning = warning
        self.bound: list[Path] = []
        self.limits_calls: list[int] = []
        self.applied: Optional[Callable[[], None]] = None

    def expected(self, workspace: Path) -> list[str]:
        """The prefix this sandbox would build, without recording a call."""
        base = DEFAULT_PREFIX if self._prefix is None else tuple(self._prefix)
        return [part.replace("{workspace}", str(workspace)) for part in base]

    def status(self) -> dict[str, object]:
        status: dict[str, object] = {
            "backend": self._backend, "sandboxed": self._sandboxed,
            "bwrap_available": self._backend == BUBBLEWRAP,
        }
        if self._warning is not None:
            status["warning"] = self._warning
        return status

    def _bwrap_prefix(self, workspace: Path) -> list[str]:
        self.bound.append(Path(workspace))
        return self.expected(Path(workspace))

    def _limits(self, timeout_ms: int):
        self.limits_calls.append(timeout_ms)
        self.applied = _unreachable_limits()
        return self.applied


def _unreachable_limits() -> Callable[[], None]:
    def apply() -> None:  # pragma: no cover - only a real spawn would ever call it
        raise AssertionError("the fake rlimit callable must never be executed")

    return apply


class RecordingGate:
    """Approval gate double: records requests and returns a scripted decision."""

    def __init__(self, decision: object = True):
        self.decision = decision
        self.requests: list[object] = []
        self.calls = 0

    def __call__(self, request: object) -> object:
        self.calls += 1
        self.requests.append(request)
        if isinstance(self.decision, BaseException):
            raise self.decision
        return self.decision


class NoPrefixSeam(FakeSandbox):
    _bwrap_prefix = None  # type: ignore[assignment]


class NoLimitSeam(FakeSandbox):
    _limits = None  # type: ignore[assignment]


class ExplodingPrefix(FakeSandbox):
    def _bwrap_prefix(self, workspace: Path) -> list[str]:
        raise OSError("synthetic prefix failure")


class ExplodingStatus(FakeSandbox):
    def status(self) -> dict[str, object]:
        raise RuntimeError("synthetic status failure")


class InvalidStatus(FakeSandbox):
    def status(self) -> object:  # type: ignore[override]
        return None


@pytest.fixture(autouse=True)
def _no_real_process(monkeypatch):
    """Tripwire: the default exec seam must never be reached by this suite."""
    def forbidden(*, argv, cwd, limits, on_output, on_exit):
        raise AssertionError(
            f"this suite must never start a real process (argv={list(argv)!r}, cwd={cwd!r})")

    monkeypatch.setattr(terminal_sandbox, "_default_process_factory", forbidden)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "sandboxed-terminal-ws"
    root.mkdir()
    return root


@pytest.fixture
def sandbox() -> FakeSandbox:
    return FakeSandbox()


@pytest.fixture
def factory() -> RecordingFactory:
    return RecordingFactory()


@pytest.fixture
def gate() -> RecordingGate:
    return RecordingGate(True)


@pytest.fixture
def manager(sandbox, gate, factory, clock, workspace) -> TerminalSessionManager:
    return build_sandboxed_manager(
        sandbox, gate, process_factory=factory, clock=clock,
        workspace_root=lambda _workspace_id: workspace,
        max_sessions=3, idle_timeout_seconds=60.0, read_buffer_bytes=1024,
        max_read_bytes=1024, max_write_bytes=1024,
    )


def _spawn(spawner: SandboxedTerminalSpawner, cwd: Optional[Path] = None):
    return spawner(argv=["sh"], cwd=str(cwd or Path.cwd()), shell="sh",
                   on_output=lambda _chunk: None, on_exit=lambda _code: None)


# -- the bwrap prefix is applied ------------------------------------------------

def test_creating_a_session_prefixes_the_shell_with_bubblewrap(manager, sandbox, factory, workspace):
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")

    assert isinstance(session_id, str) and session_id.startswith("term_")
    assert len(factory.calls) == 1
    recorded = factory.calls[0]
    assert recorded["argv"] == [*sandbox.expected(workspace.resolve()), "sh"]
    assert recorded["argv"][0] == "/usr/bin/bwrap"
    assert "--unshare-all" in recorded["argv"] and "--die-with-parent" in recorded["argv"]
    assert recorded["cwd"] == str(workspace.resolve())
    assert sandbox.bound == [workspace.resolve()], "the prefix must bind the session cwd"
    assert factory.processes[0].received == bytearray(), "nothing may have been executed"


@pytest.mark.parametrize("shell", ["sh", "bash", "dash"])
def test_every_allowed_shell_is_prefixed_and_never_run_bare(manager, sandbox, factory,
                                                            workspace, shell):
    manager.create_session(WORKSPACE_ID, RUN_ID, shell=shell)
    argv = factory.calls[0]["argv"]
    prefix = sandbox.expected(workspace.resolve())
    assert argv[:len(prefix)] == prefix
    assert argv[-1] == shell
    assert argv.index("--") == len(argv) - 2, "the shell must sit after bwrap's terminator"


def test_the_sandbox_rlimits_are_applied_to_the_session(sandbox, gate, factory, clock, workspace):
    manager = build_sandboxed_manager(sandbox, gate, process_factory=factory, clock=clock,
                                      workspace_root=lambda _workspace_id: workspace)
    manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")

    assert sandbox.limits_calls == [int(DEFAULT_CPU_SECONDS * 1000)]
    assert factory.calls[0]["limits"] is sandbox.applied
    assert callable(factory.calls[0]["limits"])


def test_rlimits_can_be_disabled_explicitly(sandbox, gate, factory, clock, workspace):
    manager = build_sandboxed_manager(sandbox, gate, process_factory=factory,
                                      apply_rlimits=False, clock=clock,
                                      workspace_root=lambda _workspace_id: workspace)
    manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")

    assert sandbox.limits_calls == [], "no rlimit seam is touched when they are off"
    assert factory.calls[0]["limits"] is None


def test_cpu_seconds_sizes_the_rlimit_backstop(sandbox, gate, factory, clock, workspace):
    manager = build_sandboxed_manager(sandbox, gate, process_factory=factory, clock=clock,
                                      cpu_seconds=42.0,
                                      workspace_root=lambda _workspace_id: workspace)
    manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    assert sandbox.limits_calls == [42_000]


def test_a_session_still_speaks_the_terminal_process_contract(manager, factory):
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    written = manager.write(session_id, "echo hi\n", workspace_id=WORKSPACE_ID)
    assert written == {"session_id": session_id, "state": STATE_RUNNING, "bytes_written": 8}
    assert bytes(factory.processes[0].received) == b"echo hi\n"

    reading = manager.read(session_id, 1024, workspace_id=WORKSPACE_ID)
    assert reading["output"] == "box:echo hi\n"
    assert reading["state"] == STATE_RUNNING and reading["exited"] is False

    closed = manager.close(session_id, workspace_id=WORKSPACE_ID)
    assert closed["state"] == STATE_CLOSED and closed["close_reason"] == "client"
    assert factory.processes[0].stops == 1


# -- fail closed when isolation is unavailable ----------------------------------

def test_unavailable_isolation_fails_closed_and_spawns_nothing(manager, factory):
    manager.spawner = sandboxed_spawner(FakeSandbox(backend=BACKEND_UNAVAILABLE, sandboxed=False),
                                        RecordingGate(True), process_factory=factory)
    with pytest.raises(ToolError) as caught:
        manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")

    error = caught.value
    assert error.code == ERROR_NOT_SANDBOXED
    assert error.retryable is False
    assert error.details["backend"] == BACKEND_UNAVAILABLE
    assert error.details["sandboxed"] is False
    assert error.details["reason"] == "isolation_unavailable"
    assert "unsandboxed" in error.message
    assert factory.calls == [], "no process may be started when isolation is unavailable"
    assert manager.session_count == 0 and manager.list_sessions(WORKSPACE_ID) == []


def test_windows_backend_fails_closed_without_relabeling(manager, factory):
    """The ProcessSandbox Windows development fallback must stay labelled unsandboxed."""
    windows = FakeSandbox(backend=NOT_SANDBOXED, sandboxed=False,
                          warning="Windows host execution is a development fallback, "
                                  "not a security boundary")
    spawner = sandboxed_spawner(windows, RecordingGate(True), process_factory=factory)
    manager.spawner = spawner

    assert spawner.backend == NOT_SANDBOXED
    description = spawner.describe()
    assert description["backend"] == NOT_SANDBOXED
    assert description["sandboxed"] is False
    assert "not a security boundary" in str(description["warning"])

    with pytest.raises(ToolError) as caught:
        manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    error = caught.value
    assert error.code == ERROR_NOT_SANDBOXED
    assert error.details["backend"] == NOT_SANDBOXED
    assert error.details["sandboxed"] is False
    assert error.details["reason"] == "unsandboxed_host_backend"
    assert error.details["unsandboxed_execution_refused"] is True
    assert error.details["warning"].startswith("Windows host execution")
    assert factory.calls == []
    assert manager.session_count == 0


def test_real_process_sandbox_fails_closed_on_this_host(factory, workspace):
    """Host truth: with the real ProcessSandbox the spawner spawns only under real bwrap."""
    real = ProcessSandbox()
    status = real.status()
    spawner = sandboxed_spawner(real, RecordingGate(True), process_factory=factory)

    if status["sandboxed"] is True:
        pytest.skip("this host has genuine bubblewrap; there is no unsafe path to prove")
    with pytest.raises(ToolError) as caught:
        _spawn(spawner, workspace)
    error = caught.value
    assert error.code == ERROR_NOT_SANDBOXED
    assert error.details["backend"] == status["backend"], "report the actual backend"
    assert error.details["sandboxed"] is False
    assert error.details["platform"] == sys.platform
    assert factory.calls == []
    assert spawner.describe()["sandboxed"] is False


@pytest.mark.skipif(IS_POSIX, reason="only a non-POSIX host can prove this guard")
def test_the_default_exec_seam_refuses_a_non_posix_spawn(tmp_path: Path):
    """Defence in depth: even a wired-through exec attempt cannot start on Windows/macOS."""
    with pytest.raises(ToolError) as caught:
        REAL_DEFAULT_FACTORY(argv=["/usr/bin/bwrap", "--unshare-all", "--", "sh"],
                             cwd=str(tmp_path), limits=None,
                             on_output=lambda _chunk: None, on_exit=lambda _code: None)
    error = caught.value
    assert error.code == ERROR_NOT_SANDBOXED
    assert error.details["reason"] == "sandbox_requires_posix"
    assert error.details["platform"] == sys.platform
    assert error.details["unsandboxed_execution_refused"] is True


@pytest.mark.parametrize("sandbox,backend,reason", [
    (NoPrefixSeam(), BUBBLEWRAP, "sandbox_prefix_seam_missing"),
    (NoLimitSeam(), BUBBLEWRAP, "sandbox_rlimit_seam_missing"),
    (ExplodingPrefix(), BUBBLEWRAP, "sandbox_prefix_failed"),
    (ExplodingStatus(), BACKEND_UNAVAILABLE, "sandbox_status_failed"),
    (InvalidStatus(), BACKEND_UNAVAILABLE, "sandbox_status_invalid"),
])
def test_an_unusable_sandbox_seam_fails_closed(factory, sandbox, backend, reason):
    spawner = sandboxed_spawner(sandbox, RecordingGate(True), process_factory=factory)
    with pytest.raises(ToolError) as caught:
        _spawn(spawner)
    assert caught.value.code == ERROR_NOT_SANDBOXED
    assert caught.value.details["backend"] == backend
    assert caught.value.details["reason"] == reason
    assert factory.calls == []


def test_a_sandbox_without_status_cannot_be_wired_at_all():
    with pytest.raises(ValueError):
        sandboxed_spawner(object(), RecordingGate(True))


@pytest.mark.parametrize("prefix,reason", [
    (["/usr/bin/bwrap", "--unshare-all", "--die-with-parent"], "sandbox_prefix_incomplete"),
    (["/usr/bin/bwrap", "--die-with-parent", "--"], "sandbox_prefix_not_isolating"),
    (["/bin/sh", "--unshare-all", "--"], "sandbox_prefix_not_bubblewrap"),
])
def test_a_prefix_that_is_not_isolating_is_refused(factory, prefix, reason):
    sandbox = FakeSandbox(prefix=prefix)
    spawner = sandboxed_spawner(sandbox, RecordingGate(True), process_factory=factory)

    with pytest.raises(ToolError) as caught:
        _spawn(spawner)
    assert caught.value.code == ERROR_NOT_SANDBOXED
    assert caught.value.details["reason"] == reason
    assert factory.calls == []


def test_isolation_is_checked_before_the_gate_is_asked(factory):
    gate = RecordingGate(True)
    spawner = sandboxed_spawner(FakeSandbox(backend=BACKEND_UNAVAILABLE, sandboxed=False),
                                gate, process_factory=factory)
    with pytest.raises(ToolError) as caught:
        _spawn(spawner)
    assert caught.value.code == ERROR_NOT_SANDBOXED
    assert gate.calls == 0, "an unisolated request is never presented for approval"
    assert factory.calls == []


def test_spawn_failure_fails_closed_and_registers_nothing(sandbox, gate, clock, workspace):
    factory = RecordingFactory(raises=OSError("synthetic spawn failure"))
    manager = build_sandboxed_manager(sandbox, gate, process_factory=factory, clock=clock,
                                      workspace_root=lambda _workspace_id: workspace)
    with pytest.raises(ToolError) as caught:
        manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    assert caught.value.code == "SESSION_START_FAILED"
    assert manager.session_count == 0
    assert manager.list_sessions(WORKSPACE_ID) == []
    assert len(factory.calls) == 1


# -- approval gate -------------------------------------------------------------

def test_denied_approval_blocks_session_creation(manager, factory):
    manager.spawner = sandboxed_spawner(FakeSandbox(), RecordingGate(False),
                                        process_factory=factory)
    with pytest.raises(ToolError) as caught:
        manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")

    error = caught.value
    assert error.code == ERROR_APPROVAL_DENIED
    assert error.details["reason"] == "approval_denied"
    assert error.details["sandboxed"] is True
    assert factory.calls == [], "a denied request must not spawn"
    assert manager.session_count == 0 and manager.list_sessions(WORKSPACE_ID) == []


def test_default_wiring_denies_every_request(sandbox, factory, clock, workspace):
    manager = build_sandboxed_manager(sandbox, process_factory=factory, clock=clock,
                                      workspace_root=lambda _workspace_id: workspace)
    assert manager.spawner.describe()["approval_gate"] == "deny_by_default"
    with pytest.raises(ToolError) as caught:
        manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    assert caught.value.code == ERROR_APPROVAL_DENIED
    assert caught.value.details["reason"] == "no_approval_gate"
    assert factory.calls == []
    assert manager.session_count == 0


def test_approved_session_is_created_with_the_sandboxed_command_line(manager, factory, gate,
                                                                    workspace):
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")

    assert gate.calls == 1 and len(gate.requests) == 1
    request = gate.requests[0]
    assert request.backend == BUBBLEWRAP
    assert request.sandboxed is True
    assert request.shell == "sh"
    assert request.platform == sys.platform
    assert request.bind_path == str(workspace.resolve())
    assert list(request.argv) == factory.calls[0]["argv"]
    assert request.argv[0].endswith("bwrap")
    assert request.to_dict()["in_sandbox_cwd"] == IN_SANDBOX_WORKDIR
    assert manager.read(session_id, 32, workspace_id=WORKSPACE_ID)["state"] == STATE_RUNNING


def test_the_gate_is_consulted_once_per_session(manager, gate, sandbox):
    first = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    second = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    assert gate.calls == 2 and first != second
    assert len(sandbox.bound) == 2


@pytest.mark.parametrize("decision", ["yes", 1, 0.0, None, {"approved": True}, [], ()])
def test_only_a_literal_true_approves(manager, factory, decision):
    manager.spawner = sandboxed_spawner(FakeSandbox(), RecordingGate(decision),
                                        process_factory=factory)
    with pytest.raises(ToolError) as caught:
        manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    assert caught.value.code == ERROR_APPROVAL_DENIED
    assert caught.value.details["reason"] == "invalid_approval_decision"
    assert factory.calls == []
    assert manager.session_count == 0


def test_a_gate_that_raises_denies_fail_closed(manager, factory):
    manager.spawner = sandboxed_spawner(
        FakeSandbox(), RecordingGate(RuntimeError("synthetic gate failure")),
        process_factory=factory)
    with pytest.raises(ToolError) as caught:
        manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    assert caught.value.code == ERROR_APPROVAL_DENIED
    assert caught.value.details["reason"] == "approval_gate_error"
    assert caught.value.details["error"] == "RuntimeError"
    assert factory.calls == []
    assert manager.session_count == 0


def test_an_approving_gate_object_can_be_used_directly(sandbox, factory, clock, workspace):
    class AllowAll:
        def __init__(self) -> None:
            self.seen: list[object] = []

        def __call__(self, request: object) -> bool:
            self.seen.append(request)
            return True

    gate = AllowAll()
    manager = build_sandboxed_manager(sandbox, gate, process_factory=factory, clock=clock,
                                      workspace_root=lambda _workspace_id: workspace)
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    assert len(gate.seen) == 1
    assert manager.read(session_id, 32, workspace_id=WORKSPACE_ID)["state"] == STATE_RUNNING


# -- wiring, validation, binding -----------------------------------------------

def test_build_sandboxed_manager_wires_the_sandboxed_spawner(sandbox, gate, factory, clock,
                                                             workspace):
    manager = build_sandboxed_manager(sandbox, gate, process_factory=factory, clock=clock,
                                      workspace_root=lambda _workspace_id: workspace,
                                      max_sessions=2)
    assert isinstance(manager.spawner, SandboxedTerminalSpawner)
    assert manager.max_sessions == 2
    session_ids = [manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh") for _ in range(3)]
    assert manager.session_count == 2
    assert factory.processes[0].stops == 1, "the evicted session is still torn down"
    assert [summary["session_id"] for summary in manager.list_sessions(WORKSPACE_ID)] == \
        session_ids[1:]


def test_build_sandboxed_manager_rejects_unknown_options(sandbox, gate):
    with pytest.raises(TypeError):
        build_sandboxed_manager(sandbox, gate, not_a_manager_option=True)


def test_bind_root_can_widen_the_bound_directory(sandbox, gate, factory, clock, workspace):
    nested = workspace / "package"
    nested.mkdir()
    manager = build_sandboxed_manager(sandbox, gate, process_factory=factory, clock=clock,
                                      bind_root=lambda _cwd: workspace,
                                      workspace_root=lambda _workspace_id: workspace)
    manager.create_session(WORKSPACE_ID, RUN_ID, cwd=nested, shell="sh")

    assert sandbox.bound == [workspace.resolve()]
    assert IN_SANDBOX_WORKDIR in factory.calls[0]["argv"]
    assert str(workspace.resolve()) in factory.calls[0]["argv"]
    assert factory.calls[0]["argv"][-1] == "sh"


@pytest.mark.parametrize("argv", [(), [], "sh", b"sh", ["sh\x00"], ["sh", 7], ["-c"], [""],
                                  None, 7, {"sh": True}, {"sh"}])
def test_the_spawner_rejects_malformed_command_lines(factory, gate, argv):
    spawner = sandboxed_spawner(FakeSandbox(), gate, process_factory=factory)
    with pytest.raises(ToolError) as caught:
        spawner(argv=argv, cwd=os.getcwd(), shell="sh",
                on_output=lambda _chunk: None, on_exit=lambda _code: None)
    assert caught.value.code == "VALIDATION_FAILED"
    assert factory.calls == []


def test_the_spawner_rejects_a_bind_path_that_is_not_a_directory(factory, gate, workspace):
    target = workspace / "notes.txt"
    target.write_text("x", encoding="utf-8")
    spawner = sandboxed_spawner(FakeSandbox(), gate, process_factory=factory)
    for cwd in (target, workspace / "missing", "", 7):
        with pytest.raises(ToolError) as caught:
            spawner(argv=["sh"], cwd=cwd, shell="sh",
                    on_output=lambda _chunk: None, on_exit=lambda _code: None)
        assert caught.value.code == "VALIDATION_FAILED"
    assert factory.calls == []


@pytest.mark.parametrize("overrides", [
    {"sandbox": None},
    {"sandbox": object()},
    {"approval_gate": 42},
    {"process_factory": "spawn"},
    {"apply_rlimits": 1},
    {"cpu_seconds": 0},
    {"cpu_seconds": -1},
    {"cpu_seconds": float("inf")},
    {"cpu_seconds": True},
    {"bind_root": "workspace"},
])
def test_constructor_rejects_bad_wiring(overrides):
    options = {"sandbox": FakeSandbox()}
    options.update(overrides)
    with pytest.raises(ValueError):
        SandboxedTerminalSpawner(**options)


def test_describe_reports_the_real_backend_not_a_claim(sandbox, gate):
    assert sandboxed_spawner(sandbox, gate).describe()["sandboxed"] is True
    unavailable = sandboxed_spawner(FakeSandbox(backend=BACKEND_UNAVAILABLE, sandboxed=False), gate)
    described = unavailable.describe()
    assert described["backend"] == BACKEND_UNAVAILABLE
    assert described["sandboxed"] is False
    assert described["approval_gate"] == "wired"
    assert sandboxed_spawner(sandbox).describe()["approval_gate"] == "deny_by_default"


def test_the_default_factory_seam_is_used_only_through_late_binding(monkeypatch, sandbox, gate,
                                                                  clock, workspace):
    """Omitting process_factory must resolve ``_default_process_factory`` at call time."""
    calls: list[dict[str, object]] = []

    def spy(*, argv, cwd, limits, on_output, on_exit):
        calls.append({"argv": list(argv), "cwd": cwd, "limits": limits})
        return FakeProcess(on_output=on_output, on_exit=on_exit)

    monkeypatch.setattr(terminal_sandbox, "_default_process_factory", spy)
    manager = build_sandboxed_manager(sandbox, gate, clock=clock,
                                      workspace_root=lambda _workspace_id: workspace)
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    assert len(calls) == 1 and calls[0]["argv"][0] == "/usr/bin/bwrap"
    assert calls[0]["limits"] is sandbox.applied
    assert manager.read(session_id, 32, workspace_id=WORKSPACE_ID)["state"] == STATE_RUNNING