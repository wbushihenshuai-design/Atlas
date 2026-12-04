"""Stage Atlas core + standalone portable CPython 3.12 into `desktop/src-tauri/staged/`.

Used by `.github/workflows/desktop-release.yml` and local release packagers so the built
`.exe` (Windows 11), `.dmg` (macOS), and `.deb` / `.AppImage` (Linux) installers run
out-of-the-box on clean user machines WITHOUT requiring Python to be pre-installed.
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
STAGED = REPO_ROOT / "desktop" / "src-tauri" / "staged"
CORE_DST = STAGED / "atlas-core"
PY_DST = STAGED / "python"

PBS_TAG = "20250212"
PBS_VER = "3.12.9"

PBS_URLS = {
    ("windows", "amd64"): f"https://github.com/astral-sh/python-build-standalone/releases/download/{PBS_TAG}/cpython-{PBS_VER}+{PBS_TAG}-x86_64-pc-windows-msvc-install_only_stripped.tar.gz",
    ("darwin", "arm64"): f"https://github.com/astral-sh/python-build-standalone/releases/download/{PBS_TAG}/cpython-{PBS_VER}+{PBS_TAG}-aarch64-apple-darwin-install_only_stripped.tar.gz",
    ("darwin", "x86_64"): f"https://github.com/astral-sh/python-build-standalone/releases/download/{PBS_TAG}/cpython-{PBS_VER}+{PBS_TAG}-x86_64-apple-darwin-install_only_stripped.tar.gz",
    ("linux", "x86_64"): f"https://github.com/astral-sh/python-build-standalone/releases/download/{PBS_TAG}/cpython-{PBS_VER}+{PBS_TAG}-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz",
}

INCLUDE_ITEMS = (
    "start.py",
    "pyproject.toml",
    "install.ps1",
    "install.sh",
    "contracts",
    "deploy",
    "hud",
    "migrations",
    "requirements",
    "scripts",
    "services",
)

IGNORE_PATTERNS = shutil.ignore_patterns(
    "__pycache__", "*.pyc", "*.pyo", ".pytest_cache", "node_modules", ".git", "setup.json", ".gateway_token"
)


def stage_core() -> None:
    if CORE_DST.exists():
        shutil.rmtree(CORE_DST)
    CORE_DST.mkdir(parents=True, exist_ok=True)
    for rel in INCLUDE_ITEMS:
        src = REPO_ROOT / rel
        if not src.exists():
            continue
        dst = CORE_DST / rel
        if src.is_dir():
            shutil.copytree(src, dst, ignore=IGNORE_PATTERNS)
        else:
            shutil.copy2(src, dst)
    (CORE_DST / "data").mkdir(exist_ok=True)
    (CORE_DST / "workspace").mkdir(exist_ok=True)
    print(f"[stage] Staged clean Atlas core -> {CORE_DST}")


def stage_portable_python() -> None:
    sys_name = platform.system().lower()
    mach = platform.machine().lower()
    if mach in ("x86_64", "amd64"):
        arch = "amd64" if sys_name == "windows" else "x86_64"
    elif mach in ("arm64", "aarch64"):
        arch = "arm64"
    else:
        raise RuntimeError(f"Unsupported architecture: {sys_name}/{mach}")

    url = PBS_URLS[(sys_name, arch)]
    archive = STAGED / "pbs.tar.gz"
    STAGED.mkdir(parents=True, exist_ok=True)
    if PY_DST.exists():
        shutil.rmtree(PY_DST)

    print(f"[stage] Downloading standalone Python {PBS_VER} ({sys_name}/{arch})...")
    urllib.request.urlretrieve(url, archive)
    with tarfile.open(archive, "r:gz") as tf:
        tf.extractall(STAGED)
    archive.unlink(missing_ok=True)
    assert PY_DST.is_dir(), f"Expected extracted python dir at {PY_DST}"

    py_bin = PY_DST / ("python.exe" if sys_name == "windows" else "bin/python3")
    deps = [
        "fastapi>=0.115",
        "uvicorn[standard]>=0.30",
        "httpx>=0.27",
        "cryptography>=42.0",
        "pillow>=10.0",
        "edge-tts>=6.1.12",
        "numpy>=1.26",
        "onnxruntime>=1.18",
    ]
    if sys_name == "windows":
        deps.append("uiautomation>=2.0.20")
    subprocess.run([str(py_bin), "-m", "pip", "install", "--no-warn-script-location", *deps], check=True)
    print(f"[stage] Portable Python runtime ready -> {py_bin}")


if __name__ == "__main__":
    stage_core()
    if "--core-only" not in sys.argv:
        stage_portable_python()
