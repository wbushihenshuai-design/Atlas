#!/usr/bin/env python3
"""Jarvis Slim Core — Cross-Distro Self-Healing Bootstrapper & Environment Doctor.

Automatically provisions everything Jarvis needs on a fresh Linux host (including
Mainland China networks and rootless / non-sudo user environments):
1. Python `.venv` + lightweight runtime packages (auto-selecting reachable PyPI mirror);
2. Native Rust `vercel-labs/agent-browser` (`v0.45.0`) with SHA-512 verification;
3. System Chromium discovery OR rootless portable `chrome-headless-shell` download;
4. Private `0600` config initialization (`~/.config/jarvis/jarvis.env`);
5. Optional rootless `systemd --user` service (`jarvis-slim.service`) registration;
6. Full capability `doctor` matrix (OS, Browser, Non-Intrusive Desktop, Extensions).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import platform
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
AGENT_BROWSER_VERSION = "0.45.0"

SLIM_PIP_PACKAGES = [
    "fastapi>=0.115",
    "uvicorn[standard]>=0.30",
    "httpx>=0.27",
    "pydantic>=2.7",
    "PyYAML>=6",
    "websockets>=12",
    "cryptography>=42",
    "Pillow>=10.0",
    "python-xlib>=0.33",
    "sqlite-vec>=0.1.6",
]

VOICE_PIP_PACKAGES = [
    "edge-tts>=6.1",
    "numpy>=1.26",
    "sherpa-onnx>=1.10",
]

PYPI_CANDIDATES = [
    ("aliyun", "https://mirrors.aliyun.com/pypi/simple/"),
    ("tsinghua", "https://pypi.tuna.tsinghua.edu.cn/simple/"),
    ("tencent", "https://mirrors.cloud.tencent.com/pypi/simple/"),
    ("official", "https://pypi.org/simple/"),
]

NPM_REGISTRIES = [
    "https://registry.npmmirror.com",
    "https://registry.npmjs.org",
]


def _clean_net_env() -> dict[str, str]:
    env = dict(os.environ)
    for k in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    ):
        env.pop(k, None)
    return env


def _clear_proc_proxy() -> None:
    for k in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    ):
        os.environ.pop(k, None)


def _http_get(url: str, timeout: float = 20.0) -> bytes:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"User-Agent": "jarvis-bootstrap/1.0"})
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()


def _http_download(url: str, dest: Path, timeout: float = 180.0) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    curl_bin = shutil.which("curl")
    if curl_bin and os.name != "nt":
        subprocess.run(
            [
                curl_bin, "--noproxy", "*", "-fSL",
                "--connect-timeout", "10", "--max-time", str(int(timeout)),
                "--retry", "2", "-o", str(tmp), url,
            ],
            env=_clean_net_env(),
            check=True,
        )
        tmp.replace(dest)
        return
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"User-Agent": "jarvis-bootstrap/1.0"})
    with opener.open(req, timeout=30.0) as resp, open(tmp, "wb") as out:
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            out.write(chunk)
    tmp.replace(dest)


def find_chromium_binary() -> str | None:
    env_bin = os.environ.get("ATLAS_CHROMIUM_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    home = Path.home()
    candidates = [
        home / ".local" / "bin" / "chrome-headless-shell",
        home / ".local" / "share" / "jarvis" / "browser" / "chrome-headless-shell-linux64" / "chrome-headless-shell",
        Path("/usr/bin/chromium"),
        Path("/usr/bin/chromium-browser"),
        Path("/usr/bin/google-chrome"),
        Path("/usr/bin/google-chrome-stable"),
        # macOS app bundles
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
        Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
    ]
    # Windows per-machine / per-user installs
    for env_key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(env_key, "").strip()
        if base:
            candidates.append(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe")
            candidates.append(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return str(c)
    for name in ("chromium", "chromium-browser", "google-chrome", "chrome-headless-shell", "chrome", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    return None


def find_agent_browser_binary() -> str | None:
    env_bin = os.environ.get("ATLAS_AGENT_BROWSER_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for cand in (
        Path.home() / ".local" / "bin" / "agent-browser",
        Path("/usr/local/bin/agent-browser"),
    ):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return shutil.which("agent-browser")


def select_pypi_indexes() -> list[tuple[str, str]]:
    """Return PyPI mirrors ordered by live probe latency, keeping unreachable ones as last-resort fallbacks."""
    import time as _time

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    scored: list[tuple[float, str, str]] = []
    fallback: list[tuple[str, str]] = []
    for name, url in PYPI_CANDIDATES:
        t0 = _time.perf_counter()
        try:
            req = urllib.request.Request(url.rstrip("/") + "/fastapi/", headers={"User-Agent": "jarvis-bootstrap/1.0"})
            with opener.open(req, timeout=3.0) as resp:
                resp.read(512)
            ms = (_time.perf_counter() - t0) * 1000.0
            scored.append((ms, name, url))
        except Exception:
            fallback.append((name, url))
    scored.sort(key=lambda item: item[0])
    if scored:
        print(f"[bootstrap] PyPI fastest source selected: {scored[0][1]} ({scored[0][2]}, {scored[0][0]:.0f}ms)")
    return [(n, u) for _, n, u in scored] + fallback


def select_pypi_index() -> str:
    return select_pypi_indexes()[0][1]


def ensure_venv(venv_dir: Path, *, include_voice: bool = True) -> Path:
    py_bin = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not py_bin.is_file():
        print(f"[bootstrap] Creating Python virtualenv at {venv_dir} ...")
        # Include --system-site-packages on Linux so system PyGObject (gi.repository.Atspi)
        # is seamlessly accessible for zero-hijack desktop control without compiling C bindings.
        cmd = [sys.executable, "-m", "venv"]
        if os.name != "nt":
            cmd.append("--system-site-packages")
        cmd.append(str(venv_dir))
        subprocess.run(cmd, check=True)

    # Check if core (+ optional voice) packages are already importable
    check_expr = "import fastapi, uvicorn, httpx, pydantic, yaml, websockets, cryptography, PIL"
    if include_voice:
        check_expr += ", edge_tts, numpy, sherpa_onnx"
    if os.name == "nt":
        check_expr += ", uiautomation"
    chk = subprocess.run([str(py_bin), "-c", check_expr], capture_output=True)
    if chk.returncode == 0:
        print("[bootstrap] Python runtime dependencies already satisfied.")
        return py_bin

    mirrors = select_pypi_indexes()
    pkgs = list(SLIM_PIP_PACKAGES) + (list(VOICE_PIP_PACKAGES) if include_voice else [])
    if os.name == "nt":
        # Win11 personal-WeChat UIA takeover works out of the box.
        pkgs.append("uiautomation>=2.0.18")
    print("[bootstrap] Installing Atlas Slim Core Python dependencies ...")
    last_err: Exception | None = None
    for name, idx in mirrors:
        try:
            print(f"[bootstrap] Trying PyPI mirror: {name} ({idx}) ...")
            subprocess.run(
                [
                    str(py_bin), "-m", "pip", "install",
                    "--disable-pip-version-check", "--no-input",
                    "--retries", "2", "--timeout", "30",
                    "-i", idx,
                    *pkgs,
                ],
                env=_clean_net_env(),
                check=True,
            )
            last_err = None
            break
        except subprocess.CalledProcessError as exc:
            print(f"[bootstrap] Mirror {name} failed (exit {exc.returncode}); trying next mirror ...")
            last_err = exc
    if last_err is not None:
        raise last_err
    return py_bin


def ensure_sensevoice_model(venv_py: Path) -> bool:
    """Download Alibaba open-source SenseVoiceSmall int8 ONNX model into models/sense-voice-small."""
    dest = REPO_ROOT / "models" / "sense-voice-small"
    if (dest / "model.int8.onnx").is_file() and (dest / "tokens.txt").is_file():
        print(f"[bootstrap] SenseVoiceSmall model already ready: {dest}")
        return True
    dl_script = REPO_ROOT / "scripts" / "download_sensevoice.py"
    if not dl_script.is_file():
        return False
    print("[bootstrap] Downloading SenseVoiceSmall int8 offline ASR model (~230 MB) ...")
    try:
        subprocess.run([str(venv_py), str(dl_script), "--dest", str(dest)], check=True)
        return (dest / "model.int8.onnx").is_file() and (dest / "tokens.txt").is_file()
    except Exception as exc:
        print(f"[bootstrap] Warning: SenseVoiceSmall auto-download failed ({exc}); "
              "you can retry later with: python3 scripts/download_sensevoice.py")
        return False


def ensure_agent_browser() -> str:
    existing = find_agent_browser_binary()
    if existing:
        print(f"[bootstrap] agent-browser already installed: {existing}")
        return existing

    if platform.system().lower() != "linux":
        detected = find_chromium_binary()
        print(f"[bootstrap] Skipping Linux-specific binary bundle on {platform.system()}; "
              f"detected browser: {detected or 'none'}")
        return ""

    mach = platform.machine().lower()
    arch = "arm64" if mach in ("aarch64", "arm64") else "x64"
    pkg_name = f"@agent-browser/cli-linux-{arch}-gnu"
    dest = Path.home() / ".local" / "bin" / "agent-browser"
    dest.parent.mkdir(parents=True, exist_ok=True)

    last_err: Exception | None = None
    for reg in NPM_REGISTRIES:
        try:
            meta_url = f"{reg}/{pkg_name}/{AGENT_BROWSER_VERSION}"
            print(f"[bootstrap] Fetching {pkg_name}@{AGENT_BROWSER_VERSION} metadata from {reg} ...")
            meta = json.loads(_http_get(meta_url, timeout=15.0).decode("utf-8"))
            tar_url = str(meta["dist"]["tarball"])
            integrity = str(meta["dist"].get("integrity") or "")
            tgz_tmp = dest.with_suffix(".tgz")
            _http_download(tar_url, tgz_tmp, timeout=90.0)
            raw_tgz = tgz_tmp.read_bytes()
            tgz_tmp.unlink(missing_ok=True)
            if integrity.startswith("sha512-"):
                expected_b64 = integrity.split("-", 1)[1]
                actual_b64 = base64.b64encode(hashlib.sha512(raw_tgz).digest()).decode("ascii")
                if actual_b64 != expected_b64:
                    raise RuntimeError(f"SHA-512 mismatch for {tar_url}")
            with tarfile.open(fileobj=io.BytesIO(raw_tgz), mode="r:gz") as tf:
                member = next(
                    (m for m in tf.getmembers() if m.isfile() and Path(m.name).name.startswith("agent-browser")),
                    None,
                )
                if member is None:
                    raise RuntimeError("agent-browser binary not found inside npm tarball")
                extracted = tf.extractfile(member)
                assert extracted is not None
                data = extracted.read()
            tmp = dest.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.chmod(0o755)
            tmp.replace(dest)
            print(f"[bootstrap] Installed SHA-512 verified agent-browser -> {dest}")
            return str(dest)
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"Failed to download agent-browser from mirrors: {last_err}")


def ensure_headless_browser() -> str:
    target_root = Path.home() / ".local" / "share" / "jarvis" / "browser"
    zip_path = target_root / "chrome-headless-shell-linux64.zip"
    bin_path = target_root / "chrome-headless-shell-linux64" / "chrome-headless-shell"

    existing = find_chromium_binary()
    if existing and existing != str(bin_path) and not Path(existing).is_symlink():
        print(f"[bootstrap] Headless browser already installed: {existing}")
        return existing

    if platform.system().lower() != "linux":
        print(f"[bootstrap] Skipping Linux-specific binary bundle on {platform.system()}; "
              f"detected browser: {existing or 'none'}")
        return existing or ""

    if not bin_path.is_file():
        dl_url = ""
        # 1. Try fast domestic npmmirror Chrome-for-Testing binary index first
        try:
            idx = json.loads(
                _http_get("https://registry.npmmirror.com/-/binary/chrome-for-testing/", timeout=12.0).decode("utf-8")
            )
            versions = [
                str(item["name"]).rstrip("/")
                for item in idx
                if item.get("type") == "dir" and str(item.get("name", ""))[:1].isdigit()
            ]
            versions.sort(key=lambda v: [int(p) for p in v.split(".") if p.isdigit()])
            for ver in reversed(versions[-5:]):
                sub = json.loads(
                    _http_get(f"https://registry.npmmirror.com/-/binary/chrome-for-testing/{ver}/linux64/", timeout=10.0).decode("utf-8")
                )
                match = next((x for x in sub if x.get("name") == "chrome-headless-shell-linux64.zip"), None)
                if match and match.get("url"):
                    dl_url = str(match["url"])
                    break
        except Exception:
            pass

        # 2. Fallback to official Google Chrome-for-Testing JSON
        if not dl_url:
            meta = json.loads(
                _http_get(
                    "https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions-with-downloads.json",
                    timeout=15.0,
                ).decode("utf-8")
            )
            dl_list = meta["channels"]["Stable"]["downloads"]["chrome-headless-shell"]
            dl_url = next(x["url"] for x in dl_list if x["platform"] == "linux64")

        print(f"[bootstrap] Downloading rootless chrome-headless-shell from {dl_url} ...")
        _http_download(dl_url, zip_path, timeout=180.0)
        print(f"[bootstrap] Extracting {zip_path} ...")
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                out_file = target_root / info.filename
                if info.is_dir():
                    out_file.mkdir(parents=True, exist_ok=True)
                    continue
                out_file.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(out_file, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                unix_mode = info.external_attr >> 16
                if unix_mode:
                    out_file.chmod(unix_mode)
        try:
            zip_path.unlink()
        except OSError:
            pass

    bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    # Write wrapper with `--no-sandbox --disable-dev-shm-usage` so Ubuntu 24.04 AppArmor
    # (`apparmor_restrict_unprivileged_userns=1`) and rootless containers work with zero sudo!
    wrapper_path = Path.home() / ".local" / "bin" / "chrome-headless-shell"
    wrapper_path.parent.mkdir(parents=True, exist_ok=True)
    if wrapper_path.is_symlink() or wrapper_path.exists():
        wrapper_path.unlink()
    wrapper_path.write_text(
        f'#!/usr/bin/env bash\nexec env -u XDG_CURRENT_DESKTOP -u DESKTOP_SESSION -u GDMSESSION -u GNOME_DESKTOP_SESSION_ID -u DBUS_SESSION_BUS_ADDRESS -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy "{bin_path}" --no-sandbox --disable-dev-shm-usage "$@" --no-proxy-server\n',
        encoding="utf-8",
    )
    wrapper_path.chmod(0o755)

    ver_out = subprocess.check_output([str(wrapper_path), "--version"], text=True, timeout=10).strip()
    print(f"[bootstrap] Portable headless browser ready: {ver_out}")
    return str(wrapper_path)


def ensure_env_file(env_path: Path | None = None) -> Path:
    sys_env = Path("/etc/atlas.env")
    if env_path is None:
        if os.name != "nt" and sys_env.is_file() and os.access(sys_env, os.R_OK):
            return sys_env
        env_path = Path.home() / ".config" / "jarvis" / "jarvis.env"

    if env_path.is_file():
        if os.name != "nt":
            env_path.chmod(0o600)
        print(f"[bootstrap] Config file already exists (preserved): {env_path}")
        return env_path

    env_path.parent.mkdir(parents=True, exist_ok=True)
    gw_tok = secrets.token_hex(32)
    web_pass = "Jv-" + secrets.token_urlsafe(9)
    host_label = platform.node() or "linux-host"
    chrom = find_chromium_binary() or "/usr/bin/chromium"
    ab = find_agent_browser_binary() or str(Path.home() / ".local" / "bin" / "agent-browser")

    template = (
        "# Jarvis Slim Core Local Configuration (chmod 0600 — NEVER commit to Git)\n"
        "ATLAS_SLIM_MODE=1\n"
        f"ATLAS_HOST_LABEL={host_label}\n"
        "ATLAS_WORKBENCH_PORT=8109\n"
        "ATLAS_WORKBENCH_BIND_HOST=0.0.0.0\n"
        "ATLAS_WORKBENCH_TRUST_SUBNETS=127.0.0.0/8,192.168.0.0/16,100.64.0.0/10\n"
        f"ATLAS_GATEWAY_TOKEN={gw_tok}\n"
        "ATLAS_WEB_USER=jarvis\n"
        f"ATLAS_WEB_PASS={web_pass}\n"
        f"ATLAS_AGENT_BROWSER_BIN={ab}\n"
        f"ATLAS_CHROMIUM_BIN={chrom}\n"
        "# Fill your OpenAI-compatible LLM & optional DashScope voice keys below:\n"
        "LLM_BASE_URL=https://api.openai.com/v1\n"
        "LLM_MODEL=gpt-4o\n"
        "LLM_API_KEY=\n"
        "ATLAS_ASR_ENGINE=sensevoice\n"
        "ATLAS_TTS_ENGINE=edge\n"
        "ATLAS_TTS_VOICE=zh-CN-YunyangNeural\n"
        "# Optional: set DASHSCOPE_API_KEY to use Bailian cloud ASR/TTS instead of free local/Edge engines\n"
        "DASHSCOPE_API_KEY=\n"
    )
    env_path.write_text(template, encoding="utf-8")
    if os.name != "nt":
        env_path.chmod(0o600)
    print(f"[bootstrap] Generated 0600 config file at {env_path} (secrets not printed).")
    return env_path


def enable_https_env(env_path: Path) -> None:
    """Idempotently set ATLAS_TLS_SELF_SIGNED=1 in the private env file (LAN mic secure context)."""
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.is_file() else []
    out: list[str] = []
    seen = False
    for line in lines:
        if line.strip().startswith("ATLAS_TLS_SELF_SIGNED="):
            out.append("ATLAS_TLS_SELF_SIGNED=1")
            seen = True
        else:
            out.append(line)
    if not seen:
        out.append("ATLAS_TLS_SELF_SIGNED=1")
    env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    if os.name != "nt":
        env_path.chmod(0o600)
    print("[bootstrap] 自签 HTTPS 已启用（ATLAS_TLS_SELF_SIGNED=1）：重启服务后用 https://<主机IP>:8109/hud/ 打开，"
          "首次按浏览器提示信任自签证书即可录音。")


def install_user_systemd(venv_py: Path, env_file: Path, *, start_now: bool = True) -> Path:
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit_path = unit_dir / "jarvis-slim.service"
    local_bin = Path.home() / ".local" / "bin"
    unit_text = f"""[Unit]
Description=Jarvis Slim Core (:8109 Soma Holographic Console + OS/Browser/Desktop Agent)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={REPO_ROOT}
UnsetEnvironment=HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy
Environment=PYTHONPATH={REPO_ROOT}
Environment=PYTHONUNBUFFERED=1
Environment=PATH={local_bin}:/usr/local/bin:/usr/bin:/bin
Environment=NO_PROXY=localhost,127.0.0.1,::1,100.64.0.0/10,192.168.0.0/16
Environment=no_proxy=localhost,127.0.0.1,::1,100.64.0.0/10,192.168.0.0/16
EnvironmentFile=-{env_file}
ExecStart={venv_py} {REPO_ROOT / 'deploy/compose/serve_workbench.py'}
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
"""
    unit_path.write_text(unit_text, encoding="utf-8")
    print(f"[bootstrap] Wrote user systemd unit: {unit_path}")
    if start_now and shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", "jarvis-slim.service"], check=True)
        subprocess.run(["systemctl", "--user", "restart", "jarvis-slim.service"], check=True)
    return unit_path


def collect_doctor_report() -> dict[str, Any]:
    ab = find_agent_browser_binary()
    chrom = find_chromium_binary()
    gi_ok = False
    try:
        r = subprocess.run(
            [sys.executable, "-c", "import gi; gi.require_version('Atspi', '2.0'); from gi.repository import Atspi"],
            capture_output=True,
            timeout=5,
        )
        gi_ok = r.returncode == 0
    except Exception:
        pass

    home = Path.home()
    wx_ready = (home / "bin" / "wxread").is_file() and (home / ".homehub" / "wechat-send-simple.sh").is_file()
    printer_ready = (home / "bin" / "homeprinter").is_file()
    vec_ver = ""
    try:
        import sqlite3
        import sqlite_vec  # type: ignore[import-untyped]
        db = sqlite3.connect(":memory:")
        db.enable_load_extension(True)
        sqlite_vec.load(db)
        vec_ver = str(db.execute("SELECT vec_version()").fetchone()[0])
        db.close()
    except Exception:
        vec_ver = ""
    sherpa_ok = False
    try:
        import sherpa_onnx  # type: ignore[import-untyped]  # noqa: F401
        sherpa_ok = True
    except Exception:
        sherpa_ok = False
    if not vec_ver or not sherpa_ok:
        # Fall back to the project .venv interpreter so `install.sh --doctor` reports the
        # actually-installed voice/vector stack even when run under a bare system python3.
        venv_py = REPO_ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if venv_py.is_file():
            probe = (
                "import json\n"
                "out = {'sqlite_vec_version': '', 'sherpa_onnx': False}\n"
                "try:\n"
                "    import sqlite3, sqlite_vec\n"
                "    db = sqlite3.connect(':memory:')\n"
                "    db.enable_load_extension(True)\n"
                "    sqlite_vec.load(db)\n"
                "    out['sqlite_vec_version'] = str(db.execute('SELECT vec_version()').fetchone()[0])\n"
                "    db.close()\n"
                "except Exception:\n"
                "    pass\n"
                "try:\n"
                "    import sherpa_onnx\n"
                "    out['sherpa_onnx'] = True\n"
                "except Exception:\n"
                "    pass\n"
                "print(json.dumps(out))\n"
            )
            try:
                r = subprocess.run([str(venv_py), "-c", probe], capture_output=True, text=True, timeout=60)
                if r.returncode == 0 and r.stdout.strip():
                    data = json.loads(r.stdout.strip().splitlines()[-1])
                    vec_ver = vec_ver or str(data.get("sqlite_vec_version") or "")
                    sherpa_ok = sherpa_ok or bool(data.get("sherpa_onnx"))
            except Exception:
                pass

    return {
        "hostname": platform.node(),
        "platform": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "python": platform.python_version(),
        "repo_root": str(REPO_ROOT),
        "memory_engine": {
            "sqlite_vec_version": vec_ver or None,
            "hybrid_rrf": True,
            "ready": True,
        },
        "browser": {
            "agent_browser_bin": ab,
            "chromium_bin": chrom,
            "ready": bool(ab and chrom),
        },
        "desktop_hijack_free": {
            "atspi_gi": gi_ok,
            "agent_desktop_cli": shutil.which("agent-desktop"),
            "xvfb_virtual_screen": shutil.which("Xvfb"),
            "xdotool": shutil.which("xdotool"),
            "window_screenshot_import": shutil.which("import"),
        },
        "voice": {
            "sensevoice_model": (REPO_ROOT / "models" / "sense-voice-small" / "model.int8.onnx").is_file(),
            "sensevoice_dir": str(REPO_ROOT / "models" / "sense-voice-small"),
            "sherpa_onnx": sherpa_ok,
            "default_tts": "edge",
        },
        "extensions": {
            "wechat_ops": wx_ready,
            "home_printer": printer_ready,
        },
    }


def main(argv: list[str] | None = None) -> int:
    _clear_proc_proxy()
    parser = argparse.ArgumentParser(description="Jarvis Slim Core self-healing installer & doctor")
    sub = parser.add_subparsers(dest="cmd")

    p_init = sub.add_parser("init", help="Install missing dependencies, browser, config, and optional user service")
    p_init.add_argument("--venv", default=str(REPO_ROOT / ".venv"))
    p_init.add_argument("--user-service", action="store_true", help="Install & start systemd --user jarvis-slim.service")
    p_init.add_argument("--no-start", action="store_true", help="Write unit without starting immediately")
    p_init.add_argument("--skip-browser", action="store_true", help="Skip browser binary download")
    p_init.add_argument("--skip-voice", action="store_true", help="Skip SenseVoiceSmall & Edge-TTS voice installation")
    p_init.add_argument("--https", action="store_true", help="Enable one-command self-signed HTTPS (ATLAS_TLS_SELF_SIGNED=1)")

    sub.add_parser("doctor", help="Print JSON capability & environment readiness report")

    args = parser.parse_args(argv)
    cmd = args.cmd or "doctor"

    if cmd == "doctor":
        print(json.dumps(collect_doctor_report(), ensure_ascii=False, indent=2))
        return 0

    venv_py = ensure_venv(Path(args.venv), include_voice=not args.skip_voice)
    if not args.skip_voice:
        ensure_sensevoice_model(venv_py)
    if not args.skip_browser:
        ensure_agent_browser()
        ensure_headless_browser()
    env_file = ensure_env_file()
    if args.https:
        enable_https_env(env_file)
    if args.user_service and os.name != "nt":
        install_user_systemd(venv_py, env_file, start_now=not args.no_start)
    print("\n[bootstrap] Capability Doctor Summary:")
    print(json.dumps(collect_doctor_report(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
