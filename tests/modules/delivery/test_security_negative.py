from __future__ import annotations

import base64
import gc
import importlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
from fastapi.testclient import TestClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]


class SyntheticHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"SSRF-SYNTHETIC-SENTINEL"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


class IsolatedSecurityCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="atlas-delivery-security-")
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(gc.collect)
        self.temp = Path(self.temporary.name).resolve()
        self.workspace = self.temp / "workspace"
        environment = {
            "ATLAS_DATA": str(self.temp / "data"),
            "ATLAS_WORKSPACE": str(self.workspace),
            "ATLAS_SYSTEM": "synthetic-security-test",
            "ATLAS_HTTP_PROXY": "",
            "LLM_BASE_URL": "http://127.0.0.1:9/v1",
            "LLM_MODEL": "synthetic-model",
            "LLM_API_KEY": "",
            "LLM_MOCK": "1",
        }
        patched = mock.patch.dict(os.environ, environment)
        patched.start()
        self.addCleanup(patched.stop)
        self.old_modules = {name: sys.modules.get(name) for name in ("app", "store", "tools")}
        self.addCleanup(self.restore_modules)
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
            self.addCleanup(self.remove_root)

        # Never read a developer's real config.json, even if one appears locally.
        real_exists = Path.exists

        def exists_without_runtime_config(path):
            if path.resolve() == (ROOT / "config.json").resolve():
                return False
            return real_exists(path)

        with mock.patch.object(Path, "exists", exists_without_runtime_config):
            self.store_module = importlib.reload(importlib.import_module("store"))
            self.tools = importlib.reload(importlib.import_module("tools"))
            self.app_module = importlib.reload(importlib.import_module("app"))
        self.client = TestClient(self.app_module.app)

    def restore_modules(self):
        for name, old in self.old_modules.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old

    def remove_root(self):
        if str(ROOT) in sys.path:
            sys.path.remove(str(ROOT))


class PassingSecurityControls(IsolatedSecurityCase):
    def test_cross_origin_headers_are_not_reflected(self):
        origin = "https://attacker.invalid"
        with self.client as client:
            response = client.get("/api/sessions", headers={"Origin": origin})
            preflight = client.options(
                "/api/tools/write_file",
                headers={"Origin": origin, "Access-Control-Request-Method": "POST"},
            )
        for candidate in (response, preflight):
            self.assertNotIn(candidate.headers.get("access-control-allow-origin"), {"*", origin})
            self.assertNotEqual(candidate.headers.get("access-control-allow-credentials"), "true")

    def test_path_traversal_cannot_read_synthetic_outside_file(self):
        outside = self.temp / "outside.txt"
        outside.write_text("PATH-TRAVERSAL-SYNTHETIC-SENTINEL", encoding="utf-8")
        with self.client as client:
            relative = client.post("/api/tools/read_file", json={"path": "../outside.txt"})
            absolute = client.post("/api/tools/read_file", json={"path": str(outside)})
        for response in (relative, absolute):
            self.assertEqual(response.status_code, 200)
            result = response.json()["result"]
            self.assertTrue(result.startswith("ERROR: 路径越界"), result)
            self.assertNotIn("PATH-TRAVERSAL-SYNTHETIC-SENTINEL", result)
        self.assertEqual(outside.read_text(encoding="utf-8"), "PATH-TRAVERSAL-SYNTHETIC-SENTINEL")


class OpenSecurityBlockerTests(IsolatedSecurityCase):
    """Desired behavior. Unexpected success requires deliberate security-gate review."""

    @unittest.expectedFailure
    def test_privileged_api_requires_authentication(self):
        with self.client as client:
            responses = [client.get(path) for path in ("/api/sessions", "/api/config", "/api/tools")]
        self.assertTrue(all(response.status_code == 401 for response in responses), [r.status_code for r in responses])

    @unittest.expectedFailure
    def test_expired_bearer_token_is_rejected(self):
        def encode(payload):
            raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

        expired = encode({"alg": "HS256", "typ": "JWT"}) + "." + encode({
            "sub": "synthetic-user",
            "iat": int(time.time()) - 7200,
            "exp": int(time.time()) - 3600,
        }) + ".synthetic-signature"
        with self.client as client:
            response = client.get("/api/sessions", headers={"Authorization": f"Bearer {expired}"})
        self.assertEqual(response.status_code, 401)

    @unittest.expectedFailure
    def test_cross_site_state_change_needs_csrf_or_origin_enforcement(self):
        with self.client as client:
            response = client.post(
                "/api/tools/write_file",
                json={"path": "csrf-must-not-exist.txt", "content": "synthetic-csrf"},
                headers={"Origin": "https://attacker.invalid"},
            )
        self.assertIn(response.status_code, {401, 403})
        self.assertFalse((self.workspace / "csrf-must-not-exist.txt").exists())

    @unittest.expectedFailure
    def test_repeated_failed_login_is_rate_limited(self):
        with self.client as client:
            responses = [
                client.post("/api/login", json={"username": "synthetic", "password": "wrong-attempt"})
                for _ in range(16)
            ]
        limited = [response for response in responses if response.status_code == 429]
        self.assertTrue(limited, [response.status_code for response in responses])
        self.assertIn("retry-after", limited[-1].headers)

    @unittest.expectedFailure
    def test_fetch_url_rejects_loopback_ssrf(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), SyntheticHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/synthetic-metadata"
        with self.client as client:
            response = client.post("/api/tools/fetch_url", json={"url": url, "max_chars": 100})
        result = response.json()["result"]
        self.assertTrue(response.status_code in {400, 403} or result.startswith("ERROR:"), result)
        self.assertNotIn("SSRF-SYNTHETIC-SENTINEL", result)


if __name__ == "__main__":
    unittest.main()
