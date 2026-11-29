"""In-process legacy executors behind ToolCall/ToolResult, not a second public API."""
from __future__ import annotations

import base64
import json
import os
import platform
import shutil
import threading
from pathlib import PurePosixPath
from typing import Any, Callable, Optional

from services.artifacts.service import ArtifactService
from services.tools.document_parser import PARSER_PROGRAM
from services.tools.models import ToolCall, ToolError, ToolResult, ToolSpec, result_for
from services.tools.sandbox import NOT_SANDBOXED, ProcessSandbox, SandboxResult

MAX_LEGACY_FILE_BYTES = 256 * 1024
MAX_LEGACY_TEXT = 16 * 1024


def _clip(text: str, limit: int = MAX_LEGACY_TEXT) -> tuple[str, Optional[dict[str, Any]]]:
    if len(text) <= limit:
        return text, None
    suffix = f"\n...[截断，共 {len(text)} 字符]"
    projected = text[:limit] + suffix
    return projected, {"original_bytes": len(text.encode("utf-8")),
                       "returned_bytes": len(text[:limit].encode("utf-8")), "next_cursor": str(limit)}


def legacy_projection(result: ToolResult, max_chars: int = 3000) -> str:
    text = result.text or ""
    if len(text) <= max_chars:
        return text
    suffix = "\n...[截断]"
    return text[:max(0, max_chars - len(suffix))] + suffix


def validate_arguments(spec: ToolSpec, arguments: dict[str, Any]) -> None:
    schema = spec.input_schema
    properties = schema["properties"]
    unknown = set(arguments) - set(properties)
    missing = set(schema["required"]) - set(arguments)
    if unknown or missing:
        raise ToolError("VALIDATION_FAILED", "tool arguments do not match the input schema",
                        details={"unknown": sorted(unknown), "missing": sorted(missing)})
    for name, value in arguments.items():
        rules = properties[name]
        expected = rules.get("type")
        types = expected if isinstance(expected, list) else [expected]
        valid = True
        if "string" in types and isinstance(value, str):
            valid = True
        elif "integer" in types and isinstance(value, int) and not isinstance(value, bool):
            valid = True
        elif "boolean" in types and isinstance(value, bool):
            valid = True
        elif "null" in types and value is None:
            valid = True
        elif not set(types) & {"string", "integer", "boolean", "null"}:
            valid = True
        else:
            valid = False
        if not valid:
            raise ToolError("VALIDATION_FAILED", f"argument has the wrong type: {name}")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in rules and value < rules["minimum"] or "maximum" in rules and value > rules["maximum"]:
                raise ToolError("VALIDATION_FAILED", f"argument is outside its allowed range: {name}")
        if isinstance(value, str) and "minLength" in rules and len(value) < rules["minLength"]:
            raise ToolError("VALIDATION_FAILED", f"argument is too short: {name}")
        if "enum" in rules and value not in rules["enum"]:
            raise ToolError("VALIDATION_FAILED", f"argument is not an allowed value: {name}")
    _validate_alias_pairs(properties, arguments)


def _validate_alias_pairs(properties: dict[str, Any], arguments: dict[str, Any]) -> None:
    """edit_file accepts v1 old_string/new_string and legacy old/new, never a mix.

    compatibility.md #3 maps legacy `old,new` onto v1 `old_string,new_string`; both
    spellings stay accepted so the gateway legacy adapter keeps working, but one
    complete pair is required and conflicting pairs are rejected.
    """
    if "old_string" not in properties or "old" not in properties:
        return
    v1_present = [name for name in ("old_string", "new_string") if name in arguments]
    legacy_present = [name for name in ("old", "new") if name in arguments]
    if v1_present and legacy_present:
        raise ToolError("VALIDATION_FAILED", "use either old_string/new_string or legacy old/new, not both")
    if v1_present and len(v1_present) != 2:
        raise ToolError("VALIDATION_FAILED", "old_string and new_string must be provided together")
    if legacy_present and len(legacy_present) != 2:
        raise ToolError("VALIDATION_FAILED", "legacy old and new must be provided together")
    if not v1_present and not legacy_present:
        raise ToolError("VALIDATION_FAILED", "edit requires old_string/new_string (or legacy old/new)")


def edit_strings(arguments: dict[str, Any]) -> tuple[str, str]:
    if "old_string" in arguments:
        return arguments["old_string"], arguments["new_string"]
    return arguments["old"], arguments["new"]


class LegacyAdapter:
    def __init__(self, artifacts: ArtifactService, sandbox: Optional[ProcessSandbox] = None, *,
                 memory_save: Optional[Callable[..., Any]] = None,
                 memory_search: Optional[Callable[..., Any]] = None,
                 fetch_url: Optional[Callable[..., Any]] = None,
                 web_search: Optional[Callable[..., Any]] = None):
        self.artifacts = artifacts
        self.sandbox = sandbox or ProcessSandbox()
        self._memory_save = memory_save
        self._memory_search = memory_search
        self._fetch_url = fetch_url
        self._web_search = web_search

    @staticmethod
    def _cancelled(cancel_event: threading.Event) -> None:
        if cancel_event.is_set():
            raise ToolError("CANCELLED", "tool call was cancelled", legacy_text="ERROR: 工具调用已取消")

    def _process_result(self, call: ToolCall, result: SandboxResult, *, python: bool,
                        timeout_ms: int = 20000) -> ToolResult:
        command_kind = "Python" if python else "命令"
        if result.cancelled:
            return result_for(call, status="cancelled", output=result.to_dict(), text="ERROR: 工具调用已取消",
                              error=ToolError("CANCELLED", "process tree was cancelled"), effect_outcome="unknown")
        if result.timed_out:
            seconds = max(1, timeout_ms // 1000)
            return result_for(call, status="indeterminate", output=result.to_dict(),
                              text=f"ERROR: {command_kind}超时（>{seconds}s）",
                              error=ToolError("DEADLINE_EXCEEDED", "process exceeded its deadline and was killed",
                                              retryable=False), effect_outcome="unknown")
        warning = "NOT_SANDBOXED: Windows development fallback; no security isolation\n" \
            if result.sandbox == NOT_SANDBOXED else ""
        raw = f"exit={result.exit_code}\n--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
        text, truncation = _clip(warning + raw)
        if result.output_truncated and truncation is None:
            truncation = {"original_bytes": result.original_output_bytes,
                          "returned_bytes": result.returned_output_bytes, "next_cursor": None}
        return result_for(call, status="succeeded", output=result.to_dict(), text=text,
                          effect_outcome="committed", retry_safe=False, truncation=truncation)

    def _document(self, call: ToolCall, timeout_ms: int, cancel_event: threading.Event) -> ToolResult:
        args = call.arguments
        max_chars = args.get("max_chars", 6000)
        source = self.artifacts.read_file(call.workspace_id, args["path"])
        suffix = PurePosixPath(args["path"]).suffix.lower()
        payload = json.dumps({"data": base64.b64encode(source["content"]).decode("ascii"),
                              "suffix": suffix, "max_chars": max_chars}).encode("utf-8")
        parsed = self.sandbox.run_python(PARSER_PROGRAM,
                                         workspace=self.artifacts.executor_workspace(call.workspace_id),
                                         timeout_ms=timeout_ms, cancel_event=cancel_event, stdin_data=payload)
        if parsed.cancelled:
            return result_for(call, status="cancelled", text="ERROR: 工具调用已取消",
                              error=ToolError("CANCELLED", "document parser was cancelled"), retry_safe=True)
        if parsed.timed_out:
            return result_for(call, status="failed", output={"sandbox": parsed.sandbox},
                              error=ToolError("DEADLINE_EXCEEDED", "document parser exceeded its deadline"),
                              text="ERROR: 文档解析超时", retry_safe=True)
        try:
            value = json.loads(parsed.stdout)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ToolError("PARSER_FAILED", "document parser returned no valid structured result") from None
        if parsed.exit_code != 0 or "parser_error" in value:
            reason = value.get("parser_error", "process")
            if reason.startswith("missing:"):
                dependency = reason.split(":", 1)[1]
                raise ToolError("DEPENDENCY_UNAVAILABLE", f"document parser dependency is unavailable: {dependency}",
                                legacy_text=f"ERROR: 缺依赖 {dependency}")
            if reason == "unsupported":
                raise ToolError("UNSUPPORTED_MEDIA_TYPE", f"unsupported document type: {suffix}",
                                legacy_text=f"ERROR: 不支持的文档类型 {suffix}（支持 pdf/docx/xlsx/纯文本）")
            raise ToolError("PARSER_FAILED", "document bytes could not be parsed")
        content = value["content"]
        warning = "NOT_SANDBOXED: Windows development fallback; no security isolation\n" \
            if parsed.sandbox == NOT_SANDBOXED else ""
        text, text_truncation = _clip(warning + content)
        truncation = text_truncation
        if value["truncated"] and truncation is None:
            truncation = {"original_bytes": len(content.encode("utf-8")),
                          "returned_bytes": len(content[:max_chars].encode("utf-8")), "next_cursor": str(max_chars)}
        output = {"content": content, "original_chars": value["original_chars"],
                  "truncated": value["truncated"], "metadata": value["metadata"],
                  "sandbox": parsed.sandbox, "file": source["file"]}
        return result_for(call, status="succeeded", output=output, text=text, artifacts=[source["artifact"]],
                          truncation=truncation, retry_safe=True)

    def _injected(self, call: ToolCall, callback: Optional[Callable[..., Any]], *,
                  effect_outcome: str, retry_safe: bool, **arguments: Any) -> ToolResult:
        if callback is None:
            raise ToolError("NOT_IMPLEMENTED", f"{call.tool['name']} requires its owner service to be wired",
                            legacy_text=f"ERROR: {call.tool['name']} 下游服务未接线（NOT_IMPLEMENTED）")
        try:
            value = callback(workspace_id=call.workspace_id, run_id=call.run_id,
                             principal=call.principal, **arguments)
        except ToolError:
            raise
        except Exception:
            # A transport failure after dispatch cannot prove the owner did not commit
            # the write; report unknown so the run stops automatic replay (G0 #6).
            ambiguous = "unknown" if effect_outcome == "committed" else "none"
            raise ToolError("UPSTREAM_UNAVAILABLE", f"{call.tool['name']} owner request failed",
                            retryable=True, effect_outcome=ambiguous) from None
        if isinstance(value, str):
            output, text, artifacts = {"content": value}, value, []
        elif isinstance(value, dict):
            output = value.get("output", value)
            text = value.get("text") or json.dumps(output, ensure_ascii=False)
            artifacts = value.get("artifacts", [])
        else:
            raise ToolError("UPSTREAM_INVALID_RESPONSE", f"{call.tool['name']} owner returned an invalid result")
        text, truncation = _clip(text)
        return result_for(call, status="succeeded", output=output, text=text, artifacts=artifacts,
                          effect_outcome=effect_outcome, retry_safe=retry_safe, truncation=truncation)

    def execute(self, call: ToolCall, spec: ToolSpec, *, timeout_ms: int,
                cancel_event: threading.Event) -> ToolResult:
        validate_arguments(spec, call.arguments)
        self._cancelled(cancel_event)
        name = spec.name
        args = call.arguments
        workspace_id = call.workspace_id
        run_id = call.run_id
        if name == "read_file":
            source = self.artifacts.read_file(workspace_id, args["path"])
            if source["file"]["size_bytes"] > MAX_LEGACY_FILE_BYTES:
                raise ToolError("FILE_TOO_LARGE", "legacy read_file is limited to 256 KiB; use read_document or ranged reads",
                                legacy_text=f"ERROR: 文件过大（>{MAX_LEGACY_FILE_BYTES} 字节），改用 read_document 或 run_shell 分片")
            start, lines = args.get("start", 1), args.get("lines", 200)
            text_lines = source["content"].decode("utf-8", errors="replace").splitlines()
            chunk = text_lines[start - 1:start - 1 + lines]
            content = "\n".join(f"{index + start:5d}| {line}" for index, line in enumerate(chunk)) or "(空文件)"
            text, truncation = _clip(content)
            return result_for(call, status="succeeded", output={"content": content,
                              "revision": source["file"]["revision"], "sha256": source["file"]["sha256"],
                              "file": source["file"]}, text=text, truncation=truncation, retry_safe=True)
        if name == "write_file":
            written = self.artifacts.put_bytes(workspace_id, args["path"], args["content"].encode("utf-8"),
                                               run_id=run_id, if_match=args.get("if_match"),
                                               if_none_match=args.get("if_none_match"), media_type="text/plain")
            text = f"OK: 已写入 {written['file']['path']}（{len(args['content'])} 字符）"
            return result_for(call, status="succeeded", output=written, text=text,
                              artifacts=[written["artifact"]], effect_outcome="committed")
        if name == "edit_file":
            old_string, new_string = edit_strings(args)
            edited = self.artifacts.edit_text(workspace_id, args["path"], old_string, new_string,
                                              replace_all=args.get("replace_all", False), run_id=run_id,
                                              if_match=args["if_match"])
            text = f"OK: 替换 {edited['replacements']} 处，文件 {edited['file']['path']}"
            return result_for(call, status="succeeded", output=edited, text=text,
                              artifacts=[edited["artifact"]], effect_outcome="committed")
        if name == "list_dir":
            listing = self.artifacts.list_directory(workspace_id, args.get("path", "."),
                                                    max_entries=args.get("max_entries", 200),
                                                    cursor=args.get("cursor"))
            rows = [f"{'d' if entry['kind'] == 'directory' else '-'} {entry['name']}" +
                    ("" if entry["kind"] == "directory" else f"  {entry['size_bytes']}B")
                    for entry in listing["entries"]]
            text, truncation = _clip("\n".join(rows) or "(空目录)")
            return result_for(call, status="succeeded", output=listing, text=text,
                              truncation=truncation, retry_safe=True)
        if name == "make_dir":
            directory = self.artifacts.make_directory(workspace_id, args["path"], run_id=run_id)
            return result_for(call, status="succeeded", output=directory,
                              text=f"OK: 目录就绪 {directory['path']}", effect_outcome="committed")
        if name == "delete_path":
            current = self.artifacts.stat_path(workspace_id, args["path"])
            deleted = self.artifacts.delete_path(workspace_id, args["path"], run_id=run_id,
                                                 if_match=args["if_match"])
            kind = "目录" if current.get("kind") == "directory" else "文件"
            return result_for(call, status="succeeded", output=deleted,
                              text=f"OK: 已删除{kind} {deleted['path']}", effect_outcome="committed")
        if name == "move_path":
            moved = self.artifacts.move_path(workspace_id, args["src"], args["dst"], run_id=run_id,
                                             if_match=args.get("if_match"),
                                             if_none_match=args.get("if_none_match", "*"))
            return result_for(call, status="succeeded", output=moved, artifacts=moved["artifacts"],
                              text=f"OK: {moved['src']} -> {moved['dst']}", effect_outcome="committed")
        if name == "copy_path":
            copied = self.artifacts.copy_path(workspace_id, args["src"], args["dst"], run_id=run_id,
                                              if_none_match=args.get("if_none_match", "*"))
            return result_for(call, status="succeeded", output=copied, artifacts=copied["artifacts"],
                              text=f"OK: 已复制到 {copied['dst']}", effect_outcome="committed")
        if name == "search_files":
            found = self.artifacts.search_files(workspace_id, args["pattern"], args.get("path", "."),
                                                max_hits=args.get("max_hits", 30),
                                                timeout_ms=min(timeout_ms, args.get("timeout_ms", timeout_ms)))
            content = "\n".join(f"{hit['path']}:{hit['line']}: {hit['text']}" for hit in found["hits"]) or "(无匹配)"
            text, truncation = _clip(content)
            return result_for(call, status="succeeded", output=found, text=text,
                              truncation=truncation, retry_safe=True)
        if name in ("run_shell", "run_python"):
            workspace = self.artifacts.executor_workspace(workspace_id)
            if name == "run_shell":
                result = self.sandbox.run_shell(args["command"], workspace=workspace,
                                                timeout_ms=timeout_ms, cancel_event=cancel_event)
            else:
                result = self.sandbox.run_python(args["code"], workspace=workspace,
                                                 timeout_ms=timeout_ms, cancel_event=cancel_event)
            return self._process_result(call, result, python=name == "run_python", timeout_ms=timeout_ms)
        if name == "read_document":
            return self._document(call, timeout_ms, cancel_event)
        if name == "system_info":
            disk = shutil.disk_usage(self.artifacts.executor_workspace(workspace_id))
            output = {"system": platform.system(), "release": platform.release(), "machine": platform.machine(),
                      "cpu_count": os.cpu_count(), "python_version": platform.python_version(),
                      "disk_total_bytes": disk.total, "disk_free_bytes": disk.free,
                      "processes": "omitted", "host_paths": "omitted"}
            text = "\n".join([f"uname: {output['system']} {output['release']} {output['machine']}",
                              f"cpu count: {output['cpu_count']}",
                              f"disk: total={disk.total} free={disk.free}", "processes: omitted"])
            return result_for(call, status="succeeded", output=output, text=text, retry_safe=True)
        if name == "fetch_url":
            return self._injected(call, self._fetch_url, effect_outcome="none", retry_safe=True,
                                  url=args["url"], max_chars=args.get("max_chars", 4000))
        if name == "web_search":
            return self._injected(call, self._web_search, effect_outcome="none", retry_safe=True,
                                  query=args["query"], max_results=args.get("max_results", 5))
        if name == "memory_save":
            return self._injected(call, self._memory_save, effect_outcome="committed", retry_safe=False,
                                  text=args["text"], kind=args.get("kind", "fact"))
        if name == "memory_search":
            return self._injected(call, self._memory_search, effect_outcome="none", retry_safe=True,
                                  query=args["query"], limit=args.get("limit", 5))
        raise ToolError("NOT_IMPLEMENTED", f"legacy executor is not wired: {name}")
