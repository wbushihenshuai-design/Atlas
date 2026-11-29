"""Lexical and filesystem workspace-jail checks shared by every file operation."""
from __future__ import annotations

import os
import stat
from pathlib import Path, PureWindowsPath
from typing import Iterable

from services.artifacts.models import ArtifactError


def normalize_path(value: str, *, allow_root: bool = False) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ArtifactError("VALIDATION_FAILED", "path must be a non-empty UTF-8 string without NUL")
    if "\\" in value or PureWindowsPath(value).drive or value.startswith("/"):
        raise ArtifactError("FORBIDDEN", "absolute paths and backslash paths are not allowed")
    if "//" in value or any(ord(c) < 32 for c in value):
        raise ArtifactError("VALIDATION_FAILED", "path contains invalid separators or control characters")
    parts = []
    for part in value.split("/"):
        if part == "..":
            raise ArtifactError("FORBIDDEN", "parent traversal is not allowed")
        if part in ("", "."):
            continue
        parts.append(part)
    normalized = "/".join(parts) or "."
    if len(normalized.encode("utf-8")) > 1024:
        raise ArtifactError("VALIDATION_FAILED", "normalized path exceeds 1024 UTF-8 bytes")
    if normalized == "." and not allow_root:
        raise ArtifactError("VALIDATION_FAILED", "a file path is required")
    return normalized


def descendants(path: str) -> Iterable[str]:
    for part in path.split("/"):
        if part not in ("", "."):
            yield part


class WorkspaceJail:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root = self.root.resolve(strict=True)

    def path(self, normalized: str, *, create_parents: bool = False) -> Path:
        parts = list(descendants(normalized))
        current = self.root
        for index, part in enumerate(parts):
            current = current / part
            try:
                mode = current.lstat().st_mode
            except FileNotFoundError:
                if create_parents:
                    continue
                raise ArtifactError("NOT_FOUND", "workspace path does not exist") from None
            if stat.S_ISLNK(mode):
                raise ArtifactError("FORBIDDEN", "symbolic links are not allowed in workspace paths")
            if index < len(parts) - 1 and not stat.S_ISDIR(mode):
                raise ArtifactError("NOT_FOUND", "a path parent is not a directory") from None
        candidate = self.root.joinpath(*parts)
        resolved = candidate.resolve(strict=False)
        if resolved != self.root and self.root not in resolved.parents:
            raise ArtifactError("FORBIDDEN", "resolved path leaves the workspace")
        return candidate

    def mkdir(self, normalized: str) -> Path:
        current = self.root
        for part in descendants(normalized):
            current = current / part
            try:
                current.mkdir(mode=0o700)
            except FileExistsError:
                pass
            mode = current.lstat().st_mode
            if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
                raise ArtifactError("FORBIDDEN", "directory creation encounters a non-directory or symbolic link")
        return current

    def assert_tree_has_no_symlinks(self, normalized: str) -> None:
        start = self.path(normalized)
        if start.is_symlink():
            raise ArtifactError("FORBIDDEN", "symbolic links are not allowed")
        if not start.is_dir():
            return
        for directory, dirnames, filenames in os.walk(start, followlinks=False):
            for name in [*dirnames, *filenames]:
                if stat.S_ISLNK((Path(directory) / name).lstat().st_mode):
                    raise ArtifactError("FORBIDDEN", "symbolic links are not allowed in directory trees")
