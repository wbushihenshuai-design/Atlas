"""Open-source final release polish gates (frozen baseline, dual-brand wake, cross-platform
installer/launcher, Docker stack, license consistency and hero assets)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import platform
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]

from services.voice.bt_wake_loop import split_wake  # noqa: E402

_spec = importlib.util.spec_from_file_location("jarvis_bootstrap", REPO / "scripts" / "jarvis_bootstrap.py")
jb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(jb)


def test_frozen_m1_baseline_files_match_pinned_sha256():
    pins = json.loads((REPO / "docs" / "m1-file-hashes.json").read_text(encoding="utf-8"))
    assert len(pins) == 7
    for pin in pins:
        path = REPO / pin["path"]
        raw = path.read_bytes()
        assert len(raw) == pin["bytes"], pin["path"]
        assert hashlib.sha256(raw).hexdigest() == pin["sha256"], pin["path"]


def test_split_wake_atlas_and_jarvis_first_class():
    assert split_wake("Atlas，打开百度") == (True, "打开百度")
    assert split_wake("Hey Atlas, what time is it") == (True, "what time is it")
    assert split_wake("你好阿特拉斯！") == (True, "")
    assert split_wake("贾维斯，现在几点了？") == (True, "现在几点了？")


def test_split_wake_rejects_mid_sentence_atlas_mention():
    woke, _ = split_wake("我刚看了一本 Atlas 地图册")
    assert woke is False


@pytest.mark.parametrize("osname", ["Darwin", "Windows"])
def test_bootstrap_non_linux_browser_bundles_never_raise(monkeypatch, osname):
    monkeypatch.setattr(platform, "system", lambda: osname)
    monkeypatch.setattr(jb, "find_agent_browser_binary", lambda: None)
    monkeypatch.setattr(jb, "find_chromium_binary", lambda: None)
    assert jb.ensure_agent_browser() == ""
    assert jb.ensure_headless_browser() == ""


def test_find_chromium_binary_checks_macos_candidates(monkeypatch):
    mac = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    monkeypatch.delenv("ATLAS_CHROMIUM_BIN", raising=False)
    monkeypatch.setattr(Path, "is_file", lambda self: str(self) == str(mac))
    monkeypatch.setattr(os, "access", lambda *a, **k: True)
    monkeypatch.setattr(jb.shutil, "which", lambda name: None)
    assert jb.find_chromium_binary() == str(mac)


def test_find_chromium_binary_checks_windows_candidates(monkeypatch, tmp_path):
    fake = tmp_path / "Google" / "Chrome" / "Application" / "chrome.exe"
    fake.parent.mkdir(parents=True)
    fake.write_bytes(b"MZ")
    monkeypatch.delenv("ATLAS_CHROMIUM_BIN", raising=False)
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setattr(Path, "is_file", lambda self: str(self) == str(fake))
    monkeypatch.setattr(os, "access", lambda *a, **k: True)
    monkeypatch.setattr(jb.shutil, "which", lambda name: None)
    assert jb.find_chromium_binary() == str(fake)


def test_start_py_help_exits_zero():
    proc = subprocess.run([sys.executable, str(REPO / "start.py"), "--help"],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert "--https" in proc.stdout and "--no-browser" in proc.stdout


def test_docker_entrypoint_passes_bash_syntax_check():
    entry = REPO / "deploy" / "docker-entrypoint.sh"
    assert entry.is_file()
    proc = subprocess.run(["bash", "-n", str(entry)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr


def test_docker_compose_parses_with_atlas_service():
    data = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    svc = data["services"]["atlas"]
    assert svc["container_name"] == "atlas"
    assert svc["restart"] == "unless-stopped"
    assert "8109:8109" in svc["ports"]


def test_dockerfile_and_install_ps1_exist_nonempty():
    for name in ("Dockerfile", "install.ps1", ".dockerignore"):
        path = REPO / name
        assert path.is_file() and path.stat().st_size > 0, name


def test_no_gpl_self_claims_in_readme_or_research():
    for name in ("README.md", "docs/CROSS-PLATFORM-RESEARCH.md"):
        text = (REPO / name).read_text(encoding="utf-8")
        assert "GPL-3.0-or-later" not in text, name
        assert "open-source GPL" not in text, name


def test_readme_hero_assets_exist_and_are_small():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    referenced = set(re.findall(r"docs/assets/[\w.-]+\.png", readme))
    on_disk = {f"docs/assets/{p.name}" for p in (REPO / "docs" / "assets").glob("*.png")}
    assert referenced == on_disk and referenced, "every asset must be referenced and exist"
    for rel in sorted(referenced):
        path = REPO / rel
        assert path.is_file(), rel
        assert path.stat().st_size <= 300 * 1024, rel


def test_hud_brand_badge_and_cache_version():
    html = (REPO / "hud" / "index.html").read_text(encoding="utf-8")
    assert "<title>ATLAS · J.A.R.V.I.S Holographic Console</title>" in html
    assert "<b>ATLAS</b>" in html
    assert "J.A.R.V.I.S · Local Agent" in html
    assert 'id="mState"' in html  # dynamic status span preserved
    assert "tactile14" not in html and "tactile23" in html
    boot = (REPO / "hud" / "js" / "boot.js").read_text(encoding="utf-8")
    assert "?v=tactile23" in boot and "tactile14" not in boot


def test_setup_api_wake_words_include_atlas():
    src = (REPO / "services" / "hud" / "setup_api.py").read_text(encoding="utf-8")
    assert "'wake_words': ['贾维斯', 'Jarvis', 'Atlas', '阿特拉斯']" in src


def test_env_example_zero_key_voice_defaults():
    env = (REPO / ".env.example").read_text(encoding="utf-8")
    assert env.startswith("# Atlas — Configuration Template")
    assert "ATLAS_ASR_ENGINE=sensevoice" in env
    assert "ATLAS_TTS_ENGINE=edge" in env
    assert "ATLAS_TTS_VOICE=zh-CN-YunyangNeural" in env
    assert "ATLAS_WECHAT_REQUIRE_HUD=0" in env
    assert "docs/WECHAT-TAKEOVER.md" in env


def test_rust_tauri_desktop_and_windows_adaptation_present() -> None:
    import json

    repo = Path(__file__).resolve().parents[1]
    tauri_conf = json.loads((repo / "desktop/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
    assert tauri_conf["productName"] == "Atlas"
    assert tauri_conf["app"]["windows"][0]["width"] == 1360
    main_rs = (repo / "desktop/src-tauri/src/main.rs").read_text(encoding="utf-8")
    assert "CREATE_NO_WINDOW" in main_rs
    assert "TrayIconBuilder" in main_rs
    assert "tauri_plugin_global_shortcut" in main_rs
    assert (repo / ".github/workflows/desktop-release.yml").is_file()

    sd = (repo / "services/hud/slim_desktop.py").read_text(encoding="utf-8")
    assert "def _exec_windows_primary(" in sd
    assert "def _exec_macos_primary(" in sd

    wd = (repo / "services/hud/wechat_driver.py").read_text(encoding="utf-8")
    assert "def capture_windows_wechat_qr_state(" in wd

    st = (repo / "services/hud/slim_tools.py").read_text(encoding="utf-8")
    assert "msedge.exe" in st
    assert "def _run_pw_fallback(" in st
