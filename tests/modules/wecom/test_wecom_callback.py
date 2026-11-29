"""P16: WeCom inbound callback normalization + full flow. Synthetic keys only."""
from __future__ import annotations

import base64
import unittest

from services.wecom.callback import handle_inbound, normalize_inbound, parse_wecom_xml
from services.wecom.crypto import encrypt
from services.wecom.inbound import DedupStore
from services.wecom.security import WecomError, compute_signature

KEY = base64.b64encode(bytes(range(32))).decode().rstrip("=")
CORP = "wx-synthetic-corp-001"
TOKEN = "tok"
WS = "ws_019b0000-0000-7000-8000-000000000002"
REQ = "req_019b0000-0000-7000-8000-000000000001"

TEXT_XML = (
    "<xml><ToUserName><![CDATA[corp]]></ToUserName>"
    "<FromUserName><![CDATA[user1]]></FromUserName>"
    "<CreateTime>1000000</CreateTime><MsgType><![CDATA[text]]></MsgType>"
    "<Content><![CDATA[你好]]></Content><MsgId>123456</MsgId><AgentID>1</AgentID></xml>"
)


class CallbackTests(unittest.TestCase):
    def test_parse_text(self):
        fields = parse_wecom_xml(TEXT_XML)
        self.assertEqual(fields["MsgType"], "text")
        self.assertEqual(fields["Content"], "你好")
        self.assertEqual(fields["FromUserName"], "user1")

    def test_parse_rejects_doctype(self):
        with self.assertRaises(WecomError):
            parse_wecom_xml("<!DOCTYPE x><xml></xml>")

    def test_parse_invalid_xml(self):
        with self.assertRaises(WecomError):
            parse_wecom_xml("not xml")

    def test_normalize_text(self):
        message = normalize_inbound(parse_wecom_xml(TEXT_XML), workspace_id=WS,
                                    principal_id="chn_x", request_id=REQ)
        self.assertEqual(message["channel"], "wecom")
        self.assertEqual(message["direction"], "inbound")
        self.assertEqual(message["message_type"], "text")
        self.assertEqual(message["text"], "你好")
        self.assertEqual(message["external_message_id"], "123456")
        self.assertEqual(message["external_sender_id"], "user1")
        self.assertTrue(message["message_id"].startswith("msg_"))
        self.assertEqual(message["correlation"], {"request_id": REQ, "run_id": None})

    def test_normalize_unsupported_type(self):
        fields = parse_wecom_xml(TEXT_XML)
        fields["MsgType"] = "location"
        with self.assertRaises(WecomError):
            normalize_inbound(fields, workspace_id=WS, principal_id="chn_x", request_id=REQ)

    def test_normalize_missing_sender(self):
        fields = parse_wecom_xml(TEXT_XML)
        fields["FromUserName"] = ""
        with self.assertRaises(WecomError):
            normalize_inbound(fields, workspace_id=WS, principal_id="chn_x", request_id=REQ)

    def test_normalize_missing_msgid(self):
        fields = parse_wecom_xml(TEXT_XML)
        fields["MsgId"] = ""
        with self.assertRaises(WecomError):
            normalize_inbound(fields, workspace_id=WS, principal_id="chn_x", request_id=REQ)

    def _handle(self, dedup, signature=None):
        enc = encrypt(TEXT_XML, KEY, CORP)
        ts, nonce = "1000000", "n"
        sig = signature if signature is not None else compute_signature(TOKEN, ts, nonce, enc)
        return handle_inbound(encrypt=enc, msg_signature=sig, timestamp=ts, nonce=nonce,
                              token=TOKEN, encoding_aes_key=KEY, corp_id=CORP,
                              workspace_id=WS, request_id=REQ, dedup=dedup, now=1000000)

    def test_handle_inbound_full_flow_and_dedup(self):
        dedup = DedupStore()
        first = self._handle(dedup)
        self.assertFalse(first["duplicate"])
        self.assertEqual(first["message"]["text"], "你好")
        self.assertTrue(first["principal"]["principal_id"].startswith("chn_"))
        second = self._handle(dedup)
        self.assertTrue(second["duplicate"])

    def test_handle_inbound_bad_signature(self):
        with self.assertRaises(WecomError):
            self._handle(DedupStore(), signature="0" * 40)


if __name__ == "__main__":
    unittest.main()
