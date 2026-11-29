from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

from services.mcp import (
    MCPCancelled, MCPClient, MCPClientConfig, MCPDisconnected, MCPProtocolError, MCPTimeout, ConnectionState,
)

FAKE_SERVER = Path(__file__).with_name("fake_stdio_server.py")


class StdioMCPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        config = MCPClientConfig.stdio("fixture", [sys.executable, str(FAKE_SERVER), "--root", str(self.root)],
                                      timeout_ms=10000, maximum_timeout_ms=30000)
        self.client = MCPClient(config)
        await self.client.connect()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    def log_methods(self):
        return [json.loads(line)["method"] for line in (self.root / "protocol-log.jsonl").read_text().splitlines()]

    async def test_real_protocol_and_verifiable_file_side_effect(self):
        result = await self.client.call_tool("fixture__write_fixture", {"path": "nested/out.txt", "content": "stdio-✓"})
        data = (self.root / "nested" / "out.txt").read_bytes()
        self.assertEqual(data.decode(), "stdio-✓")
        self.assertEqual(result.structured_content["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(result.structured_content["size_bytes"], len(data))
        hyphen = await self.client.call_tool("fixture__hyphen_tool", {"message": "original-name"})
        self.assertEqual(hyphen.text, "original-name")
        for method in ("initialize", "notifications/initialized", "tools/list", "tools/call"):
            self.assertIn(method, self.log_methods())
        generation = self.client.schema_generation
        await self.client.list_tools()
        self.assertEqual(self.client.schema_generation, generation)
        (self.root / "schema-v2.flag").write_text("")
        tools = await self.client.list_tools()
        self.assertEqual(self.client.schema_generation, generation + 1)
        write = next(tool for tool in tools if tool.name == "write_fixture")
        self.assertIn("mode", write.input_schema["required"])

    async def test_malformed_response_is_protocol_error(self):
        with self.assertRaises(MCPProtocolError):
            await self.client.call_tool("malformed", {})
        self.assertEqual(self.client.state, ConnectionState.READY)
        self.assertEqual(self.client.last_outcome, "failed")

    async def test_timeout_cancels_before_file_side_effect(self):
        with self.assertRaises(MCPTimeout):
            await self.client.call_tool("write_fixture", {"path": "timeout.txt", "content": "bad", "delay_ms": 500},
                                        timeout_ms=50)
        await asyncio.sleep(0.1)
        self.assertFalse((self.root / "timeout.txt").exists())
        self.assertEqual(self.client.last_outcome, "timed_out")
        self.assertIn("notifications/cancelled", self.log_methods())

    async def test_explicit_cancellation_cancels_before_file_side_effect(self):
        event = asyncio.Event()
        task = asyncio.create_task(self.client.call_tool(
            "write_fixture", {"path": "cancelled.txt", "content": "bad", "delay_ms": 700}, cancel_event=event))
        await asyncio.sleep(0.05)
        event.set()
        with self.assertRaises(MCPCancelled):
            await task
        await asyncio.sleep(0.1)
        self.assertFalse((self.root / "cancelled.txt").exists())
        self.assertEqual(self.client.last_outcome, "cancelled")

    async def test_task_cancellation_also_notifies_server(self):
        task = asyncio.create_task(self.client.call_tool(
            "write_fixture", {"path": "task-cancelled.txt", "content": "bad", "delay_ms": 700}))
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.1)
        self.assertFalse((self.root / "task-cancelled.txt").exists())
        self.assertEqual(self.client.last_outcome, "cancelled")
        self.assertIn("notifications/cancelled", self.log_methods())

    async def test_disconnect_requires_explicit_reconnect_without_replay(self):
        with self.assertRaises(MCPDisconnected):
            await self.client.call_tool("drop_connection", {})
        self.assertEqual(self.client.state, ConnectionState.DISCONNECTED)
        with self.assertRaises(MCPDisconnected):
            await self.client.list_tools()
        with self.assertRaises(MCPDisconnected):
            await self.client.call_tool("echo", {"message": "must-not-run"})
        await self.client.reconnect()
        result = await self.client.call_tool("echo", {"message": "fresh-session"})
        self.assertEqual(result.text, "fresh-session")
        self.assertEqual(self.client.state, ConnectionState.READY)


if __name__ == "__main__":
    unittest.main()
