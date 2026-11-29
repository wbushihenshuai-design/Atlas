"""WeCom inbound security core (P16): signature + timestamp freshness verification.

Aligns with contracts/channel-audio-desktop.md §企业微信: verify signature/timestamp
/nonce BEFORE reading the body; the raw secret only via SecretRef. The callback
body's self-reported workspace/scope is never trusted. AES body decryption and the
full callback/outbound/receipt surface are layered on top (deferred).
"""
from __future__ import annotations

import hashlib
import hmac
import time


class WecomError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


def compute_signature(token: str, timestamp: str, nonce: str, encrypt: str) -> str:
    """WXBizMsgCrypt msg_signature = SHA1(sort(token, timestamp, nonce, encrypt))."""
    parts = sorted([token, timestamp, nonce, encrypt])
    return hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()


def verify_signature(token: str, timestamp: str, nonce: str, encrypt: str,
                     msg_signature: str, *, max_age_seconds: float = 300.0,
                     now: float | None = None) -> None:
    expected = compute_signature(token, timestamp, nonce, encrypt)
    if not hmac.compare_digest(expected, msg_signature or ""):
        raise WecomError("SIGNATURE_INVALID", "wecom signature mismatch")
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        raise WecomError("TIMESTAMP_INVALID", "wecom timestamp is not an integer") from None
    current = now if now is not None else time.time()
    if abs(current - ts) > max_age_seconds:
        raise WecomError("TIMESTAMP_EXPIRED", "wecom timestamp outside the freshness window")
