"""Strict, non-executable SKILL.md / plugin.json / marketplace.json parsing.

Spec §5.6 compatibility (additive, Wave 1):
- R8: SKILL.md frontmatter ``name``/``description`` required, ``license``
  optional; Atlas lifecycle fields ``version`` (optional, defaults to 0.0.0)
  and ``permissions``; ``tags``/``tools_required`` optional declarations.
- R8: Claude Code Plugin ``plugin.json`` (root or ``.claude-plugin/``).
- R9: ``.claude-plugin/marketplace.json`` with the three source shapes
  (local subpath / whole-repo URL / git-subdir locked ref+sha). Remote
  sources are parsed but marked not installable (G0 #13: remote modules
  disabled by default); nothing here touches the network.
- R7: discovery recognizes root SKILL.md, ``skills/<sub>/SKILL.md`` and
  ``skills/<group>/<name>/SKILL.md``; tests/examples/templates never count.

Parsing is metadata-only: yaml.safe_load / json.loads / no code execution.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit

import yaml

from services.skills.errors import ManifestError

_NAME = re.compile(r"^[a-z][a-z0-9.-]*$")
_VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_PERMISSION = re.compile(r"^[a-z][a-z0-9_]*(?::[a-z][a-z0-9_]*)+$")
_TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_TOOL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,127}$")
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_ALLOWED_FIELDS = {"name", "description", "version", "permissions", "license", "tags", "tools_required"}
_PLUGIN_FIELDS = {"name", "description", "version", "author", "category", "homepage", "license"}
# Inert Claude Code plugin path declarations: validated, never executed/followed.
_PLUGIN_INERT_FIELDS = {"commands", "agents", "hooks", "mcpServers", "skills"}
_EXCLUDED_DIRS = {"tests", "examples", "templates", ".git", ".claude-plugin"}
_DEFAULT_VERSION = "0.0.0"


@dataclass(frozen=True)
class SkillManifest:
    name: str
    version: str
    description: str
    permissions: tuple[str, ...] = ()
    license: str = ""
    tags: tuple[str, ...] = ()
    tools_required: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "permissions": list(self.permissions),
            "license": self.license,
            "tags": list(self.tags),
            "tools_required": list(self.tools_required),
        }


@dataclass(frozen=True)
class DiscoveredSkill:
    manifest: SkillManifest
    root: Path
    namespace: str | None = None

    @property
    def qualified_name(self) -> str:
        """Registered name: ``<plugin>/<skill>`` for nested layouts (R7)."""
        if self.namespace:
            return f"{self.namespace}/{self.manifest.name}"
        return self.manifest.name


@dataclass(frozen=True)
class MarketplacePlugin:
    name: str
    source_kind: str  # local_subpath | repo_url | git_subdir
    source: str
    ref: str | None = None
    sha: str | None = None
    description: str = ""
    installable: bool = False  # remote sources stay disabled this wave (G0 #13)


@dataclass(frozen=True)
class Marketplace:
    name: str
    plugins: tuple[MarketplacePlugin, ...]


def _reject_url_credentials(url: str) -> None:
    """Remote marketplace URLs must not carry secrets (kept local to skills;
    no cross-workflow import). Remote sources are disabled regardless."""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in url):
        raise ManifestError("marketplace URL must not contain control characters")
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise ManifestError("marketplace URL is not parseable") from exc
    if parsed.scheme not in {"http", "https"}:
        raise ManifestError("marketplace URL must use http or https")
    if parsed.username is not None or parsed.password is not None:
        raise ManifestError("marketplace URL must not embed credentials")


def _validate_name(name: Any) -> str:
    if not isinstance(name, str) or not _NAME.fullmatch(name) or len(name) > 64:
        raise ManifestError("name must be a lowercase module-style identifier")
    if ".." in name or name.endswith((".", "-")):
        raise ManifestError("name contains an unsafe path segment")
    return name


def _validate_description(description: Any) -> str:
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise ManifestError("description must be a non-empty string of at most 1024 characters")
    return description.strip()


def _validate_version(version: Any) -> str:
    if version is None:
        return _DEFAULT_VERSION
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise ManifestError("version must be SemVer in major.minor.patch form")
    return version


def _validate_license(license_value: Any) -> str:
    if license_value is None:
        return ""
    if not isinstance(license_value, str) or not license_value.strip() or len(license_value) > 128:
        raise ManifestError("license must be a non-empty string of at most 128 characters")
    return license_value.strip()


def _validate_str_list(value: Any, *, pattern: re.Pattern[str], limit: int, label: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > limit:
        raise ManifestError(f"{label} must be a list of at most {limit} strings")
    if any(not isinstance(item, str) or not pattern.fullmatch(item) for item in value):
        raise ManifestError(f"{label} entries must match {pattern.pattern}")
    if len(set(value)) != len(value):
        raise ManifestError(f"{label} must not contain duplicates")
    return tuple(value)


def parse_skill_md(path: str | Path) -> SkillManifest:
    """Parse YAML metadata only; the Markdown body is never executed.

    Unknown fields and YAML object tags fail closed. PyYAML's safe loader is
    required so a manifest cannot construct Python objects during discovery.
    """
    source = Path(path)
    try:
        text = source.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ManifestError("SKILL.md must be readable UTF-8") from exc
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ManifestError("SKILL.md must start with YAML frontmatter")
    try:
        end = next(index for index, line in enumerate(lines[1:], 1) if line.strip() == "---")
    except StopIteration as exc:
        raise ManifestError("SKILL.md frontmatter is not closed") from exc
    try:
        data = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError as exc:
        raise ManifestError("invalid YAML frontmatter") from exc
    if not isinstance(data, dict):
        raise ManifestError("frontmatter must be an object")
    unknown = set(data) - _ALLOWED_FIELDS
    if unknown:
        raise ManifestError("unknown frontmatter fields are not allowed")
    if not {"name", "description"} <= set(data):
        raise ManifestError("name and description are required")
    name = _validate_name(data["name"])
    description = _validate_description(data["description"])
    version = _validate_version(data.get("version"))
    license_value = _validate_license(data.get("license"))
    tags = _validate_str_list(data.get("tags"), pattern=_TAG, limit=32, label="tags")
    tools_required = _validate_str_list(data.get("tools_required"), pattern=_TOOL_NAME,
                                        limit=64, label="tools_required")
    raw_permissions = data.get("permissions", [])
    if not isinstance(raw_permissions, list):
        raise ManifestError("permissions must be a list")
    if any(not isinstance(item, str) or not _PERMISSION.fullmatch(item) for item in raw_permissions):
        raise ManifestError("permissions must be scope strings such as workspace:read")
    if len(set(raw_permissions)) != len(raw_permissions):
        raise ManifestError("permissions must not contain duplicates")
    return SkillManifest(name, version, description, tuple(sorted(raw_permissions)),
                         license_value, tags, tools_required)


def find_plugin_manifest(root: str | Path) -> Path | None:
    """Locate a Claude Code Plugin manifest (root or .claude-plugin/)."""
    base = Path(root)
    for candidate in (base / "plugin.json", base / ".claude-plugin" / "plugin.json"):
        if candidate.is_file():
            return candidate
    return None


def parse_plugin_json(path: str | Path) -> SkillManifest:
    """Validate a Claude Code Plugin spec plugin.json (spec §5.6 R8).

    name/description required; version/author/category/homepage/license
    optional. Inert path declarations (commands/agents/hooks/mcpServers/
    skills) are type-checked and ignored — never executed or followed.
    Permissions are not a plugin.json concept: the projected manifest has
    least privilege (empty); each SKILL.md declares its own permissions.
    """
    source = Path(path)
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ManifestError("plugin.json must be readable UTF-8 JSON") from exc
    if not isinstance(data, dict):
        raise ManifestError("plugin.json must be an object")
    unknown = set(data) - _PLUGIN_FIELDS - _PLUGIN_INERT_FIELDS
    if unknown:
        raise ManifestError("unknown plugin.json fields are not allowed")
    if not {"name", "description"} <= set(data):
        raise ManifestError("plugin.json requires name and description")
    for field in _PLUGIN_INERT_FIELDS:
        value = data.get(field)
        if value is None:
            continue
        if isinstance(value, str):
            continue
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            continue
        raise ManifestError(f"plugin.json {field} must be a path string or list of path strings")
    author = data.get("author")
    if author is not None:
        if isinstance(author, dict):
            if any(not isinstance(item, str) for item in author.values()):
                raise ManifestError("plugin.json author object values must be strings")
        elif not isinstance(author, str):
            raise ManifestError("plugin.json author must be a string or object")
    for field in ("category", "homepage"):
        value = data.get(field)
        if value is not None and not isinstance(value, str):
            raise ManifestError(f"plugin.json {field} must be a string")
    homepage = data.get("homepage")
    if isinstance(homepage, str) and homepage:
        _reject_url_credentials(homepage)
    return SkillManifest(
        _validate_name(data["name"]),
        _validate_version(data.get("version")),
        _validate_description(data["description"]),
        (),
        _validate_license(data.get("license")),
    )


def _marketplace_plugin(entry: Any) -> MarketplacePlugin:
    if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
        raise ManifestError("marketplace plugins entries need a name")
    name = _validate_name(entry["name"])
    description = entry.get("description", "")
    if not isinstance(description, str) or len(description) > 1024:
        raise ManifestError("marketplace plugin description must be a string of at most 1024 characters")
    source = entry.get("source")
    if isinstance(source, str):
        if source.startswith(("http://", "https://")):
            _reject_url_credentials(source)
            return MarketplacePlugin(name, "repo_url", source, description=description, installable=False)
        if (not source or source.startswith(("/", "\\")) or ".." in source.split("/")
                or "\x00" in source or "\\" in source or "://" in source):
            raise ManifestError("marketplace local source must be a safe relative subpath")
        return MarketplacePlugin(name, "local_subpath", source.removeprefix("./"),
                                 description=description, installable=True)
    if isinstance(source, dict):
        kind = source.get("source")
        if kind == "url":
            url = source.get("url")
            if not isinstance(url, str):
                raise ManifestError("marketplace url source needs a url string")
            _reject_url_credentials(url)
            return MarketplacePlugin(name, "repo_url", url, description=description, installable=False)
        if kind == "github":
            repo = source.get("repo")
            if not isinstance(repo, str) or not _REPO.fullmatch(repo):
                raise ManifestError("marketplace github source needs an owner/repo string")
            return MarketplacePlugin(name, "repo_url", f"https://github.com/{repo}",
                                     description=description, installable=False)
        if kind == "git":
            url = source.get("url")
            ref = source.get("ref")
            sha = source.get("sha")
            if not isinstance(url, str):
                raise ManifestError("marketplace git source needs a url string")
            _reject_url_credentials(url)
            if not isinstance(ref, str) or not ref or not isinstance(sha, str) or not _SHA.fullmatch(sha):
                raise ManifestError("marketplace git-subdir source must lock ref and 40-hex sha")
            path = source.get("path")
            if path is not None:
                if (not isinstance(path, str) or not path or path.startswith(("/", "\\"))
                        or ".." in path.split("/") or "\\" in path or "\x00" in path):
                    raise ManifestError("marketplace git source path must be a safe relative subpath")
            return MarketplacePlugin(name, "git_subdir", url, ref=ref, sha=sha,
                                     description=description, installable=False)
        raise ManifestError("marketplace source must be local subpath, url, github or git")
    raise ManifestError("marketplace plugin source is required")


def parse_marketplace_json(path: str | Path) -> Marketplace:
    """Validate .claude-plugin/marketplace.json (spec §5.6 R9), metadata only.

    Remote sources (repo_url / git_subdir) are reported with installable=False:
    G0 #13 disables remote modules by default this wave. Local subpaths are
    installable only through the local-Git SkillManager flow.
    """
    source = Path(path)
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ManifestError("marketplace.json must be readable UTF-8 JSON") from exc
    if not isinstance(data, dict):
        raise ManifestError("marketplace.json must be an object")
    name = data.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 128:
        raise ManifestError("marketplace.json requires a non-empty name")
    owner = data.get("owner")
    if owner is not None and not isinstance(owner, dict):
        raise ManifestError("marketplace.json owner must be an object")
    plugins = data.get("plugins")
    if not isinstance(plugins, list):
        raise ManifestError("marketplace.json requires a plugins array")
    parsed: list[MarketplacePlugin] = []
    names: set[str] = set()
    for entry in plugins:
        plugin = _marketplace_plugin(entry)
        if plugin.name in names:
            raise ManifestError("duplicate plugin name in marketplace")
        names.add(plugin.name)
        parsed.append(plugin)
    return Marketplace(name.strip(), tuple(parsed))


def validate_skill_tree(root: str | Path) -> SkillManifest:
    """Validate a local skill directory before any installation action."""
    base = Path(root)
    if base.is_symlink() or not base.is_dir():
        raise ManifestError("skill root must be a real local directory")
    return parse_skill_md(base / "SKILL.md")


def _nested_candidates(skills_dir: Path) -> list[Path]:
    """skills/<sub>/SKILL.md and skills/<group>/<name>/SKILL.md (R7)."""
    found: list[Path] = []
    if not skills_dir.is_dir() or skills_dir.is_symlink():
        return found
    for sub in sorted(skills_dir.iterdir(), key=lambda item: item.name):
        if not sub.is_dir() or sub.is_symlink() or sub.name.lower() in _EXCLUDED_DIRS:
            continue
        if (sub / "SKILL.md").is_file():
            found.append(sub)
            continue
        for subsub in sorted(sub.iterdir(), key=lambda item: item.name):
            if (subsub.is_dir() and not subsub.is_symlink()
                    and subsub.name.lower() not in _EXCLUDED_DIRS
                    and (subsub / "SKILL.md").is_file()):
                found.append(subsub)
    return found


def discover_skills(root: str | Path) -> list[DiscoveredSkill]:
    """Discover skills in Atlas and Claude Code Plugin layouts (spec R7).

    Recognized: root SKILL.md; direct child skill directories (legacy Atlas
    form, invalid children fail closed); plugin layouts with plugin.json or
    a skills/ directory — outermost <name>/SKILL.md plus skills/<sub>/ and
    skills/<group>/<name>/ nested forms, registered as <plugin>/<skill>.
    tests/examples/templates directories never count. Duplicate names are
    errors rather than silently disappearing from the management plane.
    """
    base = Path(root)
    if base.is_symlink() or not base.is_dir():
        raise ManifestError("discovery root must be a real local directory")
    if (base / "SKILL.md").is_file():
        candidates: list[tuple[Path, str | None]] = [(base, None)]
    else:
        plugin_json = find_plugin_manifest(base)
        skills_dir = base / "skills"
        direct = sorted(
            (item for item in base.iterdir()
             if item.is_dir() and not item.is_symlink()
             and item.name.lower() not in _EXCLUDED_DIRS and (item / "SKILL.md").is_file()),
            key=lambda item: item.name,
        )
        if plugin_json is not None or (skills_dir.is_dir() and not direct):
            namespace = base.name
            if plugin_json is not None:
                namespace = parse_plugin_json(plugin_json).name
            candidates = [(item, namespace) for item in direct]
            candidates.extend((item, namespace) for item in _nested_candidates(skills_dir))
            if not candidates:
                raise ManifestError("no SKILL.md was registered from this source")
        else:
            candidates = [(item, None) for item in sorted(
                (item for item in base.iterdir() if item.is_dir()), key=lambda item: item.name)]
    found: list[DiscoveredSkill] = []
    names: set[str] = set()
    for candidate, namespace in candidates:
        manifest = validate_skill_tree(candidate)
        if manifest.name in names:
            raise ManifestError("duplicate skill name in discovery set")
        names.add(manifest.name)
        found.append(DiscoveredSkill(manifest, candidate.resolve(), namespace))
    return found
