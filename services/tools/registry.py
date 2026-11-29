"""The 17 legacy tool names projected onto executable ToolSpec policies."""
from __future__ import annotations

from typing import Any

from services.tools.models import ToolError, ToolSpec


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False,
            "properties": properties, "required": required or []}


def _spec(name: str, description: str, owner: str, risk: str, idempotency: str,
          scope: str, workspace: str, properties: dict[str, Any], required: list[str] | None = None,
          *, approval: str = "never", default: int = 10000, maximum: int = 30000) -> ToolSpec:
    return ToolSpec(
        name=name, version="1.0.0", owner=owner, description=description,
        input_schema=_schema(properties, required), output_schema={"type": "object"},
        risk=risk, idempotency=idempotency, timeout_ms={"default": default, "maximum": maximum},
        permissions={"required_scopes": [scope] if scope else [], "workspace": workspace},
        approval=approval, legacy={"name": name, "string_result": True},
    )


def build_specs() -> list[ToolSpec]:
    path = {"path": {"type": "string"}}
    etag = {"if_match": {"type": "string"}, "if_none_match": {"type": "string", "enum": ["*"]}}
    return [
        _spec("read_file", "读取 workspace 内文本文件（带行号）", "artifacts", "read", "idempotent",
              "artifacts:read", "read", {**path, "start": {"type": "integer", "minimum": 1},
              "lines": {"type": "integer", "minimum": 1, "maximum": 2000}}, ["path"]),
        _spec("write_file", "写入/覆盖 workspace 内文本文件", "artifacts", "write", "conditional",
              "artifacts:write", "write", {**path, "content": {"type": "string"}, **etag},
              ["path", "content"], approval="policy"),
        _spec("edit_file", "把文件里的某段原文替换成新内容（逐字匹配，适合精确改代码）", "artifacts",
              "write", "conditional", "artifacts:write", "write",
              {**path, "old_string": {"type": "string", "minLength": 1}, "new_string": {"type": "string"},
               "old": {"type": "string", "minLength": 1}, "new": {"type": "string"},
               "replace_all": {"type": "boolean"}, "if_match": {"type": "string"}},
              ["path", "if_match"], approval="policy"),
        _spec("list_dir", "列出 workspace 内目录", "artifacts", "read", "idempotent",
              "artifacts:read", "read", {**path, "cursor": {"type": ["string", "null"]},
              "max_entries": {"type": "integer", "minimum": 1, "maximum": 1000}}),
        _spec("make_dir", "创建目录", "artifacts", "write", "idempotent", "artifacts:write", "write",
              path, ["path"], approval="policy"),
        _spec("delete_path", "删除 workspace 内的文件或目录（不可恢复）", "artifacts", "destructive",
              "non_idempotent", "artifacts:write", "write", {**path, "if_match": {"type": "string"}},
              ["path", "if_match"], approval="always"),
        _spec("move_path", "移动/重命名文件或目录", "artifacts", "destructive", "non_idempotent",
              "artifacts:write", "write", {"src": {"type": "string"}, "dst": {"type": "string"},
              "if_match": {"type": "string"}, "if_none_match": {"type": "string", "enum": ["*"]}},
              ["src", "dst"], approval="policy"),
        _spec("copy_path", "复制文件或目录", "artifacts", "write", "conditional", "artifacts:write", "write",
              {"src": {"type": "string"}, "dst": {"type": "string"},
               "if_none_match": {"type": "string", "enum": ["*"]}}, ["src", "dst"], approval="policy"),
        _spec("search_files", "在 workspace 内按正则搜索（隔离进程 + 超时）", "artifacts", "read",
              "idempotent", "artifacts:read", "read", {"pattern": {"type": "string", "minLength": 1},
              **path, "max_hits": {"type": "integer", "minimum": 1, "maximum": 1000},
              "timeout_ms": {"type": "integer", "minimum": 1, "maximum": 30000}}, ["pattern"]),
        _spec("run_shell", "在隔离 workspace 内执行 shell 命令（20s 超时 + 危险命令拦截）", "tools",
              "privileged", "non_idempotent", "", "write", {"command": {"type": "string", "minLength": 1}},
              ["command"], approval="always", default=20000, maximum=60000),
        _spec("run_python", "用受控 Python 执行代码（20s 超时 + 资源限额）", "tools", "privileged",
              "non_idempotent", "", "write", {"code": {"type": "string", "minLength": 1}},
              ["code"], approval="always", default=20000, maximum=60000),
        _spec("fetch_url", "抓取网页并抽取正文（由 web 服务执行 SSRF 与大小政策）", "web", "read",
              "idempotent", "web:read", "none", {"url": {"type": "string"},
              "max_chars": {"type": "integer", "minimum": 1, "maximum": 100000}}, ["url"],
              default=25000),
        _spec("web_search", "网络搜索（由 web 服务选择供应商）", "web", "read", "idempotent",
              "web:read", "none", {"query": {"type": "string", "minLength": 1},
              "max_results": {"type": "integer", "minimum": 1, "maximum": 20}}, ["query"], default=25000),
        _spec("read_document", "读取 pdf/docx/xlsx/纯文本 的内容（隔离解析）", "artifacts", "read",
              "idempotent", "artifacts:read", "read", {**path,
              "max_chars": {"type": "integer", "minimum": 1, "maximum": 100000}}, ["path"]),
        _spec("system_info", "查看允许公开的主机概况（不返回进程或宿主路径）", "tools", "read",
              "idempotent", "", "none", {}),
        _spec("memory_save", "把值得长期记住的事写入记忆", "memory", "write", "conditional",
              "memory:write", "none", {"text": {"type": "string", "minLength": 1},
              "kind": {"type": "string", "minLength": 1}}, ["text"], approval="policy"),
        _spec("memory_search", "按关键词检索长期记忆", "memory", "read", "idempotent",
              "memory:read", "none", {"query": {"type": "string", "minLength": 1},
              "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, ["query"]),
    ]


class ToolRegistry:
    def __init__(self, specs: list[ToolSpec] | None = None):
        self._specs = {}
        for spec in specs or build_specs():
            key = (spec.name, spec.version.split(".", 1)[0])
            if key in self._specs:
                raise ValueError(f"duplicate tool name+major: {spec.name}")
            self._specs[key] = spec

    def get(self, name: str, version: str = "1.0.0") -> ToolSpec:
        try:
            spec = self._specs[(name, version.split(".", 1)[0])]
        except KeyError:
            raise ToolError("NOT_FOUND", f"tool is not registered: {name}") from None
        if spec.version != version:
            raise ToolError("NOT_FOUND", f"tool version is not registered: {name}@{version}")
        return spec

    def list(self) -> list[dict[str, Any]]:
        return [spec.to_dict() for spec in self._specs.values()]

    def legacy_list(self) -> list[dict[str, str]]:
        return [{"name": spec.name, "description": spec.description} for spec in self._specs.values()]

    def openai_list(self) -> list[dict[str, Any]]:
        return [{"type": "function", "function": {"name": spec.name, "description": spec.description,
                "parameters": spec.input_schema}} for spec in self._specs.values()]
