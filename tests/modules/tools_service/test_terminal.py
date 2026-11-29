"""Persistent terminal manager (P10 IDE workbench panel) contract regressions.

Every case injects a *fake* spawner: no test in this module starts a real shell or touches
the host process table. The fake process records stdin and echoes it back through the
manager's output sink, which makes the round-trip, the workspace isolation, the FIFO bound
and the idle reaper deterministic (time comes from an injected clock, not sleeps).
"""
from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Callable, Optional, Sequence

import pytest

from services.tools.models import ToolError
from services.tools.terminal import (CLOSE_CLIENT, CLOSE_IDLE, DEFAULT_ALLOWED_SHELLS,
                                     STATE_CLOSED, STATE_EXITED, STATE_RUNNING,
                                     TerminalSessionManager, default_shell)
from tests.modules.tools_service.conftest import OTHER_WORKSPACE_ID, RUN_ID, WORKSPACE_ID


class FakeClock:
    """Deterministic monotonic clock so idle-timeout cases never sleep."""

    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeEchoProcess:
    """Synthetic terminal process: records stdin and echoes it to the output sink."""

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
            raise BrokenPipeError("synthetic terminal process is gone")
        self.received.extend(data)
        self._on_output(b"echo:" + data)

    def poll(self) -> Optional[int]:
        return None if self._running else self._exit_code

    def stop(self, *, timeout_seconds: float = 2.0) -> None:
        del timeout_seconds
        self.stops += 1
        if self._running:
            self._running = False
            self._exit_code = -15
            self._on_exit(self._exit_code)

    def emit(self, data: bytes) -> None:
        """Simulate unsolicited output (a command finishing later)."""
        self._on_output(data)

    def finish(self, exit_code: int = 0) -> None:
        """Simulate the shell exiting on its own."""
        self._running = False
        self._exit_code = exit_code
        self._on_exit(exit_code)


class FakeSpawner:
    """Records every spawn request and hands back a fake process; never runs anything."""

    def __init__(self):
        self.calls: list[dict[str, object]] = []
        self.processes: list[FakeEchoProcess] = []

    def __call__(self, *, argv: Sequence[str], cwd: str, shell: str,
                 on_output: Callable[[bytes], None],
                 on_exit: Callable[[Optional[int]], None]) -> FakeEchoProcess:
        self.calls.append({"argv": list(argv), "cwd": cwd, "shell": shell})
        process = FakeEchoProcess(on_output=on_output, on_exit=on_exit)
        self.processes.append(process)
        return process


def _manager(spawner: FakeSpawner, clock: FakeClock, root: Path, **overrides: object) -> TerminalSessionManager:
    options: dict[str, object] = {
        "spawner": spawner, "clock": clock, "workspace_root": lambda _workspace_id: root,
        "max_sessions": 3, "idle_timeout_seconds": 60.0,
        "read_buffer_bytes": 1024, "max_read_bytes": 1024, "max_write_bytes": 1024,
    }
    options.update(overrides)
    return TerminalSessionManager(**options)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def spawner() -> FakeSpawner:
    return FakeSpawner()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "terminal-ws"
    root.mkdir()
    return root


@pytest.fixture
def manager(spawner: FakeSpawner, clock: FakeClock, workspace: Path) -> TerminalSessionManager:
    return _manager(spawner, clock, workspace)


def _probe_not_found(manager: TerminalSessionManager, session_id: str,
                     workspace_id: str) -> list[tuple[str, str, list[str]]]:
    """Collect the structured error surface of every scoped session operation."""
    operations: list[Callable[[], object]] = [
        lambda: manager.read(session_id, 32, workspace_id=workspace_id),
        lambda: manager.write(session_id, b"probe", workspace_id=workspace_id),
        lambda: manager.close(session_id, workspace_id=workspace_id),
    ]
    surface: list[tuple[str, str, list[str]]] = []
    for operation in operations:
        with pytest.raises(ToolError) as caught:
            operation()
        error = caught.value
        surface.append((error.code, error.message, sorted(error.details)))
    return surface


# -- round trip ---------------------------------------------------------------

def test_create_write_read_close_round_trip(manager, spawner, workspace):
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    assert isinstance(session_id, str) and session_id.startswith("term_")
    assert spawner.calls == [{"argv": ["sh"], "cwd": str(workspace.resolve()), "shell": "sh"}]

    written = manager.write(session_id, "echo hi\n", workspace_id=WORKSPACE_ID)
    assert written == {"session_id": session_id, "state": STATE_RUNNING, "bytes_written": 8}
    assert bytes(spawner.processes[0].received) == b"echo hi\n"

    reading = manager.read(session_id, 1024, workspace_id=WORKSPACE_ID)
    assert reading["state"] == STATE_RUNNING
    assert reading["output"] == "echo:echo hi\n"
    assert reading["output_bytes"] == 13
    assert reading["truncated"] is False
    assert reading["exited"] is False
    assert reading["next_cursor"] == 13
    assert reading["workspace_id"] == WORKSPACE_ID and reading["run_id"] == RUN_ID
    assert reading["shell"] == "sh" and reading["cwd"] == "."
    assert reading["exit_code"] is None and reading["close_reason"] is None

    listed = manager.list_sessions(WORKSPACE_ID)
    assert [summary["session_id"] for summary in listed] == [session_id]

    closed = manager.close(session_id, workspace_id=WORKSPACE_ID)
    assert closed["state"] == STATE_CLOSED and closed["close_reason"] == CLOSE_CLIENT
    assert spawner.processes[0].stops == 1
    assert manager.close(session_id, workspace_id=WORKSPACE_ID)["state"] == STATE_CLOSED
    assert spawner.processes[0].stops == 1, "close must be idempotent"

    drained = manager.read(session_id, 1024, workspace_id=WORKSPACE_ID)
    assert drained["state"] == STATE_CLOSED and "echo:echo hi" in drained["output"]
    assert drained["exited"] is True
    with pytest.raises(ToolError) as caught:
        manager.write(session_id, "more\n", workspace_id=WORKSPACE_ID)
    assert caught.value.code == "SESSION_CLOSED"
    assert caught.value.details["state"] == STATE_CLOSED


def test_write_accepts_text_and_bytes(manager, spawner):
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    assert manager.write(session_id, "one\n", workspace_id=WORKSPACE_ID)["bytes_written"] == 4
    assert manager.write(session_id, "合成\n".encode("utf-8"), workspace_id=WORKSPACE_ID)["bytes_written"] == 7
    assert bytes(spawner.processes[0].received) == "one\n合成\n".encode("utf-8")


def test_cursor_reads_return_only_new_output(manager, spawner):
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    empty = manager.read(session_id, 1024, workspace_id=WORKSPACE_ID)
    assert empty["output"] == "" and empty["next_cursor"] == 0

    manager.write(session_id, "a\n", workspace_id=WORKSPACE_ID)
    first = manager.read(session_id, 1024, cursor=0, workspace_id=WORKSPACE_ID)
    assert first["output"] == "echo:a\n" and first["next_cursor"] == 7
    assert manager.read(session_id, 1024, cursor=first["next_cursor"],
                        workspace_id=WORKSPACE_ID)["output"] == ""

    spawner.processes[0].emit(b"0123456789")
    page = manager.read(session_id, 4, cursor=first["next_cursor"], workspace_id=WORKSPACE_ID)
    assert page["output"] == "0123" and page["next_cursor"] == first["next_cursor"] + 4
    assert page["truncated"] is True
    remainder = manager.read(session_id, 1024, cursor=page["next_cursor"],
                             workspace_id=WORKSPACE_ID)
    assert remainder["output"] == "456789" and remainder["truncated"] is False
    # A cursor beyond the stream end degrades to "nothing new", not a bogus offset.
    beyond = manager.read(session_id, 16, cursor=10_000, workspace_id=WORKSPACE_ID)
    assert beyond["output"] == "" and beyond["next_cursor"] == 17


# -- workspace isolation ------------------------------------------------------

def test_workspace_isolation_and_no_existence_leak(manager):
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    assert manager.list_sessions(OTHER_WORKSPACE_ID) == []

    foreign = _probe_not_found(manager, session_id, OTHER_WORKSPACE_ID)
    unknown = _probe_not_found(manager, f"term_{uuid.uuid4()}", WORKSPACE_ID)
    assert foreign == unknown
    assert {code for code, _, _ in foreign} == {"SESSION_NOT_FOUND"}
    assert all("workspace" not in message for _, message, _ in foreign)

    # The foreign close did not touch the real session, and the owner still has it.
    assert manager.read(session_id, 32, workspace_id=WORKSPACE_ID)["state"] == STATE_RUNNING
    assert manager.list_sessions(WORKSPACE_ID)[0]["session_id"] == session_id


def test_unknown_session_is_not_found(manager):
    unknown = f"term_{uuid.uuid4()}"
    for operation in (lambda: manager.read(unknown, 32, workspace_id=WORKSPACE_ID),
                      lambda: manager.write(unknown, "x", workspace_id=WORKSPACE_ID),
                      lambda: manager.close(unknown, workspace_id=WORKSPACE_ID),
                      lambda: manager.read("not-a-session", 32, workspace_id=WORKSPACE_ID)):
        with pytest.raises(ToolError) as caught:
            operation()
        assert caught.value.code == "SESSION_NOT_FOUND"
        assert caught.value.retryable is False
    with pytest.raises(ToolError) as caught:
        manager.read(123, 32, workspace_id=WORKSPACE_ID)
    assert caught.value.code == "VALIDATION_FAILED"


# -- bounds -------------------------------------------------------------------

def test_fifo_eviction_forgets_the_oldest_session(spawner, clock, workspace):
    manager = _manager(spawner, clock, workspace, max_sessions=2)
    session_ids = [manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh") for _ in range(3)]

    assert manager.session_count == 2
    assert spawner.processes[0].stops == 1, "the evicted session's process must be stopped"
    assert [summary["session_id"] for summary in manager.list_sessions(WORKSPACE_ID)] == session_ids[1:]
    with pytest.raises(ToolError) as caught:
        manager.read(session_ids[0], 32, workspace_id=WORKSPACE_ID)
    assert caught.value.code == "SESSION_NOT_FOUND"
    for live_id in session_ids[1:]:
        assert manager.read(live_id, 32, workspace_id=WORKSPACE_ID)["state"] == STATE_RUNNING


def test_the_bound_is_per_manager_not_per_workspace(spawner, clock, workspace):
    manager = _manager(spawner, clock, workspace, max_sessions=2)
    manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    second = manager.create_session(OTHER_WORKSPACE_ID, RUN_ID, shell="sh")
    third = manager.create_session(OTHER_WORKSPACE_ID, RUN_ID, shell="sh")
    assert manager.session_count == 2
    assert manager.list_sessions(WORKSPACE_ID) == []
    assert [summary["session_id"] for summary in manager.list_sessions(OTHER_WORKSPACE_ID)] == [
        second, third]


def test_idle_reap_closes_sessions_and_keeps_their_tail(manager, spawner, clock):
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    manager.write(session_id, "keep\n", workspace_id=WORKSPACE_ID)
    clock.advance(manager.idle_timeout_seconds + 1)

    assert manager.reap_idle() == [session_id]
    assert spawner.processes[0].stops == 1
    summary = manager.list_sessions(WORKSPACE_ID)[0]
    assert summary["state"] == STATE_CLOSED and summary["close_reason"] == CLOSE_IDLE
    assert summary["idle_seconds"] >= manager.idle_timeout_seconds

    reading = manager.read(session_id, 1024, workspace_id=WORKSPACE_ID)
    assert reading["state"] == STATE_CLOSED and "echo:keep" in reading["output"]
    with pytest.raises(ToolError) as caught:
        manager.write(session_id, "late\n", workspace_id=WORKSPACE_ID)
    assert caught.value.code == "SESSION_CLOSED"
    assert manager.reap_idle() == [], "an already closed tombstone is never reaped twice"


def test_recent_activity_keeps_a_session_alive(manager, clock):
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    clock.advance(manager.idle_timeout_seconds / 2)
    manager.read(session_id, 32, workspace_id=WORKSPACE_ID)
    clock.advance(manager.idle_timeout_seconds / 2)
    assert manager.reap_idle() == []
    assert manager.list_sessions(WORKSPACE_ID)[0]["state"] == STATE_RUNNING


def test_output_tail_is_bounded_and_reports_dropped_bytes(spawner, clock, workspace):
    manager = _manager(spawner, clock, workspace, read_buffer_bytes=16, max_read_bytes=16)
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    spawner.processes[0].emit(b"a" * 16)
    spawner.processes[0].emit(b"b" * 16)

    reading = manager.read(session_id, 16, workspace_id=WORKSPACE_ID)
    assert reading["output"] == "b" * 16
    assert reading["buffered_bytes"] == 16 and reading["dropped_bytes"] == 16
    assert reading["truncated"] is True

    spawner.processes[0].emit(b"c" * 4)
    window = manager.read(session_id, 4, workspace_id=WORKSPACE_ID)
    assert window["output"] == "cccc" and window["truncated"] is True

    # A cursor older than the retained window degrades to the oldest retained byte and
    # admits that it lost data instead of silently mis-framing the stream.
    stale = manager.read(session_id, 16, cursor=0, workspace_id=WORKSPACE_ID)
    assert stale["output"] == "b" * 12 + "c" * 4
    assert stale["truncated"] is True and stale["next_cursor"] == 36


def test_exited_process_reports_state_and_refuses_writes(manager, spawner):
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    spawner.processes[0].emit(b"bye\n")
    spawner.processes[0].finish(3)

    reading = manager.read(session_id, 1024, workspace_id=WORKSPACE_ID)
    assert reading["state"] == STATE_EXITED and reading["exit_code"] == 3
    assert reading["exited"] is True and "bye" in reading["output"]
    summary = manager.list_sessions(WORKSPACE_ID)[0]
    assert summary["state"] == STATE_EXITED and summary["exit_code"] == 3
    assert summary["exited"] is True
    with pytest.raises(ToolError) as caught:
        manager.write(session_id, "x", workspace_id=WORKSPACE_ID)
    assert caught.value.code == "SESSION_CLOSED"
    assert caught.value.details["state"] == STATE_EXITED

    closed = manager.close(session_id, workspace_id=WORKSPACE_ID)
    assert closed["state"] == STATE_CLOSED and closed["exit_code"] == 3


# -- validation ---------------------------------------------------------------

@pytest.mark.parametrize("workspace_id", ["", "ws_not-a-uuid", None, 7,
                                          "WS_019b0000-0000-7000-8000-000000000002"])
def test_create_rejects_invalid_workspace_ids(manager, workspace_id):
    with pytest.raises(ToolError) as caught:
        manager.create_session(workspace_id, RUN_ID, shell="sh")
    assert caught.value.code == "VALIDATION_FAILED"


@pytest.mark.parametrize("run_id", ["", "run_not-a-uuid", None, 7,
                                    "run_019b0000-0000-7000-8000-00000000000Z"])
def test_create_rejects_invalid_run_ids(manager, run_id):
    with pytest.raises(ToolError) as caught:
        manager.create_session(WORKSPACE_ID, run_id, shell="sh")
    assert caught.value.code == "VALIDATION_FAILED"


@pytest.mark.parametrize("shell", ["", "rm", "bash -c rm", "sh\x00", "bin/sh", "--help", 7])
def test_create_rejects_unsafe_shell_names(manager, shell):
    with pytest.raises(ToolError) as caught:
        manager.create_session(WORKSPACE_ID, RUN_ID, shell=shell)
    assert caught.value.code == "VALIDATION_FAILED"
    assert "shell" in caught.value.message


def test_shell_name_is_case_insensitive_and_normalized(manager):
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="SH")
    assert manager.read(session_id, 32, workspace_id=WORKSPACE_ID)["shell"] == "sh"


def test_create_requires_cwd_when_no_workspace_root_is_configured(spawner, clock, tmp_path):
    manager = TerminalSessionManager(spawner=spawner, clock=clock)
    with pytest.raises(ToolError) as caught:
        manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    assert caught.value.code == "VALIDATION_FAILED"
    assert "cwd is required" in caught.value.message

    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, cwd=tmp_path, shell="sh")
    assert manager.read(session_id, 32, workspace_id=WORKSPACE_ID)["cwd"] == str(tmp_path.resolve())


def test_cwd_cannot_escape_the_workspace_root(manager, workspace):
    missing = workspace / "missing"
    for cwd in (workspace.parent, workspace / "..", missing):
        with pytest.raises(ToolError) as caught:
            manager.create_session(WORKSPACE_ID, RUN_ID, cwd=cwd, shell="sh")
        assert caught.value.code == "VALIDATION_FAILED"

    sub = workspace / "sub"
    sub.mkdir()
    nested = sub / "deeper"
    nested.mkdir()
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, cwd="sub/deeper", shell="sh")
    assert manager.read(session_id, 32, workspace_id=WORKSPACE_ID)["cwd"] == "sub/deeper"


def test_create_rejects_a_file_cwd(manager, workspace):
    target = workspace / "file.txt"
    target.write_text("x", encoding="utf-8")
    with pytest.raises(ToolError) as caught:
        manager.create_session(WORKSPACE_ID, RUN_ID, cwd=target, shell="sh")
    assert caught.value.code == "VALIDATION_FAILED"
    assert "existing directory" in caught.value.message


@pytest.mark.parametrize("max_bytes", [0, -1, 2048, True, "64", 1.5])
def test_read_rejects_out_of_bounds_windows(manager, max_bytes):
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    with pytest.raises(ToolError) as caught:
        manager.read(session_id, max_bytes, workspace_id=WORKSPACE_ID)
    assert caught.value.code == "VALIDATION_FAILED"


@pytest.mark.parametrize("cursor", [-1, True, "3", 1.5])
def test_read_rejects_invalid_cursors(manager, cursor):
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    with pytest.raises(ToolError) as caught:
        manager.read(session_id, 16, cursor=cursor, workspace_id=WORKSPACE_ID)
    assert caught.value.code == "VALIDATION_FAILED"


@pytest.mark.parametrize("data", ["", b"", b"nul\x00byte", "nul\x00byte", 7, None,
                                  b"x" * 1025])
def test_write_rejects_invalid_input(manager, data):
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    with pytest.raises(ToolError) as caught:
        manager.write(session_id, data, workspace_id=WORKSPACE_ID)
    assert caught.value.code == "VALIDATION_FAILED"


@pytest.mark.parametrize("workspace_id", ["", "not-a-workspace", None])
def test_list_sessions_rejects_invalid_workspace_ids(manager, workspace_id):
    with pytest.raises(ToolError) as caught:
        manager.list_sessions(workspace_id)
    assert caught.value.code == "VALIDATION_FAILED"


@pytest.mark.parametrize("overrides", [
    {"max_sessions": 0}, {"max_sessions": True}, {"idle_timeout_seconds": 0},
    {"idle_timeout_seconds": float("inf")}, {"read_buffer_bytes": -1},
    {"max_read_bytes": 0}, {"max_write_bytes": 0}, {"process_stop_timeout_seconds": 0},
    {"allowed_shells": "sh"}, {"allowed_shells": [""]}, {"workspace_root": 42},
    {"clock": "now"},
])
def test_constructor_rejects_invalid_bounds(overrides):
    with pytest.raises(ValueError):
        TerminalSessionManager(**overrides)


def test_spawner_failure_fails_closed_and_registers_nothing(clock, workspace):
    def broken_spawner(**_kwargs: object):
        raise OSError("synthetic spawn failure")

    manager = TerminalSessionManager(spawner=broken_spawner, clock=clock,
                                     workspace_root=lambda _workspace_id: workspace)
    with pytest.raises(ToolError) as caught:
        manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    assert caught.value.code == "SESSION_START_FAILED"
    assert manager.session_count == 0
    assert manager.list_sessions(WORKSPACE_ID) == []


# -- lifecycle helpers --------------------------------------------------------

def test_shutdown_stops_every_session_and_forgets_ids(manager, spawner):
    session_ids = [manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh") for _ in range(2)]
    assert manager.session_count == 2
    assert manager.shutdown() == session_ids
    assert manager.session_count == 0
    assert [process.stops for process in spawner.processes] == [1, 1]
    with pytest.raises(ToolError) as caught:
        manager.read(session_ids[0], 32, workspace_id=WORKSPACE_ID)
    assert caught.value.code == "SESSION_NOT_FOUND"
    assert manager.shutdown() == []


def test_concurrent_write_and_read_are_serialized(manager, spawner):
    session_id = manager.create_session(WORKSPACE_ID, RUN_ID, shell="sh")
    failures: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            for _ in range(5):
                manager.write(session_id, f"{index}\n", workspace_id=WORKSPACE_ID)
                manager.read(session_id, 1024, workspace_id=WORKSPACE_ID)
        except BaseException as exc:  # pragma: no cover - only on a locking regression
            failures.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert failures == []
    assert all(not thread.is_alive() for thread in threads)
    assert len(spawner.processes[0].received) == 6 * 5 * 2
    reading = manager.read(session_id, 1024, workspace_id=WORKSPACE_ID)
    assert reading["output"].count("echo:") == 30
    assert reading["state"] == STATE_RUNNING


def test_default_shell_is_always_in_the_default_allowlist():
    assert default_shell() in DEFAULT_ALLOWED_SHELLS
    assert {"bash", "sh", "cmd.exe", "pwsh"} <= DEFAULT_ALLOWED_SHELLS