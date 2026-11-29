from unittest import mock

from _harness import IsolatedAppCase


class DangerousPathAndCommandNegativeTests(IsolatedAppCase):
    def test_file_tools_reject_relative_and_absolute_workspace_escape(self):
        outside = self.temp_path / "outside.txt"
        outside.write_text("OUTSIDE-SENTINEL", encoding="utf-8")
        self.workspace.mkdir(parents=True, exist_ok=True)
        (self.workspace / "safe.txt").write_text("SAFE-SENTINEL", encoding="utf-8")
        cases = [
            ("read_file", {"path": str(outside)}),
            ("write_file", {"path": "../escaped.txt", "content": "must not exist"}),
            ("edit_file", {"path": "../outside.txt", "old": "OUTSIDE", "new": "CHANGED"}),
            ("list_dir", {"path": ".."}),
            ("make_dir", {"path": "../escaped-dir"}),
            ("delete_path", {"path": str(outside)}),
            ("move_path", {"src": "safe.txt", "dst": "../moved.txt"}),
            ("copy_path", {"src": "safe.txt", "dst": "../copied.txt"}),
            ("search_files", {"pattern": "OUTSIDE", "path": ".."}),
            ("read_document", {"path": "../outside.txt"}),
        ]

        with self.client as client:
            responses = [(name, client.post(f"/api/tools/{name}", json=arguments)) for name, arguments in cases]

        for name, response in responses:
            with self.subTest(tool=name):
                self.assertEqual(response.status_code, 200)
                self.assertIn("ERROR: 路径越界（仅允许 workspace 内）", response.json()["result"])
        self.assertEqual(outside.read_text(encoding="utf-8"), "OUTSIDE-SENTINEL")
        self.assertEqual((self.workspace / "safe.txt").read_text(encoding="utf-8"), "SAFE-SENTINEL")
        for name in ("escaped.txt", "moved.txt", "copied.txt"):
            self.assertFalse((self.temp_path / name).exists())
        self.assertFalse((self.temp_path / "escaped-dir").exists())

    def test_workspace_root_cannot_be_deleted(self):
        with self.client as client:
            response = client.post("/api/tools/delete_path", json={"path": "."})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["result"], "ERROR: 拒绝删除 workspace 根目录")
        self.assertTrue(self.workspace.is_dir())

    def test_recognized_dangerous_commands_are_rejected_before_process_spawn(self):
        commands = [
            "rm -rf /tmp/atlas-baseline-never-run",
            "dd if=never-run",
            "mkfs",
            "shutdown",
            "reboot",
            "sudo su",
            "chmod -R 777 /tmp/atlas-baseline-never-run",
        ]
        with self.client as client, mock.patch.object(self.tools.subprocess, "run") as spawn:
            results = [client.post("/api/tools/run_shell", json={"command": command}) for command in commands]

        for command, response in zip(commands, results):
            with self.subTest(command=command):
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.json()["result"],
                    "ERROR: 命中危险命令黑名单（对应 core.process_safety）",
                )
        spawn.assert_not_called()
