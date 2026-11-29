"""Opt-in hang diagnostics for the gateway module suite.

Set ``ATLAS_GATEWAY_TEST_WATCHDOG=<seconds>`` to arm a faulthandler watchdog that
dumps all thread stacks and exits if the suite stalls (useful on Windows dev
machines where rare OS-level loopback/proactor stalls can occur). Unset by
default: zero effect on normal runs.
"""
from __future__ import annotations

import faulthandler
import os

_timeout = os.environ.get("ATLAS_GATEWAY_TEST_WATCHDOG", "")
if _timeout.isdigit() and int(_timeout) > 0:
    faulthandler.dump_traceback_later(int(_timeout), exit=True)