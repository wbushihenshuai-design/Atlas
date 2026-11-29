"""P11: gateway undo routes — workspace bound from auth, error mapping, scope."""
from __future__ import annotations

import unittest

from tests.modules.gateway.support import RUN, WORKSPACE, call, make_app
from services.undo import UndoEntry


class UndoRouteTests(unittest.TestCase):
    def setUp(self):
        self.app = make_app()
        self.log = self.app.state.undo_log
        entry = UndoEntry(workspace_id=WORKSPACE, run_id=RUN, kind="file_write",
                          target="documents/a.txt", before={"content": "old"}, after={"content": "new"})
        self.action_id = self.log.record(entry)

    def test_list_entries(self):
        response = call(self.app, "GET", "/api/undo")
        self.assertEqual(response.status_code, 200)
        entries = response.json()["entries"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["action_id"], self.action_id)

    def test_undo_then_redo(self):
        response = call(self.app, "POST", f"/api/undo/{self.action_id}/undo")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["undone"])
        redo = call(self.app, "POST", f"/api/undo/{self.action_id}/redo")
        self.assertEqual(redo.status_code, 200)
        self.assertFalse(redo.json()["undone"])

    def test_double_undo_idempotent(self):
        call(self.app, "POST", f"/api/undo/{self.action_id}/undo")
        again = call(self.app, "POST", f"/api/undo/{self.action_id}/undo")
        self.assertEqual(again.status_code, 200)
        self.assertTrue(again.json()["undone"])

    def test_unknown_id_404(self):
        response = call(self.app, "POST", "/api/undo/undo_00000000-0000-7000-8000-000000000000/undo")
        self.assertEqual(response.status_code, 404)

    def test_requires_run_write_scope(self):
        app = make_app(scopes=("run:read",))
        response = call(app, "GET", "/api/undo")
        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()
