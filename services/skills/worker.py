"""Isolated skill worker invocation contract (spec §5.6 R3/R4).

Contract: ``<skill>/.venv`` python runs ``<skill>/_worker.py`` with one JSON
argument on argv; the worker prints exactly one JSON object on stdout. The
environment is scrubbed to a safe allowlist — modules never receive database
or API credentials (G0 #13: least privilege, no DB credentials in modules).
POSIX children run in their own process group and the whole group is killed
on timeout; Windows terminates the direct child (deeper trees belong to the
tools owner's Job Object/sandbox). This primitive never decides enablement:
the owner must have completed first-use confirmation and approval first.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
from typing import Any

from services.skills.errors import SkillError, SkillSecurityError
from services.skills.security import safe_skill_path

_MAX_WORKER_OUTPUT_BYTES = 1024 * 1024
_SAFE_ENV = ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP")


def worker_python(skill_dir: str | Path) -> Path:
    """The skill-local isolated interpreter; global Python is never used."""
    base = Path(skill_dir).resolve()
    relative = ".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python"
    python = base / Path(*relative.split("/"))
    if not python.is_file():
        raise SkillSecurityError("skill requires an isolated .venv interpreter; global Python is not used")
    return python


def run_skill_worker(skill_dir: str | Path, payload: dict[str, Any], *, timeout_s: float = 20.0,
                     worker_name: str = "_worker.py") -> dict[str, Any]:
    """Run one JSON-in/JSON-out worker call synchronously (spec R28 surface).

    stderr is captured but never echoed into error messages (it may contain
    secrets); a timeout kills the process group and reports the result as
    unconfirmed, matching effect.outcome=unknown semantics.
    """
    if not isinstance(payload, dict):
        raise SkillError("VALIDATION_FAILED", "worker payload must be a JSON object")
    if not 0 < timeout_s <= 600:
        raise SkillError("VALIDATION_FAILED", "worker timeout must be within (0, 600] seconds")
    base = Path(skill_dir).resolve()
    worker = safe_skill_path(base, worker_name)
    if not worker.is_file():
        raise SkillSecurityError("skill worker entry is missing")
    python = worker_python(base)
    argument = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    env = {name: os.environ[name] for name in _SAFE_ENV if name in os.environ}
    env["PYTHONIOENCODING"] = "utf-8"
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        process = subprocess.Popen(
            [str(python), str(worker), argument], cwd=str(base), env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            shell=False, **kwargs,
        )
    except OSError as exc:
        raise SkillError("UPSTREAM_UNAVAILABLE", "skill worker could not start") from exc
    try:
        stdout, _stderr = process.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        if os.name != "nt":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                process.kill()
        else:
            process.kill()
        process.communicate()
        raise SkillError("UPSTREAM_TIMEOUT", "skill worker exceeded its deadline; result unconfirmed")
    if len(stdout) > _MAX_WORKER_OUTPUT_BYTES:
        raise SkillError("VALIDATION_FAILED", "skill worker output exceeds the size limit")
    if process.returncode != 0:
        raise SkillError("INTERNAL", "skill worker exited unsuccessfully")
    try:
        result = json.loads(stdout.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise SkillError("VALIDATION_FAILED", "skill worker stdout must be one JSON object") from exc
    if not isinstance(result, dict):
        raise SkillError("VALIDATION_FAILED", "skill worker result must be a JSON object")
    return result
