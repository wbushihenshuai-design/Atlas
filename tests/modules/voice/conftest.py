"""Offline hygiene for the voice module tests (no network, no ambient proxy).

The voice suite is offline by contract: every ASR/TTS/VAD stage is a
deterministic fake and every "brain" is an in-process double, so nothing may
reach the network. ``urllib`` reads proxy environment variables at call time,
though, so an ambient ``HTTP(S)_PROXY`` in the developer/CI shell could turn a
hermetic test into a live-network test (or make a failure look like a logic
bug). The proxy variables are therefore neutralized IN-PROCESS for the whole
voice test session, and restored afterwards.

This is test-only: production code still honours the environment.
"""
from __future__ import annotations

import os

import pytest

# Both cases: POSIX upper-case and the lower-case variants curl/urllib accept.
_PROXY_VARS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
)


@pytest.fixture(scope="session", autouse=True)
def _no_ambient_proxy():
    """Strip proxy variables for the voice test session (offline suite)."""
    removed = {name: os.environ.pop(name) for name in _PROXY_VARS if name in os.environ}
    yield
    os.environ.update(removed)