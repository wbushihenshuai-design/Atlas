"""Serve tools (8103) + artifacts (8105) in ONE process, one event loop.

Why one process: the artifacts owner must stay a singleton per storage root
(services/artifacts/service.py docstring); the tools LegacyAdapter shares that
same ArtifactService instance for file tools and the sandbox executor
workspace. Two loopback ports preserve the deployed port map (gateway env
ATLAS_GATEWAY_TOOLS_URL / ATLAS_GATEWAY_ARTIFACTS_URL).

Signal handling: uvicorn's capture_signals installs process-global handlers
per server; the last one would win. After both servers report started we
install a combined handler that asks BOTH servers to exit, so SIGTERM from
deploy/vm202-services-down.sh shuts the unit down cleanly.

Run: .venv/bin/python deploy/compose/serve_tools_artifacts.py
(env: ATLAS_ARTIFACTS_PREVIEW_SECRET / ATLAS_ARTIFACTS_DOWNLOAD_SECRET required)
"""
from __future__ import annotations

import asyncio
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import uvicorn  # noqa: E402

from deploy.compose.common import env  # noqa: E402
from deploy.compose.tools_artifacts_app import create_apps  # noqa: E402


async def main() -> None:
    host = env("ATLAS_COMPOSE_HOST", "127.0.0.1")
    tools_port = int(env("ATLAS_TOOLS_PORT", "8103"))
    artifacts_port = int(env("ATLAS_ARTIFACTS_PORT", "8105"))
    tools_app, artifacts_app = create_apps()
    servers = [
        uvicorn.Server(uvicorn.Config(tools_app, host=host, port=tools_port,
                                      log_level="info", timeout_graceful_shutdown=5)),
        uvicorn.Server(uvicorn.Config(artifacts_app, host=host, port=artifacts_port,
                                      log_level="info", timeout_graceful_shutdown=5)),
    ]
    combined = asyncio.gather(*(server.serve() for server in servers))
    while not all(server.started for server in servers):
        if combined.done():
            break
        await asyncio.sleep(0.05)

    def handle_exit(signum, frame):  # noqa: ANN001
        for server in servers:
            server.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, handle_exit)
    await combined


if __name__ == "__main__":
    asyncio.run(main())