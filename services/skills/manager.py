"""Local-Git skill lifecycle with staged, approval-bound activations."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid
from typing import Iterable

from services.skills.errors import ApprovalRequiredError, ManifestError, SkillConflictError, SkillError, SkillSecurityError
from services.skills.manifest import SkillManifest, discover_skills, parse_skill_md
from services.skills.security import FileEntry, inventory_skill
from services.skills.store import Approval, SQLiteSkillStore, SkillState, SkillStateStore, SkillVersion, utc_now

_DEFAULT_PERMISSIONS = frozenset({
    "tools:execute", "workspace:read", "workspace:write", "artifacts:read", "artifacts:write",
    "memory:read", "memory:write", "audit:write", "reasoning:read", "approval:write",
})
_USER_ID = re.compile(r"^usr_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@-]{0,127}$")


@dataclass(frozen=True)
class LifecycleResult:
    status: str
    skill: SkillState
    version: SkillVersion
    approval: Approval | None = None


class SkillManager:
    """Manage immutable versions; no skill code or package script is executed."""

    def __init__(self, install_root: str | Path, store: SkillStateStore | None = None,
                 *, allowed_permissions: Iterable[str] | None = None):
        self.install_root = Path(install_root).resolve()
        self.store = store or SQLiteSkillStore(":memory:")
        self.allowed_permissions = frozenset(_DEFAULT_PERMISSIONS if allowed_permissions is None else allowed_permissions)
        self._staging = self.install_root / ".staging"
        self._trash = self.install_root / ".trash"
        self._hooks = self.install_root / ".empty-hooks"
        for directory in (self.install_root, self._staging, self._trash, self._hooks):
            directory.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def discover(root: str | Path):
        return discover_skills(root)

    def _git(self, args: list[str], *, cwd: Path | None = None) -> str:
        env = {
            "PATH": os.environ.get("PATH", ""), "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "file",
        }
        command = ["git", "-c", f"core.hooksPath={self._hooks}", *args]
        try:
            completed = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True,
                                       timeout=30, check=False, shell=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SkillError("UPSTREAM_UNAVAILABLE", "local Git operation failed or timed out") from exc
        if completed.returncode != 0:
            raise SkillError("VALIDATION_FAILED", "local Git repository or ref is invalid")
        return completed.stdout.strip()

    def _resolve_source(self, source: str | Path, ref: str) -> tuple[Path, str]:
        if not isinstance(ref, str) or not _REF.fullmatch(ref) or ".." in ref:
            raise SkillSecurityError("Git ref is invalid")
        # Path resolution deliberately rejects URLs, SSH remotes and helpers.
        base = Path(source)
        if base.is_symlink() or not base.is_dir():
            raise SkillSecurityError("only an explicit local Git directory is accepted")
        base = base.resolve()
        inside = self._git(["-C", str(base), "rev-parse", "--is-inside-work-tree"])
        if inside != "true":
            raise SkillSecurityError("skill source must be a Git work tree")
        commit = self._git(["-C", str(base), "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"])
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise SkillSecurityError("Git source did not resolve to a commit")
        return base, commit

    def _prepare(self, source: str | Path, ref: str) -> SkillVersion:
        base, commit = self._resolve_source(source, ref)
        staging = self._staging / uuid.uuid4().hex
        final: Path | None = None
        try:
            self._git(["clone", "--quiet", "--no-hardlinks", "--no-checkout", "--", str(base), str(staging)])
            self._git(["-C", str(staging), "checkout", "--quiet", "--detach", commit])
            manifest = parse_skill_md(staging / "SKILL.md")
            unsupported = set(manifest.permissions) - self.allowed_permissions
            if unsupported:
                raise ManifestError("skill requests permissions outside the configured allowlist")
            inventory = inventory_skill(staging)
            final = self.install_root / "skills" / manifest.name / "versions" / f"{manifest.version}-{commit[:12]}"
            existing = self.store.get_version(manifest.name, manifest.version)
            if existing is not None:
                current_inventory = [item.as_dict() for item in inventory_skill(existing.path)]
                if existing.commit != commit or current_inventory != list(existing.inventory):
                    raise SkillConflictError("staged skill content does not match its recorded version")
                return existing
            if final.exists():
                raise SkillConflictError("an unrecorded directory already occupies this version path")
            final.parent.mkdir(parents=True, exist_ok=True)
            shutil.rmtree(staging / ".git")
            os.replace(staging, final)
            version = SkillVersion(manifest.name, manifest.version, commit, str(final), manifest.as_dict(),
                                   tuple(item.as_dict() for item in inventory), "staged", utc_now())
            try:
                self.store.stage_version(version)
            except Exception:
                shutil.rmtree(final, ignore_errors=True)
                raise
            return version
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    @staticmethod
    def _action_hash(action: str, state: SkillState, target: SkillVersion) -> str:
        canonical = json.dumps({
            "action": action, "name": state.name, "from_version": state.current_version,
            "to_version": target.version, "commit": target.commit,
            "from_permissions": list(state.permissions), "to_permissions": target.manifest["permissions"],
        }, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    @staticmethod
    def _verify_target_bytes(target: SkillVersion) -> None:
        current_inventory = [item.as_dict() for item in inventory_skill(target.path)]
        if current_inventory != list(target.inventory):
            raise SkillSecurityError("staged skill bytes differ from the immutable inventory")

    def _activate_or_request(self, action: str, target: SkillVersion) -> LifecycleResult:
        self._verify_target_bytes(target)
        state = self.store.get_skill(target.name)
        if state is None:
            # G0 #13: unsigned modules are disabled by default. First install
            # stages an immutable version but stays disabled until a user
            # principal gives the first-use confirmation (confirm()).
            activated = self.store.activate(target.name, target.version, enabled=False)
            self.store.audit("installed", target.name,
                             {"version": target.version, "commit": target.commit, "enabled": False})
            return LifecycleResult("installed", activated, target)
        expanded = set(target.manifest["permissions"]) - set(state.permissions)
        if not expanded:
            activated = self.store.activate(target.name, target.version)
            audit_action = "upgraded" if action == "upgrade" else "rolled_back"
            self.store.audit(audit_action, target.name, {"from": state.current_version, "to": target.version})
            return LifecycleResult("upgraded" if action == "upgrade" else "rolled_back", activated, target)
        digest = self._action_hash(action, state, target)
        approval = Approval(
            f"apr_{uuid.uuid4()}", target.name, action, state.current_version, target.version, target.commit,
            state.permissions, tuple(target.manifest["permissions"]), digest, "pending", None, utc_now(), None,
        )
        self.store.create_approval(approval)
        self.store.audit("approval_requested", target.name,
                         {"approval_id": approval.approval_id, "added_permissions": sorted(expanded)})
        return LifecycleResult("pending_approval", state, target, approval)

    def install(self, source: str | Path, *, ref: str = "HEAD") -> LifecycleResult:
        target = self._prepare(source, ref)
        if self.store.get_skill(target.name) is not None:
            raise SkillConflictError("skill name is already installed; use upgrade")
        return self._activate_or_request("install", target)

    def upgrade(self, name: str, source: str | Path, *, ref: str = "HEAD") -> LifecycleResult:
        state = self.store.get_skill(name)
        if state is None:
            raise SkillConflictError("skill is not installed")
        target = self._prepare(source, ref)
        if target.name != name:
            raise SkillConflictError("upgrade manifest changes the skill name")
        if target.version == state.current_version:
            raise SkillConflictError("upgrade must select a different version")
        target_key = tuple(int(part) for part in target.version.split("."))
        current_key = tuple(int(part) for part in state.current_version.split("."))
        if target_key <= current_key:
            raise SkillConflictError("downgrades must use the explicit rollback operation")
        return self._activate_or_request("upgrade", target)

    def rollback(self, name: str, version: str) -> LifecycleResult:
        state = self.store.get_skill(name)
        if state is None or state.current_version == version:
            raise SkillConflictError("rollback target must be an installed, non-current version")
        target = self.store.get_version(name, version)
        if target is None:
            raise SkillConflictError("rollback target is not installed")
        return self._activate_or_request("rollback", target)

    @staticmethod
    def _check_approver(approver: str) -> None:
        if not isinstance(approver, str) or not _USER_ID.fullmatch(approver):
            raise ApprovalRequiredError("only a valid user principal may decide skill approval")

    def approve(self, approval_id: str, *, approver: str) -> LifecycleResult:
        self._check_approver(approver)
        approval = self.store.get_approval(approval_id)
        if approval is None or approval.status != "pending":
            raise SkillConflictError("approval is not pending")
        state = self.store.get_skill(approval.name)
        target = self.store.get_version(approval.name, approval.to_version)
        if state is None or target is None or self._action_hash(approval.action, state, target) != approval.action_hash:
            raise ApprovalRequiredError("approval action no longer matches current state")
        # Bind approval to the exact staged bytes, not just a mutable version label.
        current_inventory = [item.as_dict() for item in inventory_skill(target.path)]
        if current_inventory != list(target.inventory):
            raise ApprovalRequiredError("staged skill bytes changed after approval request")
        resolved = self.store.resolve_approval(approval_id, "approved", approver)
        activated = self.store.activate(target.name, target.version)
        self.store.audit("approval_approved", target.name, {"approval_id": approval_id, "approver": approver})
        return LifecycleResult("upgraded" if approval.action == "upgrade" else "rolled_back", activated, target, resolved)

    def deny(self, approval_id: str, *, approver: str) -> Approval:
        self._check_approver(approver)
        approval = self.store.get_approval(approval_id)
        if approval is None:
            raise SkillConflictError("approval does not exist")
        resolved = self.store.resolve_approval(approval_id, "denied", approver)
        self.store.audit("approval_denied", approval.name, {"approval_id": approval_id, "approver": approver})
        return resolved

    def set_enabled(self, name: str, enabled: bool) -> SkillState:
        """Administrative toggle for the trusted management plane.

        User-facing first-use enablement must go through confirm(), which
        binds a user principal and revalidates the staged bytes (G0 #13).
        """
        state = self.store.set_enabled(name, enabled)
        self.store.audit("enabled" if enabled else "disabled", name, {"version": state.current_version})
        return state

    def confirm(self, name: str, *, approver: str) -> SkillState:
        """First-use confirmation for an installed, disabled-by-default skill.

        Only a contract-shaped user principal may confirm; service principals
        cannot self-confirm. The current version's bytes are revalidated
        against the immutable inventory before enablement, and the decision
        (version + declared permissions + approver) is audited.
        """
        self._check_approver(approver)
        state = self.store.get_skill(name)
        if state is None:
            raise SkillConflictError("skill is not installed")
        target = self.store.get_version(name, state.current_version)
        if target is None:
            raise SkillConflictError("skill version is not installed")
        self._verify_target_bytes(target)
        self.store.audit("first_confirmed", name,
                         {"version": state.current_version, "permissions": list(state.permissions),
                          "approver": approver})
        return self.store.set_enabled(name, True)

    def uninstall(self, name: str) -> None:
        if self.store.get_skill(name) is None:
            raise SkillConflictError("skill is not installed")
        root = self.install_root / "skills" / name
        trash = self._trash / uuid.uuid4().hex
        os.replace(root, trash)
        try:
            self.store.delete_skill(name)
            self.store.audit("uninstalled", name, {})
        except Exception:
            os.replace(trash, root)
            raise
        shutil.rmtree(trash)

    def file_inventory(self, name: str, version: str | None = None) -> list[FileEntry]:
        state = self.store.get_skill(name)
        selected = version or (state.current_version if state else None)
        target = self.store.get_version(name, selected) if selected else None
        if target is None:
            raise SkillConflictError("skill version is not installed")
        return [FileEntry(str(item["path"]), str(item["sha256"]), int(item["size_bytes"])) for item in target.inventory]

    def health(self) -> dict[str, object]:
        states = self.store.list_skills()
        return {"status": "ok", "installed": len(states), "enabled": sum(item.enabled for item in states),
                "skills": [{"name": item.name, "version": item.current_version, "enabled": item.enabled}
                           for item in states]}
