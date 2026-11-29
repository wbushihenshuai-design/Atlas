"""WeCom WXBizMsgCrypt AES body crypto (P16, additive on the security core).

Aligns with contracts/channel-audio-desktop.md §企业微信: signature/timestamp are
verified BEFORE the body is read (``verify_echostr`` composes ``verify_signature``).
Layout: AESKey = Base64Decode(EncodingAESKey + "=") (32 bytes), IV = AESKey[:16],
AES-256-CBC; plaintext = random(16) + msg_len(4, network order) + msg + corpId,
PKCS7-padded to 32-byte blocks as in the official WXBizMsgCrypt sample.

Integrity note: CBC alone cannot detect tampering confined to msg bytes; the
msg_signature SHA1 layer (security.verify_signature) is the integrity gate and
must run first. This layer rejects every tamper that breaks padding, the length
header or the corpId suffix with a structured WecomError.
"""
from __future__ import annotations

import base64
import binascii
import hmac
import os
import struct

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from services.wecom.security import WecomError, verify_signature

# Official WXBizMsgCrypt pads to 32-byte blocks (not the 16-byte AES block).
_PAD_BLOCK = 32


def _aes_key(encoding_aes_key: str) -> bytes:
    if not isinstance(encoding_aes_key, str) or len(encoding_aes_key) != 43:
        raise WecomError("AES_KEY_INVALID", "wecom EncodingAESKey must be 43 characters")
    try:
        return base64.b64decode(encoding_aes_key + "=", validate=True)
    except (binascii.Error, ValueError):
        raise WecomError("AES_KEY_INVALID", "wecom EncodingAESKey is not valid base64") from None


def _check_corp_id(corp_id: str) -> None:
    if not isinstance(corp_id, str) or not corp_id:
        raise WecomError("CORP_ID_INVALID", "wecom corp_id must be a non-empty string")


def _unpad(data: bytes) -> bytes:
    pad = data[-1]
    if pad < 1 or pad > _PAD_BLOCK or pad > len(data) or data[-pad:] != bytes([pad]) * pad:
        raise WecomError("PADDING_INVALID", "wecom decrypted body has invalid PKCS7 padding")
    return data[:-pad]


def encrypt(plaintext: str, encoding_aes_key: str, corp_id: str) -> str:
    """Encrypt a reply/echostr body into the base64 ``encrypt`` field (round-trip pair of decrypt)."""
    key = _aes_key(encoding_aes_key)
    _check_corp_id(corp_id)
    msg = plaintext.encode("utf-8")
    body = os.urandom(16) + struct.pack(">I", len(msg)) + msg + corp_id.encode("utf-8")
    pad = _PAD_BLOCK - (len(body) % _PAD_BLOCK)
    body += bytes([pad]) * pad
    cryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    return base64.b64encode(cryptor.update(body) + cryptor.finalize()).decode("ascii")


def decrypt(encrypt_b64: str, encoding_aes_key: str, corp_id: str) -> str:
    """Decrypt the callback ``encrypt`` body and return the plaintext msg.

    Structured rejections: AES_KEY_INVALID / CORP_ID_INVALID (config),
    CIPHERTEXT_INVALID (base64/block alignment), PADDING_INVALID,
    PAYLOAD_INVALID (header/length/UTF-8), CORP_ID_MISMATCH.
    """
    key = _aes_key(encoding_aes_key)
    _check_corp_id(corp_id)
    if not isinstance(encrypt_b64, str) or not encrypt_b64:
        raise WecomError("CIPHERTEXT_INVALID", "wecom encrypt body must be a non-empty base64 string")
    try:
        raw = base64.b64decode(encrypt_b64, validate=True)
    except (binascii.Error, ValueError):
        raise WecomError("CIPHERTEXT_INVALID", "wecom encrypt body is not valid base64") from None
    if not raw or len(raw) % 16:
        raise WecomError("CIPHERTEXT_INVALID", "wecom ciphertext is not a positive multiple of the AES block size")
    cryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).decryptor()
    plain = _unpad(cryptor.update(raw) + cryptor.finalize())
    if len(plain) < 20:
        raise WecomError("PAYLOAD_INVALID", "wecom payload is shorter than the random+length header")
    msg_len = struct.unpack(">I", plain[16:20])[0]
    if msg_len > len(plain) - 20:
        raise WecomError("PAYLOAD_INVALID", "wecom payload msg length exceeds the decrypted body")
    suffix = plain[20 + msg_len:]
    if not hmac.compare_digest(suffix, corp_id.encode("utf-8")):
        raise WecomError("CORP_ID_MISMATCH", "wecom payload corpId does not match the configured corp")
    try:
        return plain[20:20 + msg_len].decode("utf-8")
    except UnicodeDecodeError:
        raise WecomError("PAYLOAD_INVALID", "wecom payload msg is not valid UTF-8") from None


def verify_echostr(token: str, timestamp: str, nonce: str, echostr: str, msg_signature: str,
                   encoding_aes_key: str, corp_id: str, *, max_age_seconds: float = 300.0,
                   now: float | None = None) -> str:
    """GET URL verification: signature+freshness first, then decrypt echostr to plaintext."""
    verify_signature(token, timestamp, nonce, echostr, msg_signature,
                     max_age_seconds=max_age_seconds, now=now)
    return decrypt(echostr, encoding_aes_key, corp_id)
