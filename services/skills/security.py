"""Filesystem containment, immutable inventories, and install-script rejection."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
from typing import Iterator

from services.skills.errors import SkillSecurityError

_PIPE_TO_INTERPRETER = re.compile(
    rb"(?i)\b(?:curl|wget)\b[^\r\n|]{0,1024}\|\s*(?:sudo\s+)?"
    rb"(?:ba|z|k|fi)?sh\b|\b(?:curl|wget)\b[^\r\n|]{0,1024}\|\s*python[0-9.]*\b"
)
_INSTALL_HOOK_NAMES = {"preinstall", "install", "postinstall", "prepare"}


@dataclass(frozen=True)
class FileEntry:
    path: str
    sha256: str
    size_bytes: int

    def as_dict(self) -> dict[str, object]:
        return {"path": self.path, "sha256": self.sha256, "size_bytes": self.size_bytes}


def safe_skill_path(root: str | Path, relative: str) -> Path:
    """Resolve a portable relative path without trusting string prefixes."""
    if not isinstance(relative, str) or not relative or "\x00" in relative or "\\" in relative:
        raise SkillSecurityError("skill path must be a non-empty portable relative path")
    portable = PurePosixPath(relative)
    if portable.is_absolute() or any(part in {"", ".", ".."} for part in portable.parts):
        raise SkillSecurityError("skill path traversal is forbidden")
    base = Path(root).resolve()
    candidate = (base / Path(*portable.parts)).resolve()
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise SkillSecurityError("skill path escapes its installation root") from exc
    return candidate


def _walk_files(root: Path) -> Iterator[Path]:
    for current, directories, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        directories[:] = sorted(d for d in directories if d != ".git")
        for directory in directories:
            if (current_path / directory).is_symlink():
                raise SkillSecurityError("symbolic links are forbidden in skill packages")
        for filename in sorted(files):
            path = current_path / filename
            if path.is_symlink() or not path.is_file():
                raise SkillSecurityError("skill package entries must be regular files")
            yield path


def _reject_install_scripts(root: Path, files: list[Path]) -> None:
    if (root / ".gitmodules").exists():
        raise SkillSecurityError("Git submodules are not allowed in local skill fixtures")
    for path in files:
        relative = path.relative_to(root).as_posix()
        if any(part.lower().startswith("postinstall") for part in path.relative_to(root).parts):
            raise SkillSecurityError("postinstall files are forbidden")
        data = path.read_bytes()
        if _PIPE_TO_INTERPRETER.search(data):
            raise SkillSecurityError("download-and-pipe shell commands are forbidden")
        if path.name == "package.json":
            try:
                package = json.loads(data.decode("utf-8"))
            except (ValueError, UnicodeError) as exc:
                raise SkillSecurityError("package.json must be valid UTF-8 JSON") from exc
            scripts = package.get("scripts", {}) if isinstance(package, dict) else {}
            if isinstance(scripts, dict) and any(
                name in scripts and bool(scripts[name]) for name in _INSTALL_HOOK_NAMES
            ):
                raise SkillSecurityError("package lifecycle install scripts are forbidden")


def inventory_skill(root: str | Path, *, max_files: int = 4096, max_total_bytes: int = 16 * 1024 * 1024) -> list[FileEntry]:
    """Hash all package bytes, excluding only the Git administrative directory."""
    base = Path(root).resolve()
    files = list(_walk_files(base))
    if not (base / "SKILL.md").is_file():
        raise SkillSecurityError("skill package has no root SKILL.md")
    if len(files) > max_files:
        raise SkillSecurityError("skill package contains too many files")
    total = 0
    inventory: list[FileEntry] = []
    for path in files:
        relative = path.relative_to(base).as_posix()
        # Also apply the portable path rules to names produced by another OS.
        safe_skill_path(base, relative)
        size = path.stat().st_size
        total += size
        if total > max_total_bytes:
            raise SkillSecurityError("skill package exceeds the total size limit")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        inventory.append(FileEntry(relative, digest, size))
    _reject_install_scripts(base, files)
    return inventory
