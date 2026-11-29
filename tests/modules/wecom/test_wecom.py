"""P16 WeCom inbound security core: signature/freshness, dedup, principal mapping."""
from __future__ import annotations

import pytest

from services.wecom.inbound import DedupStore, map_principal
from services.wecom.security import WecomError, compute_signature, verify_signature

TOKEN, TS, NONCE, ENC = "tok", "1000000", "nonce", "encrypted-body"


def test_compute_signature_is_sorted_sha1():
    import hashlib
    expected = hashlib.sha1("".join(sorted([TOKEN, TS, NONCE, ENC])).encode()).hexdigest()
    assert compute_signature(TOKEN, TS, NONCE, ENC) == expected


def test_verify_valid_signature_and_fresh_timestamp():
    sig = compute_signature(TOKEN, TS, NONCE, ENC)
    verify_signature(TOKEN, TS, NONCE, ENC, sig, now=1000000)  # must not raise


def test_verify_tampered_signature_rejected():
    with pytest.raises(WecomError) as exc:
        verify_signature(TOKEN, TS, NONCE, ENC, "0" * 40, now=1000000)
    assert exc.value.code == "SIGNATURE_INVALID"


def test_verify_expired_timestamp_rejected():
    sig = compute_signature(TOKEN, TS, NONCE, ENC)
    with pytest.raises(WecomError) as exc:
        verify_signature(TOKEN, TS, NONCE, ENC, sig, now=1000000 + 400)
    assert exc.value.code == "TIMESTAMP_EXPIRED"


def test_verify_non_integer_timestamp_rejected():
    sig = compute_signature(TOKEN, "abc", NONCE, ENC)
    with pytest.raises(WecomError) as exc:
        verify_signature(TOKEN, "abc", NONCE, ENC, sig, now=1000000)
    assert exc.value.code == "TIMESTAMP_INVALID"


def test_dedup_first_claim_then_duplicate():
    store = DedupStore()
    assert store.claim("wecom", "msg1") is True
    assert store.claim("wecom", "msg1") is False


def test_dedup_distinct_message_and_channel():
    store = DedupStore()
    assert store.claim("wecom", "msg1") is True
    assert store.claim("wecom", "msg2") is True
    assert store.claim("other", "msg1") is True


def test_dedup_bounded():
    store = DedupStore(max_entries=2)
    store.claim("wecom", "a")
    store.claim("wecom", "b")
    store.claim("wecom", "c")  # evicts "a"
    assert len(store._seen) == 2


def test_map_principal_deterministic_and_server_bound():
    p1 = map_principal("wecom", "user1", "ws_x")
    assert p1["principal_id"].startswith("chn_")
    assert p1["kind"] == "channel"
    assert p1["workspace_id"] == "ws_x"
    assert p1["scopes"] == ["run:write"]
    assert map_principal("wecom", "user1", "ws_x") == p1
    assert map_principal("wecom", "user2", "ws_x")["principal_id"] != p1["principal_id"]
