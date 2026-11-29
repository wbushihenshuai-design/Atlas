"""Idempotency, replay, recovery and outcome-unknown rules (contracts/README.md)."""
from __future__ import annotations

import asyncio

import pytest

from services.tools.legacy import LegacyAdapter
from services.tools.models import ToolCall, ToolError
from services.tools.registry import ToolRegistry
from services.tools.service import ToolService
from tests.modules.tools_service.conftest import RUN_ID, WORKSPACE_ID, make_call, user_principal


class CountingMemory:
    def __init__(self, fail: bool = False):
        self.calls: list[dict] = []
        self.fail = fail

    def __call__(self, *, workspace_id, run_id, principal, text, kind):
        self.calls.append({"workspace_id": workspace_id, "run_id": run_id, "text": text, "kind": kind})
        if self.fail:
            raise ConnectionError("synthetic transport failure after dispatch")
        return {"output": {"saved": True, "kind": kind}, "text": f"OK: 已记住（{kind}）：{text[:120]}"}


@pytest.fixture
def memory():
    return CountingMemory()


@pytest.fixture
def memory_service(artifacts, sandbox, memory):
    adapter = LegacyAdapter(artifacts, sandbox, memory_save=memory, memory_search=memory)
    return ToolService(adapter, ToolRegistry())


def save_call(text: str = "合成记忆", key: str | None = None, attempt: int = 1) -> ToolCall:
    return make_call("memory_save", {"text": text, "kind": "fact"},
                     idempotency_key=key, attempt=attempt)


@pytest.mark.asyncio
async def test_same_key_same_fingerprint_replays_first_result(memory_service, memory):
    call = save_call(key="stable-key-0001")
    first = await memory_service.execute(call)
    assert first.status == "succeeded"
    assert first.replayed is False
    assert first.effect == {"outcome": "committed", "retry_safe": False}
    replay = await memory_service.execute(call)
    assert replay.replayed is True
    assert replay.call_id == first.call_id
    assert replay.output == first.output
    assert len(memory.calls) == 1


@pytest.mark.asyncio
async def test_same_key_different_fingerprint_is_rejected(memory_service, memory):
    first = await memory_service.execute(save_call("甲", key="stable-key-0002"))
    assert first.status == "succeeded"
    second = await memory_service.execute(save_call("乙", key="stable-key-0002"))
    assert second.status == "failed"
    assert second.error["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert len(memory.calls) == 1


@pytest.mark.asyncio
async def test_retry_attempt_without_prior_record_is_outcome_unknown(memory_service, memory):
    result = await memory_service.execute(save_call(key="unknown-key-0001", attempt=2))
    assert result.status == "indeterminate"
    assert result.error["code"] == "TOOL_OUTCOME_UNKNOWN"
    assert result.effect == {"outcome": "unknown", "retry_safe": False}
    assert memory.calls == []


@pytest.mark.asyncio
async def test_recovery_retry_with_prior_record_replays(memory_service, memory):
    call = save_call(key="recovery-key-0001")
    first = await memory_service.execute(call)
    recovery = ToolCall.create(name="memory_save", arguments=call.arguments, workspace_id=WORKSPACE_ID,
                               run_id=RUN_ID, principal=user_principal(),
                               idempotency_key="recovery-key-0001", attempt=2)
    result = await memory_service.execute(recovery)
    assert result.replayed is True
    assert result.call_id == first.call_id
    assert len(memory.calls) == 1


@pytest.mark.asyncio
async def test_call_id_collision_with_different_payload_conflicts(memory_service, memory):
    first = save_call("甲")
    await memory_service.execute(first)
    clash = ToolCall.from_dict({**first.to_dict(), "arguments": {"text": "乙", "kind": "fact"},
                                "idempotency_key": "another-key-0001"})
    result = await memory_service.execute(clash)
    assert result.status == "failed"
    assert result.error["code"] == "CONFLICT"
    assert len(memory.calls) == 1


@pytest.mark.asyncio
async def test_concurrent_same_key_executes_once(memory_service, memory):
    calls = [save_call("并发", key="concurrent-key-0001") for _ in range(4)]
    results = await asyncio.gather(*(memory_service.execute(call) for call in calls))
    assert len(memory.calls) == 1
    assert sum(1 for result in results if not result.replayed) == 1
    assert all(result.status == "succeeded" for result in results)
    assert len({result.call_id for result in results}) == 1


@pytest.mark.asyncio
async def test_different_keys_execute_independently(memory_service, memory):
    await memory_service.execute(save_call("一", key="independent-key-0001"))
    await memory_service.execute(save_call("二", key="independent-key-0002"))
    assert len(memory.calls) == 2


@pytest.mark.asyncio
async def test_ambiguous_downstream_failure_is_unknown_not_none(artifacts, sandbox):
    memory = CountingMemory(fail=True)
    adapter = LegacyAdapter(artifacts, sandbox, memory_save=memory)
    service = ToolService(adapter, ToolRegistry())
    result = await service.execute(save_call())
    assert result.status == "indeterminate"
    assert result.error["code"] == "UPSTREAM_UNAVAILABLE"
    assert result.effect == {"outcome": "unknown", "retry_safe": False}


@pytest.mark.asyncio
async def test_read_only_downstream_failure_stays_failed_none(artifacts, sandbox):
    def broken_search(**kwargs):
        raise ConnectionError("synthetic")
    adapter = LegacyAdapter(artifacts, sandbox, memory_search=broken_search)
    service = ToolService(adapter, ToolRegistry())
    result = await service.execute(make_call("memory_search", {"query": "合成"}))
    assert result.status == "failed"
    assert result.error["code"] == "UPSTREAM_UNAVAILABLE"
    assert result.error["retryable"] is True
    assert result.effect == {"outcome": "none", "retry_safe": True}


@pytest.mark.asyncio
async def test_idempotency_scope_is_per_principal_and_workspace(artifacts, sandbox, memory):
    adapter = LegacyAdapter(artifacts, sandbox, memory_save=memory)
    service = ToolService(adapter, ToolRegistry())
    other_workspace = "ws_019b0000-0000-7000-8000-0000000000fe"
    await service.execute(save_call("主", key="scoped-key-00001"))
    await service.execute(make_call("memory_save", {"text": "主", "kind": "fact"},
                                    workspace_id=other_workspace, idempotency_key="scoped-key-00001"))
    assert len(memory.calls) == 2


@pytest.mark.asyncio
async def test_unwired_downstream_is_structured_not_implemented(memory_service):
    result = await memory_service.execute(make_call("fetch_url", {"url": "https://example.invalid/"}))
    assert result.status == "failed"
    assert result.error["code"] == "NOT_IMPLEMENTED"
    assert result.text.startswith("ERROR:")
    assert result.effect["outcome"] == "none"


@pytest.mark.asyncio
async def test_get_call_returns_running_then_final(memory_service, memory):
    call = save_call()
    task = asyncio.create_task(memory_service.execute(call))
    await asyncio.sleep(0)
    running = memory_service.get(call.call_id)
    assert running["status"] in ("running", "succeeded")
    await task
    final = memory_service.get(call.call_id)
    assert final["status"] == "succeeded"
    assert final["call_id"] == call.call_id
    with pytest.raises(ToolError) as caught:
        memory_service.get("call_00000000-0000-7000-8000-000000000000")
    assert caught.value.code == "NOT_FOUND"
