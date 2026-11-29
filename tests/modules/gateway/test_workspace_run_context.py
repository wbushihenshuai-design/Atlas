"""P10: gateway forwards the caller's write-audit X-Run-ID to the artifacts owner
(required for writes). Absent -> no header injected (read paths unchanged)."""
from __future__ import annotations

import unittest

from tests.modules.gateway.support import RUN, WORKSPACE, call, fake_artifacts, make_app

_PATH = f"/internal/v1/workspaces/{WORKSPACE}/files/hello.txt"


class WorkspaceFileRunContextTests(unittest.TestCase):
    def setUp(self):
        self.artifacts = fake_artifacts()
        self.app = make_app(artifacts_url=self.artifacts.url)

    def test_put_forwards_caller_run_id(self):
        response = call(self.app, "PUT", _PATH, content=b"hello",
                        headers={"Content-Type": "text/plain", "If-Match": '"1-abc"', "X-Run-ID": RUN})
        self.assertEqual(response.status_code, 200)
        record = self.artifacts.requests_to("PUT", _PATH)[0]
        self.assertEqual(record["headers"].get("x-run-id"), RUN)

    def test_put_without_run_id_omits_header(self):
        response = call(self.app, "PUT", _PATH, content=b"hello",
                        headers={"Content-Type": "text/plain", "If-Match": '"1-abc"'})
        self.assertEqual(response.status_code, 200)
        record = self.artifacts.requests_to("PUT", _PATH)[0]
        self.assertNotIn("x-run-id", record["headers"])
