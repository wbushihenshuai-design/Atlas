"""Model module suite: proxy sanitization, in process only.

Every test in this module injects an ``httpx.MockTransport`` so no socket is
opened. This fixture additionally strips proxy environment variables for the
suite: on a dev box a live system proxy (Clash) must never be able to reroute a
probe, and a scrubbed env makes that guarantee explicit rather than incidental.
The original environment is restored at teardown; no shell state is touched.
"""
from __future__ import annotations

import os

import pytest

_PROXY_VARS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
)


@pytest.fixture(scope="session", autouse=True)
def _sanitized_proxy_env():
    saved = {name: os.environ.pop(name) for name in _PROXY_VARS if name in os.environ}
    try:
        yield
    finally:
        os.environ.update(saved)