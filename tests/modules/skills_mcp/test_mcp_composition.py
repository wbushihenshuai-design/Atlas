"""P14: MCP composition registers operator-configured LOCAL servers from
ATLAS_MCP_SERVERS. Remote URLs rejected; invalid config fails closed; registration
is lazy (no subprocess spawned). Default (unset) keeps zero servers."""
from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from deploy.compose.mcp_app import create_app


class MCPCompositionTests(unittest.TestCase):
    def _app(self, servers=None):
        env = {} if servers is None else {"ATLAS_MCP_SERVERS": json.dumps(servers)}
        with mock.patch.dict(os.environ, env, clear=True):
            return create_app()

    def test_zero_servers_default(self):
        app = self._app(None)
        self.assertEqual(app.state.mcp_router._providers, {})

    def test_stdio_server_registered_lazily(self):
        app = self._app([{"namespace": "fixture", "transport": "stdio",
                          "command": ["python", "-c", "pass"]}])
        self.assertIn("fixture", app.state.mcp_router._providers)

    def test_multiple_servers_registered(self):
        app = self._app([
            {"namespace": "a", "transport": "stdio", "command": ["python", "-c", "pass"]},
            {"namespace": "b", "transport": "streamable-http", "url": "http://127.0.0.1:9000/mcp"},
        ])
        self.assertEqual(set(app.state.mcp_router._providers), {"a", "b"})

    def test_loopback_http_registered(self):
        app = self._app([{"namespace": "local", "transport": "streamable-http",
                          "url": "http://127.0.0.1:9000/mcp"}])
        self.assertIn("local", app.state.mcp_router._providers)

    def test_remote_http_rejected(self):
        with self.assertRaises(Exception):
            self._app([{"namespace": "remote", "transport": "streamable-http",
                        "url": "https://example.com/mcp"}])

    def test_invalid_json_fails_closed(self):
        with mock.patch.dict(os.environ, {"ATLAS_MCP_SERVERS": "{not json"}, clear=True):
            with self.assertRaises(RuntimeError):
                create_app()

    def test_stdio_missing_command_fails(self):
        with self.assertRaises(RuntimeError):
            self._app([{"namespace": "x", "transport": "stdio", "command": []}])

    def test_unknown_transport_fails(self):
        with self.assertRaises(RuntimeError):
            self._app([{"namespace": "x", "transport": "carrier-pigeon"}])
