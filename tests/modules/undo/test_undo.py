"""UndoLog core: record/undo/redo round-trip, idempotency, isolation, bounding.

Everything is synthetic: contract-shaped identifiers and an in-memory fake target
state. No real employees, artifacts, credentials or network endpoints.
"""
from __future__ import annotations

import re
from datetime import datetime

import pytest

from services.undo import UndoEntry, UndoError, UndoLog

WORKSPACE_ID = "ws_019b0000-0000-7000-8000-000000000002"
OTHER_WORKSPACE_ID = "ws_019b0000-0000-7000-8000-0000000000ff"
THIRD_WORKSPACE_ID = "ws_019b0000-0000-7000-8000-0000000000aa"
RUN_ID = "run_019b0000-0000-7000-8000-000000000003"
UNKNOWN_ACTION_ID = "undo_00000000-0000-7000-8000-000000000000"
ACTION_ID_PATTERN = re.compile(r"^undo_[0-9a-f-]{36}$")
DTO_KEYS = {"action_id", "workspace_id", "run_id", "kind", "target", "before", "after",
            "applied_at", "undone"}


def make_entry(**overrides) -> UndoEntry:
    fields = dict(workspace_id=WORKSPACE_ID, run_id=RUN_ID, kind="employee.update",
                  target="employees/e1", before={"name": "old"}, after={"name": "new"})
    fields.update(overrides)
    return UndoEntry(**fields)


@pytest.fixture
def log() -> UndoLog:
    return UndoLog()


@pytest.fixture
def state() -> dict:
    """Fake target state AFTER the reversible action was applied."""
    return {"name": "new"}


def reversible(log: UndoLog, state: dict, **overrides):
    """Record an entry whose inverse/forward mutate the fake target state."""
    calls = {"inverse": 0, "forward": 0}

    def inverse(entry: UndoEntry) -> None:
        calls["inverse"] += 1
        state.update(entry.before)

    def forward(entry: UndoEntry) -> None:
        calls["forward"] += 1
        state.update(entry.after)

    action_id = log.record(make_entry(**overrides), inverse=inverse, forward=forward)
    return action_id, calls


def test_record_stamps_identity_time_and_dto_shape(log):
    action_id = log.record(make_entry())
    assert ACTION_ID_PATTERN.fullmatch(action_id)
    rows = log.list(WORKSPACE_ID)
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == DTO_KEYS
    assert row["action_id"] == action_id
    assert row["workspace_id"] == WORKSPACE_ID
    assert row["run_id"] == RUN_ID
    assert row["kind"] == "employee.update"
    assert row["target"] == "employees/e1"
    assert row["before"] == {"name": "old"}
    assert row["after"] == {"name": "new"}
    assert row["undone"] is False
    assert row["applied_at"].endswith("Z")
    assert datetime.fromisoformat(row["applied_at"].replace("Z", "+00:00")).tzinfo is not None


def test_undo_redo_round_trip(log, state):
    action_id, calls = reversible(log, state)
    assert state == {"name": "new"}

    undone = log.undo(action_id, WORKSPACE_ID)
    assert state == {"name": "old"}
    assert undone["undone"] is True
    assert undone["before"] == {"name": "old"}

    redone = log.redo(action_id, WORKSPACE_ID)
    assert state == {"name": "new"}
    assert redone["undone"] is False
    assert calls == {"inverse": 1, "forward": 1}

    log.undo(action_id, WORKSPACE_ID)
    assert state == {"name": "old"}
    assert calls["inverse"] == 2


def test_double_undo_is_noop_with_same_result(log, state):
    action_id, calls = reversible(log, state)
    first = log.undo(action_id, WORKSPACE_ID)
    second = log.undo(action_id, WORKSPACE_ID)
    assert first == second
    assert calls["inverse"] == 1
    assert state == {"name": "old"}
    assert log.list(WORKSPACE_ID)[0]["undone"] is True


def test_unknown_action_id_raises_structured_error(log):
    for operation in (log.undo, log.redo):
        for bad_id in (UNKNOWN_ACTION_ID, "not-an-action-id"):
            with pytest.raises(UndoError) as caught:
                operation(bad_id, WORKSPACE_ID)
            assert caught.value.code == "NOT_FOUND"
            assert caught.value.message
            assert caught.value.retryable is False


def test_workspace_isolation(log, state):
    action_id, calls = reversible(log, state)
    with pytest.raises(UndoError) as caught:
        log.undo(action_id, OTHER_WORKSPACE_ID)
    assert caught.value.code == "NOT_FOUND"
    assert state == {"name": "new"}
    assert calls["inverse"] == 0
    assert log.list(OTHER_WORKSPACE_ID) == []

    log.undo(action_id, WORKSPACE_ID)
    with pytest.raises(UndoError) as caught:
        log.redo(action_id, OTHER_WORKSPACE_ID)
    assert caught.value.code == "NOT_FOUND"
    assert state == {"name": "old"}
    assert log.redo(action_id, WORKSPACE_ID)["undone"] is False


def test_list_newest_first_and_workspace_filtered(log):
    first = log.record(make_entry(target="t1"))
    second = log.record(make_entry(target="t2"))
    foreign = log.record(make_entry(workspace_id=OTHER_WORKSPACE_ID, target="t3"))
    third = log.record(make_entry(target="t4"))
    assert [row["action_id"] for row in log.list(WORKSPACE_ID)] == [third, second, first]
    assert [row["action_id"] for row in log.list(OTHER_WORKSPACE_ID)] == [foreign]
    assert log.list(THIRD_WORKSPACE_ID) == []


def test_redo_after_undo_restores_the_applied_dto(log, state):
    action_id, calls = reversible(log, state)
    original = log.list(WORKSPACE_ID)[0]
    log.undo(action_id, WORKSPACE_ID)
    result = log.redo(action_id, WORKSPACE_ID)
    assert result == original
    assert calls == {"inverse": 1, "forward": 1}
    assert state == {"name": "new"}


def test_redo_is_idempotent(log, state):
    action_id, calls = reversible(log, state)
    first = log.redo(action_id, WORKSPACE_ID)
    second = log.redo(action_id, WORKSPACE_ID)
    assert first == second == log.list(WORKSPACE_ID)[0]
    assert calls["forward"] == 0

    log.undo(action_id, WORKSPACE_ID)
    log.redo(action_id, WORKSPACE_ID)
    again = log.redo(action_id, WORKSPACE_ID)
    assert again["undone"] is False
    assert calls["forward"] == 1


def test_declarative_entry_without_callables(log):
    action_id = log.record(make_entry())
    undone = log.undo(action_id, WORKSPACE_ID)
    assert undone["undone"] is True
    assert undone["before"] == {"name": "old"}
    redone = log.redo(action_id, WORKSPACE_ID)
    assert redone["undone"] is False
    assert redone["after"] == {"name": "new"}


def test_bounded_log_evicts_oldest_fifo():
    bounded = UndoLog(max_entries=2)
    oldest = bounded.record(make_entry(target="t1"))
    middle = bounded.record(make_entry(target="t2"))
    newest = bounded.record(make_entry(target="t3"))
    assert [row["action_id"] for row in bounded.list(WORKSPACE_ID)] == [newest, middle]
    with pytest.raises(UndoError) as caught:
        bounded.undo(oldest, WORKSPACE_ID)
    assert caught.value.code == "NOT_FOUND"
    assert bounded.undo(middle, WORKSPACE_ID)["undone"] is True
    with pytest.raises(ValueError):
        UndoLog(max_entries=0)


def test_failed_inverse_leaves_entry_applied_and_retryable(log, state):
    attempts = {"n": 0}

    def flaky_inverse(entry: UndoEntry) -> None:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("inverse exploded")
        state.update(entry.before)

    action_id = log.record(make_entry(), inverse=flaky_inverse)
    with pytest.raises(RuntimeError):
        log.undo(action_id, WORKSPACE_ID)
    assert state == {"name": "new"}
    assert log.list(WORKSPACE_ID)[0]["undone"] is False
    assert log.undo(action_id, WORKSPACE_ID)["undone"] is True
    assert state == {"name": "old"}


@pytest.mark.parametrize("overrides", [
    {"workspace_id": "ws_bad"},
    {"run_id": "run_bad"},
    {"kind": ""},
    {"target": ""},
    {"before": "not-a-dict"},
    {"after": []},
    {"action_id": "bad-id"},
    {"applied_at": "not-a-time"},
    {"applied_at": "2026-01-01T00:00:00"},
])
def test_record_validation(log, overrides):
    with pytest.raises(UndoError) as caught:
        log.record(make_entry(**overrides))
    assert caught.value.code == "VALIDATION_FAILED"


def test_undo_and_list_reject_malformed_workspace(log):
    action_id = log.record(make_entry())
    for operation in (lambda: log.undo(action_id, "ws_bad"),
                      lambda: log.redo(action_id, "ws_bad"),
                      lambda: log.list("ws_bad")):
        with pytest.raises(UndoError) as caught:
            operation()
        assert caught.value.code == "VALIDATION_FAILED"


def test_caller_supplied_action_id_is_idempotent_key(log):
    stable_id = "undo_019b0000-0000-7000-8000-000000000001"
    assert log.record(make_entry(action_id=stable_id)) == stable_id
    with pytest.raises(UndoError) as caught:
        log.record(make_entry(action_id=stable_id))
    assert caught.value.code == "CONFLICT"
    backdated = "2026-01-01T00:00:00.000Z"
    log.record(make_entry(applied_at=backdated))
    assert backdated in [row["applied_at"] for row in log.list(WORKSPACE_ID)]


def test_snapshots_are_copied_and_results_are_isolated(log):
    before = {"name": "old"}
    action_id = log.record(make_entry(before=before))
    before["name"] = "mutated-after-record"
    result = log.undo(action_id, WORKSPACE_ID)
    assert result["before"] == {"name": "old"}
    result["before"]["name"] = "mutated-result"
    assert log.list(WORKSPACE_ID)[0]["before"] == {"name": "old"}


def test_list_empty_workspace(log):
    assert log.list(WORKSPACE_ID) == []
