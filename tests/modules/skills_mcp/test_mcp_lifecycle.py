"""Wave 1 MCP lifecycle regression (spec §5.6 R13/R16/R17/R19).

connect-on-use / disconnect-after via MCPClient.connected(), no auto-connect
at registration, in_place group refresh semantics, failed-refresh table
retention, and status-light transitions across both transports.
"""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

from services.mcp import (
    MCPClient, MCPClientConfig, MCPDisconnected, MCPHealth, MCPRouter, ConnectionState,
)
from tests.modules.skills_mcp.fake_http_server import LocalFakeMCPServer

FAKE_SERVER = Path(__file__).with_name("fake_stdio_server.py")


def stdio_config(namespace: str, root: Path) -> MCPClientConfig:
    return MCPClientConfig.stdio(namespace, [sys.executable, str(FAKE_SERVER), "--root", str(root)],
                                 timeout_ms=10000, maximum_timeout_ms=30000)


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def test_registration_does_not_connect(self):
        client = MCPClient(stdio_config("life", self.root))
        router = MCPRouter()
        router.register(client)
        self.assertEqual(client.state, ConnectionState.NEW)
        self.assertIsNone(client._transport._process)  # nothing spawned at registration
        ready = await MCPHealth(router).ready()
        self.assertEqual(ready["status"], "not_ready")
        await client.close()

    async def test_connected_scope_connects_on_use_and_disconnects_after(self):
        client = MCPClient(stdio_config("life", self.root))
        async with client.connected() as ready_client:
            self.assertEqual(ready_client.state, ConnectionState.READY)
            result = await ready_client.call_tool("echo", {"message": "in-scope"})
            self.assertEqual(result.text, "in-scope")
        self.assertEqual(client.state, ConnectionState.CLOSED)
        self.assertIsNone(client._transport._process)

    async def test_connected_scope_closes_on_body_failure(self):
        client = MCPClient(stdio_config("life", self.root))
        with self.assertRaises(RuntimeError):
            async with client.connected():
                raise RuntimeError("task failed")
        self.assertEqual(client.state, ConnectionState.CLOSED)
        self.assertIsNone(client._transport._process)

    async def test_connected_scope_closes_on_connect_failure(self):
        client = MCPClient(MCPClientConfig.stdio("dead", [sys.executable, "-c", "pass"],
                                                 timeout_ms=10000, maximum_timeout_ms=30000))
        with self.assertRaises(MCPDisconnected):
            async with client.connected():
                pass
        self.assertEqual(client.state, ConnectionState.CLOSED)

    async def test_http_connected_scope(self):
        server = LocalFakeMCPServer(self.root, sse=False)
        try:
            client = MCPClient(MCPClientConfig.http("httpscope", server.url,
                                                    timeout_ms=10000, maximum_timeout_ms=30000))
            async with client.connected():
                result = await client.call_tool("echo", {"message": "http-scope"})
                self.assertEqual(result.text, "http-scope")
            self.assertEqual(client.state, ConnectionState.CLOSED)
        finally:
            server.close()

    async def test_status_lights_follow_session_lifecycle(self):
        client = MCPClient(stdio_config("life", self.root))
        router = MCPRouter()
        router.register(client)
        health = MCPHealth(router)
        self.assertEqual(client.health()["state"], "new")
        await client.connect()
        await router.discover()
        self.assertEqual((await health.ready())["status"], "ready")
        self.assertEqual(client.health()["last_outcome"], "connected")
        with self.assertRaises(MCPDisconnected):
            await client.call_tool("drop_connection", {})
        self.assertEqual(client.health()["state"], "disconnected")
        self.assertEqual((await health.ready())["status"], "not_ready")
        await client.reconnect()
        self.assertEqual((await health.ready())["status"], "ready")
        await client.close()
        self.assertEqual(client.health()["state"], "closed")


class RefreshSemanticsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.root_a = self.base / "a"
        self.root_b = self.base / "b"
        self.root_a.mkdir()
        self.root_b.mkdir()
        self.client_a = MCPClient(stdio_config("alpha", self.root_a))
        self.client_b = MCPClient(stdio_config("beta", self.root_b))
        self.router = MCPRouter()
        self.router.register(self.client_a)
        self.router.register(self.client_b)
        await self.client_a.connect()
        await self.client_b.connect()
        await self.router.discover()

    async def asyncTearDown(self):
        await self.client_a.close()
        await self.client_b.close()
        self.temp.cleanup()

    async def test_refresh_replaces_one_group_in_place_and_keeps_others(self):
        before = self.router.list_tools()
        names_before = [spec["name"] for spec in before]
        generation_b = self.client_b.schema_generation
        (self.root_a / "schema-v2.flag").write_text("")
        after = await self.router.refresh("alpha")
        # Sorted publication order is stable: the refreshed group keeps its
        # position (replace_group_in_place semantics, spec R16).
        self.assertEqual([spec["name"] for spec in after], names_before)
        beta_before = [spec for spec in before if spec["name"].startswith("beta__")]
        beta_after = [spec for spec in after if spec["name"].startswith("beta__")]
        self.assertEqual(beta_before, beta_after)
        self.assertEqual(self.client_b.schema_generation, generation_b)  # untouched peer
        write = next(spec for spec in after if spec["name"] == "alpha__write_fixture")
        self.assertIn("mode", write["input_schema"]["required"])
        result = await self.router.call("alpha__write_fixture",
                                        {"path": "in-place.txt", "content": "ok", "mode": "safe"},
                                        expected_schema_generation=self.client_a.schema_generation)
        self.assertEqual(result.structured_content["path"], "in-place.txt")

    async def test_failed_refresh_keeps_previous_routing_table(self):
        before = self.router.list_tools()
        with self.assertRaises(MCPDisconnected):
            await self.client_a.call_tool("drop_connection", {})
        with self.assertRaises(MCPDisconnected):
            await self.router.refresh("alpha")
        self.assertEqual(self.router.list_tools(), before)
        self.assertIn("alpha__echo", self.router._routes)
        # The healthy peer keeps working while the broken one stays disconnected.
        result = await self.router.call("beta__echo", {"message": "still-routed"})
        self.assertEqual(result.text, "still-routed")


if __name__ == "__main__":
    unittest.main()
