from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

from services.mcp import MCPClient, MCPClientConfig, MCPConflict, MCPHealth, MCPRouter

FAKE_SERVER = Path(__file__).with_name("fake_stdio_server.py")


class RouterHealthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.client = MCPClient(MCPClientConfig.stdio(
            "routed", [sys.executable, str(FAKE_SERVER), "--root", str(self.root)],
            timeout_ms=10000, maximum_timeout_ms=30000))
        await self.client.connect()
        self.router = MCPRouter()
        self.provider = self.router.register(self.client)
        await self.router.discover()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def test_tool_spec_router_call_and_health(self):
        specs = self.router.list_tools()
        write = next(spec for spec in specs if spec["name"] == "routed__write_fixture")
        self.assertEqual(write["owner"], "tools")
        self.assertEqual(write["approval"], "always")
        self.assertEqual(write["idempotency"], "non_idempotent")
        self.assertEqual(write["permissions"]["required_scopes"], ["tools:execute"])
        result = await self.router.call("routed__write_fixture", {"path": "routed.txt", "content": "router"})
        self.assertEqual(result.structured_content["path"], "routed.txt")
        self.assertEqual((self.root / "routed.txt").read_text(), "router")
        health = MCPHealth(self.router)
        self.assertEqual(health.live()["status"], "ok")
        ready = await health.ready(probe=True)
        self.assertEqual(ready["status"], "ready")
        self.assertIn("time", ready)
        self.assertLessEqual(ready["checks"]["routed"]["latency_ms"], 500)
        public = json.dumps(self.router.health())
        self.assertNotIn(str(self.root), public)
        self.assertNotIn(FAKE_SERVER.name, public)
        with self.assertRaises(MCPConflict):
            self.router.register(self.client)

    async def test_schema_change_stale_generation_and_rediscovery(self):
        generation = self.client.schema_generation
        (self.root / "schema-v2.flag").write_text("")
        await self.client.list_tools()
        with self.assertRaises(MCPConflict):
            await self.router.call("routed__write_fixture", {"path": "stale.txt", "content": "bad"},
                                   expected_schema_generation=generation)
        specs = await self.router.refresh("routed")
        write = next(spec for spec in specs if spec["name"] == "routed__write_fixture")
        self.assertIn("mode", write["input_schema"]["required"])
        await self.router.call("routed__write_fixture",
                               {"path": "fresh.txt", "content": "ok", "mode": "safe"},
                               expected_schema_generation=generation + 1)
        self.assertEqual((self.root / "fresh.txt").read_text(), "ok")

    async def test_normalized_tool_name_collision_fails_closed(self):
        (self.root / "collision.flag").write_text("")
        with self.assertRaises(MCPConflict):
            await self.router.refresh("routed")
        # The previous routing table is retained rather than silently choosing
        # one of the two normalized names.
        self.assertNotIn("routed__collision_tool", self.router._routes)


if __name__ == "__main__":
    unittest.main()
