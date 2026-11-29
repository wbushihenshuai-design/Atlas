"""Opt-in hang diagnostics for the run module suite (gateway parity).

Set ``ATLAS_RUN_TEST_WATCHDOG=<seconds>`` to arm a faulthandler watchdog that
dumps all thread stacks and exits if the suite stalls (rare OS-level
loopback/proactor stalls on Windows dev machines). Unset by default.
"""
from __future__ import annotations

import faulthandler
import os

_timeout = os.environ.get("ATLAS_RUN_TEST_WATCHDOG", "")
if _timeout.isdigit() and int(_timeout) > 0:
    faulthandler.dump_traceback_later(int(_timeout), exit=True)
