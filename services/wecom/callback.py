"""WeCom inbound callback normalization (P16 integration layer).

Composes security.verify_signature -> crypto.decrypt -> safe XML parse ->
ChannelMessage normalization -> dedup -> principal mapping, matching
contracts/channel-audio-desktop.md §企业微信 and channel-message.schema.json.
The gateway route calls ``handle_inbound`` and then creates a run via the gateway
run API; the channel adapter never writes the run schema directly. Attachments
are resolved through the artifacts API by the integration layer (not base64 in
events).
"""
from __future__ import annotations

import re
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from .crypto import decrypt
from .inbound import DedupStore, map_principal
from .security import WecomError, verify_signature

_DOCTYPE = re.compile(r"<!DOCTYPE|<!ENTITY", re.IGNORECASE)
_MSG_TYPES = {"text": "text", "image": "image", "file": "file", "voice": "audio", "audio": "audio"}


def parse_wecom_xml(plaintext: str) -> dict[str, str]:
    """Parse the decrypted WeCom XML body; reject DOCTYPE/ENTITY (XXE/bomb guard)."""
    if _DOCTYPE.search(plaintext):
        raise WecomError("PAYLOAD_INVALID", "wecom XML must not contain DOCTYPE/ENTITY")
    try:
        root = ET.fromstring(plaintext)
    except ET.ParseError:
        raise WecomError("PAYLOAD_INVALID", "wecom message is not valid XML") from None
    return {child.tag: (child.text or "") for child in root}


def _occurred_at(create_time: str) -> str:
    try:
        return datetime.fromtimestamp(int(create_time), timezone.utc).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError):
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_inbound(fields: dict[str, str], *, workspace_id: str, principal_id: str,
                      request_id: str, run_id: str | None = None) -> dict:
    """Map parsed WeCom fields to a ChannelMessage (inbound)."""
    message_type = _MSG_TYPES.get(fields.get("MsgType", ""))
    if message_type is None:
        raise WecomError("MESSAGE_TYPE_UNSUPPORTED",
                         f"unsupported wecom MsgType {fields.get('MsgType', '')!r}")
    external_sender_id = fields.get("FromUserName", "")
    if not external_sender_id:
        raise WecomError("PAYLOAD_INVALID", "wecom message missing FromUserName")
    external_message_id = fields.get("MsgId") or fields.get("MsgID") or ""
    if not external_message_id:
        raise WecomError("PAYLOAD_INVALID", "wecom message missing MsgId")
    return {
        "message_id": f"msg_{uuid.uuid4()}",
        "channel": "wecom",
        "direction": "inbound",
        "workspace_id": workspace_id,
        "principal_id": principal_id,
        "external_conversation_id": fields.get("ChatId") or external_sender_id,
        "external_sender_id": external_sender_id,
        "external_message_id": external_message_id,
        "message_type": message_type,
        "text": fields.get("Content", ""),
        "attachments": [],
        "reply_to_message_id": None,
        "correlation": {"request_id": request_id, "run_id": run_id},
        "occurred_at": _occurred_at(fields.get("CreateTime", "")),
    }


def handle_inbound(*, encrypt: str, msg_signature: str, timestamp: str, nonce: str,
                   token: str, encoding_aes_key: str, corp_id: str, workspace_id: str,
                   request_id: str, dedup: DedupStore, now: float | None = None) -> dict:
    """Full inbound flow: signature first, decrypt, normalize, dedup, map principal.

    Returns {message, principal, duplicate}. A duplicate returns the normalized
    message with duplicate=True so the caller returns the original receipt and
    does NOT create a second run.
    """
    verify_signature(token, timestamp, nonce, encrypt, msg_signature, now=now)
    plaintext = decrypt(encrypt, encoding_aes_key, corp_id)
    fields = parse_wecom_xml(plaintext)
    principal = map_principal("wecom", fields.get("FromUserName", ""), workspace_id)
    message = normalize_inbound(fields, workspace_id=workspace_id,
                                principal_id=principal["principal_id"], request_id=request_id)
    duplicate = not dedup.claim("wecom", message["external_message_id"])
    return {"message": message, "principal": principal, "duplicate": duplicate}
