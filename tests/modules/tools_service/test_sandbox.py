"""Process sandbox: denylist supplement, timeouts, cancellation and process-tree reclamation.

Every execution test uses a synthetic temporary workspace and harmless commands.
Linux-only isolation assertions (bubblewrap/setsid/rlimits) skip on other hosts and
run on VM202 where bubblewrap is installed.
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest

from services.tools.models import ToolError
from services.tools.sandbox import BUBBLEWRAP, NOT_SANDBOXED, ProcessSandbox, dangerous_command_reason

IS_POSIX = os.name == "posix"
IS_LINUX = sys.platform.startswith("linux")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "sandbox-ws"
    root.mkdir()
    return root


def backend_available(sandbox: ProcessSandbox) -> bool:
    return sandbox.status()["backend"] != "UNAVAILABLE"


@pytest.mark.parametrize("command", [
    "rm -rf /",
    "sudo rm -rf /etc",
    "rm -fr ~",
    "rm -r -f /tmp/victim",
    "mkfs.ext4 /dev/sda1",
    "dd if=/dev/zero of=/dev/sda",
    "shutdown -h now",
    "reboot",
    "poweroff",
    ":(){ :|:& };:",
    "chmod -R 777 /var",
    "sudo su -",
    'r"m" -rf /',
])
def test_denylist_recognizes_destructive_commands(command):
    assert dangerous_command_reason(command) is not None


@pytest.mark.parametrize("command", [
    "ls -la",
    "echo hello",
    "rm notes.txt",
    "rm -rf ./build",
    "python3 script.py",
    "grep -r pattern .",
    "cat /etc/hostname",
])
def test_denylist_allows_ordinary_commands(command):
    assert dangerous_command_reason(command) is None


def test_denylist_rejects_empty_and_nul():
    assert dangerous_command_reason("") is not None
    assert dangerous_command_reason("echo\x00hi") is not None


def test_denylist_is_supplement_not_boundary(workspace):
    sandbox = ProcessSandbox()
    with pytest.raises(ToolError) as caught:
        sandbox.run_shell("rm -rf /", workspace=workspace)
    assert caught.value.code == "DANGEROUS_COMMAND"
    assert caught.value.details["blacklist_is_security_boundary"] is False


def test_run_python_rejects_empty_and_nul(workspace):
    sandbox = ProcessSandbox()
    for code in ("", "print('x')\x00"):
        with pytest.raises(ToolError) as caught:
            sandbox.run_python(code, workspace=workspace)
        assert caught.value.code == "VALIDATION_FAILED"


def test_windows_fallback_is_explicitly_not_sandboxed():
    sandbox = ProcessSandbox()
    status = sandbox.status()
    if os.name == "nt":
        assert status["backend"] == NOT_SANDBOXED
        assert status["sandboxed"] is False
        assert "not a security boundary" in status["warning"]
    elif IS_LINUX and status["bwrap_available"]:
        assert status["backend"] == BUBBLEWRAP
        assert status["sandboxed"] is True
    else:
        assert status["backend"] == "UNAVAILABLE"
        assert status["sandboxed"] is False


def test_no_fallback_means_fail_closed(workspace):
    sandbox = ProcessSandbox(allow_windows_fallback=False)
    if os.name == "nt" or not IS_LINUX:
        assert sandbox.status()["backend"] == "UNAVAILABLE"
        with pytest.raises(ToolError) as caught:
            sandbox.run_python("print(1)", workspace=workspace)
        assert caught.value.code == "SANDBOX_UNAVAILABLE"
    elif not shutil_which_bwrap():
        with pytest.raises(ToolError) as caught:
            sandbox.run_python("print(1)", workspace=workspace)
        assert caught.value.code == "SANDBOX_UNAVAILABLE"


def shutil_which_bwrap() -> bool:
    import shutil
    return bool(shutil.which("bwrap"))


def test_harmless_python_execution(workspace):
    sandbox = ProcessSandbox()
    if not backend_available(sandbox):
        pytest.skip("no process execution backend on this host")
    result = sandbox.run_python("print('合成输出')", workspace=workspace, timeout_ms=15000)
    assert result.exit_code == 0
    assert "合成输出" in result.stdout
    assert result.timed_out is False and result.cancelled is False
    assert result.duration_ms >= 0
    assert result.sandboxed == (result.sandbox == BUBBLEWRAP)
    if result.sandbox == NOT_SANDBOXED:
        assert result.resource_limits == "not_applied"


def test_harmless_shell_execution(workspace):
    sandbox = ProcessSandbox()
    if not backend_available(sandbox):
        pytest.skip("no process execution backend on this host")
    result = sandbox.run_shell("echo shell-ok", workspace=workspace, timeout_ms=15000)
    assert result.exit_code == 0
    assert "shell-ok" in result.stdout


def test_timeout_kills_process(workspace):
    sandbox = ProcessSandbox()
    if not backend_available(sandbox):
        pytest.skip("no process execution backend on this host")
    started = time.monotonic()
    result = sandbox.run_python("import time; time.sleep(30)", workspace=workspace, timeout_ms=600)
    elapsed = time.monotonic() - started
    assert result.timed_out is True
    assert result.exit_code != 0
    assert elapsed < 6.0


def test_cancel_before_start_does_not_spawn(workspace):
    sandbox = ProcessSandbox()
    event = threading.Event()
    event.set()
    result = sandbox.run_python("print('should not run')", workspace=workspace, cancel_event=event)
    assert result.cancelled is True
    assert result.exit_code is None
    assert result.resource_limits == "not_started"
    assert result.stdout == ""


def test_cancel_midrun_kills_process(workspace):
    sandbox = ProcessSandbox()
    if not backend_available(sandbox):
        pytest.skip("no process execution backend on this host")
    event = threading.Event()
    threading.Timer(0.3, event.set).start()
    started = time.monotonic()
    result = sandbox.run_python("import time; time.sleep(30)", workspace=workspace,
                                timeout_ms=15000, cancel_event=event)
    assert result.cancelled is True
    assert time.monotonic() - started < 6.0


CHILD_HEARTBEAT = (
    "import time\n"
    "for _ in range(600):\n"
    "    with open('heartbeat.log', 'a', encoding='utf-8') as handle:\n"
    "        handle.write('beat\\n')\n"
    "    time.sleep(0.05)\n"
)


def _parent_spawns_child() -> str:
    # The heartbeat path must be RELATIVE: inside bubblewrap the workspace is
    # bind-mounted at /workspace (cwd) and /tmp is a fresh tmpfs, so a host
    # absolute path like /tmp/pytest-.../heartbeat.log is unreachable there.
    # The child inherits cwd, so 'heartbeat.log' lands in the workspace on both
    # the sandboxed Linux backend and the Windows development fallback.
    import json
    return (
        "import subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', {json.dumps(CHILD_HEARTBEAT)}])\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(30)\n"
    )


def test_timeout_reclaims_the_whole_process_tree(workspace):
    sandbox = ProcessSandbox()
    if not backend_available(sandbox):
        pytest.skip("no process execution backend on this host")
    heartbeat = workspace / "heartbeat.log"
    result = sandbox.run_python(_parent_spawns_child(), workspace=workspace, timeout_ms=3000)
    assert result.timed_out is True
    time.sleep(0.2)
    first = heartbeat.read_text(encoding="utf-8").count("beat") if heartbeat.exists() else 0
    time.sleep(0.6)
    second = heartbeat.read_text(encoding="utf-8").count("beat") if heartbeat.exists() else 0
    assert first > 0, "child never started; test cannot prove tree reclamation"
    assert second == first, "grandchild process survived the timeout kill"


def test_output_overflow_is_truncated_and_process_stopped(workspace):
    sandbox = ProcessSandbox(max_output_bytes=8 * 1024)
    if not backend_available(sandbox):
        pytest.skip("no process execution backend on this host")
    result = sandbox.run_python("while True:\n    print('x' * 4096)", workspace=workspace, timeout_ms=8000)
    assert result.output_truncated is True
    assert result.returned_output_bytes <= 8 * 1024
    assert result.original_output_bytes > 8 * 1024
    assert result.exit_code != 0
    assert result.duration_ms < 7000


@pytest.mark.skipif(not IS_POSIX, reason="POSIX session semantics")
def test_posix_sandbox_session_isolation(workspace):
    # Design note (VM202-verified): bubblewrap's default architecture keeps a
    # reaper init as pid 1 inside the pid namespace and runs the command as
    # pid 2; with --new-session the *init* is the session leader (sid=pgid=1),
    # so the command itself is NOT the session leader. Asserting leadership
    # would test an implementation detail, not the security property. The
    # property that matters: the sandbox tree lives in a different session AND
    # process group than the executor, so host killpg cannot reach it and it
    # cannot signal the host group. Tree reclamation is proven end-to-end by
    # test_timeout_reclaims_the_whole_process_tree (killpg(bwrap) ->
    # --die-with-parent -> pid-namespace collapse).
    sandbox = ProcessSandbox()
    if not backend_available(sandbox):
        pytest.skip("no process execution backend on this host")
    host_sid, host_pgid = os.getsid(0), os.getpgid(0)
    code = f"import os; print(os.getsid(0) != {host_sid}, os.getpgid(0) != {host_pgid})"
    result = sandbox.run_python(code, workspace=workspace, timeout_ms=15000)
    assert result.exit_code == 0
    assert result.stdout.strip() == "True True"


@pytest.mark.skipif(not (IS_LINUX and shutil_which_bwrap()), reason="bubblewrap not installed")
def test_bwrap_isolation_and_resource_limits(workspace):
    sandbox = ProcessSandbox()
    assert sandbox.status()["sandboxed"] is True
    inside = sandbox.run_python("import os; print(os.path.isdir('/workspace')); print(os.listdir('/'))",
                                workspace=workspace, timeout_ms=15000)
    assert inside.exit_code == 0
    assert "True" in inside.stdout
    assert "workspace" in inside.stdout
    memory = sandbox.run_python("payload = bytearray(300 * 1024 * 1024)", workspace=workspace, timeout_ms=15000)
    assert memory.exit_code != 0
    assert "MemoryError" in memory.stderr
    assert memory.resource_limits == "rlimit"


@pytest.mark.skipif(not (IS_LINUX and shutil_which_bwrap()), reason="bubblewrap not installed")
def test_bwrap_workspace_is_writable_but_host_is_not(workspace):
    sandbox = ProcessSandbox()
    probe = sandbox.run_python(
        "open('/workspace/probe.txt', 'w').write('ok')\n"
        "try:\n"
        "    open('/etc/atlas-probe', 'w').write('no')\n"
        "    print('HOST-WRITABLE')\n"
        "except OSError:\n"
        "    print('HOST-READONLY')\n",
        workspace=workspace, timeout_ms=15000)
    assert probe.exit_code == 0
    assert "HOST-READONLY" in probe.stdout
    assert (workspace / "probe.txt").read_text(encoding="utf-8") == "ok"
