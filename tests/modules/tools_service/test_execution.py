"""End-to-end tool execution over the real ArtifactService (synthetic temp storage)."""
from __future__ import annotations

import asyncio
import threading
import time

import pytest

from services.artifacts.models import ArtifactError
from services.tools.legacy import LegacyAdapter, legacy_projection
from services.tools.models import ToolCall, ToolError, result_for
from services.tools.registry import ToolRegistry
from services.tools.service import ToolService
from tests.modules.tools_service.conftest import (RUN_ID, WORKSPACE_ID, approve_pending, make_call,
                                          user_principal)


def seed(artifacts, path: str, content: bytes = b"hello\nworld\n") -> dict:
    return artifacts.put_bytes(WORKSPACE_ID, path, content, run_id=RUN_ID)


class RecordingAdapter(LegacyAdapter):
    def __init__(self, *args, delay: float = 0.0, **kwargs):
        super().__init__(*args, **kwargs)
        self.seen_timeouts: list[int] = []
        self.delay = delay

    def execute(self, call, spec, *, timeout_ms, cancel_event):
        self.seen_timeouts.append(timeout_ms)
        self._cancelled(cancel_event)
        if self.delay:
            deadline = time.monotonic() + self.delay
            while time.monotonic() < deadline:
                if cancel_event.is_set():
                    raise ToolError("CANCELLED", "tool call was cancelled", legacy_text="ERROR: 工具调用已取消")
                time.sleep(0.02)
        return result_for(call, status="succeeded", output={"ok": True}, text="OK")


@pytest.mark.asyncio
async def test_write_file_creates_artifact_and_workspace_file(service, artifacts, validate_schema):
    result = await service.execute(make_call("write_file", {"path": "notes/a.txt", "content": "你好"}))
    assert result.status == "succeeded"
    assert result.text == "OK: 已写入 notes/a.txt（2 字符）"
    assert result.effect == {"outcome": "committed", "retry_safe": False}
    assert len(result.artifacts) == 1
    validate_schema(result.artifacts[0], "artifact-ref")
    validate_schema(result.output["file"], "workspace-file")
    assert result.output["file"]["revision"] == 1
    assert artifacts.read_file(WORKSPACE_ID, "notes/a.txt")["content"] == "你好".encode("utf-8")


@pytest.mark.asyncio
async def test_write_file_never_overwrites_unconditionally(service, artifacts):
    seed(artifacts, "a.txt")
    result = await service.execute(make_call("write_file", {"path": "a.txt", "content": "覆盖"}))
    assert result.status == "failed"
    assert result.error["code"] == "REVISION_CONFLICT"
    assert result.text.startswith("ERROR:")
    assert artifacts.read_file(WORKSPACE_ID, "a.txt")["content"] == b"hello\nworld\n"


@pytest.mark.asyncio
async def test_write_file_with_if_match_bumps_revision(service, artifacts):
    etag = seed(artifacts, "a.txt")["file"]["etag"]
    result = await service.execute(make_call("write_file", {"path": "a.txt", "content": "v2", "if_match": etag}))
    assert result.status == "succeeded"
    assert result.output["file"]["revision"] == 2
    assert result.output["file"]["etag"] != etag
    stale = await service.execute(make_call("write_file", {"path": "a.txt", "content": "v3", "if_match": etag}))
    assert stale.error["code"] == "REVISION_CONFLICT"


@pytest.mark.asyncio
async def test_write_file_if_none_match_star_is_create_only(service, artifacts):
    first = await service.execute(make_call("write_file", {"path": "once.txt", "content": "1", "if_none_match": "*"}))
    assert first.status == "succeeded"
    second = await service.execute(make_call("write_file", {"path": "once.txt", "content": "2", "if_none_match": "*"}))
    assert second.error["code"] == "REVISION_CONFLICT"


@pytest.mark.asyncio
async def test_read_file_legacy_line_number_projection(service, artifacts):
    seed(artifacts, "lines.txt", b"alpha\nbeta\ngamma\n")
    result = await service.execute(make_call("read_file", {"path": "lines.txt", "start": 2, "lines": 1}))
    assert result.status == "succeeded"
    assert result.text == "    2| beta"
    assert result.output["content"] == "    2| beta"
    assert result.output["revision"] == 1
    assert len(result.output["sha256"]) == 64
    assert result.effect == {"outcome": "none", "retry_safe": True}


@pytest.mark.asyncio
async def test_read_file_empty_and_missing_and_escaping(service, artifacts):
    seed(artifacts, "empty.txt", b"")
    empty = await service.execute(make_call("read_file", {"path": "empty.txt"}))
    assert empty.text == "(空文件)"
    missing = await service.execute(make_call("read_file", {"path": "nope.txt"}))
    assert missing.status == "failed"
    assert missing.error["code"] == "NOT_FOUND"
    assert missing.text == "ERROR: 文件或目录不存在"
    escape = await service.execute(make_call("read_file", {"path": "../outside.txt"}))
    assert escape.status == "failed"
    assert escape.error["code"] == "FORBIDDEN"
    assert escape.text == "ERROR: 路径越界（仅允许 workspace 内）"


@pytest.mark.asyncio
async def test_read_file_rejects_oversized_legacy_reads(service, artifacts):
    seed(artifacts, "big.bin", b"x" * (256 * 1024 + 1))
    result = await service.execute(make_call("read_file", {"path": "big.bin"}))
    assert result.status == "failed"
    assert result.error["code"] == "FILE_TOO_LARGE"


@pytest.mark.asyncio
async def test_edit_file_v1_and_legacy_parameter_names(service, artifacts):
    etag = seed(artifacts, "code.py", b"def old():\n    pass\n")["file"]["etag"]
    v1 = await service.execute(make_call("edit_file", {"path": "code.py", "old_string": "old",
                                                       "new_string": "new", "if_match": etag}))
    assert v1.status == "succeeded", v1.to_dict()
    assert v1.output["replacements"] == 1
    etag2 = v1.output["file"]["etag"]
    legacy = await service.execute(make_call("edit_file", {"path": "code.py", "old": "new",
                                                           "new": "legacy", "if_match": etag2}))
    assert legacy.status == "succeeded"
    assert artifacts.read_file(WORKSPACE_ID, "code.py")["content"] == b"def legacy():\n    pass\n"


@pytest.mark.asyncio
async def test_edit_file_pair_validation(service, artifacts):
    etag = seed(artifacts, "e.txt", b"aaa")["file"]["etag"]
    with pytest.raises(ToolError) as mixed:
        await service.execute(make_call("edit_file", {"path": "e.txt", "old_string": "a",
                                                      "new": "b", "if_match": etag}))
    assert mixed.value.code == "VALIDATION_FAILED"
    with pytest.raises(ToolError) as missing:
        await service.execute(make_call("edit_file", {"path": "e.txt", "if_match": etag}))
    assert missing.value.code == "VALIDATION_FAILED"
    with pytest.raises(ToolError) as half:
        await service.execute(make_call("edit_file", {"path": "e.txt", "old_string": "a", "if_match": etag}))
    assert half.value.code == "VALIDATION_FAILED"


@pytest.mark.asyncio
async def test_edit_file_unique_match_rules(service, artifacts):
    etag = seed(artifacts, "dup.txt", b"cat\ncat\n")["file"]["etag"]
    ambiguous = await service.execute(make_call("edit_file", {"path": "dup.txt", "old_string": "cat",
                                                              "new_string": "dog", "if_match": etag}))
    assert ambiguous.error["code"] == "EDIT_NOT_UNIQUE"
    assert ambiguous.error["details"]["matches"] == 2
    assert "2 次" in ambiguous.text
    replaced = await service.execute(make_call("edit_file", {"path": "dup.txt", "old_string": "cat",
                                                             "new_string": "dog", "replace_all": True, "if_match": etag}))
    assert replaced.status == "succeeded"
    assert replaced.output["replacements"] == 2
    etag2 = replaced.output["file"]["etag"]
    no_match = await service.execute(make_call("edit_file", {"path": "dup.txt", "old_string": "bird",
                                                             "new_string": "x", "if_match": etag2}))
    assert no_match.error["code"] == "EDIT_NO_MATCH"


@pytest.mark.asyncio
async def test_list_dir_structured_entries_and_cursor(service, artifacts):
    for index in range(5):
        seed(artifacts, f"dir/f{index}.txt", b"x")
    page = await service.execute(make_call("list_dir", {"path": "dir", "max_entries": 2}))
    assert page.status == "succeeded"
    assert len(page.output["entries"]) == 2
    assert page.output["next_cursor"] == "2"
    assert page.output["truncated"] is True
    rest = await service.execute(make_call("list_dir", {"path": "dir", "max_entries": 2,
                                                        "cursor": page.output["next_cursor"]}))
    assert len(rest.output["entries"]) == 2
    last = await service.execute(make_call("list_dir", {"path": "dir", "max_entries": 2, "cursor": "4"}))
    assert len(last.output["entries"]) == 1
    assert last.output["next_cursor"] is None
    assert last.text.count("\n") == 0


@pytest.mark.asyncio
async def test_make_dir_recursive_and_idempotent(service, artifacts):
    first = await service.execute(make_call("make_dir", {"path": "deep/nested/dir"}))
    assert first.status == "succeeded"
    assert first.text == "OK: 目录就绪 deep/nested/dir"
    second = await service.execute(make_call("make_dir", {"path": "deep/nested/dir"}))
    assert second.status == "succeeded"
    assert second.output["revision"] == first.output["revision"]


@pytest.mark.asyncio
async def test_delete_path_root_forbidden_and_etag_required(service, artifacts):
    root_call = make_call("delete_path", {"path": ".", "if_match": '"1-x"'})
    root_ref = await approve_pending(service, await service.execute(root_call))
    root = await service.execute(make_call("delete_path", {"path": ".", "if_match": '"1-x"'},
                                           approval_ref=root_ref))
    assert root.error["code"] == "FORBIDDEN"
    etag = seed(artifacts, "d.txt")["file"]["etag"]
    wrong_call = make_call("delete_path", {"path": "d.txt", "if_match": '"1-wrong"'})
    wrong_ref = await approve_pending(service, await service.execute(wrong_call))
    wrong = await service.execute(make_call("delete_path", {"path": "d.txt", "if_match": '"1-wrong"'},
                                            approval_ref=wrong_ref))
    assert wrong.error["code"] == "REVISION_CONFLICT"


@pytest.mark.asyncio
async def test_delete_path_with_approval_creates_tombstone(service, artifacts):
    etag = seed(artifacts, "gone.txt")["file"]["etag"]
    call = make_call("delete_path", {"path": "gone.txt", "if_match": etag})
    ref = await approve_pending(service, await service.execute(call))
    result = await service.execute(make_call("delete_path", {"path": "gone.txt", "if_match": etag},
                                             approval_ref=ref))
    assert result.status == "succeeded"
    assert result.text == "OK: 已删除文件 gone.txt"
    assert result.output["deleted"] is True
    assert result.output["revision"] == 2
    recreated = artifacts.put_bytes(WORKSPACE_ID, "gone.txt", b"back", run_id=RUN_ID)
    assert recreated["file"]["revision"] == 3


@pytest.mark.asyncio
async def test_move_path_file_and_directory(service, artifacts):
    seed(artifacts, "src.txt", b"move me")
    moved = await service.execute(make_call("move_path", {"src": "src.txt", "dst": "dst.txt"}))
    assert moved.status == "succeeded"
    assert moved.text == "OK: src.txt -> dst.txt"
    assert len(moved.artifacts) == 1
    assert artifacts.read_file(WORKSPACE_ID, "dst.txt")["content"] == b"move me"
    seed(artifacts, "tree/a.txt", b"a")
    seed(artifacts, "tree/sub/b.txt", b"b")
    tree = await service.execute(make_call("move_path", {"src": "tree", "dst": "tree2"}))
    assert tree.status == "succeeded"
    assert tree.output["moved_paths"] == 4
    assert artifacts.read_file(WORKSPACE_ID, "tree2/sub/b.txt")["content"] == b"b"


@pytest.mark.asyncio
async def test_move_path_conflicts_and_nesting(service, artifacts):
    seed(artifacts, "m1.txt")
    seed(artifacts, "m2.txt")
    conflict = await service.execute(make_call("move_path", {"src": "m1.txt", "dst": "m2.txt"}))
    assert conflict.error["code"] == "REVISION_CONFLICT"
    nested = await service.execute(make_call("move_path", {"src": "m1.txt", "dst": "m1.txt/child"}))
    assert nested.error["code"] == "VALIDATION_FAILED"


@pytest.mark.asyncio
async def test_copy_path_directory_returns_artifacts(service, artifacts):
    seed(artifacts, "orig/a.txt", b"a")
    seed(artifacts, "orig/b.txt", b"bb")
    copied = await service.execute(make_call("copy_path", {"src": "orig", "dst": "clone"}))
    assert copied.status == "succeeded"
    assert copied.output["copied_paths"] == 3
    assert len(copied.artifacts) == 2
    assert artifacts.read_file(WORKSPACE_ID, "clone/b.txt")["content"] == b"bb"
    assert artifacts.read_file(WORKSPACE_ID, "orig/a.txt")["content"] == b"a"
    again = await service.execute(make_call("copy_path", {"src": "orig", "dst": "clone"}))
    assert again.error["code"] == "REVISION_CONFLICT"


@pytest.mark.asyncio
async def test_search_files_structured_hits_and_limit(service, artifacts):
    seed(artifacts, "s1.txt", b"needle one\nplain\nneedle two\n")
    seed(artifacts, "s2.txt", b"needle three\n")
    found = await service.execute(make_call("search_files", {"pattern": "needle", "max_hits": 2}))
    assert found.status == "succeeded"
    assert len(found.output["hits"]) == 2
    assert found.output["truncated"] is True
    assert found.text.startswith("s1.txt:1: needle one")
    none = await service.execute(make_call("search_files", {"pattern": "absent-pattern"}))
    assert none.text == "(无匹配)"
    invalid = await service.execute(make_call("search_files", {"pattern": "(unclosed"}))
    assert invalid.error["code"] == "VALIDATION_FAILED"


@pytest.mark.asyncio
async def test_search_files_catastrophic_regex_times_out_in_isolation(service, artifacts):
    seed(artifacts, "evil.txt", b"a" * 48 + b"c\n")
    result = await service.execute(make_call("search_files", {"pattern": r"(a+)+b", "timeout_ms": 400}))
    assert result.status == "failed"
    assert result.error["code"] == "REGEX_TIMEOUT"


@pytest.mark.asyncio
async def test_system_info_omits_sensitive_host_data(service, validate_schema):
    result = await service.execute(make_call("system_info", {}))
    assert result.status == "succeeded"
    assert result.output["processes"] == "omitted"
    assert result.output["host_paths"] == "omitted"
    assert "processes: omitted" in result.text
    validate_schema(result.to_dict(), "tool-result")


@pytest.mark.asyncio
async def test_read_document_parses_office_and_pdf_in_sandbox(service, artifacts, sandbox, validate_schema):
    if sandbox.status()["backend"] == "UNAVAILABLE":
        pytest.skip("no process execution backend on this host")
    from services.documents.generators import generate_docx, generate_pdf, generate_xlsx
    brief = {"title": "合成简报", "summary": "合成摘要内容"}
    cases = {
        "brief.docx": (generate_docx(brief, {}), "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        "brief.xlsx": (generate_xlsx({}), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        "brief.pdf": (generate_pdf(brief, {}), "application/pdf"),
        "plain.txt": ("纯文本内容\n第二行".encode("utf-8"), "text/plain"),
    }
    for path, (data, media) in cases.items():
        artifacts.put_bytes(WORKSPACE_ID, path, data, run_id=RUN_ID, media_type=media)
        result = await service.execute(make_call("read_document", {"path": path, "max_chars": 5000}))
        assert result.status == "succeeded", (path, result.to_dict())
        assert result.output["content"]
        assert result.output["file"]["path"] == path
        assert len(result.artifacts) == 1
        validate_schema(result.artifacts[0], "artifact-ref")
        assert result.artifacts[0]["sha256"] == result.output["file"]["sha256"]
    artifacts.put_bytes(WORKSPACE_ID, "plain.xyz", b"data", run_id=RUN_ID)
    unsupported = await service.execute(make_call("read_document", {"path": "plain.xyz"}))
    assert unsupported.error["code"] == "UNSUPPORTED_MEDIA_TYPE"


@pytest.mark.asyncio
async def test_read_document_truncation_is_structured(service, artifacts, sandbox):
    if sandbox.status()["backend"] == "UNAVAILABLE":
        pytest.skip("no process execution backend on this host")
    artifacts.put_bytes(WORKSPACE_ID, "long.txt", ("行" * 3000).encode("utf-8"), run_id=RUN_ID)
    result = await service.execute(make_call("read_document", {"path": "long.txt", "max_chars": 100}))
    assert result.status == "succeeded"
    assert result.output["truncated"] is True
    assert result.output["original_chars"] == 3000
    assert result.truncation is not None
    assert result.truncation["next_cursor"] == "100"


@pytest.mark.asyncio
async def test_scope_enforcement(service, artifacts):
    seed(artifacts, "scoped.txt")
    readonly = user_principal(["tools:execute", "artifacts:read"])
    with pytest.raises(ToolError) as denied:
        await service.execute(make_call("write_file", {"path": "scoped.txt", "content": "x"},
                                        principal=readonly))
    assert denied.value.code == "FORBIDDEN"
    assert "artifacts:write" in denied.value.details["required"]
    no_execute = user_principal(["artifacts:read"])
    with pytest.raises(ToolError) as denied2:
        await service.execute(make_call("read_file", {"path": "scoped.txt"}, principal=no_execute))
    assert denied2.value.code == "FORBIDDEN"


@pytest.mark.asyncio
async def test_argument_validation_is_structured(service, artifacts):
    seed(artifacts, "v.txt")
    with pytest.raises(ToolError) as unknown:
        await service.execute(make_call("read_file", {"path": "v.txt", "bogus": 1}))
    assert unknown.value.code == "VALIDATION_FAILED"
    assert "bogus" in unknown.value.details["unknown"]
    with pytest.raises(ToolError) as missing:
        await service.execute(make_call("write_file", {"path": "v.txt"}))
    assert missing.value.code == "VALIDATION_FAILED"
    with pytest.raises(ToolError) as wrong_type:
        await service.execute(make_call("read_file", {"path": "v.txt", "lines": "many"}))
    assert wrong_type.value.code == "VALIDATION_FAILED"
    with pytest.raises(ToolError) as out_of_range:
        await service.execute(make_call("read_file", {"path": "v.txt", "lines": 0}))
    assert out_of_range.value.code == "VALIDATION_FAILED"


@pytest.mark.asyncio
async def test_unknown_tool_is_not_found(service):
    with pytest.raises(ToolError) as caught:
        await service.execute(make_call("no_such_tool", {}))
    assert caught.value.code == "NOT_FOUND"


@pytest.mark.asyncio
async def test_past_deadline_fails_fast_without_side_effects(service, artifacts):
    call = make_call("write_file", {"path": "deadline.txt", "content": "x"})
    expired = ToolCall.from_dict({**call.to_dict(), "deadline_at": "2020-01-01T00:00:00Z"})
    result = await service.execute(expired)
    assert result.status == "failed"
    assert result.error["code"] == "DEADLINE_EXCEEDED"
    assert result.effect["outcome"] == "none"
    with pytest.raises(ArtifactError):
        artifacts.read_file(WORKSPACE_ID, "deadline.txt")


@pytest.mark.asyncio
async def test_effective_timeout_is_min_of_call_spec_and_deadline(artifacts, sandbox):
    adapter = RecordingAdapter(artifacts, sandbox)
    service = ToolService(adapter, ToolRegistry())
    call = make_call("read_file", {"path": "x.txt"}, timeout_ms=900000)
    tight = ToolCall.from_dict({**call.to_dict(), "timeout_ms": 900000,
                                "deadline_at": _in_ms(4000)})
    await service.execute(tight)
    assert 2500 <= adapter.seen_timeouts[0] <= 4000
    capped = make_call("read_file", {"path": "x.txt"}, timeout_ms=900000)
    await service.execute(capped)
    assert adapter.seen_timeouts[1] <= 30000


def _in_ms(milliseconds: int) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) + timedelta(milliseconds=milliseconds)).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


@pytest.mark.asyncio
async def test_service_timeout_marks_side_effecting_call_indeterminate(artifacts, sandbox):
    adapter = RecordingAdapter(artifacts, sandbox, delay=5.0)
    service = ToolService(adapter, ToolRegistry())
    call = make_call("write_file", {"path": "slow.txt", "content": "x"}, timeout_ms=300)
    result = await service.execute(call)
    assert result.status == "indeterminate"
    assert result.error["code"] == "DEADLINE_EXCEEDED"
    assert result.effect == {"outcome": "unknown", "retry_safe": False}
    assert "禁止盲重放" in result.text


@pytest.mark.asyncio
async def test_service_timeout_read_only_is_failed_none(artifacts, sandbox):
    adapter = RecordingAdapter(artifacts, sandbox, delay=5.0)
    service = ToolService(adapter, ToolRegistry())
    call = make_call("read_file", {"path": "slow.txt"}, timeout_ms=300)
    result = await service.execute(call)
    assert result.status == "failed"
    assert result.effect == {"outcome": "none", "retry_safe": True}


@pytest.mark.asyncio
async def test_cancel_api_stops_running_call(artifacts, sandbox):
    adapter = RecordingAdapter(artifacts, sandbox, delay=10.0)
    service = ToolService(adapter, ToolRegistry())
    call = make_call("write_file", {"path": "cancel.txt", "content": "x"}, timeout_ms=15000)
    task = asyncio.create_task(service.execute(call))
    await asyncio.sleep(0.15)
    status = await service.cancel(call.call_id)
    assert status["cancel_requested"] is True
    result = await task
    assert result.status == "cancelled"
    assert result.error["code"] == "CANCELLED"
    repeated = await service.cancel(call.call_id)
    assert repeated["finished"] is True
    with pytest.raises(ToolError) as caught:
        await service.cancel("call_00000000-0000-7000-8000-000000000000")
    assert caught.value.code == "NOT_FOUND"


@pytest.mark.asyncio
async def test_cancel_before_start_never_executes(artifacts, sandbox):
    adapter = RecordingAdapter(artifacts, sandbox)
    call = make_call("system_info", {})
    cancelled_event = threading.Event()
    cancelled_event.set()
    with pytest.raises(ToolError) as caught:
        await asyncio.to_thread(adapter.execute, call, ToolRegistry().get("system_info"),
                                timeout_ms=1000, cancel_event=cancelled_event)
    assert caught.value.code == "CANCELLED"


def test_legacy_projection_truncates_at_three_thousand_chars():
    call = make_call("system_info", {})
    result = result_for(call, status="succeeded", text="字" * 5000)
    projected = legacy_projection(result)
    assert len(projected) <= 3000
    assert projected.endswith("...[截断]")
    short = result_for(call, status="succeeded", text="短文本")
    assert legacy_projection(short) == "短文本"


@pytest.mark.asyncio
async def test_execute_legacy_projection_shape(service, artifacts):
    seed(artifacts, "legacy.txt", b"legacy content\n")
    payload = await service.execute_legacy("read_file", {"path": "legacy.txt"},
                                           workspace_id=WORKSPACE_ID, run_id=RUN_ID,
                                           principal=user_principal())
    assert payload["name"] == "read_file"
    assert isinstance(payload["result"], str)
    assert payload["result"] == "    1| legacy content"
    assert payload["status"] == "succeeded"
    assert payload["call_id"].startswith("call_")
    assert payload["error"] is None
