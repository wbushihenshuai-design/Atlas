"""P16: gateway WeCom routes — verification, inbound run creation, dedup."""
from __future__ import annotations

import base64
import time
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.gateway.wecom import create_wecom_router
from services.wecom.crypto import encrypt
from services.wecom.security import compute_signature

KEY = base64.b64encode(bytes(range(32))).decode().rstrip("=")
CORP = "wx-synthetic-corp-001"
TOKEN = "tok"
WS = "ws_019b0000-0000-7000-8000-000000000002"
TEXT_XML = (
    "<xml><FromUserName><![CDATA[user1]]></FromUserName><CreateTime>1000000</CreateTime>"
    "<MsgType><![CDATA[text]]></MsgType><Content><![CDATA[你好]]></Content>"
    "<MsgId>123456</MsgId></xml>"
)


class RecordingCreator:
    def __init__(self):
        self.specs = []

    async def __call__(self, spec):
        self.specs.append(spec)
        return {"run_id": spec["run_id"]}


class WecomRouteTests(unittest.TestCase):
    def setUp(self):
        self.creator = RecordingCreator()
        app = FastAPI()
        app.include_router(create_wecom_router(
            token=TOKEN, encoding_aes_key=KEY, corp_id=CORP,
            workspace_id=WS, create_run=self.creator))
        self.client = TestClient(app)

    def _post(self, msg_id="123456", signature=None):
        xml = TEXT_XML.replace("123456", msg_id)
        enc = encrypt(xml, KEY, CORP)
        ts, nonce = str(int(time.time())), "n"
        sig = signature if signature is not None else compute_signature(TOKEN, ts, nonce, enc)
        body = f"<xml><Encrypt><![CDATA[{enc}]]></Encrypt></xml>"
        return self.client.post("/webhook/wecom",
                                params={"msg_signature": sig, "timestamp": ts, "nonce": nonce},
                                content=body)

    def test_inbound_creates_run(self):
        response = self._post()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["duplicate"])
        self.assertEqual(len(self.creator.specs), 1)
        self.assertEqual(self.creator.specs[0]["messages"][0]["content"], "你好")
        self.assertEqual(self.creator.specs[0]["principal"]["kind"], "channel")
        self.assertEqual(self.creator.specs[0]["idempotency_key"], "wecom-123456")

    def test_duplicate_no_second_run(self):
        self._post()
        response = self._post()
        self.assertTrue(response.json()["duplicate"])
        self.assertEqual(len(self.creator.specs), 1)

    def test_distinct_message_creates_second_run(self):
        self._post("123456")
        self._post("789012")
        self.assertEqual(len(self.creator.specs), 2)

    def test_bad_signature_rejected(self):
        response = self._post(signature="0" * 40)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(self.creator.specs), 0)

    def test_get_verification_returns_plaintext(self):
        enc = encrypt("echo-plaintext", KEY, CORP)
        ts, nonce = str(int(time.time())), "n"
        sig = compute_signature(TOKEN, ts, nonce, enc)
        response = self.client.get("/webhook/wecom", params={
            "msg_signature": sig, "timestamp": ts, "nonce": nonce, "echostr": enc})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "echo-plaintext")


if __name__ == "__main__":
    unittest.main()
