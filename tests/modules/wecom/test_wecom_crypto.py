"""P16 WeCom WXBizMsgCrypt AES layer: round-trip, tamper/padding/corpId rejection, echostr.

All keys/corpIds here are synthetic test values, never real secrets.
"""
from __future__ import annotations

import base64
import os
import struct

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from services.wecom.crypto import decrypt, encrypt, verify_echostr
from services.wecom.security import WecomError, compute_signature, verify_signature

# Synthetic 32-byte key (0x00..0x1f) encoded as a 43-char EncodingAESKey.
KEY = base64.b64encode(bytes(range(32))).decode().rstrip("=")
KEY2 = base64.b64encode(bytes(range(32, 64))).decode().rstrip("=")
CORP = "wx-synthetic-corp-001"
OTHER_CORP = "wx-synthetic-corp-002"
TOKEN, TS, NONCE = "synthetic-token", "1000000", "synthetic-nonce"
STRUCTURAL_CODES = {"CIPHERTEXT_INVALID", "PADDING_INVALID", "PAYLOAD_INVALID", "CORP_ID_MISMATCH"}


def _raw_encrypt(body: bytes) -> str:
    """Encrypt an already-built plaintext body (for crafted invalid-padding cases)."""
    key = base64.b64decode(KEY + "=")
    cryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    return base64.b64encode(cryptor.update(body) + cryptor.finalize()).decode("ascii")


def test_round_trip_ascii_xml():
    msg = "<xml><ToUserName><![CDATA[corp]]></ToUserName><Content>hello</Content></xml>"
    assert decrypt(encrypt(msg, KEY, CORP), KEY, CORP) == msg


def test_round_trip_utf8_chinese_and_emoji():
    msg = "你好，企业微信！回执测试 🚀"
    assert decrypt(encrypt(msg, KEY, CORP), KEY, CORP) == msg


def test_round_trip_empty_and_all_padding_boundaries():
    for n in range(65):  # covers every PKCS7 pad value 1..32 at least once
        msg = "x" * n
        assert decrypt(encrypt(msg, KEY, CORP), KEY, CORP) == msg


def test_round_trip_long_body():
    msg = "y" * 10_000
    assert decrypt(encrypt(msg, KEY, CORP), KEY, CORP) == msg


def test_encrypt_uses_fresh_random_prefix():
    a, b = encrypt("same", KEY, CORP), encrypt("same", KEY, CORP)
    assert a != b
    assert decrypt(a, KEY, CORP) == decrypt(b, KEY, CORP) == "same"


def test_tampered_last_block_rejected():
    raw = bytearray(base64.b64decode(encrypt("hello", KEY, CORP)))
    raw[-1] ^= 0xFF  # garbles the final plaintext block (padding/corpId region)
    with pytest.raises(WecomError) as exc:
        decrypt(base64.b64encode(bytes(raw)).decode(), KEY, CORP)
    assert exc.value.code in STRUCTURAL_CODES


def test_tampered_length_header_rejected():
    raw = bytearray(base64.b64decode(encrypt("hello", KEY, CORP)))
    raw[0] ^= 0x01  # CBC: flips the same bit in plaintext block 1 = msg length MSB
    with pytest.raises(WecomError) as exc:
        decrypt(base64.b64encode(bytes(raw)).decode(), KEY, CORP)
    assert exc.value.code == "PAYLOAD_INVALID"


def test_truncated_ciphertext_rejected():
    raw = base64.b64decode(encrypt("hello", KEY, CORP))
    with pytest.raises(WecomError) as exc:
        decrypt(base64.b64encode(raw[:-16]).decode(), KEY, CORP)
    assert exc.value.code in STRUCTURAL_CODES


def test_signature_layer_rejects_any_ciphertext_tamper():
    # CBC alone cannot detect tamper confined to msg bytes; msg_signature is the gate.
    enc = encrypt("hello world, a longer message body", KEY, CORP)
    sig = compute_signature(TOKEN, TS, NONCE, enc)
    raw = bytearray(base64.b64decode(enc))
    raw[len(raw) // 2] ^= 0x01
    tampered = base64.b64encode(bytes(raw)).decode()
    with pytest.raises(WecomError) as exc:
        verify_signature(TOKEN, TS, NONCE, tampered, sig, now=1000000)
    assert exc.value.code == "SIGNATURE_INVALID"


@pytest.mark.parametrize("bad", ["", "!!!not-base64!!!", base64.b64encode(b"odd-length").decode()])
def test_bad_ciphertext_encoding_rejected(bad):
    with pytest.raises(WecomError) as exc:
        decrypt(bad, KEY, CORP)
    assert exc.value.code == "CIPHERTEXT_INVALID"


def test_wrong_key_rejected():
    enc = encrypt("hello", KEY, CORP)
    with pytest.raises(WecomError) as exc:
        decrypt(enc, KEY2, CORP)
    assert exc.value.code in STRUCTURAL_CODES


@pytest.mark.parametrize("bad_key", ["too-short", KEY + "A", "!" * 43])
def test_invalid_encoding_aes_key_rejected(bad_key):
    with pytest.raises(WecomError) as exc:
        decrypt("AAAA", bad_key, CORP)
    assert exc.value.code == "AES_KEY_INVALID"


def test_empty_corp_id_rejected():
    enc = encrypt("hello", KEY, CORP)
    with pytest.raises(WecomError) as exc:
        decrypt(enc, KEY, "")
    assert exc.value.code == "CORP_ID_INVALID"
    with pytest.raises(WecomError):
        encrypt("hello", KEY, "")


def test_corp_id_mismatch_rejected():
    enc = encrypt("hello", KEY, CORP)
    with pytest.raises(WecomError) as exc:
        decrypt(enc, KEY, OTHER_CORP)
    assert exc.value.code == "CORP_ID_MISMATCH"


@pytest.mark.parametrize("suffix", [b"\x00\x00", b"\x05" * 17 + b"\x04", b"\x21" * 18])
def test_bad_padding_rejected(suffix):
    msg = b"hello"
    body = os.urandom(16) + struct.pack(">I", len(msg)) + msg + CORP.encode()
    assert (len(body) + len(suffix)) % 16 == 0
    with pytest.raises(WecomError) as exc:
        decrypt(_raw_encrypt(body + suffix), KEY, CORP)
    assert exc.value.code == "PADDING_INVALID"


def test_short_header_rejected():
    body = os.urandom(16) + b"\x10" * 16  # unpads to 16 bytes < 20-byte header
    with pytest.raises(WecomError) as exc:
        decrypt(_raw_encrypt(body), KEY, CORP)
    assert exc.value.code == "PAYLOAD_INVALID"


def test_non_utf8_msg_rejected():
    msg = b"\xff\xfe"
    body = os.urandom(16) + struct.pack(">I", len(msg)) + msg + CORP.encode()
    body += b"\x05" * 5  # 43 + 5 = 48 bytes, valid PKCS7
    with pytest.raises(WecomError) as exc:
        decrypt(_raw_encrypt(body), KEY, CORP)
    assert exc.value.code == "PAYLOAD_INVALID"


def test_verify_echostr_valid():
    echostr = encrypt("echo-ok", KEY, CORP)
    sig = compute_signature(TOKEN, TS, NONCE, echostr)
    assert verify_echostr(TOKEN, TS, NONCE, echostr, sig, KEY, CORP, now=1000000) == "echo-ok"


def test_verify_echostr_bad_signature_rejected_before_decrypt():
    echostr = encrypt("echo-ok", KEY, CORP)
    with pytest.raises(WecomError) as exc:
        verify_echostr(TOKEN, TS, NONCE, echostr, "0" * 40, KEY, CORP, now=1000000)
    assert exc.value.code == "SIGNATURE_INVALID"


def test_verify_echostr_expired_rejected():
    echostr = encrypt("echo-ok", KEY, CORP)
    sig = compute_signature(TOKEN, TS, NONCE, echostr)
    with pytest.raises(WecomError) as exc:
        verify_echostr(TOKEN, TS, NONCE, echostr, sig, KEY, CORP, now=1000000 + 400)
    assert exc.value.code == "TIMESTAMP_EXPIRED"


def test_verify_echostr_wrong_corp_rejected():
    echostr = encrypt("echo-ok", KEY, OTHER_CORP)
    sig = compute_signature(TOKEN, TS, NONCE, echostr)
    with pytest.raises(WecomError) as exc:
        verify_echostr(TOKEN, TS, NONCE, echostr, sig, KEY, CORP, now=1000000)
    assert exc.value.code == "CORP_ID_MISMATCH"
