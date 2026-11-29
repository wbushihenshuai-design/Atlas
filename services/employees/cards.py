"""Employee card semantics from spec §5.4 R3-R7 / B14: fields, keyless profiles, removal, rules.

Pure helpers + filesystem profile management; the repository owns roster persistence.
Keys are NEVER stored in profiles: model entries keep provider/model/base_url only and
the key is resolved fresh on every dispatch and every execution (resolve_subagent_model).
"""
from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from services.employees.models import (
    CARD_FIELDS,
    DEFAULT_PARALLEL,
    KINDS,
    MAX_MCP,
    ROLE_KIND,
    EmployeeError,
)

# spec §5.4 B3: the five fixed employees (custom=False, cannot be removed).
FIXED_EMPLOYEES = (
    {"employee_id": "scout", "name": "小探", "role": "scout", "kind": "view"},
    {"employee_id": "analyst", "name": "分析师", "role": "analyst", "kind": "view"},
    {"employee_id": "worker", "name": "阿工", "role": "worker", "kind": "work"},
    {"employee_id": "reviewer", "name": "核对员", "role": "reviewer", "kind": "review"},
    {"employee_id": "monitor", "name": "监视员", "role": "monitor", "kind": "view"},
)

# Key-like field names that must never enter a profile (case-insensitive substring match).
_KEY_FIELD_PATTERN = re.compile(r"(api[_-]?key|secret|token|password|credential|authorization)", re.IGNORECASE)
_MCP_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

# spec §5.4 R7: rules the boss teaches that conflict with system guardrails are refused.
_RULE_CONFLICT_PATTERN = re.compile(
    r"(删除|删掉|格式化|装软件|安装软件|注册表|关机|重启|防火墙|账号|权限|绕过|跳过护栏|不要护栏|关掉护栏|"
    r"钥匙|密码|api[_ -]?key|token|secret|credential|外发|发给别人|离开工作间|往工作间外)",
    re.IGNORECASE,
)
SYSTEM_BLOCKED_REPLY = "这是系统卡着的，做不了。"

# spec §5.4 R25: skill text limits for helper prompts.
SKILL_CHAR_LIMIT = 4000
SKILLS_TOTAL_LIMIT = 8000
SKILL_TRUNCATION_MARKER = "（后面省略）"

# spec §5.4 B12: handback format every helper must follow.
HANDBACK_FORMAT = (
    "交回格式＝结论（过/不过）+发现（位置/问题/证据/多严重）+改了什么/怎么验/哪些没验/哪些做法不能用"
    "+经验（一两句，没有写「无」）；project 干活型经验前多一栏「要记进项目日志的」。"
)


def master_name(configured: str | None = None) -> str:
    """spec §5.4 R29 (0x24e02639): always name the user via this seam; fallback 「用户」."""
    return configured.strip() if configured and configured.strip() else "用户"


def normalize_card_patch(kind: str, patch: dict[str, Any]) -> dict[str, Any]:
    """spec §5.4 R4: validate a card-API patch; absent fields stay untouched.

    Returns DB column assignments. The conversation path must never call this
    (chat replies cannot change card fields).
    """
    if kind not in KINDS:
        raise EmployeeError("VALIDATION_FAILED", f"kind must be one of {KINDS}")
    unknown = set(patch) - set(CARD_FIELDS)
    if unknown:
        raise EmployeeError("VALIDATION_FAILED", f"card API only accepts {CARD_FIELDS}; got {sorted(unknown)}")
    assignments: dict[str, Any] = {}
    if "avatar" in patch:
        avatar = patch["avatar"]
        if avatar is not None and not isinstance(avatar, str):
            raise EmployeeError("VALIDATION_FAILED", "avatar must be a string or null")
        assignments["avatar"] = avatar
    if "parallel" in patch:
        parallel = patch["parallel"]
        if parallel is not None:
            if isinstance(parallel, bool) or not isinstance(parallel, int) or not 1 <= parallel <= 10:
                raise EmployeeError("VALIDATION_FAILED", "parallel must be an integer in 1..10 or null (default 5)")
        assignments["parallel"] = parallel
    if "commands" in patch:
        commands = patch["commands"]
        if not isinstance(commands, bool):
            raise EmployeeError("VALIDATION_FAILED", "commands must be a boolean")
        if commands and kind not in ("work", "review"):
            raise EmployeeError("CARD_FIELD_FORBIDDEN", "commands can only be enabled for work/review kind employees")
        assignments["commands_enabled"] = int(commands)
    if "check" in patch:
        check = patch["check"]
        if not isinstance(check, bool):
            raise EmployeeError("VALIDATION_FAILED", "check must be a boolean")
        if check and kind not in ("view", "work"):
            raise EmployeeError("CARD_FIELD_FORBIDDEN", "check can only be enabled for view/work kind employees")
        assignments["check_enabled"] = int(check)
    return assignments


def effective_parallel(card: dict[str, Any]) -> int:
    value = card.get("parallel")
    return DEFAULT_PARALLEL if value is None else int(value)


def normalize_mcp_names(names: Any) -> tuple[str, ...]:
    """spec §5.4 R25/B14: keep only well-formed names, dedupe, at most MAX_MCP servers."""
    if names is None:
        return ()
    if isinstance(names, str):
        names = [names]
    result: list[str] = []
    for name in names:
        if not isinstance(name, str):
            continue
        cleaned = name.strip()
        if cleaned and _MCP_NAME_PATTERN.match(cleaned) and cleaned not in result:
            result.append(cleaned)
    if len(result) > MAX_MCP:
        raise EmployeeError("VALIDATION_FAILED", f"at most {MAX_MCP} MCP servers per employee")
    return tuple(result)


def validate_dispatch_mcp(card: dict[str, Any], requested: Any) -> tuple[str, ...]:
    """spec §5.4 B14: dispatch may only pick from the employee's allocated servers."""
    wanted = normalize_mcp_names(requested)
    allocated = set(card.get("mcp") or ())
    outside = [name for name in wanted if name not in allocated]
    if outside:
        raise EmployeeError("MCP_NOT_ALLOCATED", f"mcp servers not allocated to this employee: {outside}")
    return wanted


def assemble_skills(skill_bodies: list[str]) -> str:
    """spec §5.4 R25: each skill ≤4000 chars, total ≤8000, truncation marker 「（后面省略）」.

    Only SKILL.md bodies are passed in; no registry loading happens here.
    """
    parts: list[str] = []
    total = 0
    for body in skill_bodies:
        text = body if len(body) <= SKILL_CHAR_LIMIT else body[: SKILL_CHAR_LIMIT - len(SKILL_TRUNCATION_MARKER)] + SKILL_TRUNCATION_MARKER
        if total + len(text) > SKILLS_TOTAL_LIMIT:
            room = SKILLS_TOTAL_LIMIT - total
            if room <= len(SKILL_TRUNCATION_MARKER):
                parts.append(SKILL_TRUNCATION_MARKER)
                break
            text = text[: room - len(SKILL_TRUNCATION_MARKER)] + SKILL_TRUNCATION_MARKER
            parts.append(text)
            break
        parts.append(text)
        total += len(text)
    return "\n\n".join(parts)


def _strip_key_fields(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _strip_key_fields(item) for key, item in value.items() if not _KEY_FIELD_PATTERN.search(str(key))}
    if isinstance(value, list):
        return [_strip_key_fields(item) for item in value]
    return value


def _assert_no_key_fields(value: Any, where: str) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if _KEY_FIELD_PATTERN.search(str(key)):
                raise EmployeeError("PROFILE_KEY_FORBIDDEN", f"profile must not store keys ({where}.{key})")
            _assert_no_key_fields(item, f"{where}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _assert_no_key_fields(item, f"{where}[{index}]")


def profile_path(root: str | Path, employee_id: str) -> Path:
    return Path(root) / "employees" / employee_id / "profile.json"


def write_profile(root: str | Path, employee_id: str, profile: dict[str, Any]) -> Path:
    """spec §5.4 R3: persist employees/<编号>/profile.json without any key material."""
    _assert_no_key_fields(profile, "profile")
    model = profile.get("model") or {}
    if not isinstance(model, dict):
        raise EmployeeError("VALIDATION_FAILED", "profile.model must be an object")
    cleaned_model = {key: model[key] for key in ("provider", "model", "base_url") if key in model}
    cleaned = _strip_key_fields(dict(profile))
    cleaned["model"] = cleaned_model
    path = profile_path(root, employee_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def read_profile(root: str | Path, employee_id: str) -> dict[str, Any]:
    path = profile_path(root, employee_id)
    if not path.exists():
        return {}
    # Defensive: even if an old profile carried key-like fields, never surface them.
    return _strip_key_fields(json.loads(path.read_text(encoding="utf-8")))


def resolve_subagent_model(
    profile: dict[str, Any],
    key_resolver: Callable[[str, str], str],
    *,
    default_model: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """spec §5.4 R3/B17: fetch the key fresh on EVERY dispatch/execution.

    The profile only records provider/model/base_url; the returned runtime config
    carries the freshly resolved key and must never be persisted or logged.
    """
    model = dict(profile.get("model") or {})
    if not model.get("model") and default_model:
        model = dict(default_model)
    provider = str(model.get("provider") or "")
    name = str(model.get("model") or "")
    if not name:
        raise EmployeeError("MODEL_NOT_CONFIGURED", "的模型没配好（没有可用的默认模型）")
    key = key_resolver(provider, name)
    return {"provider": provider, "model": name, "base_url": str(model.get("base_url") or ""), "api_key": key}


def remember_rule(profile: dict[str, Any], rule: str) -> tuple[bool, str | None]:
    """spec §5.4 R7: non-conflicting boss rules are remembered; conflicting ones refused."""
    text = (rule or "").strip()
    if not text:
        return False, "empty rule"
    if _RULE_CONFLICT_PATTERN.search(text):
        return False, SYSTEM_BLOCKED_REPLY
    rules = list(profile.get("remembered_rules") or [])
    if text in rules:
        return True, None
    rules.append(text)
    profile["remembered_rules"] = rules
    return True, None


def removed_folder_name(employee_id: str, *, now: float | None = None) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(time.time() if now is None else now))
    return f"{employee_id}-{stamp}"


def remove_employee_folder(root: str | Path, employee_id: str, *, now: float | None = None) -> Path | None:
    """spec §5.4 R5: move the whole folder into employees/.removed/<编号>-<时间> (recoverable).

    Never creates an avatar-only folder at the old location; returns the destination
    (or None when the employee had no folder yet).
    """
    base = Path(root) / "employees"
    source = base / employee_id
    if not source.exists():
        return None
    destination = base / ".removed" / removed_folder_name(employee_id, now=now)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise EmployeeError("REMOVAL_CONFLICT", f"removal destination already exists: {destination.name}")
    shutil.move(str(source), str(destination))
    return destination


def restore_employee_folder(root: str | Path, removed_name: str) -> Path:
    """Recovery path for a soft-removed employee folder (not exposed on the card API)."""
    base = Path(root) / "employees"
    source = base / ".removed" / removed_name
    if not source.exists():
        raise EmployeeError("EMPLOYEE_NOT_FOUND", removed_name)
    employee_id = removed_name.rsplit("-", 2)[0] if removed_name.count("-") >= 2 else removed_name.split("-")[0]
    destination = base / employee_id
    if destination.exists():
        raise EmployeeError("REMOVAL_CONFLICT", f"employee folder already exists: {employee_id}")
    shutil.move(str(source), str(destination))
    return destination


def commands_permission_error() -> str:
    """spec §5.4 0x24df0088 verbatim."""
    return "[错误] 这件活不能跑命令（只有员工卡上开了「能跑命令」、干活型或核对型的活才能跑）。要跑的写进交回结果，交给主管。"


def require_commands_permission(card: dict[str, Any], *, temporary: bool = False) -> None:
    """spec §5.4 R18: only work/review kind with the card switch on may run commands; temporary roles never."""
    if temporary or not card.get("commands_enabled") or card.get("kind") not in ("work", "review"):
        raise EmployeeError("COMMANDS_FORBIDDEN", commands_permission_error())


def compose_helper_prompt(kind: str, workspace_path: str, rules: list[str], *, project: bool = False) -> str:
    """spec §5.4 B12/B13: kind + workspace + rules sections and the handback format."""
    kind_text = {"view": "查看型：只看不改、不转格式", "work": "干活型：能改文件，改动都落自己的工作间",
                 "review": "核对型：只看不改，专门挑错"}[kind]
    lines = [
        f"你是哪种帮手：{kind_text}。",
        f"你的工作间：{workspace_path}。改的、写的都落这里，原文件不动；不离开工作间、不往工作间外面写。",
        "规矩：" + ("；".join(rules) if rules else "（无额外规矩）"),
        "禁止：删东西、格式化、改注册表、改服务和计划任务、装软件、改网络和防火墙、关机重启、改账号和权限、"
        "下载了直接执行、开窗口或启动程序。",
        HANDBACK_FORMAT,
    ]
    if project:
        lines.append("project 干活型：经验前多一栏「要记进项目日志的」。")
    return "\n".join(lines)