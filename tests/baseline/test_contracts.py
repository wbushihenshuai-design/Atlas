import copy
from unittest import mock

from _harness import IsolatedAppCase, create_legacy_db, load_json


class ToolSchemaAndApiContractTests(IsolatedAppCase):
    def test_17_tool_schema_and_public_tool_list_match_golden(self):
        tools = load_json("tools.schema.json")["tools"]
        self.assertEqual(len(tools), 17)
        self.assertEqual(len({tool["function"]["name"] for tool in tools}), 17)
        self.assertEqual(self.app.TOOLS, tools)

        with self.client as client:
            response = client.get("/api/tools")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            [
                {"name": tool["function"]["name"], "description": tool["function"]["description"]}
                for tool in tools
            ],
        )

    def test_status_and_config_match_golden(self):
        golden = load_json("api.contract.json")
        with self.client as client:
            status_response = client.get("/status")
            config_response = client.get("/api/config")

        self.assertEqual(status_response.status_code, 200)
        status = status_response.json()
        expected_status = golden["status"]["values"].copy()
        expected_status["workspace"] = str(self.workspace)
        dynamic = golden["status"]["dynamic_nonnegative_int"]
        self.assertEqual(set(status), set(expected_status) | set(dynamic))
        for key in dynamic:
            self.assertIsInstance(status.pop(key), int)
            self.assertGreaterEqual(status_response.json()[key], 0)
        self.assertEqual(status, expected_status)

        self.assertEqual(config_response.status_code, 200)
        self.assertEqual(config_response.json(), golden["config"])

    def test_unknown_tool_and_empty_chat_error_documents(self):
        with self.client as client:
            unknown = client.post("/api/tools/not_a_tool", json={})
            empty = client.post("/api/chat", json={"session_id": "s_empty_contract", "message": "  "})

        self.assertEqual(unknown.status_code, 200)
        self.assertEqual(unknown.json(), {"name": "not_a_tool", "result": "ERROR: 未知工具 not_a_tool"})
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.json(), {"error": "message 为空"})

    def test_memory_save_updates_public_status(self):
        with self.client as client:
            saved = client.post(
                "/api/tools/memory_save",
                json={"text": "atlasgoldenalpha is the expected memory", "kind": "fact"},
            )
            client.post("/api/tools/memory_save", json={"text": "atlasgoldenbeta is unrelated", "kind": "fact"})
            status = client.get("/status")

        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()["name"], "memory_save")
        self.assertTrue(saved.json()["result"].startswith("OK: 已记住（fact）"))
        self.assertEqual(status.json()["memories"], 2)

    def test_legacy_m0_database_migrates_and_old_tool_history_is_readable(self):
        fixture = load_json("legacy_m0_session.json")
        create_legacy_db(self.db_path, fixture)
        captured = []

        async def fake_model(messages):
            captured.extend(copy.deepcopy(messages))
            return "继续完成", []

        with self.client as client:
            messages_response = client.get("/api/sessions/s_legacy/messages")
            sessions_response = client.get("/api/sessions")
            with mock.patch.object(self.app, "call_llm", fake_model):
                chat_response = client.post("/api/chat", json={"session_id": "s_legacy", "message": "继续"})

        self.assertEqual(messages_response.status_code, 200)
        self.assertEqual(messages_response.json(), fixture["expected_messages"])
        self.assertEqual(sessions_response.status_code, 200)
        self.assertEqual(sessions_response.json(), [fixture["expected_session"]])
        self.assertEqual(chat_response.status_code, 200)
        self.assertEqual(captured[0], {"role": "system", "content": "golden-system"})
        self.assertEqual(
            captured[1:],
            [
                {"role": "user", "content": "旧问题"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": fixture["messages"][1]["tool_calls"],
                },
                {
                    "role": "tool",
                    "content": "旧工具结果",
                    "tool_call_id": "call_legacy",
                    "name": "read_file",
                },
                {"role": "user", "content": "继续"},
            ],
        )
