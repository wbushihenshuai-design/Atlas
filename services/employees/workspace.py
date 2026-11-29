"""Helper workspace semantics from spec §5.4 R13/R14/R15/R28 + B6.

Copy-on-write workspaces with a system-only manifest.json, read-before tracking per
(employee, round), optimistic locking, reviewer payload limits, case-preserving merge,
HELD_MERGE_REPLY, borrow_deps (Linux symlink == Windows junction) and bounded test copies.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

from services.employees.models import EmployeeError

# spec §5.4 R15 (_GENERATED_DIRS + *.egg-info): never copied into a test copy.
GENERATED_DIRS = {".git", ".hg", ".svn", "node_modules", ".venv", "__pycache__"}
EGG_INFO_SUFFIX = ".egg-info"
TEST_COPY_MAX_FILES = 20_000
TEST_COPY_MAX_BYTES = 1024 ** 3
# spec §5.4 R13: reviewer payload limits (characters).
FILE_REVIEW_LIMIT = 20_000
TOTAL_REVIEW_LIMIT = 60_000
REVIEW_TRUNCATION_MARKER = "…（单文件超2万字，后面省略）"
REVIEW_TOTAL_MARKER = "…（合计超6万字，其余文件省略）"
# spec §5.4 R13: locked workspace cannot merge (constant named HELD_MERGE_REPLY in the original).
HELD_MERGE_REPLY = "工作间还锁着（流程还在用），现在不能合并；等流程收尾后再 merge。"
# spec §5.4 R28 (0x24e08a2d) verbatim optimistic-lock refusal.
LOCK_DELETED_REPLY = "在你读过之后被删掉或移走了，这次没有改动。先看看它现在在哪（glob_tool），照现在的样子再改；要新建的话换个名字。"
LOCK_CHANGED_REPLY = "在你读过之后被改过了，这次没有改动。先读到最新再改。"


class CopyLimitExceeded(EmployeeError):
    def __init__(self, message: str):
        super().__init__("TEST_COPY_TOO_LARGE", message)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_binary(data: bytes) -> bool:
    if b"\x00" in data[:8000]:
        return True
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


class PrivateGuard:
    """spec §5.4 R15/R27: private places are never copied (atlas folders / identity.bin / app self-copies).

    The full search-engine exclusion logic (R27) lives in the tools workflow; this guard
    covers the copy paths owned by employees.
    """

    def __init__(self, *, extra_names: Iterable[str] = (), self_copy_marker: str = ".atlas-app-copy"):
        self.file_names = {"identity.bin"} | {name.lower() for name in extra_names}
        self.dir_names = {"atlas"}
        self.self_copy_marker = self_copy_marker

    def is_private(self, path: Path) -> bool:
        for part in path.parts:
            lowered = part.lower()
            if lowered in self.dir_names or lowered in self.file_names:
                return True
        if path.is_dir() and (path / self.self_copy_marker).exists():
            return True
        return False


def _skip_dir(name: str) -> bool:
    return name in GENERATED_DIRS or name.endswith(EGG_INFO_SUFFIX)


def resolve_home(workdir: str | Path | None = None, task_paths: Iterable[str | Path] = ()) -> Path:
    """spec §5.4 R14: workdir wins; otherwise infer the project from the task paths.

    Heuristic (documented): file paths contribute their parent directory; the home is
    the deepest common ancestor of those directories.
    """
    if workdir:
        return Path(workdir)
    paths = [Path(item) for item in task_paths]
    if not paths:
        raise ValueError("resolve_home needs a workdir or at least one task path")
    dirs = [item if item.is_dir() else item.parent for item in paths]
    return Path(os.path.commonpath([str(item) for item in dirs]))


def link_directory(source: Path, destination: Path) -> None:
    """spec §5.4 R14 (0x24e09b86): directory junction on Windows, symlink elsewhere; OSError on failure."""
    source = Path(source)
    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise OSError(f"destination already exists: {destination}")
    try:
        os.symlink(source, destination, target_is_directory=True)
        return
    except OSError:
        if sys.platform != "win32":
            raise
    try:
        import _winapi  # type: ignore[attr-defined]

        _winapi.CreateJunction(str(source), str(destination))
        return
    except (OSError, AttributeError, ImportError):
        pass
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(destination), str(source)],
        capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode != 0:
        raise OSError(f"cannot create directory junction: {result.stderr.strip() or result.stdout.strip()}")


def _safe_rel(rel: str) -> str:
    cleaned = Path(rel).as_posix()
    if cleaned.startswith("/") or ".." in Path(cleaned).parts:
        raise EmployeeError("PERMISSION_DENIED", "helper paths must stay inside the workspace")
    return cleaned


class Workspace:
    """One helper workspace: home originals stay untouched until an explicit merge."""

    def __init__(self, home: str | Path, root: str | Path, employee_id: str, *, private: PrivateGuard | None = None):
        self.home = Path(home)
        self.root = Path(root)
        self.files = self.root / "files"
        self.manifest_path = self.root / "manifest.json"
        self.originals = self.root / ".originals"
        self.employee_id = employee_id
        self.private = private or PrivateGuard()
        self.locked = False
        self._reads: dict[tuple[str, int], dict[str, str]] = {}
        self.files.mkdir(parents=True, exist_ok=True)
        self._manifest = self._load_manifest()

    # -- manifest (system-only; helpers can only write files/) -------------------
    def _load_manifest(self) -> dict[str, Any]:
        if self.manifest_path.exists():
            return json.loads(self.manifest_path.read_text(encoding="utf-8"))
        return {"home": str(self.home), "files": {}}

    def _save_manifest(self) -> None:
        self.manifest_path.write_text(json.dumps(self._manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    @property
    def manifest(self) -> dict[str, Any]:
        return self._manifest

    def lock(self) -> None:
        self.locked = True

    def unlock(self) -> None:
        self.locked = False

    # -- read-before registry, keyed (employee, round) ---------------------------
    def _read_key(self, round_no: int) -> tuple[str, int]:
        return (self.employee_id, round_no)

    def read_original(self, rel: str, *, round_no: int = 0) -> str:
        rel = _safe_rel(rel)
        origin = self.home / rel
        if self.private.is_private(origin):
            raise EmployeeError("PERMISSION_DENIED", "私密位置帮手读不到。")
        if not origin.exists():
            raise EmployeeError("FILE_NOT_FOUND", f"original file does not exist: {rel}")
        data = origin.read_bytes()
        self._reads.setdefault(self._read_key(round_no), {})[rel] = sha256_bytes(data)
        return data.decode("utf-8", errors="replace")

    def _check_read(self, rel: str, round_no: int, expected_hash: str | None) -> bytes:
        origin = self.home / rel
        if not origin.exists():
            raise EmployeeError("OPTIMISTIC_LOCK", LOCK_DELETED_REPLY)
        data = origin.read_bytes()
        current = sha256_bytes(data)
        recorded = self._reads.get(self._read_key(round_no), {}).get(rel)
        if expected_hash is not None and expected_hash != current:
            raise EmployeeError("OPTIMISTIC_LOCK", LOCK_CHANGED_REPLY)
        if recorded is None:
            raise EmployeeError("READ_BEFORE_REQUIRED", f"改已有文件前先 read：{rel}")
        if recorded != current:
            raise EmployeeError("OPTIMISTIC_LOCK", LOCK_CHANGED_REPLY)
        return data

    def copy_in(self, rel: str, *, round_no: int = 0, expected_hash: str | None = None) -> Path:
        """First write copies the original in; reading the original counts as read-before."""
        rel = _safe_rel(rel)
        data = self._check_read(rel, round_no, expected_hash)
        target = self.files / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self._manifest["files"].setdefault(rel, {"origin": str(self.home / rel), "original_hash": sha256_bytes(data), "merged": False})
        self._save_manifest()
        return target

    def write_file(self, rel: str, content: str | bytes, *, round_no: int = 0) -> Path:
        """spec §5.4 B6: helpers only write files/; existing originals are copied in on first write."""
        rel = _safe_rel(rel)
        if not rel.startswith("files/"):
            raise EmployeeError("PERMISSION_DENIED", "帮手只写得到 files/（manifest.json 等系统文件不放行）")
        inner = rel[len("files/"):]
        if not inner:
            raise EmployeeError("VALIDATION_FAILED", "empty file path")
        origin = self.home / inner
        if origin.exists() and inner not in self._manifest["files"]:
            self.copy_in(inner, round_no=round_no)
        elif origin.exists():
            # Already copied: still enforce the optimistic lock against the home original.
            self._check_read(inner, round_no, None)
        target = self.files / inner
        target.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8") if isinstance(content, str) else content
        target.write_bytes(data)
        entry = self._manifest["files"].setdefault(inner, {"origin": str(origin), "original_hash": None, "merged": False})
        if entry["original_hash"] is None and origin.exists():
            entry["original_hash"] = sha256_bytes(origin.read_bytes())
        self._save_manifest()
        return target

    # -- reviewer payload ---------------------------------------------------------
    def changed_files(self) -> list[str]:
        changed = []
        for path in sorted(self.files.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(self.files).as_posix()
            entry = self._manifest["files"].get(rel)
            data = path.read_bytes()
            if entry is None or entry.get("original_hash") != sha256_bytes(data):
                changed.append(rel)
        return changed

    def review_payload(self) -> dict[str, Any]:
        """spec §5.4 R13: full text per changed file ≤20k chars, ≤60k total, no binaries."""
        files: list[dict[str, Any]] = []
        skipped_binary: list[str] = []
        omitted: list[str] = []
        total = 0
        for rel in self.changed_files():
            data = (self.files / rel).read_bytes()
            if _is_binary(data):
                skipped_binary.append(rel)
                continue
            text = data.decode("utf-8")
            truncated = False
            if len(text) > FILE_REVIEW_LIMIT:
                text = text[: FILE_REVIEW_LIMIT - len(REVIEW_TRUNCATION_MARKER)] + REVIEW_TRUNCATION_MARKER
                truncated = True
            if total + len(text) > TOTAL_REVIEW_LIMIT:
                omitted.append(rel)
                continue
            files.append({"path": rel, "content": text, "truncated": truncated})
            total += len(text)
        if omitted:
            files.append({"path": None, "content": REVIEW_TOTAL_MARKER, "truncated": True})
        return {"files": files, "skipped_binary": skipped_binary, "omitted": omitted, "total_chars": total}

    def show_diff(self, files: list[str] | None = None) -> str:
        selected = files if files is not None else self.changed_files()
        chunks = []
        for rel in selected:
            origin = self.home / rel
            before = origin.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True) if origin.exists() else []
            after_path = self.files / rel
            after = after_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True) if after_path.exists() else []
            chunks.extend(difflib.unified_diff(before, after, fromfile=f"home/{rel}", tofile=f"workspace/{rel}"))
        return "".join(chunks)

    # -- merge / unmerge ----------------------------------------------------------
    def _home_target(self, rel: str) -> Path:
        """spec §5.4 R13 (0x24e0b0b9): keep the on-disk casing of an existing home file."""
        target = self.home / rel
        if target.exists():
            return target
        parent = target.parent
        if parent.is_dir():
            for entry in parent.iterdir():
                if entry.name.casefold() == target.name.casefold():
                    return entry
        return target

    def merge(self, files: list[str] | None = None) -> dict[str, Any] | str:
        if self.locked:
            return HELD_MERGE_REPLY
        selected = files if files is not None else self.changed_files()
        merged = []
        for rel in selected:
            source = self.files / rel
            if not source.exists():
                continue
            target = self._home_target(rel)
            backup = self.originals / rel
            backup.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                backup.write_bytes(target.read_bytes())
            elif backup.exists():
                backup.unlink()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())
            entry = self._manifest["files"].setdefault(rel, {"origin": str(target), "original_hash": None, "merged": False})
            entry["merged"] = True
            entry["origin"] = str(target)
            merged.append(rel)
        self._save_manifest()
        return {"merged": merged, "reply": f"已合并 {len(merged)} 个文件回家。"}

    def unmerge(self, files: list[str] | None = None) -> dict[str, Any]:
        selected = files if files is not None else [rel for rel, entry in self._manifest["files"].items() if entry.get("merged")]
        restored = []
        for rel in selected:
            entry = self._manifest["files"].get(rel)
            if not entry or not entry.get("merged"):
                continue
            target = Path(entry["origin"])
            backup = self.originals / rel
            if backup.exists():
                target.write_bytes(backup.read_bytes())
            elif target.exists():
                target.unlink()
            entry["merged"] = False
            restored.append(rel)
        self._save_manifest()
        return {"unmerged": restored}

    # -- borrow_deps ----------------------------------------------------------------
    def borrow_deps(self) -> dict[str, str]:
        """spec §5.4 R14: node_modules junction/symlink back home; borrowed venv sets
        VIRTUAL_ENV + PYTHONDONTWRITEBYTECODE=1 (no .pyc writes into the borrowed env)."""
        env: dict[str, str] = {}
        node_source = self.home / "node_modules"
        node_link = self.root / "node_modules"
        if node_source.is_dir() and not node_link.exists():
            link_directory(node_source, node_link)
        for venv_name in (".venv", "venv"):
            venv_source = self.home / venv_name
            venv_link = self.root / venv_name
            if venv_source.is_dir():
                if not venv_link.exists():
                    link_directory(venv_source, venv_link)
                env["VIRTUAL_ENV"] = str(venv_link)
                env["PYTHONDONTWRITEBYTECODE"] = "1"
                break
        return env

    # -- test copies ------------------------------------------------------------------
    def _count_home(self) -> tuple[int, int]:
        files = 0
        size = 0
        for base, dirs, names in os.walk(self.home, followlinks=False):
            dirs[:] = [name for name in dirs if not _skip_dir(name) and not self.private.is_private(Path(base) / name)]
            for name in names:
                path = Path(base) / name
                if path.is_symlink() or self.private.is_private(path):
                    continue
                files += 1
                size += path.stat().st_size
        return files, size

    def build_test_copy(self, dest: str | Path) -> Path:
        """spec §5.4 R10/R15: count first (≤20k files / ≤1GB), then copy home + current changes.

        Rebuilt fresh every round by the caller; generated dirs and private places are
        never copied; symlinks are not followed.
        """
        dest = Path(dest)
        files, size = self._count_home()
        overlay = self.changed_files()
        overlay_bytes = sum((self.files / rel).stat().st_size for rel in overlay)
        if files + len(overlay) > TEST_COPY_MAX_FILES:
            raise CopyLimitExceeded(f"测试副本超过 {TEST_COPY_MAX_FILES} 文件上限（{files + len(overlay)}），不建。")
        if size + overlay_bytes > TEST_COPY_MAX_BYTES:
            raise CopyLimitExceeded("测试副本超过 1GB 上限，不建。")
        if dest.exists():
            raise EmployeeError("TEST_COPY_EXISTS", f"test copy destination already exists: {dest}")
        dest.mkdir(parents=True)
        for base, dirs, names in os.walk(self.home, followlinks=False):
            dirs[:] = [name for name in dirs if not _skip_dir(name) and not self.private.is_private(Path(base) / name)]
            base_path = Path(base)
            rel_base = base_path.relative_to(self.home)
            target_base = dest / rel_base
            target_base.mkdir(parents=True, exist_ok=True)
            for name in names:
                source = base_path / name
                if source.is_symlink() or self.private.is_private(source):
                    continue
                shutil.copy2(source, target_base / name)
        for rel in overlay:
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.files / rel, target)
        return dest

    @staticmethod
    def remove_test_copy(dest: str | Path) -> None:
        """spec §5.4 R15: never follow links; a link pointing outside is itself removed only."""
        dest = Path(dest)
        if not dest.exists():
            return
        for base, dirs, names in os.walk(dest, topdown=False, followlinks=False):
            base_path = Path(base)
            for name in names:
                path = base_path / name
                if path.is_symlink() or path.is_file():
                    path.unlink()
            for name in dirs:
                path = base_path / name
                if path.is_symlink():
                    path.unlink()
                else:
                    path.rmdir()
        dest.rmdir()