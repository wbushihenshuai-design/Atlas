"""P16: WeCom webhook mounted in the full gateway app, exempt from bearer auth."""
from __future__ import annotations

import base64
import time
import unittest

from tests.modules.gateway.support import call, fake_run, make_app
from services.wecom.crypto import encrypt
from services.wecom.security import compute_signature

KEY = base64.b64encode(bytes(range(32))).decode().rstrip("=")
CORP = "wx-synthetic-corp-001"
TOKEN = "tok"
TEXT_XML = (
    "<xml><FromUserName><![CDATA[user1]]></FromUserName><CreateTime>1000000</CreateTime>"
    "<MsgType><![CDATA[text]]></MsgType><Content><![CDATA[你好]]></Content>"
    "<MsgId>123456</MsgId></xml>"
)


class WecomAppTests(unittest.TestCase):
    def setUp(self):
        self.run = fake_run()
        self.app = make_app(run_url=self.run.url, wecom_token=TOKEN,
                            wecom_encoding_aes_key=KEY, wecom_corp_id=CORP)

    def test_webhook_exempt_from_bearer_auth(self):
        enc = encrypt(TEXT_XML, KEY, CORP)
        ts, nonce = str(int(time.time())), "n"
        sig = compute_signature(TOKEN, ts, nonce, enc)
        body = f"<xml><Encrypt><![CDATA[{enc}]]></Encrypt></xml>"
        # No Authorization header: WeCom authenticates via msg_signature, not bearer.
        response = call(self.app, "POST", "/webhook/wecom",
                        params={"msg_signature": sig, "timestamp": ts, "nonce": nonce}, content=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["success"])
        self.assertEqual(len(self.run.requests_to("POST", "/internal/v1/runs")), 1)

    def test_webhook_bad_signature_rejected(self):
        enc = encrypt(TEXT_XML, KEY, CORP)
        body = f"<xml><Encrypt><![CDATA[{enc}]]></Encrypt></xml>"
        response = call(self.app, "POST", "/webhook/wecom",
                        params={"msg_signature": "0" * 40, "timestamp": str(int(time.time())), "nonce": "n"},
                        content=body)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(self.run.requests_to("POST", "/internal/v1/runs")), 0)

    def test_wecom_not_mounted_when_unconfigured(self):
        app = make_app(run_url=self.run.url)
        response = call(app, "POST", "/webhook/wecom", content="<xml></xml>")
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
