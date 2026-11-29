"""P15: gateway documents generation proxy forwards context + enforces scope."""
from __future__ import annotations

import unittest

from tests.modules.gateway.support import RUN, WORKSPACE, call, fake_artifacts, make_app

_DOC_RESULT = {
    "path": "documents/brief.docx",
    "artifact": {"artifact_id": "art_019b0000-0000-7000-8000-000000000009",
                 "media_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                 "sha256": "0" * 64, "size_bytes": 10, "revision": 1},
    "preview": {},
}


class DocumentsGenerateTests(unittest.TestCase):
    def setUp(self):
        self.artifacts = fake_artifacts()
        self.artifacts.route("POST", "/internal/v1/documents/generate", json=_DOC_RESULT)
        self.app = make_app(artifacts_url=self.artifacts.url)

    def test_generate_proxies_with_run_context(self):
        response = call(self.app, "POST", "/api/v1/documents/generate",
                        json={"kind": "docx", "brief": {}, "data": {}}, headers={"X-Run-ID": RUN})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["path"], "documents/brief.docx")
        record = self.artifacts.requests_to("POST", "/internal/v1/documents/generate")[0]
        self.assertEqual(record["headers"].get("x-run-id"), RUN)
        self.assertEqual(record["headers"].get("x-workspace-id"), WORKSPACE)

    def test_internal_alias_proxies(self):
        response = call(self.app, "POST", "/internal/v1/documents/generate",
                        json={"kind": "docx"}, headers={"X-Run-ID": RUN})
        self.assertEqual(response.status_code, 200)

    def test_generate_requires_artifacts_write_scope(self):
        app = make_app(artifacts_url=self.artifacts.url, scopes=("run:read",))
        response = call(app, "POST", "/api/v1/documents/generate", json={"kind": "docx"})
        self.assertEqual(response.status_code, 403)
