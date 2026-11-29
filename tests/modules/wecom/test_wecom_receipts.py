"""P16 WeCom outbound receipt state machine: progression, idempotency, no-downgrade, no tokens.

All IDs here are synthetic test values shaped like the contract fakes.
"""
from __future__ import annotations

import json

import pytest

from services.wecom.receipts import RECEIPT_STATUSES, TERMINAL_STATUSES, ReceiptStore
from services.wecom.security import WecomError

MSG = "msg_019b0000-0000-7000-8000-000000000001"
MSG_B = "msg_019b0000-0000-7000-8000-000000000002"
RECEIPT_FIELDS = {"receipt_id", "message_id", "external_message_id", "status", "occurred_at", "error"}
ERR = {"code": "WECOM_SEND_FAILED", "message": "synthetic provider failure"}


def rid(n: int) -> str:
    return f"rcpt_019b0000-0000-7000-8000-{n:012d}"


def _advance(store: ReceiptStore, message_id: str, status: str, n: int) -> dict:
    return store.apply(rid(n), message_id, status, external_message_id=f"ext-{n}")


def test_full_progression_accepted_sent_delivered_read():
    store = ReceiptStore()
    for i, status in enumerate(RECEIPT_STATUSES):
        res = _advance(store, MSG, status, i)
        assert res["applied"] is True
        assert res["duplicate"] is False
        assert res["state"] == status
        assert res["receipt"]["status"] == status
    assert store.state(MSG) == "read"


def test_receipt_shape_matches_contract():
    store = ReceiptStore()
    res = _advance(store, MSG, "accepted", 0)
    receipt = res["receipt"]
    assert set(receipt) == RECEIPT_FIELDS
    assert receipt["receipt_id"] == rid(0)
    assert receipt["message_id"] == MSG
    assert receipt["external_message_id"] == "ext-0"
    assert receipt["error"] is None
    assert receipt["occurred_at"]  # ISO timestamp generated when omitted
    assert set(res) == {"receipt", "correlation", "state", "duplicate", "applied"}


def test_idempotent_exact_triple_replay():
    store = ReceiptStore()
    first = _advance(store, MSG, "accepted", 0)
    replay = store.apply(rid(0), MSG, "accepted", external_message_id="ext-0")
    assert replay["duplicate"] is True
    assert replay["applied"] is False
    assert replay["receipt"] == first["receipt"]
    assert len(store._records) == 1


def test_replay_after_advance_returns_original_without_downgrade():
    store = ReceiptStore()
    first = _advance(store, MSG, "accepted", 0)
    _advance(store, MSG, "sent", 1)
    replay = store.apply(rid(0), MSG, "accepted")
    assert replay["duplicate"] is True
    assert replay["receipt"] == first["receipt"]
    assert store.state(MSG) == "sent"


def test_late_lower_states_never_downgrade_read():
    store = ReceiptStore()
    for i, status in enumerate(RECEIPT_STATUSES):
        _advance(store, MSG, status, i)
    for j, lower in enumerate(("accepted", "sent", "delivered")):
        res = store.apply(rid(10 + j), MSG, lower)
        assert res["applied"] is False
        assert res["duplicate"] is False
        assert res["receipt"] is None
        assert res["state"] == "read"
    assert store.state(MSG) == "read"
    assert len(store._records) == 4  # no new records for blocked downgrades


def test_out_of_order_lower_state_ignored():
    store = ReceiptStore()
    _advance(store, MSG, "sent", 0)
    res = _advance(store, MSG, "accepted", 1)
    assert res["applied"] is False
    assert store.state(MSG) == "sent"


def test_equal_status_new_receipt_id_is_noop():
    store = ReceiptStore()
    _advance(store, MSG, "delivered", 0)
    res = _advance(store, MSG, "delivered", 1)
    assert res["applied"] is False
    assert res["duplicate"] is False
    assert store.state(MSG) == "delivered"
    assert len(store._records) == 1


def test_provider_subset_skipping_sent():
    store = ReceiptStore()
    for i, status in enumerate(("accepted", "delivered", "read")):
        assert _advance(store, MSG, status, i)["applied"] is True
    assert store.state(MSG) == "read"


def test_failed_from_non_terminal_then_terminal():
    store = ReceiptStore()
    _advance(store, MSG, "accepted", 0)
    _advance(store, MSG, "sent", 1)
    res = store.apply(rid(2), MSG, "failed", error=ERR)
    assert res["applied"] is True
    assert res["state"] == "failed"
    assert res["receipt"]["error"] == {"code": ERR["code"], "message": ERR["message"], "retryable": False}
    assert "failed" in TERMINAL_STATUSES
    for j, later in enumerate(("delivered", "read", "failed")):
        blocked = store.apply(rid(10 + j), MSG, later, error=ERR)
        assert blocked["applied"] is False
    assert store.state(MSG) == "failed"


def test_failed_after_read_blocked():
    store = ReceiptStore()
    for i, status in enumerate(RECEIPT_STATUSES):
        _advance(store, MSG, status, i)
    res = store.apply(rid(9), MSG, "failed", error=ERR)
    assert res["applied"] is False
    assert store.state(MSG) == "read"


@pytest.mark.parametrize("error", [None, {}, {"code": "X"}, {"message": "m"}, {"code": "", "message": "m"}])
def test_failed_requires_structured_error(error):
    store = ReceiptStore()
    with pytest.raises(WecomError) as exc:
        store.apply(rid(0), MSG, "failed", error=error)
    assert exc.value.code == "RECEIPT_ERROR_MISSING"


def test_invalid_status_and_ids_rejected():
    store = ReceiptStore()
    with pytest.raises(WecomError) as exc:
        store.apply(rid(0), MSG, "bogus")
    assert exc.value.code == "RECEIPT_STATUS_INVALID"
    with pytest.raises(WecomError) as exc:
        store.apply("", MSG, "accepted")
    assert exc.value.code == "RECEIPT_ID_INVALID"
    with pytest.raises(WecomError) as exc:
        store.apply(rid(0), "", "accepted")
    assert exc.value.code == "RECEIPT_ID_INVALID"


def test_messages_are_independent():
    store = ReceiptStore()
    for i, status in enumerate(RECEIPT_STATUSES):
        _advance(store, MSG, status, i)
    assert _advance(store, MSG_B, "accepted", 20)["applied"] is True
    assert store.state(MSG) == "read"
    assert store.state(MSG_B) == "accepted"
    assert store.state("msg_unknown") is None


def test_events_carry_no_access_token():
    store = ReceiptStore()
    smuggled = {"request_id": "req_1", "run_id": "run_1", "access_token": "SECRET-TOKEN"}
    res = store.apply(rid(0), MSG, "sent", correlation=smuggled)
    assert res["correlation"] == {"request_id": "req_1", "run_id": "run_1"}
    failed = store.apply(rid(1), MSG, "failed",
                         error={**ERR, "access_token": "SECRET-TOKEN", "retryable": True},
                         correlation=smuggled)
    assert failed["receipt"]["error"] == {"code": ERR["code"], "message": ERR["message"], "retryable": True}
    for envelope in (res, failed):
        blob = json.dumps(envelope)
        assert "SECRET-TOKEN" not in blob
        assert "access_token" not in blob


def test_invalid_correlation_type_rejected():
    store = ReceiptStore()
    with pytest.raises(WecomError) as exc:
        store.apply(rid(0), MSG, "accepted", correlation="req_1")
    assert exc.value.code == "RECEIPT_CORRELATION_INVALID"
