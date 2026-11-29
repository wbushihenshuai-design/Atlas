from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import tempfile
import unittest

from services.mcp import (
    MCPCancelled, MCPClient, MCPClientConfig, MCPDisconnected, MCPProtocolError, MCPTimeout,
    ConnectionState, StreamableHTTPTransport,
)
from tests.modules.skills_mcp.fake_http_server import LocalFakeMCPServer


class HTTPMCPTests(unittest.IsolatedAsyncioTestCase):
    # Cold-start budget: on a fresh process the first httpx AsyncClient build
    # (SSL context + CA bundle) and first request can block for seconds under
    # Windows Defender scanning. The 300ms legacy budget made setUp flaky; the
    # sharp timeout assertions below use explicit timeout_ms overrides instead.
    SETUP_TIMEOUT_MS = 10000
    SETUP_MAXIMUM_MS = 30000

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.server = LocalFakeMCPServer(self.root, sse=False)
        self.client = MCPClient(MCPClientConfig.http("webfake", self.server.url,
                                                     timeout_ms=self.SETUP_TIMEOUT_MS,
                                                     maximum_timeout_ms=self.SETUP_MAXIMUM_MS))
        await self.client.connect()

    async def asyncTearDown(self):
        await self.client.close()
        self.server.close()
        self.temp.cleanup()

    async def replace_with_sse_client(self):
        await self.client.close()
        self.server.close()
        self.server = LocalFakeMCPServer(self.root, sse=True)
        self.client = MCPClient(MCPClientConfig.http("webfake", self.server.url,
                                                     timeout_ms=self.SETUP_TIMEOUT_MS,
                                                     maximum_timeout_ms=self.SETUP_MAXIMUM_MS))
        await self.client.connect()

    async def test_json_protocol_and_real_file_side_effect(self):
        result = await self.client.call_tool("write_fixture", {"path": "http/out.json", "content": '{"ok":true}'})
        data = (self.root / "http" / "out.json").read_bytes()
        self.assertEqual(result.structured_content["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(data, b'{"ok":true}')
        methods = [line.split('"method": "')[1].split('"')[0]
                   for line in (self.root / "protocol-log.jsonl").read_text().splitlines()]
        self.assertEqual(methods[:3], ["initialize", "notifications/initialized", "tools/list"])
        self.assertIn("tools/call", methods)

    async def test_sse_rediscovery_timeout_and_cancellation(self):
        await self.replace_with_sse_client()
        result = await self.client.call_tool("echo", {"message": "event-stream"})
        self.assertEqual(result.text, "event-stream")
        generation = self.client.schema_generation
        (self.root / "schema-v2.flag").write_text("")
        await self.client.list_tools()
        self.assertEqual(self.client.schema_generation, generation + 1)
        with self.assertRaises(MCPTimeout):
            await self.client.call_tool("write_fixture", {"path": "http-timeout.txt", "content": "bad", "delay_ms": 500},
                                        timeout_ms=50)
        await asyncio.sleep(0.1)
        self.assertFalse((self.root / "http-timeout.txt").exists())
        event = asyncio.Event()
        task = asyncio.create_task(self.client.call_tool(
            "write_fixture", {"path": "http-cancel.txt", "content": "bad", "delay_ms": 700}, cancel_event=event))
        await asyncio.sleep(0.05)
        event.set()
        with self.assertRaises(MCPCancelled):
            await task
        await asyncio.sleep(0.1)
        self.assertFalse((self.root / "http-cancel.txt").exists())

    async def test_malformed_disconnect_and_reconnect(self):
        with self.assertRaises(MCPProtocolError):
            await self.client.call_tool("malformed", {})
        with self.assertRaises(MCPDisconnected):
            await self.client.call_tool("drop_connection", {})
        with self.assertRaises(MCPDisconnected):
            await self.client.call_tool("echo", {"message": "not-replayed"})
        await self.client.reconnect()
        result = await self.client.call_tool("echo", {"message": "http-fresh"})
        self.assertEqual(result.text, "http-fresh")

    async def test_remote_and_credential_urls_are_rejected(self):
        with self.assertRaises(MCPProtocolError):
            MCPClient(MCPClientConfig.http("remote", "https://example.invalid/mcp"))
        with self.assertRaises(MCPProtocolError):
            MCPClient(MCPClientConfig.http("credential", "http://user:pass@127.0.0.1/mcp"))


class URLGuardTests(unittest.TestCase):
    """SSRF / credential-URL negative regression (G0 #13/#14, spec §5.6 R14).

    Pure constructor checks: no socket, no server, no DNS. Both layers must
    fail closed — MCPClientConfig.http() and MCPClient()/transport construction.
    Reserved fake-server port segment 18400+ is used for positive shapes only.
    """

    REMOTE_AND_INTERNAL = [
        "https://example.invalid/mcp",            # public DNS name
        "http://192.168.1.20/mcp",              # private 192.168/16 (RFC1918 LAN)
        "http://10.0.0.5/mcp",                    # private 10/8
        "http://172.16.0.1/mcp",                  # private 172.16/12
        "http://169.254.169.254/latest/meta-data/",  # link-local cloud metadata
        "http://100.64.0.10/mcp",                 # CGNAT/tailnet range
        "http://0.0.0.0/mcp",                     # unspecified address
        "http://[::2]/mcp",                       # non-loopback IPv6
        "http://[::ffff:10.0.0.1]/mcp",           # IPv4-mapped private range
        "http://[::ffff:169.254.169.254]/mcp",    # IPv4-mapped metadata address
        "http://2130706433/mcp",                  # decimal 127.0.0.1 obfuscation
        "http://0x7f000001/mcp",                  # hex 127.0.0.1 obfuscation
        "http://0177.0.0.1/mcp",                  # octal-ish 127.0.0.1 obfuscation
        "http://localhost.evil.com/mcp",          # localhost suffix trick
        "http://localhost@evil.com/mcp",          # userinfo making host evil.com
        "http://127.0.0.1.nip.io/mcp",            # wildcard DNS to loopback
        "http:///mcp",                            # empty host
    ]
    CREDENTIAL_URLS = [
        "http://user:pass@127.0.0.1/mcp",         # full userinfo
        "http://user@127.0.0.1/mcp",              # username only
        "http://:pass@127.0.0.1/mcp",             # password only
        "http://@127.0.0.1/mcp",                  # empty userinfo marker
        "http://127.0.0.1/mcp?token=abc",
        "http://127.0.0.1/mcp?access_token=abc",
        "http://127.0.0.1/mcp?api_key=abc",
        "http://127.0.0.1/mcp?password=abc",
        "http://127.0.0.1/mcp?secret=abc",
        "http://127.0.0.1/mcp?Authorization=Bearer%20abc",  # case-insensitive
        "http://127.0.0.1/mcp?x=1&token=2",       # mixed benign + credential
        "http://127.0.0.1/mcp?x=1;token=2",       # semicolon separator variant
        "http://127.0.0.1/mcp?token=",            # blank value still credential-shaped
        "http://127.0.0.1/mcp#token=abc",         # fragment credential
    ]
    BAD_SHAPE = [
        "file:///etc/passwd",
        "ftp://127.0.0.1/mcp",
        "ws://127.0.0.1/mcp",
        "gopher://127.0.0.1/mcp",
        "127.0.0.1:18400/mcp",                    # missing scheme
        "http://127.0.0.1:99999/mcp",             # port out of range
        "http://127.0.0.1:0/mcp",                 # non-connectable port
        "http://127.0.0.1:-1/mcp",                # negative port
        "http://127.0.0.1/mcp\r\nX-Injected: 1",  # CRLF injection
        "http://127.0.0.1\n.evil.com/mcp",        # LF stripped by urlsplit -> must reject raw
        "http://127.0.0.1\t/mcp",                 # tab
        " http://127.0.0.1/mcp",                  # leading space
    ]
    LOOPBACK_OK = [
        "http://127.0.0.1/mcp",
        "http://127.0.0.1:18400/mcp",
        "http://127.0.0.2:18401/mcp",             # whole 127/8 is loopback
        "http://localhost:18402/mcp",
        "http://[::1]:18403/mcp",
        "https://localhost/mcp",
        "http://127.0.0.1/mcp?x=1&cursor=abc",    # benign query stays allowed
    ]

    def assert_rejected(self, url: str):
        with self.assertRaises(MCPProtocolError, msg=f"config accepted {url!r}"):
            MCPClientConfig.http("guard", url)
        with self.assertRaises(MCPProtocolError, msg=f"client accepted {url!r}"):
            MCPClient(MCPClientConfig(namespace="guard", transport="streamable-http", url=url))
        with self.assertRaises(MCPProtocolError, msg=f"transport accepted {url!r}"):
            StreamableHTTPTransport(url, protocol_version="2025-03-26")

    def test_empty_url_is_a_config_shape_error(self):
        with self.assertRaises(ValueError):
            MCPClientConfig.http("guard", "")

    def test_remote_internal_and_obfuscated_hosts_are_rejected(self):
        for url in self.REMOTE_AND_INTERNAL:
            self.assert_rejected(url)

    def test_userinfo_and_credential_query_urls_are_rejected(self):
        for url in self.CREDENTIAL_URLS:
            self.assert_rejected(url)

    def test_bad_scheme_port_and_control_character_urls_are_rejected(self):
        for url in self.BAD_SHAPE:
            self.assert_rejected(url)

    def test_credential_free_loopback_urls_are_accepted_without_connecting(self):
        for url in self.LOOPBACK_OK:
            client = MCPClient(MCPClientConfig.http("guard", url))
            self.assertEqual(client.state, ConnectionState.NEW)

    def test_rejection_messages_do_not_echo_the_url(self):
        secret_url = "http://user:sup3rs3cret@127.0.0.1/mcp?token=sup3rs3cret"
        with self.assertRaises(MCPProtocolError) as caught:
            MCPClientConfig.http("guard", secret_url)
        self.assertNotIn("sup3rs3cret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
