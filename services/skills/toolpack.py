"""Static validation of the skill tool-exposure contract (spec §5.6 R1/R2).

tools.py must expose top-level ``def <tool_name>(...)`` functions plus a
top-level ``get_tools()``; class-based exposure is rejected because the
framework resolves functions with ``getattr(module, func_name)`` and cannot
see class methods. Every skill.json ``tools`` entry must carry a ``function``
field naming one of those top-level defs, otherwise the model never sees the
tool. Validation is AST/JSON only: skill code is never imported or executed
here, and ``get_tools()`` return-value evaluation stays with the tools owner
at load time (documented deferred boundary).
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
import re
from typing import Any

from services.skills.errors import ManifestError

_FUNCTION_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MAX_TOOLS_PY_BYTES = 1024 * 1024


def parse_skill_json(data: Any) -> list[dict[str, str]]:
    """Validate a skill.json tool manifest (R2: function field mandatory)."""
    if isinstance(data, (str, Path)):
        try:
            data = json.loads(Path(data).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise ManifestError("skill.json must be readable UTF-8 JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("tools"), list):
        raise ManifestError("skill.json must contain a tools array")
    declarations: list[dict[str, str]] = []
    seen: set[str] = set()
    for entry in data["tools"]:
        if not isinstance(entry, dict):
            raise ManifestError("skill.json tools entries must be objects")
        name, function = entry.get("name"), entry.get("function")
        if not isinstance(name, str) or not name:
            raise ManifestError("skill.json tool name must be a non-empty string")
        if not isinstance(function, str) or not _FUNCTION_NAME.fullmatch(function):
            raise ManifestError("skill.json tools entries must declare a top-level function name")
        description = entry.get("description", "")
        if not isinstance(description, str):
            raise ManifestError("skill.json tool description must be a string")
        if name in seen:
            raise ManifestError("skill.json declares duplicate tool names")
        seen.add(name)
        declarations.append({"name": name, "function": function, "description": description})
    return declarations


def top_level_functions(tools_py: str | Path) -> set[str]:
    """AST-only inspection of top-level synchronous defs (no import/execution).

    Async defs are excluded: the framework calls tool functions synchronously
    and a coroutine would never produce the required dict result.
    """
    source = Path(tools_py)
    try:
        data = source.read_bytes()
    except OSError as exc:
        raise ManifestError("tools.py must be readable") from exc
    if len(data) > _MAX_TOOLS_PY_BYTES:
        raise ManifestError("tools.py exceeds the size limit")
    try:
        tree = ast.parse(data.decode("utf-8"), filename=str(source))
    except (SyntaxError, ValueError, UnicodeError) as exc:
        raise ManifestError("tools.py must be valid UTF-8 Python") from exc
    return {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}


def validate_toolpack(skill_dir: str | Path) -> list[dict[str, str]]:
    """Cross-check skill.json declarations against tools.py top-level defs."""
    base = Path(skill_dir)
    if base.is_symlink() or not base.is_dir():
        raise ManifestError("toolpack root must be a real local directory")
    declarations = parse_skill_json(base / "skill.json")
    functions = top_level_functions(base / "tools.py")
    if "get_tools" not in functions:
        raise ManifestError("tools.py must define a top-level get_tools() function")
    for entry in declarations:
        if entry["function"] not in functions:
            raise ManifestError(
                "skill.json function is not a top-level def in tools.py; class methods are not supported")
    return declarations
